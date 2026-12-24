"""Optional "is anyone talking about it" context for trade plans, from AssetFeed daily mention counts.

Opt-in through ``ASSETFEED_API_KEY``. It is context only and never feeds the signal score: the counts
are daily and arrive late, far too slow for the 5m analytics. API reference:
https://assetfeed.com/market-data/api
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from statistics import median
from typing import Any

import httpx

from rs_radar.errors import DataSourceError, RsRadarError
from rs_radar.http import HttpClient
from rs_radar.models import Market

API = "https://api.assetfeed.com/api/v2"
DAYS = 7
MAX_MENTIONS = 1_000_000_000  # far above any real daily count


@dataclass(frozen=True, slots=True)
class Attention:
    symbol: str
    name: str | None
    date: str  # UTC day of the latest point, usually a day or two behind today
    mentions: int
    usual: float | None  # median of the earlier days of the same kind, None if the window has none
    days_compared: int

    @property
    def day_kind(self) -> str:
        return _day_kind(self.date)

    @property
    def times_usual(self) -> float | None:
        return self.mentions / self.usual if self.usual else None


class AssetFeedAttention:
    def __init__(self, http: HttpClient, api_key: str) -> None:
        self._http = http
        self._headers = {"Authorization": f"Bearer {api_key}"}

    async def mentions(self, symbol: str, market: Market) -> Attention | None:
        """The latest day of mentions, or ``None`` if there is no data.

        Weekends can be far quieter than weekdays, so the day is only compared with days of its own kind.
        """
        try:
            identifier = symbol if market is Market.STOCKS else await self._coin(symbol)
            if identifier is None:
                return None
            data = await self._get(
                "get_chart_data",
                {
                    "class": "stock" if market is Market.STOCKS else "crypto",
                    "identifier": identifier,
                    "kind": "mentions",
                    "days": DAYS,
                },
            )
            points = sorted(
                (date.fromisoformat(p["date"]).isoformat(), _count(p["value"])) for p in data["series"]
            )
            if not points:
                return None
            *earlier, (day, latest) = points
            same_kind = [v for d, v in earlier if _day_kind(d) == _day_kind(day)]
            name = data["asset"].get("name")
            return Attention(
                symbol=symbol,
                name=name if isinstance(name, str) else None,
                date=day,
                mentions=latest,
                usual=float(median(same_kind)) if same_kind else None,
                days_compared=len(same_kind),
            )
        # HttpClient handles transport errors; a body that cannot be decoded is a different httpx error.
        except (httpx.HTTPError, AttributeError, KeyError, TypeError, ValueError) as exc:
            raise DataSourceError("api.assetfeed.com returned an unexpected response") from exc

    async def _coin(self, symbol: str) -> str | None:
        # The details lookup can match a different coin, so the ticker is checked first.
        coin = await self._get("get_crypto_details", {"identifier": symbol})
        return str(coin["symbol"]) if coin and coin["symbol"].upper() == symbol.upper() else None

    async def _get(self, endpoint: str, params: dict[str, str | int]) -> Any:
        payload = await self._http.get_json(f"{API}/{endpoint}", params=params, headers=self._headers)
        return payload["data"]


def _count(value: Any) -> int:
    # JSON can also carry Infinity, NaN, huge integers and booleans, none of which is a count.
    if type(value) not in (int, float) or not 0 <= value <= MAX_MENTIONS:
        raise ValueError("not a mention count")
    return int(value)


def _day_kind(day: str) -> str:
    return "weekend day" if date.fromisoformat(day).weekday() >= 5 else "weekday"


async def lookup(source: AssetFeedAttention, symbol: str, market: Market) -> Attention | str:
    """Like :meth:`AssetFeedAttention.mentions`, but a failure becomes a message, never an exception."""
    try:
        found = await source.mentions(symbol, market)
    except RsRadarError as exc:
        return f"Attention unavailable: {exc}"
    return found or f"Attention unavailable: no recent mention data for {symbol}"
