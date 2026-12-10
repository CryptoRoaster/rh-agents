"""The vocabulary and the rules of the wallet memory: what may be said, on what evidence.

Everything here is a pure function of its arguments: no database, no clock,
no network. The store (`store.py`) records what these rules allow; it never
decides on its own.

Principles the rules enforce:

- **Evidence first.** A role, a reputation or an incident classification
  names the evidence rows it rests on. Without evidence it is UNKNOWN.
- **Claims are not facts.** A provider's or a dataset's statement is kept as
  a claim (`PROVIDER_CLAIM`, `HISTORICAL_DATASET`) and never becomes a
  verified fact or a confirmed rug by being imported.
- **No verdict from a single symptom.** A price loss, missing real reserves,
  the Mayhem mode or a wallet connection alone is never a rug.
- **UNKNOWN is not safe.** No rule maps UNKNOWN or CLEAN_HISTORY to "may buy";
  nothing in this package grants or approves a trade.
- **Bounded inheritance.** LINKED_RISK is given only across one evidenced
  edge, from a CONFIRMED_RUG or SUSPICIOUS wallet, never through a service
  wallet, and LINKED_RISK itself is never inherited further.
- **History is append-only.** A correction is a new row that supersedes an
  older one; nothing is overwritten.
"""

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Final

RULES_VERSION: Final = "wi-v1"
CHAIN: Final = "solana"


class EvidenceType(StrEnum):
    ONCHAIN_ACCOUNT_READ = "ONCHAIN_ACCOUNT_READ"
    ONCHAIN_TRANSACTION = "ONCHAIN_TRANSACTION"
    PROVIDER_CLAIM = "PROVIDER_CLAIM"
    HISTORICAL_DATASET = "HISTORICAL_DATASET"
    DERIVED_OBSERVATION = "DERIVED_OBSERVATION"
    MANUAL_ASSESSMENT = "MANUAL_ASSESSMENT"
    UNKNOWN = "UNKNOWN"


class Finality(StrEnum):
    FINALIZED = "FINALIZED"
    CONFIRMED = "CONFIRMED"
    PROCESSED = "PROCESSED"
    NOT_APPLICABLE = "NOT_APPLICABLE"  # a claim or a derivation has no finality
    UNKNOWN = "UNKNOWN"


class Verification(StrEnum):
    VERIFIED_ONCHAIN = "VERIFIED_ONCHAIN"  # read from the chain by this system
    PROVIDER_STATED = "PROVIDER_STATED"  # a provider said so; not checked
    EXTERNAL_UNVERIFIED = "EXTERNAL_UNVERIFIED"  # a dataset or third party said so
    DERIVED = "DERIVED"  # computed here from other evidence
    MANUAL = "MANUAL"  # a person's documented assessment
    CONTRADICTED = "CONTRADICTED"  # a later status: other evidence disagrees
    RETRACTED = "RETRACTED"  # a later status: withdrawn, kept for history
    UNKNOWN = "UNKNOWN"


class EvidenceQuality(StrEnum):
    HIGH = "HIGH"  # on-chain, confirmed or finalized
    MEDIUM = "MEDIUM"  # on-chain at processed, or finality unknown
    LOW = "LOW"  # a claim: provider, dataset, derivation
    UNKNOWN = "UNKNOWN"


class WalletRole(StrEnum):
    """Roles an address was *observed* in. A role is not a judgement."""

    CURVE_CREATOR = "CURVE_CREATOR"  # the creator field of the bonding-curve account
    EVENT_CREATOR = "EVENT_CREATOR"  # the creator field of a decoded CreateEvent
    CREATE_SIGNER_CLAIMED = "CREATE_SIGNER_CLAIMED"  # provider: who sent the create tx
    TRADER = "TRADER"  # the user of a decoded TradeEvent
    MINT_AUTHORITY = "MINT_AUTHORITY"
    FREEZE_AUTHORITY = "FREEZE_AUTHORITY"
    FUNDER = "FUNDER"  # source of an evidenced funding edge
    FUNDED = "FUNDED"  # target of an evidenced funding edge
    INCIDENT_PARTICIPANT = "INCIDENT_PARTICIPANT"


class CreatorStatus(StrEnum):
    """How well a launch's creator is established."""

    VERIFIED_ONCHAIN_ACCOUNT = "VERIFIED_ONCHAIN_ACCOUNT"  # curve account read
    VERIFIED_ONCHAIN_EVENT = "VERIFIED_ONCHAIN_EVENT"  # decoded CreateEvent
    CREATOR_FIELD_IS_PDA = "CREATOR_FIELD_IS_PDA"  # on-chain creator cannot sign
    PROVIDER_CLAIM_ONLY = "PROVIDER_CLAIM_ONLY"
    CONFLICTING = "CONFLICTING"  # on-chain reads disagree with each other
    UNKNOWN = "UNKNOWN"


class RiskLevel(StrEnum):
    UNKNOWN = "UNKNOWN"
    CLEAN_HISTORY = "CLEAN_HISTORY"  # nothing found in the stated scope; not "safe"
    WATCHLIST = "WATCHLIST"
    SUSPICIOUS = "SUSPICIOUS"
    LINKED_RISK = "LINKED_RISK"
    CONFIRMED_RUG = "CONFIRMED_RUG"


class AssessmentKind(StrEnum):
    ASSESSMENT = "ASSESSMENT"
    CORRECTION = "CORRECTION"  # supersedes an earlier row with a new level
    RETRACTION = "RETRACTION"  # withdraws an earlier row: the wallet is UNKNOWN again


class ServiceKind(StrEnum):
    """Service roles are a separate attribute, never a risk level."""

    EXCHANGE = "EXCHANGE"
    BRIDGE = "BRIDGE"
    ROUTER = "ROUTER"
    PROGRAM = "PROGRAM"
    CUSTODY = "CUSTODY"
    PAYMENT_SERVICE = "PAYMENT_SERVICE"
    LAUNCHPAD = "LAUNCHPAD"
    MARKET_MAKER = "MARKET_MAKER"
    AGGREGATOR = "AGGREGATOR"
    OTHER_SERVICE = "OTHER_SERVICE"
    UNKNOWN = "UNKNOWN"  # evidently a service; which kind is not known


class IncidentType(StrEnum):
    LIQUIDITY_REMOVAL_SUSPECTED = "LIQUIDITY_REMOVAL_SUSPECTED"
    CREATOR_DUMP_SUSPECTED = "CREATOR_DUMP_SUSPECTED"
    MINT_EXTENSION_SUSPECTED = "MINT_EXTENSION_SUSPECTED"
    TRADING_BLOCK_SUSPECTED = "TRADING_BLOCK_SUSPECTED"
    COORDINATED_SELLOFF_SUSPECTED = "COORDINATED_SELLOFF_SUSPECTED"
    OTHER_DOCUMENTED = "OTHER_DOCUMENTED"
    UNKNOWN = "UNKNOWN"


class IncidentStatus(StrEnum):
    REPORTED_EXTERNAL = "REPORTED_EXTERNAL"  # a dataset/third party says so
    UNDER_REVIEW = "UNDER_REVIEW"
    SUSPECTED = "SUSPECTED"  # on-chain evidence supports suspicion
    CONFIRMED_RUG = "CONFIRMED_RUG"  # documented, rule-backed, on-chain evidence
    REJECTED = "REJECTED"  # reviewed: not a rug
    UNKNOWN = "UNKNOWN"


class Relation(StrEnum):
    SOL_TRANSFER = "SOL_TRANSFER"
    TOKEN_TRANSFER = "TOKEN_TRANSFER"
    FUNDING_PROVEN = "FUNDING_PROVEN"  # first funding of a then-empty wallet, evidenced
    FEE_PAYER = "FEE_PAYER"
    CREATOR = "CREATOR"
    COMMON_CONTROL_SUSPECTED = "COMMON_CONTROL_SUSPECTED"
    UNKNOWN = "UNKNOWN"


# Relations that move value: the only ones a funding query follows.
FUNDING_RELATIONS: Final = frozenset(
    {Relation.SOL_TRANSFER, Relation.TOKEN_TRANSFER, Relation.FUNDING_PROVEN}
)
ONCHAIN_TYPES: Final = frozenset(
    {EvidenceType.ONCHAIN_ACCOUNT_READ, EvidenceType.ONCHAIN_TRANSACTION}
)
STRONG_FINALITY: Final = frozenset({Finality.CONFIRMED, Finality.FINALIZED})

# Symptoms that never make a rug on their own (they may *accompany* evidence).
NON_RUG_SYMPTOMS: Final = frozenset(
    {
        "PRICE_LOSS",
        "NO_REAL_RESERVES",
        "CURVE_CLOSED",
        "MAYHEM_MODE",
        "WALLET_CONNECTION",
        "REPEAT_CREATOR",
        "EXTERNAL_LABEL",
        "PROVIDER_LABEL",
    }
)


def finality_of(commitment: str | None) -> Finality:
    text = (commitment or "").strip().upper()
    return Finality(text) if text in {"FINALIZED", "CONFIRMED", "PROCESSED"} else Finality.UNKNOWN


def evidence_quality(kind: EvidenceType, finality: Finality) -> EvidenceQuality:
    if kind in ONCHAIN_TYPES:
        return EvidenceQuality.HIGH if finality in STRONG_FINALITY else EvidenceQuality.MEDIUM
    if kind is EvidenceType.UNKNOWN:
        return EvidenceQuality.UNKNOWN
    return EvidenceQuality.LOW


def verification_of(kind: EvidenceType) -> Verification:
    return {
        EvidenceType.ONCHAIN_ACCOUNT_READ: Verification.VERIFIED_ONCHAIN,
        EvidenceType.ONCHAIN_TRANSACTION: Verification.VERIFIED_ONCHAIN,
        EvidenceType.PROVIDER_CLAIM: Verification.PROVIDER_STATED,
        EvidenceType.HISTORICAL_DATASET: Verification.EXTERNAL_UNVERIFIED,
        EvidenceType.DERIVED_OBSERVATION: Verification.DERIVED,
        EvidenceType.MANUAL_ASSESSMENT: Verification.MANUAL,
    }.get(kind, Verification.UNKNOWN)


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def digest(*parts: Any) -> str:
    return hashlib.sha256(canonical_json(list(parts)).encode()).hexdigest()


# --- creator -------------------------------------------------------------------


@dataclass(frozen=True)
class CreatorObservation:
    address: str
    role: WalletRole
    evidence_type: EvidenceType
    signing_key: bool  # on the ed25519 curve (see address.py)


def creator_status(observations: Sequence[CreatorObservation]) -> tuple[CreatorStatus, str | None]:
    """The launch's creator as far as on-chain evidence establishes it.

    A provider's statement alone never verifies a creator. On-chain values
    that disagree with each other are CONFLICTING (all are kept). An on-chain
    creator field that is a PDA is recorded as such: the field is real, but
    no wallet signed as that address.
    """
    onchain = [item for item in observations if item.evidence_type in ONCHAIN_TYPES]
    if onchain:
        addresses = {item.address for item in onchain}
        if len(addresses) > 1:
            return CreatorStatus.CONFLICTING, None
        first = onchain[0]
        if not first.signing_key:
            return CreatorStatus.CREATOR_FIELD_IS_PDA, first.address
        if any(item.role is WalletRole.CURVE_CREATOR for item in onchain):
            return CreatorStatus.VERIFIED_ONCHAIN_ACCOUNT, first.address
        return CreatorStatus.VERIFIED_ONCHAIN_EVENT, first.address
    claims = [item for item in observations if item.evidence_type is EvidenceType.PROVIDER_CLAIM]
    if claims:
        return CreatorStatus.PROVIDER_CLAIM_ONLY, None
    return CreatorStatus.UNKNOWN, None


# --- incidents -----------------------------------------------------------------


@dataclass(frozen=True)
class EvidenceRef:
    """What a classification rule needs to know about one evidence row."""

    evidence_id: str
    evidence_type: EvidenceType
    finality: Finality
    verification: Verification
    known_at: datetime


class ClassificationRefused(ValueError):
    """The requested classification is not supported by the evidence given."""


WITHDRAWN: Final = frozenset({Verification.CONTRADICTED, Verification.RETRACTED})


def live_evidence(evidence: Sequence[EvidenceRef]) -> list[EvidenceRef]:
    """Evidence that still stands: contradicted or retracted rows carry nothing."""
    return [item for item in evidence if item.verification not in WITHDRAWN]


def check_incident_status(
    status: IncidentStatus,
    *,
    evidence: Sequence[EvidenceRef],
    symptoms: Iterable[str] = (),
    rationale: str | None,
    rule: str | None,
) -> None:
    """Refuse a classification the evidence does not carry.

    - REPORTED_EXTERNAL / UNDER_REVIEW / UNKNOWN: any evidence (or none).
    - SUSPECTED: at least one on-chain evidence row, not only symptoms.
    - CONFIRMED_RUG: a documented rationale and named rule, and at least one
      on-chain *transaction* at CONFIRMED or FINALIZED that is not
      contradicted or retracted. Datasets, providers and symptoms never
      suffice, however many there are.
    - REJECTED: a rationale.
    """
    live = live_evidence(evidence)
    onchain = [item for item in live if item.evidence_type in ONCHAIN_TYPES]
    if status is IncidentStatus.SUSPECTED and not onchain:
        names = sorted(set(symptoms) & NON_RUG_SYMPTOMS)
        raise ClassificationRefused(
            "SUSPECTED needs on-chain evidence; "
            + (f"symptoms alone ({', '.join(names)}) are not" if names else "none was given")
        )
    if status is IncidentStatus.CONFIRMED_RUG:
        if not rationale or not rationale.strip():
            raise ClassificationRefused("CONFIRMED_RUG needs a documented rationale")
        if not rule or not rule.strip():
            raise ClassificationRefused("CONFIRMED_RUG needs a named classification rule")
        strong = [
            item
            for item in onchain
            if item.evidence_type is EvidenceType.ONCHAIN_TRANSACTION
            and item.finality in STRONG_FINALITY
        ]
        if not strong:
            raise ClassificationRefused(
                "CONFIRMED_RUG needs an on-chain transaction at CONFIRMED or FINALIZED; "
                "datasets, provider labels and price or reserve symptoms do not suffice"
            )
    if status is IncidentStatus.REJECTED and (not rationale or not rationale.strip()):
        raise ClassificationRefused("REJECTED needs a rationale")


# --- reputation ----------------------------------------------------------------


@dataclass(frozen=True)
class ReputationInput:
    level: RiskLevel
    rationale: str
    confidence: Decimal
    evidence: Sequence[EvidenceRef]
    scope: Mapping[str, Any]
    confirmed_incident_ids: Sequence[str] = ()
    # For LINKED_RISK: the evidenced edge and the risk level of its other end.
    linked_from_level: RiskLevel | None = None
    linked_via_service: bool = False
    linked_hops: int | None = None
    linked_edge_evidence: EvidenceRef | None = None


def check_reputation(item: ReputationInput) -> None:
    if not item.rationale.strip():
        raise ClassificationRefused("A reputation needs a rationale")
    if not Decimal(0) <= item.confidence <= Decimal(1):
        raise ClassificationRefused("Confidence is a value between 0 and 1")
    if item.level is RiskLevel.UNKNOWN:
        return
    live = live_evidence(item.evidence)
    if not live:
        raise ClassificationRefused(
            f"{item.level} needs evidence references that are not contradicted or retracted"
        )
    if item.level is RiskLevel.CLEAN_HISTORY:
        missing = {"period_start", "period_end", "sources"} - set(item.scope)
        if missing:
            raise ClassificationRefused(
                "CLEAN_HISTORY needs its analysed scope (" + ", ".join(sorted(missing)) + ")"
            )
    if item.level is RiskLevel.SUSPICIOUS and not any(
        ref.evidence_type in ONCHAIN_TYPES for ref in live
    ):
        raise ClassificationRefused("SUSPICIOUS needs on-chain evidence, not only claims")
    if item.level is RiskLevel.CONFIRMED_RUG and not item.confirmed_incident_ids:
        raise ClassificationRefused("CONFIRMED_RUG needs a CONFIRMED_RUG incident it took part in")
    if item.level is RiskLevel.LINKED_RISK:
        if item.linked_via_service:
            raise ClassificationRefused("A service wallet does not pass risk on")
        edge_evidence = item.linked_edge_evidence
        if edge_evidence is None or not live_evidence([edge_evidence]):
            raise ClassificationRefused(
                "The edge's own evidence is missing, contradicted or retracted"
            )
        if item.linked_hops != 1:
            raise ClassificationRefused("LINKED_RISK is given across exactly one evidenced edge")
        if item.linked_from_level not in {RiskLevel.CONFIRMED_RUG, RiskLevel.SUSPICIOUS}:
            raise ClassificationRefused(
                "LINKED_RISK comes only from a CONFIRMED_RUG or SUSPICIOUS wallet, "
                "never from LINKED_RISK (no chain of inheritance)"
            )


__all__ = [
    "CHAIN",
    "FUNDING_RELATIONS",
    "NON_RUG_SYMPTOMS",
    "ONCHAIN_TYPES",
    "RULES_VERSION",
    "STRONG_FINALITY",
    "AssessmentKind",
    "ClassificationRefused",
    "WITHDRAWN",
    "live_evidence",
    "CreatorObservation",
    "CreatorStatus",
    "EvidenceQuality",
    "EvidenceRef",
    "EvidenceType",
    "Finality",
    "IncidentStatus",
    "IncidentType",
    "Relation",
    "ReputationInput",
    "RiskLevel",
    "ServiceKind",
    "Verification",
    "WalletRole",
    "canonical_json",
    "check_incident_status",
    "check_reputation",
    "creator_status",
    "digest",
    "evidence_quality",
    "finality_of",
    "verification_of",
]
