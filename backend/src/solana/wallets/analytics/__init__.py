"""Wallet intelligence analytics (RH-WALLET-INTELLIGENCE-ANALYTICS-01). No provider call.

Everything here reads the wallet memory's recorded trades and derives figures
from them: per-wallet performance and its uncertainty, behaviour profiles,
relations, a historical delay simulation, a multi-dimensional ranking, the
watch list, ranking snapshots with their later validation, and a read-only data
contract for the agents. Nothing places, signs or approves a trade.

Every figure says what kind of value it is: MEASURED (read from recorded
trades), RECONSTRUCTED (derived exactly from them, e.g. a curve state proven by
the reserve chain), ESTIMATED (a stated assumption, e.g. a priority fee) or
UNKNOWN. An unknown is never replaced by zero or by an average.
"""
