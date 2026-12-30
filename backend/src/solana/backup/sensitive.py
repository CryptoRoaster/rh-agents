"""What must not enter a backup: files that carry a secret, by name or by content.

The check fails closed: a file that only looks like one is left out as well, and the
manifest names it. Nothing here returns or prints what was found.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import BinaryIO, Final

CHUNK: Final = 1024 * 1024
OVERLAP: Final = 4096

_WORDS: Final = (
    r"keys?|api[-_]?keys?|keypairs?|tokens?|secrets?|passwords?|passwd|pgpass|seed|seed[-_]?phrase"
    r"|mnemonic|credentials?|id_(?:rsa|dsa|ecdsa|ed25519)"
)
NAME: Final = re.compile(
    rf"(?:^|[._-])(?:{_WORDS})(?:$|[._-])|\.(?:pem|p12|pfx|key|keystore|jks)$", re.I
)
_FIELD: Final = (
    rb"(?:api[-_]?key|secret(?:[-_]?key)?|private[-_]?key|access[-_]?token|auth[-_]?token"
    rb"|bot[-_]?token|passw(?:or)?d|seed[-_]?phrase|mnemonic)"
)
# Each shape with the fixed words one of which it must contain: they are looked for
# first, in lower case, because a pattern alone is far too slow for gigabytes.
_FIELDS: Final = (b"key", b"secret", b"token", b"passw", b"seed", b"mnemonic")
SHAPES: Final[tuple[tuple[tuple[bytes, ...], re.Pattern[bytes]], ...]] = (
    ((b"private key",), re.compile(rb"-----begin [a-z ]{0,30}private key")),
    ((b"://",), re.compile(rb"://[^\s/:@\"'<>]{0,80}:[^\s/@\"'<>$*{]{1,200}@")),
    ((b"key=", b"token=", b"secret="),
     re.compile(rb"[?&](?:api[-_]?key|token|secret)=[^\s&\"'<>$*{]{8,}")),
    # NAME_API_KEY=value; a reference to a variable or to a file is none.
    (_FIELDS, re.compile(_FIELD + rb"\s?=\s?[\"']?[^\s\"'$<{(*/~=]{8,}")),
    (_FIELDS, re.compile(_FIELD + rb"[\"']\s?:\s?[\"'][^\s\"'$<{*/~]{8,}")),
    ((b"bearer",), re.compile(rb"bearer\s[a-z0-9._~+/-]{16,}")),
    ((b":aa",), re.compile(rb"\d{8,12}:aa[a-z0-9_-]{33}")),  # a Telegram bot
    ((b"sk-",), re.compile(rb"\bsk-[a-z0-9_-]{20,}")),
)  # fmt: skip
# A Solana key pair as its tools write it: the file is one array of 64 bytes.
KEYPAIR: Final = re.compile(rb"\s*\[\s*(?:\d{1,3}\s*,\s*){63}\d{1,3}\s*\]")


def holds(block: bytes) -> bool:
    low = block.lower()
    return any(
        any(word in low for word in words) and shape.search(low) is not None
        for words, shape in SHAPES
    )


def named(name: str) -> bool:
    return NAME.search(name) is not None


def found_in(handle: BinaryIO, size: int, watch: Callable[[], None] = lambda: None) -> bool:
    """Whether the first `size` bytes look like they hold a secret."""
    rest, tail = size, b""
    while rest > 0:
        watch()
        block = handle.read(min(CHUNK, rest))
        if not block:
            return False
        rest -= len(block)
        if (not tail and KEYPAIR.match(block) is not None) or holds(tail + block):
            return True
        tail = block[-OVERLAP:]
    return False


def redacted(said: str) -> str:
    return "REDACTED" if holds(said.encode()) else said
