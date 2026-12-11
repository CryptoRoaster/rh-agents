"""Cockpit intelligence: per-run read models over the stored observation.

Pure, read-only analysis of what the observation database (and, where
configured, the wallet memory) already holds: run attribution, data quality
per run, explainable anomaly signals (Rug Intelligence V1), time-source
quality, budget separation and an offline adaptive-monitoring replay. Nothing
here calls a provider, writes a row or invents a value: every number is
counted from stored rows or is `null` with a reason, and every signal carries
its origin and the limit of what it can say.
"""
