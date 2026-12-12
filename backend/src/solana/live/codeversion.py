"""The commit a live run executes, proven from git before anything is sent.

An approval can only name code that exists after it is merged, so it cannot
carry its own commit. The operator names the merged commit instead
(`SOLANA_LIVE_CODE_SHA`); the run refuses unless `git rev-parse HEAD` of the
checkout it runs from is exactly that commit and no tracked file differs from
it. The commit is then recorded with the run's approval claim.

`git` is started from a fixed absolute path, with a fixed argument list, a
minimal environment and `GIT_OPTIONAL_LOCKS=0` (read-only: no index refresh).
"""

import re
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Final

CODE_SHA_ENV: Final = "SOLANA_LIVE_CODE_SHA"
GIT_BINARIES: Final = ("/usr/bin/git", "/opt/homebrew/bin/git", "/usr/local/bin/git")
REPOSITORY: Final = Path(__file__).resolve().parents[4]
_SHA: Final = re.compile(r"[0-9a-f]{40}")


class CodeVersionRefused(RuntimeError):
    """The code version cannot be proven, or it is not the approved commit."""


def _git(*args: str, repository: Path) -> str:
    git_binary = next((item for item in GIT_BINARIES if Path(item).is_file()), None)
    if git_binary is None:
        raise CodeVersionRefused("git is not available: the code version cannot be proven")
    try:
        done = subprocess.run(
            [git_binary, "-C", str(repository), *args],
            capture_output=True,
            text=True,
            timeout=20,
            env={"PATH": "/usr/bin:/bin", "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired):
        raise CodeVersionRefused("git could not be run: the code version is not proven") from None
    if done.returncode != 0:
        raise CodeVersionRefused("git refused: the code version cannot be proven")
    return done.stdout


def code_version(environ: Mapping[str, str], *, repository: Path = REPOSITORY) -> str:
    """The commit this run executes: the one the operator names, unchanged."""
    expected = environ.get(CODE_SHA_ENV, "").strip()
    if not _SHA.fullmatch(expected):
        raise CodeVersionRefused(f"{CODE_SHA_ENV} must name the approved commit (40 hex digits)")
    head = _git("rev-parse", "HEAD", repository=repository).strip()
    if head != expected:
        raise CodeVersionRefused(f"the code is at {head[:12]}, not at the approved {expected[:12]}")
    if _git("status", "--porcelain", "--untracked-files=no", repository=repository).strip():
        raise CodeVersionRefused("the code has tracked changes: it is not the approved commit")
    return head


__all__ = ["CODE_SHA_ENV", "GIT_BINARIES", "REPOSITORY", "CodeVersionRefused", "code_version"]
