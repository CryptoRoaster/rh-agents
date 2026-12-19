"""What the system actually did in one paper pilot, for the main dashboard
(RH-OPERATIONAL-DASHBOARD-01): the ten roles, a time-ordered activity feed
and the evidenced collaboration between the roles.

Read-only, from what the paper-trading view already holds: the pilot's
result file (or a running pilot's rebuilt interim state), its offline study
and the books. Nothing is decided or computed anew: every count is a count
the study or the run recorded, every time a recorded time. The ten roles are
steps of one offline evaluation at each eligible decision instant, not ten
processes; the output says so.
"""

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final

ROLES: Final = (
    "COMMANDER",
    "ORBIT",
    "ATLAS",
    "SIGNAL",
    "VECTOR",
    "PULSE",
    "ANCHOR",
    "FUSE",
    "SENTINEL",
    "LEDGER",
)
TASKS: Final[Mapping[str, str]] = {
    "ORBIT": "Marktaktivität: Teilnahme, Netto-Fluss und Inaktivität der Kurve",
    "ATLAS": "On-Chain-Sicherheit: Mint, Freeze, Holder-Konzentration, Creator",
    "SIGNAL": "Qualität der Aktivität: Bot- oder organische Muster",
    "VECTOR": "Marktphase und Setup auf frischen Kurvenzuständen",
    "PULSE": "Auslöser: ein früheres VECTOR-Setup wird jetzt ausgelöst",
    "ANCHOR": "Liquidität und Preisimpact auf der Kurve",
    "FUSE": "Evidenz-Fusion der Spezialisten mit Herkunft und Konflikten",
    "COMMANDER": "Urteil je Zeitpunkt: beobachten, zurückstellen, ablehnen",
    "SENTINEL": "Deterministische Risikoschranke; bleibt im Paper-Modus geschlossen",
    "LEDGER": "Hash-verkettetes Protokoll jeder Entscheidung",
}
KIND: Final[Mapping[str, str]] = {
    "COMMANDER": "control",
    "SENTINEL": "service",
    "LEDGER": "service",
}
# An entry condition of the agents' book (`streampaper.ENTRY_REQUIRES`) and the
# role whose finding it is: the role that blocked a virtual entry.
BLOCKED_BY: Final[Mapping[str, str]] = {
    "PULSE_TRIGGERED_ON_EARLIER_VECTOR_SETUP": "PULSE",
    "FUSE_NOT_ADVERSE": "FUSE",
    "COMMANDER_NOT_REJECTING": "COMMANDER",
    "SECURITY_VERIFIED": "ATLAS",
    "HOLDER_CONCENTRATION_WITHIN_LIMIT": "ATLAS",
    "LIQUIDITY_SUFFICIENT": "ANCHOR",
    "FILL_STATE_PROVEN_AND_QUOTED": "ANCHOR",
}
# Who hands evidence to whom in the decision process (pipeline order); an
# edge is evidenced when both roles took part at the same instants.
EDGES: Final = (
    ("ORBIT", "FUSE"),
    ("ATLAS", "FUSE"),
    ("SIGNAL", "FUSE"),
    ("VECTOR", "PULSE"),
    ("VECTOR", "FUSE"),
    ("PULSE", "FUSE"),
    ("ANCHOR", "FUSE"),
    ("FUSE", "COMMANDER"),
    ("ATLAS", "COMMANDER"),
    ("COMMANDER", "SENTINEL"),
    ("SENTINEL", "LEDGER"),
)
TIMELINE_LIMIT: Final = 400
DISCOVERY_LIMIT: Final = 40
PROCESS_NOTE: Final = (
    "the ten roles are steps of one offline evaluation at each eligible decision "
    "instant, not ten processes running on their own"
)


def _top(counter: Mapping[str, Any] | None, n: int = 3) -> list[list[Any]]:
    if not counter:
        return []
    found = Counter({str(k): int(v) for k, v in counter.items()})
    return [[k, v] for k, v in found.most_common(n)]


def agents(
    study: Mapping[str, Any] | None,
    books: Sequence[Mapping[str, Any]],
    *,
    interim: bool,
) -> dict[str, Any]:
    """Per role: its task, whether it took part, how often, what it found last
    and most often, what it lacked and how often it blocked a virtual entry."""
    if study is None:
        return {
            "state": "NOT_EVALUATED",
            "note": PROCESS_NOTE,
            "roles": [
                {"name": r, "task": TASKS[r], "kind": KIND.get(r, "specialist"), "state": "NO_DATA"}
                for r in ROLES
            ],
        }
    roles = study.get("roles") or {}
    summary = study.get("summary") or {}
    analysis = ((summary.get("analysis") or {}).get("roles")) or {}
    instants = int(roles.get("evaluated_instants") or 0)
    agents_book = next((b for b in books if b.get("rule") == "AGENTS"), {})
    refusals = agents_book.get("entry_refusals") or {}
    decisions = (study.get("paper") or {}).get("decisions") or []
    last = decisions[-1] if decisions else None
    present = set(roles.get("present") or [])
    found = []
    for role in ROLES:
        item = analysis.get(role) or {}
        latest = item.get("latest_assessed")
        verdicts = (roles.get("operational_verdicts") or {}).get(role)
        if role == "COMMANDER":
            verdicts = roles.get("commander_operational")
        elif role == "SENTINEL":
            verdicts = roles.get("sentinel_reason_codes")
        blocked = sum(int(n) for code, n in refusals.items() if BLOCKED_BY.get(code) == role)
        last_finding = None
        if last is not None:
            last_finding = {
                "VECTOR": last.get("vector"),
                "PULSE": last.get("pulse"),
                "COMMANDER": last.get("commander_operational"),
                "SENTINEL": ", ".join((last.get("sentinel") or [])[:2]) or None,
            }.get(role)
        if not instants:
            state = "NO_DECISION_INSTANT"
        elif role not in present:
            state = "NOT_PRESENT"
        else:
            state = "INTERIM" if interim else "EVALUATED"
        found.append(
            {
                "name": role,
                "task": TASKS[role],
                "kind": KIND.get(role, "specialist"),
                "state": state,
                "decisions": instants if role in present else 0,
                "usable": (roles.get("operational_usable") or {}).get(role),
                "verdicts": _top(verdicts),
                "judgements": _top(item.get("judgements")),
                "abstentions": _top(item.get("abstentions")),
                "evidence_gaps": _top((summary.get("agent_gaps") or {}).get(role)),
                "latest": None
                if not latest
                else {
                    "at": latest.get("as_of"),
                    "judgement": latest.get("judgement"),
                    "basis": latest.get("basis"),
                    "evidence_available": list(latest.get("evidence_available") or []),
                    "evidence_missing": list(latest.get("evidence_missing") or []),
                },
                "last_instant_at": None if last is None else last.get("decision_at"),
                "last_finding": last_finding,
                "blocked_entries": blocked,
                "blocking": [
                    [code, int(n)] for code, n in refusals.items() if BLOCKED_BY.get(code) == role
                ],
            }
        )
    return {
        "state": "INTERIM" if interim else "EVALUATED",
        "instants": instants,
        "ledger_entries": roles.get("ledger_entries"),
        "pulse_triggers": study.get("pulse_triggers"),
        "vector_setups": study.get("vector_setups"),
        "note": PROCESS_NOTE,
        "roles": found,
    }


def network(agent_view: Mapping[str, Any]) -> dict[str, Any]:
    """The collaboration that took place: an edge carries the decision instants
    at which both roles took part (zero when either did not)."""
    counts = {r["name"]: int(r.get("decisions") or 0) for r in agent_view.get("roles") or []}
    return {
        "edges": [
            {"from": a, "to": b, "instants": min(counts.get(a, 0), counts.get(b, 0))}
            for a, b in EDGES
        ],
        "note": PROCESS_NOTE,
    }


def _event(
    at: Any, kind: str, actor: str, code: str, tone: str, **facts: Any
) -> dict[str, Any] | None:
    if not at:
        return None
    return {"at": str(at), "kind": kind, "actor": actor, "code": code, "tone": tone, **facts}


def timeline(
    result: Mapping[str, Any] | None,
    study: Mapping[str, Any] | None,
    books: Sequence[Mapping[str, Any]],
    *,
    limit: int = TIMELINE_LIMIT,
    discoveries: int = DISCOVERY_LIMIT,
) -> dict[str, Any]:
    """Recorded events of the run, newest first: detections, screens, security
    reads, follows, setups and triggers, the agents' verdicts, virtual buys and
    sells, the end. Only what the run or its study recorded."""
    items: list[dict[str, Any] | None] = []
    sources: dict[str, str] = {}
    if result is not None:
        sources["run"] = "RECORDED"
        for event in result.get("events") or []:
            kind = event.get("kind")
            if kind == "detect":
                launch = event.get("launch") or {}
                items.append(
                    _event(
                        event.get("at"),
                        "TOKEN_DISCOVERED",
                        "RUNNER",
                        str(event.get("reason") or "DETECTED"),
                        "info",
                        mint=launch.get("mint"),
                    )
                )
                if event.get("follow"):  # v1 followed at detection
                    items.append(
                        _event(
                            event.get("at"),
                            "FOLLOW_STARTED",
                            "RUNNER",
                            "FOLLOWED_AT_DETECTION",
                            "success",
                            mint=launch.get("mint"),
                        )
                    )
            elif kind == "follow":
                items.append(
                    _event(
                        event.get("at"),
                        "FOLLOW_STARTED",
                        "RUNNER",
                        "FOLLOWED",
                        "success",
                        mint=event.get("mint"),
                    )
                )
            elif kind == "release":
                items.append(
                    _event(
                        event.get("at"),
                        "FOLLOW_ENDED",
                        "RUNNER",
                        str(event.get("reason")),
                        "info",
                        mint=event.get("mint"),
                    )
                )
            elif kind == "end":
                items.append(
                    _event(event.get("at"), "RUN_ENDED", "RUNNER", str(event.get("reason")), "info")
                )
        selection = result.get("selection") or {}
        for screen in selection.get("screens") or []:
            refusals = screen.get("refusals") or {}
            items.append(
                _event(
                    screen.get("at"),
                    "CANDIDATES_SCREENED",
                    "RUNNER",
                    "CHOSEN" if screen.get("chosen") else "NONE_CHOSEN",
                    "success" if screen.get("chosen") else "info",
                    candidates=screen.get("candidates"),
                    passed=screen.get("passed"),
                    chosen=screen.get("chosen"),
                    refusals=_top(refusals, 4),
                )
            )
        for chosen in selection.get("chosen") or []:
            holders = chosen.get("holders") or {}
            state = str(chosen.get("state") or "")
            accepted = state == "FOLLOWED"
            items.append(
                _event(
                    holders.get("known_at"),
                    "SECURITY_CONFIRMED" if accepted else "SECURITY_REJECTED",
                    "ATLAS",
                    "HOLDERS_WITHIN_LIMIT" if accepted else state.removeprefix("REJECTED:"),
                    "success" if accepted else "danger",
                    mint=chosen.get("mint"),
                    top10_share=holders.get("top10_share_excl_curve"),
                )
            )
    if study is not None:
        sources["study"] = "INTERIM" if result and not result.get("ended_at") else "RECORDED"
        for decision in (study.get("paper") or {}).get("decisions") or []:
            at = decision.get("decision_at")
            if decision.get("vector") == "ANALYTICAL_SETUP":
                items.append(
                    _event(
                        at,
                        "SETUP_DETECTED",
                        "VECTOR",
                        "ANALYTICAL_SETUP",
                        "info",
                        follow=decision.get("follow"),
                    )
                )
            if decision.get("pulse") == "TRIGGERED":
                items.append(
                    _event(
                        at, "TRIGGER", "PULSE", "TRIGGERED", "info", follow=decision.get("follow")
                    )
                )
            failed = list(decision.get("failed") or [])
            items.append(
                _event(
                    at,
                    "AGENT_VERDICT",
                    "COMMANDER",
                    "ENTRY" if not failed else "NO_ENTRY",
                    "success" if not failed else "warning",
                    follow=decision.get("follow"),
                    failed=failed[:3],
                    commander=decision.get("commander_operational"),
                )
            )
    for book in books:
        for position in book.get("positions") or []:
            entry = position.get("entry") or {}
            items.append(
                _event(
                    entry.get("fill_at"),
                    "PAPER_BUY",
                    "PAPER",
                    str(book.get("rule")),
                    "info",
                    rule=book.get("rule"),
                    mint=position.get("mint"),
                    lamports=entry.get("lamports_in"),
                )
            )
            exit_ = position.get("exit")
            if exit_:
                items.append(
                    _event(
                        exit_.get("fill_at"),
                        "PAPER_SELL",
                        "PAPER",
                        str(exit_.get("reason")),
                        "success"
                        if int(
                            (position.get("result") or {}).get("pnl_after_all_costs_lamports") or 0
                        )
                        > 0
                        else "danger",
                        rule=book.get("rule"),
                        mint=position.get("mint"),
                        net_lamports=(position.get("result") or {}).get(
                            "pnl_after_all_costs_lamports"
                        ),
                    )
                )
    events = [e for e in items if e is not None]
    events.sort(key=lambda e: datetime.fromisoformat(e["at"]), reverse=True)
    counts = Counter(e["kind"] for e in events)
    # Every event but the many detections is kept; detections only the newest.
    discovered = [e for e in events if e["kind"] == "TOKEN_DISCOVERED"][:discoveries]
    kept = [e for e in events if e["kind"] != "TOKEN_DISCOVERED"][:limit] + discovered
    kept.sort(key=lambda e: datetime.fromisoformat(e["at"]), reverse=True)
    return {
        "events": kept,
        "total": len(events),
        "truncated": len(kept) < len(events),
        "discoveries_shown": len(discovered),
        "counts": dict(sorted(counts.items())),
        "sources": sources,
        "first_at": events[-1]["at"] if events else None,
        "last_at": events[0]["at"] if events else None,
    }


__all__ = ["EDGES", "ROLES", "TASKS", "agents", "network", "timeline"]
