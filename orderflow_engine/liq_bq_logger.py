# orderflow_engine/liq_bq_logger.py
# Log-only: strumień likwidacji i migawki tickera do BigQuery.
# Błąd zapisu nie wychodzi do pętli WebSocket ani do handlu.

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

QUEUE_LIMIT = 200_000
FLUSH_ROWS = 500
FLUSH_INTERVAL_SEC = 15.0
TICKER_INTERVAL_SEC = 1.0
SHUTDOWN_FLUSH_SEC = 5.0
DROP_LOG_INTERVAL_SEC = 60.0

_PRICE_SOURCES = ("markPrice", "indexPrice", "bid1Price", "ask1Price")
_FIELD_MAP = (
    ("openInterest", "open_interest"),
    ("openInterestValue", "open_interest_value"),
    ("fundingRate", "funding_rate"),
    ("markPrice", "mark_price"),
    ("indexPrice", "index_price"),
    ("bid1Price", "best_bid"),
    ("ask1Price", "best_ask"),
)
_TICKER_COLUMNS = tuple(dst for _src, dst in _FIELD_MAP)

InsertFn = Callable[[str, List[dict]], Any]
QueueItem = Tuple[str, dict]


def _parse_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _ms_to_dt(raw: Any) -> Optional[datetime]:
    if raw is None or raw == "":
        return None
    try:
        number = float(raw)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    if number < 10**12:
        number *= 1000.0
    try:
        return datetime.fromtimestamp(number / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _fmt_dt(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


class LiqBqLogger:
    """Kolejka z limitem i zapis batchowy. Zapis do BigQuery jest poza pętlą WebSocket."""

    def __init__(
        self,
        insert_fn: Optional[InsertFn] = None,
        project_id: Optional[str] = None,
        dataset_id: Optional[str] = None,
        max_rows: int = QUEUE_LIMIT,
        flush_rows: int = FLUSH_ROWS,
        flush_interval: float = FLUSH_INTERVAL_SEC,
        ticker_interval: float = TICKER_INTERVAL_SEC,
    ):
        from shared_lib import constants

        self._insert = insert_fn
        self._project = project_id or constants.BIGQUERY_PROJECT_ID
        self._dataset = dataset_id or constants.BIGQUERY_DATASET_ID
        self._max_rows = max(1, int(max_rows))
        self._flush_rows = max(1, int(flush_rows))
        self._flush_interval = float(flush_interval)
        self._ticker_interval = float(ticker_interval)

        self._queue: Deque[QueueItem] = deque()
        self._queue_lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._ticker_lock = threading.Lock()
        self._ticker_state: Dict[str, Dict[str, Any]] = {}

        self._dropped_since_log = 0
        self._last_drop_log: Optional[float] = None
        self._client = None
        self._client_failed = False
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._closed = False
        self._shutdown_done = False
        self._lifecycle = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._sampler: Optional[threading.Thread] = None

    def table_id(self, kind: str) -> str:
        name = "liquidation_stream" if kind == "liq" else "ticker_snapshots"
        return f"{self._project}.{self._dataset}.{name}"

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="liq-bq", daemon=True)
        self._sampler = threading.Thread(target=self._sample_loop, name="liq-bq-ticker", daemon=True)
        self._thread.start()
        self._sampler.start()

    def enqueue_liquidation(self, liq: dict, batch_ts_ms: Any, fallback_symbol: Optional[str] = None) -> None:
        """Buduje wiersz bez I/O. Czeka tylko na lock kolejki."""
        if not isinstance(liq, dict):
            return
        symbol = str(liq.get("s") or liq.get("symbol") or fallback_symbol or "").strip().upper()
        if not symbol:
            return
        received = datetime.now(timezone.utc)
        exchange = _ms_to_dt(liq.get("T", liq.get("updatedTime"))) or received
        side_raw = liq.get("S")
        if side_raw is None:
            side_raw = liq.get("side")
        side = str(side_raw).strip() if side_raw is not None and str(side_raw).strip() else None
        price = _parse_float(liq.get("p", liq.get("price")))
        size = _parse_float(liq.get("v", liq.get("size")))
        notional = price * size if price is not None and size is not None else None
        self._put(("liq", {
            "exchange_ts": _fmt_dt(exchange),
            "batch_ts": _fmt_dt(_ms_to_dt(batch_ts_ms)),
            "received_ts": _fmt_dt(received),
            "symbol": symbol,
            "side": side,
            "price": price,
            "size": size,
            "notional_usdt": notional,
        }))

    def note_ticker(self, symbol: str, payload: dict) -> None:
        """Parsuje poza lockiem. Pod lockiem tylko zapis słownika, bez I/O."""
        sym = str(symbol or "").upper().replace(".P", "")
        if not sym or not isinstance(payload, dict):
            return
        updates: Dict[str, float] = {}
        for src, dst in _FIELD_MAP:
            if src not in payload:
                continue
            number = _parse_float(payload.get(src))
            if number is None:
                continue
            if src in _PRICE_SOURCES and number <= 0:
                continue
            updates[dst] = number
        if not updates:
            return
        with self._ticker_lock:
            state = self._ticker_state.get(sym)
            if state is None:
                state = {}
                self._ticker_state[sym] = state
            state.update(updates)
            state["_seen"] = True

    def flush_and_stop(self, timeout: float = SHUTDOWN_FLUSH_SEC) -> None:
        with self._lifecycle:
            if self._shutdown_done:
                return
            self._shutdown_done = True
        deadline = time.monotonic() + max(0.0, float(timeout))
        try:
            self._flush_until(deadline)
        except Exception as exc:
            logger.error("[LIQ-BQ] ERROR shutdown flush: %s", exc)
        self._stop.set()
        self._wake.set()
        try:
            self._flush_until(deadline)
        except Exception as exc:
            logger.error("[LIQ-BQ] ERROR shutdown flush: %s", exc)
        with self._queue_lock:
            self._closed = True
        self._maybe_log_dropped()
        remain = deadline - time.monotonic()
        for thread in (self._thread, self._sampler):
            if thread is None or not thread.is_alive():
                continue
            thread.join(timeout=max(0.0, remain))
            remain = deadline - time.monotonic()

    def _put(self, item: QueueItem) -> None:
        with self._queue_lock:
            if self._closed:
                return
            self._queue.append(item)
            overflow = len(self._queue) - self._max_rows
            if overflow > 0:
                for _ in range(overflow):
                    self._queue.popleft()
                self._dropped_since_log += overflow
            pending = len(self._queue)
        if pending >= self._flush_rows:
            self._wake.set()

    def _requeue_front(self, items: List[QueueItem]) -> None:
        if not items:
            return
        with self._queue_lock:
            for item in reversed(items):
                self._queue.appendleft(item)
            overflow = len(self._queue) - self._max_rows
            if overflow > 0:
                for _ in range(overflow):
                    self._queue.popleft()
                self._dropped_since_log += overflow

    def _pop(self, count: int) -> List[QueueItem]:
        with self._queue_lock:
            batch: List[QueueItem] = []
            while self._queue and len(batch) < count:
                batch.append(self._queue.popleft())
            return batch

    def _maybe_log_dropped(self) -> None:
        now = time.monotonic()
        with self._queue_lock:
            if self._dropped_since_log <= 0:
                return
            if self._last_drop_log is not None and now - self._last_drop_log < DROP_LOG_INTERVAL_SEC:
                return
            count = self._dropped_since_log
            self._dropped_since_log = 0
            self._last_drop_log = now
        logger.warning("[LIQ-BQ] DROPPED n=%s", count)

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(self._flush_interval)
            self._wake.clear()
            if self._stop.is_set():
                return
            try:
                self._flush_until(None)
            except Exception as exc:
                logger.error("[LIQ-BQ] ERROR %s", exc)
            self._maybe_log_dropped()

    def _sample_loop(self) -> None:
        while not self._stop.is_set():
            if self._stop.wait(self._ticker_interval):
                return
            try:
                self._sample_tickers()
            except Exception as exc:
                logger.error("[LIQ-BQ] ERROR ticker sample: %s", exc)

    def _sample_tickers(self) -> None:
        with self._ticker_lock:
            copied = []
            for sym, state in self._ticker_state.items():
                if not state.get("_seen"):
                    continue
                fields = {key: state.get(key) for key in _TICKER_COLUMNS}
                if any(value is not None for value in fields.values()):
                    copied.append((sym, fields))
        ts = _fmt_dt(datetime.now(timezone.utc))
        for sym, fields in copied:
            row = {"ts": ts, "symbol": sym}
            row.update(fields)
            self._put(("ticker", row))

    def _flush_until(self, deadline: Optional[float]) -> None:
        if deadline is not None and time.monotonic() >= deadline:
            return
        if deadline is None:
            acquired = self._flush_lock.acquire()
        else:
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                return
            acquired = self._flush_lock.acquire(timeout=timeout)
        if not acquired:
            logger.error("[LIQ-BQ] ERROR flush lock timeout")
            return
        try:
            while True:
                if deadline is not None and time.monotonic() >= deadline:
                    return
                batch = self._pop(self._flush_rows)
                if not batch:
                    return
                if not self._send(batch, deadline):
                    return
        finally:
            self._flush_lock.release()

    def _send(self, batch: List[QueueItem], deadline: Optional[float]) -> bool:
        groups: Dict[str, List[QueueItem]] = {"liq": [], "ticker": []}
        for item in batch:
            groups.setdefault(item[0], []).append(item)
        ok = True
        for kind, items in groups.items():
            if not items:
                continue
            if deadline is not None and time.monotonic() >= deadline:
                self._requeue_front(items)
                return False
            rows = [item[1] for item in items]
            try:
                errors = self._insert_rows(self.table_id(kind), rows, deadline)
            except Exception as exc:
                logger.error("[LIQ-BQ] ERROR %s", exc)
                self._requeue_front(items)
                ok = False
                continue
            if errors:
                logger.error("[LIQ-BQ] ERROR %s", errors)
                if _errors_mean_missing_table(errors):
                    self._requeue_front(items)
                ok = False
                continue
            logger.info("[LIQ-BQ] OK rows=%s table=%s", len(rows), self.table_id(kind).rsplit(".", 1)[-1])
        return ok

    def _insert_rows(self, table_id: str, rows: List[dict], deadline: Optional[float]) -> Any:
        if self._insert is not None:
            return self._insert(table_id, rows)
        client = self._ensure_client()
        if client is None:
            raise RuntimeError("BigQuery client unavailable")
        timeout = 5.0
        if deadline is not None:
            timeout = min(5.0, max(0.5, deadline - time.monotonic()))
        retry = _short_retry()
        if retry is None:
            return client.insert_rows_json(table_id, rows, timeout=timeout)
        return client.insert_rows_json(table_id, rows, timeout=timeout, retry=retry)

    def _ensure_client(self):
        if self._insert is not None:
            return None
        if self._client is not None or self._client_failed:
            return self._client
        try:
            from google.cloud import bigquery

            self._client = bigquery.Client(project=self._project)
        except Exception as exc:
            self._client_failed = True
            self._client = None
            raise RuntimeError(f"BigQuery client unavailable: {exc}") from exc
        return self._client


def _errors_mean_missing_table(errors: Any) -> bool:
    text = str(errors).lower().replace("_", "")
    return "notfound" in text or "not found" in text


def _short_retry():
    try:
        from google.api_core import retry as retry_mod

        return retry_mod.Retry(
            predicate=retry_mod.if_transient_error,
            initial=0.2,
            maximum=1.0,
            deadline=4.0,
        )
    except Exception:
        return None
