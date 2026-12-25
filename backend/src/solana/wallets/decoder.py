"""Decode an already-fetched `getTransaction` (encoding `json`) into value movements.

No RPC: the input is a node's answer, fetched elsewhere under the shared
budget (or a fixture). The envelope is validated by
`src.solana.transactions.from_get_transaction` (bounded keys, instructions,
inner instructions, v0 lookup-table addresses), then walked with every
instruction's position: outer index, inner index (CPI) and stack height.

Decoded (exact program layouts, nothing inferred):

- System Program `Transfer` (2), `TransferWithSeed` (11): SOL moved.
- System Program `CreateAccount` (0), `CreateAccountWithSeed` (3): SOL moved
  into a new account; owned by the System Program it is a transfer, owned by
  another program it is an ACCOUNT_CREATION (rent for a program account), not
  wallet funding.
- System Program `Assign` (1), `AllocateWithSeed` (9), `AssignWithSeed` (10):
  the account is handed to a program in this transaction (an
  ACCOUNT_CREATION without value); no wallet edge starts or ends there.
- SPL Token and Token-2022 `Transfer` (3) and `TransferChecked` (12): tokens
  moved between **token accounts**. The owners come only from the
  transaction's own `pre/postTokenBalances` (`TOKEN_BALANCE_META`); a token
  account without one stays unresolved — never taken for its owner's wallet.

Reported, never decoded: Token-2022 `TransferCheckedWithFee`, System
`WithdrawNonceAccount`, and any other program (swaps, launchpads …): their
value movements are listed as UNSUPPORTED so a reader knows they exist.

Categories kept apart (never merged into "funding"):

- a VALUE_TRANSFER (SOL or token, as decoded),
- FUNDING_OF_EMPTY_ACCOUNT: SOL into an account whose pre-balance was 0 —
  the transaction itself proves it was empty then (not that it was the
  wallet's first funding ever: that needs the complete history),
- FEE_PAYER: who paid the fee for whose signature (no value between them),
- TOKEN_ACCOUNT_OWNER: a token account's owner as the transaction states it.

Common control is never decoded: it is not in any transaction.

A failed transaction (`meta.err`) moved nothing: its transfers were reverted;
it is kept as failed with no movements.
"""

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final

from src.solana.address import Base58Error, b58decode, b58encode
from src.solana.programs import SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM
from src.solana.transactions import PayloadError, from_get_transaction
from src.solana.wallets.address import AddressKind, address_kind

DECODER_VERSION: Final = "wd2"
SYSTEM_PROGRAM: Final = "11111111111111111111111111111111"
TOKEN_PROGRAMS: Final = {SPL_TOKEN_PROGRAM: "SPL_TOKEN", TOKEN_2022_PROGRAM: "TOKEN_2022"}
MAX_TRANSFERS: Final = 256  # per transaction; more is reported, not kept


class DecodeError(ValueError):
    """The answer is not a well-formed transaction: nothing is taken from it."""


class Movement(StrEnum):
    SOL_TRANSFER = "SOL_TRANSFER"
    ACCOUNT_CREATION = "ACCOUNT_CREATION"
    TOKEN_TRANSFER = "TOKEN_TRANSFER"


class OwnerBasis(StrEnum):
    SYSTEM_ACCOUNT = "SYSTEM_ACCOUNT"  # a SOL transfer's own account
    TOKEN_BALANCE_META = "TOKEN_BALANCE_META"  # pre/postTokenBalances of this tx
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class Transfer:
    movement: Movement
    program: str  # SYSTEM, SPL_TOKEN, TOKEN_2022
    source: str | None  # the wallet (owner) the value left; None: unresolved
    target: str | None  # the wallet (owner) it reached; None: unresolved
    source_account: str
    target_account: str
    amount_raw: int
    asset: str | None  # None = SOL; else the mint (from the transaction's own meta)
    outer_index: int
    inner_index: int | None  # None: an outer instruction; else its CPI position
    stack_height: int | None
    source_basis: OwnerBasis
    target_basis: OwnerBasis
    target_was_empty: bool | None  # SOL only: pre-balance 0 in this transaction


@dataclass(frozen=True)
class DecodedTransaction:
    signature: str
    slot: int
    block_time: datetime | None
    success: bool
    finality: str
    version: str  # "legacy", "0" or "1" (only when asked for, see MAX_DECODABLE_VERSION)
    fee_payer: str
    signers: tuple[str, ...]
    fee: int | None
    transfers: tuple[Transfer, ...]
    fee_payer_for: tuple[str, ...]  # other signers whose fee the payer paid
    token_owners: tuple[tuple[str, str, str], ...]  # (token account, mint, owner)
    unsupported: tuple[str, ...]
    account_count: int
    lookup_table_addresses: int
    transfers_dropped: int = 0
    decoder_version: str = DECODER_VERSION
    notes: tuple[str, ...] = field(default_factory=tuple)

    def document(self) -> dict[str, Any]:
        value = asdict(self)
        value["block_time"] = None if self.block_time is None else self.block_time.isoformat()
        return value

    @classmethod
    def from_document(cls, value: Mapping[str, Any]) -> "DecodedTransaction":
        """The cached form back; refused if written by another decoder version."""
        if value.get("decoder_version") != DECODER_VERSION:
            raise DecodeError("cached by another decoder version")
        when = value.get("block_time")
        return cls(
            signature=value["signature"],
            slot=int(value["slot"]),
            block_time=None if when is None else datetime.fromisoformat(when),
            success=bool(value["success"]),
            finality=value["finality"],
            version=value["version"],
            fee_payer=value["fee_payer"],
            signers=tuple(value["signers"]),
            fee=value.get("fee"),
            transfers=tuple(
                Transfer(
                    **{
                        **item,
                        "movement": Movement(item["movement"]),
                        "source_basis": OwnerBasis(item["source_basis"]),
                        "target_basis": OwnerBasis(item["target_basis"]),
                    }
                )
                for item in value["transfers"]
            ),
            fee_payer_for=tuple(value["fee_payer_for"]),
            token_owners=tuple((str(a), str(b), str(c)) for a, b, c in value["token_owners"]),
            unsupported=tuple(value["unsupported"]),
            account_count=int(value["account_count"]),
            lookup_table_addresses=int(value["lookup_table_addresses"]),
            transfers_dropped=int(value.get("transfers_dropped", 0)),
            notes=tuple(value.get("notes", ())),
        )


def _u64(data: bytes, offset: int) -> int:
    if len(data) < offset + 8:
        raise DecodeError("instruction data too short for its amount")
    return int.from_bytes(data[offset : offset + 8], "little")


def _int(value: object, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise DecodeError(f"{name} must be a non-negative integer")
    return value


def _balances(meta: Mapping[str, Any], name: str, size: int) -> list[int] | None:
    values = meta.get(name)
    if values is None:
        return None
    if not isinstance(values, list) or len(values) != size:
        raise DecodeError(f"{name} must list one balance per account")
    return [_int(item, name) for item in values]


def _token_accounts(meta: Mapping[str, Any], keys: Sequence[str]) -> dict[str, tuple[str, str]]:
    """token account -> (mint, owner), from the transaction's own token balances.

    An account whose owner or mint changes within the transaction (an
    authority change, say) is left out: its transfers stay unresolved
    instead of being attributed to either owner."""
    found: dict[str, tuple[str, str]] = {}
    changed: set[str] = set()
    for name in ("preTokenBalances", "postTokenBalances"):
        entries = meta.get(name) or []
        if not isinstance(entries, list) or len(entries) > len(keys):
            raise DecodeError(f"{name} must be a bounded list")
        for entry in entries:
            if not isinstance(entry, Mapping):
                raise DecodeError(f"{name} entries must be objects")
            index = _int(entry.get("accountIndex"), "accountIndex")
            if index >= len(keys):
                raise DecodeError("token balance outside the account keys")
            mint, owner = entry.get("mint"), entry.get("owner")
            if not isinstance(mint, str) or not isinstance(owner, str):
                continue  # an owner the node did not state stays unknown
            previous = found.get(keys[index])
            if previous is not None and previous != (mint, owner):
                changed.add(keys[index])
            found[keys[index]] = (mint, owner)
    return {account: value for account, value in found.items() if account not in changed}


def _positions(
    message: Mapping[str, Any], meta: Mapping[str, Any]
) -> list[tuple[int, int | None, int | None, Mapping[str, Any]]]:
    outer = message.get("instructions") or []
    groups = {
        int(group["index"]): group["instructions"] for group in meta.get("innerInstructions") or []
    }
    ordered: list[tuple[int, int | None, int | None, Mapping[str, Any]]] = []
    for position, raw in enumerate(outer):
        ordered.append((position, None, 1, raw))
        for inner, item in enumerate(groups.get(position, [])):
            height = item.get("stackHeight")
            ordered.append((position, inner, height if isinstance(height, int) else None, item))
    return ordered


def _wallet_like(address: str) -> bool:
    """Only an on-curve address that is no known program or mint can be a signing
    wallet; a PDA (off-curve) is a program's account."""
    return address_kind(address) is AddressKind.SIGNING_KEY


# Transaction version 1 (SIMD-0385) is read only when the caller asked the
# provider for it (`max_version=1`, the trade history enrichment since
# RH-WALLET-INTELLIGENCE-OPTIMIZATION-01) and only in the shape verified by
# RH_SOLANA_VERSION_PROBE_01 (tests/solana/fixtures/transaction_version_probe_01.json):
# a version-1 message keeps `accountKeys`, `header` and `instructions`, has no
# `addressTableLookups` (version 1 has no lookup tables) and its
# `meta.loadedAddresses` are empty. Its `transactionConfig` (compute budget
# settings that replace the compute budget instructions) moves no value; the
# fee it sets is in `meta.fee` as for every version. Any other version, or a
# version-1 answer of another shape, is refused.
MAX_DECODABLE_VERSION: Final = 1


def _version_one_shape(message: Mapping[str, Any], meta: Mapping[str, Any]) -> bool:
    if message.get("addressTableLookups"):
        return False
    loaded = meta.get("loadedAddresses")
    if loaded is not None and (
        not isinstance(loaded, Mapping) or loaded.get("writable") or loaded.get("readonly")
    ):
        return False
    return (
        isinstance(message.get("accountKeys"), list)
        and isinstance(message.get("header"), Mapping)
        and isinstance(message.get("instructions"), list)
    )


def decode(
    result: Mapping[str, Any],
    *,
    finality: str,
    received_at: datetime,
    is_fixture: bool,
    max_version: int = 0,
) -> DecodedTransaction:
    if isinstance(max_version, bool) or max_version not in (0, MAX_DECODABLE_VERSION):
        raise ValueError("max_version is 0 or 1")
    try:
        envelope = from_get_transaction(result, received_at=received_at, is_fixture=is_fixture)
    except PayloadError as error:
        raise DecodeError(str(error)) from error
    meta, transaction = result["meta"], result["transaction"]
    message = transaction["message"]
    loaded = meta.get("loadedAddresses") or {"writable": [], "readonly": []}
    keys = [
        *message["accountKeys"],
        *(loaded.get("writable") or []),
        *(loaded.get("readonly") or []),
    ]
    header = message.get("header") or {}
    required = _int(header.get("numRequiredSignatures", 1), "numRequiredSignatures")
    if not 1 <= required <= len(message["accountKeys"]):
        raise DecodeError("signer count outside the static account keys")
    signers = tuple(keys[:required])
    version = result.get("version", "legacy")
    # "legacy" or the integer 0 always; the integer 1 only when asked for and
    # in its verified shape. Any other value (a newer version, 0.0, "0", a
    # bool) is refused, never read as if it were an older one.
    if version == 1 and type(version) is int and max_version >= 1:
        if not _version_one_shape(message, meta):
            raise DecodeError("version 1 answer of an unverified shape")
    elif not (version == "legacy" or (type(version) is int and version == 0)):
        raise DecodeError("unsupported transaction version")
    pre = _balances(meta, "preBalances", len(keys))
    tokens = _token_accounts(meta, keys)
    fee = meta.get("fee")
    success = not envelope.failed

    transfers: list[Transfer] = []
    unsupported: list[str] = []
    dropped = 0
    if success:
        for outer_index, inner_index, height, raw in _positions(message, meta):
            program = keys[raw["programIdIndex"]]
            accounts = [keys[item] for item in raw.get("accounts") or []]
            try:
                data = b58decode(raw.get("data") or "", max_text=4096) if raw.get("data") else b""
            except Base58Error as error:
                raise DecodeError("instruction data is not base58") from error
            found = _decode_one(program, accounts, data, tokens, pre, keys, unsupported)
            if found is None:
                continue
            if len(transfers) >= MAX_TRANSFERS:
                dropped += 1
                continue
            transfers.append(
                Transfer(
                    **found,
                    outer_index=outer_index,
                    inner_index=inner_index,
                    stack_height=height,
                )
            )
    fee_payer = signers[0]
    return DecodedTransaction(
        signature=envelope.signature,
        slot=envelope.slot,
        block_time=envelope.block_time,
        success=success,
        finality=finality,
        version="legacy" if version == "legacy" else str(version),
        fee_payer=fee_payer,
        signers=signers,
        fee=fee if isinstance(fee, int) and not isinstance(fee, bool) else None,
        transfers=tuple(transfers),
        fee_payer_for=tuple(item for item in signers[1:] if item != fee_payer),
        token_owners=tuple(
            sorted((account, mint, owner) for account, (mint, owner) in tokens.items())
        ),
        unsupported=tuple(sorted(set(unsupported))),
        account_count=len(keys),
        lookup_table_addresses=len(keys) - len(message["accountKeys"]),
        transfers_dropped=dropped,
        notes=() if success else ("FAILED_TRANSACTION_MOVED_NOTHING",),
    )


def _decode_one(
    program: str,
    accounts: Sequence[str],
    data: bytes,
    tokens: Mapping[str, tuple[str, str]],
    pre: Sequence[int] | None,
    keys: Sequence[str],
    unsupported: list[str],
) -> dict[str, Any] | None:
    if program == SYSTEM_PROGRAM:
        return _system(accounts, data, pre, keys, unsupported)
    if program in TOKEN_PROGRAMS:
        return _token(TOKEN_PROGRAMS[program], accounts, data, tokens, unsupported)
    return None


def _system(
    accounts: Sequence[str],
    data: bytes,
    pre: Sequence[int] | None,
    keys: Sequence[str],
    unsupported: list[str],
) -> dict[str, Any] | None:
    if len(data) < 4:
        return None
    tag = int.from_bytes(data[:4], "little")
    if tag == 2 and len(accounts) >= 2:  # Transfer { lamports }
        source, target, amount, owner = accounts[0], accounts[1], _u64(data, 4), SYSTEM_PROGRAM
    elif tag == 11 and len(accounts) >= 3:  # TransferWithSeed { lamports, seed, owner }
        source, target, amount, owner = accounts[0], accounts[2], _u64(data, 4), SYSTEM_PROGRAM
    elif tag == 0 and len(accounts) >= 2 and len(data) >= 52:  # CreateAccount
        source, target, amount = accounts[0], accounts[1], _u64(data, 4)
        owner = b58encode(data[20:52])
    elif tag == 3 and len(accounts) >= 2:  # CreateAccountWithSeed { base, seed, lamports, … }
        if len(data) < 44:
            raise DecodeError("CreateAccountWithSeed data too short")
        seed_length = _u64(data, 36)
        offset = 44 + seed_length
        if seed_length > 32 or len(data) < offset + 48:
            raise DecodeError("CreateAccountWithSeed seed outside its bounds")
        source, target, amount = accounts[0], accounts[1], _u64(data, offset)
        owner = b58encode(data[offset + 16 : offset + 48])
    elif tag == 5:  # WithdrawNonceAccount: value moves, not decoded here
        unsupported.append("SYSTEM_WITHDRAW_NONCE")
        return None
    elif tag in (1, 9, 10) and accounts:  # Assign, AllocateWithSeed, AssignWithSeed
        # The account is handed to a program in this transaction. Only a plain
        # Assign states its owner where it can be read without the seed; the
        # seeded forms are taken as handed to a program (the safe side: no
        # wallet edge ends there).
        assigned = b58encode(data[4:36]) if tag == 1 and len(data) >= 36 else None
        if assigned == SYSTEM_PROGRAM:
            return None
        return {
            "movement": Movement.ACCOUNT_CREATION,
            "program": "SYSTEM",
            "source": None,
            "target": None,
            "source_account": accounts[0],
            "target_account": accounts[0],
            "amount_raw": 0,
            "asset": None,
            "source_basis": OwnerBasis.UNKNOWN,
            "target_basis": OwnerBasis.UNKNOWN,
            "target_was_empty": None,
        }
    else:
        return None
    if amount == 0:
        return None
    creation = tag in (0, 3) and owner != SYSTEM_PROGRAM
    empty = None
    if pre is not None and target in keys:
        empty = pre[keys.index(target)] == 0
    return {
        "movement": Movement.ACCOUNT_CREATION if creation else Movement.SOL_TRANSFER,
        "program": "SYSTEM",
        "source": source,
        "target": None if creation else target,
        "source_account": source,
        "target_account": target,
        "amount_raw": amount,
        "asset": None,
        "source_basis": OwnerBasis.SYSTEM_ACCOUNT,
        "target_basis": OwnerBasis.UNKNOWN if creation else OwnerBasis.SYSTEM_ACCOUNT,
        "target_was_empty": None if creation else empty,
    }


def _token(
    program: str,
    accounts: Sequence[str],
    data: bytes,
    tokens: Mapping[str, tuple[str, str]],
    unsupported: list[str],
) -> dict[str, Any] | None:
    if not data:
        return None
    tag = data[0]
    if tag == 3 and len(accounts) >= 3:  # Transfer { amount }: source, destination, authority
        source_account, target_account, amount, mint = accounts[0], accounts[1], _u64(data, 1), None
    elif tag == 12 and len(accounts) >= 4:  # TransferChecked: source, mint, destination, authority
        source_account, target_account = accounts[0], accounts[2]
        amount, mint = _u64(data, 1), accounts[1]
    elif program == "TOKEN_2022" and tag == 26:  # TransferFee extension
        unsupported.append("TOKEN_2022_TRANSFER_FEE_EXTENSION")
        return None
    else:
        return None
    if amount == 0:
        return None
    source = tokens.get(source_account)
    target = tokens.get(target_account)
    stated = {item[0] for item in (source, target) if item is not None}
    if mint is not None:
        stated.add(mint)
    if len(stated) > 1:
        raise DecodeError("a token transfer between accounts of different mints")
    return {
        "movement": Movement.TOKEN_TRANSFER,
        "program": program,
        "source": None if source is None else source[1],
        "target": None if target is None else target[1],
        "source_account": source_account,
        "target_account": target_account,
        "amount_raw": amount,
        "asset": next(iter(stated), None),
        "source_basis": OwnerBasis.UNKNOWN if source is None else OwnerBasis.TOKEN_BALANCE_META,
        "target_basis": OwnerBasis.UNKNOWN if target is None else OwnerBasis.TOKEN_BALANCE_META,
        "target_was_empty": None,
    }


@dataclass(frozen=True)
class WalletEdge:
    """A relation between two wallet-like addresses that this transaction proves."""

    relation: str  # SOL_TRANSFER, FUNDING_PROVEN, TOKEN_TRANSFER, FEE_PAYER
    source: str
    target: str
    amount_raw: int | None
    asset: str | None
    outer_index: int | None
    inner_index: int | None


STRONG: Final = frozenset({"CONFIRMED", "FINALIZED"})


def wallet_edges(decoded: DecodedTransaction) -> tuple[list[WalletEdge], list[str]]:
    """The edges a successful, confirmed transaction proves, and why others were left out."""
    if not decoded.success:
        return [], ["FAILED_TRANSACTION"]
    if decoded.finality not in STRONG:
        return [], ["FINALITY_TOO_WEAK"]
    found: list[WalletEdge] = []
    skipped: list[str] = []
    # Accounts this transaction created for another program (a token account
    # from a fresh keypair, say) are that program's accounts, not wallets,
    # even when on-curve: no value edge ends or starts there.
    program_accounts = {
        item.target_account
        for item in decoded.transfers
        if item.movement is Movement.ACCOUNT_CREATION
    }
    # The first SOL inflow into each empty account, decided in instruction
    # order before any is left out: a later inflow never becomes the funding
    # because the first one came from a program account.
    first_inflow: dict[str, int] = {}
    for position, item in enumerate(decoded.transfers):
        if item.movement is Movement.SOL_TRANSFER and item.target_was_empty:
            first_inflow.setdefault(item.target_account, position)
    for position, item in enumerate(decoded.transfers):
        if item.movement is Movement.ACCOUNT_CREATION:
            skipped.append("PROGRAM_ACCOUNT_CREATION")
            continue
        if item.source_account in program_accounts or item.target_account in program_accounts:
            skipped.append("PROGRAM_ACCOUNT_CREATED_HERE")
            continue
        if item.source is None or item.target is None:
            skipped.append("TOKEN_ACCOUNT_OWNER_UNKNOWN")
            continue
        if item.source == item.target:
            skipped.append("SAME_OWNER")
            continue
        if not (_wallet_like(item.source) and _wallet_like(item.target)):
            skipped.append("NOT_A_WALLET_ADDRESS")  # a PDA end: a program's account
            continue
        relation = item.movement.value
        # Only the first inflow into an account that held nothing is its
        # funding; later inflows in the same transaction are plain transfers.
        if (
            item.movement is Movement.SOL_TRANSFER
            and item.target_was_empty
            and first_inflow.get(item.target_account) == position
        ):
            relation = "FUNDING_PROVEN"
        found.append(
            WalletEdge(
                relation=relation,
                source=item.source,
                target=item.target,
                amount_raw=item.amount_raw,
                asset=item.asset,
                outer_index=item.outer_index,
                inner_index=item.inner_index,
            )
        )
    for signer in decoded.fee_payer_for:
        found.append(
            WalletEdge(
                relation="FEE_PAYER",
                source=decoded.fee_payer,
                target=signer,
                amount_raw=None,
                asset=None,
                outer_index=None,
                inner_index=None,
            )
        )
    return found, sorted(set(skipped))


__all__ = [
    "DECODER_VERSION",
    "STRONG",
    "SYSTEM_PROGRAM",
    "DecodeError",
    "DecodedTransaction",
    "Movement",
    "OwnerBasis",
    "Transfer",
    "WalletEdge",
    "decode",
    "wallet_edges",
]
