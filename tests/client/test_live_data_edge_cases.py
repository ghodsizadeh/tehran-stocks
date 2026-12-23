"""Regressions for payload shapes and failures seen on the live TSETMC API."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import sys
from typing import Any

import httpx2
import pytest
from typer.testing import CliRunner

import tehran_stocks.cli as cli_mod
from tehran_stocks import AsyncClient, Client, open_store
from tehran_stocks.exceptions import InstrumentNotFoundError, StorageError, TSETMCError
from tehran_stocks.mcp_server import create_server
from tehran_stocks.types import DailyBar, ETFInfo, MarketWatchItem, Quote

INS = "35700344742885862"
UNTRADED_DAY = {
    "priceChange": 0.0, "priceMin": 0.0, "priceMax": 0.0, "priceYesterday": 5880.0,
    "priceFirst": 0.0, "insCode": INS, "dEven": 20261222, "hEven": 71032, "pClosing": 5880.0,
    "pDrCotVal": 5880.0, "zTotTran": 0.0, "qTotTran5J": 0.0, "qTotCap": 0.0,
}
runner = CliRunner()


def _watch_row(ins_code: str, symbol: str, **overrides: Any) -> dict[str, Any]:
    row = {
        "insCode": ins_code, "insID": f"IRO1T{ins_code[-3:]}0001", "lva": symbol, "lvc": symbol,
        "csv": "13 ", "pdv": 1050.0, "pcl": 1040.0, "py": 1000.0, "qtj": 1000.0, "qtc": 1_040_000.0,
        "ztt": 5.0, "pMax": 1050.0, "pMin": 950.0, "blDs": [],
    }
    return row | overrides


def _transport(routes: dict[str, Any], calls: list[str] | None = None) -> httpx2.MockTransport:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if calls is not None:
            calls.append(request.url.path)
        if request.url.path not in routes:
            return httpx2.Response(404)
        return httpx2.Response(200, json=routes[request.url.path])

    return httpx2.MockTransport(handler)


# --- prices -----------------------------------------------------------------


def test_quote_change_is_computed_when_provider_reports_zero() -> None:
    moved = {"pDrCotVal": 4350, "pClosing": 4340, "priceYesterday": 4230, "priceChange": 0.0}
    quote = Quote.from_tsetmc(moved)
    assert quote.change == pytest.approx(120.0)
    assert quote.change_pct == pytest.approx(2.8369, abs=1e-4)

    flat = Quote.from_tsetmc(moved | {"pDrCotVal": 4230})
    assert (flat.change, flat.change_pct) == (0.0, 0.0)


def test_change_stays_zero_when_last_price_is_carried_over() -> None:
    # No trades today: the last price belongs to an earlier session.
    quote = Quote.from_tsetmc(UNTRADED_DAY | {"pDrCotVal": 9050.0, "priceYesterday": 8660.0})
    assert quote.change == 0.0
    item = MarketWatchItem.from_tsetmc(_watch_row("1", "الف", pdv=9050.0, py=8660.0, qtj=0.0))
    assert item.change_pct == 0.0
    assert MarketWatchItem.from_tsetmc(_watch_row("1", "الف")).change == pytest.approx(50.0)


def test_untraded_day_is_a_flat_candle(tmp_path: Path) -> None:
    bar = DailyBar.from_tsetmc(UNTRADED_DAY)
    assert (bar.open, bar.high, bar.low, bar.close, bar.volume) == (5880.0,) * 4 + (0,)

    # Rows stored by v3.0.0 still hold zeros and are repaired on read.
    db = tmp_path / "old.sqlite"
    with open_store(db) as store:
        store.upsert_prices([bar])
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE daily_prices SET open = 0, high = 0, low = 0")
    with open_store(db) as store:
        stored = store.get_prices(INS)[0]
    assert (stored.open, stored.high, stored.low) == (5880.0,) * 3


def test_missing_statistical_nav_is_none() -> None:
    payload = {"etf": {"insCode": "1", "deven": 20261221, "pRedTran": 24267.0, "pSubTran": 24292.0}}
    assert ETFInfo.from_tsetmc(payload).statistical_nav is None
    assert ETFInfo.from_tsetmc(payload).to_dict()["statistical_nav"] is None
    payload["etf"]["pStatVal"] = 24300.0
    assert ETFInfo.from_tsetmc(payload).statistical_nav == pytest.approx(24300.0)


# --- ISIN lookup ------------------------------------------------------------


def _isin_routes() -> dict[str, Any]:
    def info(ins: str, isin: str, iid: str) -> dict[str, Any]:
        return {"instrumentInfo": {"insCode": ins, "cIsin": isin, "instrumentID": iid}}

    watch = [
        _watch_row("11111", "دیگر", insID="IRO1GOLX0001"),
        _watch_row("22222", "کگل۲", insID="IRO1GOLG0101"),
        _watch_row(INS, "كگل", insID="IRO1GOLG0001"),
    ]
    empty = {"instrumentSearch": []}
    return {
        "/api/ClosingPrice/GetMarketWatch": {"marketwatch": watch},
        "/api/Instrument/GetInstrumentSearch/IRO1GOLG0005": empty,
        "/api/Instrument/GetInstrumentSearch/iro1golg0005": empty,
        "/api/Instrument/GetInstrumentSearch/IRO1GOLG0001": empty,
        "/api/Instrument/GetInstrumentSearch/IRO1GOLG0009": empty,
        "/api/Instrument/GetInstrumentSearch/ناموجود": empty,
        f"/api/Instrument/GetInstrumentInfo/{INS}": info(INS, "IRO1GOLG0005", "IRO1GOLG0001"),
        "/api/Instrument/GetInstrumentInfo/22222": info("22222", "IRO1GOLG0104", "IRO1GOLG0101"),
    }


@pytest.mark.asyncio
async def test_isin_resolves_when_text_search_finds_nothing() -> None:
    calls: list[str] = []
    with Client(transport=_transport(_isin_routes(), calls)) as client:
        assert client.resolve("IRO1GOLG0001") == INS  # instrumentID
        assert client.resolve("iro1golg0005") == INS  # cIsin, checked against the instrument
        count = len(calls)
        assert client.resolve("IRO1GOLG0005") == INS
        assert len(calls) == count, "resolved ISINs are cached"
        with pytest.raises(InstrumentNotFoundError):
            client.resolve("IRO1GOLG0009")
        watch_calls = calls.count("/api/ClosingPrice/GetMarketWatch")
        with pytest.raises(InstrumentNotFoundError):
            client.resolve("ناموجود")
        assert calls.count("/api/ClosingPrice/GetMarketWatch") == watch_calls

    async with AsyncClient(transport=_transport(_isin_routes())) as aclient:
        assert await aclient.resolve("IRO1GOLG0005") == INS
        assert await aclient.resolve("IRO1GOLG0001") == INS


# --- connection -------------------------------------------------------------


def test_sporadic_500_is_retried() -> None:
    statuses = [500, 200]

    def handler(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(statuses.pop(0), json={"closingPriceInfo": UNTRADED_DAY})

    with Client(transport=httpx2.MockTransport(handler), retry_backoff=0.0) as client:
        assert client.prices.quote(INS).close == pytest.approx(5880.0)
    assert statuses == []


@pytest.mark.asyncio
async def test_blocked_host_fails_once_with_guidance() -> None:
    attempts = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        raise httpx2.ConnectTimeout("", request=request)

    transport = httpx2.MockTransport(handler)
    with Client(transport=transport) as client, pytest.raises(TSETMCError) as err:
        client.prices.quote(INS)
    assert attempts == 1
    assert "ConnectTimeout" in str(err.value)
    assert "outside Iran" in str(err.value) and "TEHRAN_STOCKS_PROXY" in str(err.value)

    async with AsyncClient(transport=transport) as aclient:
        with pytest.raises(TSETMCError, match="outside Iran"):
            await aclient.prices.quote(INS)
    assert attempts == 2


def test_proxy_failure_does_not_echo_proxy_credentials() -> None:
    proxy = "socks5://user:s3cret@127.0.0.1:9"
    with Client(proxy=proxy, max_retries=0, timeout=2) as client:
        with pytest.raises(TSETMCError, match="configured proxy") as err:
            client.prices.quote(INS)
    assert "s3cret" not in str(err.value)


def test_connect_timeout_is_shorter_than_read_timeout() -> None:
    for timeout, connect in ((15.0, 5.0), (60.0, 20.0), (2.0, 2.0)):
        with Client(timeout=timeout) as client:
            configured = client.transport._client.timeout
        assert (configured.read, configured.connect) == (timeout, connect)


# --- screening --------------------------------------------------------------


def _screen_transport(rows: list[dict[str, Any]]) -> httpx2.MockTransport:
    flows = [
        {"insCode": r["insCode"], "buy_I_Volume": 900, "sell_I_Volume": 100, "buy_CountI": 3,
         "sell_CountI": 3}
        for r in rows
    ]
    return _transport(
        {
            "/api/ClosingPrice/GetMarketWatch": {"marketwatch": rows},
            "/api/ClientType/GetClientTypeAll": {"clientTypeAllDto": flows},
        }
    )


def test_cli_flow_screen_skips_untraded_instruments(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_watch_row("10001", "معامله"), _watch_row("10002", "بسته", qtj=0.0, qtc=0.0)]
    monkeypatch.setattr(cli_mod, "_TRANSPORT_OVERRIDE", _screen_transport(rows))
    result = runner.invoke(cli_mod.app, ["screen", "--sort", "money_flow", "--json"])
    assert [r["symbol"] for r in json.loads(result.stdout)] == ["معامله"]
    everything = runner.invoke(cli_mod.app, ["screen", "--limit", "0", "--json"])
    assert len(json.loads(everything.stdout)) == 2

    monkeypatch.setattr(cli_mod, "_TRANSPORT_OVERRIDE", _screen_transport(rows[1:]))
    closed = runner.invoke(cli_mod.app, ["screen", "--sort", "money_flow"])
    assert closed.exit_code == 0
    assert "market may be closed" in " ".join((closed.stdout + closed.stderr).split())


@pytest.mark.asyncio
async def test_mcp_screen_excludes_queues_before_limit() -> None:
    buy_queue = [{"n": 1, "pmd": 1050.0, "qmd": 500, "zmd": 3, "pmo": 0.0, "qmo": 0, "zmo": 0}]
    sell_queue = [{"n": 1, "pmd": 0.0, "qmd": 0, "zmd": 0, "pmo": 950.0, "qmo": 500, "zmo": 3}]
    rows = [
        _watch_row("10001", "صف‌خرید", blDs=buy_queue, qtc=9e6),
        _watch_row("10002", "صف‌فروش", blDs=sell_queue, qtc=8e6),
        _watch_row("10003", "آزاد", qtc=1e6),
        _watch_row("10004", "بسته", qtj=0.0, qtc=0.0),
    ]
    server = create_server(client_transport=_screen_transport(rows))

    async def screen(**args: Any) -> tuple[list[str], dict[str, Any]]:
        data = (await server.call_tool("screen_market", args)).structured_content
        return [r["ins_code"] for r in data["results"]], data

    assert (await screen(exclude_queue="buy", limit=1))[0] == ["10002"]
    assert (await screen(exclude_queue="any", limit=1))[0] == ["10003"]
    codes, data = await screen(sort_by="real_money_flow")
    assert "10004" not in codes
    assert data["traded_count"] == 3


# --- database queries -------------------------------------------------------


def _delete_mode_db(path: Path) -> bytes:
    open_store(path).close()
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA journal_mode = DELETE")
    conn.close()
    return path.read_bytes()


@pytest.mark.parametrize("backend", ["sqlite", "sqlalchemy"])
def test_query_and_status_leave_the_file_unchanged(tmp_path: Path, backend: str) -> None:
    db = tmp_path / "tse.sqlite"
    before = _delete_mode_db(db)
    for args in (["db", "query", "--db", str(db), "SELECT 1 AS n"], ["db", "status", "--db", str(db)]):
        result = runner.invoke(cli_mod.app, [*args, "--backend", backend, "--json"])
        assert result.exit_code == 0, result.stderr
    assert db.read_bytes() == before


def test_read_only_store_rejects_missing_file_and_writes(tmp_path: Path) -> None:
    missing = tmp_path / "nope" / "tse.sqlite"
    with pytest.raises(StorageError, match="not found"):
        open_store(missing, read_only=True)
    assert not missing.parent.exists()

    _delete_mode_db(tmp_path / "tse.sqlite")
    with open_store(tmp_path / "tse.sqlite", read_only=True) as store:
        with pytest.raises(StorageError):
            store.set_sync_meta("k", "v")


ENDLESS = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT i FROM n"


@pytest.mark.parametrize("backend", ["sqlite", "sqlalchemy"])
def test_max_rows_stops_reading(tmp_path: Path, backend: str) -> None:
    # The query never ends on its own, so this only returns if reading stops early.
    with open_store(tmp_path / "tse.sqlite", backend=backend) as store:
        assert [r["i"] for r in store.query_readonly(ENDLESS, max_rows=3)] == [1, 2, 3]
        with pytest.raises(StorageError, match="max_rows"):
            store.query_readonly("SELECT 1", max_rows=0)


@pytest.mark.asyncio
async def test_mcp_query_reads_only_the_requested_rows(tmp_path: Path) -> None:
    db = tmp_path / "tse.sqlite"
    before = _delete_mode_db(db)
    server = create_server(db_path=str(db))

    async def query(sql: str) -> dict[str, Any]:
        args = {"sql": sql, "limit": 2}
        return (await server.call_tool("query_local_db", args)).structured_content

    cut = await query(ENDLESS)
    assert (cut["row_count"], cut["truncated"], cut["total_rows"]) == (2, True, None)
    full = await query(f"{ENDLESS} LIMIT 2")
    assert (full["row_count"], full["truncated"], full["total_rows"]) == (2, False, 2)
    assert db.read_bytes() == before


def test_socks_support_is_installed() -> None:
    import socksio  # noqa: F401

    assert "socksio" in sys.modules
