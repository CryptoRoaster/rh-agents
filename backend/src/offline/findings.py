"""What each role contributed to one offline case, in one shape for all ten.

A finding is a bounded, structured record: a verdict code, reason codes, data
gaps, and references to the exact observations it rests on (kind, source and
the instant they were known). No prose from a model, no confidence, no score
invented for the occasion. `model` says honestly whether a model took part:
offline it never does (`NOT_RUN_OFFLINE` for the model-backed steps, `NONE`
for deterministic ones); `TEST_DOUBLE` exists only for interface tests and is
never counted as validation.
"""

from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from src.offline.contract import Observation

ModelUse = Literal["NONE", "NOT_RUN_OFFLINE", "TEST_DOUBLE"]


class EvidenceRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str
    source: str
    basis: str
    known_at: AwareDatetime


class AgentFinding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    role: str
    capability: str
    verdict: str
    reason_codes: tuple[str, ...] = ()
    data_gaps: tuple[str, ...] = ()
    evidence: tuple[EvidenceRef, ...] = Field(default=(), max_length=32)
    # Whether the workflow's own order reached this role for this case. A role
    # it did not reach still states what it could and could not have assessed.
    in_workflow_path: bool
    model: ModelUse = "NONE"
    detail: dict[str, Any] = Field(default_factory=dict)


def ref(item: Observation) -> EvidenceRef:
    return EvidenceRef(kind=item.kind, source=item.source, basis=item.basis, known_at=item.known_at)
