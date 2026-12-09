"""The launch programs this stage reads, with the provenance of every fact used.

Program ids and event layouts were taken from each project's official IDL,
read on 2026-12-06 and pinned below by repository commit and file digest. The
layouts in `src.solana.layouts` are checked against an excerpt of exactly these
files (`tests/solana/idl/excerpt.json`), and every event discriminator equals
Anchor's `sha256("event:<Name>")[:8]` as well as the IDL's own value.

Only mainnet-beta is supported. Raydium documents a different LaunchLab id on
devnet, so a network is never assumed to share program ids with another.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Literal

Network = Literal["mainnet-beta"]
CHAIN: Final = "solana"
NETWORK: Final[Network] = "mainnet-beta"


class LaunchSource(StrEnum):
    PUMP_FUN = "PUMP_FUN"
    RAYDIUM_LAUNCHLAB = "RAYDIUM_LAUNCHLAB"
    METEORA_DBC = "METEORA_DBC"


@dataclass(frozen=True)
class VerifiedProgram:
    source: LaunchSource
    program_id: str
    idl_repository: str
    idl_path: str
    idl_commit: str
    idl_version: str
    idl_sha256: str


PUMP_FUN_PROGRAM: Final = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
RAYDIUM_LAUNCHLAB_PROGRAM: Final = "LanMV9sAd7wArD4vJFi2qDdfnVhFxYSUg6eADduJ3uj"
METEORA_DBC_PROGRAM: Final = "dbcij3LWUppWqq96dh6gJWwBifmcGfLSB5D4DuSMaqN"

# Token programs and the native mint, as the pump.fun IDL names them
# (`token_program` account addresses of `create` / `create_v2`).
SPL_TOKEN_PROGRAM: Final = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM: Final = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
WRAPPED_SOL_MINT: Final = "So11111111111111111111111111111111111111112"

PROGRAMS: Final = {
    PUMP_FUN_PROGRAM: VerifiedProgram(
        source=LaunchSource.PUMP_FUN,
        program_id=PUMP_FUN_PROGRAM,
        idl_repository="https://github.com/pump-fun/pump-public-docs",
        idl_path="idl/pump.json",
        idl_commit="e244b35ba70864c029411e81ed1bbd4dee4d2926",
        idl_version="0.1.0",
        idl_sha256="a6c28543705f154d55215f6b12ecebdd1208bde6b68ea3b0dd30021b522a09c7",
    ),
    RAYDIUM_LAUNCHLAB_PROGRAM: VerifiedProgram(
        source=LaunchSource.RAYDIUM_LAUNCHLAB,
        program_id=RAYDIUM_LAUNCHLAB_PROGRAM,
        idl_repository="https://github.com/raydium-io/raydium-idl",
        idl_path="raydium_launchpad/raydium_launchpad.json",
        idl_commit="e7e0c96fe77bcf6a020b84a44c47a722aac8e359",
        idl_version="0.2.0",
        idl_sha256="963189409945069409f32e345d4adf2892e0b3ca1be504372577fe34a23c6cdb",
    ),
    METEORA_DBC_PROGRAM: VerifiedProgram(
        source=LaunchSource.METEORA_DBC,
        program_id=METEORA_DBC_PROGRAM,
        idl_repository="https://github.com/MeteoraAg/dynamic-bonding-curve-sdk",
        idl_path="packages/dynamic-bonding-curve/src/idl/dynamic-bonding-curve/idl.json",
        idl_commit="a13081cb03131fc12a36eb6c4ebd04235ca5824b",
        idl_version="0.2.2",
        idl_sha256="63035b9a4a04b6a7f8fb9f81778275049c129a70d6f8bf6e08866516cf3da4cc",
    ),
}

# Anchor's `emit_cpi!` prefix: `EVENT_IX_TAG` (sha256("anchor:event")[:8] read
# as a big-endian u64) written little-endian at the start of the self-CPI's
# instruction data. All three programs take an `event_authority` account on
# their creation and trade instructions, i.e. they emit events by self-CPI.
EVENT_IX_TAG_LE: Final = bytes.fromhex("e445a52e51cb9a1d")

# Creation instructions whose account lists name the launch's mints. Indexes
# are the IDL's account order; an instruction is matched by its program id and
# its 8-byte discriminator, never by position alone.
LAUNCHLAB_INITIALIZE: Final = {
    bytes([67, 153, 175, 39, 218, 16, 38, 32]): "initialize_v2",
    bytes([37, 190, 126, 222, 44, 154, 171, 17]): "initialize_with_token_2022",
}
LAUNCHLAB_ACCOUNT_POOL_STATE: Final = 5
LAUNCHLAB_ACCOUNT_BASE_MINT: Final = 6
LAUNCHLAB_ACCOUNT_QUOTE_MINT: Final = 7

DBC_INITIALIZE: Final = {
    bytes([140, 85, 215, 176, 102, 54, 104, 79]): "initialize_virtual_pool_with_spl_token",
    bytes([169, 118, 51, 78, 145, 110, 220, 155]): "initialize_virtual_pool_with_token2022",
    bytes([182, 13, 233, 177, 42, 145, 135, 2]): (
        "initialize_virtual_pool_with_token2022_transfer_hook"
    ),
}
DBC_ACCOUNT_BASE_MINT: Final = 3
DBC_ACCOUNT_QUOTE_MINT: Final = 4
DBC_ACCOUNT_POOL: Final = 5


def source_of(program_id: str) -> LaunchSource | None:
    program = PROGRAMS.get(program_id)
    return program.source if program is not None else None


__all__ = [
    "CHAIN",
    "EVENT_IX_TAG_LE",
    "METEORA_DBC_PROGRAM",
    "NETWORK",
    "PROGRAMS",
    "PUMP_FUN_PROGRAM",
    "RAYDIUM_LAUNCHLAB_PROGRAM",
    "SPL_TOKEN_PROGRAM",
    "TOKEN_2022_PROGRAM",
    "WRAPPED_SOL_MINT",
    "LaunchSource",
    "Network",
    "VerifiedProgram",
    "source_of",
]
