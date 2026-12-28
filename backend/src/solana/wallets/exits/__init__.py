"""Alternative exits on the research's own entry signals (RH-RESEARCH-DATA-QUALITY-01).

A separate frozen protocol: `wi-research-1` keeps its rules, its signals and its
validation. This one reads those signals, never changes them, and asks two
things only: how far the evidence for each of them reaches, and what each of a
fixed list of exits would have brought from the same entry.
"""
