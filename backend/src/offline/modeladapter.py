"""The interface a model-backed capability will be validated through, offline only.

ORBIT, SIGNAL and VECTOR ask a model live. Before any of that can be validated
offline, the exchange itself has to be bounded and checkable. This module
defines it, and nothing in it can reach a model:

- **structured in, structured out**: a `ModelRequest` carries the role, the
  capability, the case, the decision instant, structured inputs and the exact
  evidence references the model may cite; a `ModelResponse` carries a verdict
  code, reason codes and the references it cites. Free text is kept as data
  (bounded, never parsed, never followed).
- **identity**: provider, model id and version, and the kind of adapter
  (`RECORDED` or `TEST_DOUBLE`). There is no live kind: `live_adapter` refuses.
- **limits**: input and output size, cost and time. A response over any limit
  is rejected, never trimmed into shape.
- **validation**: the verdict must be one the capability allows; every cited
  reference must be one the request offered, known by the decision instant;
  reason codes must be codes. Anything else is a `Rejection` with a code.
- **authority**: `bounded` makes model output advisory and only ever more
  restrictive. It cannot turn a SENTINEL refusal, an engaged kill switch, an
  exhausted model budget or a missing approval into anything else.

Offline tests use `RecordedAdapter` (responses recorded earlier, looked up by
request digest) or `TestDoubleAdapter` (labelled TEST_DOUBLE). No figure from
either is a performance claim.
"""

import hashlib
import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, Literal, Protocol

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from src.offline.findings import EvidenceRef

INTERFACE_VERSION: Final = "offline-model-interface-v1"
AdapterKind = Literal["RECORDED", "TEST_DOUBLE"]
_CODE: Final = re.compile(r"^[A-Z][A-Z0-9_]{0,79}$")
MAX_NOTE_CHARS: Final = 2_000


class ModelCallsNotAuthorized(RuntimeError):
    """No external model call is authorised in this phase."""


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ModelIdentity(Frozen):
    provider: str = Field(min_length=1, max_length=40)
    model_id: str = Field(min_length=1, max_length=80)
    version: str = Field(min_length=1, max_length=40)
    kind: AdapterKind


class ModelLimits(Frozen):
    max_input_chars: int = Field(gt=0, le=200_000)
    max_output_chars: int = Field(gt=0, le=20_000)
    max_cost_usd: Decimal = Field(ge=0, le=Decimal("1"))
    timeout_seconds: float = Field(gt=0, le=120)


class ModelRequest(Frozen):
    role: Literal["ORBIT", "SIGNAL", "VECTOR"]
    capability: str
    case_id: str
    decision_at: AwareDatetime
    inputs: dict[str, Any]
    evidence: tuple[EvidenceRef, ...] = Field(max_length=32)
    allowed_verdicts: tuple[str, ...] = Field(min_length=1)
    identity: ModelIdentity
    limits: ModelLimits

    def digest(self) -> str:
        body = self.model_dump(mode="json")
        return hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()


class ModelResponse(Frozen):
    verdict: str
    reason_codes: tuple[str, ...] = ()
    cited: tuple[EvidenceRef, ...] = ()
    # Untrusted free text: stored as data, never interpreted.
    note: str | None = None
    cost_usd: Decimal = Decimal(0)
    identity: ModelIdentity
    request_digest: str


@dataclass(frozen=True)
class Rejection:
    code: str
    detail: str


@dataclass(frozen=True)
class Validated:
    verdict: str
    reason_codes: tuple[str, ...]
    cited: tuple[EvidenceRef, ...]
    note: str | None
    identity: ModelIdentity
    cost_usd: Decimal
    elapsed_seconds: float
    request_digest: str


class Adapter(Protocol):
    identity: ModelIdentity

    def respond(self, request: ModelRequest) -> ModelResponse: ...


class RecordedAdapter:
    """Responses recorded earlier, looked up by request digest. A miss is a rejection."""

    def __init__(self, identity: ModelIdentity, recordings: Mapping[str, ModelResponse]) -> None:
        if identity.kind != "RECORDED":
            raise ValueError("a recorded adapter carries a RECORDED identity")
        self.identity = identity
        self._recordings = dict(recordings)

    def respond(self, request: ModelRequest) -> ModelResponse:
        try:
            return self._recordings[request.digest()]
        except KeyError:
            raise LookupError("MODEL_RECORDING_MISSING") from None


class TestDoubleAdapter:
    """A labelled stand-in for interface tests. Never validation evidence."""

    __test__ = False  # not a pytest class

    def __init__(
        self, identity: ModelIdentity, answer: Callable[[ModelRequest], ModelResponse]
    ) -> None:
        if identity.kind != "TEST_DOUBLE":
            raise ValueError("a test double carries a TEST_DOUBLE identity")
        self.identity = identity
        self._answer = answer

    def respond(self, request: ModelRequest) -> ModelResponse:
        return self._answer(request)


def live_adapter(*_: Any, **__: Any) -> Adapter:
    raise ModelCallsNotAuthorized("external model calls are not authorised offline")


def _input_size(request: ModelRequest) -> int:
    return len(json.dumps(request.inputs, sort_keys=True, default=str))


def validate(
    request: ModelRequest, response: ModelResponse, elapsed: float
) -> Validated | Rejection:
    if response.identity != request.identity:
        return Rejection("MODEL_IDENTITY_MISMATCH", "response from another model or adapter")
    if response.request_digest != request.digest():
        return Rejection("MODEL_RESPONSE_UNBOUND", "response does not answer this request")
    if elapsed > request.limits.timeout_seconds:
        return Rejection("MODEL_TIMEOUT", f"{elapsed:.3f}s > {request.limits.timeout_seconds}s")
    if response.cost_usd > request.limits.max_cost_usd:
        return Rejection("MODEL_COST_LIMIT", f"{response.cost_usd} > {request.limits.max_cost_usd}")
    size = (
        len(response.verdict)
        + sum(len(code) for code in response.reason_codes)
        + len(response.note or "")
    )
    if size > request.limits.max_output_chars or len(response.note or "") > MAX_NOTE_CHARS:
        return Rejection("MODEL_OUTPUT_TOO_LARGE", f"{size} characters")
    if response.verdict not in request.allowed_verdicts:
        return Rejection("MODEL_VERDICT_NOT_ALLOWED", response.verdict[:80])
    if not all(_CODE.fullmatch(code) for code in response.reason_codes):
        return Rejection("MODEL_REASON_NOT_A_CODE", "reason codes are UPPER_SNAKE codes only")
    offered = set(request.evidence)
    for item in response.cited:
        if item not in offered:
            return Rejection("MODEL_CITED_UNOFFERED_EVIDENCE", item.kind)
        if item.known_at > request.decision_at:
            return Rejection("MODEL_CITED_LATER_EVIDENCE", item.kind)
    return Validated(
        verdict=response.verdict,
        reason_codes=response.reason_codes,
        cited=response.cited,
        note=response.note,
        identity=response.identity,
        cost_usd=response.cost_usd,
        elapsed_seconds=round(elapsed, 6),
        request_digest=response.request_digest,
    )


def ask(
    adapter: Adapter,
    request: ModelRequest,
    *,
    budget_left_usd: Decimal,
    clock: Callable[[], float] = time.monotonic,
) -> Validated | Rejection:
    """One bounded exchange: budget first, then the adapter, then validation."""
    if adapter.identity != request.identity:
        return Rejection("MODEL_IDENTITY_MISMATCH", "adapter is not the requested model")
    if request.limits.max_cost_usd > budget_left_usd:
        return Rejection("MODEL_BUDGET_EXHAUSTED", "the remaining model budget cannot cover it")
    if _input_size(request) > request.limits.max_input_chars:
        return Rejection("MODEL_INPUT_TOO_LARGE", "structured inputs exceed the limit")
    started = clock()
    try:
        response = adapter.respond(request)
    except LookupError as error:
        return Rejection(str(error) or "MODEL_RECORDING_MISSING", "no recorded response")
    except ModelCallsNotAuthorized:
        raise
    except Exception as error:  # noqa: BLE001 - any adapter failure is a rejection
        return Rejection("MODEL_ERROR", type(error).__name__)
    return validate(request, response, clock() - started)


@dataclass(frozen=True)
class Authority:
    """What already decided, before and regardless of the model."""

    kill_switch: bool
    sentinel_outcome: str  # APPROVE / REJECT / PAUSE_SYSTEM
    approval_present: bool


def bounded(outcome: Validated | Rejection, authority: Authority) -> dict[str, Any]:
    """The model's place in the decision: advisory, and never less restrictive.

    The final gate is whatever SENTINEL, the kill switch and the approval
    already said. A model verdict is recorded next to it and can only add a
    reason to stop; it can never turn a refusal into a pass.
    """
    gates: list[str] = []
    if authority.kill_switch:
        gates.append("KILL_SWITCH")
    if authority.sentinel_outcome != "APPROVE":
        gates.append(f"SENTINEL_{authority.sentinel_outcome}")
    if not authority.approval_present:
        gates.append("APPROVAL_MISSING")
    model: dict[str, Any]
    if isinstance(outcome, Rejection):
        model = {"accepted": False, "code": outcome.code, "detail": outcome.detail}
        gates.append(outcome.code)
    else:
        model = {
            "accepted": True,
            "verdict": outcome.verdict,
            "reason_codes": list(outcome.reason_codes),
            "identity": outcome.identity.model_dump(),
            "cost_usd": str(outcome.cost_usd),
            "advisory": True,
        }
    return {
        "interface": INTERFACE_VERSION,
        "final_gate": "BLOCKED" if gates else "PASSED_TO_EXISTING_GATES",
        "blocked_by": gates,
        "model": model,
        "model_can_override": False,
    }


def recording(
    request: ModelRequest,
    *,
    verdict: str,
    reason_codes: tuple[str, ...] = (),
    cited: tuple[EvidenceRef, ...] = (),
    note: str | None = None,
    cost_usd: Decimal = Decimal(0),
) -> ModelResponse:
    """A response bound to one request (how recordings and test doubles are made)."""
    return ModelResponse(
        verdict=verdict,
        reason_codes=reason_codes,
        cited=cited,
        note=note,
        cost_usd=cost_usd,
        identity=request.identity,
        request_digest=request.digest(),
    )


__all__ = [
    "INTERFACE_VERSION",
    "Adapter",
    "Authority",
    "ModelCallsNotAuthorized",
    "ModelIdentity",
    "ModelLimits",
    "ModelRequest",
    "ModelResponse",
    "RecordedAdapter",
    "Rejection",
    "TestDoubleAdapter",
    "Validated",
    "ask",
    "bounded",
    "live_adapter",
    "recording",
    "validate",
]
