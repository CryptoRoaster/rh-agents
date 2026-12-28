"""Independent watch over the permanent wallet operation (RH-RESEARCH-DATA-QUALITY-01).

A process of its own (launchd agent `com.rh-agents.wallet-monitor`): it reads the
controller's files, the process table, both databases (read only) and the disk,
so it still answers when the controller or a database is gone. It starts, stops
and repairs nothing, and asks no provider. Messages are written to a local
outbox; they leave this host only after an operator has approved a transport and
its recipient in `alert.json`. A host that is switched off cannot report itself:
that needs the heartbeat to a second machine (`src.supervisor.deadman`).
"""
