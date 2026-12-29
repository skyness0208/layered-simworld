#!/usr/bin/env python3
"""Opt-in long-campaign stress & durability benchmark for SimWorld (default: 1,000 turns).

Intentionally NOT named `test_*.py` so `python setup.py` and default
`python -m unittest discover -s tests` stay fast (~4-13s).

Run manually anytime to verify multi-thousand-turn durability, latency, DB size,
FTS5 recall, cross-snapshot rollback, and SQLite PRAGMA integrity_check:

    python tests/stress_soak.py
    python tests/stress_soak.py --turns 1000
    python tests/stress_soak.py --turns 2000 --snapshot-interval 10
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import tempfile
import time
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sim_engine.db import SimEngineDB


def _configure_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(round((pct / 100.0) * (len(sorted_vals) - 1)))))
    return sorted_vals[idx]


def run_stress_soak(*, turns: int = 1000, snapshot_interval: int = 5) -> int:
    if turns < 20:
        raise ValueError("--turns must be >= 20")
    if snapshot_interval < 1:
        raise ValueError("--snapshot-interval must be >= 1")

    rollback_target_turn = max(10, turns // 10)

    with tempfile.TemporaryDirectory(prefix="simworld_stress_") as tmp:
        db = SimEngineDB(worlds_dir=Path(tmp))
        conv_id = str(uuid.uuid4())
        entities = [
            {"entity_id": "ent_hero", "name": "Hero", "location_ref": "hub"},
            {"entity_id": "ent_ally", "name": "Ally", "location_ref": "hub"},
            {"entity_id": "ent_npc1", "name": "Merchant", "location_ref": "market"},
            {"entity_id": "ent_npc2", "name": "Archivist", "location_ref": "archive"},
            {"entity_id": "ent_npc3", "name": "Captain", "location_ref": "gate"},
        ]

        t_start = time.perf_counter()
        init = db.init_sim_session(
            conversation_id=conv_id,
            world_name=f"Stress Soak ({turns} turns)",
            ontology_schema={"time_model": "linear"},
            metadata={"world_time": "Day 1"},
            snapshot_interval=snapshot_interval,
            initial_entities=entities,
            initial_items=[
                {
                    "item_id": "item_supply",
                    "name": "Expedition Supplies",
                    "item_kind": "resource",
                    "owner_or_holder": "ent_hero",
                    "location_ref": "hub",
                    "quantity": float(turns + 100),
                }
            ],
            initial_threads=[
                {
                    "thread_id": "thr_main",
                    "thread_kind": "entity_plan",
                    "title": "Reach the northern citadel",
                    "related_entity_ids": ["ent_hero", "ent_ally"],
                }
            ],
        )
        head = init["active_head_revision_id"]

        core_rev = db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="add_memory",
            payload={
                "memory_id": "mem_core_origin",
                "owner_entity_id": "ent_hero",
                "content": "Foundational vow made at the northern watchtower",
                "epistemic_status": "confirmed",
                "source_basis": "outchat_established",
                "tags": ["core"],
            },
            expected_parent_revision=head,
        )
        head = core_rev["revision_id"]

        commit_ms: list[float] = []
        target_rev_id: str | None = None

        for turn in range(1, turns + 1):
            t0 = time.perf_counter()
            res = db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_hero",
                summary=f"Stress turn {turn}",
                item_usages=[{"item_id": "item_supply", "consume_quantity": 1}],
                memories=[
                    {
                        "memory_id": f"mem_t_{turn:05d}",
                        "owner_entity_id": "ent_hero",
                        "content": f"Turn {turn} field observation token_soak_{turn:05d}",
                        "epistemic_status": "confirmed" if turn % 10 == 0 else "unverified",
                        "source_basis": "direct_experience",
                    }
                ],
                events=[
                    {
                        "summary": f"Completed leg {turn}",
                        "actor_entity_ids": ["ent_hero"],
                        "location_ref": "hub",
                        "details": {"world_time": f"Day {1 + turn // 5}"},
                    }
                ],
            )
            commit_ms.append((time.perf_counter() - t0) * 1000.0)
            head = res["revision_id"]
            if turn == rollback_target_turn:
                target_rev_id = head

        assert target_rev_id is not None
        total_commit_s = time.perf_counter() - t_start
        db_path = db.get_db_path(conv_id)
        db_size_mb = db_path.stat().st_size / (1024 * 1024)

        # 1. Measure load_turn_context at peak turn count
        t_load = time.perf_counter()
        ctx_peak = db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_hero"]
        )
        load_ms = (time.perf_counter() - t_load) * 1000.0

        kept_ids = [m["memory_id"] for m in ctx_peak["memories_by_entity"]["ent_hero"]]
        assert len(kept_ids) == 40, f"Expected 40 windowed memories, got {len(kept_ids)}"
        assert "mem_core_origin" in kept_ids, "Core origin memory must remain pinned!"
        assert f"mem_t_{turns:05d}" in kept_ids, "Latest turn memory must remain visible!"
        assert ctx_peak["memories_truncated_counts"] == {"ent_hero": turns + 1 - 40}
        assert len(ctx_peak["recent_events"]) == 20
        assert abs(ctx_peak["items_and_resources"][0]["quantity"] - 100.0) < 1e-6

        # 2. Measure FTS5 deep recall for turn 1 across full campaign
        t_fts = time.perf_counter()
        hit = db.search_world_records(
            conversation_id=conv_id,
            query="token_soak_00001",
            record_scope="memories",
            owner_entity_id="ent_hero",
        )
        fts_ms = (time.perf_counter() - t_fts) * 1000.0
        assert [m["memory_id"] for m in hit["memories"]] == ["mem_t_00001"]

        # 3. Measure cross-snapshot rollback from peak back to rollback_target_turn
        t_rb = time.perf_counter()
        rb = db.rollback_to_revision(
            conversation_id=conv_id,
            target_revision_id=target_rev_id,
            reason=f"Stress rollback from turn {turns} back to turn {rollback_target_turn}",
        )
        rb_ms = (time.perf_counter() - t_rb) * 1000.0
        assert rb["active_head_revision_id"] == target_rev_id

        ctx_rb = db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_hero"]
        )
        expected_qty = float(turns + 100 - rollback_target_turn)
        assert abs(ctx_rb["items_and_resources"][0]["quantity"] - expected_qty) < 1e-6

        # Pruned peak memory must be completely absent from FTS5
        pruned_hit = db.search_world_records(
            conversation_id=conv_id,
            query=f"token_soak_{turns:05d}",
            record_scope="memories",
            owner_entity_id="ent_hero",
        )
        assert pruned_hit["memories"] == [], "Pruned peak memory leaked into FTS5!"

        # 4. SQLite PRAGMA integrity_check
        conn = sqlite3.connect(str(db_path))
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            conn.close()
        assert integrity == "ok", f"SQLite integrity_check failed: {integrity}"

        early_slice = commit_ms[: min(50, len(commit_ms))]
        late_slice = commit_ms[-min(50, len(commit_ms)) :]
        sorted_all = sorted(commit_ms)

        print("=" * 68)
        print(f"  SimWorld Stress Soak PASS ({turns} turns, snapshot_interval={snapshot_interval})")
        print("=" * 68)
        print(f"  Total elapsed        : {total_commit_s:.2f} s")
        print(f"  Commit avg (turns 1-50)   : {sum(early_slice)/len(early_slice):.2f} ms")
        print(f"  Commit avg (last 50 turns): {sum(late_slice)/len(late_slice):.2f} ms")
        print(f"  Commit p50 / p95 / max    : {_percentile(sorted_all, 50):.2f} / {_percentile(sorted_all, 95):.2f} / {sorted_all[-1]:.2f} ms")
        print(f"  load_turn_context @ peak  : {load_ms:.2f} ms (40 windowed memories + 20 events)")
        print(f"  FTS5 deep search (turn 1) : {fts_ms:.2f} ms")
        print(f"  Rollback ({turns} -> {rollback_target_turn}) : {rb_ms:.2f} ms")
        print(f"  SQLite DB size @ peak     : {db_size_mb:.2f} MB")
        print(f"  PRAGMA integrity_check    : {integrity}")
        print("=" * 68)
    return 0


def main(argv: list[str] | None = None) -> int:
    _configure_utf8()
    parser = argparse.ArgumentParser(
        description="Run opt-in long-campaign stress soak benchmark for SimWorld."
    )
    parser.add_argument("--turns", type=int, default=1000, help="Number of turns (default: 1000).")
    parser.add_argument(
        "--snapshot-interval",
        type=int,
        default=5,
        help="Snapshot interval matching default world setting (default: 5).",
    )
    args = parser.parse_args(argv)
    return run_stress_soak(turns=args.turns, snapshot_interval=args.snapshot_interval)


if __name__ == "__main__":
    raise SystemExit(main())
