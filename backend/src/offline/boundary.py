"""The offline runner's network lock.

While `network_locked()` is active, every attempt to resolve a host name or to
open a non-local socket raises `NetworkBlocked`: the replay works from one file
and has nothing to call. Unix-domain sockets stay usable (they never leave the
machine). Installed by the replay CLI for its whole run and exercised by
tests/offline/test_boundary.py.
"""

import socket
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any


class NetworkBlocked(PermissionError):
    """An outbound network operation was attempted inside the offline boundary."""


def _refuse(*_: Any, **__: Any) -> Any:
    raise NetworkBlocked("Outbound network access is blocked in the offline replay")


@contextmanager
def network_locked() -> Iterator[None]:
    original_socket = socket.socket
    saved = {
        name: getattr(socket, name)
        for name in ("create_connection", "getaddrinfo", "gethostbyname", "gethostbyname_ex")
    }

    class LockedSocket(original_socket):  # type: ignore[misc, valid-type]
        def __init__(self, family: int = -1, *args: Any, **kwargs: Any) -> None:
            # -1 is the default, which the socket module resolves to AF_INET.
            if family != socket.AF_UNIX:
                raise NetworkBlocked("Only local (AF_UNIX) sockets are allowed offline")
            super().__init__(family, *args, **kwargs)

    socket.socket = LockedSocket  # type: ignore[misc]
    for name in saved:
        setattr(socket, name, _refuse)
    try:
        yield
    finally:
        socket.socket = original_socket  # type: ignore[misc]
        for name, value in saved.items():
            setattr(socket, name, value)
