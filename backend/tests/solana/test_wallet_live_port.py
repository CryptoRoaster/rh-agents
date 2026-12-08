"""The live Helius port of the wallet analysis, proven offline.

Everything runs against `wallets.simulated.SimulatedHelius` (an in-process
JSON-RPC answerer, SYNTHETIC data) through the real path:
`GuardedTransport` → `RpcClient` → `HeliusProviderPort` → `BudgetedPort` →
the shared ledger. No socket is opened; the only "key" is a dummy string.
"""

import os
import pickle
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from src.solana.live.rpc import HttpReply, HttpTransportError
from src.solana.providerbudget.ledger import BudgetRefused, Consumer, SharedBudget, init_ledger
from src.solana.providerbudget.sql import reservations
from src.solana.wallets.analysis import BudgetedPort, ProviderHalt, ProviderUnavailable, RunStop
from src.solana.wallets.helius import (
    ALLOWED_METHODS,
    RESPONSE_CAPS,
    AnswerRefused,
    GuardedTransport,
    HeliusEndpoint,
    HeliusProviderPort,
    KeyFileRefused,
    TransportRefused,
    UnbudgetedAttempt,
    load_key,
)
from src.solana.wallets.simulated import (
    SimulatedHelius,
    SimulatedScenario,
    synthetic_key,
    synthetic_signature,
)
from tests.solana.test_provider_budget import PERIOD, PLAN, Clock, _approval

DUMMY_KEY = "dummy-secret-0123456789abcdef"  # never a real key
APPROVAL = "FIXTURE_LIVE_PORT"


def _scenario() -> tuple[SimulatedScenario, str, str, str]:
    scenario = SimulatedScenario()
    funder, creator = synthetic_key("port:funder"), synthetic_key("port:creator")
    signature = scenario.add_transfer(
        "port:fund", funder, creator, 2_000_000_000, slot=900, target_empty=True
    )
    return scenario, funder, creator, signature


class Rig:
    def __init__(
        self, sessions: Any, budget: SharedBudget, clock: Clock, scenario: SimulatedScenario
    ) -> None:
        self.sessions, self.budget, self.clock = sessions, budget, clock
        self.endpoint = HeliusEndpoint(DUMMY_KEY)
        self.sim = SimulatedHelius(scenario, clock=clock)
        self.transport = GuardedTransport(self.sim, self.endpoint, clock=clock)
        self.port = HeliusProviderPort(
            self.transport, self.endpoint, max_requests=450, duration_seconds=1800
        )
        self.budgeted = BudgetedPort(self.port, budget, approval_id=APPROVAL, clock=clock)
        self.budgeted.claim = "run-token"

    async def states(self) -> list[tuple[str, int, str | None]]:
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    select(reservations.c.state, reservations.c.reserved, reservations.c.outcome)
                )
            ).all()
        return [(row.state, int(row.reserved), row.outcome) for row in rows]


@pytest.fixture
async def rig(ledger_db: Callable[[], Any]) -> Rig:
    clock = Clock()
    sessions = await ledger_db()
    ledger_id = await init_ledger(
        sessions, label="test", now=clock(), plan=PLAN, periods=[PERIOD], statements=[]
    )
    budget = SharedBudget(
        sessions, ledger_id=ledger_id, clock_source=clock, monotonic=clock.monotonic
    )
    await budget.issue(_approval(APPROVAL, wallet_limit=50, request_limit=50, credit_limit=40))
    await budget.activate(APPROVAL, actor="test")
    await budget.claim(APPROVAL, run_token="run-token", actor="test")
    scenario, *_ = _scenario()
    return Rig(sessions, budget, clock, scenario)


def _no_key(*texts: str) -> None:
    for text in texts:
        assert DUMMY_KEY not in text


# --- the key file ----------------------------------------------------------------


def _key_file(tmp_path: Path, content: str = DUMMY_KEY, mode: int = 0o600) -> Path:
    path = tmp_path / "helius-api-key"
    path.write_text(content + "\n")
    path.chmod(mode)
    return path


def test_a_private_key_file_gives_an_endpoint_that_never_shows_the_key(tmp_path):
    endpoint = load_key(_key_file(tmp_path))
    assert endpoint.url == f"https://mainnet.helius-rpc.com/?api-key={DUMMY_KEY}"
    _no_key(repr(endpoint), str(endpoint), f"{endpoint}", f"{endpoint!r}")
    assert endpoint.redact(f"GET {endpoint.url}") == (
        "GET https://mainnet.helius-rpc.com/?api-key=<redacted>"
    )
    with pytest.raises(TypeError):
        pickle.dumps(endpoint)


@pytest.mark.parametrize(
    ("mode", "content", "code"),
    [
        (0o644, DUMMY_KEY, "KEY_FILE_READABLE_BY_OTHERS"),
        (0o640, DUMMY_KEY, "KEY_FILE_READABLE_BY_OTHERS"),
        (0o600, "short", "KEY_MALFORMED"),
        (0o600, DUMMY_KEY + " second", "KEY_MALFORMED"),
        (0o600, "x" * 600, "KEY_FILE_TOO_LARGE"),
    ],
)
def test_an_unfit_key_file_is_refused_without_echoing_it(tmp_path, mode, content, code):
    with pytest.raises(KeyFileRefused) as refused:
        load_key(_key_file(tmp_path, content, mode))
    assert str(refused.value) == code
    _no_key(str(refused.value), "".join(traceback.format_exception(refused.value)))


def test_a_key_file_in_a_directory_others_can_write_is_refused(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    path = _key_file(shared)
    shared.chmod(0o777)
    try:
        with pytest.raises(KeyFileRefused, match="KEY_DIRECTORY_NOT_PRIVATE"):
            load_key(path)
    finally:
        shared.chmod(0o700)


def test_a_linked_relative_or_missing_key_file_is_refused(tmp_path):
    real = _key_file(tmp_path)
    link = tmp_path / "link"
    os.symlink(real, link)
    for path, code in (
        (link, "KEY_FILE_NOT_A_REGULAR_FILE"),
        (Path("relative/key"), "KEY_FILE_PATH_NOT_ABSOLUTE"),
        (tmp_path / "absent", "KEY_FILE_MISSING"),
        (tmp_path, "KEY_FILE_NOT_A_REGULAR_FILE"),
    ):
        with pytest.raises(KeyFileRefused, match=code):
            load_key(path)


# --- the transport guard -----------------------------------------------------------


async def test_an_unarmed_attempt_is_refused_before_anything_is_sent(rig):
    with pytest.raises(UnbudgetedAttempt):
        await rig.transport.post(rig.endpoint.url, b"{}", timeout_seconds=1)
    assert rig.sim.requests == [] and rig.transport.refused_unbudgeted == 1
    # Through the port: the same refusal halts the run, still nothing sent.
    with pytest.raises(ProviderHalt, match="TRANSPORT_GUARD:UnbudgetedAttempt"):
        await rig.port.signatures(synthetic_key("x"), before=None, until=None, limit=10)
    assert rig.sim.requests == [] and rig.transport.attempts == 0


async def test_only_the_three_read_methods_can_be_armed_or_sent(rig):
    assert ALLOWED_METHODS == {"getSignaturesForAddress", "getTransaction", "getMultipleAccounts"}
    for method in ("sendTransaction", "getBalance", "requestAirdrop", "simulateTransaction"):
        with pytest.raises(TransportRefused, match="METHOD_NOT_ALLOWED"):
            rig.transport.arm(method)
    rig.transport.arm("getTransaction")
    body = b'{"jsonrpc":"2.0","id":1,"method":"sendTransaction","params":[]}'
    with pytest.raises(TransportRefused, match="METHOD_NOT_THE_RESERVED_ONE"):
        await rig.transport.post(rig.endpoint.url, body, timeout_seconds=1)
    rig.transport.arm("getTransaction")
    with pytest.raises(TransportRefused, match="ENDPOINT_NOT_ALLOWED"):
        await rig.transport.post("https://example.invalid/", body, timeout_seconds=1)
    assert rig.sim.requests == [] and rig.transport.attempts == 0
    # Arming twice without an attempt between is a wiring fault, refused.
    rig.transport.arm("getTransaction")
    with pytest.raises(UnbudgetedAttempt):
        rig.transport.arm("getTransaction")


async def test_a_method_the_approval_does_not_name_is_never_reserved(rig):
    with pytest.raises(BudgetRefused):
        await rig.budget.reserve(
            consumer=Consumer.WALLET_INTEL,
            approval_id=APPROVAL,
            method="sendTransaction",
            reserved=10,
            expected=1,
            wallet=None,
            claim="run-token",
        )
    assert await rig.states() == []


async def test_a_transport_failure_leaves_without_the_url_or_its_text(rig):
    class Leaky:
        async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
            raise OSError(f"connect failed for {url}")

    transport = GuardedTransport(Leaky(), rig.endpoint, clock=rig.clock)
    transport.arm("getTransaction")
    body = b'{"jsonrpc":"2.0","id":1,"method":"getTransaction","params":[]}'
    with pytest.raises(HttpTransportError) as raised:
        await transport.post(rig.endpoint.url, body, timeout_seconds=1)
    error = raised.value
    assert str(error) == "OSError" and error.__cause__ is None and error.__context__ is None
    _no_key(str(error), repr(error), "".join(traceback.format_exception(error)))
    assert transport.attempts == 1  # it was handed to the network: sent or unknown


async def test_answers_over_the_method_cap_or_without_a_trusted_date_are_refused(rig):
    url = rig.endpoint.url
    body = b'{"jsonrpc":"2.0","id":1,"method":"getMultipleAccounts","params":[]}'

    class Fixed:
        def __init__(self, reply: HttpReply) -> None:
            self.reply = reply

        async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
            return self.reply

    date = {"date": "Tue, 08 Dec 2026 10:00:00 GMT"}
    big = HttpReply(200, b"x" * (RESPONSE_CAPS["getMultipleAccounts"] + 1), date)
    cases: list[tuple[HttpReply, type[Exception], str]] = [
        (big, AnswerRefused, "RESPONSE_TOO_LARGE"),
        (HttpReply(200, b"{}", {}), ProviderHalt, "PROVIDER_DATE_MISSING"),
        (HttpReply(200, b"{}", {"date": "garbage"}), ProviderHalt, "PROVIDER_DATE_MALFORMED"),
        (
            HttpReply(200, b"{}", {"date": "Tue, 08 Dec 2026 10:05:00 GMT"}),
            ProviderHalt,
            "PROVIDER_CLOCK_SKEW",
        ),
    ]
    for reply, kind, code in cases:
        transport = GuardedTransport(Fixed(reply), rig.endpoint, clock=rig.clock)
        transport.arm("getMultipleAccounts")
        with pytest.raises(kind, match=code):
            await transport.post(url, body, timeout_seconds=1)
    transport = GuardedTransport(
        Fixed(HttpReply(200, b"{}", {**date, "set-cookie": "x", "retry-after": "3"})),
        rig.endpoint,
        clock=rig.clock,
    )
    transport.arm("getMultipleAccounts")
    kept = await transport.post(url, body, timeout_seconds=1)
    assert kept.headers == {"retry-after": "3"} and transport.last_skew_seconds == 0.0


# --- the port through the budget -----------------------------------------------------


async def test_each_request_is_one_reservation_and_one_http_attempt(rig):
    scenario, funder, creator, signature = _scenario()
    listing = await rig.budgeted.signatures(creator, before=None, until=None, limit=10)
    assert [item["signature"] for item in listing] == [signature]  # type: ignore[attr-defined]
    found = await rig.budgeted.transaction(signature, creator, commitment="finalized")
    assert found is not None and found["slot"] == 900
    accounts = await rig.budgeted.multiple_accounts([funder], creator)
    assert accounts == [
        {"owner": "11111111111111111111111111111111", "executable": False, "lamports": 1}
    ]
    assert [method for method, _ in rig.sim.requests] == [
        "getSignaturesForAddress",
        "getTransaction",
        "getMultipleAccounts",
    ]
    assert rig.transport.attempts == 3 == len(rig.budgeted.calls)
    assert sorted(await rig.states()) == [
        ("SETTLED", 1, "OK"),
        ("SETTLED", 10, "OK"),
        ("SETTLED", 10, "OK"),
    ]
    # The listing was asked at `finalized`; the account read without data.
    options = rig.sim.requests[2][1][1]
    assert options["dataSlice"] == {"offset": 0, "length": 0}
    assert rig.sim.requests[0][1][1]["commitment"] == "finalized"
    assert rig.sim.urls == {rig.endpoint.url}


@pytest.mark.parametrize(
    ("method", "fault", "kind", "code", "outcome"),
    [
        ("getTransaction", "timeout", ProviderUnavailable, None, "SEND_STATUS_UNKNOWN"),
        ("getTransaction", "crash", ProviderUnavailable, None, "SEND_STATUS_UNKNOWN"),
        ("getTransaction", "unknown_send", ProviderUnavailable, None, "SEND_STATUS_UNKNOWN"),
        ("getTransaction", "server_error", ProviderUnavailable, None, "HTTP_503"),
        ("getTransaction", "rate_limit", ProviderHalt, "PROVIDER_RATE_LIMITED", "HTTP_429"),
        ("getTransaction", "redirect", ProviderHalt, "PROVIDER_REDIRECT_REFUSED", "HTTP_302"),
        (
            "getTransaction",
            "wrong_id",
            ProviderHalt,
            "RESPONSE_ID_MISMATCH",
            "RESPONSE_ID_MISMATCH",
        ),
        (
            "getTransaction",
            "clock_skew",
            ProviderHalt,
            "PROVIDER_CLOCK_SKEW",
            "SENT_ANSWER_REFUSED",
        ),
        ("getTransaction", "no_date", ProviderHalt, "PROVIDER_DATE_MISSING", "SENT_ANSWER_REFUSED"),
        ("getTransaction", "oversized", ProviderUnavailable, None, "SENT_ANSWER_REFUSED"),
        ("getTransaction", "malformed", ProviderUnavailable, None, "SENT_ANSWER_REFUSED"),
        ("getMultipleAccounts", "oversized", ProviderUnavailable, None, "SENT_ANSWER_REFUSED"),
    ],
)
async def test_a_failed_attempt_is_audited_kept_counted_and_never_retried(
    rig, method, fault, kind, code, outcome
):
    _, funder, creator, signature = _scenario()
    rig.sim.queue_fault(method, fault)
    with pytest.raises(kind) as raised:
        if method == "getTransaction":
            await rig.budgeted.transaction(signature, creator, commitment="finalized")
        else:
            await rig.budgeted.multiple_accounts([funder], creator)
    if code is not None:
        assert raised.value.reason == code  # type: ignore[attr-defined]
    _no_key(
        str(raised.value), repr(raised.value), "".join(traceback.format_exception(raised.value))
    )
    # Exactly one HTTP attempt: the client's retries are off and nothing else sends.
    assert len(rig.sim.requests) == 1 and rig.transport.attempts == 1
    # Sent (or not provably unsent): settled with its credits kept, never released.
    [(state, reserved, recorded)] = await rig.states()
    assert state == "SETTLED" and recorded == outcome
    assert reserved == (10 if method == "getTransaction" else 1)
    assert [call.outcome for call in rig.budgeted.calls] == [outcome]


async def test_a_window_that_closes_inside_the_client_releases_the_unsent_reservation(rig):
    _, _, creator, signature = _scenario()
    rig.port.window_closed = lambda: True  # the run's deadline passed after reserving
    with pytest.raises(RunStop, match="TIME_LIMIT"):
        await rig.budgeted.transaction(signature, creator, commitment="finalized")
    assert rig.sim.requests == [] and rig.transport.attempts == 0
    assert await rig.states() == [("RELEASED", 10, "NOT_SENT:TIME_LIMIT")]


async def test_invalid_parameters_are_refused_and_their_reservation_released(rig):
    creator = synthetic_key("port:creator")
    for bad in (0, 1001, True):
        with pytest.raises(ProviderUnavailable):
            await rig.budgeted.signatures(creator, before=None, until=None, limit=bad)
    with pytest.raises(ProviderUnavailable):
        await rig.budgeted.transaction("not-a-signature", creator, commitment="finalized")
    with pytest.raises(ProviderUnavailable):
        await rig.budgeted.transaction(synthetic_signature("a"), creator, commitment="processed")
    with pytest.raises(ProviderUnavailable):
        await rig.budgeted.multiple_accounts([creator, creator], creator)
    assert rig.sim.requests == [] and rig.transport.attempts == 0
    assert {state for state, _, _ in await rig.states()} == {"RELEASED"}
    # The transport was disarmed after each refusal: no attempt can ride on it.
    with pytest.raises(UnbudgetedAttempt):
        await rig.transport.post(rig.endpoint.url, b"{}", timeout_seconds=1)


async def test_a_listing_weaker_than_finalized_or_an_older_account_read_is_refused(rig):
    _, funder, creator, _ = _scenario()
    rig.sim.scenario.histories[creator][0]["confirmationStatus"] = "confirmed"
    with pytest.raises(ProviderUnavailable):
        await rig.budgeted.signatures(creator, before=None, until=None, limit=10)
    assert rig.budgeted.calls[-1].outcome == "SENT_ANSWER_REFUSED"
    await rig.budgeted.multiple_accounts([funder], creator)
    rig.sim.scenario.head_slot -= 1_000  # a node far behind the one that answered first
    with pytest.raises(ProviderUnavailable):
        await rig.budgeted.multiple_accounts([funder], creator)
    assert rig.sim.requests[-1][1][1]["minContextSlot"] == 400_000_000 - 150


async def test_the_client_never_sends_more_than_its_request_cap(rig):
    _, _, creator, signature = _scenario()
    port = HeliusProviderPort(rig.transport, rig.endpoint, max_requests=2, duration_seconds=60)
    budgeted = BudgetedPort(port, rig.budget, approval_id=APPROVAL, clock=rig.clock)
    budgeted.claim = "run-token"
    for _ in range(2):
        await budgeted.transaction(signature, creator, commitment="finalized")
    with pytest.raises(ProviderHalt, match="RPC_LIMIT"):
        await budgeted.transaction(signature, creator, commitment="finalized")
    assert len(rig.sim.requests) == 2
    assert sorted(state for state, _, _ in await rig.states()) == [
        "RELEASED",
        "SETTLED",
        "SETTLED",
    ]


async def test_the_rate_window_waits_on_the_given_clock_not_by_sending(rig):
    _, _, creator, signature = _scenario()
    now = [0.0]
    waited: list[float] = []

    async def sleep(seconds: float) -> None:
        waited.append(seconds)
        now[0] += seconds

    port = HeliusProviderPort(
        rig.transport,
        rig.endpoint,
        max_requests=450,
        duration_seconds=60,
        sleep=sleep,
        monotonic=lambda: now[0],
    )
    budgeted = BudgetedPort(port, rig.budget, approval_id=APPROVAL, clock=rig.clock)
    budgeted.claim = "run-token"
    port.client.budget._rpc_window.extend([0.0] * 120)  # the minute is full
    await budgeted.transaction(signature, creator, commitment="finalized")
    assert waited == [60.0] and len(rig.sim.requests) == 1


async def test_reprs_of_the_port_and_its_parts_hold_no_key(rig):
    _no_key(repr(rig.port), repr(rig.transport), repr(rig.endpoint), repr(rig.budgeted))
