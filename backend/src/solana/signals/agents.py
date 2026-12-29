"""The ten roles, each answering its own question about one signal. Deterministic.

No language model is asked and none pretends to have been. Every statement is
taken from the gates, the score or the evidence of the same decision, with its
moment; a role without evidence says so and a role with no part in a strategy is
not involved. COMMANDER words the decision that `gates.verdict` made, SENTINEL can
only refuse, and no role releases a trade.

Unvalidated wallets are used here for comparison only. The contract
`rh-wallet-intel-contract/1` and what it gives to the agents is not touched.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from src.solana.signals import rules
from src.solana.signals.contracts import SignalCandidate, State, Status

WALLET_CONTRACT: Final = "rh-wallet-intel-contract/1"
TASKS: Final[dict[str, str]] = {
    "ORBIT": "Marktaktivität, Volumen und Liquidität",
    "ATLAS": "Sicherheit, Creator, Halter und Manipulation",
    "SIGNAL": "Auffällige Wallets und unabhängiger Konsens",
    "VECTOR": "Marktphase, Setup und Invalidierung",
    "PULSE": "Auslöser, Aktualität und Ablauf",
    "ANCHOR": "Einstieg, Verkauf, Preiswirkung und Kosten",
    "FUSE": "Belege zusammenführen und Widersprüche finden",
    "COMMANDER": "Entscheidung über Beobachtung, Ablehnung oder Signal",
    "SENTINEL": "Verbindliche Sicherheitsgrenzen",
    "LEDGER": "Unveränderliche Aufzeichnung",
}
GATES: Final[dict[str, tuple[str, ...]]] = {
    "ORBIT": ("venue", "activity", "liquidity", "hours", "steps", "liquidity_usd", "age", "volume"),
    "ATLAS": ("security", "creator", "program", "manipulation"),
    "SIGNAL": ("history", "groups", "positive"),
    "ANCHOR": ("entry", "exit", "costs"),
    "PULSE": ("data",),
    "SENTINEL": ("security", "limits"),
}
VERDICTS: Final[dict[str, str]] = {
    "SUPPORTS": "spricht dafür",
    "OBJECTS": "spricht dagegen",
    "OPEN": "Belege fehlen",
    "NEUTRAL": "ohne Urteil",
    "NOT_INVOLVED": "nicht beteiligt",
    "RECORDED": "aufgezeichnet",
}


# How a check's answer reads in a sentence.
ANSWERS: Final[dict[str, str]] = {
    "PASS": "bestanden",
    "REJECTED": "nicht bestanden",
    "INCOMPLETE": "unvollständig",
    "STALE": "veraltet",
    "UNKNOWN": "unbekannt",
    "NOT_APPLICABLE": "entfällt",
}
FLAGS: Final[dict[str, str]] = {
    "HIGH_VOLATILITY": "starke Schwankung",
    "LOW_VOLATILITY": "geringe Schwankung",
    "LIQUIDITY_RISING": "Liquidität steigt",
    "LIQUIDITY_FALLING": "Liquidität sinkt",
}
RECORDS: Final[dict[str, str]] = {
    "POSITIVE": "positiv",
    "NOT_POSITIVE": "nicht positiv",
    "SHORT": "zu kurz",
    "NONE": "keine Vorgeschichte",
    "IMPORTED_LATER": "damals nicht bekannt",
}


def _verdict(own: Sequence[Mapping[str, Any]]) -> str:
    states = {g["status"] for g in own}
    if Status.REJECTED in states:
        return "OBJECTS"
    if states - {Status.PASS}:
        return "OPEN"
    return "SUPPORTS"


def _sol(value: int | None, digits: int = 2) -> str:
    if value is None:
        return "unbekannt"
    return f"{value / rules.SOL:.{digits}f}".replace(".", ",") + " SOL"


def _percent(value: float, digits: int = 1) -> str:
    return f"{100 * value:.{digits}f}".replace(".", ",") + " %"


def _decimal(value: float) -> str:
    return f"{value:.1f}".replace(".", ",")


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


def judge(
    c: SignalCandidate,
    checks: Sequence[Mapping[str, Any]],
    scored: Mapping[str, Any],
    state: State,
    decided_at: datetime,
    valid_until: datetime,
) -> list[dict[str, Any]]:
    by_key = {g["key"]: g for g in checks}
    m, f, e = c.market, c.features, c.execution
    out: list[dict[str, Any]] = []

    def add(
        name: str, verdict: str, why: str, evidence: Sequence[str], missing: Sequence[str] = (),
        influence: str = "NONE",
    ) -> None:  # fmt: skip
        out.append(
            {
                "agent": name,
                "task": TASKS[name],
                "status": "NOT_INVOLVED" if verdict == "NOT_INVOLVED" else "DONE",
                "verdict": verdict,
                "reason": why,
                "evidence": list(evidence),
                "missing": list(missing),
                "at": decided_at,
                "influence": influence,
            }
        )

    def gated(name: str, why: str) -> None:
        own = [by_key[k] for k in GATES[name] if k in by_key]
        verdict = _verdict(own)
        blocking = [g for g in own if g["status"] != Status.PASS]
        add(
            name,
            verdict,
            why,
            [f"{g['name']}: {ANSWERS[g['status']]}" for g in own],
            [g["name"] for g in own if g["status"] in ("UNKNOWN", "INCOMPLETE", "STALE")],
            "BLOCKS" if blocking else "ALLOWS",
        )

    volume = f.get("volume")
    gated(
        "ORBIT",
        f"{f.get('recent_trades', 0)} Trades in 5 Minuten, Volumen im Fenster "
        f"{_sol(volume)}, Liquidität {_sol(m.liquidity_lamports)}.",
    )
    share = c.security.facts.get("top10_share_excl_curve")
    gated(
        "ATLAS",
        f"Sicherheitsprüfung {ANSWERS[c.security.status]}"
        + ("." if share is None else f", Top-10-Anteil {_percent(float(share))}."),
    )
    if c.strategy in rules.WALLET_FREE:
        add("SIGNAL", "NOT_INVOLVED", "Diese Strategie wertet nicht aus, wer handelt.", [])
    else:
        own = [by_key[k] for k in GATES["SIGNAL"] if k in by_key]
        counts = [f"{w.address[:6]}…: {RECORDS.get(w.record, w.record)}" for w in c.wallets[:8]]
        text = (
            f"{_count(len(c.wallets), 'Wallet', 'Wallets')} in "
            f"{_count(len(c.groups), 'Gruppe', 'vermutlich unabhängigen Gruppen')}. "
            "Keine Social-Daten vorhanden."
        )
        blocking = [g for g in own if g["status"] != Status.PASS]
        add(
            "SIGNAL",
            _verdict(own) if own else "NEUTRAL",
            text,
            counts,
            [*(g["name"] for g in blocking), "Social-Daten"],
            "BLOCKS" if blocking else "ALLOWS" if own else "NONE",
        )
    phase = rules.PHASES[m.phase]
    add(
        "VECTOR",
        "OPEN" if m.phase == "UNKNOWN" else "OBJECTS" if m.phase == "DOWNTREND" else "NEUTRAL",
        f"Marktphase: {phase}. Ungültig, wenn der Creator verkauft oder eine "
        "Sicherheitsprüfung vor dem Einstieg fehlschlägt.",
        [phase, *(FLAGS.get(x, x) for x in f.get("phase_flags", []))],
        ["Marktphase"] if m.phase == "UNKNOWN" else [],
    )
    late = round((c.available_at - c.signal_at).total_seconds())
    timely = by_key["data"]["status"] == Status.PASS
    add(
        "PULSE",
        "SUPPORTS" if timely else "OPEN",
        f"Auslöser {late} s nach dem Block bekannt, gültig für "
        f"{round((valid_until - c.signal_at).total_seconds() / 60)} min.",
        [f"Auslöser {c.trigger[:10]}…"],
        [] if timely else ["rechtzeitige Aufzeichnung"],
        "ALLOWS" if timely else "BLOCKS",
    )
    if e.round_trip_cost is None:
        text = "Einstieg nicht rechenbar."
    else:
        text = (
            f"Kauf und Verkauf von {_sol(e.size)} kosten zusammen {_sol(e.round_trip_cost, 4)}, "
            f"Preiswirkung {_percent(e.impact or 0, 2)}."
        )
    gated("ANCHOR", text)
    against = [g["name"] for g in checks if g["status"] == Status.REJECTED]
    unclear = [g["name"] for g in checks if g["status"] in ("UNKNOWN", "INCOMPLETE", "STALE")]
    passed = [g["name"] for g in checks if g["status"] == Status.PASS]
    conflict = bool(against and scored["priority"] >= 50)
    add(
        "FUSE",
        "OBJECTS" if against else "OPEN" if unclear else "SUPPORTS",
        f"{len(passed)} Pflichtprüfungen bestanden, {len(against)} nicht, {len(unclear)} offen. "
        f"Score {_decimal(scored['score'])} von {scored['possible']}."
        + (" Widerspruch: hoher Score trotz Ausschluss." if conflict else ""),
        [
            f"{k['name']}: {_decimal(k['points'])} von {k['of']}"
            for k in scored["components"]
            if k["applies"]
        ],
        unclear,
    )
    text = {
        State.PAPER_SIGNAL: "Alle Pflichtprüfungen bestanden: hypothetisches Signal.",
        State.REJECTED: "Abgelehnt: " + ", ".join(against[:3]) + ".",
    }.get(state, "Kein Signal: " + ", ".join(unclear[:3]) + " offen.")
    add(
        "COMMANDER",
        "SUPPORTS" if state is State.PAPER_SIGNAL else "OBJECTS" if against else "OPEN",
        text,
        [f"{g['name']}: {ANSWERS[g['status']]}" for g in checks if g["status"] != Status.PASS][:3]
        or ["alle Pflichtprüfungen bestanden"],
        influence="DECIDES",
    )
    guards = [by_key[k] for k in GATES["SENTINEL"]]
    add(
        "SENTINEL",
        _verdict(guards),
        "Bestehende Grenzen unverändert angewendet. Handelsfreigabe: NOT_GRANTED.",
        [f"{g['name']}: {ANSWERS[g['status']]}" for g in guards],
        [g["name"] for g in guards if g["status"] in ("UNKNOWN", "INCOMPLETE", "STALE")],
        "BLOCKS" if any(g["status"] != Status.PASS for g in guards) else "ALLOWS",
    )
    add(
        "LEDGER",
        "RECORDED",
        f"Entscheidung mit Regelversion {rules.VERSION} gespeichert, wird nicht geändert.",
        [c.key[:16]],
    )
    return out
