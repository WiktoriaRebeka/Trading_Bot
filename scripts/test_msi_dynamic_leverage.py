#!/usr/bin/env python3
"""Testy dźwigni pod stały margin (MSI_TARGET_MARGIN_USDT). Bez sieci / Bybit."""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shared_lib.dynamic_leverage import (  # noqa: E402
    LeverageFilter,
    RiskTier1,
    build_plan_or_skip,
    ceil_to_leverage_step,
    clear_dynamic_leverage_caches,
    compute_leverage_for_margin,
    dynamic_leverage_enabled,
    estimate_isolated_liq_price,
    liq_distance_ok,
)
from shared_lib.risk_manager import calculate_position_size  # noqa: E402
from bot_service.msi_dynamic_leverage import apply_dynamic_leverage_before_order  # noqa: E402


HYPE_FILTER = LeverageFilter(max_leverage=75.0, leverage_step=0.01, min_leverage=1.0)
HYPE_RISK = RiskTier1(maintenance_margin=0.0067, mm_deduction=0.0, max_leverage=75.0)


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def test_qty_independent_of_leverage() -> None:
    """risk_manager.calculate_position_size nie bierze dźwigni."""
    import inspect

    sig = inspect.signature(calculate_position_size)
    _assert("leverage" not in sig.parameters, "qty NIE może zależeć od leverage")
    q = calculate_position_size(2.5, 76.474, 76.15, "0.01")
    _assert(q is not None and q > 0, "qty policzone")
    print(f"OK  qty niezależne od dźwigni (sample qty={q})")


def test_hype_example() -> None:
    entry, sl, qty = 76.474, 76.15, 5.95
    lev, pv, liq, capped, raw = compute_leverage_for_margin(
        qty=qty,
        entry=entry,
        sl=sl,
        is_long=True,
        target_margin=10.0,
        lev_filter=HYPE_FILTER,
        risk=HYPE_RISK,
    )
    _assert(abs(pv - 455.0203) < 0.01, f"value≈455 got {pv}")
    _assert(44.5 <= lev <= 46.0, f"lev≈45–46 got {lev}")
    _assert(liq is not None and liq < sl, f"liq poniżej SL: liq={liq} sl={sl}")
    _assert(
        liq_distance_ok(entry=entry, sl=sl, liq=liq, is_long=True),
        "bezpiecznik: entry→liq ≥ 2× entry→SL",
    )
    margin = pv / lev
    _assert(9.5 <= margin <= 10.5, f"margin≈10 got {margin}")
    _assert(not capped or raw == lev, "HYPE nie powinien wymagać obniżenia")
    print(f"OK  HYPE LONG lev={lev} margin={margin:.2f} liq={liq:.4f} (<SL {sl})")


def test_narrow_zone_hits_max_or_cap() -> None:
    # wartość ~900 → raw 90x > max 75 → lev=max lub niżej przez liq
    entry, qty = 100.0, 9.0  # value=900
    sl = entry * (1 - 0.002)  # 0.2% strefa
    lev, pv, liq, capped, raw = compute_leverage_for_margin(
        qty=qty,
        entry=entry,
        sl=sl,
        is_long=True,
        target_margin=10.0,
        lev_filter=HYPE_FILTER,
        risk=HYPE_RISK,
    )
    _assert(abs(pv - 900) < 1e-6, f"value 900 got {pv}")
    _assert(lev <= 75.0 + 1e-9, f"lev≤max got {lev}")
    margin = pv / lev
    _assert(margin >= 10.0 - 1e-6, f"margin≥10 gdy capped max OK got {margin}")
    print(
        f"OK  wąska 0.2% value={pv:.0f} lev={lev} margin={margin:.2f} "
        f"capped_by_liq={capped and raw != lev} liq={liq}"
    )


def test_wide_zone_approx_17x() -> None:
    entry, qty = 100.0, 1.7  # value=170 → 17x
    sl = entry * (1 - 0.015)
    lev, pv, liq, capped, raw = compute_leverage_for_margin(
        qty=qty,
        entry=entry,
        sl=sl,
        is_long=True,
        target_margin=10.0,
        lev_filter=HYPE_FILTER,
        risk=HYPE_RISK,
    )
    _assert(abs(pv - 170) < 1e-9, f"value 170 got {pv}")
    _assert(16.5 <= lev <= 17.5, f"lev≈17 got {lev}")
    print(f"OK  szeroka 1.5% lev={lev} value={pv} liq={liq}")


def test_short_symmetric() -> None:
    entry, sl, qty = 76.474, 76.474 + (76.474 - 76.15), 5.95  # SL powyżej
    lev, pv, liq, capped, raw = compute_leverage_for_margin(
        qty=qty,
        entry=entry,
        sl=sl,
        is_long=False,
        target_margin=10.0,
        lev_filter=HYPE_FILTER,
        risk=HYPE_RISK,
    )
    _assert(44.5 <= lev <= 46.0, f"SHORT lev≈45 got {lev}")
    _assert(liq is not None and liq > sl, f"liq powyżej SL: {liq} vs {sl}")
    _assert(liq_distance_ok(entry=entry, sl=sl, liq=liq, is_long=False), "SHORT liq OK")
    print(f"OK  SHORT lev={lev} liq={liq:.4f} (>SL {sl:.4f})")


def test_api_unavailable_keeps_current_leverage() -> None:
    clear_dynamic_leverage_caches()
    os.environ["MSI_DYNAMIC_LEVERAGE"] = "true"
    os.environ["MSI_TARGET_MARGIN_USDT"] = "10"
    ex = MagicMock()
    ex.fetch_leverage_filter.return_value = None
    ex.fetch_risk_tier1.return_value = None
    plan = apply_dynamic_leverage_before_order(
        ex, symbol="HYPEUSDT", qty=5.95, entry=76.474, sl=76.15, is_long=True, event_id="t1"
    )
    _assert(plan.enabled and not plan.applied, "nie aplikuj bez meta")
    _assert(plan.leverage is None, "brak lev")
    _assert(plan.skip_reason == "missing_leverage_or_risk_meta", plan.skip_reason)
    ex.set_leverage.assert_not_called()
    print("OK  API maxLeverage niedostępne → brak set-leverage, zlecenie nieblokowane")


def test_disabled_no_set_leverage() -> None:
    clear_dynamic_leverage_caches()
    os.environ["MSI_DYNAMIC_LEVERAGE"] = "false"
    ex = MagicMock()
    plan = apply_dynamic_leverage_before_order(
        ex, symbol="HYPEUSDT", qty=5.95, entry=76.474, sl=76.15, is_long=True, event_id="t2"
    )
    _assert(not plan.enabled, "disabled")
    _assert(plan.as_raw_context() == {}, "brak pól w raw_context gdy off")
    ex.fetch_leverage_filter.assert_not_called()
    ex.set_leverage.assert_not_called()
    print("OK  MSI_DYNAMIC_LEVERAGE=false → zero wywołań set-leverage")


def test_supersede_order_cancel_before_set_leverage() -> None:
    """
    Przy supersede: cancel starego Limitu → set-leverage → place nowego.
    handle_msi_ob_limit_signal: _cancel_superseded_msi_limits (L854)
    potem _place_msi_limit_gtc → apply_dynamic_leverage (set-leverage) → place_order.
    """
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "bot_service" / "msi_order_handler.py").read_text(
        encoding="utf-8"
    )
    i_def_place = src.find("async def _place_msi_limit_gtc")
    i_cancel = src.find("n_cancelled = await _cancel_superseded_msi_limits")
    # pierwsze wywołanie place zaraz po cancel w handle_msi_ob_limit_signal
    i_place_call = src.find(
        "await _place_msi_limit_gtc(executor, prepared, market_features=mf)",
        i_cancel,
    )
    # apply_dynamic… wewnątrz ciała _place_msi_limit_gtc (nie import na górze)
    i_set_lev = src.find("apply_dynamic_leverage_before_order", i_def_place)
    i_place_order = src.find("return await executor.place_order(", i_def_place)
    _assert(
        min(i_def_place, i_cancel, i_place_call, i_set_lev, i_place_order) > 0,
        "anchors",
    )
    _assert(i_cancel < i_place_call, "cancel przed wywołaniem _place_msi_limit_gtc")
    _assert(
        i_def_place < i_set_lev < i_place_order,
        "set-lev wewnątrz place_gtc przed order/create",
    )
    # Runtime order: mock call sequence cancel → set_leverage → place_order
    clear_dynamic_leverage_caches()
    os.environ["MSI_DYNAMIC_LEVERAGE"] = "true"
    os.environ["MSI_TARGET_MARGIN_USDT"] = "10"
    seq: List[str] = []

    class FakeEx:
        def fetch_leverage_filter(self, symbol: str):
            return {"min_leverage": 1.0, "max_leverage": 75.0, "leverage_step": 0.01}

        def fetch_risk_tier1(self, symbol: str):
            return {"maintenance_margin": 0.0067, "mm_deduction": 0.0, "max_leverage": 75.0}

        def set_leverage(self, symbol: str, leverage: float) -> bool:
            seq.append(f"set_leverage:{leverage}")
            return True

        def place_order_sync(self, *a, **k):
            seq.append("place_order")
            return {"orderId": "x"}

    # Symulacja supersede: najpierw „cancel”, potem apply (set-lev), potem place
    seq.append("cancel_superseded")
    apply_dynamic_leverage_before_order(
        FakeEx(),
        symbol="HYPEUSDT",
        qty=5.95,
        entry=76.474,
        sl=76.15,
        is_long=True,
        event_id="ord",
    )
    seq.append("place_order")
    _assert(seq[0] == "cancel_superseded", seq)
    _assert(seq[1].startswith("set_leverage:"), seq)
    _assert(seq[2] == "place_order", seq)
    print(f"OK  kolejność supersede: {seq}")


def test_set_leverage_called_when_enabled() -> None:
    clear_dynamic_leverage_caches()
    os.environ["MSI_DYNAMIC_LEVERAGE"] = "true"
    os.environ["MSI_TARGET_MARGIN_USDT"] = "10"
    ex = MagicMock()
    ex.fetch_leverage_filter.return_value = {
        "min_leverage": 1.0,
        "max_leverage": 75.0,
        "leverage_step": 0.01,
    }
    ex.fetch_risk_tier1.return_value = {
        "maintenance_margin": 0.0067,
        "mm_deduction": 0.0,
        "max_leverage": 75.0,
    }
    ex.set_leverage.return_value = True
    plan = apply_dynamic_leverage_before_order(
        ex, symbol="HYPEUSDT", qty=5.95, entry=76.474, sl=76.15, is_long=True, event_id="t3"
    )
    _assert(plan.applied, "applied")
    _assert(plan.leverage is not None and 44.5 <= plan.leverage <= 46, plan.leverage)
    ex.set_leverage.assert_called_once()
    ctx = plan.as_raw_context()
    for k in (
        "leverage",
        "max_leverage",
        "position_value",
        "expected_margin",
        "liq_price_est",
        "leverage_capped_by_liq",
    ):
        _assert(k in ctx, f"raw_context ma {k}")
    print(f"OK  set-leverage wywołane lev={plan.leverage} ctx_keys={sorted(ctx)}")


def test_ceil_step() -> None:
    _assert(ceil_to_leverage_step(45.502, 0.01) == 45.51, "ceil 45.502→45.51")
    _assert(ceil_to_leverage_step(17.0, 0.01) == 17.0, "exact")
    _assert(ceil_to_leverage_step(0.5, 0.01) == 1.0, "min 1")
    print("OK  ceil_to_leverage_step")


def test_liq_formula_sanity() -> None:
    liq = estimate_isolated_liq_price(
        entry=100.0, qty=1.0, leverage=10.0, is_long=True, mm_rate=0.005
    )
    # ≈ 100*(1-0.1)/(1-0.005) = 90/0.995 ≈ 90.45
    _assert(liq is not None and 90.0 < liq < 91.0, f"liq≈90.45 got {liq}")
    print(f"OK  liq formula LONG 10x → {liq:.4f}")


def main() -> int:
    tests = [
        test_qty_independent_of_leverage,
        test_ceil_step,
        test_liq_formula_sanity,
        test_hype_example,
        test_narrow_zone_hits_max_or_cap,
        test_wide_zone_approx_17x,
        test_short_symmetric,
        test_api_unavailable_keeps_current_leverage,
        test_disabled_no_set_leverage,
        test_set_leverage_called_when_enabled,
        test_supersede_order_cancel_before_set_leverage,
    ]
    for t in tests:
        t()
    print("\nWszystkie testy dynamic leverage PASS.")
    return 0


if __name__ == "__main__":
    # domyślnie wyłączone w procesie testu poza przypadkami, które ustawiają env
    os.environ.setdefault("MSI_DYNAMIC_LEVERAGE", "false")
    sys.exit(main())
