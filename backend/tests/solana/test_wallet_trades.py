"""Observed curve trades in the wallet memory (RH-WALLET-DATA-FOUNDATION-01).

Covers: the additive schema v4 and the pre-migration copy, the offline import
of recorded stream journals (complete, repeated, interrupted and resumed,
crashed mid-batch, changed underneath, still being written, with bad lines and
events), the FIFO performance with partial sells and unknown cost bases, the
data-quality summary and the API. Synthetic journals only; runs on PostgreSQL
with TEST_DATABASE_URL, else on SQLite. No provider is called anywhere.
"""

import base64
import json
import os
import shutil
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.solana.layouts import PUMP_TRADE, anchor_event_discriminator
from src.solana.live.fixture import encode, key, signature
from src.solana.programs import PUMP_FUN_PROGRAM
from src.solana.wallets import performance as perf
from src.solana.wallets import persistence
from src.solana.wallets import trades as tr
from src.solana.wallets.persistence import migrate, schema_version
from src.solana.wallets.sql import (
    SCHEMA,
    import_runs,
    sources,
    trade_import_progress,
    trade_rejects,
    trades,
    wallets,
)
from src.solana.wallets.tradeviews import trade_summary, wallet_trades

T0 = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
ALICE = key("trades-alice")
BOB = key("trades-bob")
CAROL = key("trades-carol")
MINT_A = key("trades-mint-a")
MINT_B = key("trades-mint-b")
LAMPORTS = 1_000_000_000


async def _no_check(connection: Any) -> None:
    """The shared test database is not named like a wallet database by design."""


def _engine(tmp_path: Path, name: str = "wallet.db") -> tuple[Any, str | None, Any]:
    url = os.environ.get("TEST_DATABASE_URL")
    schema = f"test_wallet_{uuid4().hex}" if url else None
    engine = create_async_engine(
        url or f"sqlite+aiosqlite:///{tmp_path / name}",
        execution_options={"schema_translate_map": {SCHEMA: schema}},
    )
    return engine, schema, (create_async_engine(url) if url else None)


@pytest.fixture
async def sessions(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine, schema, admin = _engine(tmp_path)
    try:
        async with engine.begin() as connection:
            await migrate(connection, check=_no_check)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await admin.dispose()


# --- synthetic journals ------------------------------------------------------------


def event(
    wallet: str,
    mint: str,
    *,
    buy: bool,
    sol: int,
    tokens: int,
    at: datetime = T0,
    fee: int = 0,
    creator_fee: int = 0,
    mayhem: bool = False,
) -> bytes:
    """A pump.fun TradeEvent with the pinned layout (reserves after the trade)."""
    fields = {
        "mint": mint,
        "sol_amount": sol,
        "token_amount": tokens,
        "is_buy": buy,
        "user": wallet,
        "timestamp": int(at.timestamp()),
        "virtual_sol_reserves": 40 * LAMPORTS,
        "virtual_token_reserves": 800_000_000_000_000,
        "real_sol_reserves": 10 * LAMPORTS,
        "real_token_reserves": 500_000_000_000_000,
        "fee_recipient": key("trades-fee"),
        "fee_basis_points": 95,
        "fee": fee,
        "creator": key("trades-creator"),
        "creator_fee_basis_points": 30,
        "creator_fee": creator_fee,
        "track_volume": False,
        "total_unclaimed_tokens": 0,
        "total_claimed_tokens": 0,
        "current_sol_volume": 0,
        "last_update_timestamp": 0,
        "ix_name": "buy" if buy else "sell",
        "mayhem_mode": mayhem,
        "cashback_fee_basis_points": 0,
        "cashback": 0,
        "buyback_fee_basis_points": 0,
        "buyback_fee": 0,
        "shareholders": [],
        "quote_mint": "1" * 32,
        "quote_amount": sol,
        "virtual_quote_reserves": 40 * LAMPORTS,
        "real_quote_reserves": 10 * LAMPORTS,
        "holder_rewards_bps": 0,
        "holder_rewards": 0,
        "creator_fee_unclaimed": 0,
        "quote_transfer_fee": 0,
        "block0_fee": 0,
    }
    return anchor_event_discriminator("TradeEvent") + encode(PUMP_TRADE, fields)


def logs_line(
    label: str, slot: int, payloads: list[bytes], *, err: Any = None, seq: int = 0
) -> str:
    logs = [f"Program {PUMP_FUN_PROGRAM} invoke [1]", "Program log: Instruction: Buy"]
    logs += ["Program data: " + base64.b64encode(p).decode() for p in payloads]
    logs += [f"Program {PUMP_FUN_PROGRAM} success"]
    entry = {
        "kind": "logs",
        "raw": {
            "context": {"slot": slot},
            "value": {"signature": signature(label), "err": err, "logs": logs},
        },
        "received_at": (T0 + timedelta(seconds=slot % 1000)).isoformat(),
        "signature": signature(label),
        "slot": slot,
    }
    return json.dumps({"entry": entry, "seq": seq, "source": MINT_A})


def other_line(kind: str = "detect") -> str:
    return json.dumps({"entry": {"kind": kind, "at": T0.isoformat()}, "seq": 0, "source": "event"})


def journal(root: Path, number: int, lines: list[str], *, run_id: str | None = None) -> Path:
    live = root / f"stream-paper-pilot-{number:02d}" / "live"
    live.mkdir(parents=True, exist_ok=True)
    path = live / "journal.jsonl"
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    (live / "progress.json").write_text(
        json.dumps({"run_id": run_id or str(uuid4()), "approval_id": f"FIXTURE_W{number:03d}"}),
        encoding="utf-8",
    )
    return path


def basic_lines() -> list[str]:
    """Alice buys and sells MINT_A in two parts; Bob sells without a buy; one
    failed transaction; two other entries; two trades in one transaction."""
    return [
        other_line("detect"),
        logs_line(
            "a-buy",
            100,
            [event(ALICE, MINT_A, buy=True, sol=LAMPORTS, tokens=1000, fee=10, creator_fee=5)],
        ),
        logs_line(
            "failed", 101, [event(CAROL, MINT_A, buy=True, sol=LAMPORTS, tokens=1)], err={"x": 1}
        ),
        logs_line(
            "a-sell-1",
            102,
            [
                event(
                    ALICE,
                    MINT_A,
                    buy=False,
                    sol=600_000_000,
                    tokens=400,
                    at=T0 + timedelta(seconds=30),
                )
            ],
        ),
        logs_line(
            "two",
            103,
            [
                event(
                    ALICE,
                    MINT_A,
                    buy=False,
                    sol=900_000_000,
                    tokens=600,
                    at=T0 + timedelta(seconds=60),
                ),
                event(BOB, MINT_B, buy=False, sol=200_000_000, tokens=50),
            ],
        ),
        other_line("follow"),
    ]


async def count(sessions: async_sessionmaker[AsyncSession], table: Any) -> int:
    async with sessions() as session:
        return int((await session.execute(select(func.count()).select_from(table))).scalar() or 0)


# --- migration and restore --------------------------------------------------------


async def test_migration_v4_is_additive_and_the_pre_migration_copy_stays_v3(tmp_path, monkeypatch):
    if os.environ.get("TEST_DATABASE_URL"):
        pytest.skip("file copy of the pre-migration memory: SQLite only")
    engine, _, _ = _engine(tmp_path, "memory.db")
    monkeypatch.setattr(persistence, "MIGRATIONS", persistence.MIGRATIONS[:3])
    async with engine.begin() as connection:
        assert await migrate(connection, check=_no_check) == 3
        await connection.execute(
            sources.insert().values(
                source_key="obs:keep",
                kind="OBSERVATION_DB",
                label="LIVE02",
                fingerprint="f" * 64,
                provenance={},
                license=None,
                first_imported_at=T0,
                is_fixture=False,
            )
        )
    await engine.dispose()
    shutil.copy(tmp_path / "memory.db", tmp_path / "backup.db")  # the pre-migration copy
    monkeypatch.undo()
    monkeypatch.setattr(persistence, "MIGRATIONS", persistence.MIGRATIONS[:4])
    engine, _, _ = _engine(tmp_path, "memory.db")
    async with engine.begin() as connection:
        assert await migrate(connection, check=_no_check) == 4
        assert await schema_version(connection) == 4
        kept = (await connection.execute(select(sources.c.source_key))).scalars().all()
        assert kept == ["obs:keep"]
        assert (await connection.execute(select(func.count()).select_from(trades))).scalar() == 0
    await engine.dispose()
    # The copy is untouched: still v3, and the code before v4 reads it as it was.
    restored, _, _ = _engine(tmp_path, "backup.db")
    monkeypatch.setattr(persistence, "MIGRATIONS", persistence.MIGRATIONS[:3])
    async with restored.begin() as connection:
        assert await schema_version(connection) == 3
        assert await migrate(connection, check=_no_check) == 3
        assert await schema_version(connection) == 3
    await restored.dispose()
    # Code that knows only v3 refuses the migrated memory instead of guessing.
    engine, _, _ = _engine(tmp_path, "memory.db")
    with pytest.raises(persistence.WalletSchemaTooNew):
        async with engine.begin() as connection:
            await migrate(connection, check=_no_check)
    await engine.dispose()


# --- import ------------------------------------------------------------------------


async def test_a_full_import_stores_each_successful_trade_with_its_source(sessions, tmp_path):
    path = journal(tmp_path, 4, basic_lines())
    report = await tr.import_journal(sessions, path, now=lambda: T0)
    assert report.status == tr.COMPLETE and report.batches == 1
    counts = report.counts
    assert counts["lines"] == 6 and counts["logs_frames"] == 4 and counts["other_entries"] == 2
    assert counts["failed_tx"] == 1 and counts["trade_events"] == 4
    assert counts["trades_new"] == 4 and counts["trades_known"] == 0 and counts["rejects"] == 0
    async with sessions() as session:
        rows = (
            await session.execute(select(trades).order_by(trades.c.slot, trades.c.event_index))
        ).all()
        source = (await session.execute(select(sources))).one()
        progress = (await session.execute(select(trade_import_progress))).one()
        run = (await session.execute(select(import_runs))).one()
    assert CAROL not in {row.wallet for row in rows}  # the failed transaction is not a trade
    first = rows[0]
    assert (first.wallet, first.mint, first.side) == (ALICE, MINT_A, "BUY")
    assert int(first.quote_amount) == LAMPORTS and int(first.token_amount) == 1000
    assert (int(first.fee), int(first.creator_fee), first.fee_bps) == (10, 5, 95)
    assert first.quote_mint is None and first.curve_kind == "STANDARD"
    assert int(first.virtual_quote_reserves) == 40 * LAMPORTS and first.decoder == tr.DECODER
    assert [row.event_index for row in rows if row.signature == signature("two")] == [0, 1]
    assert source.kind == "STREAM_JOURNAL" and source.label == "stream-paper-pilot-04"
    assert source.provenance["note"].endswith("no provider was called.")
    assert progress.status == tr.COMPLETE and progress.lines_done == 6
    assert progress.bytes_done == path.stat().st_size
    assert run.status == "COMPLETED" and run.rules_version == tr.RULES_VERSION


async def test_a_repeated_import_and_a_trade_in_two_journals_add_no_duplicate(sessions, tmp_path):
    path = journal(tmp_path, 4, basic_lines())
    await tr.import_journal(sessions, path)
    again = await tr.import_journal(sessions, path)
    assert again.status == "ALREADY_COMPLETE" and again.batches == 0
    # Another pilot followed the same curve: the same transaction again.
    other = journal(tmp_path, 5, [basic_lines()[1], other_line()])
    report = await tr.import_journal(sessions, other)
    assert report.counts["trades_new"] == 0 and report.counts["trades_known"] == 1
    assert await count(sessions, trades) == 4
    assert await count(sessions, sources) == 2


async def test_an_interrupted_import_resumes_after_the_last_committed_line(sessions, tmp_path):
    lines = basic_lines()
    path = journal(tmp_path, 6, lines)
    first = await tr.import_journal(sessions, path, batch_lines=2, max_batches=1)
    assert first.status == "INTERRUPTED" and first.lines_done == 2
    async with sessions() as session:
        progress = (await session.execute(select(trade_import_progress))).one()
        run = (await session.execute(select(import_runs))).one()
    assert progress.status == tr.RUNNING and progress.lines_done == 2
    assert run.status == "INTERRUPTED" and run.truncated is True
    second = await tr.import_journal(sessions, path, batch_lines=2)
    assert second.resumed_from_line == 2 and second.status == tr.COMPLETE
    assert second.counts["lines"] == len(lines)  # every line exactly once
    assert second.counts["trade_events"] == 4 and second.counts["trades_new"] == 4
    assert await count(sessions, trades) == 4
    assert await count(sessions, import_runs) == 2


async def test_a_crash_inside_a_batch_loses_nothing_and_repeats_nothing(
    sessions, tmp_path, monkeypatch
):
    path = journal(tmp_path, 7, basic_lines())
    real = tr._commit_batch
    calls = {"n": 0}

    async def flaky(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:
            raise ConnectionError("database went away")
        return await real(*args, **kwargs)

    monkeypatch.setattr(tr, "_commit_batch", flaky)
    with pytest.raises(ConnectionError):
        await tr.import_journal(sessions, path, batch_lines=2)
    async with sessions() as session:
        progress = (await session.execute(select(trade_import_progress))).one()
    assert progress.lines_done == 2  # the failed batch left no trace
    monkeypatch.setattr(tr, "_commit_batch", real)
    report = await tr.import_journal(sessions, path, batch_lines=2)
    assert report.status == tr.COMPLETE and report.counts["lines"] == 6
    assert report.counts["trades_new"] == 4 and await count(sessions, trades) == 4


async def test_a_changed_journal_is_refused_and_a_grown_one_continues(sessions, tmp_path):
    lines = basic_lines()
    path = journal(tmp_path, 8, lines)
    await tr.import_journal(sessions, path, batch_lines=2, max_batches=1)
    edited = list(lines)
    edited[1] = lines[1].replace('"slot": 100', '"slot": 109')  # an already processed line
    path.write_text("".join(line + "\n" for line in edited), encoding="utf-8")
    with pytest.raises(tr.TradeImportRefused) as refused:
        await tr.import_journal(sessions, path)
    assert refused.value.code == "SOURCE_CHANGED"
    edited[0] = other_line("detecx")  # its identity line: another journal
    path.write_text("".join(line + "\n" for line in edited), encoding="utf-8")
    with pytest.raises(tr.TradeImportRefused) as refused:
        await tr.import_journal(sessions, path)
    assert refused.value.code == "SOURCE_KEY_CONFLICT"
    # A journal that only grows: the new lines are imported, nothing twice.
    grown = journal(tmp_path, 9, lines[:3])
    assert (await tr.import_journal(sessions, grown)).status == tr.COMPLETE
    with grown.open("a", encoding="utf-8") as handle:
        handle.write("".join(line + "\n" for line in lines[3:]))
    report = await tr.import_journal(sessions, grown)
    assert report.resumed_from_line == 3 and report.counts["lines"] == 6
    assert report.counts["trade_events"] == 4
    # Alice's buy was already imported from journal 8: known, not new.
    assert (report.counts["trades_new"], report.counts["trades_known"]) == (3, 1)


async def test_a_line_still_being_written_is_left_for_the_next_run(sessions, tmp_path):
    lines = basic_lines()
    path = journal(tmp_path, 10, lines[:2])
    with path.open("a", encoding="utf-8") as handle:
        handle.write(lines[2][:40])  # no newline yet
    report = await tr.import_journal(sessions, path)
    assert report.status == "PARTIAL_LINE" and report.lines_done == 2
    assert report.counts["rejects"] == 0


async def test_bad_lines_and_events_are_kept_as_rejects_and_the_import_goes_on(sessions, tmp_path):
    broken = event(ALICE, MINT_A, buy=True, sol=LAMPORTS, tokens=5)[:-20]
    no_raw = json.dumps({"entry": {"kind": "logs", "received_at": T0.isoformat()}})
    lines = [
        "{not json",
        no_raw,
        logs_line("broken", 200, [broken]),
        logs_line("good", 201, [event(BOB, MINT_B, buy=True, sol=LAMPORTS, tokens=10)]),
    ]
    path = journal(tmp_path, 11, lines)
    report = await tr.import_journal(sessions, path)
    assert report.status == tr.COMPLETE and report.counts["rejects"] == 3
    async with sessions() as session:
        rejects = (
            await session.execute(select(trade_rejects).order_by(trade_rejects.c.line_no))
        ).all()
    assert [(r.line_no, r.item, r.reason) for r in rejects] == [
        (1, tr.LINE, "INVALID_JSON"),
        (2, tr.LINE, "ENVELOPE_INVALID"),
        (3, 0, "TRADE_DECODE_FAILED"),
    ]
    assert all(len(r.line_sha256) == 64 for r in rejects)
    assert await count(sessions, trades) == 1
    # A repeated import adds no second reject.
    path.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    await tr.import_journal(sessions, path)
    assert await count(sessions, trade_rejects) == 3


async def test_two_imports_of_one_journal_cannot_both_commit(sessions, tmp_path):
    path = journal(tmp_path, 12, basic_lines())
    source = tr.journal_source(path)
    await tr.import_journal(sessions, path, batch_lines=2, max_batches=1)
    with pytest.raises(tr.TradeImportRefused) as refused:
        await tr._commit_batch(
            sessions,
            source,
            expected_bytes=0,  # stale: another run already moved the progress
            bytes_done=10,
            lines_done=1,
            prefix_sha256="0" * 64,
            rows=[],
            rejects=[],
            counts={key: 0 for key in tr.COUNT_KEYS},
            complete=False,
            now=T0,
        )
    assert refused.value.code == "CONCURRENT_IMPORT"


async def test_a_refused_journal_does_not_stop_the_others(sessions, tmp_path):
    good = journal(tmp_path, 13, basic_lines())
    empty = tmp_path / "stream-paper-pilot-14" / "live" / "journal.jsonl"
    empty.parent.mkdir(parents=True)
    empty.write_text("", encoding="utf-8")
    reports = await tr.import_journals(sessions, [empty, good])
    assert [r.status for r in reports] == ["REFUSED:JOURNAL_EMPTY", tr.COMPLETE]
    assert (
        tr.find_journals(tmp_path) == [good.resolve(), empty]
        or len(tr.find_journals(tmp_path)) == 2
    )
    assert tr.report_document(reports)["provider_calls"] == 0


# --- FIFO performance -------------------------------------------------------------


def row(
    side: str,
    tokens: int,
    sol: int,
    *,
    slot: int,
    mint: str = MINT_A,
    fee: int = 0,
    at: datetime | None = None,
    quote: str | None = None,
) -> dict[str, Any]:
    return {
        "signature": f"sig-{slot}",
        "event_index": 0,
        "slot": slot,
        "event_time": at or T0 + timedelta(seconds=slot),
        "mint": mint,
        "side": side,
        "quote_mint": quote,
        "quote_amount": sol,
        "token_amount": tokens,
        "fee": fee,
        "creator_fee": 0,
    }


def test_fifo_matches_partial_sells_to_lots_in_order_with_fees():
    result = perf.wallet_performance(
        ALICE,
        [
            row("BUY", 100, 1_000, slot=1, fee=10),  # lot 1: 1010 for 100
            row("BUY", 100, 2_000, slot=2, fee=20),  # lot 2: 2020 for 100
            row("SELL", 150, 3_000, slot=3, fee=30),  # 2970: 100 of lot 1 + 50 of lot 2
            row("SELL", 50, 1_500, slot=10, fee=15),  # 1485: rest of lot 2 -> closed
        ],
    )
    # cost 1010 + 1010 = 2020 for 150; then 1010 for 50 -> realized 2970-2020 + 1485-1010
    assert result["realized_observed_lamports"] == 950 + 475
    assert result["cost_basis_matched_lamports"] == 3030
    assert result["known_fees_lamports"] == 75
    assert result["positions_closed"] == 1 and result["positions_open"] == 0
    assert (result["wins"], result["losses"], result["hit_rate"]) == (1, 0, "1.0000")
    assert result["hold_seconds_median"] == 9  # first buy to the sell that closed it
    assert result["history"] == "COMPLETE_IN_OBSERVATION"
    assert result["matched_sell_share"] == "1.0000"


def test_an_unknown_cost_basis_is_never_zero():
    only_sells = perf.wallet_performance(BOB, [row("SELL", 50, 200, slot=1, fee=2)])
    assert only_sells["realized_observed_lamports"] is None
    assert only_sells["realized_observed_sol"] is None
    assert only_sells["sells_without_buy"] == 1 and only_sells["unmatched_tokens"] == 50
    assert only_sells["proceeds_unknown_basis_lamports"] == 198
    assert only_sells["history"] == "INCOMPLETE" and only_sells["verdict"] == "INSUFFICIENT_DATA"
    assert only_sells["hit_rate"] is None
    assert "SELLS_WITHOUT_OBSERVED_BUY" in only_sells["gaps"]
    assert only_sells["by_mint"][0]["status"] == "UNKNOWN_BASIS"
    # Selling more than was bought: only the matched part is valued.
    over = perf.wallet_performance(
        ALICE, [row("BUY", 100, 1_000, slot=1), row("SELL", 300, 6_000, slot=2)]
    )
    assert over["realized_observed_lamports"] == 2_000 - 1_000
    assert over["unmatched_tokens"] == 200 and over["proceeds_unknown_basis_lamports"] == 4_000
    assert over["matched_sell_share"] == "0.3333" and over["history"] == "INCOMPLETE"


def test_open_positions_other_quotes_and_missing_fees_are_named():
    result = perf.wallet_performance(
        ALICE,
        [
            row("BUY", 100, 1_000, slot=1),
            row("SELL", 40, 600, slot=2),
            row("BUY", 10, 99, slot=3, mint=MINT_B, quote=key("usd-quote")),
        ],
    )
    assert result["positions_open"] == 1 and result["positions_closed"] == 0
    assert result["open_cost_basis_lamports"] == 600 and result["realized_observed_lamports"] == 200
    assert result["non_sol_trades"] == 1
    assert {"OPEN_POSITIONS_NOT_VALUED", "NON_SOL_QUOTE_NOT_VALUED"} <= set(result["gaps"])
    assert "NETWORK_FEES_NOT_OBSERVED" in result["gaps"]
    assert result["fees_not_observed"] == ["NETWORK_FEE", "PRIORITY_FEE", "TIP"]


def test_enough_closed_positions_give_only_an_observed_label_never_a_verdict():
    rows: list[dict[str, Any]] = []
    for i in range(perf.MIN_CLOSED_POSITIONS):
        mint = key(f"trades-many-{i}")
        rows += [
            row("BUY", 10, 100, slot=10 * i + 1, mint=mint),
            row("SELL", 10, 90, slot=10 * i + 2, mint=mint),
        ]
    few = perf.wallet_performance(ALICE, rows[:-2])
    assert few["verdict"] == "INSUFFICIENT_DATA"
    enough = perf.wallet_performance(ALICE, rows)
    assert enough["verdict"] == "OBSERVED_ONLY" and enough["label"].startswith("OBSERVED_ONLY")
    assert enough["losses"] == perf.MIN_CLOSED_POSITIONS and enough["bot_like"] is True
    assert "PROFIT" not in json.dumps(enough).upper().replace("PROFITABILITY", "")


# --- data quality views and API ----------------------------------------------------


async def test_the_summary_reports_coverage_quality_and_lists_by_activity(sessions, tmp_path):
    lines = basic_lines()
    # Carol: one buy and one profitable sell; fewer trades than Alice.
    lines.append(logs_line("c-buy", 300, [event(CAROL, MINT_B, buy=True, sol=LAMPORTS, tokens=10)]))
    lines.append(
        logs_line("c-sell", 301, [event(CAROL, MINT_B, buy=False, sol=9 * LAMPORTS, tokens=10)])
    )
    lines.append("{bad")
    await tr.import_journals(sessions, [journal(tmp_path, 15, lines)])
    summary = await trade_summary(sessions)
    assert summary["available"] is True and summary["trades"] == 6
    assert summary["wallets"] == 3 and summary["mints"] == 2
    assert summary["wallets_evaluable"] == 2  # Alice and Carol closed a position
    assert summary["wallets_sufficient"] == 0
    assert summary["wallets_with_sells_without_buy"] == 1  # Bob
    assert summary["import"]["failed_tx_excluded"] == 1
    assert summary["import"]["rejects"] == {"INVALID_JSON": 1}
    assert summary["import"]["complete"] == 1 and summary["import"]["provider_calls"] == 0
    assert [w["address"] for w in summary["most_active"]][0] == ALICE  # activity, not result
    assert summary["most_active_rule"].startswith("by observed trade count")
    detail = await wallet_trades(sessions, BOB, limit=10)
    assert detail["performance"]["realized_observed_lamports"] is None
    assert detail["trades"][0]["source"] == "stream-paper-pilot-15"
    assert detail["in_memory"] is False
    nobody = await wallet_trades(sessions, key("nobody"), limit=10)
    assert nobody["trades_total"] == 0 and nobody["trades"] == []


async def test_the_views_say_when_the_memory_is_not_migrated(tmp_path, monkeypatch):
    engine, schema, admin = _engine(tmp_path, "v3.db")
    monkeypatch.setattr(persistence, "MIGRATIONS", persistence.MIGRATIONS[:3])
    try:
        async with engine.begin() as connection:
            await migrate(connection, check=_no_check)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        summary = await trade_summary(maker)
        assert summary["available"] is False and "WALLET_SCHEMA_BELOW_4" in summary["reason"]
        assert (await wallet_trades(maker, ALICE, limit=5))["available"] is False
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await admin.dispose()


async def test_the_api_serves_the_trade_views_read_only(sessions, live_sessions, tmp_path):
    from src.solana.api import create_app

    await tr.import_journals(sessions, [journal(tmp_path, 16, basic_lines())])
    async with sessions.begin() as session:
        await session.execute(
            wallets.insert().values(
                chain="solana",
                address=ALICE,
                address_kind="SIGNING_KEY",
                first_seen_at=None,
                last_seen_at=None,
                first_known_at=T0,
                last_known_at=T0,
                last_verified_slot=None,
                verification="VERIFIED_ONCHAIN",
                roles=[],
                creator_launches=0,
                claimed_launches=0,
                sources=[],
                last_analyzed_at=None,
                last_analysis_rules=None,
                updated_at=T0,
                is_fixture=False,
            )
        )
    app = create_app(live_sessions, wallet_sessions=sessions)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            summary = (await client.get("/api/solana/wallets/trades/summary")).json()
            assert summary["trades"] == 4 and summary["wallets_in_memory"] == 1
            found = await client.get(f"/api/solana/wallets/{ALICE}/trades", params={"limit": 2})
            assert found.status_code == 200
            body = found.json()
            assert body["in_memory"] is True and len(body["trades"]) == 2
            assert body["performance"]["positions_closed"] == 1
            assert (
                await client.get("/api/solana/wallets/not-an-address/trades")
            ).status_code == 422
            assert (await client.post("/api/solana/wallets/trades/summary")).status_code == 405
            assert summary["addresses"] == {
                "registered": 1,
                "traders": summary["wallets"],
                "overlap": 1,
                "unique": summary["wallets"],
            }
            table = await client.get(
                "/api/solana/wallets/trades/wallets",
                params={"limit": 1, "offset": 0, "trader_sort": "closed", "order": "desc"},
            )
            assert table.status_code == 200
            page = table.json()
            assert page["total"] == summary["wallets"] and len(page["rows"]) == 1
            registered = await client.get(
                "/api/solana/wallets/trades/wallets",
                params={"trader_role": "REGISTERED", "q": ALICE[:5]},
            )
            assert [r["address"] for r in registered.json()["rows"]] == [ALICE]
            for bad in (
                {"trader_sort": "profit"},
                {"trader_quality": "BEST"},
                {"order": "up"},
                {"q": "0OIl"},
                {"limit": 101},
            ):
                found = await client.get("/api/solana/wallets/trades/wallets", params=bad)
                assert found.status_code == 422
            measured = await client.get("/api/solana/wallets/enrichment/measurement")
            assert measured.status_code == 200 and measured.json()["by_pass_rules"] == {}
