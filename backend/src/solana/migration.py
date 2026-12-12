"""One numbered, additive schema step of the Solana observation database.

Kept apart from `src.solana.persistence` so a schema module (such as
`src.solana.evidence.schema_v4`) can describe its own step without importing
the registry that lists it.
"""

from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy.engine import Connection


@dataclass(frozen=True)
class Migration:
    version: int
    description: str
    apply: Callable[[Connection], None]
    # Applied only to a database that holds no observation yet: a database
    # with recorded runs (LIVE01–LIVE03) is never migrated to this version.
    fresh_only: bool = False


__all__ = ["Migration"]
