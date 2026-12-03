#!/usr/bin/env python3
"""Kolejka zapisu likwidacji: limit, odrzucanie, błąd BQ bez wyjątku na zewnątrz."""

import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from orderflow_engine.liq_bq_logger import LiqBqLogger


class _Lines(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


def _logger():
    log = logging.getLogger("orderflow_engine.liq_bq_logger")
    handler = _Lines()
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    return log, handler


def _liq(symbol="BTCUSDT", side="Buy", size="1.5", price="100"):
    return {"s": symbol, "S": side, "v": size, "p": price, "T": 1700000000000}


def test_queue_drops_oldest_and_logs_once_a_minute():
    log, handler = _logger()
    try:
        writer = LiqBqLogger(insert_fn=lambda _t, _r: [], max_rows=3, flush_rows=1000)
        for i in range(5):
            writer.enqueue_liquidation(_liq(symbol=f"S{i}USDT"), 1700000000000)
        assert [item[1]["symbol"] for item in writer._queue] == ["S2USDT", "S3USDT", "S4USDT"]
        writer._maybe_log_dropped()
        dropped = [line for line in handler.lines if line.startswith("[LIQ-BQ] DROPPED")]
        assert dropped == ["[LIQ-BQ] DROPPED n=2"], dropped
        for i in range(5, 8):
            writer.enqueue_liquidation(_liq(symbol=f"S{i}USDT"), 1700000000000)
        writer._maybe_log_dropped()
        dropped = [line for line in handler.lines if line.startswith("[LIQ-BQ] DROPPED")]
        assert dropped == ["[LIQ-BQ] DROPPED n=2"], dropped
        assert [item[1]["symbol"] for item in writer._queue] == ["S5USDT", "S6USDT", "S7USDT"]
        writer._last_drop_log = time.monotonic() - 61
        writer._maybe_log_dropped()
        dropped = [line for line in handler.lines if line.startswith("[LIQ-BQ] DROPPED")]
        assert dropped[-1] == "[LIQ-BQ] DROPPED n=3", dropped
    finally:
        log.removeHandler(handler)


def test_missing_table_is_logged_and_does_not_raise():
    log, handler = _logger()
    try:
        def _missing(_table, _rows):
            raise RuntimeError("Not found: Table trading_analytics.liquidation_stream")

        writer = LiqBqLogger(insert_fn=_missing, max_rows=10, flush_rows=100)
        writer.enqueue_liquidation(_liq(), 1700000001000)
        writer._flush_until(None)
        assert any(line.startswith("[LIQ-BQ] ERROR") and "Not found" in line for line in handler.lines)
        assert len(writer._queue) == 1
        writer.enqueue_liquidation({"S": "Sell", "v": "2", "p": "3", "T": 1700000002000}, None, "ethusdt")
        row = writer._queue[-1][1]
        assert row["symbol"] == "ETHUSDT"
        assert row["side"] == "Sell"
        assert row["notional_usdt"] == 6
        assert row["batch_ts"] is None
    finally:
        log.removeHandler(handler)


def test_row_errors_do_not_requeue_or_escape():
    seen = []

    def _errors(table, rows):
        seen.append((table, rows))
        return [{"reason": "invalid"}]

    writer = LiqBqLogger(insert_fn=_errors, max_rows=10, flush_rows=100)
    writer.enqueue_liquidation(_liq(side="Sell", size="2", price="5"), 1700000000000)
    writer._flush_until(None)
    assert len(writer._queue) == 0
    assert seen[0][1][0]["side"] == "Sell"
    assert seen[0][1][0]["notional_usdt"] == 10
    assert seen[0][0].endswith(".liquidation_stream")

    def _absent(_table, _rows):
        return [{"reason": "notFound", "message": "Not found: Table liquidation_stream"}]

    again = LiqBqLogger(insert_fn=_absent, max_rows=10, flush_rows=100)
    again.enqueue_liquidation(_liq(symbol="ETHUSDT"), 1700000000000)
    again._flush_until(None)
    assert len(again._queue) == 1
    assert again._queue[0][1]["symbol"] == "ETHUSDT"


def test_ticker_merge_and_sample():
    seen = []
    writer = LiqBqLogger(insert_fn=lambda table, rows: seen.append((table, rows)) or [], max_rows=10, flush_rows=100)
    writer.note_ticker("btcusdt", {"fundingRate": "0", "markPrice": "0", "openInterest": "12.5", "bid1Price": "99"})
    writer.note_ticker("BTCUSDT", {"markPrice": "101.5", "ask1Price": "102"})
    writer._sample_tickers()
    writer._flush_until(None)
    row = seen[0][1][0]
    assert seen[0][0].endswith(".ticker_snapshots")
    assert row["symbol"] == "BTCUSDT"
    assert row["funding_rate"] == 0.0
    assert row["open_interest"] == 12.5
    assert row["mark_price"] == 101.5
    assert row["best_bid"] == 99.0
    assert row["best_ask"] == 102.0
    assert row["open_interest_value"] is None
    assert row["index_price"] is None


def test_shutdown_flushes_once():
    seen = []
    writer = LiqBqLogger(
        insert_fn=lambda table, rows: seen.append(rows) or [],
        max_rows=10,
        flush_rows=100,
        flush_interval=60,
        ticker_interval=60,
    )
    writer.start()
    writer.enqueue_liquidation(_liq(), 1700000000000)
    writer.flush_and_stop(2.0)
    writer.flush_and_stop(2.0)
    assert len(seen) == 1
    assert seen[0][0]["symbol"] == "BTCUSDT"
    assert writer._thread is not None and not writer._thread.is_alive()


if __name__ == "__main__":
    test_queue_drops_oldest_and_logs_once_a_minute()
    test_missing_table_is_logged_and_does_not_raise()
    test_row_errors_do_not_requeue_or_escape()
    test_ticker_merge_and_sample()
    test_shutdown_flushes_once()
    print("OK — test_liq_bq_logger")
