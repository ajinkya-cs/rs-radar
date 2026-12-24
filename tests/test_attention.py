"""The optional AssetFeed attention line. Recorded payload shapes, no network."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import Client

from rs_radar import cli
from rs_radar.config import Settings, build_attention
from rs_radar.models import Market
from rs_radar.presenters import attention as present
from rs_radar.providers.attention import AssetFeedAttention, Attention
from rs_radar.scanner import Scanner
from rs_radar.server import build_server
from tests.conftest import mock_http
from tests.fakes import NOW, FakeProvider

pytestmark = pytest.mark.anyio

# Seven daily points ending the day before yesterday: the data always arrives late.
LAST = date.today() - timedelta(days=2)
# Weekends are quieter and the latest day is 3x its own kind, whichever weekday the test runs on.
WEEK = [100 if (LAST - timedelta(days=ago)).weekday() >= 5 else 400 for ago in range(6, -1, -1)]
WEEK[-1] *= 3


def series(values: list[int], end: date = LAST) -> list[dict[str, Any]]:
    start = end - timedelta(days=len(values) - 1)
    return [{"date": str(start + timedelta(days=i)), "value": v} for i, v in enumerate(values)]


def chart(values: list[int], end: date = LAST) -> dict[str, Any]:
    data = {"asset": {"name": "Arweave"}, "kind": "mentions", "series": series(values, end)}
    return {"success": True, "data": data, "meta": None}


DETAILS = {
    "success": True,
    "data": {"id": 1, "symbol": "AR", "name": "Arweave", "type": "coin"},
    "meta": None,
}


def handler(
    seen: list[httpx.Request], values: list[int], end: date = LAST
) -> Callable[[httpx.Request], httpx.Response]:
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/get_crypto_details"):
            return httpx.Response(200, json=DETAILS)
        return httpx.Response(200, json=chart(values, end))

    return handle


async def test_crypto_checks_the_ticker_and_asks_for_seven_days() -> None:
    seen: list[httpx.Request] = []
    async with mock_http(handler(seen, WEEK)) as http:
        got = await AssetFeedAttention(http, "test-key").mentions("AR", Market.CRYPTO)
    assert got is not None
    assert (got.symbol, got.name, got.date, got.mentions) == ("AR", "Arweave", str(LAST), WEEK[-1])
    assert got.times_usual == 3.0
    assert [r.url.path.rsplit("/", 1)[-1] for r in seen] == ["get_crypto_details", "get_chart_data"]
    assert dict(seen[1].url.params) == {
        "class": "crypto",
        "identifier": "AR",
        "kind": "mentions",
        "days": "7",
    }
    assert dict(seen[0].url.params) == {"identifier": "AR"}
    assert all(r.headers["Authorization"] == "Bearer test-key" for r in seen)


async def test_stocks_use_the_ticker_directly() -> None:
    seen: list[httpx.Request] = []
    async with mock_http(handler(seen, WEEK)) as http:
        await AssetFeedAttention(http, "test-key").mentions("NVDA", Market.STOCKS)
    [request] = seen
    assert request.url.params["class"] == "stock"
    assert request.url.params["identifier"] == "NVDA"


def test_line_names_the_day_and_the_multiple() -> None:
    out = present(Attention("AR", "Arweave", "2026-01-07", 1200, 400.0, 2))
    assert out["line"] == (
        "Talked about 3.0x as much as a normal weekday for AR (Arweave): 1,200 mentions on 2026-01-07 "
        "(AssetFeed, normal = median of the 2 weekdays before)"
    )
    assert out["times_usual"] == 3.0


@pytest.mark.parametrize(
    ("latest", "usual", "compared", "start"),
    [
        (100, 400.0, 4, "Talked about 0.2x as much as a normal weekday for AR"),
        (100, 400.0, 1, "Talked about 0.2x as much as on the previous weekday for AR"),
        (50, 0.0, 4, "Mentions for AR: 50 mentions on 2026-01-07, none on the weekdays"),
        (50, None, 0, "Mentions for AR: 50 mentions on 2026-01-07 (AssetFeed), no earlier weekday"),
    ],
)
def test_line_wording(latest: int, usual: float | None, compared: int, start: str) -> None:
    out = present(Attention("AR", None, "2026-01-07", latest, usual, compared))
    assert out["line"].startswith(start)


@pytest.mark.parametrize(
    ("end", "values", "usual", "compared"),
    [
        # Sunday is compared with Saturday only, not with the busier weekdays.
        (date(2026, 1, 11), [500, 520, 480, 510, 490, 90, 99], 90.0, 1),
        # Monday skips the quiet weekend in between.
        (date(2026, 1, 12), [500, 520, 480, 510, 90, 80, 606], 505.0, 4),
        # Saturday with no other weekend day in the data: the count alone.
        (date(2026, 1, 10), [500, 520, 480, 510, 490, 90], None, 0),
        (date(2026, 1, 10), [90], None, 0),
    ],
)
async def test_weekdays_and_weekends_are_never_mixed(
    end: date, values: list[int], usual: float | None, compared: int
) -> None:
    async with mock_http(handler([], values, end)) as http:
        got = await AssetFeedAttention(http, "k").mentions("NVDA", Market.STOCKS)
    assert got is not None
    assert (got.mentions, got.usual, got.days_compared) == (values[-1], usual, compared)
    assert got.times_usual == (None if usual is None else values[-1] / usual)
    assert present(got)["times_usual"] == (None if usual is None else round(values[-1] / usual, 2))


async def test_an_empty_series_is_no_data() -> None:
    async with mock_http(handler([], [])) as http:
        assert await AssetFeedAttention(http, "k").mentions("NVDA", Market.STOCKS) is None


async def test_a_different_coin_is_not_reported() -> None:
    async with mock_http(handler([], WEEK)) as http:
        assert await AssetFeedAttention(http, "k").mentions("ZZZ", Market.CRYPTO) is None


def test_off_without_a_key() -> None:
    settings = Settings.from_env({})
    assert settings.assetfeed_api_key is None
    assert build_attention(settings, mock_http(handler([], WEEK))) is None
    keyed = Settings.from_env({"ASSETFEED_API_KEY": "k"})
    assert build_attention(keyed, mock_http(handler([], WEEK))) is not None


async def plan_with(tmp_path: Path, attention: AssetFeedAttention | None) -> Any:
    scanners = {m: Scanner(FakeProvider(), clock=lambda: NOW) for m in Market}
    server = build_server(Settings(home=tmp_path), scanners, attention)
    async with Client(server) as client:
        result = await client.call_tool("trade_plan", {"symbol": "spike", "market": "stocks"})
    assert not result.is_error, result.content
    return result.structured_content


async def test_trade_plan_is_unchanged_without_a_key(tmp_path: Path) -> None:
    assert "attention" not in await plan_with(tmp_path, None)


async def test_trade_plan_gains_the_line_and_keeps_its_levels(tmp_path: Path) -> None:
    plain = await plan_with(tmp_path, None)
    async with mock_http(handler([], WEEK)) as http:
        data = await plan_with(tmp_path, AssetFeedAttention(http, "k"))
    assert data.pop("attention")["line"].startswith("Talked about 3.0x as much as ")
    assert data == plain


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(401),
        httpx.Response(422, json={"success": False}),
        httpx.Response(429),
        httpx.Response(200, text="<html>"),
        httpx.Response(200, json={"success": True, "data": None}),
    ],
)
async def test_api_failures_never_break_the_plan(tmp_path: Path, response: httpx.Response) -> None:
    async with mock_http(lambda _: response, retries=0) as http:
        data = await plan_with(tmp_path, AssetFeedAttention(http, "secret-key"))
    assert data["plan"]["entry"]
    assert data["attention"]["line"].startswith("Attention unavailable: ")
    assert "secret-key" not in str(data)


@pytest.mark.parametrize("keyed", [False, True])
def test_cli_plan_prints_the_line_only_with_a_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], keyed: bool
) -> None:
    scanners = {m: Scanner(FakeProvider(), clock=lambda: NOW) for m in Market}
    source = AssetFeedAttention(mock_http(handler([], WEEK)), "k") if keyed else None
    monkeypatch.setattr(cli, "build_scanners", lambda *_: scanners)
    monkeypatch.setattr(cli, "build_attention", lambda *_: source)
    cli.main(["plan", "spike", "--market", "stocks"])
    assert ("Talked about 3.0x" in capsys.readouterr().out) is keyed


async def test_a_damaged_body_never_breaks_the_plan(tmp_path: Path) -> None:
    def handle(_: httpx.Request) -> httpx.Response:
        raise httpx.DecodingError("Error -3 while decompressing data")

    async with mock_http(handle, retries=0) as http:
        data = await plan_with(tmp_path, AssetFeedAttention(http, "k"))
    assert data["plan"]["entry"]
    assert data["attention"]["line"].startswith("Attention unavailable: ")


@pytest.mark.parametrize(
    "points",
    [
        '[{"date": "2026-01-07", "value": 1e999}]',
        '[{"date": "2026-01-07", "value": NaN}]',
        f'[{{"date": "2026-01-07", "value": {10**400}}}]',
        f'[{{"date": "2026-01-06", "value": {10**400}}}, {{"date": "2026-01-07", "value": 5}}]',
        '[{"date": "2026-01-07", "value": -5}]',
        '[{"date": "2026-01-07", "value": true}]',
        '[{"date": "2026-01-07", "value": "12"}]',
        '[{"date": "soon", "value": 5}]',
        '[{"date": null, "value": 5}]',
    ],
)
async def test_impossible_numbers_and_dates_are_not_shown(tmp_path: Path, points: str) -> None:
    body = f'{{"success": true, "data": {{"asset": {{"name": "Nvidia"}}, "series": {points}}}}}'
    async with mock_http(lambda _: httpx.Response(200, text=body), retries=0) as http:
        data = await plan_with(tmp_path, AssetFeedAttention(http, "k"))
    assert data["plan"]["entry"]
    assert data["attention"] == {
        "line": "Attention unavailable: api.assetfeed.com returned an unexpected response"
    }


async def test_a_name_that_is_not_text_is_left_out(tmp_path: Path) -> None:
    body = {"success": True, "data": {"asset": {"name": 5}, "series": series([10])}}
    async with mock_http(lambda _: httpx.Response(200, json=body)) as http:
        data = await plan_with(tmp_path, AssetFeedAttention(http, "k"))
    assert data["attention"]["mentions"] == 10
