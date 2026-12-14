"""Local model adapter (offline evaluation only, disabled by default).

Kept apart from `src.offline`: the replay and its analysis never import a
network client, and nothing in `src.offline`, `src.agents` or `src.api` imports
this package (tests/offline/test_safety.py).
"""
