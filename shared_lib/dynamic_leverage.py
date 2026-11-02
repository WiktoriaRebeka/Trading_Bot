# shared_lib/dynamic_leverage.py
# Dźwignia pod stały target margin (MSI). Qty / risk bez zmian — tylko set-leverage.

from __future__ import annotations

import logging
import math
import os
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

CACHE_TTL_SEC = 6 * 3600  # 6 h, tylko RAM


def dynamic_leverage_enabled() -> bool:
    return str(os.environ.get("MSI_DYNAMIC_LEVERAGE", "false")).strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def target_margin_usdt() -> float:
    try:
        v = float(os.environ.get("MSI_TARGET_MARGIN_USDT", "10"))
    except (TypeError, ValueError):
        v = 10.0
    return v if v > 0 else 10.0


@dataclass(frozen=True)
class LeverageFilter:
    max_leverage: float
    leverage_step: float
    min_leverage: float = 1.0


@dataclass(frozen=True)
class RiskTier1:
    maintenance_margin: float  # rate, np. 0.0067
    mm_deduction: float = 0.0
    max_leverage: Optional[float] = None


@dataclass
class DynamicLeveragePlan:
    enabled: bool
    applied: bool
    leverage: Optional[float]
    max_leverage: Optional[float]
    position_value: float
    expected_margin: Optional[float]
    liq_price_est: Optional[float]
    leverage_capped_by_liq: bool
    skip_reason: Optional[str] = None
    raw_leverage_before_cap: Optional[float] = None

    def as_raw_context(self) -> Dict[str, Any]:
        if not self.enabled:
            return {}
        return {
            "leverage": self.leverage,
            "max_leverage": self.max_leverage,
            "position_value": round(self.position_value, 6) if self.position_value else None,
            "expected_margin": (
                round(self.expected_margin, 6) if self.expected_margin is not None else None
            ),
            "liq_price_est": (
                round(self.liq_price_est, 8) if self.liq_price_est is not None else None
            ),
            "leverage_capped_by_liq": bool(self.leverage_capped_by_liq),
            "leverage_applied": bool(self.applied),
            "leverage_skip_reason": self.skip_reason,
            "raw_leverage_before_cap": self.raw_leverage_before_cap,
        }


# --- in-memory caches (symbol → (expires_at, value)) ---
_lev_cache: Dict[str, Tuple[float, LeverageFilter]] = {}
_risk_cache: Dict[str, Tuple[float, RiskTier1]] = {}


def clear_dynamic_leverage_caches() -> None:
    _lev_cache.clear()
    _risk_cache.clear()


def _norm_sym(symbol: str) -> str:
    return str(symbol).upper().replace(".P", "")


def ceil_to_leverage_step(value: float, step: float, *, min_lev: float = 1.0) -> float:
    """ceil(value) do wielokrotności step, nie poniżej min_lev."""
    if value <= min_lev:
        return float(min_lev)
    if step <= 0:
        return float(math.ceil(value - 1e-12))
    n = math.ceil(value / step - 1e-12)
    out = n * step
    # obetnij szum float (np. 45.5100000002)
    decimals = max(0, min(8, len(str(step).rstrip("0").split(".")[-1]) if "." in str(step) else 0))
    out = round(out, decimals) if decimals else float(int(round(out)))
    return max(float(min_lev), out)


def step_down_leverage(lev: float, step: float, *, min_lev: float = 1.0) -> float:
    if step <= 0:
        nxt = math.floor(lev - 1e-12)
        return float(max(min_lev, nxt))
    decimals = max(0, min(8, len(str(step).rstrip("0").split(".")[-1]) if "." in str(step) else 0))
    nxt = round(lev - step, decimals) if decimals else float(int(round(lev - step)))
    # wyrównaj do siatki step
    n = math.floor(nxt / step + 1e-12)
    nxt = round(n * step, decimals) if decimals else float(n * step)
    return float(max(min_lev, nxt))


def estimate_isolated_liq_price(
    *,
    entry: float,
    qty: float,
    leverage: float,
    is_long: bool,
    mm_rate: float,
    mm_deduction: float = 0.0,
) -> Optional[float]:
    """
    Bybit UTA Isolated (extra margin=0):
      Long:  [(E·Q) − (E·Q)/L − MM_ded] / [Q − Q·MMR]
      Short: [(E·Q) + (E·Q)/L + MM_ded] / [Q + Q·MMR]
    """
    if entry <= 0 or qty <= 0 or leverage <= 0:
        return None
    if mm_rate < 0 or mm_rate >= 1:
        return None
    notional = entry * qty
    im = notional / leverage
    if is_long:
        den = qty * (1.0 - mm_rate)
        if den <= 0:
            return None
        return (notional - im - mm_deduction) / den
    den = qty * (1.0 + mm_rate)
    if den <= 0:
        return None
    return (notional + im + mm_deduction) / den


def liq_distance_ok(
    *,
    entry: float,
    sl: float,
    liq: float,
    is_long: bool,
    min_ratio: float = 2.0,
) -> bool:
    """Odległość entry→liq ≥ min_ratio × entry→SL; likwidacja ZA SL."""
    sl_dist = abs(entry - sl)
    if sl_dist <= 0 or entry <= 0:
        return False
    if is_long:
        if liq >= entry:
            return False
        # musi być poniżej SL (dalej od entry)
        if liq > sl:
            return False
        return (entry - liq) >= min_ratio * sl_dist
    if liq <= entry:
        return False
    if liq < sl:
        return False
    return (liq - entry) >= min_ratio * sl_dist


def compute_leverage_for_margin(
    *,
    qty: float,
    entry: float,
    sl: float,
    is_long: bool,
    target_margin: float,
    lev_filter: LeverageFilter,
    risk: RiskTier1,
) -> Tuple[float, float, Optional[float], bool, float]:
    """
    Zwraca (leverage, position_value, liq_est, capped_by_liq, raw_before_cap).
    """
    position_value = float(qty) * float(entry)
    raw = position_value / float(target_margin) if target_margin > 0 else 1.0
    lev = ceil_to_leverage_step(
        raw, lev_filter.leverage_step, min_lev=lev_filter.min_leverage
    )
    max_cap = min(float(lev_filter.max_leverage), float(risk.max_leverage or lev_filter.max_leverage))
    if lev > max_cap:
        lev = ceil_to_leverage_step(
            max_cap, lev_filter.leverage_step, min_lev=lev_filter.min_leverage
        )
        # jeśli ceil wyszedł powyżej max — ściąć w dół do max na siatce
        if lev > max_cap:
            lev = step_down_leverage(
                lev, lev_filter.leverage_step, min_lev=lev_filter.min_leverage
            )
            while lev > max_cap and lev > lev_filter.min_leverage:
                nxt = step_down_leverage(
                    lev, lev_filter.leverage_step, min_lev=lev_filter.min_leverage
                )
                if nxt >= lev:
                    break
                lev = nxt

    raw_before_cap = lev
    capped = False
    liq: Optional[float] = None

    while True:
        liq = estimate_isolated_liq_price(
            entry=entry,
            qty=qty,
            leverage=lev,
            is_long=is_long,
            mm_rate=risk.maintenance_margin,
            mm_deduction=risk.mm_deduction,
        )
        if liq is not None and liq_distance_ok(
            entry=entry, sl=sl, liq=liq, is_long=is_long, min_ratio=2.0
        ):
            break
        if lev <= lev_filter.min_leverage + 1e-12:
            capped = True
            break
        nxt = step_down_leverage(
            lev, lev_filter.leverage_step, min_lev=lev_filter.min_leverage
        )
        if nxt >= lev - 1e-12:
            capped = True
            break
        lev = nxt
        capped = True

    return lev, position_value, liq, capped, raw_before_cap


def get_cached_leverage_filter(
    symbol: str,
    fetcher: Callable[[str], Optional[LeverageFilter]],
) -> Optional[LeverageFilter]:
    sym = _norm_sym(symbol)
    now = time.time()
    hit = _lev_cache.get(sym)
    if hit and hit[0] > now:
        return hit[1]
    try:
        got = fetcher(sym)
    except Exception as e:
        logger.warning("[DYN-LEV] instruments-info fetch failed %s: %s", sym, e)
        got = None
    if got is not None:
        _lev_cache[sym] = (now + CACHE_TTL_SEC, got)
        return got
    if hit:
        logger.warning(
            "[DYN-LEV] %s instruments-info unavailable — używam cached maxLeverage=%.4g",
            sym,
            hit[1].max_leverage,
        )
        return hit[1]
    return None


def get_cached_risk_tier1(
    symbol: str,
    fetcher: Callable[[str], Optional[RiskTier1]],
) -> Optional[RiskTier1]:
    sym = _norm_sym(symbol)
    now = time.time()
    hit = _risk_cache.get(sym)
    if hit and hit[0] > now:
        return hit[1]
    try:
        got = fetcher(sym)
    except Exception as e:
        logger.warning("[DYN-LEV] risk-limit fetch failed %s: %s", sym, e)
        got = None
    if got is not None:
        _risk_cache[sym] = (now + CACHE_TTL_SEC, got)
        return got
    if hit:
        logger.warning(
            "[DYN-LEV] %s risk-limit unavailable — używam cached MMR=%.6g",
            sym,
            hit[1].maintenance_margin,
        )
        return hit[1]
    return None


def build_plan_or_skip(
    *,
    qty: float,
    entry: float,
    sl: float,
    is_long: bool,
    lev_filter: Optional[LeverageFilter],
    risk: Optional[RiskTier1],
    target_margin: Optional[float] = None,
) -> DynamicLeveragePlan:
    position_value = float(qty) * float(entry)
    tm = float(target_margin if target_margin is not None else target_margin_usdt())
    if lev_filter is None or risk is None:
        return DynamicLeveragePlan(
            enabled=True,
            applied=False,
            leverage=None,
            max_leverage=lev_filter.max_leverage if lev_filter else None,
            position_value=position_value,
            expected_margin=None,
            liq_price_est=None,
            leverage_capped_by_liq=False,
            skip_reason="missing_leverage_or_risk_meta",
        )
    lev, pv, liq, capped, raw_before = compute_leverage_for_margin(
        qty=qty,
        entry=entry,
        sl=sl,
        is_long=is_long,
        target_margin=tm,
        lev_filter=lev_filter,
        risk=risk,
    )
    if capped and raw_before != lev:
        logger.warning(
            "[DYN-LEV] leverage obniżony przez bezpiecznik likwidacji: %.4g → %.4g "
            "(entry=%s sl=%s liq_est=%s)",
            raw_before,
            lev,
            entry,
            sl,
            liq,
        )
    expected_margin = pv / lev if lev > 0 else None
    return DynamicLeveragePlan(
        enabled=True,
        applied=False,  # ustawiane po udanym set-leverage
        leverage=lev,
        max_leverage=lev_filter.max_leverage,
        position_value=pv,
        expected_margin=expected_margin,
        liq_price_est=liq,
        leverage_capped_by_liq=bool(capped and raw_before != lev),
        skip_reason=None,
        raw_leverage_before_cap=raw_before,
    )
