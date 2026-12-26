"""A SIMULATED Helius JSON-RPC transport for offline tests and the offline proof.

Everything here is SYNTHETIC: addresses and signatures are sha256 of labels,
histories and transactions are built in memory, and the transport answers
JSON-RPC bodies in process. It opens no socket and imports no network client.
It speaks to the real live path (`helius.GuardedTransport` →
`RpcClient` → `HeliusProviderPort` → `BudgetedPort` → the shared ledger) so
that path can be proven end to end without a provider.

Faults can be queued per method to exercise every refusal path: timeout,
rate limit, server error, wrong response id, malformed answer, oversized
answer, a crash while sending, an answer whose send status is unknown, a
redirect, a skewed or missing provider clock.
"""

import asyncio
import email.utils
import hashlib
import json
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.address import b58encode
from src.solana.live.rpc import HttpReply, HttpTransportError
from src.solana.wallets.address import CurvePoint, curve_point
from src.solana.wallets.decoder import SYSTEM_PROGRAM
from src.solana.wallets.rules import EvidenceType, Finality, Verification, WalletRole
from src.solana.wallets.store import (
    EvidenceSpec,
    RoleSpec,
    SourceSpec,
    add_evidence,
    add_role,
    ensure_source,
    refresh_wallets,
)

SIMULATED_SOURCE: Final = SourceSpec(
    source_key="fixture:simulated-pilot-creators",
    kind="FIXTURE",
    label="SYNTHETIC creators for the simulated pilot (offline proof)",
    fingerprint="0" * 64,
    provenance={"note": "synthetic; never a real wallet"},
    is_fixture=True,
)

BASE_TIME: Final = datetime(2026, 11, 1, tzinfo=UTC)
FAULTS: Final = frozenset(
    {
        "timeout",
        "rate_limit",
        "server_error",
        "wrong_id",
        "malformed",
        "oversized",
        "crash",
        "unknown_send",
        "redirect",
        "clock_skew",
        "no_date",
        "slot_contradiction",
        # SYNTHETIC header constellations (no recording of a real provider answer):
        "auth_no_date",
        "forbidden_no_date",
        "rate_limit_no_date",
        "server_error_no_date",
        "redirect_no_date",
        "malformed_date",
        "zoneless_date",
        "conflicting_date",
        "duplicate_date",
        # A JSON-RPC error -32015 on HTTP 200, as Solana nodes answer getTransaction
        # for a transaction newer than `maxSupportedTransactionVersion` (SYNTHETIC
        # message text: no recording of a real provider answer).
        "unsupported_version",
    }
)
# SYNTHETIC model of a provider's documented per-second request limit (Helius
# Free: 10 requests per second): a request beyond it in any rolling second is
# answered 429, as LIVE02 saw it. Not a recording of a real provider answer.
ROLLING_SECOND: Final = 1.0
# Non-200 answers without any `Date`, by fault: (status, extra header lines).
_STATUS_WITHOUT_DATE: Final = {
    "auth_no_date": (401, ()),
    "forbidden_no_date": (403, ()),
    "rate_limit_no_date": (429, (("retry-after", "1"),)),
    "server_error_no_date": (503, ()),
    "redirect_no_date": (302, (("location", "https://example.invalid/"),)),
}


def synthetic_key(label: str) -> str:
    """A synthetic on-curve address (a possible wallet) from a label."""
    index = 0
    while True:
        candidate = b58encode(hashlib.sha256(f"sim:{label}:{index}".encode()).digest())
        if curve_point(candidate) is CurvePoint.ON_CURVE:
            return candidate
        index += 1


def synthetic_signature(label: str) -> str:
    data = hashlib.sha256(f"sim:{label}".encode()).digest()
    return b58encode(data + hashlib.sha256(f"sim:{label}/2".encode()).digest())


def _system_transfer(lamports: int) -> str:
    return b58encode((2).to_bytes(4, "little") + lamports.to_bytes(8, "little"))


def transfer_transaction(
    label: str,
    source: str,
    target: str,
    lamports: int,
    *,
    slot: int,
    target_empty: bool,
) -> dict[str, Any]:
    """A successful System transfer, in the node's `json` encoding."""
    keys = [source, target, SYSTEM_PROGRAM]
    pre = [10_000_000_000, 0 if target_empty else 7_000_000, 1]
    post = [pre[0] - lamports - 5_000, pre[1] + lamports, 1]
    return {
        "slot": slot,
        "blockTime": int((BASE_TIME + timedelta(seconds=slot)).timestamp()),
        "version": "legacy",
        "meta": {
            "err": None,
            "fee": 5_000,
            "preBalances": pre,
            "postBalances": post,
            "innerInstructions": [],
            "loadedAddresses": {"writable": [], "readonly": []},
            "preTokenBalances": [],
            "postTokenBalances": [],
            "logMessages": [],
        },
        "transaction": {
            "signatures": [synthetic_signature(label)],
            "message": {
                "header": {"numRequiredSignatures": 1},
                "accountKeys": keys,
                "instructions": [
                    {"programIdIndex": 2, "accounts": [0, 1], "data": _system_transfer(lamports)}
                ],
            },
        },
    }


@dataclass
class SimulatedScenario:
    """Synthetic chain state: histories (newest first), transactions, accounts."""

    histories: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    transactions: dict[str, dict[str, Any]] = field(default_factory=dict)
    accounts: dict[str, dict[str, Any]] = field(default_factory=dict)
    head_slot: int = 400_000_000

    def add_transfer(
        self,
        label: str,
        source: str,
        target: str,
        lamports: int,
        *,
        slot: int,
        target_empty: bool,
        failed: bool = False,
    ) -> str:
        raw = transfer_transaction(
            label, source, target, lamports, slot=slot, target_empty=target_empty
        )
        if failed:
            raw["meta"]["err"] = {"InstructionError": [0, "Custom"]}
        signature = str(raw["transaction"]["signatures"][0])
        self.transactions[signature] = raw
        entry = {
            "signature": signature,
            "slot": slot,
            "blockTime": raw["blockTime"],
            "err": raw["meta"]["err"],
            "memo": None,
            "confirmationStatus": "finalized",
        }
        for address in (source, target):
            listing = self.histories.setdefault(address, [])
            listing.append(entry)
            listing.sort(key=lambda item: (-int(item["slot"]), item["signature"]))
        self.accounts.setdefault(
            source, {"owner": SYSTEM_PROGRAM, "executable": False, "lamports": 1}
        )
        self.accounts.setdefault(
            target, {"owner": SYSTEM_PROGRAM, "executable": False, "lamports": 1}
        )
        return signature


def pilot_scenario(creators: Sequence[str], *, prefix: str = "pilot") -> SimulatedScenario:
    """A synthetic pilot: each creator funded from an empty balance by a funder
    (two creators share one), the funder funded in turn, one creator with a
    failed transaction before its first deposit, one funder that is a program
    account (not followed), and outgoing proceeds."""
    scenario = SimulatedScenario()
    shared = synthetic_key(f"{prefix}:shared-funder")
    root = synthetic_key(f"{prefix}:root")
    for index, creator in enumerate(creators):
        base = 1_000 + index * 100
        funder = shared if index in (0, 1) else synthetic_key(f"{prefix}:funder:{index}")
        if index == 2:
            scenario.add_transfer(
                f"{prefix}:failed-before:{index}",
                creator,
                root,
                1,
                slot=base - 50,
                target_empty=False,
                failed=True,
            )
        scenario.add_transfer(
            f"{prefix}:fund-funder:{index}",
            root,
            funder,
            5_000_000_000,
            slot=base - 10,
            target_empty=funder not in scenario.accounts or index > 1,
        )
        scenario.add_transfer(
            f"{prefix}:fund:{index}", funder, creator, 2_000_000_000, slot=base, target_empty=True
        )
        scenario.add_transfer(
            f"{prefix}:proceeds:{index}",
            creator,
            synthetic_key(f"{prefix}:proceeds-target:{index}"),
            1_000_000_000,
            slot=base + 20,
            target_empty=True,
        )
        if index == 3:
            scenario.accounts[funder] = {
                "owner": synthetic_key(f"{prefix}:some-program"),
                "executable": False,
                "lamports": 1,
            }
    return scenario


async def register_synthetic_creators(
    sessions: async_sessionmaker[AsyncSession], creators: Sequence[str], *, now: datetime
) -> None:
    """Register synthetic creators the way an import does (a decoded curve
    account naming them), all flagged `is_fixture`. Never for real wallets."""
    async with sessions.begin() as session:
        await ensure_source(session, SIMULATED_SOURCE, now)
        for index, creator in enumerate(creators):
            mint = synthetic_key(f"sim-mint:{creator}")
            evidence_id, _ = await add_evidence(
                session,
                EvidenceSpec(
                    evidence_type=EvidenceType.ONCHAIN_ACCOUNT_READ,
                    source_key=SIMULATED_SOURCE.source_key,
                    subject_kind="CURVE_ACCOUNT",
                    subject=synthetic_key(f"sim-curve:{creator}"),
                    known_at=now,
                    content={"creator": creator, "synthetic": True, "index": index},
                    finality=Finality.FINALIZED,
                    launch_mint=mint,
                    observed_at=now,
                    observed_at_basis="SYNTHETIC",
                    slot=1_000 + index,
                    is_fixture=True,
                ),
                now,
            )
            await add_role(
                session,
                RoleSpec(
                    address=creator,
                    role=WalletRole.CURVE_CREATOR,
                    evidence_id=evidence_id,
                    known_at=now,
                    verification=Verification.VERIFIED_ONCHAIN,
                    observed_at=now,
                    launch_mint=mint,
                ),
            )
        await refresh_wallets(session, list(creators), now)


class SimulatedHelius:
    """An in-process HTTP port answering Helius JSON-RPC from a scenario."""

    def __init__(
        self,
        scenario: SimulatedScenario,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        faults: Mapping[str, Sequence[str]] | None = None,
        on_send: Callable[[str], None] | None = None,
        monotonic: Callable[[], float] | None = None,
        rate_limit_per_second: int | None = None,
    ) -> None:
        self.scenario, self._clock = scenario, clock
        if rate_limit_per_second is not None and (rate_limit_per_second < 1 or monotonic is None):
            raise ValueError("A simulated rate limit needs a positive limit and a clock")
        self._monotonic = monotonic
        self._rate_limit = rate_limit_per_second
        # Send instants on `monotonic` (when given): what a provider would count.
        self.sent_at: list[float] = []
        self.rate_limited = 0
        self._faults: dict[str, deque[str]] = {
            method: deque(items) for method, items in (faults or {}).items()
        }
        for items in self._faults.values():
            if not set(items) <= FAULTS:
                raise ValueError("Unknown simulated fault")
        self.requests: list[tuple[str, list[Any]]] = []
        self.urls: set[str] = set()
        self._on_send = on_send

    def queue_fault(self, method: str, fault: str) -> None:
        if fault not in FAULTS:
            raise ValueError("Unknown simulated fault")
        self._faults.setdefault(method, deque()).append(fault)

    def _date(self, offset: timedelta = timedelta(0)) -> str:
        return email.utils.format_datetime(self._clock() + offset, usegmt=True)

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        del timeout_seconds
        self.urls.add(url)
        request = json.loads(body)
        method, params, request_id = request["method"], request["params"], request["id"]
        self.requests.append((method, params))
        if self._on_send is not None:
            self._on_send(method)
        if self._monotonic is not None:
            now = self._monotonic()
            self.sent_at.append(now)
            if self._rate_limit is not None:
                recent = [at for at in self.sent_at if now - at < ROLLING_SECOND]
                if len(recent) > self._rate_limit:
                    self.rate_limited += 1
                    return HttpReply(429, b'{"error":"rate limited"}', {"retry-after": "1"})
        queue = self._faults.get(method)
        fault = queue.popleft() if queue else None
        if fault == "timeout":
            raise TimeoutError("simulated timeout")
        if fault == "crash":
            raise RuntimeError(f"simulated crash while sending to {url}")
        if fault == "unknown_send":
            raise HttpTransportError("simulated connection reset after the request was written")
        if fault == "rate_limit":
            return HttpReply(429, b'{"error":"rate limited"}', {"date": self._date()})
        if fault == "server_error":
            return HttpReply(503, b"unavailable", {"date": self._date()})
        if fault == "redirect":
            return HttpReply(
                302, b"", {"location": "https://example.invalid/", "date": self._date()}
            )
        if fault in _STATUS_WITHOUT_DATE:
            status, lines = _STATUS_WITHOUT_DATE[fault]
            return HttpReply(status, b"", dict(lines), header_items=tuple(lines))
        items: tuple[tuple[str, str], ...] = ()
        if fault == "no_date":
            headers: dict[str, str] = {}
        elif fault == "clock_skew":
            headers = {"date": self._date(timedelta(minutes=10))}
        elif fault == "malformed_date":
            headers = {"date": "yesterday, around noon"}
        elif fault == "zoneless_date":
            headers = {"date": self._date().replace("GMT", "-0000")}
        elif fault in ("conflicting_date", "duplicate_date"):
            first = self._date()
            second = self._date(timedelta(seconds=30)) if fault == "conflicting_date" else first
            items = (("date", first), ("date", second))
            headers = {"date": ", ".join(value for _, value in items)}  # joined, as httpx does
        else:
            headers = {"date": self._date()}
        reply_id = request_id + 1 if fault == "wrong_id" else request_id
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": reply_id}
        stored_version = (
            self.scenario.transactions.get(params[0], {}).get("version")
            if method == "getTransaction" and isinstance(params[0], str)
            else None
        )
        asked = (
            int(params[1].get("maxSupportedTransactionVersion", -1))
            if method == "getTransaction" and len(params) > 1 and isinstance(params[1], dict)
            else -1
        )
        if fault is None and type(stored_version) is int and stored_version > max(asked, 0):
            # A stored transaction newer than the request declares: -32015, as a
            # node answers (SYNTHETIC message text).
            fault = "unsupported_version"
        if fault == "unsupported_version":
            payload["error"] = {
                "code": -32015,
                "message": "SYNTHETIC: transaction version not supported by this request",
            }
        else:
            payload["result"] = self._answer(method, params, fault)
        if fault == "oversized":
            payload["padding"] = "x" * (3 * 1024 * 1024)
        await asyncio.sleep(0)
        if not items:
            items = tuple(headers.items())
        return HttpReply(200, json.dumps(payload).encode(), headers, header_items=items)

    def _answer(self, method: str, params: list[Any], fault: str | None) -> Any:
        if method == "getSignaturesForAddress":
            address, options = params[0], params[1]
            items = self.scenario.histories.get(address, [])
            start = 0
            before = options.get("before")
            if before is not None:
                start = next(
                    (i + 1 for i, item in enumerate(items) if item["signature"] == before),
                    len(items),
                )
            page: list[dict[str, Any]] = []
            for item in items[start:]:
                if options.get("until") is not None and item["signature"] == options["until"]:
                    break
                page.append(dict(item))
                if len(page) == options["limit"]:
                    break
            if fault == "malformed" and page:
                page[0]["signature"] = "not-a-signature"
            return page
        if method == "getTransaction":
            found = self.scenario.transactions.get(params[0])
            if found is None:
                return None
            answer = json.loads(json.dumps(found))
            if fault == "malformed":
                answer["transaction"]["signatures"] = [synthetic_signature("someone-else")]
            if fault == "slot_contradiction":
                answer["slot"] = int(answer["slot"]) + 1
            return answer
        if method == "getMultipleAccounts":
            values = [self.scenario.accounts.get(item) for item in params[0]]
            return {"context": {"slot": self.scenario.head_slot}, "value": values}
        return None  # never reached through the guarded transport


__all__ = [
    "FAULTS",
    "SimulatedHelius",
    "SimulatedScenario",
    "pilot_scenario",
    "register_synthetic_creators",
    "synthetic_key",
    "synthetic_signature",
    "transfer_transaction",
]
