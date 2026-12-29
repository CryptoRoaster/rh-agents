"""What other ways of keeping the score history would save, and what they would cost.

A simulator, not a tool: it reads a bounded sample of whole market histories and
computes. It has no way to change, move or delete a row, and no command turns any
of this on.

    R0  everything as it is
    R1  each evaluation result stored once (`compact.py`)
    R2  older rows in a compressed archive
    R3  older rows thinned to one an hour
    R4  rows older than 7 … 365 days gone
    R5  only rows on which the result changed

R1 and R2 are called LOSSLESS only after this very run has packed the sample, unpacked it
and found every column of every row again. For the others the run counts what they
would have changed: readings the Signal Intelligence takes from the history and
market classes of recorded research signals.
"""

from __future__ import annotations

import random
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Final

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from src.solana.markets import compact, forecast, rules, segments, storage
from src.solana.markets import sql as m
from src.solana.markets.storage import ESTIMATED, HISTORY, MEASURED, SIMULATED, UNKNOWN
from src.solana.signals import marketport
from src.solana.wallets import sql as t
from src.solana.wallets.research import rules as research
from src.solana.wallets.research.history import utc

LOSSLESS: Final = "LOSSLESS"
POTENTIALLY_LOSSY: Final = "POTENTIALLY_LOSSY"
LOSSY: Final = "LOSSY"
NOT_VERIFIED: Final = "NOT_VERIFIED"

SAMPLE_ROWS: Final = 20_000
MAX_SAMPLE_ROWS: Final = 50_000  # about 25 s and 0.7 GB in this process
MAX_PROBES: Final = 6_000
RETENTION_DAYS: Final = (7, 14, 30, 60, 90, 180, 365)
ARCHIVE_AFTER_DAYS: Final = 30
THIN_AFTER_DAYS: Final = 7
HORIZONS: Final = (30, 90, 180, 365, 730)
FORWARD_HOURS: Final = 720  # the longest horizon of the running forward validations
# Physical bytes with indexes, measured on PostgreSQL 17 and checked by a test.
HISTORY_ROW: Final = 130  # freshly written
UPDATED_ROW: Final = 210  # after nine confirmations with vacuum: what a running table takes
MARKET_ROW: Final = 240

Rows = list[dict[str, Any]]


# ------------------------------------------------------------------------------ reading


@dataclass(frozen=True)
class Sample:
    rows: Rows
    complete: bool
    signals: list[tuple[str, datetime, int | None]]  # mint, moment, token age


async def sample(session: AsyncSession, limit: int = SAMPLE_ROWS, start: str = "") -> Sample:
    """Whole histories of neighbouring addresses, along the primary key. Addresses are
    random, so neighbours are a random draw; the market the limit cuts is left out."""
    if not 1 <= limit <= MAX_SAMPLE_ROWS:
        raise storage.StorageRefused(f"SAMPLE_ROWS: 1..{MAX_SAMPLE_ROWS}")
    sh = m.score_history.c
    found = await session.execute(
        select(m.score_history)
        .where(tuple_(sh.chain, sh.mint) >= (rules.CHAIN, start))
        .order_by(sh.chain, sh.mint, sh.as_of, sh.rules_version)
        .limit(limit + 1)
    )
    rows = [compact.plain(r) for r in found]
    complete = len(rows) <= limit and not start
    if len(rows) > limit:
        cut = rows[-1]["mint"]
        rows = [r for r in rows if r["mint"] != cut]
    known = {r["mint"] for r in rows}
    rs = t.research_signals.c
    signals = [
        (r.mint, utc(r.signal_at), r.token_age)
        for r in await session.execute(
            select(rs.mint, rs.signal_at, rs.token_age).where(
                rs.protocol == research.PROTOCOL, rs.variant.in_(segments.VARIANTS)
            )
        )
        if r.mint in known
    ]
    return Sample(rows, complete, signals)


# ----------------------------------------------------------------------- representations


def by_market(rows: Rows) -> dict[str, Rows]:
    found: dict[str, Rows] = defaultdict(list)
    for row in rows:
        found[row["mint"]].append(row)
    for items in found.values():
        items.sort(key=lambda r: r["as_of"])
    return found


def thinned(rows: Rows) -> Rows:
    """R3: the last row of every hour of a market."""
    kept = {(r["chain"], r["mint"], r["as_of"].replace(minute=0, second=0, microsecond=0)): r
            for r in sorted(rows, key=lambda r: r["as_of"])}  # fmt: skip
    return list(kept.values())


def events(rows: Rows) -> Rows:
    """R5: a row only when the result differs from the one before. Nothing is stretched
    over the gap: that would claim an observation nobody made."""
    found: Rows = []
    for items in by_market(rows).values():
        last = None
        for row in items:
            key = compact.content_key(row)
            if key != last:
                found.append(row)
            last = key
    return found


def newer(rows: Rows, now: datetime, days: int) -> Rows:
    """R4: what was still confirmed inside the last `days`."""
    return [r for r in rows if r["confirmed_at"] >= now - timedelta(days=days)]


# ----------------------------------------------------------------------------- effects


def probes(rows: Rows) -> list[tuple[str, datetime]]:
    """Moments at which a reading could change: the edges of every row, and just beyond."""
    second = timedelta(seconds=1)
    found = {
        (r["mint"], at)
        for r in rows
        for at in (
            r["as_of"] - second,
            r["as_of"],
            r["recorded_at"],
            r["confirmed_at"],
            r["confirmed_at"] + marketport.MAX_AGE,
            r["confirmed_at"] + marketport.MAX_AGE + second,
        )
    }
    ordered = sorted(found)
    if len(ordered) <= MAX_PROBES:
        return ordered
    # Drawn, not every n-th: the edges repeat in a pattern that a fixed step would follow.
    return sorted(random.Random(MAX_PROBES).sample(ordered, MAX_PROBES))


def _readings(rows: Rows, asked: Sequence[tuple[str, datetime]]) -> list[dict[str, Any]]:
    """The Signal Intelligence's own reader, over these rows."""
    wanted = {mint for mint, _ in asked}
    book = marketport.Book("AVAILABLE", 1)
    for row in rows:
        if row["mint"] in wanted:
            book.rows.setdefault(row["mint"], []).append(SimpleNamespace(**row))
    return [book.at(mint, at).as_dict() for mint, at in asked]


def _segments(rows: Rows, signals: Sequence[tuple[str, datetime, int | None]]) -> list[str]:
    """The segment of every signal, as `segments.assignments` decides it."""
    history = {
        mint: [segments.Past(r["as_of"], r["confirmed_at"], r["classes"]) for r in items
               if r["rules_version"] == rules.VERSION]
        for mint, items in by_market(rows).items()
    }  # fmt: skip
    found = []
    for mint, at, age in signals:
        known = history.get(mint, [])
        index = bisect_right([p.as_of for p in known], at) - 1
        found.append(segments.segment(age, known[index] if index >= 0 else None, at))
    return found


class Effects:
    """What readers of the history would see differently with other rows in its place."""

    def __init__(self, sampled: Sample) -> None:
        self.sampled = sampled
        self.asked = probes(sampled.rows)
        self.readings = _readings(sampled.rows, self.asked)
        self.segments = _segments(sampled.rows, sampled.signals)
        self.digest = compact.digest(sampled.rows)

    def _same(self, after: Rows) -> bool:
        """Spelled out only when needed: fewer rows are never the same, these very rows are."""
        rows = self.sampled.rows
        if len(after) != len(rows):
            return False
        if all(a is b for a, b in zip(after, rows, strict=True)):
            return True
        return self.digest == compact.digest(after)

    def of(self, after: Rows) -> dict[str, Any]:
        readings = _readings(after, self.asked)
        moved = _segments(after, self.sampled.signals)
        return {
            "rows": len(self.sampled.rows),
            "rows_missing": len(self.sampled.rows) - len(after),
            "readings_checked": len(self.asked),
            "readings_changed": sum(a != b for a, b in zip(self.readings, readings, strict=True)),
            "signals_checked": len(self.sampled.signals),
            "signals_in_another_class": sum(
                a != b for a, b in zip(self.segments, moved, strict=True)
            ),
            "identical": self._same(after),
        }


def verdict(found: Mapping[str, Any]) -> str:
    """Lossless is a result, never a claim: every column of every row came back."""
    same = found["identical"] and not found["rows_missing"]
    quiet = not found["readings_changed"] and not found["signals_in_another_class"]
    return LOSSLESS if same and quiet and found["rows"] else NOT_VERIFIED


# -------------------------------------------------------------------------------- sizes


@dataclass(frozen=True)
class Shape:
    """What the sample says about the whole table, and what the forecast adds to it."""

    rows: int  # in the table now
    width: float  # physical bytes a row
    markets: float  # distinct markets per row, in the sample
    results: float  # distinct results per row, in the sample
    new_results: float  # the same among its newest quarter: what later rows still add
    archived_width: float  # bytes a row in the archive
    thin_share: float
    event_share: float
    coming: Sequence[float]  # history rows of each coming day
    arrivals: float  # newly observed markets a day
    ages: Sequence[float] = ()  # days since each sampled row was last confirmed, rising

    def younger(self, days: float) -> float:
        """Rows of today's table last confirmed less than `days` ago."""
        return self.rows * bisect_right(self.ages, days) / len(self.ages) if self.ages else 0.0

    def compact_bytes(
        self,
        rows_added: float,
        markets_added: float,
        unique: bool = False,
        row: int = UPDATED_ROW,
    ) -> float:
        results = self.rows * self.results + rows_added * (1.0 if unique else self.new_results)
        return (
            (self.rows + rows_added) * row
            + (self.rows * self.markets + markets_added) * MARKET_ROW
            + results * self.width
        )


def shape_of(
    sampled: Sample,
    table: Mapping[str, Any] | None,
    rates: forecast.Rates | None,
    now: datetime,
) -> Shape | None:
    width = forecast.per_row(table)
    rows = sampled.rows
    if width is None or not rows or table is None:
        return None
    packed = compact.pack(rows)
    ordered = sorted(rows, key=lambda r: r["as_of"])
    border = len(ordered) * 3 // 4
    earlier = {compact.content_key(r) for r in ordered[:border]}
    late = {compact.content_key(r) for r in ordered[border:]} - earlier
    return Shape(
        rows=int(table["rows"]),
        width=width,
        markets=len(packed.markets) / len(rows),
        results=len(packed.results) / len(rows),
        new_results=len(late) / max(1, len(ordered) - border),
        archived_width=len(compact.archive(rows)) / len(rows),
        thin_share=len(thinned(rows)) / len(rows),
        event_share=len(events(rows)) / len(rows),
        coming=() if rates is None else forecast.history_rows(rates, "expected", HORIZONS[-1]),
        arrivals=0.0 if rates is None else rates.arrivals * 24,
        ages=sorted((now - r["confirmed_at"]).total_seconds() / 86_400 for r in rows),
    )


def _kept(shape: Shape, horizon: int, days: int) -> float:
    """Rows of the last `days` at the end of the horizon."""
    recent = sum(shape.coming[max(0, horizon - days) : horizon])
    return recent + (shape.younger(days - horizon) if horizon < days else 0)


SIZES: Final[dict[str, Callable[[Shape, int], float]]] = {
    "R0": lambda s, h: (s.rows + sum(s.coming[:h])) * s.width,
    "R1": lambda s, h: s.compact_bytes(sum(s.coming[:h]), s.arrivals * h),
    "R2": lambda s, h: (
        _kept(s, h, ARCHIVE_AFTER_DAYS) * s.width
        + (s.rows + sum(s.coming[:h]) - _kept(s, h, ARCHIVE_AFTER_DAYS)) * s.archived_width
    ),
    "R3": lambda s, h: (
        (
            _kept(s, h, THIN_AFTER_DAYS)
            + (s.rows + sum(s.coming[:h]) - _kept(s, h, THIN_AFTER_DAYS)) * s.thin_share
        )
        * s.width
    ),
    "R5": lambda s, h: (s.rows + sum(s.coming[:h])) * s.event_share * s.width,
}


def _saving(shape: Shape | None, size: Callable[[Shape, int], float]) -> dict[str, Any]:
    """Bytes now and at every horizon, against R0 at the same moment."""
    if shape is None:
        return {"status": UNKNOWN, "now": None, "horizons": {}}

    def pair(horizon: int) -> dict[str, Any]:
        whole, other = SIZES["R0"](shape, horizon), size(shape, horizon)
        return {
            "bytes": round(other),
            "saved": round(whole - other),
            "share": round(1 - other / whole, 4) if whole else 0.0,
        }

    return {
        "status": SIMULATED,
        "now": pair(0),
        "horizons": {str(h): pair(h) for h in HORIZONS} if shape.coming else {},
    }


# ------------------------------------------------------------------------------ report

NAMES: Final[dict[str, str]] = {
    "R0": "Vollständige Speicherung wie heute",
    "R1": "Jedes Bewertungsergebnis nur einmal speichern",
    "R2": f"Zeilen älter als {ARCHIVE_AFTER_DAYS} Tage in ein geprüftes Archiv",
    "R3": f"Zeilen älter als {THIN_AFTER_DAYS} Tage auf eine je Stunde verdichten",
    "R4": "Zeilen nach einer festen Frist entfernen",
    "R5": "Nur Zeilen mit geändertem Ergebnis behalten",
}
NOTES: Final[dict[str, dict[str, str]]] = {
    "R0": {
        "recovery": "Nichts wiederherzustellen",
        "replay": "Unverändert",
        "research": "Unverändert",
        "future": "Alle Fragen bleiben offen",
        "risk": "Belegt am meisten Speicher",
    },
    "R1": {
        "recovery": "Jede Zeile lässt sich spaltengleich zurückgewinnen",
        "replay": "Unverändert, geprüft an der Stichprobe dieses Laufs",
        "research": "Unverändert; Leser brauchen die wiederhergestellte Sicht",
        "future": "Alle Fragen bleiben offen",
        "risk": "Umstellung des Schreibwegs nötig. Mit belegten USD-Werten gibt es mehr "
        "verschiedene Ergebnisse und die Ersparnis sinkt",
    },
    "R2": {
        "recovery": "Nur vollständig und mit Prüfsumme, sonst gar nicht",
        "replay": "Erst nach dem Zurückladen möglich",
        "research": "Die Segmentberechnung liest die ganze Historie und müsste das Archiv kennen",
        "future": "Offen, aber mit Umweg",
        "risk": "Ein beschädigtes Archiv ohne Sicherung wäre ein Verlust",
    },
    "R3": {
        "recovery": "Nicht möglich",
        "replay": "Weicht ab: Wechsel innerhalb einer Stunde fehlen",
        "research": "Marktklassen früherer Signale können sich ändern",
        "future": "Kurze Wechsel und ihre Dauer sind verloren",
        "risk": "Unwiederbringlicher Verlust von Belegen",
    },
    "R4": {
        "recovery": "Nicht möglich",
        "replay": "Vor der Frist nicht mehr möglich",
        "research": "Signale vor der Frist verlieren ihre Marktklasse",
        "future": "Ältere Zeiträume sind nicht mehr prüfbar",
        "risk": "Unwiederbringlicher Verlust; begünstigt Märkte, die heute noch handeln",
    },
    "R5": {
        "recovery": "Nicht möglich",
        "replay": "Weicht ab: spätere Bestätigungen fehlen, Bewertungen gelten als veraltet",
        "research": "Unveränderte Märkte wirken unbeobachtet",
        "future": "Beobachtungslücken sind nicht mehr von Bestätigungen zu trennen",
        "risk": "Unwiederbringlicher Verlust von Beobachtungszeit",
    },
}


def _entry(key: str, grade: str, sizes: Mapping[str, Any], effect: Mapping[str, Any] | None,
           rows: int | None) -> dict[str, Any]:  # fmt: skip
    return {
        "key": key,
        "name": NAMES[key],
        "grade": grade,
        "recommended": key == "R1" and grade == LOSSLESS,
        "tables": [HISTORY],
        "rows_touched": rows,
        "sizes": sizes,
        "effects": effect,
        **NOTES[key],
    }


def report(
    sampled: Sample, table: Mapping[str, Any] | None, rates: forecast.Rates | None, now: datetime
) -> dict[str, Any]:
    shape = shape_of(sampled, table, rates, now)
    rows = sampled.rows
    total = None if table is None else table.get("rows")

    def scaled(share: float) -> int | None:
        return None if total is None else round(total * share)

    oldest = min((r["as_of"] for r in rows), default=None)
    first_signal = min((at for _, at, _ in sampled.signals), default=None)

    check = Effects(sampled)
    unpacked = check.of(compact.unpack(compact.pack(rows)))
    restored = check.of(_archived(rows))
    thin, event = check.of(thinned(rows)), check.of(events(rows))
    items = [
        _entry("R0", LOSSLESS, _saving(shape, SIZES["R0"]), None, 0),
        _entry("R1", verdict(unpacked), _saving(shape, SIZES["R1"]), unpacked, total),
        _entry("R2", verdict(restored), _saving(shape, SIZES["R2"]), restored, None),
        _entry("R3", LOSSY, _saving(shape, SIZES["R3"]), thin, None),
        _entry("R4", LOSSY, _saving(None, SIZES["R0"]), None, None),
        _entry("R5", LOSSY, _saving(shape, SIZES["R5"]), event, None),
    ]
    items[2]["rows_touched"] = scaled(_older(rows, now, ARCHIVE_AFTER_DAYS))
    items[3]["rows_touched"] = scaled(_older(rows, now, THIN_AFTER_DAYS))
    items[4]["periods"] = [_period(check, shape, now, days, scaled) for days in RETENTION_DAYS]
    items[5]["rows_touched"] = scaled(event["rows_missing"] / len(rows) if rows else 0)
    return {
        "at": now.isoformat(),
        "sample": {
            "status": MEASURED if sampled.complete else ESTIMATED,
            "complete": sampled.complete,
            "rows": len(rows),
            "of_rows": total,
            "markets": len({r["mint"] for r in rows}),
            "different_results": len({compact.content_key(r) for r in rows}),
            "signals": len(sampled.signals),
            "oldest": None if oldest is None else oldest.isoformat(),
            "first_signal": None if first_signal is None else first_signal.isoformat(),
        },
        "scenarios": items,
        # If no result ever repeated again: the floor of what R1 can save.
        "worst_case": None
        if shape is None or not shape.coming
        else _saving(
            shape,
            lambda s, h: s.compact_bytes(sum(s.coming[:h]), s.arrivals * h, unique=True),
        ),
        "note": "Nur gerechnet. Es wurde nichts verändert, verschoben oder gelöscht.",
    }


def _archived(rows: Rows) -> Rows:
    """The rows out of their own archive. One that refuses itself has saved nothing."""
    try:
        return compact.restore(compact.archive(rows))
    except compact.ArchiveDamaged:
        return []


def _older(rows: Rows, now: datetime, days: int) -> float:
    return 1 - len(newer(rows, now, days)) / len(rows) if rows else 0.0


def _period(
    check: Effects,
    shape: Shape | None,
    now: datetime,
    days: int,
    scaled: Callable[[float], int | None],
) -> dict[str, Any]:
    rows = check.sampled.rows
    return {
        "days": days,
        "grade": LOSSY,
        "rows_touched_now": scaled(_older(rows, now, days)),
        "sizes": _saving(shape, lambda s, h: _kept(s, h, days) * s.width),
        # A validation compares a signal with its past: shorter than that breaks it.
        "shorter_than_forward_validation": days * 24 < FORWARD_HOURS,
        "effects_now": check.of(newer(rows, now, days)),
    }


def summary(found: Mapping[str, Any], database: str) -> dict[str, Any]:
    """The line kept in the measuring file, for the page: results, no market."""
    return {
        "format": storage.FORMAT,
        "kind": "SIMULATION",
        "at": found["at"],
        "database": database,
        "sample": found["sample"],
        "scenarios": [
            {k: s[k] for k in ("key", "name", "grade", "recommended", "sizes", "risk", "recovery")}
            | ({"periods": [{k: p[k] for k in ("days", "grade", "sizes")} for p in s["periods"]]}
               if "periods" in s else {})
            for s in found["scenarios"]
        ],
    }  # fmt: skip


__all__ = ["Sample", "report", "sample", "summary"]
