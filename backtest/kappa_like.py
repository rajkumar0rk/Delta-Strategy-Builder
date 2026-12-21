from __future__ import annotations

import argparse
import bisect
import csv
import json
import math
import tomllib
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from math import gcd
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .data import HistoricalDataset, OptionQuoteRow, OptionSpec, load_dataset, timestamp_ns
from .history_archive import DEFAULT_ARCHIVE, load_catalog


UTC = timezone.utc
IST = ZoneInfo("Asia/Kolkata")
NS = 1_000_000_000


@dataclass(frozen=True)
class KappaLikeConfig:
    start_date: date
    end_date: date
    archive_directory: Path
    initial_capital_usd: float
    entry_time_ist: time
    short_otm_percent: float
    wing_width_percent: float
    profit_take_fraction: float
    stop_loss_credit_multiple: float
    close_before_expiry_seconds: int
    max_entry_quote_delay_seconds: int
    max_quote_age_seconds: int
    risk_per_trade_fraction: float
    slippage_ticks: int
    fee_notional_rate: float
    fee_premium_cap_rate: float
    gst_rate: float

    @classmethod
    def from_toml(cls, path: Path) -> KappaLikeConfig:
        payload = tomllib.loads(path.read_text(encoding="utf-8"))
        backtest = payload.get("backtest", {})
        entry = payload.get("entry", {})
        structure = payload.get("structure", {})
        exits = payload.get("exit", {})
        risk = payload.get("risk", {})
        execution = payload.get("execution", {})
        fees = payload.get("fees", {})
        config = cls(
            start_date=date.fromisoformat(str(backtest["start_date"])),
            end_date=date.fromisoformat(str(backtest["end_date"])),
            archive_directory=Path(str(backtest.get("archive_directory", DEFAULT_ARCHIVE))),
            initial_capital_usd=float(backtest.get("initial_capital_usd", 100.0)),
            entry_time_ist=time.fromisoformat(str(entry.get("time_ist", "16:00"))),
            short_otm_percent=float(structure.get("short_otm_percent", 0.5)),
            wing_width_percent=float(structure.get("wing_width_percent", 1.0)),
            profit_take_fraction=float(exits.get("profit_take_fraction", 0.5)),
            stop_loss_credit_multiple=float(exits.get("stop_loss_credit_multiple", 2.0)),
            close_before_expiry_seconds=int(exits.get("close_before_expiry_seconds", 60)),
            max_entry_quote_delay_seconds=int(entry.get("max_quote_delay_seconds", 60)),
            max_quote_age_seconds=int(execution.get("max_quote_age_seconds", 90)),
            risk_per_trade_fraction=float(risk.get("risk_per_trade_fraction", 0.02)),
            slippage_ticks=int(execution.get("slippage_ticks", 1)),
            fee_notional_rate=float(fees.get("notional_rate", 0.0001)),
            fee_premium_cap_rate=float(fees.get("premium_cap_rate", 0.035)),
            gst_rate=float(fees.get("gst_rate", 0.18)),
        )
        config.validate()
        return config

    def validate(self) -> None:
        if self.end_date <= self.start_date:
            raise ValueError("backtest.end_date must be later than backtest.start_date")
        if self.initial_capital_usd <= 0:
            raise ValueError("initial_capital_usd must be positive")
        if self.short_otm_percent <= 0 or self.wing_width_percent <= 0:
            raise ValueError("short OTM distance and wing width must be positive")
        if not 0 < self.profit_take_fraction < 1:
            raise ValueError("profit_take_fraction must be between 0 and 1")
        if self.stop_loss_credit_multiple <= 1:
            raise ValueError("stop_loss_credit_multiple must be greater than 1")
        if self.close_before_expiry_seconds < 1:
            raise ValueError("close_before_expiry_seconds must be at least 1")
        if self.max_entry_quote_delay_seconds < 0 or self.max_quote_age_seconds < 1:
            raise ValueError("quote timing limits are invalid")
        if not 0 < self.risk_per_trade_fraction <= 0.1:
            raise ValueError("risk_per_trade_fraction must be in (0, 0.10]")
        if self.slippage_ticks < 0:
            raise ValueError("slippage_ticks cannot be negative")
        if min(self.fee_notional_rate, self.fee_premium_cap_rate, self.gst_rate) < 0:
            raise ValueError("fee rates cannot be negative")


def _ns(value: datetime) -> int:
    if value.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return int(value.astimezone(UTC).timestamp() * NS)


def _ist_datetime(value_ns: int) -> datetime:
    return datetime.fromtimestamp(value_ns / NS, tz=UTC).astimezone(IST)


def _ist_date(value_ns: int) -> date:
    return _ist_datetime(value_ns).date()


def _format_ist(value_ns: int) -> str:
    return _ist_datetime(value_ns).isoformat(timespec="seconds")


def _midnight_utc_ns(day: date) -> int:
    return _ns(datetime.combine(day, time.min, tzinfo=UTC))


def load_archive_dataset(
    root: Path,
    start_date: date,
    end_date: date,
) -> HistoricalDataset:
    """Load overlapping catalog shards, deduplicating instruments and identical timestamps."""
    if not (root / "catalog.json").is_file():
        raise FileNotFoundError(f"archive catalog not found: {root / 'catalog.json'}")

    start_ns = _midnight_utc_ns(start_date)
    end_ns = _midnight_utc_ns(end_date)
    bars_by_time: dict[int, Any] = {}
    options_by_symbol: dict[str, OptionSpec] = {}
    quotes_by_key: dict[tuple[int, str], OptionQuoteRow] = {}
    selected_segments = 0

    for segment in load_catalog(root):
        segment_start = timestamp_ns(segment.start)
        segment_end = timestamp_ns(segment.end)
        if segment_end <= start_ns or segment_start >= end_ns:
            continue
        selected_segments += 1
        dataset = load_dataset(
            segment.directory,
            max(start_ns, segment_start),
            min(end_ns, segment_end),
        )
        for bar in dataset.bars:
            bars_by_time[bar.timestamp_ns] = bar
        for option in dataset.options:
            previous = options_by_symbol.get(option.symbol)
            if previous is not None and previous != option:
                raise ValueError(f"conflicting instrument metadata across archive segments: {option.symbol}")
            options_by_symbol[option.symbol] = option
        for quote in dataset.quotes:
            key = (quote.timestamp_ns, quote.symbol)
            previous = quotes_by_key.get(key)
            if previous is not None and previous != quote:
                raise ValueError(f"conflicting duplicate option quote: {quote.symbol} at {quote.timestamp_ns}")
            quotes_by_key[key] = quote

    if selected_segments == 0:
        raise ValueError("no archive segments overlap the requested date range")
    if not bars_by_time or not options_by_symbol or not quotes_by_key:
        raise ValueError("selected archive segments do not contain a complete underlying/options dataset")

    return HistoricalDataset(
        bars=tuple(sorted(bars_by_time.values(), key=lambda row: row.timestamp_ns)),
        options=tuple(sorted(options_by_symbol.values(), key=lambda row: (row.expiration_ns, row.option_type, row.strike))),
        quotes=tuple(sorted(quotes_by_key.values(), key=lambda row: (row.timestamp_ns, row.symbol))),
    )


def select_iron_condor_legs(
    options: tuple[OptionSpec, ...] | list[OptionSpec],
    *,
    spot: float,
    entry_ns: int,
    short_otm_percent: float,
    wing_width_percent: float,
) -> dict[str, OptionSpec] | None:
    """Select same-day expiry short call/put and protective long wings."""
    if spot <= 0:
        return None
    day = _ist_date(entry_ns)
    eligible = [
        option for option in options
        if option.activation_ns <= entry_ns < option.expiration_ns
        and _ist_date(option.expiration_ns) == day
    ]
    if not eligible:
        return None
    expiry_ns = min(option.expiration_ns for option in eligible)
    eligible = [option for option in eligible if option.expiration_ns == expiry_ns]

    calls = sorted((item for item in eligible if item.option_type == "CE"), key=lambda item: item.strike)
    puts = sorted((item for item in eligible if item.option_type == "PE"), key=lambda item: item.strike)
    call_target = spot * (1.0 + short_otm_percent / 100.0)
    put_target = spot * (1.0 - short_otm_percent / 100.0)
    wing_distance = spot * wing_width_percent / 100.0

    short_calls = [item for item in calls if item.strike >= call_target]
    short_puts = [item for item in puts if item.strike <= put_target]
    if not short_calls or not short_puts:
        return None
    short_call = min(short_calls, key=lambda item: item.strike)
    short_put = max(short_puts, key=lambda item: item.strike)

    long_calls = [item for item in calls if item.strike >= short_call.strike + wing_distance]
    long_puts = [item for item in puts if item.strike <= short_put.strike - wing_distance]
    if not long_calls or not long_puts:
        return None
    legs = {
        "short_call": short_call,
        "long_call": min(long_calls, key=lambda item: item.strike),
        "short_put": short_put,
        "long_put": max(long_puts, key=lambda item: item.strike),
    }
    if len({round(item.contract_value, 12) for item in legs.values()}) != 1:
        return None
    return legs


def option_fee_usd(
    *,
    spot: float,
    premium: float,
    quantity: float,
    contract_value: float,
    notional_rate: float = 0.0001,
    premium_cap_rate: float = 0.035,
    gst_rate: float = 0.18,
) -> float:
    """Delta option-fee model already used in this repository, including GST."""
    notional_fee = spot * quantity * contract_value * notional_rate
    premium_cap = premium * quantity * contract_value * premium_cap_rate
    return min(notional_fee, premium_cap) * (1.0 + gst_rate)


def _decimal_places(value: float) -> int:
    return max(0, -Decimal(str(value)).normalize().as_tuple().exponent)


def _common_quantity_grid(options: list[OptionSpec]) -> tuple[Decimal, Decimal]:
    places = max(
        _decimal_places(value)
        for item in options
        for value in (item.size_increment, item.lot_size, item.min_quantity)
    )
    scale = 10 ** places
    steps = [
        int((Decimal(str(value)) * scale).to_integral_value())
        for item in options
        for value in (item.size_increment, item.lot_size)
    ]
    common_units = 1
    for value in steps:
        common_units = common_units * value // gcd(common_units, value)
    step = Decimal(common_units) / Decimal(scale)
    minimum = max(Decimal(str(item.min_quantity)) for item in options)
    minimum_steps = (minimum / step).to_integral_value(rounding=ROUND_CEILING)
    return step, minimum_steps * step


def quantity_for_risk_budget(
    *,
    risk_budget_usd: float,
    max_loss_per_unit_usd: float,
    options: list[OptionSpec],
) -> float:
    if risk_budget_usd <= 0 or max_loss_per_unit_usd <= 0:
        return 0.0
    step, minimum = _common_quantity_grid(options)
    unit_count = (
        Decimal(str(risk_budget_usd))
        / (Decimal(str(max_loss_per_unit_usd)) * step)
    ).to_integral_value(rounding=ROUND_FLOOR)
    quantity = unit_count * step
    return float(quantity) if quantity >= minimum else 0.0


def _sell_at_bid(quote: OptionQuoteRow, option: OptionSpec, slippage_ticks: int) -> float:
    return max(option.price_increment, quote.bid - slippage_ticks * option.price_increment)


def _buy_at_ask(quote: OptionQuoteRow, option: OptionSpec, slippage_ticks: int) -> float:
    return quote.ask + slippage_ticks * option.price_increment


def _fresh(quote: OptionQuoteRow, timestamp_value: int, max_age_ns: int) -> bool:
    return 0 <= timestamp_value - quote.timestamp_ns <= max_age_ns


def _spot_at_or_before(
    dataset: HistoricalDataset,
    target_ns: int,
    bars_times: list[int],
) -> tuple[float, int] | None:
    index = bisect.bisect_right(bars_times, target_ns) - 1
    if index < 0:
        return None
    bar = dataset.bars[index]
    return bar.close, bar.timestamp_ns


def _entry_fee_per_unit(
    spot: float,
    legs: dict[str, OptionSpec],
    fills: dict[str, float],
    config: KappaLikeConfig,
) -> float:
    return sum(
        option_fee_usd(
            spot=spot,
            premium=fills[name],
            quantity=1.0,
            contract_value=option.contract_value,
            notional_rate=config.fee_notional_rate,
            premium_cap_rate=config.fee_premium_cap_rate,
            gst_rate=config.gst_rate,
        )
        for name, option in legs.items()
    )


def _entry_fills(
    quotes: dict[str, OptionQuoteRow],
    legs: dict[str, OptionSpec],
    slippage_ticks: int,
) -> dict[str, float]:
    return {
        "short_call": _sell_at_bid(quotes["short_call"], legs["short_call"], slippage_ticks),
        "long_call": _buy_at_ask(quotes["long_call"], legs["long_call"], slippage_ticks),
        "short_put": _sell_at_bid(quotes["short_put"], legs["short_put"], slippage_ticks),
        "long_put": _buy_at_ask(quotes["long_put"], legs["long_put"], slippage_ticks),
    }


def _close_fills(
    quotes: dict[str, OptionQuoteRow],
    legs: dict[str, OptionSpec],
    slippage_ticks: int,
) -> dict[str, float]:
    return {
        "short_call": _buy_at_ask(quotes["short_call"], legs["short_call"], slippage_ticks),
        "long_call": _sell_at_bid(quotes["long_call"], legs["long_call"], slippage_ticks),
        "short_put": _buy_at_ask(quotes["short_put"], legs["short_put"], slippage_ticks),
        "long_put": _sell_at_bid(quotes["long_put"], legs["long_put"], slippage_ticks),
    }


def _package_value(fills: dict[str, float]) -> float:
    return fills["short_call"] + fills["short_put"] - fills["long_call"] - fills["long_put"]


def _fee_total(
    spot: float,
    legs: dict[str, OptionSpec],
    fills: dict[str, float],
    quantity: float,
    config: KappaLikeConfig,
) -> float:
    return sum(
        option_fee_usd(
            spot=spot,
            premium=fills[name],
            quantity=quantity,
            contract_value=option.contract_value,
            notional_rate=config.fee_notional_rate,
            premium_cap_rate=config.fee_premium_cap_rate,
            gst_rate=config.gst_rate,
        )
        for name, option in legs.items()
    )


def _run_day(
    day: date,
    dataset: HistoricalDataset,
    quotes_by_symbol: dict[str, list[OptionQuoteRow]],
    quote_times_by_symbol: dict[str, list[int]],
    bars_times: list[int],
    equity: float,
    config: KappaLikeConfig,
) -> tuple[dict[str, Any] | None, str]:
    scheduled_ns = _ns(datetime.combine(day, config.entry_time_ist, tzinfo=IST))
    spot_result = _spot_at_or_before(dataset, scheduled_ns, bars_times)
    if spot_result is None:
        return None, "NO_UNDERLYING_BAR"
    spot, spot_ns = spot_result
    if scheduled_ns - spot_ns > 5 * 60 * NS:
        return None, "STALE_UNDERLYING_BAR"

    legs = select_iron_condor_legs(
        dataset.options,
        spot=spot,
        entry_ns=scheduled_ns,
        short_otm_percent=config.short_otm_percent,
        wing_width_percent=config.wing_width_percent,
    )
    if legs is None:
        return None, "NO_SAME_DAY_IRON_CONDOR"

    first_quotes: dict[str, OptionQuoteRow] = {}
    for name, option in legs.items():
        series = quotes_by_symbol.get(option.symbol, [])
        times = quote_times_by_symbol.get(option.symbol, [])
        index = bisect.bisect_left(times, scheduled_ns)
        quote = series[index] if index < len(series) else None
        if quote is None or quote.timestamp_ns - scheduled_ns > config.max_entry_quote_delay_seconds * NS:
            return None, "ENTRY_QUOTE_UNAVAILABLE"
        first_quotes[name] = quote

    entry_ns = max(quote.timestamp_ns for quote in first_quotes.values())
    max_age_ns = config.max_quote_age_seconds * NS
    entry_quotes: dict[str, OptionQuoteRow] = {}
    for name, option in legs.items():
        series = quotes_by_symbol.get(option.symbol, [])
        times = quote_times_by_symbol.get(option.symbol, [])
        index = bisect.bisect_right(times, entry_ns) - 1
        quote = series[index] if index >= 0 else None
        if quote is None or not _fresh(quote, entry_ns, max_age_ns):
            return None, "ENTRY_QUOTES_NOT_SYNCHRONIZED"
        entry_quotes[name] = quote

    entry_fills = _entry_fills(entry_quotes, legs, config.slippage_ticks)
    credit_points = _package_value(entry_fills)
    if credit_points <= 0:
        return None, "NON_POSITIVE_CREDIT"

    contract_value = legs["short_call"].contract_value
    entry_fee_per_unit = _entry_fee_per_unit(spot, legs, entry_fills, config)
    if credit_points * contract_value - entry_fee_per_unit <= 0:
        return None, "FEES_EXCEED_CREDIT"

    call_width = legs["long_call"].strike - legs["short_call"].strike
    put_width = legs["short_put"].strike - legs["long_put"].strike
    expiry_max_loss_per_unit = max(0.0, max(call_width, put_width) - credit_points) * contract_value
    # Size against the worse of expiry loss and the configured stop loss, plus a
    # two-sided fee reserve. This avoids oversized quantities when opening credit
    # happens to exceed a spread width.
    risk_per_unit = max(expiry_max_loss_per_unit, credit_points * contract_value)
    risk_per_unit += 2.0 * entry_fee_per_unit
    risk_budget = equity * config.risk_per_trade_fraction
    quantity = quantity_for_risk_budget(
        risk_budget_usd=risk_budget,
        max_loss_per_unit_usd=risk_per_unit,
        options=list(legs.values()),
    )
    if quantity <= 0:
        return None, "MINIMUM_CONTRACT_EXCEEDS_RISK_BUDGET"

    expiry_ns = legs["short_call"].expiration_ns
    cutoff_ns = expiry_ns - config.close_before_expiry_seconds * NS
    if cutoff_ns <= entry_ns:
        return None, "INSUFFICIENT_TIME_TO_EXPIRY"

    latest_quotes = dict(entry_quotes)
    last_good: tuple[int, dict[str, OptionQuoteRow]] = (entry_ns, dict(entry_quotes))
    updates: dict[int, dict[str, OptionQuoteRow]] = defaultdict(dict)
    for name, option in legs.items():
        series = quotes_by_symbol.get(option.symbol, [])
        times = quote_times_by_symbol.get(option.symbol, [])
        start_index = bisect.bisect_right(times, entry_ns)
        for quote in series[start_index:]:
            if quote.timestamp_ns > cutoff_ns:
                break
            updates[quote.timestamp_ns][name] = quote

    exit_time_ns: int | None = None
    exit_quotes: dict[str, OptionQuoteRow] | None = None
    exit_reason = "TIME_EXIT"
    target_debit = credit_points * (1.0 - config.profit_take_fraction)
    stop_debit = credit_points * config.stop_loss_credit_multiple

    for timestamp_value in sorted(updates):
        latest_quotes.update(updates[timestamp_value])
        if not all(_fresh(quote, timestamp_value, max_age_ns) for quote in latest_quotes.values()):
            continue
        close_fills = _close_fills(latest_quotes, legs, config.slippage_ticks)
        close_debit = _package_value(close_fills)
        last_good = (timestamp_value, dict(latest_quotes))
        if close_debit <= target_debit:
            exit_time_ns = timestamp_value
            exit_quotes = dict(latest_quotes)
            exit_reason = "TAKE_PROFIT"
            break
        if close_debit >= stop_debit:
            exit_time_ns = timestamp_value
            exit_quotes = dict(latest_quotes)
            exit_reason = "STOP_LOSS"
            break

    if exit_quotes is None:
        if cutoff_ns - last_good[0] > max_age_ns:
            return {
                "date": day.isoformat(),
                "status": "UNRESOLVED",
                "reason": "NO_FRESH_EXIT_QUOTES",
                "entry_time_ist": _format_ist(entry_ns),
                "expiry_time_ist": _format_ist(expiry_ns),
                "symbols": {name: option.symbol for name, option in legs.items()},
            }, "UNRESOLVED"
        exit_time_ns, exit_quotes = last_good
        exit_reason = "TIME_EXIT"

    exit_spot_result = _spot_at_or_before(dataset, exit_time_ns, bars_times)
    exit_spot = exit_spot_result[0] if exit_spot_result else spot
    exit_fills = _close_fills(exit_quotes, legs, config.slippage_ticks)
    close_debit_points = _package_value(exit_fills)
    gross_pnl = (credit_points - close_debit_points) * contract_value * quantity
    entry_fees = entry_fee_per_unit * quantity
    exit_fees = _fee_total(exit_spot, legs, exit_fills, quantity, config)
    net_pnl = gross_pnl - entry_fees - exit_fees

    return {
        "date": day.isoformat(),
        "status": "CLOSED",
        "entry_time_ist": _format_ist(entry_ns),
        "exit_time_ist": _format_ist(exit_time_ns),
        "expiry_time_ist": _format_ist(expiry_ns),
        "spot_entry": spot,
        "spot_exit": exit_spot,
        "short_call_strike": legs["short_call"].strike,
        "long_call_strike": legs["long_call"].strike,
        "short_put_strike": legs["short_put"].strike,
        "long_put_strike": legs["long_put"].strike,
        "short_call_symbol": legs["short_call"].symbol,
        "long_call_symbol": legs["long_call"].symbol,
        "short_put_symbol": legs["short_put"].symbol,
        "long_put_symbol": legs["long_put"].symbol,
        "quantity": quantity,
        "contract_value": contract_value,
        "entry_credit_points": credit_points,
        "exit_debit_points": close_debit_points,
        "gross_credit_usd": credit_points * contract_value * quantity,
        "gross_pnl_usd": gross_pnl,
        "entry_fees_usd": entry_fees,
        "exit_fees_usd": exit_fees,
        "fees_usd": entry_fees + exit_fees,
        "net_pnl_usd": net_pnl,
        "estimated_expiry_max_loss_usd": expiry_max_loss_per_unit * quantity + 2.0 * entry_fees,
        "estimated_risk_at_stop_usd": risk_per_unit * quantity,
        "risk_budget_usd": risk_budget,
        "exit_reason": exit_reason,
        "holding_minutes": (exit_time_ns - entry_ns) / (60 * NS),
        "quote_fidelity": "LOW_FIDELITY_OR_IMPORTED_BBO",
    }, "CLOSED"


def _profit_factor(trades: list[dict[str, Any]]) -> float | None:
    wins = sum(float(row["net_pnl_usd"]) for row in trades if float(row["net_pnl_usd"]) > 0)
    losses = -sum(float(row["net_pnl_usd"]) for row in trades if float(row["net_pnl_usd"]) < 0)
    return (wins / losses) if losses > 0 else None


def run_backtest(dataset: HistoricalDataset, config: KappaLikeConfig) -> dict[str, Any]:
    config.validate()
    quotes_by_symbol: dict[str, list[OptionQuoteRow]] = defaultdict(list)
    for quote in dataset.quotes:
        quotes_by_symbol[quote.symbol].append(quote)
    for series in quotes_by_symbol.values():
        series.sort(key=lambda quote: quote.timestamp_ns)
    quote_times_by_symbol = {
        symbol: [quote.timestamp_ns for quote in series]
        for symbol, series in quotes_by_symbol.items()
    }
    bars_times = [bar.timestamp_ns for bar in dataset.bars]
    if bars_times != sorted(bars_times):
        raise ValueError("underlying bars must be timestamp-sorted")

    trades: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    skips: Counter[str] = Counter()
    equity = config.initial_capital_usd
    peak_equity = equity
    max_drawdown = 0.0
    max_drawdown_percent = 0.0
    considered_days = (config.end_date - config.start_date).days

    day = config.start_date
    while day < config.end_date:
        result, status = _run_day(
            day, dataset, quotes_by_symbol, quote_times_by_symbol,
            bars_times, equity, config,
        )
        if result is None:
            skips[status] += 1
        elif status == "UNRESOLVED":
            unresolved.append(result)
            skips["UNRESOLVED"] += 1
        else:
            trades.append(result)
            equity += float(result["net_pnl_usd"])
            peak_equity = max(peak_equity, equity)
            drawdown = peak_equity - equity
            drawdown_percent = (drawdown / peak_equity * 100.0) if peak_equity > 0 else 0.0
            max_drawdown = max(max_drawdown, drawdown)
            max_drawdown_percent = max(max_drawdown_percent, drawdown_percent)
        day += timedelta(days=1)

    pnls = [float(row["net_pnl_usd"]) for row in trades]
    winners = [value for value in pnls if value > 0]
    losers = [value for value in pnls if value < 0]
    gross_wins = sum(winners)
    gross_losses = -sum(losers)
    largest_winner = max(winners, default=0.0)
    total_fees = sum(float(row["fees_usd"]) for row in trades)
    monthly: dict[str, dict[str, Any]] = {}
    for trade in trades:
        month = str(trade["date"])[:7]
        stats = monthly.setdefault(month, {
            "month": month, "trades": 0, "wins": 0,
            "net_pnl_usd": 0.0, "fees_usd": 0.0,
        })
        stats["trades"] += 1
        stats["wins"] += int(float(trade["net_pnl_usd"]) > 0)
        stats["net_pnl_usd"] += float(trade["net_pnl_usd"])
        stats["fees_usd"] += float(trade["fees_usd"])

    summary = {
        "strategy": "Kappa-inspired daily BTC short iron condor",
        "status": "RESEARCH_ONLY",
        "period": {"start_inclusive": config.start_date.isoformat(), "end_exclusive": config.end_date.isoformat()},
        "entry_time_ist": config.entry_time_ist.isoformat(timespec="minutes"),
        "days_considered": considered_days,
        "closed_trades": len(trades),
        "unresolved_trades": len(unresolved),
        "skipped_days": sum(skips.values()) - len(unresolved),
        "skip_reasons": dict(sorted(skips.items())),
        "wins": len(winners),
        "losses": len(losers),
        "win_rate_percent": (len(winners) / len(trades) * 100.0) if trades else 0.0,
        "winning_days_percent": (len(winners) / len(trades) * 100.0) if trades else 0.0,
        "initial_capital_usd": config.initial_capital_usd,
        "ending_equity_usd": equity,
        "net_pnl_usd": sum(pnls),
        "return_percent": sum(pnls) / config.initial_capital_usd * 100.0,
        "gross_wins_usd": gross_wins,
        "gross_losses_usd": gross_losses,
        "profit_factor": _profit_factor(trades),
        "average_win_usd": (sum(winners) / len(winners)) if winners else 0.0,
        "average_loss_usd": (sum(losers) / len(losers)) if losers else 0.0,
        "largest_winner_usd": largest_winner,
        "largest_loser_usd": min(losers, default=0.0),
        "net_pnl_without_largest_winner_usd": sum(pnls) - largest_winner,
        "fees_usd": total_fees,
        "max_closed_drawdown_usd": max_drawdown,
        "max_closed_drawdown_percent": max_drawdown_percent,
        "profitable_months": sum(1 for value in monthly.values() if value["net_pnl_usd"] > 0),
        "months_with_trades": len(monthly),
        "monthly_summary": [monthly[key] for key in sorted(monthly)],
        "assumptions": {
            "structure": "same-day expiry iron condor; short OTM call and put with long protective wings",
            "entry": "16:00 Asia/Kolkata; first valid quote at or after schedule, using an as-of BBO snapshot",
            "short_entry_fill": "bid minus configured slippage",
            "long_wing_entry_fill": "ask plus configured slippage",
            "short_exit_fill": "ask plus configured slippage",
            "long_wing_exit_fill": "bid minus configured slippage",
            "profit_target": f"close when package buyback debit falls to {(1.0 - config.profit_take_fraction):.0%} of opening credit",
            "stop_loss": f"close when package buyback debit reaches {config.stop_loss_credit_multiple:.2f}x opening credit",
            "time_exit": f"last fresh BBO no later than {config.close_before_expiry_seconds} seconds before expiry",
            "sizing": "risk-budget sizing from defined-width maximum loss plus a conservative fee reserve; reject if minimum quantity exceeds budget",
            "fees": "existing repository Delta option notional/premium-cap fee model plus GST",
            "market_data": "public archive option BBO is reconstructed/synthetic; imported recorded BBO is preferable but still requires fill validation",
            "live_orders": False,
        },
        "trades": trades,
        "unresolved": unresolved,
    }
    return summary


def write_reports(summary: dict[str, Any], output_root: Path) -> Path:
    output_root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    base = output_root / f"kappa_like_{stamp}"
    target = base
    suffix = 2
    while target.exists():
        target = output_root / f"{base.name}_v{suffix}"
        suffix += 1
    target.mkdir(parents=False, exist_ok=False)

    serializable = {key: value for key, value in summary.items() if key not in {"trades", "unresolved"}}
    (target / "summary.json").write_text(json.dumps(serializable, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    for filename, rows in (("trades.csv", summary["trades"]), ("unresolved.csv", summary["unresolved"])):
        if not rows:
            (target / filename).write_text("", encoding="utf-8")
            continue
        fieldnames = sorted({key for row in rows for key in row})
        with (target / filename).open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)

    with (target / "monthly_summary.csv").open("w", encoding="utf-8", newline="") as handle:
        fields = ["month", "trades", "wins", "net_pnl_usd", "fees_usd"]
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(summary["monthly_summary"])
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="Research-only Kappa-inspired BTC short iron-condor backtest")
    parser.add_argument("--config", type=Path, default=Path("backtest/config.kappa-like.toml"))
    parser.add_argument("--output-root", type=Path, default=Path("backtest/reports/kappa-like"))
    args = parser.parse_args()

    config = KappaLikeConfig.from_toml(args.config)
    dataset = load_archive_dataset(config.archive_directory, config.start_date, config.end_date)
    summary = run_backtest(dataset, config)
    output = write_reports(summary, args.output_root)
    print(f"Report: {output}")
    print(f"Closed trades: {summary['closed_trades']}")
    print(f"Unresolved trades: {summary['unresolved_trades']}")
    print(f"Net P&L USD: {summary['net_pnl_usd']:.2f}")
    print(f"Fees USD: {summary['fees_usd']:.2f}")
    print(f"Profit factor: {summary['profit_factor']}")
    print(f"Max closed drawdown USD: {summary['max_closed_drawdown_usd']:.2f} ({summary['max_closed_drawdown_percent']:.2f}%)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
