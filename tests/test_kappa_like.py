from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pytest

from backtest.data import HistoricalDataset, OptionQuoteRow, OptionSpec, UnderlyingBarRow
from backtest.kappa_like import (
    KappaLikeConfig,
    NS,
    IST,
    option_fee_usd,
    quantity_for_risk_budget,
    run_backtest,
    select_iron_condor_legs,
)


def ns(day: date, clock: time) -> int:
    return int(datetime.combine(day, clock, tzinfo=IST).astimezone(timezone.utc).timestamp() * NS)


def option(
    day: date,
    strike: float,
    option_type: str,
    *,
    contract_value: float = 1.0,
    minimum: float = 1.0,
    step: float = 1.0,
) -> OptionSpec:
    suffix = "CE" if option_type == "CE" else "PE"
    symbol = f"BTC-{day:%y%m%d}-{strike:g}-{suffix}"
    return OptionSpec(
        symbol=symbol,
        source_symbol=symbol,
        expiry=day.isoformat(),
        strike=strike,
        option_type=option_type,
        activation_ns=ns(day, time(0, 0)),
        expiration_ns=ns(day, time(17, 30)),
        price_precision=2,
        size_precision=3,
        price_increment=0.1,
        size_increment=step,
        lot_size=step,
        min_quantity=minimum,
        contract_value=contract_value,
    )


def quote(
    timestamp: int,
    symbol: str,
    bid: float,
    ask: float,
) -> OptionQuoteRow:
    return OptionQuoteRow(
        timestamp_ns=timestamp,
        symbol=symbol,
        bid=bid,
        ask=ask,
        bid_size=100.0,
        ask_size=100.0,
        volume=100.0,
        open_interest=1000.0,
    )


def config(day: date) -> KappaLikeConfig:
    return KappaLikeConfig(
        start_date=day,
        end_date=day + timedelta(days=1),
        archive_directory=Path("unused-in-unit-test"),
        initial_capital_usd=100.0,
        entry_time_ist=time(16, 0),
        short_otm_percent=0.5,
        wing_width_percent=5.0,
        profit_take_fraction=0.5,
        stop_loss_credit_multiple=2.0,
        close_before_expiry_seconds=60,
        max_entry_quote_delay_seconds=60,
        max_quote_age_seconds=120,
        risk_per_trade_fraction=0.02,
        slippage_ticks=0,
        fee_notional_rate=0.0001,
        fee_premium_cap_rate=0.035,
        gst_rate=0.18,
    )


def test_selects_same_day_otm_short_legs_and_protective_wings() -> None:
    day = date(2026, 12, 20)
    entry = ns(day, time(16, 0))
    options = [
        option(day, 101, "CE", contract_value=0.5),
        option(day, 106, "CE", contract_value=0.5),
        option(day, 99, "PE", contract_value=0.5),
        option(day, 94, "PE", contract_value=0.5),
        option(day + timedelta(days=1), 90, "CE"),
    ]

    legs = select_iron_condor_legs(
        options,
        spot=100.0,
        entry_ns=entry,
        short_otm_percent=0.5,
        wing_width_percent=5.0,
    )

    assert legs is not None
    assert legs["short_call"].strike == 101
    assert legs["long_call"].strike == 106
    assert legs["short_put"].strike == 99
    assert legs["long_put"].strike == 94
    assert len({leg.expiration_ns for leg in legs.values()}) == 1


def test_refuses_same_day_condor_when_a_protective_wing_is_missing() -> None:
    day = date(2026, 12, 20)
    entry = ns(day, time(16, 0))
    options = [
        option(day, 101, "CE"),
        option(day, 99, "PE"),
        option(day, 94, "PE"),
    ]
    assert select_iron_condor_legs(
        options,
        spot=100.0,
        entry_ns=entry,
        short_otm_percent=0.5,
        wing_width_percent=5.0,
    ) is None


def test_option_fee_uses_notional_cap_and_gst() -> None:
    fee = option_fee_usd(
        spot=100.0,
        premium=10.0,
        quantity=1.0,
        contract_value=1.0,
        notional_rate=0.0001,
        premium_cap_rate=0.035,
        gst_rate=0.18,
    )
    assert fee == pytest.approx(0.0118)


def test_quantity_respects_step_and_risk_budget() -> None:
    day = date(2026, 12, 20)
    legs = [
        option(day, 101, "CE", minimum=0.1, step=0.1),
        option(day, 106, "CE", minimum=0.1, step=0.1),
        option(day, 99, "PE", minimum=0.1, step=0.1),
        option(day, 94, "PE", minimum=0.1, step=0.1),
    ]
    quantity = quantity_for_risk_budget(
        risk_budget_usd=10.0,
        max_loss_per_unit_usd=3.0,
        options=legs,
    )
    assert quantity == 3.3
    assert quantity * 3.0 <= 10.0


def test_rejects_trade_when_exchange_minimum_breaks_risk_budget() -> None:
    day = date(2026, 12, 20)
    legs = [
        option(day, 101, "CE", minimum=5.0, step=1.0),
        option(day, 106, "CE", minimum=5.0, step=1.0),
        option(day, 99, "PE", minimum=5.0, step=1.0),
        option(day, 94, "PE", minimum=5.0, step=1.0),
    ]
    assert quantity_for_risk_budget(
        risk_budget_usd=4.0,
        max_loss_per_unit_usd=1.0,
        options=legs,
    ) == 0.0


def test_full_replay_takes_profit_from_asof_bbo_and_charges_both_sides() -> None:
    day = date(2026, 12, 20)
    entry = ns(day, time(16, 0))
    exit_time = ns(day, time(16, 5))
    legs = [
        option(day, 101, "CE", contract_value=0.5),
        option(day, 106, "CE", contract_value=0.5),
        option(day, 99, "PE", contract_value=0.5),
        option(day, 94, "PE", contract_value=0.5),
    ]

    quotes = []
    entry_prices = {
        legs[0].symbol: (2.0, 2.1),
        legs[1].symbol: (0.4, 0.5),
        legs[2].symbol: (2.0, 2.1),
        legs[3].symbol: (0.4, 0.5),
    }
    exit_prices = {
        legs[0].symbol: (0.8, 0.9),
        legs[1].symbol: (0.2, 0.3),
        legs[2].symbol: (0.8, 0.9),
        legs[3].symbol: (0.2, 0.3),
    }
    for item in legs:
        quotes.append(quote(entry, item.symbol, *entry_prices[item.symbol]))
        quotes.append(quote(exit_time, item.symbol, *exit_prices[item.symbol]))

    bars = (
        UnderlyingBarRow(entry, 100.0, 100.2, 99.8, 100.0, 1000.0),
        UnderlyingBarRow(exit_time, 100.0, 100.1, 99.9, 100.0, 1000.0),
    )
    dataset = HistoricalDataset(
        bars=bars,
        options=tuple(legs),
        quotes=tuple(sorted(quotes, key=lambda row: (row.timestamp_ns, row.symbol))),
    )

    result = run_backtest(dataset, config(day))

    assert result["closed_trades"] == 1
    assert result["unresolved_trades"] == 0
    trade = result["trades"][0]
    assert trade["exit_reason"] == "TAKE_PROFIT"
    assert trade["entry_credit_points"] == pytest.approx(3.0)
    assert trade["exit_debit_points"] == pytest.approx(1.4)
    assert trade["fees_usd"] > 0
    assert trade["net_pnl_usd"] > 0
    assert result["net_pnl_without_largest_winner_usd"] == 0.0
    assert result["assumptions"]["live_orders"] is False
