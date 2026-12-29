"""GeckoTerminal's Solana pools and candles, parsed. Pure: no request is made here.

Read from its documentation on 2026-12-29 (no data endpoint was called):

- `GET /networks/solana/pools?include=base_token,quote_token,dex&sort=…&page=…`
  lists 20 pools a page, sorted by 24 h volume or transactions. It is a ranking
  by activity and not a complete listing, so it says nothing about quiet markets.
- `GET /networks/solana/pools/{pool}/ohlcv/minute?aggregate=5&limit=1000` gives up
  to 1000 bars. Bars without a trade are left out, so within the span the answer
  covers a missing bar is the provider's statement that nothing traded.

Everything here is the provider's word. It selects candidates and never proves
security, and a stated pool is VERIFIED only by reading its account on chain.
An answer that does not have the documented shape is refused as a whole, one
malformed pool is rejected alone with its reason.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from src.solana.markets import money, rules
from src.solana.wallets.address import AddressError, canonical

SOURCE_KEY: Final = "directory:geckoterminal"
NETWORK: Final = "solana"
PAGE_SIZE: Final = 20
MAX_PAGES: Final = 10
SORTS: Final = ("h24_volume_usd_desc", "h24_tx_count_desc")
WINDOWS: Final = ("m5", "m15", "m30", "h1", "h6", "h24")
BAR_LIMIT: Final = 1_000
CLOCK_TOLERANCE: Final = timedelta(minutes=2)
VENUES: Final[dict[str, str]] = {
    "pumpswap": "PUMP_AMM",
    "pump-fun": "CURVE",
    "raydium": "RAYDIUM",
    "raydium-clmm": "RAYDIUM",
    "raydium-cp": "RAYDIUM",
    "orca": "ORCA",
    "meteora": "METEORA",
    "meteora-damm-v2": "METEORA",
}


class DirectoryContractError(ValueError):
    """The answer does not have the documented shape."""


@dataclass(frozen=True)
class Listing:
    pool: str
    mint: str
    quote_mint: str
    symbol: str | None
    name: str | None
    quote_symbol: str | None
    venue: str
    dex: str
    pool_created_at: datetime | None
    liquidity_usd: Decimal | None
    price_usd: Decimal | None
    quote_price_usd: Decimal | None
    windows: dict[str, dict[str, Any]]


@dataclass(frozen=True)
class Rejected:
    reference: str
    reason: str
    mint: str | None = None


@dataclass(frozen=True)
class Page:
    listings: tuple[Listing, ...]
    rejected: tuple[Rejected, ...]


@dataclass(frozen=True)
class ParsedBar:
    start: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume_usd: Decimal


@dataclass(frozen=True)
class Candles:
    pool: str
    bars: tuple[ParsedBar, ...]
    start: datetime | None  # the span the answer speaks for
    end: datetime | None


def pools_path() -> str:
    return f"networks/{NETWORK}/pools"


def pools_query(page: int, sort: str = SORTS[0]) -> dict[str, str | int]:
    if not 1 <= page <= MAX_PAGES or sort not in SORTS:
        raise ValueError("Outside the documented paging")
    return {"include": "base_token,quote_token,dex", "sort": sort, "page": page}


def candles_path(pool: str) -> str:
    return f"networks/{NETWORK}/pools/{canonical(pool)}/ohlcv/minute"


def candles_query(limit: int = BAR_LIMIT) -> dict[str, str | int]:
    return {
        "aggregate": 5,
        "limit": min(max(1, limit), BAR_LIMIT),
        "currency": "usd",
        "token": "base",
        "include_empty_intervals": "false",
    }


def _mapping(value: Any) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise DirectoryContractError("OBJECT_EXPECTED")
    return value


def _decimal(value: Any, *, positive: bool = False) -> Decimal | None:
    """A finite number, or None: a value that cannot be read is unknown, not zero."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    if not number.is_finite() or number < 0 or (positive and number == 0):
        return None
    return number


def _signed(value: Any) -> float | None:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return float(number) / 100 if number.is_finite() else None


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else None


def _text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    clean = "".join(ch for ch in value if ch.isprintable()).strip()
    return clean[:limit] or None


def _address(value: Any) -> str:
    try:
        return canonical(str(value))
    except AddressError:
        raise ValueError("NOT_AN_ADDRESS") from None


def _related(item: Mapping[str, Any], name: str) -> str:
    data = _mapping(_mapping(_mapping(item.get("relationships")).get(name)).get("data"))
    return str(data.get("id"))


def parse_pools(payload: Any, *, received_at: datetime) -> Page:
    body = _mapping(payload)
    items = body.get("data")
    if not isinstance(items, list) or len(items) > PAGE_SIZE:
        raise DirectoryContractError("POOL_LIST_EXPECTED")
    included = {
        (str(i.get("type")), str(i.get("id"))): i["attributes"]
        for i in body.get("included") or []
        if isinstance(i, Mapping) and isinstance(i.get("attributes"), Mapping)
    }
    found: list[Listing] = []
    rejected: list[Rejected] = []
    for item in items:
        reference = str(item.get("id"))[:80] if isinstance(item, Mapping) else "?"
        try:
            found.append(_listing(_mapping(item), included, received_at))
        except _Refused as refused:
            rejected.append(Rejected(reference, refused.reason, refused.mint))
        except DirectoryContractError:
            rejected.append(Rejected(reference, "MALFORMED"))
    return Page(tuple(found), tuple(rejected))


class _Refused(Exception):
    def __init__(self, reason: str, mint: str | None = None) -> None:
        super().__init__(reason)
        self.reason, self.mint = reason, mint


def _listing(
    item: Mapping[str, Any],
    included: Mapping[tuple[str, str], Mapping[str, Any]],
    received_at: datetime,
) -> Listing:
    reference = str(item.get("id"))
    if not reference.startswith(f"{NETWORK}_"):
        raise _Refused("OTHER_NETWORK")
    attributes = _mapping(item.get("attributes"))
    base_id, quote_id = _related(item, "base_token"), _related(item, "quote_token")
    base, quote = included.get(("token", base_id), {}), included.get(("token", quote_id), {})
    try:
        pool = _address(attributes.get("address"))
        base_mint = _address(base.get("address") or base_id.removeprefix(f"{NETWORK}_"))
        quote_mint = _address(quote.get("address") or quote_id.removeprefix(f"{NETWORK}_"))
    except ValueError:
        raise _Refused("NOT_AN_ADDRESS") from None
    # The token is identified by its mint alone; a symbol is only shown.
    if base_mint == quote_mint:
        raise _Refused("SAME_TOKEN_TWICE", base_mint)
    base_price = _decimal(attributes.get("base_token_price_usd"), positive=True)
    quote_price = _decimal(attributes.get("quote_token_price_usd"), positive=True)
    base_facts, quote_facts, flipped = base, quote, False
    if base_mint in money.QUOTES and quote_mint not in money.QUOTES:
        base_mint, quote_mint = quote_mint, base_mint
        base_price, quote_price = quote_price, base_price
        base_facts, quote_facts, flipped = quote, base, True
    if base_mint in money.QUOTES:
        raise _Refused("QUOTE_PAIR", base_mint)
    if quote_mint not in money.QUOTES:
        raise _Refused("QUOTE_UNSUPPORTED", base_mint)
    created = _time(attributes.get("pool_created_at"))
    if created is not None and created > received_at + CLOCK_TOLERANCE:
        raise _Refused("CREATED_IN_THE_FUTURE", base_mint)
    dex = _related(item, "dex")
    volumes = _mapping(attributes.get("volume_usd") or {})
    counts = _mapping(attributes.get("transactions") or {})
    changes = _mapping(attributes.get("price_change_percentage") or {})
    windows: dict[str, dict[str, Any]] = {}
    for name in WINDOWS:
        volume, count = _decimal(volumes.get(name)), _mapping(counts.get(name) or {})
        buys, sells = _count(count.get("buys")), _count(count.get("sells"))
        buyers, sellers = _count(count.get("buyers")), _count(count.get("sellers"))
        if flipped:  # the directory counts from its own base token's side
            buys, sells, buyers, sellers = sells, buys, sellers, buyers
        windows[name] = {
            "volume_usd": None if volume is None else float(volume),
            "buys": buys,
            "sells": sells,
            "buyers": buyers,
            "sellers": sellers,
            # A percentage of the other token's price cannot be turned around exactly.
            "price_change": None if flipped else _signed(changes.get(name)),
        }
    return Listing(
        pool=pool,
        mint=base_mint,
        quote_mint=quote_mint,
        symbol=_text(base_facts.get("symbol"), 40),
        name=_text(base_facts.get("name"), 120),
        quote_symbol=_text(quote_facts.get("symbol"), 20),
        venue=VENUES.get(dex, "OTHER"),
        dex=dex[:40],
        pool_created_at=created,
        liquidity_usd=_decimal(attributes.get("reserve_in_usd")),
        price_usd=base_price,
        quote_price_usd=quote_price,
        windows=windows,
    )


def parse_candles(payload: Any, *, pool: str, mint: str, received_at: datetime) -> Candles:
    """Completed 5-minute bars. The bar still forming is dropped, and the span ends
    before it: what is not finished is not known."""
    body = _mapping(payload)
    rows = _mapping(_mapping(body.get("data")).get("attributes")).get("ohlcv_list")
    base = _mapping(_mapping(body.get("meta") or {}).get("base") or {}).get("address")
    if base != mint:  # the answer must be about the token that was asked for
        raise DirectoryContractError("BASE_TOKEN_MISMATCH")
    if not isinstance(rows, list) or len(rows) > BAR_LIMIT:
        raise DirectoryContractError("BAR_LIST_EXPECTED")
    step = int(rules.STEP.total_seconds())
    completed = int(received_at.timestamp()) // step * step
    found: dict[int, ParsedBar] = {}
    for row in rows:
        if not isinstance(row, Sequence) or isinstance(row, str) or len(row) != 6:
            raise DirectoryContractError("BAR_EXPECTED")
        stamp = row[0]
        if not isinstance(stamp, int) or isinstance(stamp, bool) or stamp % step:
            raise DirectoryContractError("BAR_NOT_ON_THE_GRID")
        if stamp + step > completed:
            continue
        values = [_decimal(v, positive=i < 4) for i, v in enumerate(row[1:])]
        if any(v is None for v in values):
            raise DirectoryContractError("BAR_VALUE_UNREADABLE")
        o, h, low, c, volume = (v for v in values if v is not None)
        if not low <= min(o, c) <= max(o, c) <= h or stamp in found:
            raise DirectoryContractError("BAR_INCONSISTENT")
        found[stamp] = ParsedBar(datetime.fromtimestamp(stamp, UTC), o, h, low, c, volume)
    bars = tuple(found[k] for k in sorted(found))
    if not bars:  # nothing to anchor a span on: the answer proves no silence
        return Candles(pool, (), None, None)
    return Candles(pool, bars, bars[0].start, datetime.fromtimestamp(completed, UTC))
