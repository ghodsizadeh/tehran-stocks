"""Financial analytics helpers: backward price adjustment and Jalali DataFrames."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, is_dataclass, replace
from datetime import date
from math import prod
from typing import TYPE_CHECKING, Any

import jalali_pandas
import pandas as pd

if TYPE_CHECKING:
    from tehran_stocks.types.price import DailyBar, PriceAdjustment


# From this date TSETMC's adjustment list carries dividends only, so capital increases have to be
# read from the bars. Before it the list has both, so a small unlisted gap is more likely a session
# missing from the history (such as 2020-05-24/25) than a corporate action. A session missing after
# it (such as 2023-03-27) cannot be told apart, and that one day's move is smoothed out.
_CAPITAL_INCREASES_UNLISTED_FROM = date(2020, 7, 1)
_LARGEST_DAILY_MOVE = 0.11
_ROUNDING = 0.002


def _bar_factor(previous: DailyBar, bar: DailyBar) -> float:
    """Return how far the reference price moved between two sessions without any trading."""
    # A price that moves on a day without trades was reset by the exchange.
    reference = bar.close if bar.volume == 0 else bar.yesterday
    if previous.close <= 0 or reference <= 0:
        return 1.0
    factor = reference / previous.close
    return factor if abs(factor - 1.0) > _ROUNDING else 1.0


def _listed_factors(
    bars: Sequence[DailyBar],
    adjustments: Sequence[PriceAdjustment],
) -> dict[int, float]:
    """Map listed adjustments to the index of the first bar quoted on the new basis."""
    by_date: dict[date, list[PriceAdjustment]] = {}
    for adj in adjustments:
        if adj.unadjusted_close > 0 and adj.adjusted_close > 0:
            by_date.setdefault(adj.date, []).append(adj)

    dates = [bar.date for bar in bars]
    factors: dict[int, float] = {}
    for event_date, events in by_date.items():
        index = bisect_left(dates, event_date)
        ratio = prod(event.ratio for event in events)
        if index + 1 < len(bars) and dates[index] == event_date:
            # Older records are dated on the first new-basis session. Newer ones are dated on the
            # last old-basis session, which still closes at the record's unadjusted close.
            here = _bar_factor(bars[index - 1], bars[index]) if index else 1.0
            after = _bar_factor(bars[index], bars[index + 1])
            close = bars[index].close
            still_unadjusted = any(
                abs(event.unadjusted_close - close) <= _ROUNDING * close for event in events
            )
            shown_after = after != 1.0 and abs(after / ratio - 1.0) <= 0.01
            if shown_after or (here == 1.0 and still_unadjusted):
                index += 1
        if 0 < index < len(bars):
            factors[index] = factors.get(index, 1.0) * ratio
    return factors


def adjust_prices(
    bars: Sequence[DailyBar],
    adjustments: Sequence[PriceAdjustment],
) -> list[DailyBar]:
    """Backward-adjust daily bars for dividends, capital increases, and splits.

    Each session's ``yesterday`` is TSETMC's reference price after any corporate action, so its
    gap to the previous close gives the adjustment. ``adjustments`` (``GetPriceAdjustList``) is
    used where the bars show no gap; on its own it is not enough, because TSETMC has left capital
    increases out of it since mid-2020.

    Pass unbroken, chronological bars up to the date the prices should be comparable with, and
    slice the result afterwards. Only prices are scaled: ``volume``, ``value`` and
    ``trade_count`` keep their original values.
    """
    if not bars:
        return []

    listed = _listed_factors(bars, adjustments)
    adjusted_bars = [bars[-1]]
    cumulative = 1.0
    for index in range(len(bars) - 1, 0, -1):
        factor = _bar_factor(bars[index - 1], bars[index])
        if index in listed:
            if factor == 1.0:
                factor = listed[index]
        elif (
            bars[index].date < _CAPITAL_INCREASES_UNLISTED_FROM
            and abs(factor - 1.0) <= _LARGEST_DAILY_MOVE
        ):
            factor = 1.0
        cumulative_before = cumulative * factor
        bar = bars[index - 1]
        adjusted_bars.append(
            bar
            if cumulative_before == 1.0
            else replace(
                bar,
                open=bar.open * cumulative_before,
                high=bar.high * cumulative_before,
                low=bar.low * cumulative_before,
                close=bar.close * cumulative_before,
                last=bar.last * cumulative_before,
                yesterday=bar.yesterday * cumulative_before,
            )
        )
        cumulative = cumulative_before
    adjusted_bars.reverse()
    return adjusted_bars


def _record_to_dict(record: Any) -> dict[str, Any]:
    if hasattr(record, "to_dict") and callable(record.to_dict):
        return dict(record.to_dict())
    if is_dataclass(record) and not isinstance(record, type):
        return asdict(record)
    if isinstance(record, Mapping):
        return dict(record)
    raise TypeError(f"Unsupported record type for to_dataframe: {type(record).__name__}")


def to_dataframe(
    records: Sequence[Any] | Iterable[Any],
    jalali: bool = True,
    index_by_date: bool = True,
) -> pd.DataFrame:
    """Convert dataclass instances or dicts into a pandas DataFrame.

    When a ``date`` column is present and non-empty:
    - ``jalali=True`` adds a ``jdate`` column (``jalali_datetime`` dtype) via
      ``jalali_pandas.to_jalali_datetime()``.
    - ``index_by_date=True`` sets the DataFrame index to a ``JalaliDatetimeIndex``
      when ``jalali=True``, or a Gregorian ``DatetimeIndex`` when ``jalali=False``.
    """
    if records is None:
        return pd.DataFrame()

    if isinstance(records, Mapping) or (is_dataclass(records) and not isinstance(records, type)):
        items = [records]
    else:
        items = list(records)

    if not items:
        return pd.DataFrame()

    rows = [_record_to_dict(item) for item in items]
    df = pd.DataFrame(rows)

    if "date" in df.columns:
        dt = pd.to_datetime(df["date"], errors="coerce")
        if dt.notna().any():
            df["date"] = dt
            j_series: pd.Series | None = None
            if jalali:
                j_series = jalali_pandas.to_jalali_datetime(dt)
                df["jdate"] = j_series

            if index_by_date:
                if jalali and j_series is not None:
                    df.index = jalali_pandas.JalaliDatetimeIndex(j_series, name="jdate")
                else:
                    df.index = pd.DatetimeIndex(dt, name="date")

    return df
