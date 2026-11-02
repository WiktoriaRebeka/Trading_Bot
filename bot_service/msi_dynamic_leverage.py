# bot_service/msi_dynamic_leverage.py
# Przed place_order MSI: wylicz dźwignię pod target margin i wywołaj set-leverage.

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional

from shared_lib.dynamic_leverage import (
    DynamicLeveragePlan,
    LeverageFilter,
    RiskTier1,
    build_plan_or_skip,
    dynamic_leverage_enabled,
    get_cached_leverage_filter,
    get_cached_risk_tier1,
    target_margin_usdt,
)

if TYPE_CHECKING:
    from bot_service.bybit_executor import BybitExecutor

logger = logging.getLogger(__name__)


def _fetch_filter(executor: "BybitExecutor", symbol: str) -> Optional[LeverageFilter]:
    raw = executor.fetch_leverage_filter(symbol)
    if not raw:
        return None
    return LeverageFilter(
        max_leverage=float(raw["max_leverage"]),
        leverage_step=float(raw["leverage_step"]),
        min_leverage=float(raw.get("min_leverage", 1) or 1),
    )


def _fetch_risk(executor: "BybitExecutor", symbol: str) -> Optional[RiskTier1]:
    raw = executor.fetch_risk_tier1(symbol)
    if not raw:
        return None
    return RiskTier1(
        maintenance_margin=float(raw["maintenance_margin"]),
        mm_deduction=float(raw.get("mm_deduction") or 0),
        max_leverage=raw.get("max_leverage"),
    )


def apply_dynamic_leverage_before_order(
    executor: "BybitExecutor",
    *,
    symbol: str,
    qty: float,
    entry: float,
    sl: float,
    is_long: bool,
    event_id: str = "",
) -> DynamicLeveragePlan:
    """
    Gdy MSI_DYNAMIC_LEVERAGE=false → plan.enabled=False (brak set-leverage).
    Gdy brak maxLeverage/MMR → WARNING, applied=False, zlecenie bez zmiany dźwigni.
    Błąd set-leverage (≠110043) → WARNING, applied=False, zlecenie idzie dalej.
    """
    if not dynamic_leverage_enabled():
        return DynamicLeveragePlan(
            enabled=False,
            applied=False,
            leverage=None,
            max_leverage=None,
            position_value=float(qty) * float(entry),
            expected_margin=None,
            liq_price_est=None,
            leverage_capped_by_liq=False,
            skip_reason="disabled",
        )

    lev_filter = get_cached_leverage_filter(
        symbol, lambda s: _fetch_filter(executor, s)
    )
    risk = get_cached_risk_tier1(symbol, lambda s: _fetch_risk(executor, s))

    if lev_filter is None or risk is None:
        logger.warning(
            "[DYN-LEV] %s event=%s brak maxLeverage/MMR (filter=%s risk=%s) — "
            "zostawiam obecną dźwignię, nie blokuję zlecenia",
            symbol,
            event_id,
            bool(lev_filter),
            bool(risk),
        )
        return DynamicLeveragePlan(
            enabled=True,
            applied=False,
            leverage=None,
            max_leverage=lev_filter.max_leverage if lev_filter else None,
            position_value=float(qty) * float(entry),
            expected_margin=None,
            liq_price_est=None,
            leverage_capped_by_liq=False,
            skip_reason="missing_leverage_or_risk_meta",
        )

    plan = build_plan_or_skip(
        qty=qty,
        entry=entry,
        sl=sl,
        is_long=is_long,
        lev_filter=lev_filter,
        risk=risk,
        target_margin=target_margin_usdt(),
    )
    assert plan.leverage is not None

    logger.info(
        "[DYN-LEV] %s event=%s value=%.2f target_margin=%.2f → lev=%s "
        "(max=%s capped_by_liq=%s liq_est=%s expected_margin=%.2f)",
        symbol,
        event_id,
        plan.position_value,
        target_margin_usdt(),
        plan.leverage,
        plan.max_leverage,
        plan.leverage_capped_by_liq,
        plan.liq_price_est,
        plan.expected_margin or 0.0,
    )

    ok = executor.set_leverage(symbol, float(plan.leverage))
    plan.applied = bool(ok)
    if not ok:
        plan.skip_reason = "set_leverage_failed"
    return plan
