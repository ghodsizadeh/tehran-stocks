"""Price adjustment against sequences recorded from the live TSETMC API."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import httpx2
import pytest

from tehran_stocks import AsyncClient, Client, adjust_prices, open_store
from tehran_stocks.types import DailyBar, PriceAdjustment

INS = "46348559193224090"


def _bar(day: str, yesterday: float, close: float, volume: int) -> DailyBar:
    return DailyBar(
        ins_code=INS,
        date=date.fromisoformat(day),
        open=close,
        high=close,
        low=close,
        close=close,
        last=close,
        yesterday=yesterday,
        volume=volume,
    )


def _adj(day: str, unadjusted: float, adjusted: float) -> PriceAdjustment:
    return PriceAdjustment(
        ins_code=INS,
        date=date.fromisoformat(day),
        adjusted_close=adjusted,
        unadjusted_close=unadjusted,
    )


# فولاد, August 2022: a dividend while halted, then a capital increase the list leaves out.
FOLAD = [
    _bar("2022-08-02", 11170, 11170, 0),
    _bar("2022-08-03", 11170, 11170, 0),
    _bar("2022-08-06", 9470, 9470, 0),
    _bar("2022-08-09", 5240, 5460, 126_831_611),
]
FOLAD_LIST = [_adj("2022-08-03", 11170, 9470)]
FOLAD_CLOSES = [5240, 5240, 5240, 5460]


def _closes(bars: list[DailyBar]) -> list[float]:
    return [bar.close for bar in bars]


def test_capital_increase_missing_from_list_is_adjusted() -> None:
    adjusted = adjust_prices(FOLAD, FOLAD_LIST)
    # The halted days are flat, and the first traded day shows the official +4.2%.
    assert _closes(adjusted) == pytest.approx(FOLAD_CLOSES)
    assert adjusted[-1] == FOLAD[-1]
    assert [bar.volume for bar in adjusted] == [bar.volume for bar in FOLAD]


def test_dividend_during_halt_is_counted_once() -> None:
    assert _closes(adjust_prices(FOLAD[:3], FOLAD_LIST)) == pytest.approx([9470, 9470, 9470])


def test_dividend_on_last_traded_session_adjusts_that_session() -> None:
    # وبملت, June 2024: the record carries the last session on the old basis.
    bars = [
        _bar("2024-06-18", 2258, 2258, 10),
        _bar("2024-06-19", 2258, 2258, 10),
        _bar("2024-06-22", 2176, 2167, 10),
    ]
    adjusted = adjust_prices(bars, [_adj("2024-06-19", 2258, 2176)])
    assert _closes(adjusted) == pytest.approx([2176, 2176, 2167])


def test_older_record_fills_in_when_bars_show_no_gap() -> None:
    # Before 2020 the reference price was sometimes left at the previous close.
    bars = [_bar("2014-10-19", 1000, 1000, 10), _bar("2014-10-20", 1000, 950, 10)]
    adjusted = adjust_prices(bars, [_adj("2014-10-20", 1000, 900)])
    assert _closes(adjusted) == pytest.approx([900, 950])


def test_price_reset_on_untraded_day_is_adjusted() -> None:
    # شپنا, March 2014: the close moved without trades while the reference price stayed put.
    bars = [_bar("2014-03-15", 27031, 27031, 0), _bar("2014-03-16", 27031, 11251, 0)]
    for records in ([], [_adj("2014-03-16", 27031, 11251)]):
        assert _closes(adjust_prices(bars, records)) == pytest.approx([11251, 11251])


def test_session_missing_from_history_is_not_a_corporate_action() -> None:
    # فملی, May 2020: a -5% session is missing from TSETMC's history.
    bars = [_bar("2020-05-23", 13813, 13134, 10), _bar("2020-05-26", 12478, 12534, 10)]
    assert adjust_prices(bars, []) == bars


def test_fund_split_without_any_record_is_adjusted() -> None:
    bars = [_bar("2022-11-28", 100_000, 100_000, 10), _bar("2022-11-29", 10_000, 10_100, 10)]
    assert _closes(adjust_prices(bars, [])) == pytest.approx([10_000, 10_100])


def test_consecutive_resets_during_a_halt_all_count() -> None:
    # کچاد, June 2020: TSETMC moved the price four times before it reopened near where it stopped.
    bars = [
        _bar("2020-06-27", 18240, 18240, 0),
        _bar("2020-06-28", 7800, 7800, 0),
        _bar("2020-06-29", 7100, 7100, 0),
        _bar("2020-06-30", 5840, 5840, 0),
        _bar("2020-07-01", 17690, 22260, 36_802_062),
    ]
    adjusted = adjust_prices(bars, [_adj("2020-06-28", 7800, 7100)])
    assert _closes(adjusted) == pytest.approx([17690, 17690, 17690, 17690, 22260])


def test_small_dividend_is_adjusted_on_its_own_day() -> None:
    bars = [
        _bar("2015-07-20", 2000, 2000, 10),
        _bar("2015-07-21", 1990, 1990, 10),
        _bar("2015-07-22", 1990, 1990, 10),
    ]
    adjusted = adjust_prices(bars, [_adj("2015-07-21", 2000, 1990)])
    assert _closes(adjusted) == pytest.approx([1990, 1990, 1990])


def _payloads() -> dict[str, Any]:
    history = [
        {
            "insCode": INS,
            "dEven": int(b.date.strftime("%Y%m%d")),
            "priceYesterday": b.yesterday,
            "pClosing": b.close,
            "pDrCotVal": b.close,
            "priceFirst": b.close,
            "priceMax": b.close,
            "priceMin": b.close,
            "qTotTran5J": b.volume,
        }
        for b in reversed(FOLAD)
    ]
    listed = [{"insCode": INS, "dEven": 20220803, "pClosing": 9470, "pClosingNotAdjusted": 11170}]
    return {
        f"/api/ClosingPrice/GetClosingPriceDailyList/{INS}/0": {"closingPriceDaily": history},
        f"/api/ClosingPrice/GetPriceAdjustList/{INS}": {"priceAdjust": listed},
    }


@pytest.mark.asyncio
async def test_end_date_keeps_later_corporate_actions(tmp_path: Path) -> None:
    routes = _payloads()
    transport = httpx2.MockTransport(lambda r: httpx2.Response(200, json=routes[r.url.path]))
    end = "2022-08-06"
    with Client(transport=transport) as client:
        assert _closes(client.prices.history(INS, adjusted=True)) == pytest.approx(FOLAD_CLOSES)
        cut = client.prices.history(INS, end=end, adjusted=True)
        assert _closes(cut) == pytest.approx(FOLAD_CLOSES[:3])
        assert _closes(client.prices.history(INS, end=end)) == [11170, 11170, 9470]
    async with AsyncClient(transport=transport) as aclient:
        cut = await aclient.prices.history(INS, end=end, adjusted=True)
        assert _closes(cut) == pytest.approx(FOLAD_CLOSES[:3])

    for backend in ("sqlite", "sqlalchemy"):
        with open_store(tmp_path / f"{backend}.sqlite", backend=backend) as store:
            store.upsert_prices(FOLAD)
            store.upsert_adjustments(FOLAD_LIST)
            assert _closes(store.get_prices(INS, adjusted=True)) == pytest.approx(FOLAD_CLOSES)
            cut = store.get_prices(INS, end=end, adjusted=True)
            assert _closes(cut) == pytest.approx(FOLAD_CLOSES[:3])
