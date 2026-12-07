"""Provider schema tracking and bounded diagnostic samples of refused frames.

LIVE02 refused 37 PumpPortal frames (`curve_not_derived_from_mint` 16,
`new_token_without_bonding_curve` 13, `foreign_pool` 8) and kept nothing but
the counts, so their causes are UNKNOWN. From now on a run keeps a *bounded*
sample of such frames and counts how the provider's messages deviate from the
fields the parser knows:

- **Schema findings** (`SchemaTracker`): unknown fields, missing required
  fields, type mismatches, unknown event types (`txType`), refused messages
  and distinct field sets per event type. Subjects are field names only when
  they are short plain identifiers; anything else is `<invalid_name>`. Each
  finding keeps at most `MAX_SUBJECTS` subjects, the rest count as `<other>`:
  the cardinality of stored labels is bounded whatever the provider sends.
  An unknown field is counted, never read as a fact.
- **Samples** (`DiagnosticSampler`): at most `MAX_SAMPLES_PER_CLASS` frames per
  refusal class and `MAX_TOTAL_SAMPLE_BYTES` per run. A sample is a
  projection, not the raw frame: at most `MAX_KEYS` top-level keys, strings cut
  to `MAX_FIELD_CHARS`, nested values replaced by their size, numbers bounded,
  keys that look like credentials redacted, and the whole sample at most
  `MAX_SAMPLE_BYTES`. Frames reach this process without headers; no request
  header or URL is ever sampled.

A diagnosis records structural facts only (is the stated curve the mint's
pump.fun curve, are mint and curve swapped, which fields were present). It
never names a cause: a foreign launch program, a new curve variant, a schema
change, incomplete provider data, an inconsistent or a manipulated claim stay
UNDETERMINED unless the evidence says more.
"""

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from src.solana.accounts import is_bonding_curve_of

MAX_SAMPLES_PER_CLASS: Final = 10
MAX_TOTAL_SAMPLE_BYTES: Final = 128 * 1024
MAX_SAMPLE_BYTES: Final = 2_048
MAX_FIELD_CHARS: Final = 128
MAX_KEYS: Final = 40
MAX_SUBJECTS: Final = 64
MAX_FIELD_SETS: Final = 32
OTHER: Final = "<other>"
INVALID_NAME: Final = "<invalid_name>"
_NAME: Final = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,39}")
_CREDENTIAL: Final = re.compile(
    r"(?i)(api[-_]?key|apikey|auth|bearer|cookie|password|passwd|secret|session|private"
    r"|(?:access|refresh|id|api|bearer|session|auth)[-_]?token|^token$|jwt|credential"
    r"|seed|mnemonic)"
)

# Refusal classes whose frames are sampled (fixed keys, never provider text).
SAMPLED_CLASSES: Final = frozenset(
    {
        "curve_not_derived_from_mint",
        "new_token_without_bonding_curve",
        "foreign_pool",
        "pool_invalid",
        "claim_without_signature_or_mint",
        "unexpected_tx_type",
        "unknown_message",
        "provider_error_message",
        "frame_not_json",
        "frame_not_object",
        "frame_too_large",
        "schema_deviation",
    }
)
UNDETERMINED_CAUSES: Final = (
    "FOREIGN_LAUNCH_PROGRAM",
    "NEW_CURVE_VARIANT",
    "SCHEMA_CHANGE",
    "INCOMPLETE_PROVIDER_DATA",
    "INCONSISTENT_CLAIM",
    "MANIPULATED_CLAIM",
)


class Finding:
    UNKNOWN_FIELD = "UNKNOWN_FIELD"
    MISSING_FIELD = "MISSING_FIELD"
    TYPE_MISMATCH = "TYPE_MISMATCH"
    UNKNOWN_EVENT_TYPE = "UNKNOWN_EVENT_TYPE"
    REFUSED_MESSAGE = "REFUSED_MESSAGE"
    FIELD_SET = "FIELD_SET"


def subject(name: object) -> str:
    """A field or event name as a stored label: plain and short, or a fixed marker."""
    return name if isinstance(name, str) and _NAME.fullmatch(name) else INVALID_NAME


# --- the PumpPortal message schema the parser knows ------------------------------------

STRING: Final = "string"
NUMBER: Final = "number"
KNOWN_FIELDS: Final = {
    "create": {
        "signature": STRING,
        "mint": STRING,
        "traderPublicKey": STRING,
        "txType": STRING,
        "initialBuy": NUMBER,
        "solAmount": NUMBER,
        "bondingCurveKey": STRING,
        "vTokensInBondingCurve": NUMBER,
        "vSolInBondingCurve": NUMBER,
        "marketCapSol": NUMBER,
        "name": STRING,
        "symbol": STRING,
        "uri": STRING,
        "pool": STRING,
    },
    "migrate": {
        "signature": STRING,
        "mint": STRING,
        "txType": STRING,
        "pool": STRING,
    },
}
REQUIRED_FIELDS: Final = {
    "create": ("signature", "mint", "bondingCurveKey"),
    "migrate": ("signature", "mint"),
}


def _kind(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, Decimal)):
        return NUMBER
    if isinstance(value, str):
        return STRING
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "other"


@dataclass(frozen=True)
class Observation:
    finding: str
    subject: str
    example_type: str | None = None


def schema_observations(message: Mapping[str, Any]) -> tuple[Observation, ...]:
    """How one decoded message deviates from the fields the parser knows."""
    tx_type = message.get("txType")
    known = KNOWN_FIELDS.get(tx_type) if isinstance(tx_type, str) else None
    if known is None:
        return (Observation(Finding.UNKNOWN_EVENT_TYPE, subject(tx_type), _kind(tx_type)),)
    found: list[Observation] = []
    names = sorted(str(key) for key in message)
    digest = hashlib.sha256("\x00".join(names).encode()).hexdigest()[:16]
    found.append(Observation(Finding.FIELD_SET, f"{tx_type}:{digest}"))
    for index, (key, value) in enumerate(message.items()):
        if index >= MAX_KEYS:  # a hostile frame with thousands of keys: count once
            found.append(Observation(Finding.UNKNOWN_FIELD, OTHER, "truncated"))
            break
        expected = known.get(key) if isinstance(key, str) else None
        if expected is None:
            found.append(Observation(Finding.UNKNOWN_FIELD, subject(key), _kind(value)))
        elif value is not None and _kind(value) != expected:
            found.append(Observation(Finding.TYPE_MISMATCH, subject(key), _kind(value)))
    for name in REQUIRED_FIELDS[str(tx_type)]:
        if message.get(name) is None:
            found.append(Observation(Finding.MISSING_FIELD, name))
    return tuple(found)


# --- counting -----------------------------------------------------------------------


@dataclass
class _Count:
    count: int
    first_seen_at: datetime
    last_seen_at: datetime
    example_type: str | None


@dataclass
class SchemaTracker:
    """Counts per (finding, subject), each finding bounded to MAX_SUBJECTS subjects."""

    counts: dict[tuple[str, str], _Count] = field(default_factory=dict)
    dirty: set[tuple[str, str]] = field(default_factory=set)
    subjects: dict[str, int] = field(default_factory=dict)  # distinct subjects per finding

    def _limit(self, finding: str) -> int:
        return MAX_FIELD_SETS if finding == Finding.FIELD_SET else MAX_SUBJECTS

    def observe(self, item: Observation, now: datetime) -> None:
        key = (item.finding, item.subject)
        if key not in self.counts and self.subjects.get(item.finding, 0) >= self._limit(
            item.finding
        ):
            key = (item.finding, OTHER)
        current = self.counts.get(key)
        if current is None:
            self.subjects[item.finding] = self.subjects.get(item.finding, 0) + 1
            self.counts[key] = _Count(1, now, now, item.example_type)
        else:
            current.count += 1
            current.last_seen_at = now
        self.dirty.add(key)

    def refused(self, event: str, now: datetime) -> None:
        self.observe(Observation(Finding.REFUSED_MESSAGE, subject(event)), now)

    def summary(self) -> dict[str, Any]:
        by_finding: dict[str, dict[str, int]] = {}
        for (finding, name), value in sorted(self.counts.items()):
            by_finding.setdefault(finding, {})[name] = value.count
        deviations = sum(
            value.count
            for (finding, _), value in self.counts.items()
            if finding in (Finding.UNKNOWN_FIELD, Finding.MISSING_FIELD, Finding.TYPE_MISMATCH)
        )
        return {
            "findings": by_finding,
            "deviations": deviations,
            "field_sets": len(by_finding.get(Finding.FIELD_SET, {})),
            "schema_deviation_observed": deviations > 0
            or bool(by_finding.get(Finding.UNKNOWN_EVENT_TYPE)),
            "bounds": {"subjects_per_finding": MAX_SUBJECTS, "field_sets": MAX_FIELD_SETS},
        }


# --- samples ------------------------------------------------------------------------


def _unprintable(char: str) -> bool:
    code = ord(char)
    return (
        code < 0x20
        or 0x7F <= code < 0xA0
        or 0xD800 <= code <= 0xDFFF
        or 0x200B <= code <= 0x200F  # zero-width and direction marks
        or 0x2028 <= code <= 0x2029  # line and paragraph separators
        or 0x2060 <= code <= 0x2064  # word joiner, invisible operators
        or code in (0x061C, 0x180E)  # Arabic letter mark, Mongolian vowel separator
        or 0x202A <= code <= 0x202E  # bidi embeddings and overrides
        or 0x2066 <= code <= 0x2069  # bidi isolates
        or code == 0xFEFF
    )


def _text(value: str) -> str:
    cleaned = "".join("?" if _unprintable(char) else char for char in value[:MAX_FIELD_CHARS])
    return cleaned + ("…" if len(value) > MAX_FIELD_CHARS else "")


def _value(value: object) -> object:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, Decimal):
        # Checked before formatting: `1e50000000` must never expand.
        if not value.is_finite() or abs(value.adjusted()) > 30 or len(value.as_tuple().digits) > 40:
            return "<number_out_of_range>"
        return format(value, "f")
    if isinstance(value, int):
        text = str(value)
        return text if len(text) <= 40 else "<number_out_of_range>"
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, list):
        return f"<array len={len(value)}>"
    if isinstance(value, dict):
        return f"<object keys={len(value)}>"
    return "<other>"


def project(frame: str | bytes) -> dict[str, Any]:
    """A bounded, flat projection of one frame (never the raw frame)."""
    raw = frame.encode() if isinstance(frame, str) else frame
    try:
        message = json.loads(raw, parse_float=Decimal, parse_int=int)
    except (ValueError, RecursionError, ArithmeticError):
        return {
            "_not_json": True,
            "_text_prefix": _text(raw[:MAX_FIELD_CHARS].decode("utf-8", "replace")),
        }
    if not isinstance(message, dict):
        return {"_not_object": _kind(message)}
    sample: dict[str, Any] = {}
    for key in sorted(message, key=str)[:MAX_KEYS]:
        name = subject(key)
        if name == INVALID_NAME:
            sample.setdefault("_invalid_keys", 0)
            sample["_invalid_keys"] += 1
            continue
        sample[name] = "<redacted>" if _CREDENTIAL.search(name) else _value(message[key])
    if len(message) > MAX_KEYS:
        sample["_keys_dropped"] = len(message) - MAX_KEYS
    while len(json.dumps(sample, default=str).encode()) > MAX_SAMPLE_BYTES and sample:
        sample.pop(sorted(sample)[-1])
        sample["_truncated"] = True
    return sample


def diagnose(event: str, sample: Mapping[str, Any]) -> dict[str, Any]:
    """Structural facts about a refused frame; causes stay UNDETERMINED."""
    facts: dict[str, Any] = {
        "event_class": event,
        "fields_present": sorted(name for name in sample if not name.startswith("_")),
        "possible_causes": list(UNDETERMINED_CAUSES),
        "cause": "UNDETERMINED",
    }
    mint, curve = sample.get("mint"), sample.get("bondingCurveKey")
    if isinstance(mint, str) and isinstance(curve, str):
        facts["curve_is_pump_curve_of_mint"] = is_bonding_curve_of(curve, mint)
        facts["mint_is_pump_curve_of_curve"] = is_bonding_curve_of(mint, curve)  # swapped?
        facts["curve_equals_mint"] = curve == mint
    if "pool" in sample:
        facts["pool"] = sample["pool"]
    if "txType" in sample:
        facts["tx_type"] = sample["txType"]
    return facts


@dataclass(frozen=True)
class Sample:
    event_class: str
    received_at: datetime
    payload_sha256: str
    frame_bytes: int
    sample: dict[str, Any]
    diagnosis: dict[str, Any]

    @property
    def size(self) -> int:
        return len(json.dumps(self.sample, default=str).encode())


@dataclass
class DiagnosticSampler:
    """Keeps a bounded number of projected samples per class and per run."""

    per_class: dict[str, int] = field(default_factory=dict)
    total_bytes: int = 0
    dropped: dict[str, int] = field(default_factory=dict)
    pending: list[Sample] = field(default_factory=list)

    def offer(self, event: str, frame: str | bytes, now: datetime) -> bool:
        if event not in SAMPLED_CLASSES:
            return False
        if self.per_class.get(event, 0) >= MAX_SAMPLES_PER_CLASS:
            self.dropped[event] = self.dropped.get(event, 0) + 1
            return False
        raw = frame.encode() if isinstance(frame, str) else frame
        sample = project(raw if event != "frame_too_large" else raw[:MAX_FIELD_CHARS])
        item = Sample(
            event_class=event,
            received_at=now,
            payload_sha256=hashlib.sha256(raw).hexdigest(),
            frame_bytes=len(raw),
            sample=sample,
            diagnosis=diagnose(event, sample),
        )
        if self.total_bytes + item.size > MAX_TOTAL_SAMPLE_BYTES:
            self.dropped[event] = self.dropped.get(event, 0) + 1
            return False
        self.per_class[event] = self.per_class.get(event, 0) + 1
        self.total_bytes += item.size
        self.pending.append(item)
        return True

    def take(self) -> list[Sample]:
        items, self.pending = self.pending, []
        return items

    def summary(self) -> dict[str, Any]:
        return {
            "kept_by_class": dict(sorted(self.per_class.items())),
            "dropped_by_class": dict(sorted(self.dropped.items())),
            "kept_bytes": self.total_bytes,
            "bounds": {
                "per_class": MAX_SAMPLES_PER_CLASS,
                "sample_bytes": MAX_SAMPLE_BYTES,
                "run_bytes": MAX_TOTAL_SAMPLE_BYTES,
                "field_chars": MAX_FIELD_CHARS,
                "keys": MAX_KEYS,
            },
        }


__all__ = [
    "INVALID_NAME",
    "KNOWN_FIELDS",
    "MAX_FIELD_CHARS",
    "MAX_KEYS",
    "MAX_SAMPLE_BYTES",
    "MAX_SAMPLES_PER_CLASS",
    "MAX_SUBJECTS",
    "MAX_TOTAL_SAMPLE_BYTES",
    "OTHER",
    "REQUIRED_FIELDS",
    "SAMPLED_CLASSES",
    "DiagnosticSampler",
    "Finding",
    "Observation",
    "Sample",
    "SchemaTracker",
    "diagnose",
    "project",
    "schema_observations",
    "subject",
]
