"""Paper trading results of the stream paper pilots, read-only, for the cockpit.

Each pilot keeps its own run directory (``<root>/stream-paper-pilot-NN``): the
plan and its issue, the run's brief (``run.out``) and result, the evaluation
study (``eval/studies``), the replay check and the watchdog's journal. This
module reads those files and nothing else: it writes nothing, starts nothing,
asks no provider and opens no database. Every figure is a virtual book's
(``HYPOTHETICAL_NOT_EXECUTABLE``); ``trade_release`` stays ``NOT_GRANTED``.

The study keeps only the agents' book whole. The other two compared books
(FLOW_MOMENTUM, FIRST_SECURE_INSTANT) keep their totals there; their single
positions are read again from the recorded result with the same offline code
(``streampaper.books``) and shown only when that reading reproduces the
study's totals exactly. A book is never mixed with another pilot's, a missing
file is said, never filled in, and a position without a proven exit stays
unresolved: no sale and no result is made up for it.
"""

import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

ROOT_ENV: Final = "SOLANA_PAPER_PILOT_ROOT"
DEFAULT_ROOT: Final = Path.home() / ".local" / "share" / "rh-solana-intelligence"
PILOT_DIR: Final = re.compile(r"^stream-paper-pilot-(\d{2,3})$")
RULES: Final = ("AGENTS", "FLOW_MOMENTUM", "FIRST_SECURE_INSTANT")
LABEL: Final = "HYPOTHETICAL_NOT_EXECUTABLE (virtual book, no order, no fill on any chain)"
VIEW: Final = "paper-trading-view-v1"
MAX_FILE_BYTES: Final = 64 * 1024 * 1024
# The totals a recorded study keeps per book (`streampaper.evaluate`'s keep list):
# a book read again must equal the study in every one of them.
COMPARED: Final = (
    "entries",
    "exits_evidenced",
    "exits_unevidenced",
    "pnl_before_costs_lamports",
    "pnl_after_curve_fees_lamports",
    "pnl_after_all_costs_lamports",
    "wins_after_all_costs",
    "losses_after_all_costs",
    "worst_trade_after_all_costs_lamports",
    "best_trade_after_all_costs_lamports",
    "mean_hold_seconds",
    "hit_rate_after_all_costs",
    "max_drawdown_after_all_costs_lamports",
    "hold_seconds",
    "costs_lamports",
    "entry_refusals",
)
# The files of a run directory this view reads; their sizes and change times
# key the cache, so a file that changes is read again.
FILES: Final = (
    "plan.json",
    "plan.out",
    "issue.json",
    "activate.json",
    "identity.json",
    "run.out",
    "result.json",
    "exit-code",
    "watchdog.out",
    "replay.json",
    "eval.out",
    "live/progress.json",
    "live/journal.jsonl",
)
# A run's interim state is shown as stale when its progress is older than this.
LIVE_STALE_SECONDS: Final = 30.0
CLAIM: Final = (
    "Paper only: a virtual book on recorded market states. No order, no fill on any "
    "chain, no wallet. One small pilot proves no profitability."
)


def root(environ: Mapping[str, str] | None = None) -> Path:
    value = (environ if environ is not None else os.environ).get(ROOT_ENV, "").strip()
    return Path(value) if value else DEFAULT_ROOT


def pilot_dirs(base: Path) -> list[Path]:
    """The pilots' run directories under `base`, oldest first (by number)."""
    if not base.is_dir():
        return []
    found = [p for p in base.iterdir() if PILOT_DIR.match(p.name) and p.is_dir()]
    # By number: stream-paper-pilot-100 comes after -99.
    return sorted(found, key=_number)


@dataclass(frozen=True)
class Read:
    value: Any
    problem: str | None  # None when read; otherwise why not (MISSING, TOO_LARGE, UNREADABLE)


def _read_text(path: Path) -> Read:
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return Read(None, "MISSING")
    except OSError:
        return Read(None, "UNREADABLE")
    if size > MAX_FILE_BYTES:
        return Read(None, "TOO_LARGE")
    try:
        return Read(path.read_text(encoding="utf-8"), None)
    except (OSError, UnicodeDecodeError):
        return Read(None, "UNREADABLE")


def _read_json(path: Path) -> Read:
    text = _read_text(path)
    if text.problem is not None:
        return text
    try:
        return Read(json.loads(text.value), None)
    except json.JSONDecodeError:
        return Read(None, "NOT_JSON")


def _read_lines(path: Path) -> Read:
    """A JSON-lines journal (the watchdog's): lines that are no JSON object are skipped."""
    text = _read_text(path)
    if text.problem is not None:
        return text
    events = []
    for line in str(text.value).splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            events.append(item)
    return Read(events, None)


def _at(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        found = datetime.fromisoformat(value)
    except ValueError:
        return None
    return found if found.tzinfo is not None else found.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _mtime(path: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, UTC)
    except OSError:
        return None


def _study_path(directory: Path, brief: Any) -> tuple[Path | None, list[str]]:
    """The evaluation study the run's evaluation brief names; else the only one."""
    warnings: list[str] = []
    studies = directory / "eval" / "studies"
    found = sorted(studies.glob("stream-paper-*.json")) if studies.is_dir() else []
    if isinstance(brief, dict) and isinstance(brief.get("written"), str):
        named = studies / Path(brief["written"]).name
        if named in found:
            return named, warnings
        warnings.append("STUDY_NAMED_BY_EVAL_OUT_MISSING")
    if len(found) == 1:
        return found[0], warnings
    if len(found) > 1:
        warnings.append("SEVERAL_STUDIES_NONE_CHOSEN")
    return None, warnings


def _stamp(directory: Path) -> tuple[tuple[str, int, int], ...]:
    """Sizes and change times of every file the view reads (the cache key)."""
    paths = [directory / name for name in FILES]
    studies = directory / "eval" / "studies"
    if studies.is_dir():
        paths.extend(sorted(studies.glob("stream-paper-*.json")))
    stamp = []
    for path in paths:
        try:
            info = path.stat()
        except OSError:
            continue
        stamp.append((str(path.relative_to(directory)), info.st_mtime_ns, info.st_size))
    return tuple(stamp)


# --- the recorded books, read again --------------------------------------------------


@lru_cache(maxsize=4)
def _books_again(path: str, mtime_ns: int, size: int) -> tuple[dict[str, Any] | None, str | None]:
    """All three books of one recorded result (`streampaper.books`), or why not.
    Pure arithmetic over the recorded document: no network, no model, no file written."""
    del mtime_ns, size  # the cache key only
    from src.offline import streampaper

    document = _read_json(Path(path))
    if document.problem is not None:
        return None, f"RESULT_{document.problem}"
    try:
        return streampaper.books(document.value), None
    except streampaper.EvaluationRefused as refused:
        return None, f"REFUSED:{refused.code}"
    except (KeyError, TypeError, ValueError):
        return None, "RESULT_NOT_READABLE_AS_PILOT_RESULT"


def _recomputed(directory: Path, study: Mapping[str, Any]) -> dict[str, Any]:
    """The books read again, compared with the study's totals per book."""
    hypotheses = study.get("hypotheses")
    if not isinstance(hypotheses, dict):
        return {"status": "NOT_APPLICABLE", "reason": "STUDY_HAS_NO_COMPARED_BOOKS"}
    if not any(int((hypotheses.get(r) or {}).get("entries") or 0) for r in RULES if r != "AGENTS"):
        return {"status": "NOT_NEEDED", "reason": "NO_ENTRY_OUTSIDE_THE_AGENTS_BOOK"}
    path = directory / "result.json"
    try:
        info = path.stat()
    except OSError:
        return {"status": "UNAVAILABLE", "reason": "RESULT_MISSING"}
    books, problem = _books_again(str(path), info.st_mtime_ns, info.st_size)
    if books is None:
        return {"status": "UNAVAILABLE", "reason": problem}
    differs = {}
    for rule in RULES:
        recorded = hypotheses.get(rule)
        if not isinstance(recorded, dict):
            continue
        again = json.loads(json.dumps(books[rule], default=str))
        keys = [k for k in COMPARED if k in recorded and recorded[k] != again.get(k)]
        if keys:
            differs[rule] = keys
    if differs:
        return {"status": "MISMATCH", "differs": differs}
    return {"status": "MATCH", "books": books}


# --- a running pilot's interim state ------------------------------------------------


def _interim(directory: Path, plan: Mapping[str, Any] | None) -> dict[str, Any]:
    """The run's local interim state (`livejournal`), rebuilt by the same
    replay and evaluated by the same offline code as a finished run. Only what
    had arrived by the progress instant is in it; nothing is sent anywhere."""
    from src.offline import streampaper
    from src.solana.live import livejournal as lj
    from src.solana.live import stream_pilot as sp

    interim = lj.read(directory / lj.DIR_NAME)
    progress = interim.progress or {}
    info: dict[str, Any] = {
        "phase": progress.get("phase"),
        "as_of": progress.get("at"),
        "written_at": progress.get("written_at"),
        "interval_seconds": progress.get("interval_seconds"),
        "rows": progress.get("rows"),
        "flushes": progress.get("flushes"),
        "journal_dropped": progress.get("journal_dropped"),
        "feed_started_at": progress.get("feed_started_at"),
        "feed_run_seconds": progress.get("feed_run_seconds"),
        "problem": interim.problem,
        "provisional": True,
        "final_only": ["REPLAY_CHECK", "STUDY_FILE", "BOOKS_READ_AGAIN_AGAINST_STUDY"],
    }
    if interim.problem is not None or interim.progress is None:
        return {"info": info}
    if plan is None:
        info["problem"] = "PLAN_MISSING"
        return {"info": info}
    try:
        document = sp.live_document(plan, interim.progress, interim.rows)
        study, books = streampaper.study_and_books(document)
    except sp.PilotRefused as refused:
        info["problem"] = f"REFUSED:{refused.code}"
        return {"info": info}
    except streampaper.EvaluationRefused as refused:
        info["problem"] = f"EVALUATION_REFUSED:{refused.code}"
        return {"info": info}
    except (KeyError, TypeError, ValueError) as error:
        info["problem"] = f"NOT_REBUILT:{type(error).__name__}"
        return {"info": info}
    released = {
        int(f["number"]): f.get("released_at") is not None for f in document.get("follows") or []
    }
    # a counter the progress does not carry is not recorded (never a zero)
    state = interim.progress.get("state") or {}
    for key in ("messages", "bytes", "reads_sent", "reads_reserved", "subscriptions"):
        if key not in state:
            document[key] = None
    if "ws_reserved" not in state or "reads_reserved" not in state:
        document["reserved_credits"] = None
    if "messages" not in state:
        document["resources"] = {
            **(document.get("resources") or {}),
            "estimated_credits": None,
            "messages": None,
            "bytes": None,
        }
        info["counters"] = "NOT_RECORDED_BEFORE_THE_END"
    else:
        info["counters"] = "AS_WRITTEN_BY_THE_RUNNER"
    return {
        "info": info,
        "document": document,
        "study": study,
        "books": books,
        "released": released,
    }


# --- one book -------------------------------------------------------------------------


def _cost_split(exit_: Mapping[str, Any], terms: Mapping[str, Any]) -> dict[str, Any]:
    """A closed position's costs, from its own recorded figures. The curve's fees
    and price impact stay one figure (the record does not part them); the haircut
    (slippage allowance, both sides), network fees and rent are parted only when
    they add up to the recorded total exactly."""
    before = int(exit_["pnl_before_costs_lamports"])
    after_curve = int(exit_["pnl_after_curve_fees_lamports"])
    after_all = int(exit_["pnl_after_all_costs_lamports"])
    rest = after_curve - after_all
    split: dict[str, Any] = {
        "curve_fees_and_impact_lamports": before - after_curve,
        "haircut_network_and_rent_lamports": rest,
        "total_lamports": before - after_all,
    }
    parts = [
        terms.get("network_fee_lamports_per_side"),
        terms.get("token_account_rent_lamports"),
        exit_.get("sell_expected_lamports"),
        exit_.get("sell_minimum_lamports"),
    ]
    numbers = [part for part in parts if isinstance(part, int)]
    if len(numbers) == len(parts):
        fee, rent, expected, minimum = numbers
        if (expected - minimum) + 2 * fee + rent == rest:
            split["haircut_lamports"] = expected - minimum
            split["network_fees_lamports"] = 2 * fee
            split["rent_lamports"] = rent
    return split


def _position(
    item: Mapping[str, Any],
    rule: str,
    decisions: Mapping[str, Mapping[str, Any]],
    mints: Mapping[int, str],
    terms: Mapping[str, Any],
) -> dict[str, Any]:
    exit_ = item.get("exit") or None
    evidenced = bool(exit_ and exit_.get("evidenced"))
    decision = decisions.get(str(item.get("decision_at")))
    lamports_in = int(item["lamports_in"])
    found: dict[str, Any] = {
        "rule": rule,
        "follow": item.get("follow"),
        "mint": item.get("mint") or mints.get(int(item.get("follow") or 0)),
        "status": "CLOSED" if evidenced else "UNRESOLVED",
        # event-driven segments: the segment that opened it, and whether it was
        # handed on open (never closed at a segment's end)
        "origin": item.get("origin"),
        "carried": bool((exit_ or {}).get("carried")),
        "entry": {
            "decision_at": item.get("decision_at"),
            "fill_at": item.get("fill_at"),
            "mid_lamports_per_raw_token": item.get("entry_mid"),
            "lamports_in": lamports_in,
            "tokens_minimum": item.get("tokens_minimum"),
        },
        "agents_at_entry": (
            None
            if decision is None
            else {
                "vector": decision.get("vector"),
                "pulse": decision.get("pulse"),
                "commander_operational": decision.get("commander_operational"),
                "commander_paper": decision.get("commander_paper"),
                "failed": list(decision.get("failed") or []),
            }
        ),
        "sentinel_at_entry": None if decision is None else list(decision.get("sentinel") or []),
        "security": {
            # an entry is made only when every shared security condition held
            "verified_at_entry": True,
            "conditions": ["SECURITY_VERIFIED", "HOLDER_CONCENTRATION_WITHIN_LIMIT"],
        },
    }
    if evidenced and exit_ is not None:
        found["exit"] = {
            "reason": exit_.get("reason"),
            "decision_at": exit_.get("decision_at"),
            "fill_at": exit_.get("fill_at"),
            "mid_lamports_per_raw_token": exit_.get("exit_mid"),
            "return_mid": exit_.get("return_mid"),
            "hold_seconds": exit_.get("hold_seconds"),
            "exit_real_sol_lamports": exit_.get("exit_real_sol_lamports"),
            "sell_expected_lamports": exit_.get("sell_expected_lamports"),
            "sell_minimum_lamports": exit_.get("sell_minimum_lamports"),
        }
        found["result"] = {
            "pnl_before_costs_lamports": exit_.get("pnl_before_costs_lamports"),
            "pnl_after_curve_fees_lamports": exit_.get("pnl_after_curve_fees_lamports"),
            "pnl_after_all_costs_lamports": exit_.get("pnl_after_all_costs_lamports"),
        }
        found["costs"] = _cost_split(exit_, terms)
    else:
        found["exit"] = None
        found["result"] = None
        found["costs"] = None
        found["unresolved"] = {
            "reason": (exit_ or {}).get("reason") or "NO_EXIT_RECORDED",
            "last_quoted_state_at": (exit_ or {}).get("marked_at_last_quoted_state"),
            "note": "no proven exit state: no sale, no result and no value are shown",
        }
    return found


def _equity(
    capital: int | None,
    started_at: str | None,
    ended_at: str | None,
    positions: Sequence[Mapping[str, Any]] | None,
) -> dict[str, Any]:
    """The book's realized capital over time: the start, then each evidenced exit
    (in fill order). An open position without a proven exit has no value: the
    line stops being a portfolio value from its entry on, and says so."""
    if capital is None or positions is None:
        return {"basis": "REALIZED", "points": [], "unresolved_from": None, "complete": False}
    points = [{"at": started_at, "lamports": capital, "event": "START", "follow": None}]
    running = capital
    closed = sorted(
        (p for p in positions if p["status"] == "CLOSED"), key=lambda p: str(p["exit"]["fill_at"])
    )
    for item in closed:
        running += int(item["result"]["pnl_after_all_costs_lamports"])
        points.append(
            {
                "at": item["exit"]["fill_at"],
                "lamports": running,
                "event": "EXIT",
                "follow": item["follow"],
            }
        )
    unresolved = [p for p in positions if p["status"] != "CLOSED"]
    first_open = min((str(p["entry"]["fill_at"]) for p in unresolved), default=None)
    if not unresolved and ended_at is not None:
        points.append({"at": ended_at, "lamports": running, "event": "END", "follow": None})
    return {
        "basis": "REALIZED",
        "points": points,
        "unresolved_from": first_open,
        "complete": not unresolved,
    }


def _book(
    rule: str,
    recorded: Mapping[str, Any] | None,
    whole: Mapping[str, Any] | None,
    *,
    capital: int | None,
    terms: Mapping[str, Any],
    mints: Mapping[int, str],
    started_at: str | None,
    ended_at: str | None,
    positions_reason: str | None,
) -> dict[str, Any]:
    if recorded is None:
        return {"rule": rule, "available": False, "reason": "NOT_IN_STUDY"}
    positions = None
    decisions: list[Mapping[str, Any]] = []
    cash_end = None
    if whole is not None:
        decisions = list(whole.get("decisions") or [])
        by_time = {str(d.get("decision_at")): d for d in decisions}
        positions = [
            _position(p, rule, by_time, mints, terms) for p in whole.get("positions") or []
        ]
        cash_end = whole.get("virtual_cash_end_lamports")
    entries = int(recorded.get("entries") or 0)
    unresolved = int(recorded.get("exits_unevidenced") or 0)
    realized = recorded.get("pnl_after_all_costs_lamports")
    if entries == 0:
        positions = positions if positions is not None else []
    portfolio = None
    portfolio_basis = "UNKNOWN"
    if unresolved:
        portfolio_basis = "NOT_PROVABLE_OPEN_POSITION_WITHOUT_EXIT"
    elif capital is not None and realized is not None:
        portfolio = capital + int(realized)
        portfolio_basis = "CAPITAL_PLUS_REALIZED_ALL_CLOSED"
    return {
        "rule": rule,
        "available": True,
        "rule_text": recorded.get("rule") or recorded.get("rule_text"),
        "capital_lamports": capital,
        "portfolio_value_lamports": portfolio,
        "portfolio_basis": portfolio_basis,
        "virtual_cash_end_lamports": cash_end,
        "realized_pnl_lamports": realized,
        "unrealized_pnl_lamports": None if unresolved else 0,
        "unrealized_basis": "NOT_PROVABLE" if unresolved else "NO_OPEN_POSITION",
        "pnl_before_costs_lamports": recorded.get("pnl_before_costs_lamports"),
        "pnl_after_curve_fees_lamports": recorded.get("pnl_after_curve_fees_lamports"),
        "pnl_after_all_costs_lamports": realized,
        "costs_lamports": recorded.get("costs_lamports"),
        "entries": entries,
        "closed_trades": int(recorded.get("exits_evidenced") or 0),
        "unresolved_positions": unresolved,
        "wins": recorded.get("wins_after_all_costs"),
        "losses": recorded.get("losses_after_all_costs"),
        "hit_rate": recorded.get("hit_rate_after_all_costs"),
        "max_drawdown_lamports": recorded.get("max_drawdown_after_all_costs_lamports"),
        "hold_seconds": recorded.get("hold_seconds"),
        "mean_hold_seconds": recorded.get("mean_hold_seconds"),
        "best_trade_lamports": recorded.get("best_trade_after_all_costs_lamports"),
        "worst_trade_lamports": recorded.get("worst_trade_after_all_costs_lamports"),
        "entry_refusals": recorded.get("entry_refusals") or {},
        "decisions": len(decisions) if whole is not None else None,
        "positions": positions,
        "positions_reason": None if positions is not None else positions_reason,
        "equity": _equity(capital, started_at, ended_at, positions),
        "sample": {
            "closed_trades": int(recorded.get("exits_evidenced") or 0),
            "sufficient": False,
            "note": "too few trades for any statement on lasting profitability",
        },
    }


# --- status and activity -------------------------------------------------------------


def _approval(approval_id: str | None) -> str:
    if approval_id is None:
        return "UNKNOWN"
    from src.solana.live.stream_pilot import OPEN_APPROVALS
    from src.solana.providerbudget.ledger import RETIRED_APPROVALS

    if approval_id in RETIRED_APPROVALS:
        return "RETIRED"
    if approval_id in OPEN_APPROVALS:
        return "OPEN"
    from src.solana.live.stream_pilot import series_window

    if series_window(approval_id) is not None:
        return "SERIES_WINDOW"  # one-time; its state is the ledger's
    return "NOT_OPEN"


def _status(
    *,
    now: datetime,
    brief: Mapping[str, Any] | None,
    watchdog: Sequence[Mapping[str, Any]] | None,
    identity: Mapping[str, Any] | None,
    exit_code: str | None,
    plan: Mapping[str, Any] | None,
    approval_id: str | None,
) -> dict[str, Any]:
    deadlines: Mapping[str, Any] = {}
    for event in watchdog or []:
        if event.get("event") == "watching" and isinstance(event.get("deadlines"), dict):
            deadlines = event["deadlines"]
    if not deadlines and identity and isinstance(identity.get("deadlines"), dict):
        deadlines = identity["deadlines"]
    gone = next(
        (e for e in watchdog or [] if e.get("event") in ("observer_gone", "killed", "terminated")),
        None,
    )
    started = _at((brief or {}).get("started_at")) or _at(deadlines.get("started_at"))
    ended = _at((brief or {}).get("ended_at"))
    observation_end = _at(deadlines.get("observation_end_at"))
    kill_at = _at(deadlines.get("watchdog_kill_at"))
    code = None if exit_code is None else exit_code.strip()
    if code is not None and brief is not None and code == "0":
        phase = "COMPLETED"
    elif code is not None:
        phase = "FAILED"
    elif identity is not None and gone is None and (kill_at is None or now < kill_at):
        phase = "RUNNING"
    elif identity is not None:
        phase = "STALE"
    elif plan is not None:
        phase = "PREPARED"
    else:
        phase = "UNKNOWN"
    progress = None
    if phase == "RUNNING" and started is not None and observation_end is not None:
        total = (observation_end - started).total_seconds()
        elapsed = max(0.0, (now - started).total_seconds())
        progress = {
            "elapsed_seconds": round(elapsed, 1),
            "planned_seconds": round(total, 1),
            "remaining_seconds": round(max(0.0, total - elapsed), 1),
            "fraction": None if total <= 0 else round(min(1.0, elapsed / total), 4),
            "observation_end_at": _iso(observation_end),
            "watchdog_kill_at": _iso(kill_at),
            "basis": "the run's own identity and watchdog journal; counts are written "
            "only with the result at the end of the run",
        }
    duration = None
    if started is not None and ended is not None:
        duration = round((ended - started).total_seconds(), 1)
    return {
        "phase": phase,
        "approval_id": approval_id,
        "approval": _approval(approval_id),
        "approval_state_after": (brief or {}).get("approval_state_after"),
        "exit_code": code,
        "started_at": _iso(started),
        "ended_at": _iso(ended),
        "duration_seconds": duration,
        "planned_end_at": _iso(observation_end),
        "stream_end": (brief or {}).get("stream_end"),
        "stop_reason": (brief or {}).get("stop_reason"),
        "halted": (brief or {}).get("halted"),
        "watchdog": None if gone is None else {"event": gone.get("event"), "at": gone.get("at")},
        "progress": progress,
    }


def _resources(brief: Mapping[str, Any], limits: Mapping[str, Any]) -> dict[str, Any]:
    used = brief.get("resources") or {}

    def pair(value: Any, limit_key: str) -> dict[str, Any]:
        return {"used": value, "limit": limits.get(limit_key)}

    return {
        "reserved_credits": pair(brief.get("reserved_credits"), "max_reserved_credits"),
        "http_reads": pair(brief.get("reads_sent"), "max_http_reads"),
        "messages": pair(brief.get("messages"), "max_messages"),
        "bytes": pair(brief.get("bytes"), "max_bytes"),
        "subscriptions": pair(brief.get("subscriptions"), "max_subscriptions"),
        "estimated_credits": used.get("estimated_credits"),
        "estimate_label": used.get("label"),
        "trades_received": used.get("trades_received"),
        "run_seconds": limits.get("run_seconds"),
    }


def _candidates(result: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """The candidates the selection chose to look at closely (holder read):
    liquidity, inflow and holder concentration as the run measured them."""
    chosen = ((result or {}).get("selection") or {}).get("chosen") or []
    found = []
    for item in chosen:
        if not isinstance(item, dict):
            continue
        selection = item.get("selection") or {}
        holders = item.get("holders") or {}
        found.append(
            {
                "mint": item.get("mint"),
                "origin": item.get("origin"),
                "state": item.get("state"),
                "detected_at": item.get("detected_at"),
                "screened_at": selection.get("at"),
                "screen": selection.get("screen"),
                "real_sol_lamports": selection.get("real_sol"),
                "inflow_lamports": selection.get("inflow_lamports"),
                "inflow_sol_per_minute": selection.get("inflow_sol_per_minute"),
                "top10_share_excl_curve": holders.get("top10_share_excl_curve"),
            }
        )
    return found


def _no_trade_causes(
    brief: Mapping[str, Any] | None,
    study: Mapping[str, Any] | None,
    books: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Why a book has no trade, each from the run's own records, in run order."""
    causes: list[dict[str, Any]] = []
    if brief is None:
        return [{"code": "RUN_RESULT_MISSING", "detail": None}]
    causes.append({"code": f"STREAM_END:{brief.get('stream_end')}", "detail": None})
    follows = brief.get("follows") or []
    if not follows:
        causes.append({"code": "NO_CURVE_FOLLOWED", "detail": brief.get("selection")})
    for item in follows:
        if not isinstance(item, dict):
            continue
        join, coverage = str(item.get("join")), str(item.get("coverage"))
        if join.startswith("PARTIAL") or coverage not in ("CONTINUOUS",):
            causes.append(
                {
                    "code": "FOLLOW_NOT_FULLY_PROVEN",
                    "detail": {
                        "follow": item.get("number"),
                        "join": join,
                        "coverage": coverage,
                        "trades": item.get("trades"),
                    },
                }
            )
    if int(brief.get("eligible_instants") or 0) == 0:
        causes.append({"code": "NO_ELIGIBLE_DECISION_INSTANT", "detail": None})
    if study is None:
        causes.append({"code": "NOT_EVALUATED", "detail": None})
    for book in books:
        if book.get("available") and not book.get("entries") and book.get("entry_refusals"):
            causes.append(
                {
                    "code": "ENTRY_CONDITIONS_NOT_MET",
                    "detail": {"rule": book["rule"], "refusals": book["entry_refusals"]},
                }
            )
    return causes


# --- one pilot -----------------------------------------------------------------------


def _number(directory: Path) -> int:
    match = PILOT_DIR.match(directory.name)
    return int(match.group(1)) if match else 0


def _flag_open_positions(books: Sequence[dict[str, Any]], released: Mapping[int, bool]) -> None:
    """While a run lasts, a position on a curve still followed is open: its exit
    is pending, not missing. Its value stays unknown all the same."""
    for book in books:
        open_ = 0
        for position in book.get("positions") or []:
            if position["status"] != "UNRESOLVED":
                continue
            if released.get(int(position.get("follow") or 0), True):
                continue
            position["status"] = "OPEN"
            position["unresolved"] = {
                **position["unresolved"],
                "reason": "EXIT_PENDING_RUN_ONGOING",
                "note": "the run goes on: no exit proven yet, no value shown",
            }
            open_ += 1
        if open_:
            book["open_positions"] = open_
            book["unresolved_positions"] = int(book.get("unresolved_positions") or 0) - open_
            book["portfolio_basis"] = "NOT_PROVABLE_OPEN_POSITION_EXIT_PENDING"


@lru_cache(maxsize=16)
def _view(directory_text: str, stamp: tuple[tuple[str, int, int], ...]) -> dict[str, Any]:
    """Everything of one pilot that does not depend on the clock (cached per file state)."""
    del stamp  # the cache key only
    directory = Path(directory_text)
    files: dict[str, str] = {}

    def track(name: str, read: Read) -> Any:
        files[name] = "READ" if read.problem is None else read.problem
        return read.value

    plan = track("plan.json", _read_json(directory / "plan.json"))
    plan_out = track("plan.out", _read_json(directory / "plan.out"))
    issue = track("issue.json", _read_json(directory / "issue.json"))
    brief = track("run.out", _read_json(directory / "run.out"))
    replay = track("replay.json", _read_json(directory / "replay.json"))
    eval_brief = track("eval.out", _read_json(directory / "eval.out"))
    exit_code = track("exit-code", _read_text(directory / "exit-code"))
    files["result.json"] = "PRESENT" if (directory / "result.json").is_file() else "MISSING"
    files["identity.json"] = "PRESENT" if (directory / "identity.json").is_file() else "MISSING"
    files["live/progress.json"] = (
        "PRESENT" if (directory / "live" / "progress.json").is_file() else "MISSING"
    )
    study_path, warnings = _study_path(directory, eval_brief)
    study = None
    if study_path is not None:
        study = track("study", _read_json(study_path))
    else:
        files["study"] = "MISSING"
    result = None
    # The candidates' liquidity sits in the result itself (selection.chosen).
    if brief is not None:
        result = _read_json(directory / "result.json").value
    plan = plan if isinstance(plan, dict) else None
    brief = brief if isinstance(brief, dict) else None
    study = study if isinstance(study, dict) else None
    live: dict[str, Any] | None = None
    live_books: dict[str, Any] | None = None
    released: dict[int, bool] = {}
    if brief is None and files["live/progress.json"] == "PRESENT":
        from src.solana.live import stream_pilot as sp

        interim = _interim(directory, plan)
        live = interim["info"]
        if "document" in interim:
            result = interim["document"]
            brief = sp._brief(result)
            study = interim["study"]
            live_books = interim["books"]
            released = interim["released"]
        else:
            warnings.append(f"LIVE_STATE_NOT_SHOWN:{live['problem']}")
        if live.get("journal_dropped"):
            warnings.append("LIVE_JOURNAL_INCOMPLETE")
    limits = (plan or {}).get("limits") or ((issue or {}).get("binding") or {}).get("limits") or {}
    terms = (plan or {}).get("paper") or {}
    mints = {
        int(f["number"]): str(f["mint"])
        for f in (brief or {}).get("follows") or []
        if isinstance(f, dict) and "number" in f and "mint" in f
    }
    recompute: dict[str, Any]
    if live_books is not None:
        recompute = {
            "status": "LIVE",
            "reason": "INTERIM_STATE_EVALUATED_WHOLE",
            "books": live_books,
        }
    elif study is not None:
        recompute = _recomputed(directory, study)
        if recompute["status"] == "MISMATCH":
            warnings.append("BOOKS_READ_AGAIN_DIFFER_FROM_STUDY")
        elif recompute["status"] == "UNAVAILABLE":
            warnings.append("BOOKS_NOT_READ_AGAIN")
    else:
        recompute = {"status": "NOT_APPLICABLE", "reason": "NO_STUDY"}
    started_at = (brief or {}).get("started_at")
    ended_at = (brief or {}).get("ended_at")
    capital = None
    paper = (study or {}).get("paper") or {}
    if paper.get("virtual_capital_lamports") is not None:
        capital = int(paper["virtual_capital_lamports"])
    elif terms.get("virtual_capital_lamports") is not None:
        capital = int(terms["virtual_capital_lamports"])
    books = []
    hypotheses = (study or {}).get("hypotheses")
    for rule in RULES:
        if study is None:
            books.append({"rule": rule, "available": False, "reason": "NOT_EVALUATED"})
            continue
        if isinstance(hypotheses, dict):
            recorded = hypotheses.get(rule)
        else:
            recorded = paper if rule == "AGENTS" and paper else None
        whole = None
        reason = None
        if rule == "AGENTS":
            whole = paper
        elif recompute["status"] in ("MATCH", "LIVE"):
            whole = recompute["books"][rule]
        elif recorded is not None and not int(recorded.get("entries") or 0):
            whole = {"positions": [], "decisions": []}
        else:
            reason = (
                "READ_AGAIN_DIFFERS_FROM_STUDY"
                if recompute["status"] == "MISMATCH"
                else f"NOT_READ_AGAIN:{recompute.get('reason')}"
            )
        books.append(
            _book(
                rule,
                recorded,
                whole,
                capital=capital,
                terms=terms,
                mints=mints,
                started_at=started_at,
                ended_at=ended_at,
                positions_reason=reason,
            )
        )
    if replay is not None and isinstance(replay, dict) and replay.get("equivalent") is not True:
        warnings.append("REPLAY_NOT_EQUIVALENT")
    if live_books is not None:
        _flag_open_positions(books, released)
    if replay is None and brief is not None and live is None:
        warnings.append("REPLAY_NOT_CHECKED")
    if brief is not None and study is None:
        warnings.append("RUN_NOT_EVALUATED")
    candidates = (study or {}).get("candidates")
    selection = (brief or {}).get("selection") or {}
    roles = (study or {}).get("roles") or {}
    activity = None
    if brief is not None:
        activity = {
            "discovery": brief.get("discovery") or {},
            "selection": {
                "pool": selection.get("pool"),
                "by_origin": selection.get("by_origin"),
                "screens": selection.get("screens_requested"),
                "holder_reads": selection.get("holders_requested"),
                "states": selection.get("states"),
            }
            if selection
            else None,
            "candidates": candidates,
            "chosen": _candidates(result),
            "follows": [
                {
                    "number": f.get("number"),
                    "mint": f.get("mint"),
                    "trades": f.get("trades"),
                    "coverage": f.get("coverage"),
                    "join": f.get("join"),
                    "mayhem": f.get("mayhem"),
                    "release_reason": f.get("release_reason"),
                }
                for f in brief.get("follows") or []
                if isinstance(f, dict)
            ],
            "eligible_instants": brief.get("eligible_instants"),
            "decisions": (study or {}).get("decisions"),
            "security": (study or {}).get("security"),
            "agents": None
            if study is None
            else {
                "usable": roles.get("operational_usable"),
                "verdicts": roles.get("operational_verdicts"),
                "commander": roles.get("commander_operational"),
                "sentinel": roles.get("sentinel_reason_codes"),
                "pulse_triggers": study.get("pulse_triggers"),
                "vector_setups": study.get("vector_setups"),
                "executions_forwarded": study.get("executions_forwarded"),
            },
            "resources": _resources(brief, limits),
        }
    from src.solana import operations

    agent_view = operations.agents(study, books, interim=live is not None)
    operation = {
        "agents": agent_view,
        "network": operations.network(agent_view),
        "timeline": operations.timeline(result if isinstance(result, dict) else None, study, books),
    }
    issued = (issue or {}).get("issued") if isinstance(issue, dict) else None
    approval_id = (brief or {}).get("approval_id") or (issued if isinstance(issued, str) else None)
    if approval_id is None:
        approval_id = f"RH_SOLANA_STREAM_PAPER_PILOT_{_number(directory):02d}"
    last = [m for m in (_mtime(directory / name) for name in FILES) if m is not None]
    if study_path is not None and (found := _mtime(study_path)) is not None:
        last.append(found)
    return {
        "id": directory.name,
        "number": _number(directory),
        "approval_id": approval_id,
        "run_id": (plan_out or {}).get("run_id") if isinstance(plan_out, dict) else None,
        "code_sha": ((issue or {}).get("binding") or {}).get("code_sha"),
        "plan_digest": (plan or {}).get("digest"),
        "study": None
        if study is None
        else {
            "interim": live is not None,
            "name": study_path.name if study_path else None,
            "version": study.get("study"),
            "written_at": study.get("written_at"),
            "claim": study.get("hypotheses_claim") or paper.get("claim"),
            "trade_release": study.get("trade_release"),
        },
        "replay": replay if isinstance(replay, dict) else None,
        "recompute": {k: v for k, v in recompute.items() if k != "books"},
        "files": files,
        "last_data_at": _iso(max(last)) if last else None,
        "terms": {
            "virtual_capital_lamports": capital,
            "entry_lamports": terms.get("entry_lamports"),
            "take_profit": terms.get("take_profit"),
            "stop_loss": terms.get("stop_loss"),
            "max_hold_seconds": terms.get("max_hold_seconds"),
            "haircut_bps": terms.get("haircut_bps"),
            "network_fee_lamports_per_side": terms.get("network_fee_lamports_per_side"),
            "token_account_rent_lamports": terms.get("token_account_rent_lamports"),
            "rules": terms.get("rules"),
        },
        "books": books,
        "activity": activity,
        "no_trade_causes": _no_trade_causes(brief, study, books)
        if not any(b.get("entries") for b in books)
        else [],
        "warnings": warnings,
        "live": live,
        **operation,
        "_brief": None if live is not None else brief,
        "_identity_present": files["identity.json"] == "PRESENT",
        "_exit_code": exit_code,
        "_plan_present": plan is not None,
    }


def pilot(directory: Path, *, now: datetime) -> dict[str, Any]:
    """One pilot's view: its books, positions, activity and status, read now."""
    cached = _view(str(directory), _stamp(directory))
    watchdog = _read_lines(directory / "watchdog.out").value
    identity = None
    if cached["_identity_present"]:
        # only the deadlines are taken (the file is private to the operator)
        found = _read_json(directory / "identity.json").value
        if isinstance(found, dict):
            identity = {"deadlines": found.get("deadlines")}
    status = _status(
        now=now,
        brief=cached["_brief"],
        watchdog=watchdog,
        identity=identity,
        exit_code=cached["_exit_code"],
        plan={} if cached["_plan_present"] else None,
        approval_id=cached["approval_id"],
    )
    view = {k: v for k, v in cached.items() if not k.startswith("_")}
    stale = status["phase"] == "STALE"
    warnings = list(view["warnings"]) + (["RUN_STATE_STALE_NO_END_RECORDED"] if stale else [])
    live = view.get("live")
    if live is not None:
        written = _at(live.get("written_at"))
        age = None if written is None else round(max(0.0, (now - written).total_seconds()), 1)
        interval = float(live.get("interval_seconds") or 0.0)
        limit = max(LIVE_STALE_SECONDS, 6 * interval)
        live_stale = live.get("phase") == "RUNNING" and (age is None or age > limit)
        view["live"] = {
            **live,
            "age_seconds": age,
            "stale": live_stale,
            "stale_after_seconds": limit,
        }
        if live_stale:
            warnings.append("LIVE_STATE_STALE")
        if status["progress"] is not None:
            status["progress"]["basis"] = (
                "the run's identity and watchdog deadlines; counts and books are the "
                "local interim state, rebuilt up to its instant"
            )
    # Data flows only while the stream itself runs and its state is fresh: not
    # once the runner wrote its end, not when the state is stale or unreadable.
    flowing = (
        status["phase"] == "RUNNING"
        and live is not None
        and view["live"]["phase"] == "RUNNING"
        and view["live"]["problem"] is None
        and not view["live"]["stale"]
    )
    view["network"] = {**view["network"], "active": flowing}
    return {
        **view,
        "status": status,
        "warnings": warnings,
        "label": LABEL,
        "claim": CLAIM,
        "trade_release": "NOT_GRANTED",
        "read_at": now.isoformat(),
    }


def _summary(view: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": view["id"],
        "number": view["number"],
        "approval_id": view["approval_id"],
        "phase": view["status"]["phase"],
        "approval": view["status"]["approval"],
        "started_at": view["status"]["started_at"],
        "ended_at": view["status"]["ended_at"],
        "stream_end": view["status"]["stream_end"],
        "evaluated": view["study"] is not None,
        "books": [
            {
                "rule": b["rule"],
                "available": b.get("available", False),
                "entries": b.get("entries"),
                "closed_trades": b.get("closed_trades"),
                "unresolved_positions": b.get("unresolved_positions"),
                "pnl_after_all_costs_lamports": b.get("pnl_after_all_costs_lamports"),
            }
            for b in view["books"]
        ],
        "warnings": view["warnings"],
        "last_data_at": view["last_data_at"],
    }


def catalog(base: Path, *, now: datetime) -> dict[str, Any]:
    """Every pilot, one line each; their books are never added up across pilots."""
    views = [pilot(directory, now=now) for directory in pilot_dirs(base)]
    summaries = [_summary(v) for v in reversed(views)]  # newest first
    running = [s["id"] for s in summaries if s["phase"] == "RUNNING"]
    completed = [s["id"] for s in summaries if s["phase"] == "COMPLETED"]
    from src.solana.live.stream_pilot import OPEN_APPROVALS

    return {
        "view": VIEW,
        "root_found": base.is_dir(),
        "pilots": summaries,
        "default_pilot": (running or completed or [s["id"] for s in summaries] or [None])[0],
        "latest_completed": completed[0] if completed else None,
        "running": running,
        "open_approvals": sorted(OPEN_APPROVALS),
        "label": LABEL,
        "claim": CLAIM,
        "trade_release": "NOT_GRANTED",
        "read_at": now.isoformat(),
        "scope": "one book per pilot and rule; pilots are never added up",
    }


__all__ = ["RULES", "catalog", "pilot", "pilot_dirs", "root"]
