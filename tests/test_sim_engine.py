"""Comprehensive unit & integration tests for SimWorld core engine, Auto-GC, and MCP stdio server."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

from sim_engine.db import (
    VALID_OUTCHAT_COMMANDS,
    InvalidItemError,
    NotFoundError,
    PermissionDeniedError,
    RevisionConflictError,
    SimEngineDB,
    T3GuardrailError,
    ValidationError,
)
from sim_engine.gc import run_auto_gc
from sim_engine.mcp_server import SimWorldMCPServer


class SimEngineTestSuite(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.worlds_dir = self.tmp_path / "worlds"
        self.db = SimEngineDB(worlds_dir=self.worlds_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # Scenario 1: Isolated per-conversation SQLite files + schema/WAL/FTS5
    # ------------------------------------------------------------------
    def test_01_isolated_conversations_create_independent_dbs(self) -> None:
        conv_a = str(uuid.uuid4())
        conv_b = str(uuid.uuid4())

        init_a = self.db.init_sim_session(
            conversation_id=conv_a,
            world_name="World Alpha",
            initial_entities=[
                {
                    "entity_id": "ent_alpha",
                    "name": "Alpha Unit",
                    "entity_kind": "machine",
                    "location_ref": "sector_1",
                    "state": {"battery": 100},
                }
            ],
        )
        init_b = self.db.init_sim_session(
            conversation_id=conv_b,
            world_name="World Beta",
            initial_entities=[
                {
                    "entity_id": "ent_beta",
                    "name": "Beta Consciousness",
                    "entity_kind": "consciousness",
                    "location_ref": "astral_plane",
                    "state": {"coherence": 0.9},
                }
            ],
        )

        path_a = Path(init_a["db_path"])
        path_b = Path(init_b["db_path"])
        self.assertTrue(path_a.exists())
        self.assertTrue(path_b.exists())
        self.assertNotEqual(path_a, path_b)
        self.assertEqual(path_a.name, f"{conv_a}.db")
        self.assertEqual(path_b.name, f"{conv_b}.db")

        # Verify WAL mode and all required tables exist
        conn = sqlite3.connect(str(path_a))
        try:
            journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            self.assertEqual(journal_mode.lower(), "wal")
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            expected_tables = {
                "worlds",
                "world_rules",
                "revisions",
                "outchat_audit_log",
                "entities",
                "user_session_state",
                "permissions",
                "items_and_resources",
                "memories_and_knowledge",
                "memories_fts",
                "relationships",
                "sim_events",
                "events_fts",
                "active_threads",
            }
            self.assertTrue(expected_tables.issubset(tables))
        finally:
            conn.close()

        # Verify strict data separation across conversations
        ctx_a = self.db.load_turn_context(conversation_id=conv_a)
        ctx_b = self.db.load_turn_context(conversation_id=conv_b)
        self.assertEqual([e["entity_id"] for e in ctx_a["entities"]], ["ent_alpha"])
        self.assertEqual([e["entity_id"] for e in ctx_b["entities"]], ["ent_beta"])
        self.assertEqual(ctx_a["world"]["name"], "World Alpha")
        self.assertEqual(ctx_b["world"]["name"], "World Beta")

    # ------------------------------------------------------------------
    # Scenario 2: T3 meta cutoff frozen + hard rejection of Out-chat execution
    # ------------------------------------------------------------------
    def test_02_t3_freezes_meta_cutoff_and_blocks_outchat_execution(self) -> None:
        conv_id = str(uuid.uuid4())
        self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="T3 Sandbox",
            initial_entities=[
                {"entity_id": "ent_host", "name": "Kael", "location_ref": "hall"}
            ],
        )

        # Enter T3 possession via Out-chat -> freezes implanted_meta_cutoff_revision
        t3_start = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "ent_host", "possession_mode": "T3"},
            summary="Start T3 possession on Kael",
        )
        frozen_cutoff = t3_start["user_session_state"]["implanted_meta_cutoff_revision"]
        self.assertEqual(frozen_cutoff, t3_start["revision_id"])
        self.assertEqual(t3_start["user_session_state"]["possession_mode"], "T3")

        # Subsequent Out-chat command must NOT advance implanted_meta_cutoff_revision
        later_outchat = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="add_memory",
            payload={
                "owner_entity_id": "ent_host",
                "record_type": "knowledge",
                "content": "Post-cutoff secret outchat meta directive",
                "source_basis": "outchat_meta",
                "tags": ["meta"],
            },
            summary="Later outchat meta note after T3 cutoff",
        )
        self.assertEqual(
            later_outchat["user_session_state"]["implanted_meta_cutoff_revision"],
            frozen_cutoff,
        )
        head_before_violation = later_outchat["revision_id"]

        # load_turn_context should flag T3_HOST_ACTIVE and hide post-cutoff meta memory
        ctx = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_host"]
        )
        alert_codes = {a["code"] for a in ctx["active_rule_alerts"]}
        self.assertIn("T3_HOST_ACTIVE", alert_codes)
        self.assertEqual(ctx["memories_by_entity"]["ent_host"], [])

        # Attempt 1: T3 host tries to commit a Sim turn with executes_outchat_command=True
        with self.assertRaises(T3GuardrailError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head_before_violation,
                actor_entity_id="ent_host",
                executes_outchat_command=True,
                summary="T3 host tries to execute Out-chat",
            )

        # Attempt 2: T3 host tries to record an event with cause_source='outchat'
        with self.assertRaises(T3GuardrailError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head_before_violation,
                actor_entity_id="ent_host",
                events=[
                    {
                        "summary": "Host invokes admin override",
                        "actor_entity_ids": ["ent_host"],
                        "cause_source": "outchat",
                    }
                ],
            )

        # Attempt 3: T3 host passes outchat_commands list
        with self.assertRaises(T3GuardrailError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head_before_violation,
                actor_entity_id="ent_host",
                outchat_commands=[{"command": "spawn_gold"}],
            )

        # Verify active_head never moved after all 3 rejected attempts (ACID)
        ctx_after = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_host"]
        )
        self.assertEqual(ctx_after["active_head_revision_id"], head_before_violation)

        # Normal in-world Sim-chat turn by T3 host still works cleanly
        ok_turn = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head_before_violation,
            actor_entity_id="ent_host",
            events=[
                {
                    "summary": "Kael walks across the hall",
                    "actor_entity_ids": ["ent_host"],
                    "cause_source": "sim_action",
                }
            ],
        )
        self.assertNotEqual(ok_turn["revision_id"], head_before_violation)

    # ------------------------------------------------------------------
    # Scenario 3: T4 detach erases in-window memories, preserves physical state
    # ------------------------------------------------------------------
    def test_03_t4_detach_erases_window_memories_keeps_physical_effects(self) -> None:
        conv_id = str(uuid.uuid4())
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="T4 World",
            initial_entities=[
                {"entity_id": "ent_host", "name": "Linh", "location_ref": "lobby"}
            ],
            initial_items=[
                {
                    "item_id": "item_key",
                    "name": "Silver Key",
                    "owner_or_holder": None,
                    "location_ref": "vault",
                    "operational_state": "operational",
                }
            ],
        )

        # Memory created BEFORE T4 possession must survive T4 detach
        pre_turn = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=init["active_head_revision_id"],
            memories=[
                {
                    "memory_id": "mem_before_t4",
                    "owner_entity_id": "ent_host",
                    "record_type": "memory",
                    "content": "Linh remembers drinking tea in the lobby",
                    "source_basis": "direct_experience",
                }
            ],
        )

        # Start T4 possession
        t4_start = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "ent_host", "possession_mode": "T4"},
            expected_parent_revision=pre_turn["revision_id"],
        )
        ctx_during = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_host"]
        )
        self.assertIn(
            "T4_POSSESSION_ACTIVE", {a["code"] for a in ctx_during["active_rule_alerts"]}
        )

        # During T4 possession: gain memories + take physical item + move + create consequence
        t4_turn = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=t4_start["revision_id"],
            entity_updates=[
                {
                    "entity_id": "ent_host",
                    "location_ref": "vault",
                    "state_patch": {"scar_on_hand": True},
                }
            ],
            item_updates=[
                {
                    "item_id": "item_key",
                    "owner_or_holder": "ent_host",
                    "location_ref": "vault",
                }
            ],
            memories=[
                {
                    "memory_id": "mem_during_t4_1",
                    "owner_entity_id": "ent_host",
                    "record_type": "memory",
                    "content": "Secret passcode alpha-seven unlocked the vault door",
                    "source_basis": "direct_experience",
                },
                {
                    "memory_id": "mem_during_t4_2",
                    "owner_entity_id": "ent_host",
                    "record_type": "knowledge",
                    "content": "Hidden ledger location inside vault ceiling",
                    "source_basis": "direct_observation",
                },
            ],
            events=[
                {
                    "summary": "Linh broke the vault seal and took Silver Key",
                    "actor_entity_ids": ["ent_host"],
                    "location_ref": "vault",
                    "cause_source": "sim_action",
                }
            ],
            thread_updates=[
                {
                    "thread_id": "thr_alarm",
                    "thread_kind": "pending_consequence",
                    "title": "Vault alarm triggered",
                    "description": "Guards are heading to the vault.",
                    "related_entity_ids": ["ent_host"],
                }
            ],
        )

        # Detach from T4
        detach = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="detach_possession",
            payload={"return_mode": "observer"},
            expected_parent_revision=t4_turn["revision_id"],
        )
        self.assertEqual(
            set(detach["applied"]["t4_erased_memory_ids"]),
            {"mem_during_t4_1", "mem_during_t4_2"},
        )

        # Verify DB visibility_status directly
        conn = sqlite3.connect(str(self.db.get_db_path(conv_id)))
        try:
            vis = dict(
                conn.execute(
                    "SELECT memory_id, visibility_status FROM memories_and_knowledge"
                ).fetchall()
            )
            self.assertEqual(vis["mem_before_t4"], "active")
            self.assertEqual(vis["mem_during_t4_1"], "erased_by_T4_detach")
            self.assertEqual(vis["mem_during_t4_2"], "erased_by_T4_detach")
        finally:
            conn.close()

        # Verify load_turn_context hides erased memories, keeps pre-T4 memory + physical items/state/threads
        ctx_after = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_host"]
        )
        mem_ids = [m["memory_id"] for m in ctx_after["memories_by_entity"]["ent_host"]]
        self.assertEqual(mem_ids, ["mem_before_t4"])
        self.assertIn(
            "T4_DETACH_MEMORY_GAP", {a["code"] for a in ctx_after["active_rule_alerts"]}
        )

        # Physical consequences remain intact
        host = ctx_after["entities"][0]
        self.assertEqual(host["location_ref"], "vault")
        self.assertTrue(host["state"]["scar_on_hand"])
        self.assertEqual(ctx_after["items_and_resources"][0]["owner_or_holder"], "ent_host")
        self.assertEqual(
            [t["thread_id"] for t in ctx_after["active_threads"]], ["thr_alarm"]
        )

        # FTS5 must not return erased memories, while still returning pre-T4 memory and physical event
        search_erased = self.db.search_world_records(
            conversation_id=conv_id, query="passcode"
        )
        self.assertEqual(search_erased["memories"], [])
        search_before = self.db.search_world_records(
            conversation_id=conv_id, query="tea"
        )
        self.assertEqual([m["memory_id"] for m in search_before["memories"]], ["mem_before_t4"])
        search_event = self.db.search_world_records(
            conversation_id=conv_id, query="vault seal"
        )
        self.assertEqual(len(search_event["events"]), 1)

    # ------------------------------------------------------------------
    # Scenario 4: Sim-chat world_rules gating via sim_reality_edit_granted
    # ------------------------------------------------------------------
    def test_04_rule_edits_require_sim_reality_edit_granted_permission(self) -> None:
        conv_id = str(uuid.uuid4())
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="Lawful Realm",
            initial_entities=[
                {"entity_id": "ent_mage", "name": "Archon", "location_ref": "tower"}
            ],
            initial_rules=[
                {
                    "rule_id": "rule_grav_v1",
                    "rule_key": "law_gravity",
                    "rule_kind": "world_law",
                    "priority_tier": 20,
                    "title": "Gravity Law",
                    "content": "Objects fall downward at 9.8 m/s^2.",
                }
            ],
        )
        head = init["active_head_revision_id"]

        # 1. Rejected with NO permission_id
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_mage",
                rule_updates=[
                    {
                        "rule_key": "law_gravity",
                        "rule_kind": "amendment",
                        "title": "Zero Gravity",
                        "content": "Gravity is disabled inside the tower.",
                    }
                ],
            )

        # 2. Rejected with a sim_only permission
        grant_sim_only = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="grant_permission",
            payload={
                "permission_id": "perm_sim_only",
                "holder_entity_id": "ent_mage",
                "target_scope": "world_rules",
                "domain_scope": "physics",
                "conditions": "inside tower",
                "limits": "1 use",
                "effective_layer": "sim_only",
            },
        )
        head = grant_sim_only["revision_id"]
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_mage",
                permission_id="perm_sim_only",
                rule_updates=[
                    {
                        "rule_key": "law_gravity",
                        "rule_kind": "amendment",
                        "title": "Zero Gravity",
                        "content": "Gravity is disabled inside the tower.",
                    }
                ],
            )

        # 3. Granted sim_reality_edit_granted via Out-chat -> Sim-chat rule + world state update SUCCEEDS
        grant_edit = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="grant_permission",
            payload={
                "permission_id": "perm_reality_grav",
                "holder_entity_id": "ent_mage",
                "target_scope": "rule:law_gravity",
                "domain_scope": "physics",
                "conditions": "only while holding Focus Staff",
                "limits": "local radius 100m",
                "effective_layer": "sim_reality_edit_granted",
            },
        )
        head = grant_edit["revision_id"]

        # Out-of-scope rule key must still be blocked
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_mage",
                permission_id="perm_reality_grav",
                rule_updates=[
                    {
                        "rule_key": "law_time",
                        "rule_kind": "amendment",
                        "content": "Time stops.",
                    }
                ],
            )

        # In-scope rule edit + world state update succeeds atomically
        commit_ok = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="ent_mage",
            permission_id="perm_reality_grav",
            rule_updates=[
                {
                    "rule_key": "law_gravity",
                    "rule_kind": "amendment",
                    "title": "Tower Zero Gravity Amendment",
                    "content": "Gravity is reduced to 0 inside the tower.",
                    "scope": {"domain": "physics", "location": "tower"},
                }
            ],
            entity_updates=[
                {
                    "entity_id": "ent_mage",
                    "state_patch": {"levitating": True},
                }
            ],
            events=[
                {
                    "summary": "Archon rewrote local gravity inside the tower",
                    "actor_entity_ids": ["ent_mage"],
                    "cause_source": "sim_action",
                }
            ],
        )
        self.assertEqual(len(commit_ok["applied"]["rules"]), 1)

        ctx = self.db.load_turn_context(
            conversation_id=conv_id,
            active_entity_ids=["ent_mage"],
            include_inactive_rules=True,
        )
        rules_by_ver = {r["rule_version"]: r for r in ctx["world_rules"]}
        self.assertEqual(rules_by_ver[1]["status"], "superseded")
        self.assertEqual(rules_by_ver[2]["status"], "active")
        self.assertEqual(
            rules_by_ver[2]["granted_by_permission_id"], "perm_reality_grav"
        )
        self.assertTrue(ctx["entities"][0]["state"]["levitating"])

    # ------------------------------------------------------------------
    # Scenario 5: Invalid / non-existent / broken item usage rejection
    # ------------------------------------------------------------------
    def test_05_nonexistent_or_broken_item_usage_rejected(self) -> None:
        conv_id = str(uuid.uuid4())
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="Inventory Check World",
            initial_entities=[
                {"entity_id": "ent_hero", "name": "Ari", "location_ref": "camp"}
            ],
            initial_items=[
                {
                    "item_id": "item_broken_radio",
                    "name": "Broken Radio",
                    "owner_or_holder": "ent_hero",
                    "location_ref": "camp",
                    "operational_state": "broken",
                    "quantity": 1,
                },
                {
                    "item_id": "item_flare",
                    "name": "Signal Flare",
                    "owner_or_holder": "ent_hero",
                    "location_ref": "camp",
                    "operational_state": "operational",
                    "quantity": 1,
                },
            ],
        )
        head = init["active_head_revision_id"]

        # 1. Non-existent item rejected with clear error
        with self.assertRaises(InvalidItemError) as ctx_missing:
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                item_usages=[{"item_id": "item_ghost_sword", "consume_quantity": 1}],
            )
        self.assertIn("does not exist", ctx_missing.exception.message)

        # 2. Broken item rejected with clear error mentioning operational_state
        with self.assertRaises(InvalidItemError) as ctx_broken:
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                item_usages=[{"item_id": "item_broken_radio", "consume_quantity": 1}],
            )
        self.assertIn("broken", ctx_broken.exception.message)
        self.assertIn("operational", ctx_broken.exception.message)

        # Head unchanged after failures
        self.assertEqual(
            self.db.load_turn_context(conversation_id=conv_id)[
                "active_head_revision_id"
            ],
            head,
        )

        # 3. Operational item consumes cleanly and becomes depleted; 2nd use fails
        use_ok = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            item_usages=[{"item_id": "item_flare", "consume_quantity": 1}],
        )
        self.assertEqual(
            use_ok["applied"]["item_usages"][0]["operational_state"], "depleted"
        )
        with self.assertRaises(InvalidItemError) as ctx_depleted:
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=use_ok["revision_id"],
                item_usages=[{"item_id": "item_flare", "consume_quantity": 1}],
            )
        self.assertIn("depleted", ctx_depleted.exception.message)

    # ------------------------------------------------------------------
    # Scenario 6: Rollback hides pruned branch from Context & FTS5,
    # preserves outchat_audit_log, and honors selective paradox_grants
    # ------------------------------------------------------------------
    def test_06_rollback_hides_pruned_branch_keeps_audit_and_paradox_grants(
        self,
    ) -> None:
        conv_id = str(uuid.uuid4())
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="Chrono Station",
            initial_entities=[
                {"entity_id": "ent_alice", "name": "Alice", "location_ref": "bridge"},
                {"entity_id": "ent_bob", "name": "Bob", "location_ref": "bridge"},
            ],
        )

        # Turn 1 (checkpoint we will roll back to)
        rev1 = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=init["active_head_revision_id"],
            summary="Stable orbit before anomaly",
            memories=[
                {
                    "memory_id": "mem_r1_alice",
                    "owner_entity_id": "ent_alice",
                    "record_type": "memory",
                    "content": "Station orbit stabilized at sector zero",
                    "source_basis": "direct_experience",
                },
                {
                    "memory_id": "mem_r1_bob",
                    "owner_entity_id": "ent_bob",
                    "record_type": "memory",
                    "content": "Telemetry green on bridge console",
                    "source_basis": "direct_experience",
                },
            ],
            events=[
                {
                    "event_id": "evt_r1",
                    "summary": "Routine bridge shift began peacefully",
                    "actor_entity_ids": ["ent_alice", "ent_bob"],
                    "cause_source": "sim_action",
                }
            ],
        )

        # Out-chat premise added before Turn 2 (also check audit log survival)
        out_cmd = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="set_outchat_premise",
            payload={
                "rule_key": "premise_reactor",
                "title": "Unstable Core",
                "content": "Reactor core resonates when shielded.",
            },
            expected_parent_revision=rev1["revision_id"],
        )

        # Turn 2 (timeline branch that will be pruned by rollback)
        rev2 = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=out_cmd["revision_id"],
            summary="Reactor meltdown branch",
            entity_updates=[
                {"entity_id": "ent_alice", "location_ref": "escape_pod"},
            ],
            memories=[
                {
                    "memory_id": "mem_r2_alice",
                    "owner_entity_id": "ent_alice",
                    "record_type": "memory",
                    "content": "Saw the crimson monolith emerge during meltdown",
                    "source_basis": "direct_experience",
                },
                {
                    "memory_id": "mem_r2_bob",
                    "owner_entity_id": "ent_bob",
                    "record_type": "memory",
                    "content": "Heard the crimson monolith alarm before blackout",
                    "source_basis": "direct_experience",
                },
            ],
            events=[
                {
                    "event_id": "evt_r2",
                    "summary": "Catastrophic reactor meltdown destroyed deck four",
                    "actor_entity_ids": ["ent_alice", "ent_bob"],
                    "cause_source": "logical_consequence",
                }
            ],
            thread_updates=[
                {
                    "thread_id": "thr_meltdown",
                    "thread_kind": "pending_consequence",
                    "title": "Escape pod drifting",
                }
            ],
        )

        # Rollback to rev1, granting paradox visibility ONLY to ent_alice
        rb = self.db.rollback_to_revision(
            conversation_id=conv_id,
            target_revision_id=rev1["revision_id"],
            reason="Rewind catastrophic meltdown",
            paradox_grants=["ent_alice"],
        )
        self.assertEqual(rb["active_head_revision_id"], rev1["revision_id"])
        self.assertEqual(
            set(rb["pruned_revision_ids"]), {out_cmd["revision_id"], rev2["revision_id"]}
        )
        self.assertEqual(rb["paradox_granted_memories"], {"ent_alice": ["mem_r2_alice"]})

        # 1. Context check: Alice restored to bridge, pruned event/thread gone, ONLY Alice has paradox memory
        ctx = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_alice", "ent_bob"]
        )
        self.assertEqual(ctx["active_head_revision_id"], rev1["revision_id"])
        ent_map = {e["entity_id"]: e for e in ctx["entities"]}
        self.assertEqual(ent_map["ent_alice"]["location_ref"], "bridge")
        self.assertEqual([e["event_id"] for e in ctx["recent_events"]], ["evt_r1"])
        self.assertEqual(ctx["active_threads"], [])

        # Standard active memories exclude pruned branch for BOTH entities
        self.assertEqual(
            [m["memory_id"] for m in ctx["memories_by_entity"]["ent_alice"]],
            ["mem_r1_alice"],
        )
        self.assertEqual(
            [m["memory_id"] for m in ctx["memories_by_entity"]["ent_bob"]],
            ["mem_r1_bob"],
        )

        # Paradox memories visible ONLY to ent_alice, NEVER to ent_bob
        self.assertEqual(
            [m["memory_id"] for m in ctx["paradox_memories_by_entity"]["ent_alice"]],
            ["mem_r2_alice"],
        )
        self.assertTrue(
            ctx["paradox_memories_by_entity"]["ent_alice"][0]["is_paradox_memory"]
        )
        self.assertEqual(ctx["paradox_memories_by_entity"]["ent_bob"], [])
        self.assertIn(
            "PARADOX_MEMORY_ACTIVE", {a["code"] for a in ctx["active_rule_alerts"]}
        )

        # 2. FTS5 search must return ZERO pruned-branch hits by default
        fts_evt = self.db.search_world_records(
            conversation_id=conv_id, query="meltdown"
        )
        self.assertEqual(fts_evt["events"], [])
        self.assertEqual(fts_evt["memories"], [])

        fts_mem = self.db.search_world_records(
            conversation_id=conv_id, query="crimson monolith"
        )
        self.assertEqual(fts_mem["memories"], [])
        self.assertEqual(fts_mem["paradox_memories"], [])

        # Explicit paradox search works ONLY for ent_alice, NOT ent_bob
        paradox_alice = self.db.search_world_records(
            conversation_id=conv_id,
            query="crimson monolith",
            owner_entity_id="ent_alice",
            include_paradox=True,
        )
        self.assertEqual(
            [m["memory_id"] for m in paradox_alice["paradox_memories"]],
            ["mem_r2_alice"],
        )
        paradox_bob = self.db.search_world_records(
            conversation_id=conv_id,
            query="crimson monolith",
            owner_entity_id="ent_bob",
            include_paradox=True,
        )
        self.assertEqual(paradox_bob["paradox_memories"], [])

        # Verify raw FTS5 tables contain zero pruned rows & audit log is immutable
        conn = sqlite3.connect(str(self.db.get_db_path(conv_id)))
        try:
            raw_mem_hits = conn.execute(
                "SELECT memory_id FROM memories_fts WHERE memories_fts MATCH 'monolith'"
            ).fetchall()
            raw_evt_hits = conn.execute(
                "SELECT event_id FROM events_fts WHERE events_fts MATCH 'meltdown'"
            ).fetchall()
            self.assertEqual(raw_mem_hits, [])
            self.assertEqual(raw_evt_hits, [])

            # Immutability trigger prevents deleting or updating outchat_audit_log
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM outchat_audit_log")
        finally:
            conn.close()

        # 3. inspect_revision_history retains ALL outchat_audit_log entries (init + premise + rollback)
        hist = self.db.inspect_revision_history(conversation_id=conv_id)
        audit_types = [a["command_type"] for a in hist["outchat_audit_log"]]
        self.assertEqual(
            audit_types, ["init_sim_session", "set_outchat_premise", "rollback"]
        )
        rev_statuses = {r["revision_id"]: r["status"] for r in hist["revisions"]}
        self.assertEqual(rev_statuses[rev1["revision_id"]], "active")
        self.assertEqual(rev_statuses[rev2["revision_id"]], "pruned_branch")

        # 4. Committing on new branch from rev1 succeeds while stale parent rev2 is rejected
        with self.assertRaises(RevisionConflictError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=rev2["revision_id"],
                summary="Stale branch commit",
            )
        new_branch_turn = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=rev1["revision_id"],
            summary="Alternate safe timeline",
        )
        self.assertEqual(new_branch_turn["branch_id"], rb["active_branch_id"])

    # ------------------------------------------------------------------
    # Scenario 7: Auto-GC dry_run, real deletion, and safety locks
    # ------------------------------------------------------------------
    def test_07_auto_gc_dry_run_execute_and_safety_locks(self) -> None:
        gc_worlds = self.tmp_path / "gc_worlds"
        gc_worlds.mkdir()
        brain_main = self.tmp_path / "brain_antigravity"
        brain_cli = self.tmp_path / "brain_cli"
        brain_main.mkdir()
        brain_cli.mkdir()

        uuid_live_main = str(uuid.uuid4())
        uuid_live_cli = str(uuid.uuid4())
        uuid_active_only = str(uuid.uuid4())
        uuid_orphan = str(uuid.uuid4())

        (brain_main / uuid_live_main).mkdir()
        (brain_cli / uuid_live_cli).mkdir()

        for uid in (uuid_live_main, uuid_live_cli, uuid_active_only, uuid_orphan):
            (gc_worlds / f"{uid}.db").write_bytes(b"sqlite-placeholder")
        # Sidecar WAL/SHM files for orphan
        (gc_worlds / f"{uuid_orphan}.db-wal").write_bytes(b"wal")
        (gc_worlds / f"{uuid_orphan}.db-shm").write_bytes(b"shm")
        # Non-UUID file that GC must never touch
        non_uuid_file = gc_worlds / "custom_world.db"
        non_uuid_file.write_bytes(b"keep-me")

        # 1. Dry run identifies orphan without deleting anything
        dry_report = run_auto_gc(
            worlds_dir=gc_worlds,
            brain_dirs=[brain_main, brain_cli],
            active_conversation_id=uuid_active_only,
            dry_run=True,
        )
        self.assertFalse(dry_report["aborted"])
        self.assertEqual(
            dry_report["orphan_files"], [str(gc_worlds / f"{uuid_orphan}.db")]
        )
        self.assertEqual(dry_report["deleted_files"], [])
        self.assertTrue((gc_worlds / f"{uuid_orphan}.db").exists())
        self.assertEqual(dry_report["skipped_non_uuid_files"], [str(non_uuid_file)])

        # 2. Live execution deletes ONLY orphan + its WAL/SHM sidecars
        exec_report = run_auto_gc(
            worlds_dir=gc_worlds,
            brain_dirs=[brain_main, brain_cli],
            active_conversation_id=uuid_active_only,
            dry_run=False,
        )
        self.assertFalse(exec_report["aborted"])
        self.assertEqual(
            exec_report["deleted_files"], [str(gc_worlds / f"{uuid_orphan}.db")]
        )
        self.assertEqual(len(exec_report["deleted_sidecar_files"]), 2)
        self.assertFalse((gc_worlds / f"{uuid_orphan}.db").exists())
        self.assertFalse((gc_worlds / f"{uuid_orphan}.db-wal").exists())
        self.assertFalse((gc_worlds / f"{uuid_orphan}.db-shm").exists())
        self.assertTrue((gc_worlds / f"{uuid_live_main}.db").exists())
        self.assertTrue((gc_worlds / f"{uuid_live_cli}.db").exists())
        self.assertTrue((gc_worlds / f"{uuid_active_only}.db").exists())
        self.assertTrue(non_uuid_file.exists())

        # 3. Safety lock: empty brain directories abort and delete nothing
        empty_brain = self.tmp_path / "empty_brain"
        empty_brain.mkdir()
        safety_empty = run_auto_gc(
            worlds_dir=gc_worlds,
            brain_dirs=[empty_brain],
            dry_run=False,
        )
        self.assertTrue(safety_empty["aborted"])
        self.assertEqual(safety_empty["deleted_files"], [])
        self.assertTrue((gc_worlds / f"{uuid_live_main}.db").exists())

        # 4. Safety lock: missing brain directories abort and delete nothing
        safety_missing = run_auto_gc(
            worlds_dir=gc_worlds,
            brain_dirs=[self.tmp_path / "does_not_exist"],
            dry_run=False,
        )
        self.assertTrue(safety_missing["aborted"])
        self.assertEqual(safety_missing["deleted_files"], [])

    # ------------------------------------------------------------------
    # Scenario 8: MCP stdio protocol smoke-test via subprocess
    # ------------------------------------------------------------------
    def test_08_mcp_stdio_subprocess_smoke_test(self) -> None:
        conv_id = str(uuid.uuid4())
        repo_root = Path(__file__).resolve().parent.parent
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "sim_engine.mcp_server",
                "--worlds-dir",
                str(self.worlds_dir),
            ],
            cwd=str(repo_root),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        def send_msg(obj: dict) -> None:
            raw = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
            proc.stdin.write(raw)
            proc.stdin.flush()

        def read_resp() -> dict:
            line = proc.stdout.readline()
            self.assertTrue(line, "Expected JSON-RPC response line on stdout")
            parsed = json.loads(line.decode("utf-8"))
            self.assertEqual(parsed.get("jsonrpc"), "2.0")
            return parsed

        try:
            # 1. initialize (echo client protocolVersion)
            send_msg(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "unittest-client", "version": "1.0"},
                    },
                }
            )
            init_resp = read_resp()
            self.assertEqual(init_resp["id"], 1)
            self.assertEqual(init_resp["result"]["protocolVersion"], "2025-03-26")
            self.assertIn("tools", init_resp["result"]["capabilities"])

            # 2. notifications/initialized (must produce NO output)
            send_msg({"jsonrpc": "2.0", "method": "notifications/initialized"})

            # 3. tools/list (must expose exactly the 7 clean tools)
            send_msg({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            list_resp = read_resp()
            self.assertEqual(list_resp["id"], 2)
            tool_names = [t["name"] for t in list_resp["result"]["tools"]]
            self.assertEqual(
                tool_names,
                [
                    "init_sim_session",
                    "load_turn_context",
                    "commit_sim_turn",
                    "apply_outchat_command",
                    "rollback_to_revision",
                    "search_world_records",
                    "inspect_revision_history",
                ],
            )

            # 4. tools/call -> init_sim_session (with non-linear ontology + Out-chat premise)
            send_msg(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "init_sim_session",
                        "arguments": {
                            "conversation_id": conv_id,
                            "world_name": "Mobius Spiral",
                            "ontology_schema": {
                                "time_model": "nonlinear_loop",
                                "causality_model": "retrocausal",
                            },
                            "initial_rules": [
                                {
                                    "rule_key": "premise_loop",
                                    "rule_kind": "outchat_premise",
                                    "title": "Echoes Repeat",
                                    "content": "Every seventh hour folds back.",
                                }
                            ],
                            "initial_entities": [
                                {
                                    "entity_id": "ent_watchmaker",
                                    "name": "Watchmaker",
                                    "entity_kind": "concept",
                                    "location_ref": "clocktower",
                                }
                            ],
                        },
                    },
                }
            )
            call_init = read_resp()
            self.assertEqual(call_init["id"], 3)
            self.assertFalse(call_init["result"]["isError"])
            init_payload = json.loads(call_init["result"]["content"][0]["text"])
            self.assertTrue(init_payload["created"])
            self.assertEqual(init_payload["conversation_id"], conv_id)

            # 5. tools/call -> load_turn_context
            send_msg(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "load_turn_context",
                        "arguments": {
                            "conversation_id": conv_id,
                            "active_entity_ids": ["ent_watchmaker"],
                        },
                    },
                }
            )
            call_ctx = read_resp()
            self.assertEqual(call_ctx["id"], 4)
            self.assertFalse(call_ctx["result"]["isError"])
            ctx_payload = json.loads(call_ctx["result"]["content"][0]["text"])
            self.assertEqual(ctx_payload["world"]["name"], "Mobius Spiral")
            alert_codes = {a["code"] for a in ctx_payload["active_rule_alerts"]}
            self.assertIn("NONLINEAR_WORLD_ONTOLOGY", alert_codes)
            self.assertIn("OUTCHAT_PREMISE_ACTIVE", alert_codes)

            # Close stdin and verify clean exit with zero trailing garbage on stdout
            proc.stdin.close()
            trailing_stdout = proc.stdout.read()
            stderr_output = proc.stderr.read().decode("utf-8", errors="replace")
            exit_code = proc.wait(timeout=10)
            self.assertEqual(exit_code, 0, f"Unexpected stderr: {stderr_output}")
            self.assertEqual(
                trailing_stdout, b"", f"Unexpected extra stdout bytes: {trailing_stdout!r}"
            )
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            proc.stdout.close()
            proc.stderr.close()

    # ------------------------------------------------------------------
    # Extra Integrity Test: Strict per-owner memory isolation + periodic snapshots
    # ------------------------------------------------------------------
    def test_09_strict_owner_memory_isolation_and_periodic_snapshots(self) -> None:
        conv_id = str(uuid.uuid4())
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="Memory Isolation Test",
            snapshot_interval=2,
            initial_entities=[
                {"entity_id": "ent_a", "name": "A"},
                {"entity_id": "ent_b", "name": "B"},
            ],
        )
        head = init["active_head_revision_id"]
        t1 = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            memories=[
                {
                    "memory_id": "m_a",
                    "owner_entity_id": "ent_a",
                    "record_type": "memory",
                    "content": "A's private secret",
                    "source_basis": "direct_experience",
                },
                {
                    "memory_id": "m_b",
                    "owner_entity_id": "ent_b",
                    "record_type": "memory",
                    "content": "B's private secret",
                    "source_basis": "direct_experience",
                },
            ],
        )
        self.assertFalse(t1["snapshot_taken"])  # seq_no=1, interval=2
        t2 = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=t1["revision_id"],
            summary="Periodic snapshot tick",
        )
        self.assertTrue(t2["snapshot_taken"])  # seq_no=2, interval=2

        ctx_only_a = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_a"]
        )
        self.assertEqual(list(ctx_only_a["memories_by_entity"].keys()), ["ent_a"])
        self.assertEqual(
            [m["memory_id"] for m in ctx_only_a["memories_by_entity"]["ent_a"]], ["m_a"]
        )

    # ------------------------------------------------------------------
    # Scenario 10: Recursive Gemini Function Calling Schema validation
    # ------------------------------------------------------------------
    def test_10_mcp_tools_list_schemas_gemini_compliant(self) -> None:
        server = SimWorldMCPServer(db=self.db)
        req = json.dumps(
            {"jsonrpc": "2.0", "id": 100, "method": "tools/list", "params": {}}
        ).encode("utf-8")
        resp = server.handle_message(req)
        self.assertIsNotNone(resp)
        assert resp is not None
        tools = resp["result"]["tools"]
        self.assertEqual(len(tools), 7)

        valid_gemini_types = {
            "object",
            "array",
            "string",
            "integer",
            "number",
            "boolean",
        }
        forbidden_combinators = {
            "anyOf",
            "oneOf",
            "allOf",
            "not",
            "$ref",
            "additionalProperties",
        }
        visited_arrays: list[str] = []

        def validate_node(node: object, path: str) -> None:
            if isinstance(node, list):
                for idx, elem in enumerate(node):
                    validate_node(elem, f"{path}[{idx}]")
                return
            if not isinstance(node, dict):
                return

            for forbidden in forbidden_combinators:
                self.assertNotIn(
                    forbidden,
                    node,
                    f"Schema node at '{path}' uses unsupported Gemini combinator '{forbidden}'.",
                )

            node_type = node.get("type")
            if node_type is not None:
                self.assertIsInstance(
                    node_type,
                    str,
                    f"Schema 'type' at '{path}' must be a single string, got {node_type!r}.",
                )
                self.assertIn(
                    node_type,
                    valid_gemini_types,
                    f"Schema 'type' at '{path}' is invalid for Gemini: {node_type!r}.",
                )

            if node_type == "array":
                visited_arrays.append(path)
                self.assertIn(
                    "items",
                    node,
                    f"Array schema at '{path}' is missing required 'items' field.",
                )
                items = node["items"]
                self.assertIsInstance(
                    items,
                    dict,
                    f"Array 'items' at '{path}' must be a schema object, got {type(items).__name__}.",
                )
                self.assertIn(
                    "type",
                    items,
                    f"Array 'items' at '{path}' must declare a valid 'type'.",
                )
                self.assertIn(
                    items["type"],
                    valid_gemini_types,
                    f"Array 'items.type' at '{path}' is invalid for Gemini: {items['type']!r}.",
                )
                validate_node(items, f"{path}.items")

            props = node.get("properties")
            if props is not None:
                self.assertIsInstance(
                    props,
                    dict,
                    f"'properties' at '{path}' must be an object.",
                )
                for prop_name, prop_schema in props.items():
                    validate_node(prop_schema, f"{path}.properties.{prop_name}")

            req_fields = node.get("required")
            if req_fields is not None:
                self.assertIsInstance(req_fields, list)
                for field_name in req_fields:
                    self.assertIsInstance(field_name, str)
                    if isinstance(props, dict):
                        self.assertIn(
                            field_name,
                            props,
                            f"Required field '{field_name}' at '{path}' missing from properties.",
                        )

            for key, value in node.items():
                if key in ("items", "properties", "required", "enum"):
                    continue
                if isinstance(value, (dict, list)):
                    validate_node(value, f"{path}.{key}")

        for tool in tools:
            tool_name = tool["name"]
            schema = tool.get("inputSchema")
            self.assertIsInstance(schema, dict, f"Tool '{tool_name}' missing inputSchema.")
            self.assertEqual(schema.get("type"), "object")
            validate_node(schema, f"{tool_name}.inputSchema")

        # Confirm key top-level and nested arrays were audited and validated
        for expected_array_path in (
            "init_sim_session.inputSchema.properties.initial_rules",
            "init_sim_session.inputSchema.properties.initial_entities",
            "init_sim_session.inputSchema.properties.initial_items",
            "init_sim_session.inputSchema.properties.initial_threads",
            "load_turn_context.inputSchema.properties.active_entity_ids",
            "commit_sim_turn.inputSchema.properties.events",
            "commit_sim_turn.inputSchema.properties.memories",
            "commit_sim_turn.inputSchema.properties.thread_updates",
            "rollback_to_revision.inputSchema.properties.paradox_grants",
            "rollback_to_revision.inputSchema.properties.paradox_grants.items.properties.memory_ids",
            "rollback_to_revision.inputSchema.properties.paradox_grants.items.properties.revision_ids",
        ):
            self.assertIn(expected_array_path, visited_arrays)
        self.assertGreaterEqual(len(visited_arrays), 18)

        # Verify 1-to-1 alignment between mcp_server schemas and db.py enums/fields
        tools_by_name = {t["name"]: t for t in tools}

        outchat_tool = tools_by_name["apply_outchat_command"]
        outchat_bytes = len(json.dumps(outchat_tool, ensure_ascii=False).encode("utf-8"))
        self.assertLessEqual(
            outchat_bytes,
            10240,
            f"apply_outchat_command schema should stay compact (<= 10 KB), got {outchat_bytes} bytes.",
        )
        outchat_props = outchat_tool["inputSchema"]["properties"]
        self.assertEqual(
            outchat_props["command_type"].get("enum"),
            sorted(VALID_OUTCHAT_COMMANDS),
        )
        self.assertIn("host_entity_id", outchat_props["payload"]["properties"])
        self.assertEqual(
            outchat_props["payload"]["properties"]["possession_mode"]["enum"],
            ["T1", "T2", "T3", "T4"],
        )

        init_props = tools_by_name["init_sim_session"]["inputSchema"]["properties"]
        self.assertEqual(init_props["initial_mode"]["enum"], ["admin", "observer"])
        for arr_key in (
            "initial_rules",
            "initial_entities",
            "initial_items",
            "initial_threads",
        ):
            self.assertTrue(
                init_props[arr_key]["items"].get("properties"),
                f"init_sim_session.{arr_key}.items must declare explicit properties.",
            )

        commit_props = tools_by_name["commit_sim_turn"]["inputSchema"]["properties"]
        for arr_key in (
            "entity_updates",
            "item_updates",
            "item_usages",
            "item_consumptions",
            "memories",
            "relationships",
            "events",
            "thread_updates",
            "rule_updates",
        ):
            self.assertTrue(
                commit_props[arr_key]["items"].get("properties"),
                f"commit_sim_turn.{arr_key}.items must declare explicit properties.",
            )

    # ------------------------------------------------------------------
    # Scenario 11: Fail-fast anti-silent-no-op in apply_outchat_command
    # ------------------------------------------------------------------
    def test_11_apply_outchat_command_rejects_invalid_empty_and_wrong_keys(
        self,
    ) -> None:
        conv_id = str(uuid.uuid4())
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="FailFast World",
            description="Original world description",
            initial_entities=[
                {
                    "entity_id": "ent_host",
                    "name": "Linh",
                    "location_ref": "lobby",
                    "state": {"hp": 100},
                }
            ],
            initial_items=[
                {
                    "item_id": "item_lamp",
                    "name": "Oil Lamp",
                    "location_ref": "lobby",
                }
            ],
        )
        initial_head = init["active_head_revision_id"]

        def get_counts() -> tuple[str, int, int]:
            hist = self.db.inspect_revision_history(conversation_id=conv_id)
            return (
                hist["active_head_revision_id"],
                len(hist["revisions"]),
                len(hist["outchat_audit_log"]),
            )

        self.assertEqual(get_counts(), (initial_head, 1, 1))

        # 1. Invalid command_type (including real-world 'set_possession') must raise ValueError
        #    and list valid commands without creating an empty revision
        for bad_cmd in ("set_possession", "enter_possession", "unknown_cmd", "", "   "):
            with self.assertRaises(ValueError) as cm:
                self.db.apply_outchat_command(
                    conversation_id=conv_id,
                    command_type=bad_cmd,
                    payload={"host_entity_id": "ent_host", "possession_mode": "T4"},
                )
            self.assertIsInstance(cm.exception, ValidationError)
            self.assertIn("start_possession", str(cm.exception))

        # Also verify MCP server returns structured isError=True (not -32603 or empty rev)
        server = SimWorldMCPServer(db=self.db)
        mcp_req = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 201,
                "method": "tools/call",
                "params": {
                    "name": "apply_outchat_command",
                    "arguments": {
                        "conversation_id": conv_id,
                        "command_type": "set_possession",
                        "payload": {
                            "host_entity_id": "ent_host",
                            "possession_mode": "T4",
                        },
                    },
                },
            }
        ).encode("utf-8")
        mcp_resp = server.handle_message(mcp_req)
        assert mcp_resp is not None
        self.assertTrue(mcp_resp["result"]["isError"])
        err_body = json.loads(mcp_resp["result"]["content"][0]["text"])
        self.assertEqual(err_body["error_code"], "VALIDATION_ERROR")
        self.assertIn("start_possession", err_body["message"])

        # Session must still be unchanged at initial_head with zero extra revisions
        self.assertEqual(get_counts(), (initial_head, 1, 1))
        ctx = self.db.load_turn_context(conversation_id=conv_id)
        self.assertEqual(ctx["user_session_state"]["mode"], "admin")

        # 2. Empty payload={} must fail for every state/entity/rule/item/world/batch command
        for cmd in sorted(VALID_OUTCHAT_COMMANDS - {"detach_possession"}):
            with self.assertRaises(ValueError, msg=f"Empty payload should fail for {cmd}"):
                self.db.apply_outchat_command(
                    conversation_id=conv_id,
                    command_type=cmd,
                    payload={},
                )

        # 3. detach_possession when NOT currently possessing must fail
        with self.assertRaises(ValueError):
            self.db.apply_outchat_command(
                conversation_id=conv_id,
                command_type="detach_possession",
                payload={"return_mode": "observer"},
            )

        # 4. Wrong/unknown payload keys & silent no-op payloads must fail
        bad_calls: list[tuple[str, dict]] = [
            ("start_possession", {"entity_id": "ent_host", "tier": "T4"}),
            ("start_possession", {"host_entity_id": "ent_host", "possession_mode": "T9"}),
            (
                "set_session_state",
                {"host_entity_id": "ent_host", "possession_mode": "T4"},
            ),
            ("set_session_state", {"session_mode": "observer"}),
            ("set_session_state", {"mode": "admin"}),  # already admin -> no-op
            ("update_world", {"name": "Wrong Key"}),
            ("update_world", {"world_name": "FailFast World"}),  # identical -> no-op
            ("set_world_ontology", {"world_name": "Missing Ontology"}),
            ("edit_entity", {"entity_id": "ent_host", "location": "vault"}),
            ("edit_entity", {"entity_id": "ent_host"}),  # no fields
            ("edit_entity", {"entity_id": "ent_host", "location_ref": "lobby"}),  # identical -> no-op
            ("edit_item", {"item_id": "item_lamp", "owner": "ent_host"}),
            ("upsert_rule", {"key": "law_x", "text": "Wrong keys"}),
            ("revoke_rule", {"id": "rule_1"}),
            ("grant_permission", {"entity_id": "ent_host", "layer": "sim_only"}),
            ("batch_update", {"unknown_section": []}),
        ]
        for cmd, bad_payload in bad_calls:
            with self.assertRaises(
                ValueError, msg=f"Expected ValueError for {cmd} with {bad_payload}"
            ):
                self.db.apply_outchat_command(
                    conversation_id=conv_id,
                    command_type=cmd,
                    payload=bad_payload,
                )

        # Non-existent host_entity_id raises NotFoundError (not raw sqlite3.IntegrityError)
        with self.assertRaises(NotFoundError):
            self.db.apply_outchat_command(
                conversation_id=conv_id,
                command_type="start_possession",
                payload={"host_entity_id": "ent_ghost", "possession_mode": "T4"},
            )

        # Verify ZERO empty revisions or audit records were created by any rejected call!
        self.assertEqual(get_counts(), (initial_head, 1, 1))

        # 5. add_thread with 'description' must NOT overwrite worlds.description
        thr_res = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="add_thread",
            payload={
                "thread_id": "thr_note",
                "title": "Guard Patrol",
                "description": "Thread-only description",
            },
        )
        ctx_after_thr = self.db.load_turn_context(conversation_id=conv_id)
        self.assertEqual(ctx_after_thr["world"]["description"], "Original world description")
        self.assertFalse(thr_res["applied"]["world_updated"])

        # 6. Calling start_possession twice with identical host & mode -> 2nd call is a no-op and fails
        t4_res = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "ent_host", "possession_mode": "T4"},
        )
        self.assertTrue(t4_res["applied"]["session_updated"])
        counts_before_dup = get_counts()
        with self.assertRaises(ValueError):
            self.db.apply_outchat_command(
                conversation_id=conv_id,
                command_type="start_possession",
                payload={"host_entity_id": "ent_host", "possession_mode": "T4"},
            )
        self.assertEqual(get_counts(), counts_before_dup)

    # ------------------------------------------------------------------
    # Scenario 12: Unknown-key fail-fast across commit_sim_turn, rollback, init, search
    # ------------------------------------------------------------------
    def test_12_commit_sim_turn_rollback_and_other_tools_reject_unknown_keys(
        self,
    ) -> None:
        # init_sim_session rejects initial_mode='possessing' and unknown keys in initial records
        with self.assertRaises(ValueError):
            self.db.init_sim_session(
                conversation_id=str(uuid.uuid4()),
                initial_mode="possessing",
            )
        with self.assertRaises(ValueError):
            self.db.init_sim_session(
                conversation_id=str(uuid.uuid4()),
                initial_entities=[{"name": "Bad", "location": "room"}],
            )

        conv_id = str(uuid.uuid4())
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="Strict Keys World",
            initial_entities=[
                {"entity_id": "ent_a", "name": "Alice", "location_ref": "hall"},
                {"entity_id": "ent_b", "name": "Bob", "location_ref": "hall"},
            ],
            initial_items=[
                {
                    "item_id": "item_potion",
                    "name": "Elixir",
                    "owner_or_holder": "ent_a",
                    "quantity": 2,
                }
            ],
        )
        perm_res = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="grant_permission",
            payload={
                "permission_id": "perm_edit",
                "holder_entity_id": "ent_a",
                "target_scope": "*",
                "domain_scope": "*",
                "effective_layer": "sim_reality_edit_granted",
            },
        )
        head = perm_res["revision_id"]

        bad_commit_kwargs: list[tuple[dict, str]] = [
            ({"entity_updates": [{"entity_id": "ent_a", "location": "garden"}]}, "location_ref"),
            ({"item_updates": [{"item_id": "item_potion", "owner": "ent_b"}]}, "owner_or_holder"),
            ({"item_updates": [{"item_id": "item_potion", "operation": "destroy"}]}, "operation"),
            ({"item_usages": [{"item_id": "item_potion", "amount": 1}]}, "consume_quantity"),
            ({"item_consumptions": [{"item_id": "item_potion", "count": 1}]}, "consume_quantity"),
            ({"memories": [{"entity_id": "ent_a", "content": "hi"}]}, "owner_entity_id"),
            (
                {
                    "relationships": [
                        {
                            "source_entity_id": "ent_a",
                            "to_entity_id": "ent_b",
                            "relation_type": "ally",
                        }
                    ]
                },
                "from_entity_id",
            ),
            ({"events": [{"summary": "Walk", "actors": ["ent_a"]}]}, "actor_entity_ids"),
            ({"thread_updates": [{"title": "Plan", "kind": "entity_plan"}]}, "thread_kind"),
            (
                {
                    "actor_entity_id": "ent_a",
                    "permission_id": "perm_edit",
                    "rule_updates": [{"rule_key": "k1", "text": "Gravity off"}],
                },
                "content",
            ),
        ]
        for kwargs, expected_hint in bad_commit_kwargs:
            with self.assertRaises(ValueError) as cm:
                self.db.commit_sim_turn(
                    conversation_id=conv_id,
                    expected_parent_revision=head,
                    **kwargs,
                )
            self.assertIn(expected_hint, str(cm.exception))

        # Verify active_head never moved after all rejected commit_sim_turn calls
        self.assertEqual(
            self.db.load_turn_context(conversation_id=conv_id)["active_head_revision_id"],
            head,
        )

        # Create one turn to test rollback_to_revision paradox_grants validation
        t1 = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            memories=[
                {
                    "memory_id": "mem_rb_1",
                    "owner_entity_id": "ent_a",
                    "content": "Temporary timeline secret",
                    "source_basis": "direct_experience",
                }
            ],
        )
        for bad_grants in (
            [{"entity_id": "ent_a", "memory_id": "mem_rb_1"}],
            [{"entity_id": "ent_a", "scope": "all"}],
            [{"entity_id": "ent_a", "memory_ids": "mem_rb_1"}],
            [{"entity_id": "ent_a", "revision_ids": t1["revision_id"]}],
        ):
            with self.assertRaises(ValueError):
                self.db.rollback_to_revision(
                    conversation_id=conv_id,
                    target_revision_id=head,
                    paradox_grants=bad_grants,
                )

        # Head must still be t1 after rejected rollbacks
        self.assertEqual(
            self.db.load_turn_context(conversation_id=conv_id)["active_head_revision_id"],
            t1["revision_id"],
        )

        # search_world_records with include_paradox=True without owner_entity_id must fail
        with self.assertRaises(ValueError):
            self.db.search_world_records(
                conversation_id=conv_id,
                query="secret",
                include_paradox=True,
            )

    # ------------------------------------------------------------------
    # Scenario 13: Full E2E flow: create entity -> T4 -> memory -> T4 detach ->
    # T3 frozen cutoff -> rollback with paradox_grants
    # ------------------------------------------------------------------
    def test_13_e2e_entity_t4_detach_t3_cutoff_and_paradox_rollback(self) -> None:
        conv_id = str(uuid.uuid4())
        server = SimWorldMCPServer(db=self.db)
        req_counter = 0

        def call_tool(name: str, arguments: dict) -> dict:
            nonlocal req_counter
            req_counter += 1
            raw = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": req_counter,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
                ensure_ascii=False,
            ).encode("utf-8")
            resp = server.handle_message(raw)
            assert resp is not None
            self.assertNotIn("error", resp, f"Unexpected JSON-RPC error: {resp}")
            return resp["result"]

        # 1. Initialize world
        init_res = call_tool(
            "init_sim_session",
            {
                "conversation_id": conv_id,
                "world_name": "E2E Chronos",
                "initial_mode": "admin",
            },
        )
        self.assertFalse(init_res["isError"])
        head = init_res["structuredContent"]["active_head_revision_id"]

        # 2. Create entities & item via Out-chat
        e1 = call_tool(
            "apply_outchat_command",
            {
                "conversation_id": conv_id,
                "command_type": "create_entity",
                "payload": {
                    "entity_id": "ent_linh",
                    "name": "Linh",
                    "entity_kind": "biological",
                    "location_ref": "lobby",
                    "state": {"hp": 100},
                },
                "expected_parent_revision": head,
                "summary": "Create Linh",
            },
        )
        self.assertFalse(e1["isError"])
        head = e1["structuredContent"]["revision_id"]

        e2 = call_tool(
            "apply_outchat_command",
            {
                "conversation_id": conv_id,
                "command_type": "batch_update",
                "payload": {
                    "entity_updates": [
                        {
                            "entity_id": "ent_minh",
                            "name": "Minh",
                            "location_ref": "lobby",
                        }
                    ],
                    "item_updates": [
                        {
                            "item_id": "item_compass",
                            "name": "Brass Compass",
                            "location_ref": "vault",
                            "operational_state": "operational",
                        }
                    ],
                },
                "expected_parent_revision": head,
                "summary": "Create Minh and Brass Compass",
            },
        )
        self.assertFalse(e2["isError"])
        head = e2["structuredContent"]["revision_id"]

        # Pre-T4 memory (must survive T4 detach)
        pre_turn = call_tool(
            "commit_sim_turn",
            {
                "conversation_id": conv_id,
                "expected_parent_revision": head,
                "actor_entity_id": "ent_linh",
                "summary": "Linh drinks coffee in lobby",
                "memories": [
                    {
                        "memory_id": "mem_pre_t4",
                        "owner_entity_id": "ent_linh",
                        "record_type": "memory",
                        "content": "Linh drank bitter coffee in the lobby",
                        "source_basis": "direct_experience",
                    }
                ],
            },
        )
        self.assertFalse(pre_turn["isError"])
        head = pre_turn["structuredContent"]["revision_id"]

        # 3. Enter T4 possession
        t4_start = call_tool(
            "apply_outchat_command",
            {
                "conversation_id": conv_id,
                "command_type": "start_possession",
                "payload": {"host_entity_id": "ent_linh", "possession_mode": "T4"},
                "expected_parent_revision": head,
                "summary": "Start T4 possession on Linh",
            },
        )
        self.assertFalse(t4_start["isError"])
        t4_sess = t4_start["structuredContent"]["user_session_state"]
        self.assertEqual(t4_sess["mode"], "possessing")
        self.assertEqual(t4_sess["possession_mode"], "T4")
        self.assertEqual(t4_sess["host_entity_id"], "ent_linh")
        head = t4_start["structuredContent"]["revision_id"]

        # 4. Record memory + physical consequences during T4
        t4_turn = call_tool(
            "commit_sim_turn",
            {
                "conversation_id": conv_id,
                "expected_parent_revision": head,
                "actor_entity_id": "ent_linh",
                "summary": "Linh (T4) opens vault and takes Brass Compass",
                "entity_updates": [
                    {
                        "entity_id": "ent_linh",
                        "location_ref": "vault",
                        "state_patch": {"dust_on_coat": True},
                    }
                ],
                "item_updates": [
                    {
                        "item_id": "item_compass",
                        "owner_or_holder": "ent_linh",
                        "location_ref": "vault",
                    }
                ],
                "memories": [
                    {
                        "memory_id": "mem_t4_secret",
                        "owner_entity_id": "ent_linh",
                        "record_type": "memory",
                        "content": "Vault cipher omega-nine opened the hidden drawer",
                        "source_basis": "direct_experience",
                    }
                ],
                "events": [
                    {
                        "summary": "Linh unlocked vault and grabbed Brass Compass",
                        "actor_entity_ids": ["ent_linh"],
                        "location_ref": "vault",
                        "cause_source": "sim_action",
                    }
                ],
            },
        )
        self.assertFalse(t4_turn["isError"])
        head = t4_turn["structuredContent"]["revision_id"]

        # 5. Detach T4 -> erases mem_t4_secret, keeps mem_pre_t4 & physical consequences
        t4_detach = call_tool(
            "apply_outchat_command",
            {
                "conversation_id": conv_id,
                "command_type": "detach_possession",
                "payload": {"return_mode": "observer"},
                "expected_parent_revision": head,
                "summary": "Detach T4 from Linh",
            },
        )
        self.assertFalse(t4_detach["isError"])
        self.assertEqual(
            t4_detach["structuredContent"]["applied"]["t4_erased_memory_ids"],
            ["mem_t4_secret"],
        )
        self.assertEqual(
            t4_detach["structuredContent"]["user_session_state"]["mode"], "observer"
        )
        head = t4_detach["structuredContent"]["revision_id"]

        ctx_after_t4 = call_tool(
            "load_turn_context",
            {"conversation_id": conv_id, "active_entity_ids": ["ent_linh"]},
        )["structuredContent"]
        self.assertEqual(
            [m["memory_id"] for m in ctx_after_t4["memories_by_entity"]["ent_linh"]],
            ["mem_pre_t4"],
        )
        self.assertEqual(ctx_after_t4["entities"][0]["location_ref"], "vault")
        self.assertTrue(ctx_after_t4["entities"][0]["state"]["dust_on_coat"])
        self.assertEqual(
            ctx_after_t4["items_and_resources"][0]["owner_or_holder"], "ent_linh"
        )
        self.assertIn(
            "T4_DETACH_MEMORY_GAP",
            {a["code"] for a in ctx_after_t4["active_rule_alerts"]},
        )
        search_erased = call_tool(
            "search_world_records",
            {"conversation_id": conv_id, "query": "omega-nine"},
        )["structuredContent"]
        self.assertEqual(search_erased["memories"], [])

        # 6. Enter T3 possession -> freezes implanted_meta_cutoff_revision
        t3_start = call_tool(
            "apply_outchat_command",
            {
                "conversation_id": conv_id,
                "command_type": "start_possession",
                "payload": {"host_entity_id": "ent_linh", "possession_mode": "T3"},
                "expected_parent_revision": head,
                "summary": "Start T3 possession on Linh",
            },
        )
        self.assertFalse(t3_start["isError"])
        t3_checkpoint_rev = t3_start["structuredContent"]["revision_id"]
        self.assertEqual(
            t3_start["structuredContent"]["user_session_state"][
                "implanted_meta_cutoff_revision"
            ],
            t3_checkpoint_rev,
        )
        head = t3_checkpoint_rev

        # Post-cutoff outchat meta memory must NOT move cutoff and must stay hidden from T3 host
        post_meta = call_tool(
            "apply_outchat_command",
            {
                "conversation_id": conv_id,
                "command_type": "add_memory",
                "payload": {
                    "memory_id": "mem_post_t3_meta",
                    "owner_entity_id": "ent_linh",
                    "record_type": "knowledge",
                    "content": "Secret post-cutoff meta directive",
                    "source_basis": "outchat_meta",
                    "tags": ["meta"],
                },
                "expected_parent_revision": head,
                "summary": "Add post-cutoff meta note",
            },
        )
        self.assertFalse(post_meta["isError"])
        self.assertEqual(
            post_meta["structuredContent"]["user_session_state"][
                "implanted_meta_cutoff_revision"
            ],
            t3_checkpoint_rev,
        )
        head = post_meta["structuredContent"]["revision_id"]

        ctx_t3 = call_tool(
            "load_turn_context",
            {"conversation_id": conv_id, "active_entity_ids": ["ent_linh"]},
        )["structuredContent"]
        self.assertEqual(
            [m["memory_id"] for m in ctx_t3["memories_by_entity"]["ent_linh"]],
            ["mem_pre_t4"],
        )
        self.assertIn(
            "T3_HOST_ACTIVE", {a["code"] for a in ctx_t3["active_rule_alerts"]}
        )

        # T3 host cannot execute Out-chat commands in Sim-chat
        t3_blocked = call_tool(
            "commit_sim_turn",
            {
                "conversation_id": conv_id,
                "expected_parent_revision": head,
                "actor_entity_id": "ent_linh",
                "executes_outchat_command": True,
                "summary": "T3 host attempts Out-chat override",
            },
        )
        self.assertTrue(t3_blocked["isError"])
        self.assertEqual(
            t3_blocked["structuredContent"]["error_code"], "T3_OUTCHAT_FORBIDDEN"
        )

        # 7. Sim-chat turn on doomed branch -> then rollback to pre-doomed revision with paradox_grants
        rollback_target_rev = head
        doomed = call_tool(
            "commit_sim_turn",
            {
                "conversation_id": conv_id,
                "expected_parent_revision": head,
                "actor_entity_id": "ent_linh",
                "summary": "Temporal rift collapses the vault",
                "memories": [
                    {
                        "memory_id": "mem_paradox_linh",
                        "owner_entity_id": "ent_linh",
                        "record_type": "memory",
                        "content": "Linh witnessed the cobalt eclipse tear open the ceiling",
                        "source_basis": "direct_experience",
                    },
                    {
                        "memory_id": "mem_pruned_minh",
                        "owner_entity_id": "ent_minh",
                        "record_type": "memory",
                        "content": "Minh heard the cobalt eclipse siren from the lobby",
                        "source_basis": "direct_experience",
                    },
                ],
                "events": [
                    {
                        "summary": "Cobalt eclipse collapsed the vault roof",
                        "actor_entity_ids": ["ent_linh", "ent_minh"],
                        "location_ref": "vault",
                        "cause_source": "logical_consequence",
                    }
                ],
            },
        )
        self.assertFalse(doomed["isError"])

        rb = call_tool(
            "rollback_to_revision",
            {
                "conversation_id": conv_id,
                "target_revision_id": rollback_target_rev,
                "reason": "Rewind cobalt eclipse; preserve paradox memory for Linh only",
                "paradox_grants": [
                    {"entity_id": "ent_linh", "scope": "own_memories"}
                ],
            },
        )
        self.assertFalse(rb["isError"])
        rb_data = rb["structuredContent"]
        self.assertEqual(rb_data["active_head_revision_id"], rollback_target_rev)
        self.assertEqual(
            rb_data["paradox_granted_memories"], {"ent_linh": ["mem_paradox_linh"]}
        )

        # Verify post-rollback context, T3 cutoff preservation, paradox isolation, and audit log
        ctx_final = call_tool(
            "load_turn_context",
            {
                "conversation_id": conv_id,
                "active_entity_ids": ["ent_linh", "ent_minh"],
            },
        )["structuredContent"]
        self.assertEqual(ctx_final["active_head_revision_id"], rollback_target_rev)
        self.assertEqual(ctx_final["user_session_state"]["possession_mode"], "T3")
        self.assertEqual(
            ctx_final["user_session_state"]["implanted_meta_cutoff_revision"],
            t3_checkpoint_rev,
        )
        self.assertEqual(
            [m["memory_id"] for m in ctx_final["memories_by_entity"]["ent_linh"]],
            ["mem_pre_t4"],
        )
        self.assertEqual(
            [
                m["memory_id"]
                for m in ctx_final["paradox_memories_by_entity"]["ent_linh"]
            ],
            ["mem_paradox_linh"],
        )
        self.assertEqual(ctx_final["paradox_memories_by_entity"]["ent_minh"], [])

        # FTS5 excludes pruned memories by default; paradox search works ONLY for ent_linh
        default_search = call_tool(
            "search_world_records",
            {"conversation_id": conv_id, "query": "cobalt eclipse"},
        )["structuredContent"]
        self.assertEqual(default_search["memories"], [])
        self.assertEqual(default_search["events"], [])
        self.assertEqual(default_search["paradox_memories"], [])

        paradox_search_linh = call_tool(
            "search_world_records",
            {
                "conversation_id": conv_id,
                "query": "cobalt eclipse",
                "owner_entity_id": "ent_linh",
                "include_paradox": True,
            },
        )["structuredContent"]
        self.assertEqual(
            [m["memory_id"] for m in paradox_search_linh["paradox_memories"]],
            ["mem_paradox_linh"],
        )

        hist = call_tool(
            "inspect_revision_history", {"conversation_id": conv_id}
        )["structuredContent"]
        audit_cmds = [a["command_type"] for a in hist["outchat_audit_log"]]
        self.assertEqual(
            audit_cmds,
            [
                "init_sim_session",
                "create_entity",
                "batch_update",
                "start_possession",
                "detach_possession",
                "start_possession",
                "add_memory",
                "rollback",
            ],
        )

    # ------------------------------------------------------------------
    # Scenario 14: search_world_records enforces T3 meta cutoff freeze
    # ------------------------------------------------------------------
    def test_14_t3_search_world_records_hides_post_cutoff_meta_memories(self) -> None:
        conv_id = str(uuid.uuid4())
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="T3 Search Isolation",
            initial_entities=[
                {"entity_id": "ent_kael", "name": "Kael", "location_ref": "citadel"},
                {"entity_id": "ent_aria", "name": "Aria", "location_ref": "citadel"},
            ],
        )
        head = init["active_head_revision_id"]

        # Pre-cutoff meta memory for Kael MUST remain searchable under T3
        pre_meta = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="add_memory",
            payload={
                "memory_id": "mem_pre_meta",
                "owner_entity_id": "ent_kael",
                "record_type": "knowledge",
                "content": "Zephyr protocol pre-cutoff briefing",
                "source_basis": "outchat_meta",
                "tags": ["meta"],
            },
            expected_parent_revision=head,
        )
        # Start T3 possession on Kael -> freezes cutoff here
        t3_start = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "ent_kael", "possession_mode": "T3"},
            expected_parent_revision=pre_meta["revision_id"],
        )
        # Post-cutoff meta memories (both source_basis='outchat*' and tag='meta') must be hidden!
        post_meta_1 = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="add_memory",
            payload={
                "memory_id": "mem_post_meta_src",
                "owner_entity_id": "ent_kael",
                "record_type": "knowledge",
                "content": "Zephyr secret post-cutoff outchat directive alpha",
                "source_basis": "outchat_meta",
                "tags": [],
            },
            expected_parent_revision=t3_start["revision_id"],
        )
        post_meta_2 = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="add_memory",
            payload={
                "memory_id": "mem_post_meta_tag",
                "owner_entity_id": "ent_kael",
                "record_type": "knowledge",
                "content": "Zephyr secret post-cutoff tagged note beta",
                "source_basis": "direct_note",
                "tags": ["meta"],
            },
            expected_parent_revision=post_meta_1["revision_id"],
        )
        post_meta_aria = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="add_memory",
            payload={
                "memory_id": "mem_aria_note",
                "owner_entity_id": "ent_aria",
                "record_type": "knowledge",
                "content": "Zephyr chart noted by Aria",
                "source_basis": "outchat_meta",
                "tags": ["meta"],
            },
            expected_parent_revision=post_meta_2["revision_id"],
        )
        # Post-cutoff normal in-world memory for Kael + meta memory for Aria remain visible
        sim_turn = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=post_meta_aria["revision_id"],
            actor_entity_id="ent_kael",
            memories=[
                {
                    "memory_id": "mem_post_sim",
                    "owner_entity_id": "ent_kael",
                    "record_type": "memory",
                    "content": "Zephyr wind blew through the north gate",
                    "source_basis": "direct_experience",
                },
            ],
        )
        self.assertTrue(sim_turn["revision_id"])

        # Owner-scoped FTS5 search for T3 host must NOT leak post-cutoff meta memories
        res_kael = self.db.search_world_records(
            conversation_id=conv_id,
            query="Zephyr",
            record_scope="memories",
            owner_entity_id="ent_kael",
        )
        self.assertEqual(
            {m["memory_id"] for m in res_kael["memories"]},
            {"mem_pre_meta", "mem_post_sim"},
        )

        # Direct keyword hit only inside post-cutoff meta memory returns []
        res_secret = self.db.search_world_records(
            conversation_id=conv_id,
            query="directive",
            record_scope="memories",
            owner_entity_id="ent_kael",
        )
        self.assertEqual(res_secret["memories"], [])

        # World-wide search (owner_entity_id=None) also hides T3 host's post-cutoff meta memories
        res_all = self.db.search_world_records(
            conversation_id=conv_id,
            query="Zephyr",
            record_scope="memories",
        )
        self.assertEqual(
            {m["memory_id"] for m in res_all["memories"]},
            {"mem_pre_meta", "mem_post_sim", "mem_aria_note"},
        )

        # limit=1 still returns a visible memory even when hidden T3 memories match
        res_lim1 = self.db.search_world_records(
            conversation_id=conv_id,
            query="Zephyr",
            record_scope="memories",
            owner_entity_id="ent_kael",
            limit=1,
        )
        self.assertEqual(len(res_lim1["memories"]), 1)
        self.assertIn(
            res_lim1["memories"][0]["memory_id"], {"mem_pre_meta", "mem_post_sim"}
        )

    # ------------------------------------------------------------------
    # Scenario 15: Explicit None/null fields never write literal "None" + edge cases
    # ------------------------------------------------------------------
    def test_15_none_fields_never_stringify_and_edge_cases_fixed(self) -> None:
        conv_id = str(uuid.uuid4())
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name=None,  # type: ignore[arg-type]
            description=None,  # type: ignore[arg-type]
            initial_entities=[
                {
                    "entity_id": "ent_linh",
                    "name": "Linh",
                    "entity_kind": None,
                    "status": None,
                    "location_ref": None,
                }
            ],
            initial_items=[
                {
                    "item_id": "item_torch",
                    "name": "Torch",
                    "item_kind": None,
                    "location_ref": None,
                    "operational_state": None,
                    "quantity": None,
                }
            ],
        )
        self.assertEqual(init["world"]["name"], "Untitled World")
        self.assertEqual(init["world"]["description"], "")

        ctx0 = self.db.load_turn_context(conversation_id=conv_id)
        ent0 = ctx0["entities"][0]
        self.assertEqual(ent0["entity_kind"], "biological")
        self.assertEqual(ent0["status"], "active")
        self.assertEqual(ent0["location_ref"], "")
        item0 = ctx0["items_and_resources"][0]
        self.assertEqual(item0["item_kind"], "object")
        self.assertEqual(item0["operational_state"], "operational")
        self.assertEqual(item0["location_ref"], "")
        self.assertEqual(item0["quantity"], 1.0)

        # Updating existing entity/item with None optional fields must preserve existing values
        t1 = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=init["active_head_revision_id"],
            entity_updates=[
                {
                    "entity_id": "ent_linh",
                    "name": None,
                    "entity_kind": None,
                    "status": None,
                    "location_ref": None,
                    "state_patch": {"ready": True},
                }
            ],
            item_updates=[
                {
                    "item_id": "item_torch",
                    "name": None,
                    "location_ref": "hall",
                    "operational_state": None,
                    "quantity": None,
                }
            ],
            memories=[
                {
                    "memory_id": "mem_null_safe",
                    "owner_entity_id": "ent_linh",
                    "record_type": None,
                    "epistemic_status": None,
                    "source_basis": "direct_experience",
                    "tags": None,
                    "content": "Linh checked the torch",
                }
            ],
            events=[
                {
                    "summary": "Linh lit the torch",
                    "event_type": None,
                    "location_ref": None,
                    "cause_source": None,
                    "actor_entity_ids": None,
                }
            ],
            thread_updates=[
                {
                    "thread_id": "thr_1",
                    "title": "Explore hall",
                    "thread_kind": None,
                    "description": None,
                    "due_trigger": None,
                    "priority": None,
                    "related_entity_ids": None,
                    "status": None,
                }
            ],
        )
        ctx1 = self.db.load_turn_context(conversation_id=conv_id)
        self.assertEqual(ctx1["entities"][0]["name"], "Linh")
        self.assertEqual(ctx1["entities"][0]["entity_kind"], "biological")
        self.assertEqual(ctx1["entities"][0]["status"], "active")
        self.assertEqual(ctx1["entities"][0]["location_ref"], "")
        self.assertTrue(ctx1["entities"][0]["state"]["ready"])
        self.assertEqual(ctx1["items_and_resources"][0]["name"], "Torch")
        self.assertEqual(ctx1["items_and_resources"][0]["location_ref"], "hall")
        self.assertEqual(ctx1["items_and_resources"][0]["operational_state"], "operational")
        self.assertEqual(ctx1["memories_by_entity"]["ent_linh"][0]["source_basis"], "direct_experience")
        self.assertEqual(ctx1["recent_events"][0]["location_ref"], "")
        self.assertEqual(ctx1["recent_events"][0]["event_type"], "action")
        self.assertEqual(ctx1["active_threads"][0]["description"], "")
        self.assertEqual(ctx1["active_threads"][0]["due_trigger"], "")

        # Sim-chat memory with source_basis=None must be strictly rejected (§10 Wave 3),
        # while Out-chat add_memory with source_basis=None normalizes safely to "" (never "None")!
        with self.assertRaises(ValidationError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=t1["revision_id"],
                memories=[
                    {
                        "owner_entity_id": "ent_linh",
                        "source_basis": None,
                        "content": "Missing source basis in Sim-chat",
                    }
                ],
            )
        oc_null_mem = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="add_memory",
            payload={
                "memory_id": "mem_oc_null_safe",
                "owner_entity_id": "ent_linh",
                "source_basis": None,
                "content": "Out-chat seeded memory without explicit source_basis",
            },
            expected_parent_revision=t1["revision_id"],
        )
        t1 = oc_null_mem
        ctx_oc_null = self.db.load_turn_context(conversation_id=conv_id, active_entity_ids=["ent_linh"])
        oc_mem_row = next(
            m for m in ctx_oc_null["memories_by_entity"]["ent_linh"] if m["memory_id"] == "mem_oc_null_safe"
        )
        self.assertEqual(oc_mem_row["source_basis"], "")

        # Entity update containing ONLY None non-nullable fields must be rejected as empty patch
        with self.assertRaises(ValueError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=t1["revision_id"],
                entity_updates=[{"entity_id": "ent_linh", "location_ref": None}],
            )

        # Conflicting operation='upsert' + consume_quantity in item_updates must be rejected
        with self.assertRaises(ValueError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=t1["revision_id"],
                item_updates=[
                    {
                        "item_id": "item_torch",
                        "operation": "upsert",
                        "consume_quantity": 1,
                    }
                ],
            )

        # update_world with world_name=None preserves world name instead of writing "None"
        uw = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="update_world",
            payload={"world_name": None, "description": "Updated description"},
            expected_parent_revision=t1["revision_id"],
        )
        ctx_uw = self.db.load_turn_context(conversation_id=conv_id)
        self.assertEqual(ctx_uw["world"]["name"], "Untitled World")
        self.assertEqual(ctx_uw["world"]["description"], "Updated description")

        # set_outchat_premise with multiple rule_updates + create_thread=True creates a thread per rule
        prem = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="set_outchat_premise",
            payload={
                "rule_updates": [
                    {
                        "rule_key": "prem_a",
                        "title": "Premise Alpha",
                        "content": "Rain never stops in the city.",
                    },
                    {
                        "rule_key": "prem_b",
                        "title": "Premise Beta",
                        "content": "Clocks run backwards at midnight.",
                    },
                ],
                "create_thread": True,
                "priority": 5,
            },
            expected_parent_revision=uw["revision_id"],
        )
        self.assertEqual(len(prem["applied"]["rules"]), 2)
        self.assertEqual(len(prem["applied"]["threads"]), 2)
        ctx_prem = self.db.load_turn_context(conversation_id=conv_id)
        premise_titles = {
            t["title"]
            for t in ctx_prem["active_threads"]
            if t["thread_kind"] == "outchat_premise"
        }
        self.assertEqual(premise_titles, {"Premise Alpha", "Premise Beta"})

    # ------------------------------------------------------------------
    # Scenario 16: Auto-GC cleans orphaned runtime *.state.json safely
    # ------------------------------------------------------------------
    def test_16_auto_gc_cleans_orphan_runtime_state_files(self) -> None:
        gc_worlds = self.tmp_path / "gc_rt_worlds"
        gc_runtime = self.tmp_path / "gc_rt_runtime"
        gc_brain = self.tmp_path / "gc_rt_brain"
        gc_worlds.mkdir()
        gc_runtime.mkdir()
        gc_brain.mkdir()

        uid_live = str(uuid.uuid4())
        uid_active = str(uuid.uuid4())
        uid_orphan = str(uuid.uuid4())
        (gc_brain / uid_live).mkdir()

        for uid in (uid_live, uid_active, uid_orphan):
            (gc_runtime / f"{uid}.state.json").write_text("{}", encoding="utf-8")
        custom_state = gc_runtime / "manual_keep.state.json"
        custom_state.write_text("{}", encoding="utf-8")

        dry = run_auto_gc(
            worlds_dir=gc_worlds,
            runtime_dir=gc_runtime,
            brain_dirs=[gc_brain],
            active_conversation_id=uid_active,
            dry_run=True,
        )
        self.assertFalse(dry["aborted"])
        self.assertEqual(
            dry["orphan_runtime_files"], [str(gc_runtime / f"{uid_orphan}.state.json")]
        )
        self.assertEqual(dry["deleted_runtime_files"], [])
        self.assertTrue((gc_runtime / f"{uid_orphan}.state.json").exists())

        live = run_auto_gc(
            worlds_dir=gc_worlds,
            runtime_dir=gc_runtime,
            brain_dirs=[gc_brain],
            active_conversation_id=uid_active,
            dry_run=False,
        )
        self.assertFalse(live["aborted"])
        self.assertEqual(
            live["deleted_runtime_files"],
            [str(gc_runtime / f"{uid_orphan}.state.json")],
        )
        self.assertFalse((gc_runtime / f"{uid_orphan}.state.json").exists())
        self.assertTrue((gc_runtime / f"{uid_live}.state.json").exists())
        self.assertTrue((gc_runtime / f"{uid_active}.state.json").exists())
        self.assertTrue(custom_state.exists())

    # ------------------------------------------------------------------
    # Scenario 17: Detached T3 persistence & universal Sim stratification
    # ------------------------------------------------------------------
    def test_17_detached_t3_persistence_and_universal_sim_guardrails(self) -> None:
        conv_id = str(uuid.uuid4())
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="Stratification Hardening",
            initial_entities=[
                {"entity_id": "ent_host", "name": "Kael", "location_ref": "hall"},
                {"entity_id": "ent_other", "name": "Lyra", "location_ref": "hall"},
            ],
        )
        head = init["active_head_revision_id"]

        # Pre-cutoff meta memory for Kael
        pre_meta = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="add_memory",
            payload={
                "memory_id": "mem_pre_t3",
                "owner_entity_id": "ent_host",
                "record_type": "knowledge",
                "content": "Orion briefing implanted before T3 cutoff",
                "source_basis": "outchat_meta",
                "tags": ["meta"],
            },
            expected_parent_revision=head,
        )
        pre_t3_rev = pre_meta["revision_id"]

        # Start T3 -> auto-stamps host entity state with t3_implanted & cutoff revision
        t3_start = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "ent_host", "possession_mode": "T3"},
            expected_parent_revision=pre_t3_rev,
        )
        cutoff_rev = t3_start["revision_id"]
        ctx_during = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_host"]
        )
        host_state = ctx_during["entities"][0]["state"]
        self.assertTrue(host_state["t3_implanted"])
        self.assertEqual(host_state["t3_implanted_meta_cutoff_revision"], cutoff_rev)

        # Detach T3 -> return to observer; T3 lock & cutoff MUST persist on ent_host
        t3_detach = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="detach_possession",
            payload={"return_mode": "observer"},
            expected_parent_revision=cutoff_rev,
        )
        self.assertEqual(t3_detach["user_session_state"]["mode"], "observer")
        self.assertIsNone(t3_detach["user_session_state"]["possession_mode"])
        self.assertIsNone(t3_detach["user_session_state"]["implanted_meta_cutoff_revision"])
        head = t3_detach["revision_id"]

        # Add post-cutoff meta memories AFTER T3 detach
        post_meta = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="add_memory",
            payload={
                "memory_id": "mem_post_t3_after_detach",
                "owner_entity_id": "ent_host",
                "record_type": "knowledge",
                "content": "Orion secret admin note written after T3 detach",
                "source_basis": "outchat_meta",
                "tags": ["meta"],
            },
            expected_parent_revision=head,
        )
        head = post_meta["revision_id"]

        # Detached T3 host still sees pre-cutoff meta, NEVER post-cutoff meta (load + FTS5)
        ctx_after = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_host"]
        )
        self.assertEqual(
            [m["memory_id"] for m in ctx_after["memories_by_entity"]["ent_host"]],
            ["mem_pre_t3"],
        )
        t3_alerts = [a for a in ctx_after["active_rule_alerts"] if a["code"] == "T3_HOST_ACTIVE"]
        self.assertEqual(len(t3_alerts), 1)
        self.assertEqual(
            t3_alerts[0]["refs"]["implanted_meta_cutoff_by_entity"],
            {"ent_host": cutoff_rev},
        )
        search_res = self.db.search_world_records(
            conversation_id=conv_id,
            query="Orion",
            record_scope="memories",
            owner_entity_id="ent_host",
        )
        self.assertEqual(
            [m["memory_id"] for m in search_res["memories"]],
            ["mem_pre_t3"],
        )

        # Detached T3 host attempting Out-chat command/event in Sim-chat still raises T3GuardrailError
        with self.assertRaises(T3GuardrailError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_host",
                executes_outchat_command=True,
                summary="Detached T3 host attempts Out-chat override",
            )
        with self.assertRaises(T3GuardrailError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_host",
                events=[
                    {
                        "summary": "Detached T3 host invokes outchat event",
                        "actor_entity_ids": ["ent_host"],
                        "cause_source": "outchat",
                    }
                ],
            )

        # Universal Sim-chat stratification guardrails for NON-T3 entity (ent_other in observer mode)
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_other",
                events=[
                    {
                        "summary": "Non-T3 Sim turn wrongly marks cause_source outchat",
                        "actor_entity_ids": ["ent_other"],
                        "cause_source": "outchat",
                    }
                ],
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_other",
                events=[
                    {
                        "summary": "Non-T3 Sim turn wrongly marks event_type outchat_command",
                        "actor_entity_ids": ["ent_other"],
                        "event_type": "outchat_command",
                    }
                ],
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_other",
                memories=[
                    {
                        "owner_entity_id": "ent_other",
                        "content": "Attempted Sim-level T4 erasure flag",
                        "visibility_status": "erased_by_T4_detach",
                    }
                ],
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_other",
                memories=[
                    {
                        "owner_entity_id": "ent_other",
                        "content": "Attempted Sim-level rollback pruned flag",
                        "visibility_status": "pruned_by_rollback",
                    }
                ],
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_other",
                memories=[
                    {
                        "owner_entity_id": "ent_other",
                        "content": "Attempted Sim-level paradox grant",
                        "paradox_visible_to": ["ent_other"],
                    }
                ],
            )

        # Active head must remain untouched after all rejected Sim commits
        self.assertEqual(
            self.db.load_turn_context(conversation_id=conv_id)["active_head_revision_id"],
            head,
        )

        # Rollback before T3 start cleanly removes t3_implanted stamp from ent_host
        self.db.rollback_to_revision(
            conversation_id=conv_id,
            target_revision_id=pre_t3_rev,
            reason="Undo T3 implantation",
        )
        ctx_rb = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_host"]
        )
        self.assertNotIn("t3_implanted", ctx_rb["entities"][0]["state"])
        self.assertNotIn("t3_implanted_meta_cutoff_revision", ctx_rb["entities"][0]["state"])
        self.assertNotIn(
            "T3_HOST_ACTIVE", {a["code"] for a in ctx_rb["active_rule_alerts"]}
        )

        # Legacy DB mid-T3 backfill test: if entity state lacked stamp prior to detach, detach persists it
        t3_legacy = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "ent_host", "possession_mode": "T3"},
            expected_parent_revision=pre_t3_rev,
        )
        legacy_cutoff = t3_legacy["revision_id"]
        conn = sqlite3.connect(str(self.db.get_db_path(conv_id)))
        try:
            conn.execute(
                "UPDATE entities SET state_json = '{}' WHERE entity_id = 'ent_host'"
            )
            conn.commit()
        finally:
            conn.close()
        self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="detach_possession",
            payload={"return_mode": "observer"},
            expected_parent_revision=legacy_cutoff,
        )
        ctx_legacy = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_host"]
        )
        self.assertTrue(ctx_legacy["entities"][0]["state"]["t3_implanted"])
        self.assertEqual(
            ctx_legacy["entities"][0]["state"]["t3_implanted_meta_cutoff_revision"],
            legacy_cutoff,
        )

    # ------------------------------------------------------------------
    # Scenario 18: Smart memories_per_entity_limit windowing
    # ------------------------------------------------------------------
    def test_18_memories_per_entity_limit_preserves_core_and_recent(self) -> None:
        conv_id = str(uuid.uuid4())
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="Long Memory Windowing",
            initial_entities=[
                {"entity_id": "ent_hero", "name": "An", "location_ref": "citadel"}
            ],
        )
        head = init["active_head_revision_id"]

        # 2 foundational/core memories
        r_core = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="batch_update",
            payload={
                "memories": [
                    {
                        "memory_id": "mem_core_origin",
                        "owner_entity_id": "ent_hero",
                        "content": "An was born in the Glass Valley",
                        "epistemic_status": "confirmed",
                        "source_basis": "direct_experience",
                        "tags": ["core"],
                    },
                    {
                        "memory_id": "mem_core_oath",
                        "owner_entity_id": "ent_hero",
                        "content": "An swore never to break the silver seal",
                        "epistemic_status": "confirmed",
                        "source_basis": "outchat_established",
                        "tags": [],
                    },
                ]
            },
            expected_parent_revision=head,
        )
        head = r_core["revision_id"]

        # 8 older unverified/refuted noise memories (some searchable via FTS5)
        for idx in range(8):
            ep = "refuted" if idx % 2 == 0 else "unverified"
            t = self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_hero",
                memories=[
                    {
                        "memory_id": f"mem_noise_{idx}",
                        "owner_entity_id": "ent_hero",
                        "content": f"Passing tavern gossip number {idx} about amber fog",
                        "epistemic_status": ep,
                        "source_basis": "rumor",
                    }
                ],
            )
            head = t["revision_id"]

        # 2 mid-late confirmed memories + 2 latest memories (inferred + confirmed)
        late_specs = [
            ("mem_mid_conf_1", "Confirmed secret tunnel beneath the gate", "confirmed"),
            ("mem_mid_conf_2", "Confirmed guard shift changes at dusk", "confirmed"),
            ("mem_recent_inferred", "Inferred the captain noticed the footprints", "inferred"),
            ("mem_recent_latest", "Unlocked the inner archive door", "confirmed"),
        ]
        for mid, content, ep in late_specs:
            t = self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_hero",
                memories=[
                    {
                        "memory_id": mid,
                        "owner_entity_id": "ent_hero",
                        "content": content,
                        "epistemic_status": ep,
                        "source_basis": "direct_experience",
                    }
                ],
            )
            head = t["revision_id"]

        # Default limit (40) returns all 14 memories with zero truncation
        ctx_default = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_hero"]
        )
        self.assertEqual(len(ctx_default["memories_by_entity"]["ent_hero"]), 14)
        self.assertEqual(ctx_default["memories_truncated_counts"], {})
        self.assertNotIn(
            "MEMORIES_WINDOWED", {a["code"] for a in ctx_default["active_rule_alerts"]}
        )

        # Tight limit=6 preserves BOTH core memories + newest recent + highest-priority confirmed
        ctx_win = self.db.load_turn_context(
            conversation_id=conv_id,
            active_entity_ids=["ent_hero"],
            memories_per_entity_limit=6,
        )
        kept_ids = [m["memory_id"] for m in ctx_win["memories_by_entity"]["ent_hero"]]
        self.assertEqual(len(kept_ids), 6)
        self.assertEqual(
            kept_ids,
            [
                "mem_core_origin",
                "mem_core_oath",
                "mem_mid_conf_1",
                "mem_mid_conf_2",
                "mem_recent_inferred",
                "mem_recent_latest",
            ],
        )
        self.assertEqual(ctx_win["memories_truncated_counts"], {"ent_hero": 8})
        win_alerts = [
            a for a in ctx_win["active_rule_alerts"] if a["code"] == "MEMORIES_WINDOWED"
        ]
        self.assertEqual(len(win_alerts), 1)
        self.assertEqual(
            win_alerts[0]["refs"]["omitted_counts_by_entity"], {"ent_hero": 8}
        )

        # Omitted older memories remain fully retrievable via FTS5 search_world_records
        found = self.db.search_world_records(
            conversation_id=conv_id,
            query="amber fog",
            record_scope="memories",
            owner_entity_id="ent_hero",
        )
        self.assertEqual(len(found["memories"]), 8)

        # Edge cases: limit=0, limit=1, invalid negative/bool, and MCP server forwarding
        ctx_zero = self.db.load_turn_context(
            conversation_id=conv_id,
            active_entity_ids=["ent_hero"],
            memories_per_entity_limit=0,
        )
        self.assertEqual(ctx_zero["memories_by_entity"]["ent_hero"], [])
        self.assertEqual(ctx_zero["memories_truncated_counts"], {"ent_hero": 14})

        ctx_one = self.db.load_turn_context(
            conversation_id=conv_id,
            active_entity_ids=["ent_hero"],
            memories_per_entity_limit=1,
        )
        self.assertEqual(
            [m["memory_id"] for m in ctx_one["memories_by_entity"]["ent_hero"]],
            ["mem_recent_latest"],
        )

        with self.assertRaises(ValidationError):
            self.db.load_turn_context(
                conversation_id=conv_id, memories_per_entity_limit=-1
            )
        with self.assertRaises(ValidationError):
            self.db.load_turn_context(
                conversation_id=conv_id, memories_per_entity_limit=True  # type: ignore[arg-type]
            )

        server = SimWorldMCPServer(db=self.db)
        mcp_resp = server.handle_message(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 91,
                    "method": "tools/call",
                    "params": {
                        "name": "load_turn_context",
                        "arguments": {
                            "conversation_id": conv_id,
                            "active_entity_ids": ["ent_hero"],
                            "memories_per_entity_limit": 5,
                        },
                    },
                }
            ).encode("utf-8")
        )
        assert mcp_resp is not None
        self.assertFalse(mcp_resp["result"]["isError"])
        sc = mcp_resp["result"]["structuredContent"]
        self.assertEqual(len(sc["memories_by_entity"]["ent_hero"]), 5)
        self.assertEqual(sc["memories_truncated_counts"], {"ent_hero": 9})

    # ------------------------------------------------------------------
    # Scenario 19: Neutral scene_continuity (linear, nonlinear, rollback)
    # ------------------------------------------------------------------
    def test_19_scene_continuity_linear_nonlinear_and_rollback(self) -> None:
        # A. Linear-time world with explicit in-world clock and off-screen NPC/location return
        conv_lin = str(uuid.uuid4())
        init = self.db.init_sim_session(
            conversation_id=conv_lin,
            world_name="Linear Chronicle",
            ontology_schema={"time_model": "linear"},
            metadata={"world_time": "Ngày 1"},
            initial_entities=[
                {"entity_id": "ent_hero", "name": "Minh", "location_ref": "forge"},
                {"entity_id": "ent_smith", "name": "Ông Thợ Rèn", "location_ref": "forge"},
            ],
            initial_threads=[
                {
                    "thread_id": "thr_blade",
                    "thread_kind": "entity_plan",
                    "title": "Rèn xong thanh kiếm bạc",
                    "related_entity_ids": ["ent_smith"],
                    "due_trigger": "Ngày 4",
                }
            ],
        )
        head = init["active_head_revision_id"]

        # Turn 1: Smith and Hero at forge on Ngày 1
        t1 = self.db.commit_sim_turn(
            conversation_id=conv_lin,
            expected_parent_revision=head,
            actor_entity_id="ent_smith",
            events=[
                {
                    "summary": "Ông Thợ Rèn nhóm lò và hẹn 3 ngày sau quay lại lấy kiếm",
                    "actor_entity_ids": ["ent_smith", "ent_hero"],
                    "location_ref": "forge",
                    "details": {"world_time": "Ngày 1"},
                }
            ],
        )
        head = t1["revision_id"]

        # Turns 2-3: Hero travels away to market; smith & forge are off-screen
        t2 = self.db.commit_sim_turn(
            conversation_id=conv_lin,
            expected_parent_revision=head,
            actor_entity_id="ent_hero",
            entity_updates=[{"entity_id": "ent_hero", "location_ref": "market"}],
            events=[
                {
                    "summary": "Minh rời lò rèn ra chợ mua lương thực",
                    "actor_entity_ids": ["ent_hero"],
                    "location_ref": "market",
                    "details": {"world_time": "Ngày 2"},
                }
            ],
        )
        t3 = self.db.commit_sim_turn(
            conversation_id=conv_lin,
            expected_parent_revision=t2["revision_id"],
            actor_entity_id="ent_hero",
            events=[
                {
                    "summary": "Minh nghỉ đêm tại quán trọ gần chợ",
                    "actor_entity_ids": ["ent_hero"],
                    "location_ref": "market",
                    "details": {"world_time": "Ngày 3"},
                }
            ],
        )
        # Advance linear world clock to Ngày 4 and move hero back to forge
        t4 = self.db.apply_outchat_command(
            conversation_id=conv_lin,
            command_type="batch_update",
            payload={
                "metadata": {"world_time": "Ngày 4"},
                "entity_updates": [{"entity_id": "ent_hero", "location_ref": "forge"}],
            },
            expected_parent_revision=t3["revision_id"],
        )
        head = t4["revision_id"]

        ctx_return = self.db.load_turn_context(
            conversation_id=conv_lin, active_entity_ids=["ent_hero", "ent_smith"]
        )
        cont = ctx_return["scene_continuity"]
        self.assertTrue(cont["time_model_linear"])
        self.assertEqual(cont["current_world_time"], "Ngày 4")

        smith_cont = cont["entities"]["ent_smith"]
        self.assertGreaterEqual(smith_cont["revisions_elapsed"], 3)
        self.assertEqual(smith_cont["last_seen_world_time"], "Ngày 1")
        self.assertEqual(smith_cont["elapsed_world_time"], {"value": 3, "unit": "Ngày"})
        self.assertEqual(smith_cont["related_thread_ids"], ["thr_blade"])
        self.assertIn("lò", smith_cont["last_event_summary"])

        forge_cont = cont["locations"]["forge"]
        self.assertGreaterEqual(forge_cont["revisions_elapsed"], 3)
        self.assertEqual(forge_cont["last_seen_world_time"], "Ngày 1")
        self.assertEqual(forge_cont["elapsed_world_time"], {"value": 3, "unit": "Ngày"})

        # Rollback safety: doomed-branch event at forge with Ngày 9 must NOT leak after rollback
        doomed = self.db.commit_sim_turn(
            conversation_id=conv_lin,
            expected_parent_revision=head,
            actor_entity_id="ent_smith",
            events=[
                {
                    "summary": "Lò rèn sụp đổ trong nhánh bị hủy",
                    "actor_entity_ids": ["ent_smith"],
                    "location_ref": "forge",
                    "details": {"world_time": "Ngày 9"},
                }
            ],
        )
        self.assertNotEqual(doomed["revision_id"], head)
        self.db.rollback_to_revision(
            conversation_id=conv_lin,
            target_revision_id=head,
            reason="Undo doomed forge collapse",
        )
        ctx_after_rb = self.db.load_turn_context(
            conversation_id=conv_lin, active_entity_ids=["ent_smith"]
        )
        smith_rb = ctx_after_rb["scene_continuity"]["entities"]["ent_smith"]
        self.assertEqual(smith_rb["last_seen_world_time"], "Ngày 1")
        self.assertEqual(smith_rb["elapsed_world_time"], {"value": 3, "unit": "Ngày"})
        self.assertNotIn("nhánh bị hủy", smith_rb["last_event_summary"])

        # Compactness check: consecutive turn with no gap, no time jump, no thread -> empty dicts
        conv_compact = str(uuid.uuid4())
        init_c = self.db.init_sim_session(
            conversation_id=conv_compact,
            world_name="Compact Check",
            initial_entities=[
                {"entity_id": "ent_solo", "name": "Solo", "location_ref": "room"}
            ],
        )
        tc1 = self.db.commit_sim_turn(
            conversation_id=conv_compact,
            expected_parent_revision=init_c["active_head_revision_id"],
            actor_entity_id="ent_solo",
            events=[{"summary": "Solo looks around", "actor_entity_ids": ["ent_solo"], "location_ref": "room"}],
        )
        ctx_c = self.db.load_turn_context(
            conversation_id=conv_compact, active_entity_ids=["ent_solo"]
        )
        self.assertEqual(ctx_c["scene_continuity"]["entities"], {})
        self.assertEqual(ctx_c["scene_continuity"]["locations"], {})
        self.assertNotIn("current_world_time", ctx_c["scene_continuity"])
        self.assertEqual(ctx_c["scene_continuity"]["head_seq_no"], tc1["seq_no"])

        # B. Non-linear / timeless / personal-time worlds MUST disable elapsed_world_time subtraction
        for bad_ontology in (
            {"time_model": "time_loop"},
            {"time_model": "timeless"},
            {"time_model": "personal_time"},
            {"nonlinear": True},
        ):
            conv_nl = str(uuid.uuid4())
            init_nl = self.db.init_sim_session(
                conversation_id=conv_nl,
                world_name="Nonlinear World",
                ontology_schema=bad_ontology,
                metadata={"world_time": "Ngày 1"},
                initial_entities=[
                    {"entity_id": "ent_a", "name": "A", "location_ref": "spire"}
                ],
            )
            tn1 = self.db.commit_sim_turn(
                conversation_id=conv_nl,
                expected_parent_revision=init_nl["active_head_revision_id"],
                actor_entity_id="ent_a",
                events=[
                    {
                        "summary": "A entered the spire",
                        "actor_entity_ids": ["ent_a"],
                        "location_ref": "spire",
                        "details": {"world_time": "Ngày 1"},
                    }
                ],
            )
            tn2 = self.db.commit_sim_turn(
                conversation_id=conv_nl,
                expected_parent_revision=tn1["revision_id"],
                events=[{"summary": "Echoes shift elsewhere"}],
            )
            tn3 = self.db.apply_outchat_command(
                conversation_id=conv_nl,
                command_type="update_world",
                payload={"metadata": {"world_time": "Ngày 5"}},
                expected_parent_revision=tn2["revision_id"],
            )
            self.assertIsNotNone(tn3["revision_id"])
            ctx_nl = self.db.load_turn_context(
                conversation_id=conv_nl, active_entity_ids=["ent_a"]
            )
            nl_cont = ctx_nl["scene_continuity"]
            self.assertFalse(nl_cont["time_model_linear"])
            self.assertNotIn("elapsed_world_time", nl_cont["entities"]["ent_a"])
            self.assertNotIn("elapsed_world_time", nl_cont["locations"]["spire"])

        # C. Direct unit checks on linear time delta parser (ISO, structured dict, mismatch/non-positive)
        self.assertEqual(
            SimEngineDB._compute_linear_time_delta("2026-01-01", "2026-01-05"),
            {"value": 4, "unit": "days"},
        )
        self.assertEqual(
            SimEngineDB._compute_linear_time_delta(
                {"value": 2, "unit": "giờ"}, {"value": 5.5, "unit": "giờ"}
            ),
            {"value": 3.5, "unit": "giờ"},
        )
        # Mismatched units, equal or backwards markers must return None (never guess)
        self.assertIsNone(
            SimEngineDB._compute_linear_time_delta("Ngày 4", "Ngày 4")
        )
        self.assertIsNone(
            SimEngineDB._compute_linear_time_delta("Ngày 5", "Ngày 2")
        )
        self.assertIsNone(
            SimEngineDB._compute_linear_time_delta("Ngày 1", "Giờ 5")
        )
        self.assertIsNone(
            SimEngineDB._compute_linear_time_delta(
                {"value": 1, "unit": "day"}, {"value": 4, "unit": "hour"}
            )
        )

    # ------------------------------------------------------------------
    # Scenario 20: Long-campaign soak (120 turns), cross-snapshot rollback & concurrent lock
    # ------------------------------------------------------------------
    def test_20_long_campaign_soak_cross_snapshot_rollback_and_concurrent_lock(self) -> None:
        import threading

        conv_id = str(uuid.uuid4())
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="Long Campaign Soak",
            snapshot_interval=10,
            initial_entities=[
                {"entity_id": "ent_hero", "name": "Kien", "location_ref": "outpost"}
            ],
            initial_items=[
                {
                    "item_id": "item_rations",
                    "name": "Rations",
                    "item_kind": "resource",
                    "owner_or_holder": "ent_hero",
                    "location_ref": "outpost",
                    "quantity": 150.0,
                }
            ],
        )
        head = init["active_head_revision_id"]

        # Seed a foundational core memory before 120 turns of play
        core_rev = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="add_memory",
            payload={
                "memory_id": "mem_core_vow",
                "owner_entity_id": "ent_hero",
                "content": "Kien carries the original obsidian compass from the northern tower",
                "epistemic_status": "confirmed",
                "source_basis": "outchat_established",
                "tags": ["core"],
            },
            expected_parent_revision=head,
        )
        head = core_rev["revision_id"]

        checkpoint_rev_25: str | None = None
        for turn in range(1, 121):
            t = self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_hero",
                summary=f"Campaign turn {turn}",
                item_usages=[{"item_id": "item_rations", "consume_quantity": 1}],
                memories=[
                    {
                        "memory_id": f"mem_turn_{turn:03d}",
                        "owner_entity_id": "ent_hero",
                        "content": f"Turn {turn} expedition note marker_turn_{turn:03d}",
                        "epistemic_status": "confirmed" if turn % 5 == 0 else "unverified",
                        "source_basis": "direct_experience",
                    }
                ],
                events=[
                    {
                        "summary": f"Marched segment {turn}",
                        "actor_entity_ids": ["ent_hero"],
                        "location_ref": "outpost",
                    }
                ],
            )
            head = t["revision_id"]
            if turn == 25:
                checkpoint_rev_25 = head

        assert checkpoint_rev_25 is not None

        # Verify bounded default windowing preserves core memory + newest turn after 120 turns
        ctx_120 = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_hero"]
        )
        kept_ids = [m["memory_id"] for m in ctx_120["memories_by_entity"]["ent_hero"]]
        self.assertEqual(len(kept_ids), 40)
        self.assertIn("mem_core_vow", kept_ids)
        self.assertIn("mem_turn_120", kept_ids)
        self.assertEqual(ctx_120["memories_truncated_counts"], {"ent_hero": 81})
        self.assertEqual(len(ctx_120["recent_events"]), 20)
        self.assertAlmostEqual(ctx_120["items_and_resources"][0]["quantity"], 30.0)

        # FTS5 deep recall still locates turn-1 omitted memory accurately
        early_hit = self.db.search_world_records(
            conversation_id=conv_id,
            query="marker_turn_001",
            record_scope="memories",
            owner_entity_id="ent_hero",
        )
        self.assertEqual([m["memory_id"] for m in early_hit["memories"]], ["mem_turn_001"])

        # Concurrent optimistic-lock collision: two threads racing on same expected_parent_revision
        barrier = threading.Barrier(2)
        outcomes: list[tuple[str, str]] = []
        outcomes_lock = threading.Lock()

        def worker(label: str) -> None:
            barrier.wait()
            try:
                res = self.db.commit_sim_turn(
                    conversation_id=conv_id,
                    expected_parent_revision=head,
                    actor_entity_id="ent_hero",
                    summary=f"Concurrent commit {label}",
                    events=[{"summary": f"Concurrent action {label}"}],
                )
                with outcomes_lock:
                    outcomes.append(("ok", res["revision_id"]))
            except RevisionConflictError:
                with outcomes_lock:
                    outcomes.append(("conflict", label))

        th_a = threading.Thread(target=worker, args=("A",))
        th_b = threading.Thread(target=worker, args=("B",))
        th_a.start()
        th_b.start()
        th_a.join(timeout=10)
        th_b.join(timeout=10)

        self.assertEqual(len(outcomes), 2)
        self.assertEqual(sorted(kind for kind, _ in outcomes), ["conflict", "ok"])

        # Cross-snapshot rollback across ~10 snapshot intervals back to turn 25
        rb = self.db.rollback_to_revision(
            conversation_id=conv_id,
            target_revision_id=checkpoint_rev_25,
            reason="Rewind across 10 snapshot boundaries back to turn 25",
        )
        self.assertEqual(rb["active_head_revision_id"], checkpoint_rev_25)
        ctx_25 = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_hero"]
        )
        self.assertAlmostEqual(ctx_25["items_and_resources"][0]["quantity"], 125.0)
        self.assertEqual(len(ctx_25["memories_by_entity"]["ent_hero"]), 26)
        self.assertEqual(ctx_25["memories_truncated_counts"], {})
        # Pruned turn-120 memory must be completely hidden from FTS5
        pruned_hit = self.db.search_world_records(
            conversation_id=conv_id,
            query="marker_turn_120",
            record_scope="memories",
            owner_entity_id="ent_hero",
        )
        self.assertEqual(pruned_hit["memories"], [])

    # ------------------------------------------------------------------
    # Scenario 21: Latest-window revision history, T3 seal/implanted_memories,
    #              T3 blind spots, and Vietnamese linear ontology support
    # ------------------------------------------------------------------
    def test_21_history_latest_window_t3_seal_implantation_and_vietnamese_ontology(
        self,
    ) -> None:
        conv_id = str(uuid.uuid4())
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="Biên Niên Tuyến Tính",
            ontology_schema={
                "time_model": "tuyến tính",
                "space_model": "3D chuẩn",
                "causality_model": "nhân quả thông thường",
                "identity_model": "đơn nhất",
            },
            metadata={"world_time": "Ngày 1", "locations": {"gate": "Cổng Thành"}},
            initial_entities=[
                {
                    "entity_id": "ent_guard",
                    "name": "Lính Gác",
                    "location_ref": "gate",
                    "state": {"hp": 100},
                }
            ],
        )
        head = init["active_head_revision_id"]

        # 1. Vietnamese linear ontology must NOT trigger NONLINEAR_WORLD_ONTOLOGY
        #    and MUST keep linear time delta computation enabled!
        ctx0 = self.db.load_turn_context(conversation_id=conv_id)
        self.assertNotIn(
            "NONLINEAR_WORLD_ONTOLOGY",
            {a["code"] for a in ctx0["active_rule_alerts"]},
        )
        self.assertTrue(ctx0["scene_continuity"]["time_model_linear"])

        # 2. Start T3 WITH implanted_memories in the SAME revision -> visible, NOT self-hidden!
        t3_start = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={
                "host_entity_id": "ent_guard",
                "possession_mode": "T3",
                "implanted_memories": [
                    {
                        "memory_id": "mem_t3_implanted_ok",
                        "content": "Bản sao ký ức User cấy ghép đúng thời điểm nhập thể T3",
                    }
                ],
            },
            expected_parent_revision=head,
        )
        head = t3_start["revision_id"]

        # Post-cutoff true meta memory MUST be hidden, while normal in-world Out-chat memory MUST stay visible
        post_meta = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="add_memory",
            payload={
                "memory_id": "mem_t3_post_meta_secret",
                "owner_entity_id": "ent_guard",
                "content": "Bí mật tầng trên phát sinh sau chốt T3",
                "source_basis": "outchat_meta",
                "tags": ["meta"],
            },
            expected_parent_revision=head,
        )
        head = post_meta["revision_id"]
        post_inworld = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="add_memory",
            payload={
                "memory_id": "mem_t3_post_inworld",
                "owner_entity_id": "ent_guard",
                "content": "Ký ức trong truyện về cơn bão năm ngoái do Out-chat cấy",
                "source_basis": "outchat_established",
            },
            expected_parent_revision=head,
        )
        head = post_inworld["revision_id"]
        # Hidden Out-chat event during T3 -> flagged as is_host_blind_spot in recent_events
        blind_evt = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="record_event",
            payload={"summary": "User âm thầm đổi thời tiết bằng lệnh quản trị"},
            expected_parent_revision=head,
        )
        head = blind_evt["revision_id"]

        ctx_t3 = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_guard"]
        )
        mem_ids = {m["memory_id"] for m in ctx_t3["memories_by_entity"]["ent_guard"]}
        self.assertIn("mem_t3_implanted_ok", mem_ids)
        self.assertIn("mem_t3_post_inworld", mem_ids)
        self.assertNotIn("mem_t3_post_meta_secret", mem_ids)
        self.assertTrue(
            any(
                ev.get("is_host_blind_spot") is True
                for ev in ctx_t3["recent_events"]
                if ev.get("cause_source") == "outchat"
            )
        )
        t3_alert = next(
            a for a in ctx_t3["active_rule_alerts"] if a["code"] == "T3_HOST_ACTIVE"
        )
        self.assertIn("luat_nen_goc.txt#", t3_alert["rulebook_ref"])

        # 3. Full `state` replacement in Sim-chat MUST preserve T3 seal; explicit tampering raises T3GuardrailError
        c_state = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="ent_guard",
            entity_updates=[{"entity_id": "ent_guard", "state": {"hp": 75, "mood": "tense"}}],
            world_time="Ngày 4",
        )
        head = c_state["revision_id"]
        ctx_after_state = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_guard"]
        )
        g_state = ctx_after_state["entities"][0]["state"]
        self.assertEqual(g_state["hp"], 75)
        self.assertTrue(g_state["t3_implanted"])
        self.assertEqual(
            g_state["t3_implanted_meta_cutoff_revision"],
            t3_start["applied"]["t3_cutoff_frozen_revision"],
        )
        with self.assertRaises(T3GuardrailError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_guard",
                entity_updates=[
                    {"entity_id": "ent_guard", "state_patch": {"t3_implanted": False}}
                ],
            )

        # 4. Run 60 more turns -> inspect_revision_history(limit=10) MUST return the LATEST 10 revisions!
        for i in range(1, 61):
            t = self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_guard",
                summary=f"Turn {i}",
                events=[{"summary": f"Patrol step {i}", "actor_entity_ids": ["ent_guard"]}],
            )
            head = t["revision_id"]

        hist = self.db.inspect_revision_history(conversation_id=conv_id, limit=10)
        self.assertEqual(len(hist["revisions"]), 10)
        self.assertTrue(hist["has_more"])
        self.assertGreaterEqual(hist["total_revisions"], 65)
        self.assertEqual(hist["revisions"][-1]["revision_id"], head)
        seqs = [r["seq_no"] for r in hist["revisions"]]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(seqs[-1], hist["total_revisions"] - 1)

    # ------------------------------------------------------------------
    # Scenario 22: Out-chat premise lock, bilingual domain_scope, §5 rule tiers,
    #              non-blocking item guardrails, world_time & sim_only evolution
    # ------------------------------------------------------------------
    def test_22_premise_protection_bilingual_domain_scope_items_and_sim_evolution(
        self,
    ) -> None:
        conv_id = str(uuid.uuid4())
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="Tu Tiên Thế Giới",
            metadata={"world_time": "Ngày 1", "locations": {"peak": "Đỉnh Sơn", "cave": "Hầm Đá"}},
            initial_entities=[
                {"entity_id": "ent_immortal", "name": "Độ Kiếp Tu Sĩ", "location_ref": "peak"},
                {"entity_id": "ent_disciple", "name": "Đệ Tử", "location_ref": "cave"},
            ],
            initial_rules=[
                {
                    "rule_key": "law_gravity",
                    "rule_kind": "world_law",
                    "title": "Trọng lực chuẩn",
                    "content": "Mọi vật rơi xuống đất.",
                }
            ],
            initial_items=[
                {
                    "item_id": "item_broken_sword",
                    "name": "Kiếm Gãy",
                    "owner_or_holder": "ent_immortal",
                    "location_ref": "peak",
                    "operational_state": "broken",
                    "quantity": 1.0,
                },
                {
                    "item_id": "item_remote_blade",
                    "name": "Bản Mệnh Phi Kiếm",
                    "owner_or_holder": "ent_disciple",
                    "location_ref": "cave",
                    "operational_state": "intact",  # auto-normalized -> operational!
                    "quantity": 1.0,
                },
            ],
        )
        head = init["active_head_revision_id"]

        # 1. Operational state normalization ("intact" -> "operational") & invalid gibberish rejected
        ctx0 = self.db.load_turn_context(conversation_id=conv_id)
        by_id = {it["item_id"]: it for it in ctx0["items_and_resources"]}
        self.assertEqual(by_id["item_remote_blade"]["operational_state"], "operational")
        with self.assertRaises(ValidationError):
            self.db.apply_outchat_command(
                conversation_id=conv_id,
                command_type="create_item",
                payload={"name": "Bad", "operational_state": "nonsense_xyz_state"},
            )

        # 2. Broken item still blocked normally, BUT non-consumptive physical reuse with override_reason succeeds!
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_immortal",
                item_usages=[{"item_id": "item_broken_sword"}],
            )
        reuse_res = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="ent_immortal",
            item_usages=[
                {
                    "item_id": "item_broken_sword",
                    "consume_quantity": 0,
                    "override_reason": "Dùng phần chuôi kiếm gãy khắc ký hiệu lên đá",
                },
                {
                    "item_id": "item_remote_blade",
                    "consume_quantity": 0,
                    "access_basis": "Tu sĩ Độ Kiếp vận thần thức gọi bản mệnh phi kiếm từ xa",
                },
            ],
            world_time="Ngày 2",
        )
        head = reuse_res["revision_id"]
        self.assertTrue(reuse_res["applied"]["world_meta_updated"])
        self.assertEqual(
            reuse_res["applied"]["item_usages"][1]["access_basis"],
            "Tu sĩ Độ Kiếp vận thần thức gọi bản mệnh phi kiếm từ xa",
        )
        self.assertIn("remote_access_note", reuse_res["applied"]["item_usages"][1])

        # 3. Claiming acquisition_basis='outchat_premise' without an active premise MUST fail!
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_immortal",
                item_updates=[
                    {
                        "name": "Nguyên Anh Đan",
                        "owner_or_holder": "ent_immortal",
                        "acquisition_basis": "outchat_premise",
                        "acquisition_reason": "Giả vờ có tiền đề",
                    }
                ],
            )
        # Valid crafted_or_manifested succeeds and records _acquisition metadata
        craft_res = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="ent_immortal",
            item_updates=[
                {
                    "item_id": "item_pill",
                    "name": "Nguyên Anh Đan",
                    "owner_or_holder": "ent_immortal",
                    "acquisition_basis": "crafted_or_manifested",
                    "acquisition_reason": "Ngưng tụ linh khí theo luật tu tiên",
                }
            ],
        )
        head = craft_res["revision_id"]

        # 4. Out-chat premise + reality-edit permission with Vietnamese domain_scope="vật lý"
        prem_res = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="set_outchat_premise",
            payload={
                "rule_key": "fate_reunion",
                "title": "Nhân duyên không đứt",
                "content": "Hai người chắc chắn sẽ gặp lại.",
                "create_thread": True,
            },
            expected_parent_revision=head,
        )
        head = prem_res["revision_id"]
        prem_thread_id = prem_res["applied"]["threads"][0]

        perm_res = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="grant_permission",
            payload={
                "permission_id": "perm_phys",
                "holder_entity_id": "ent_immortal",
                "target_scope": "*",
                "domain_scope": "vật lý",
                "conditions": "Chỉ trong bán kính 100 dặm",
                "limits": "Tối đa 1 lần mỗi ngày",
                "effective_layer": "sim_reality_edit_granted",
            },
            expected_parent_revision=head,
        )
        head = perm_res["revision_id"]

        # Alert surfaces conditions & limits + rulebook_ref
        ctx_p = self.db.load_turn_context(conversation_id=conv_id)
        perm_alert = next(
            a
            for a in ctx_p["active_rule_alerts"]
            if a["code"] == "SIM_REALITY_EDIT_PERMISSION_ACTIVE"
        )
        self.assertEqual(
            perm_alert["refs"]["permissions"][0]["conditions"],
            "Chỉ trong bán kính 100 dặm",
        )
        self.assertEqual(
            perm_alert["refs"]["permissions"][0]["limits"],
            "Tối đa 1 lần mỗi ngày",
        )
        self.assertIn("luat_nen_goc.txt#", perm_alert["rulebook_ref"])

        # Sim-chat CANNOT revoke or supersede outchat_premise even with target_scope='*'
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_immortal",
                permission_id="perm_phys",
                rule_updates=[{"action": "revoke", "rule_key": "fate_reunion"}],
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_immortal",
                permission_id="perm_phys",
                rule_updates=[
                    {
                        "rule_key": "fate_reunion",
                        "rule_kind": "amendment",
                        "content": "Phá bỏ nhân duyên",
                        "domain": "physics",
                    }
                ],
            )
        # Missing actor_entity_id OR missing domain on restricted domain_scope MUST be rejected
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                permission_id="perm_phys",
                rule_updates=[
                    {
                        "rule_key": "law_gravity",
                        "rule_kind": "amendment",
                        "content": "Đảo trọng lực",
                        "domain": "physics",
                    }
                ],
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_immortal",
                permission_id="perm_phys",
                rule_updates=[
                    {
                        "rule_key": "law_new_phys",
                        "rule_kind": "amendment",
                        "content": "Luật mới quên ghi domain",
                    }
                ],
            )
        # Pruning an outchat_premise thread in Sim-chat is blocked, but progress/resolved is allowed!
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_immortal",
                thread_updates=[{"thread_id": prem_thread_id, "status": "pruned"}],
            )
        # Bilingual match: domain="physics" matches domain_scope="vật lý" + sim_only permission evolution + ontology_patch!
        sim_ok = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="ent_immortal",
            permission_id="perm_phys",
            rule_updates=[
                {
                    "rule_key": "law_levitation",
                    "rule_kind": "amendment",
                    "title": "Phi trọng lực cục bộ",
                    "content": "Trọng lực đảo chiều tại Đỉnh Sơn.",
                    "domain": "physics",
                }
            ],
            permission_updates=[
                {
                    "holder_entity_id": "ent_disciple",
                    "target_scope": "sword_arts",
                    "domain_scope": "combat",
                    "effective_layer": "sim_only",
                }
            ],
            thread_updates=[
                {
                    "thread_id": prem_thread_id,
                    "description": "Đã gặp nhau lần đầu dưới chân núi.",
                    "status": "resolved",
                }
            ],
        )
        head = sim_ok["revision_id"]
        # Higher-layer permission grant in Sim-chat MUST be blocked
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="ent_immortal",
                permission_updates=[
                    {
                        "holder_entity_id": "ent_disciple",
                        "effective_layer": "sim_reality_edit_granted",
                    }
                ],
            )

        # Verify §5 priority ordering: outchat_premise (10) < amendment (50) < world_law (100)
        ctx_ord = self.db.load_turn_context(conversation_id=conv_id)
        kinds_in_order = [r["rule_kind"] for r in ctx_ord["world_rules"]]
        self.assertEqual(kinds_in_order, ["outchat_premise", "amendment", "world_law"])
        # Verify world_time advanced in Sim-chat WITHOUT polluting outchat_audit_log
        self.assertEqual(ctx_ord["world"]["metadata"]["world_time"], "Ngày 2")
        self.assertEqual(ctx_ord["world"]["metadata"]["locations"]["peak"], "Đỉnh Sơn")

    # ------------------------------------------------------------------
    # Scenario 23: T1 default/meta-lock, T2 cross-host memory, T4 batch_update &
    #              empty vessel, observer permissions, edit_memory, deletes, reset_world
    # ------------------------------------------------------------------
    def test_23_t1_t2_t4_observer_permissions_edit_memory_deletes_and_colocated(
        self,
    ) -> None:
        conv_id = str(uuid.uuid4())
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="Full Spec World",
            metadata={"world_time": "Ngày 1", "locations": {"hall": "Đại Sảnh"}},
            initial_entities=[
                {"entity_id": "ent_a", "name": "Nhân vật A", "location_ref": "hall"},
                {"entity_id": "ent_b", "name": "Nhân vật B", "location_ref": "hall"},
                {
                    "entity_id": "ent_puppet",
                    "name": "Xác Rỗng",
                    "location_ref": "hall",
                    "state": {"is_empty_vessel": True},
                },
            ],
            initial_items=[
                {"item_id": "item_cup", "name": "Chén Trà", "location_ref": "hall"}
            ],
        )
        head = init["active_head_revision_id"]

        # 1. Colocated entities surfaced when filtering active_entity_ids=[ent_a]
        ctx_sub = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_a"]
        )
        self.assertEqual(
            {e["entity_id"] for e in ctx_sub["colocated_entities"]},
            {"ent_b", "ent_puppet"},
        )

        # 2. Observer permissions without fake entity + revoke works cleanly
        obs_grant = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="grant_permission",
            payload={
                "permission_id": "perm_obs_sight",
                "holder_entity_id": "observer",
                "target_scope": "vision",
                "domain_scope": "hall",
                "conditions": "Chỉ thấy trong bán kính 5m",
                "limits": "Không thể chạm vật thể",
                "effective_layer": "sim_only",
            },
            expected_parent_revision=head,
        )
        head = obs_grant["revision_id"]
        ctx_obs = self.db.load_turn_context(conversation_id=conv_id)
        self.assertTrue(
            any(
                p["permission_id"] == "perm_obs_sight"
                and p["holder_entity_id"] == "__observer__"
                for p in ctx_obs["permissions"]
            )
        )

        # 3. T1 default when possession_mode omitted + hides meta memories during T1
        t1_mems = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="batch_update",
            payload={
                "memories": [
                    {
                        "memory_id": "mem_a_backstory",
                        "owner_entity_id": "ent_a",
                        "content": "A lớn lên tại Đại Sảnh",
                        "source_basis": "outchat_established",
                    },
                    {
                        "memory_id": "mem_a_meta",
                        "owner_entity_id": "ent_a",
                        "content": "Kiến thức Meta ngoài đời",
                        "source_basis": "outchat_meta",
                        "tags": ["meta"],
                    },
                ]
            },
            expected_parent_revision=head,
        )
        head = t1_mems["revision_id"]
        t1_start = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "ent_a"},  # defaults to T1!
            expected_parent_revision=head,
        )
        head = t1_start["revision_id"]
        self.assertEqual(t1_start["user_session_state"]["possession_mode"], "T1")
        ctx_t1 = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_a"]
        )
        self.assertIn(
            "T1_META_LOCKED", {a["code"] for a in ctx_t1["active_rule_alerts"]}
        )
        t1_vis_ids = {m["memory_id"] for m in ctx_t1["memories_by_entity"]["ent_a"]}
        self.assertIn("mem_a_backstory", t1_vis_ids)
        self.assertNotIn("mem_a_meta", t1_vis_ids)

        # 4. T2 cross-host continuous memories (A -> B) & detach awareness alert
        t2_a = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "ent_a", "possession_mode": "T2"},
            expected_parent_revision=head,
        )
        head = t2_a["revision_id"]
        t2_turn = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="ent_a",
            memories=[
                {
                    "memory_id": "mem_t2_clue",
                    "owner_entity_id": "ent_a",
                    "content": "Mật đạo ẩn sau bức tranh Đại Sảnh",
                    "source_basis": "direct_experience",
                }
            ],
        )
        head = t2_turn["revision_id"]
        t2_b = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "ent_b", "possession_mode": "T2"},
            expected_parent_revision=head,
        )
        head = t2_b["revision_id"]
        ctx_t2_b = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_b"]
        )
        self.assertIn(
            "T2_OBSERVER_ACTIVE", {a["code"] for a in ctx_t2_b["active_rule_alerts"]}
        )
        self.assertIn(
            "Mật đạo ẩn sau bức tranh Đại Sảnh",
            [m["content"] for m in ctx_t2_b.get("t2_observer_memories", [])],
        )
        # Former host A gets T2_HOST_DETACHED_AWARENESS when loaded
        ctx_t2_all = self.db.load_turn_context(conversation_id=conv_id)
        self.assertIn(
            "T2_HOST_DETACHED_AWARENESS",
            {a["code"] for a in ctx_t2_all["active_rule_alerts"]},
        )

        # 5. T4 batch_update preserves childhood memory created in same revision & collapses empty vessel on detach
        t4_batch = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="batch_update",
            payload={
                "memories": [
                    {
                        "memory_id": "mem_puppet_origin",
                        "owner_entity_id": "ent_puppet",
                        "content": "Dấu ấn khắc sẵn trước khi nhập T4",
                        "source_basis": "origin",
                    }
                ],
                "session_state": {
                    "mode": "possessing",
                    "host_entity_id": "ent_puppet",
                    "possession_mode": "T4",
                },
            },
            expected_parent_revision=head,
        )
        head = t4_batch["revision_id"]
        t4_sim = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="ent_puppet",
            memories=[
                {
                    "memory_id": "mem_puppet_during_t4",
                    "owner_entity_id": "ent_puppet",
                    "content": "Ký ức trong lúc đoạt xá T4",
                    "source_basis": "direct_experience",
                }
            ],
        )
        head = t4_sim["revision_id"]
        t4_det = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="detach_possession",
            payload={"return_mode": "observer"},
            expected_parent_revision=head,
        )
        head = t4_det["revision_id"]
        self.assertEqual(t4_det["applied"]["t4_erased_memory_ids"], ["mem_puppet_during_t4"])
        self.assertEqual(t4_det["applied"]["t4_collapsed_empty_vessel"], "ent_puppet")
        ctx_post_t4 = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_puppet"]
        )
        self.assertEqual(ctx_post_t4["entities"][0]["status"], "inanimate")
        self.assertEqual(
            [m["memory_id"] for m in ctx_post_t4["memories_by_entity"]["ent_puppet"]],
            ["mem_puppet_origin"],
        )

        # 6. edit_memory / refute_memory updates content + FTS5 AND rolls back cleanly
        rev_before_edit = head
        ed_mem = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="refute_memory",
            payload={
                "memory_id": "mem_a_backstory",
                "content": "Tin đồn sai về Đại Sảnh (đã bị bác bỏ)",
            },
            expected_parent_revision=head,
        )
        head = ed_mem["revision_id"]
        ctx_ed = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_a"]
        )
        self.assertEqual(
            ctx_ed["memories_by_entity"]["ent_a"][0]["epistemic_status"], "refuted"
        )
        # Global search includes memories_by_owner + isolation_notice
        gsearch = self.db.search_world_records(
            conversation_id=conv_id, query="Đại Sảnh", record_scope="memories"
        )
        self.assertIn("memories_by_owner", gsearch)
        self.assertIn("isolation_notice", gsearch)

        # Rollback before refute_memory restores original content & confirmed status!
        rb_mem = self.db.rollback_to_revision(
            conversation_id=conv_id, target_revision_id=rev_before_edit
        )
        head = rb_mem["active_head_revision_id"]
        ctx_restored = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["ent_a"]
        )
        self.assertEqual(
            ctx_restored["memories_by_entity"]["ent_a"][0]["epistemic_status"],
            "confirmed",
        )
        self.assertEqual(
            ctx_restored["memories_by_entity"]["ent_a"][0]["content"],
            "A lớn lên tại Đại Sảnh",
        )

        # 7. update_world shallow-merges metadata, delete_entity / delete_item / reset_world all reversible
        uw = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="update_world",
            payload={"metadata": {"world_time": "Ngày 5"}},
            expected_parent_revision=head,
        )
        head = uw["revision_id"]
        ctx_uw = self.db.load_turn_context(conversation_id=conv_id)
        self.assertEqual(ctx_uw["world"]["metadata"]["world_time"], "Ngày 5")
        self.assertEqual(ctx_uw["world"]["metadata"]["locations"]["hall"], "Đại Sảnh")

        rev_before_del = head
        del_e = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="delete_entity",
            payload={"entity_id": "ent_b"},
            expected_parent_revision=head,
        )
        head = del_e["revision_id"]
        del_i = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="delete_item",
            payload={"item_id": "item_cup"},
            expected_parent_revision=head,
        )
        head = del_i["revision_id"]
        ctx_del = self.db.load_turn_context(conversation_id=conv_id)
        self.assertNotIn("ent_b", {e["entity_id"] for e in ctx_del["entities"]})
        self.assertEqual(ctx_del["items_and_resources"], [])

        rst = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="reset_world",
            payload={"confirm": True, "world_name": "Thế Giới Mới Tinh"},
            expected_parent_revision=head,
        )
        head = rst["revision_id"]
        ctx_rst = self.db.load_turn_context(conversation_id=conv_id)
        self.assertEqual(ctx_rst["world"]["name"], "Thế Giới Mới Tinh")
        self.assertEqual(ctx_rst["entities"], [])
        self.assertEqual(ctx_rst["items_and_resources"], [])

        # Rollback before deletions & reset restores everything cleanly!
        self.db.rollback_to_revision(
            conversation_id=conv_id, target_revision_id=rev_before_del
        )
        ctx_rb_all = self.db.load_turn_context(conversation_id=conv_id)
        self.assertEqual(ctx_rb_all["world"]["name"], "Full Spec World")
        self.assertIn("ent_b", {e["entity_id"] for e in ctx_rb_all["entities"]})
        self.assertEqual(len(ctx_rb_all["items_and_resources"]), 1)

    # ------------------------------------------------------------------
    # Scenario 24: Chained multi-hop invariants & flexible §5/§7.3 authority
    # ------------------------------------------------------------------
    def test_24_chained_invariants_and_flexible_authority(self) -> None:
        # 1. Chained Rollback (+ paradox_grants) -> Forward Commit -> Rollback #2 preserves paradox!
        c1 = "conv_24_paradox_chain"
        init1 = self.db.init_sim_session(
            conversation_id=c1,
            world_name="Paradox Chain",
            initial_entities=[
                {"entity_id": "e1", "name": "Alice"},
                {"entity_id": "e2", "name": "Bob"},
            ],
        )
        h0 = init1["active_head_revision_id"]
        t1 = self.db.commit_sim_turn(
            conversation_id=c1,
            expected_parent_revision=h0,
            memories=[{"memory_id": "m_px1", "owner_entity_id": "e1", "content": "Cánh cửa bí mật", "source_basis": "direct_experience"}],
        )
        self.db.rollback_to_revision(
            conversation_id=c1,
            target_revision_id=h0,
            paradox_grants=[{"entity_id": "e1", "scope": "own_memories"}],
        )
        t2 = self.db.commit_sim_turn(
            conversation_id=c1,
            expected_parent_revision=h0,
            memories=[{"memory_id": "m_b2", "owner_entity_id": "e2", "content": "B đi dạo", "source_basis": "direct_experience"}],
        )
        self.db.commit_sim_turn(
            conversation_id=c1,
            expected_parent_revision=t2["revision_id"],
            memories=[{"memory_id": "m_b3", "owner_entity_id": "e2", "content": "B vấp ngã", "source_basis": "direct_experience"}],
        )
        self.db.rollback_to_revision(conversation_id=c1, target_revision_id=t2["revision_id"])
        ctx_px2 = self.db.load_turn_context(conversation_id=c1)
        self.assertEqual(
            [m["memory_id"] for m in ctx_px2["paradox_memories_by_entity"]["e1"]],
            ["m_px1"],
        )

        # 2. Flexible §5 outchat_premise override + privilege escalation & ontology all(...) + Observer perm
        c2 = "conv_24_authority_chain"
        self.db.init_sim_session(
            conversation_id=c2,
            world_name="Authority World",
            initial_mode="observer",
            initial_entities=[
                {"entity_id": "e_mage", "name": "Pháp Sư"},
                {"entity_id": "e_fate", "name": "Kẻ Bẻ Nhân Quả"},
            ],
        )
        self.db.apply_outchat_command(
            conversation_id=c2,
            command_type="upsert_rule",
            payload={"rule_id": "r_core", "rule_key": "law_core", "rule_kind": "world_law", "content": "Không có phép thuật"},
        )
        self.db.apply_outchat_command(
            conversation_id=c2,
            command_type="upsert_rule",
            payload={"rule_id": "r_minor", "rule_key": "law_minor", "rule_kind": "world_law", "content": "Trời quang"},
        )
        # Out-chat premise overriding same rule_key gets tier 10 (NOT inherited 100!)
        r_prem = self.db.apply_outchat_command(
            conversation_id=c2,
            command_type="set_outchat_premise",
            payload={"rule_key": "law_core", "content": "A và B chắc chắn đến với nhau", "create_thread": True},
        )
        ctx_p = self.db.load_turn_context(conversation_id=c2)
        prem_rule = next(r for r in ctx_p["world_rules"] if r["rule_key"] == "law_core")
        self.assertEqual(prem_rule["priority_tier"], 10)
        prem_thr_id = ctx_p["active_threads"][0]["thread_id"]

        # Privilege escalation via supersedes_rule_id blocked
        self.db.apply_outchat_command(
            conversation_id=c2,
            command_type="grant_permission",
            payload={
                "permission_id": "p_minor_time",
                "holder_entity_id": "e_mage",
                "target_scope": "law_minor,ontology",
                "domain_scope": "time",
                "effective_layer": "sim_reality_edit_granted",
            },
        )
        head2 = self.db.load_turn_context(conversation_id=c2)["active_head_revision_id"]
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c2,
                expected_parent_revision=head2,
                actor_entity_id="e_mage",
                permission_id="p_minor_time",
                rule_updates=[{"rule_key": "law_minor", "supersedes_rule_id": prem_rule["rule_id"], "domain": "time", "content": "Lách luật"}],
            )
        # ontology_patch must match ALL keys against domain_scope
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c2,
                expected_parent_revision=head2,
                actor_entity_id="e_mage",
                permission_id="p_minor_time",
                ontology_patch={"time_model": "loop", "space_model": "non_euclidean"},
            )
        # priority_tier <= 10 without premise_override_basis blocked
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c2,
                expected_parent_revision=head2,
                actor_entity_id="e_mage",
                permission_id="p_minor_time",
                rule_updates=[{"rule_key": "law_minor", "rule_kind": "amendment", "priority_tier": 1, "domain": "time", "content": "Nhảy cóc"}],
            )

        # Grant fate-bender & Observer reality-edit permissions -> flexible §5 override with premise_override_basis SUCCEEDS!
        self.db.apply_outchat_command(
            conversation_id=c2,
            command_type="grant_permission",
            payload={
                "permission_id": "p_fate",
                "holder_entity_id": "e_fate",
                "target_scope": "*",
                "domain_scope": "*",
                "conditions": "Được Out-chat cấp quyền bẻ gãy mọi nhân quả kể cả định mệnh",
                "effective_layer": "sim_reality_edit_granted",
            },
        )
        p_obs = self.db.apply_outchat_command(
            conversation_id=c2,
            command_type="grant_permission",
            payload={
                "permission_id": "p_obs_real",
                "holder_entity_id": "observer",
                "target_scope": "*",
                "domain_scope": "reality",
                "effective_layer": "sim_reality_edit_granted",
            },
        )
        head2 = p_obs["revision_id"]
        # Without premise_override_basis still reminds/blocks
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c2,
                expected_parent_revision=head2,
                actor_entity_id="e_fate",
                permission_id="p_fate",
                rule_updates=[{"rule_key": "law_core", "rule_kind": "amendment", "content": "Bẻ định mệnh"}],
            )
        # With explicit premise_override_basis -> SUCCEEDS cleanly (for rule AND premise thread)!
        ov = self.db.commit_sim_turn(
            conversation_id=c2,
            expected_parent_revision=head2,
            actor_entity_id="e_fate",
            permission_id="p_fate",
            rule_updates=[
                {
                    "rule_key": "law_core",
                    "rule_kind": "amendment",
                    "priority_tier": 5,
                    "content": "Định mệnh giữa A và B đã bị bẻ gãy",
                    "premise_override_basis": "Quyền p_fate do Out-chat cấp sau tiền đề cho phép bẻ gãy định mệnh",
                }
            ],
            thread_updates=[
                {
                    "thread_id": prem_thr_id,
                    "status": "pruned",
                    "premise_override_basis": "Quyền p_fate đã hủy sợi dây định mệnh",
                }
            ],
        )
        head2 = ov["revision_id"]
        # Observer permission works natively in Sim-chat when mode='observer'
        obs_c = self.db.commit_sim_turn(
            conversation_id=c2,
            expected_parent_revision=head2,
            permission_id="p_obs_real",
            rule_updates=[{"rule_key": "obs_law", "rule_kind": "amendment", "domain": "thực tại", "content": "Phép thuật hồi sinh"}],
        )
        self.assertIn("obs_law", {r["rule_key"] for r in self.db.load_turn_context(conversation_id=c2)["world_rules"]})

        # 3. T3 memory_updates guardrails (post-cutoff unmasking blocked; t3_implanted flexible with alteration_reason) + T3->T1
        c3 = "conv_24_t3_t1_t2"
        self.db.init_sim_session(
            conversation_id=c3,
            world_name="Mind Chain",
            initial_entities=[
                {"entity_id": "e1", "name": "A", "location_ref": "loc_a"},
                {"entity_id": "e2", "name": "B", "location_ref": "loc_b"},
                {"entity_id": "e3", "name": "C", "location_ref": "loc_a"},
            ],
            initial_items=[{"item_id": "it_b", "name": "Kiếm B", "owner_or_holder": "e2"}],
        )
        # Remote access note detects holder e2's location_ref even when item.location_ref is empty
        h3 = self.db.load_turn_context(conversation_id=c3)["active_head_revision_id"]
        ru_item = self.db.commit_sim_turn(
            conversation_id=c3,
            expected_parent_revision=h3,
            actor_entity_id="e1",
            item_usages=[{"item_id": "it_b", "consume_quantity": 0, "access_basis": "Triệu hồi từ xa"}],
        )
        self.assertIn("remote_access_note", ru_item["applied"]["item_usages"][0])
        h3 = ru_item["revision_id"]

        # Self-cycle parent_identity_id blocked
        with self.assertRaises(ValidationError):
            self.db.commit_sim_turn(
                conversation_id=c3,
                expected_parent_revision=h3,
                entity_updates=[{"entity_id": "e1", "parent_identity_id": "e1"}],
            )

        # T3 implant + post-cutoff meta memory
        self.db.apply_outchat_command(
            conversation_id=c3,
            command_type="start_possession",
            payload={
                "host_entity_id": "e1",
                "possession_mode": "T3",
                "implanted_memories": [{"memory_id": "m_imp", "content": "Nhớ hệ thống quản trị"}],
            },
        )
        m_post = self.db.apply_outchat_command(
            conversation_id=c3,
            command_type="add_memory",
            payload={"memory_id": "m_post", "owner_entity_id": "e1", "content": "Mật lệnh sau cutoff", "tags": ["meta"], "source_basis": "outchat_meta"},
        )
        h3 = m_post["revision_id"]
        # Unmasking post-cutoff meta memory is HARD BLOCKED
        with self.assertRaises(T3GuardrailError):
            self.db.commit_sim_turn(
                conversation_id=c3,
                expected_parent_revision=h3,
                actor_entity_id="e1",
                memory_updates=[{"memory_id": "m_post", "tags": [], "source_basis": "direct_experience"}],
            )
        # Auto-wiping t3_implanted without alteration_reason is BLOCKED
        with self.assertRaises(T3GuardrailError):
            self.db.commit_sim_turn(
                conversation_id=c3,
                expected_parent_revision=h3,
                actor_entity_id="e1",
                memory_updates=[{"memory_id": "m_imp", "erased": True}],
            )
        # T3 -> detach -> T1 on SAME host preserves pre-cutoff t3_implanted in host's own mind!
        self.db.apply_outchat_command(conversation_id=c3, command_type="detach_possession", payload={"return_mode": "observer"})
        t1_re = self.db.apply_outchat_command(conversation_id=c3, command_type="start_possession", payload={"host_entity_id": "e1", "possession_mode": "T1"})
        h3 = t1_re["revision_id"]
        ctx_t1 = self.db.load_turn_context(conversation_id=c3)
        self.assertIn("m_imp", [m["memory_id"] for m in ctx_t1["memories_by_entity"]["e1"]])
        self.assertNotIn("m_post", [m["memory_id"] for m in ctx_t1["memories_by_entity"]["e1"]])

        # Natural Sim-chat entity WITHOUT Out-chat permission CANNOT erase t3_implanted (even with alteration_reason)!
        with self.assertRaises(T3GuardrailError):
            self.db.commit_sim_turn(
                conversation_id=c3,
                expected_parent_revision=h3,
                actor_entity_id="e2",
                memory_updates=[{"memory_id": "m_imp", "erased": True, "alteration_reason": "Thuật Tẩy Tâm tự nhiên"}],
            )
        # Once Out-chat explicitly grants e2 a sim_reality_edit_granted permission covering mind/memory -> SUCCEEDS (rollback-safe!)
        p_mind = self.db.apply_outchat_command(
            conversation_id=c3,
            command_type="grant_permission",
            payload={
                "permission_id": "p_mind_wipe",
                "holder_entity_id": "e2",
                "target_scope": "*",
                "domain_scope": "ký ức",
                "effective_layer": "sim_reality_edit_granted",
            },
        )
        # Granting broad/memory permission while T3 entity exists automatically triggers sensitive_scope_warnings!
        self.assertIn("sensitive_scope_warnings", p_mind)
        self.assertEqual(
            p_mind["sensitive_scope_warnings"][0]["existing_sensitive_items"]["t3_implanted_entities"][0]["entity_id"],
            "e1",
        )
        h3 = p_mind["revision_id"]
        h3_before_erase = h3
        er = self.db.commit_sim_turn(
            conversation_id=c3,
            expected_parent_revision=h3,
            actor_entity_id="e2",
            permission_id="p_mind_wipe",
            memory_updates=[{"memory_id": "m_imp", "erased": True, "alteration_reason": "B dùng quyền Out-chat cấp để tẩy ký ức T3"}],
        )
        h3 = er["revision_id"]
        self.assertNotIn("m_imp", [m["memory_id"] for m in self.db.load_turn_context(conversation_id=c3)["memories_by_entity"]["e1"]])
        self.assertEqual(self.db.search_world_records(conversation_id=c3, query="hệ thống quản trị")["memories"], [])
        # Rollback before mind-wipe cleanly restores m_imp & FTS!
        self.db.rollback_to_revision(conversation_id=c3, target_revision_id=h3_before_erase)
        self.assertIn("m_imp", [m["memory_id"] for m in self.db.load_turn_context(conversation_id=c3)["memories_by_entity"]["e1"]])

        # T2 hop A -> B -> C keeps BOTH A and B in T2_HOST_DETACHED_AWARENESS + syncs edit/erase into t2_observer_memories
        r_t2a = self.db.apply_outchat_command(conversation_id=c3, command_type="start_possession", payload={"host_entity_id": "e1", "possession_mode": "T2"})
        c_t2a = self.db.commit_sim_turn(
            conversation_id=c3,
            expected_parent_revision=r_t2a["revision_id"],
            memories=[{"memory_id": "m_t2_sync", "owner_entity_id": "e1", "content": "Bản gốc T2", "source_basis": "direct_experience"}],
        )
        self.db.apply_outchat_command(conversation_id=c3, command_type="refute_memory", payload={"memory_id": "m_t2_sync", "content": "Ảo ảnh thôi"})
        self.db.apply_outchat_command(conversation_id=c3, command_type="start_possession", payload={"host_entity_id": "e2", "possession_mode": "T2"})
        self.db.apply_outchat_command(conversation_id=c3, command_type="start_possession", payload={"host_entity_id": "e3", "possession_mode": "T2"})
        ctx_t2c = self.db.load_turn_context(conversation_id=c3)
        t2_aware = next(a for a in ctx_t2c["active_rule_alerts"] if a["code"] == "T2_HOST_DETACHED_AWARENESS")
        self.assertEqual(set(t2_aware["refs"]["host_entity_ids"]), {"e1", "e2"})
        self.assertEqual(ctx_t2c["t2_observer_memories"][0]["epistemic_status"], "refuted")
        self.assertEqual(ctx_t2c["t2_observer_memories"][0]["content"], "Ảo ảnh thôi")
        # Out-chat delete_memory removes from t2_observer_memories too
        self.db.apply_outchat_command(conversation_id=c3, command_type="delete_memory", payload={"memory_id": "m_t2_sync"})
        self.assertNotIn("t2_observer_memories", self.db.load_turn_context(conversation_id=c3))

        # 4. Entity deletion cleanup (preserves others' memories!) + reset_world floor isolation + reversible rollback
        c4 = "conv_24_delete_and_reset"
        self.db.init_sim_session(
            conversation_id=c4,
            world_name="Old World",
            initial_entities=[{"entity_id": "e_gone", "name": "Kẻ Sắp Mất"}, {"entity_id": "e_stay", "name": "Người Ở Lại"}],
        )
        self.db.apply_outchat_command(
            conversation_id=c4,
            command_type="grant_permission",
            payload={"permission_id": "p_gone", "holder_entity_id": "e_gone", "target_scope": "*", "domain_scope": "*", "effective_layer": "sim_reality_edit_granted"},
        )
        r_t4 = self.db.apply_outchat_command(conversation_id=c4, command_type="start_possession", payload={"host_entity_id": "e_gone", "possession_mode": "T4"})
        c_turn = self.db.commit_sim_turn(
            conversation_id=c4,
            expected_parent_revision=r_t4["revision_id"],
            memories=[
                {"memory_id": "m_gone_self", "owner_entity_id": "e_gone", "content": "Ký ức riêng Kẻ Sắp Mất", "source_basis": "direct_experience"},
                {"memory_id": "m_stay_remembers", "owner_entity_id": "e_stay", "content": "Người Ở Lại vẫn nhớ Kẻ Sắp Mất", "source_basis": "direct_experience"},
            ],
            events=[{"summary": "Rồng cổ đại đốt thành phố", "actor_entity_ids": ["e_gone"]}],
        )
        # Sim-chat cannot directly set administrative status='deleted'; deleting active host via Out-chat
        # detaches session, revokes its perms, removes ONLY its own FTS memories, and KEEPS e_stay's memory!
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c4,
                expected_parent_revision=c_turn["revision_id"],
                entity_updates=[{"entity_id": "e_gone", "status": "deleted"}],
            )
        del_sim = self.db.apply_outchat_command(
            conversation_id=c4,
            command_type="delete_entity",
            payload={"entity_id": "e_gone"},
            expected_parent_revision=c_turn["revision_id"],
        )
        ctx_d = self.db.load_turn_context(conversation_id=c4)
        self.assertEqual(ctx_d["user_session_state"]["mode"], "observer")
        self.assertIsNone(ctx_d["user_session_state"]["host_entity_id"])
        self.assertEqual(ctx_d["permissions"], [])
        self.assertEqual(self.db.search_world_records(conversation_id=c4, query="Ký ức riêng")["memories"], [])
        self.assertEqual(
            [m["memory_id"] for m in self.db.search_world_records(conversation_id=c4, query="Người Ở Lại vẫn nhớ")["memories"]],
            ["m_stay_remembers"],
        )
        # Sim-chat cannot edit T4-erased memory OR casually revive deleted entity
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c4,
                expected_parent_revision=del_sim["revision_id"],
                memory_updates=[{"memory_id": "m_gone_self", "content": "Tamper"}],
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c4,
                expected_parent_revision=del_sim["revision_id"],
                entity_updates=[{"entity_id": "e_gone", "status": "active"}],
            )
        # paradox_grants to deleted entity blocked
        with self.assertRaises(NotFoundError):
            self.db.rollback_to_revision(
                conversation_id=c4,
                target_revision_id=del_sim["revision_id"],
                paradox_grants=[{"entity_id": "e_gone", "scope": "all_pruned"}],
            )
        # reset_world isolates events, FTS, and scene_continuity (and stays rollback-reversible!)
        rev_before_rst = del_sim["revision_id"]
        self.db.apply_outchat_command(
            conversation_id=c4,
            command_type="reset_world",
            payload={"confirm": True, "world_name": "Fresh World"},
        )
        ctx_rst4 = self.db.load_turn_context(conversation_id=c4)
        self.assertEqual(ctx_rst4["recent_events"], [])
        self.assertNotIn("_reset_floor_seq", ctx_rst4["world"]["metadata"])
        sr_rst4 = self.db.search_world_records(conversation_id=c4, query="Rồng cổ đại")
        self.assertEqual(sr_rst4["events"], [])
        self.assertEqual(sr_rst4["memories"], [])
        # Rollback before reset_world restores old world & old events/FTS cleanly!
        self.db.rollback_to_revision(conversation_id=c4, target_revision_id=rev_before_rst)
        self.assertEqual(len(self.db.search_world_records(conversation_id=c4, query="Rồng cổ đại")["events"]), 1)

    # ------------------------------------------------------------------
    # Scenario 25: Sensitive scope warnings, §5 grant chronology & strict T3 Out-chat frame
    # ------------------------------------------------------------------
    def test_25_sensitive_scope_warnings_chronology_and_strict_t3_outchat_frame(self) -> None:
        # 1. Empty world (no sensitive protections) -> granting broad permission produces NO noisy warnings
        c_empty = "conv_25_empty_perm"
        self.db.init_sim_session(
            conversation_id=c_empty,
            world_name="Blank Canvas",
            initial_entities=[{"entity_id": "e_god", "name": "Thần"}],
        )
        p_clean = self.db.apply_outchat_command(
            conversation_id=c_empty,
            command_type="grant_permission",
            payload={
                "permission_id": "p_omni_clean",
                "holder_entity_id": "e_god",
                "target_scope": "*",
                "domain_scope": "*",
                "effective_layer": "sim_reality_edit_granted",
            },
        )
        self.assertNotIn("sensitive_scope_warnings", p_clean)

        # 2. World with Out-chat premise, core world_law, and T3 host -> broad grant triggers rich sensitive_scope_warnings
        c_sens = "conv_25_sensitive_world"
        self.db.init_sim_session(
            conversation_id=c_sens,
            world_name="Sensitive World",
            initial_entities=[
                {"entity_id": "e_t3", "name": "Kael"},
                {"entity_id": "e_grav", "name": "Trọng Lực Sư"},
                {"entity_id": "e_omni", "name": "Toàn Năng Giả"},
            ],
        )
        self.db.apply_outchat_command(
            conversation_id=c_sens,
            command_type="upsert_rule",
            payload={"rule_key": "no_mind_wipe", "rule_kind": "world_law", "title": "Không thể xóa ký ức", "content": "Không sinh vật nào tự xóa ký ức được."},
        )
        prem_res = self.db.apply_outchat_command(
            conversation_id=c_sens,
            command_type="set_outchat_premise",
            payload={"rule_key": "ab_destiny", "title": "Định mệnh A-B", "content": "A và B chắc chắn đến với nhau.", "create_thread": True},
        )
        prem_seq = prem_res["seq_no"]
        self.db.apply_outchat_command(
            conversation_id=c_sens,
            command_type="start_possession",
            payload={
                "host_entity_id": "e_t3",
                "possession_mode": "T3",
                "implanted_memories": [{"memory_id": "m_kael_t3", "content": "Ký ức tầng trên của Kael"}],
            },
        )

        # Narrow non-sensitive permission (gravity only, specific rule) does NOT allow erasing T3 memory
        p_grav = self.db.apply_outchat_command(
            conversation_id=c_sens,
            command_type="grant_permission",
            payload={
                "permission_id": "p_grav",
                "holder_entity_id": "e_grav",
                "target_scope": "law_gravity",
                "domain_scope": "gravity",
                "effective_layer": "sim_reality_edit_granted",
            },
        )
        self.assertNotIn("sensitive_scope_warnings", p_grav)
        with self.assertRaises(T3GuardrailError):
            self.db.commit_sim_turn(
                conversation_id=c_sens,
                expected_parent_revision=p_grav["revision_id"],
                actor_entity_id="e_grav",
                permission_id="p_grav",
                memory_updates=[{"memory_id": "m_kael_t3", "erased": True, "alteration_reason": "Thử vượt miền trọng lực"}],
            )

        # Granting omnipotent permission triggers sensitive_scope_warnings listing premise, world_law, and T3 host!
        p_omni = self.db.apply_outchat_command(
            conversation_id=c_sens,
            command_type="grant_permission",
            payload={
                "permission_id": "p_omni",
                "holder_entity_id": "e_omni",
                "target_scope": "*",
                "domain_scope": "*",
                "conditions": "Chờ người dùng chốt miễn trừ",
                "effective_layer": "sim_reality_edit_granted",
            },
        )
        omni_seq = p_omni["seq_no"]
        self.assertIn("sensitive_scope_warnings", p_omni)
        warn = p_omni["sensitive_scope_warnings"][0]
        self.assertEqual(warn["code"], "BROAD_REALITY_PERMISSION_SENSITIVE_ITEMS")
        items = warn["existing_sensitive_items"]
        self.assertEqual([r["rule_key"] for r in items["outchat_premise_rules"]], ["ab_destiny"])
        self.assertEqual(len(items["outchat_premise_threads"]), 1)
        self.assertEqual([r["rule_key"] for r in items["core_world_laws"]], ["no_mind_wipe"])
        self.assertEqual([e["entity_id"] for e in items["t3_implanted_entities"]], ["e_t3"])

        # load_turn_context exposes §5 chronological seq_no on both OUTCHAT_PREMISE_ACTIVE and SIM_REALITY_EDIT_PERMISSION_ACTIVE
        ctx = self.db.load_turn_context(conversation_id=c_sens)
        prem_alert = next(a for a in ctx["active_rule_alerts"] if a["code"] == "OUTCHAT_PREMISE_ACTIVE")
        perm_alert = next(a for a in ctx["active_rule_alerts"] if a["code"] == "SIM_REALITY_EDIT_PERMISSION_ACTIVE")
        self.assertEqual(prem_alert["refs"]["premise_rules"][0]["created_at_seq"], prem_seq)
        omni_ref = next(p for p in perm_alert["refs"]["permissions"] if p["permission_id"] == "p_omni")
        self.assertEqual(omni_ref["granted_at_seq"], omni_seq)
        self.assertGreater(omni_ref["granted_at_seq"], prem_alert["refs"]["premise_rules"][0]["created_at_seq"])
        self.assertIn("chronology_hint", perm_alert["refs"])

        # Direct Out-chat delete_memory ALWAYS works on T3 implanted memory without any permission needed
        self.db.apply_outchat_command(
            conversation_id=c_sens,
            command_type="delete_memory",
            payload={"memory_id": "m_kael_t3"},
        )
        self.assertEqual(self.db.load_turn_context(conversation_id=c_sens)["memories_by_entity"]["e_t3"], [])

    # ------------------------------------------------------------------
    # Scenario 26: Locked Out-chat axes/rules vs AI-inferred minimal defaults (§11-§12)
    # ------------------------------------------------------------------
    def test_26_locked_outchat_axes_vs_inferred_defaults_world_mechanism(self) -> None:
        # Case A: Tu Tiên universe where user did NOT lock time (AI set inferred_defaults)
        c_open = "conv_26_tutien_open"
        init_o = self.db.init_sim_session(
            conversation_id=c_open,
            world_name="Vũ Trụ Tu Tiên (Mở)",
            ontology_schema={
                "time_model": "tuyến tính",
                "space_model": "3D chuẩn",
                "inferred_defaults": ["time_model", "space_model"],
            },
            initial_entities=[{"entity_id": "e_dainang", "name": "Tiên Đế"}],
            initial_rules=[
                {
                    "rule_key": "default_day_cycle",
                    "rule_kind": "world_law",
                    "title": "Chu kỳ ngày đêm mặc định",
                    "content": "Mặt trời mọc lặn 24 giờ.",
                    "scope": {"origin": "inferred_default"},
                },
                {
                    "rule_key": "explicit_outchat_law",
                    "rule_kind": "world_law",
                    "title": "Luật nền khóa cứng",
                    "content": "Không tồn tại du hành ngược về trước lúc vũ trụ sinh ra.",
                },
            ],
        )
        h_o = init_o["active_head_revision_id"]
        ctx_o = self.db.load_turn_context(conversation_id=c_open)
        self.assertEqual(ctx_o["ontology_axis_authority"]["time_model"], "inferred_default")
        self.assertEqual(ctx_o["ontology_axis_authority"]["space_model"], "inferred_default")
        # Must NOT fire false NONLINEAR alert just because inferred_defaults list exists
        self.assertNotIn("NONLINEAR_WORLD_ONTOLOGY", {a["code"] for a in ctx_o["active_rule_alerts"]})

        # Trying to modify inferred_default without world_mechanism_basis is still rejected
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c_open,
                expected_parent_revision=h_o,
                actor_entity_id="e_dainang",
                ontology_patch={"time_model": "branching_time"},
            )
        # Trying to tamper with locked_axes / inferred_defaults directly in Sim-chat is rejected
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c_open,
                expected_parent_revision=h_o,
                actor_entity_id="e_dainang",
                world_mechanism_basis="Tiên Đế thử mở khóa",
                ontology_patch={"locked_axes": []},
            )
        # Đại Năng naturally bends unlocked inferred_default time_model AND updates inferred_default rule via world_mechanism_basis!
        c1 = self.db.commit_sim_turn(
            conversation_id=c_open,
            expected_parent_revision=h_o,
            actor_entity_id="e_dainang",
            world_mechanism_basis="Đại Năng Tiên Đế vận dụng Thời Gian Pháp Tắc mở dòng thời gian song song",
            ontology_patch={"time_model": "branching_time"},
            rule_updates=[
                {
                    "rule_key": "default_day_cycle",
                    "rule_kind": "amendment",
                    "content": "Hai nhánh thời gian song song có chu kỳ nhật nguyệt độc lập.",
                }
            ],
        )
        h_o = c1["revision_id"]
        ctx_o2 = self.db.load_turn_context(conversation_id=c_open)
        self.assertEqual(ctx_o2["world"]["ontology_schema"]["time_model"], "branching_time")
        self.assertEqual(ctx_o2["ontology_axis_authority"]["time_model"], "inferred_default")
        self.assertIn("NONLINEAR_WORLD_ONTOLOGY", {a["code"] for a in ctx_o2["active_rule_alerts"]})

        # Đại Năng still CANNOT touch an explicit Out-chat world_law using world_mechanism_basis!
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c_open,
                expected_parent_revision=h_o,
                actor_entity_id="e_dainang",
                world_mechanism_basis="Tiên Đế thử phá luật Out-chat khóa cứng",
                rule_updates=[{"rule_key": "explicit_outchat_law", "content": "Phá luôn luật gốc"}],
            )

        # Newer Out-chat explicitly sets time_model='tuyến tính' -> promotes it OUT of inferred_defaults into locked_outchat!
        oc_lock = self.db.apply_outchat_command(
            conversation_id=c_open,
            command_type="set_world_ontology",
            payload={"ontology_patch": {"time_model": "tuyến tính"}},
            expected_parent_revision=h_o,
        )
        h_o = oc_lock["revision_id"]
        self.assertEqual(
            self.db.load_turn_context(conversation_id=c_open)["ontology_axis_authority"]["time_model"],
            "locked_outchat",
        )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c_open,
                expected_parent_revision=h_o,
                actor_entity_id="e_dainang",
                world_mechanism_basis="Tiên Đế thử bẻ lại sau khi Out-chat đã khóa",
                ontology_patch={"time_model": "branching_time"},
            )

        # Case B: Tu Tiên universe WITH explicitly locked linear time (`locked_axes: ["time_model"]`)
        c_locked = "conv_26_tutien_locked"
        init_l = self.db.init_sim_session(
            conversation_id=c_locked,
            world_name="Vũ Trụ Tu Tiên (Khóa Thời Gian)",
            ontology_schema={
                "time_model": "tuyến tính",
                "space_model": "3D chuẩn",
                "locked_axes": ["time_model"],
                "inferred_defaults": ["space_model"],
            },
            initial_entities=[{"entity_id": "e_dainang", "name": "Tiên Đế"}],
        )
        h_l = init_l["active_head_revision_id"]
        ctx_l = self.db.load_turn_context(conversation_id=c_locked)
        self.assertEqual(ctx_l["ontology_axis_authority"]["time_model"], "locked_outchat")
        self.assertEqual(ctx_l["ontology_axis_authority"]["space_model"], "inferred_default")

        # Natural Đại Năng CANNOT bend locked time_model, even with world_mechanism_basis!
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c_locked,
                expected_parent_revision=h_l,
                actor_entity_id="e_dainang",
                world_mechanism_basis="Tiên Đế dùng Thời Gian Pháp Tắc",
                ontology_patch={"time_model": "branching_time"},
            )
        # Same Đại Năng CAN bend unlocked space_model (inferred_default)!
        c_sp = self.db.commit_sim_turn(
            conversation_id=c_locked,
            expected_parent_revision=h_l,
            actor_entity_id="e_dainang",
            world_mechanism_basis="Tiên Đế xé rách không gian mở tiểu thế giới",
            ontology_patch={"space_model": "multi_dimensional"},
        )
        h_l = c_sp["revision_id"]
        self.assertEqual(
            self.db.load_turn_context(conversation_id=c_locked)["world"]["ontology_schema"]["space_model"],
            "multi_dimensional",
        )
        # Once Out-chat explicitly grants sim_reality_edit_granted covering time -> NOW Đại Năng CAN bend locked time_model!
        p_t = self.db.apply_outchat_command(
            conversation_id=c_locked,
            command_type="grant_permission",
            payload={
                "permission_id": "p_time_lord",
                "holder_entity_id": "e_dainang",
                "target_scope": "*",
                "domain_scope": "thời gian",
                "effective_layer": "sim_reality_edit_granted",
            },
            expected_parent_revision=h_l,
        )
        c_tm = self.db.commit_sim_turn(
            conversation_id=c_locked,
            expected_parent_revision=p_t["revision_id"],
            actor_entity_id="e_dainang",
            permission_id="p_time_lord",
            ontology_patch={"time_model": "branching_time"},
        )
        self.assertEqual(
            self.db.load_turn_context(conversation_id=c_locked)["world"]["ontology_schema"]["time_model"],
            "branching_time",
        )

    def test_27_erased_memory_owner_lock_premise_threads_continuity_and_item_basis(
        self,
    ) -> None:
        conv_id = str(uuid.uuid4())
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="Comprehensive Invariant Realm",
            ontology_schema={
                "time": "tuyến tính",
                "locked_axes": ["time_model"],
            },
            initial_entities=[
                {"entity_id": "e1", "name": "Alice", "location_ref": "village"},
                {"entity_id": "e2", "name": "Bob", "location_ref": "village"},
                {
                    "entity_id": "v1",
                    "name": "Hollow Puppet",
                    "location_ref": "village",
                    "state": {"is_empty_vessel": True},
                },
            ],
            initial_items=[
                {
                    "item_id": "i_brk",
                    "name": "Kiếm Gãy",
                    "owner_or_holder": "e1",
                    "location_ref": "village",
                    "operational_state": "broken",
                },
                {
                    "item_id": "i_ring",
                    "name": "Nhẫn Của Bob",
                    "owner_or_holder": "e2",
                    "operational_state": "operational",
                },
            ],
        )
        head = init["active_head_revision_id"]

        # 1. Erased memory cannot be un-erased/edited in Sim-chat without sim_reality_edit_granted;
        #    owner_entity_id cannot be reassigned directly in Sim-chat (§10).
        r_m = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="add_memory",
            payload={"memory_id": "m_sec", "owner_entity_id": "e1", "content": "Bí mật A"},
            expected_parent_revision=head,
        )
        r_m2 = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="add_memory",
            payload={"memory_id": "m_wiped", "owner_entity_id": "e1", "content": "Ký ức bị xóa"},
            expected_parent_revision=r_m["revision_id"],
        )
        r_delm = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="delete_memory",
            payload={"memory_id": "m_wiped"},
            expected_parent_revision=r_m2["revision_id"],
        )
        head = r_delm["revision_id"]

        with self.assertRaises(PermissionDeniedError) as cm_un:
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e1",
                memory_updates=[{"memory_id": "m_wiped", "erased": False}],
            )
        self.assertEqual(cm_un.exception.details.get("rulebook_ref"), "luat_nen_goc.txt#L268-L294")

        with self.assertRaises(PermissionDeniedError) as cm_own:
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e2",
                memory_updates=[{"memory_id": "m_sec", "owner_entity_id": "e2"}],
            )
        self.assertEqual(cm_own.exception.details.get("rulebook_ref"), "luat_nen_goc.txt#L268-L294")

        # Natural mind-stealing works properly by creating a memory on e2 + erasing e1's memory!
        c_steal = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e2",
            world_time="Ngày 1",
            memories=[
                {
                    "memory_id": "m_stolen_copy",
                    "owner_entity_id": "e2",
                    "content": "Bí mật A",
                    "source_basis": "Đánh cắp ký ức từ Alice",
                }
            ],
            memory_updates=[
                {"memory_id": "m_sec", "erased": True, "alteration_reason": "Bị Bob rút ký ức"}
            ],
            events=[
                {
                    "summary": "Alice ở làng ngày 1",
                    "actor_entity_ids": ["e1"],
                    "location_ref": "village",
                }
            ],
        )
        head = c_steal["revision_id"]

        # 2. Auto-stamped world_time on events makes scene_continuity compute elapsed_world_time!
        c_d5 = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e2",
            world_time="Ngày 5",
            events=[{"summary": "Bob ở lâu đài", "actor_entity_ids": ["e2"], "location_ref": "castle"}],
        )
        head = c_d5["revision_id"]
        ctx_cont = self.db.load_turn_context(conversation_id=conv_id, active_entity_ids=["e1"])
        e1_cont = ctx_cont["scene_continuity"]["entities"]["e1"]
        self.assertEqual(e1_cont["last_seen_world_time"], "Ngày 1")
        self.assertEqual(e1_cont["elapsed_world_time"], {"value": 4, "unit": "Ngày"})

        # Single-key dict world_time shorthand ({"day": 1} -> {"day": 6}) also works
        self.assertEqual(
            self.db._compute_linear_time_delta({"day": 1}, {"day": 6}),
            {"value": 5, "unit": "day"},
        )

        # 3. set_outchat_premise(create_thread=True) auto-closes companion thread on revoke/supersede
        r_p1 = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="set_outchat_premise",
            payload={
                "rule_id": "p_fate",
                "rule_key": "fate_ab",
                "title": "A và B định mệnh",
                "content": "A chắc chắn gặp lại B",
                "create_thread": True,
            },
            expected_parent_revision=head,
        )
        # Re-calling set_outchat_premise(create_thread=True) on same rule_key must NOT duplicate active threads
        r_p2 = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="set_outchat_premise",
            payload={
                "rule_key": "fate_ab",
                "title": "A và B định mệnh v2",
                "content": "A chắc chắn cưới B",
                "create_thread": True,
            },
            expected_parent_revision=r_p1["revision_id"],
        )
        ctx_p2 = self.db.load_turn_context(conversation_id=conv_id)
        p_threads = [t for t in ctx_p2["active_threads"] if t["thread_kind"] == "outchat_premise"]
        self.assertEqual(len(p_threads), 1)
        self.assertEqual(p_threads[0]["title"], "A và B định mệnh v2")

        # Revoking the premise rule auto-closes its companion thread & clears OUTCHAT_PREMISE_ACTIVE
        r_rev = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="revoke_rule",
            payload={"rule_key": "fate_ab"},
            expected_parent_revision=r_p2["revision_id"],
        )
        head = r_rev["revision_id"]
        ctx_after_rev = self.db.load_turn_context(conversation_id=conv_id)
        self.assertEqual(
            [t for t in ctx_after_rev["active_threads"] if t["thread_kind"] == "outchat_premise"],
            [],
        )
        self.assertNotIn(
            "OUTCHAT_PREMISE_ACTIVE",
            {a["code"] for a in ctx_after_rev["active_rule_alerts"]},
        )

        # 4. Same-turn T2 memory_updates (edit + erase) + memories (add) must stay consistent
        r_t2 = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "e1", "possession_mode": "T2"},
            expected_parent_revision=head,
        )
        c_t2a = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=r_t2["revision_id"],
            actor_entity_id="e1",
            memories=[
                {"memory_id": "m_t2_edit", "owner_entity_id": "e1", "content": "Bản gốc", "source_basis": "direct_experience"},
                {"memory_id": "m_t2_del", "owner_entity_id": "e1", "content": "Sắp bị xóa", "source_basis": "direct_experience"},
            ],
        )
        c_t2b = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=c_t2a["revision_id"],
            actor_entity_id="e1",
            memory_updates=[
                {"memory_id": "m_t2_edit", "content": "Bản đã sửa"},
                {"memory_id": "m_t2_del", "erased": True, "alteration_reason": "Quên"},
            ],
            memories=[{"memory_id": "m_t2_new", "owner_entity_id": "e1", "content": "Ký ức mới", "source_basis": "direct_experience"}],
        )
        head = c_t2b["revision_id"]
        t2_log = self.db.load_turn_context(conversation_id=conv_id)["user_session_state"][
            "session_meta"
        ]["t2_observer_memories"]
        self.assertEqual(
            [(m["memory_id"], m["content"]) for m in t2_log],
            [("m_t2_edit", "Bản đã sửa"), ("m_t2_new", "Ký ức mới")],
        )

        # 5. Out-chat unlocking locked_axes via inferred_defaults + canonical alias deduplication
        r_unlk = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="set_world_ontology",
            payload={"ontology_patch": {"inferred_defaults": ["time_model"]}},
            expected_parent_revision=head,
        )
        head = r_unlk["revision_id"]
        ctx_unlk = self.db.load_turn_context(conversation_id=conv_id)
        self.assertEqual(ctx_unlk["ontology_axis_authority"]["time_model"], "inferred_default")
        self.assertEqual(ctx_unlk["world"]["ontology_schema"].get("locked_axes", []), [])

        # Missing world_mechanism_basis on open axis returns capability reminder + rulebook_ref
        with self.assertRaises(PermissionDeniedError) as cm_mech:
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e1",
                ontology_patch={"time_model": "branching_time"},
            )
        self.assertEqual(cm_mech.exception.details.get("rulebook_ref"), "luat_nen_goc.txt#L297-L346")

        # Valid world_mechanism_basis updates time_model AND removes stale 'time' alias key!
        c_ont = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e1",
            world_mechanism_basis="Đại năng phân tách dòng thời gian",
            ontology_patch={"time_model": "branching_time"},
        )
        head = c_ont["revision_id"]
        ont_now = self.db.load_turn_context(conversation_id=conv_id)["world"]["ontology_schema"]
        self.assertEqual(ont_now["time_model"], "branching_time")
        self.assertNotIn("time", ont_now)

        # 6. Re-possessing collapsed T4 empty vessel restores status='active'
        r_v_t4 = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "v1", "possession_mode": "T4"},
            expected_parent_revision=head,
        )
        r_v_det = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="detach_possession",
            payload={"return_mode": "admin"},
            expected_parent_revision=r_v_t4["revision_id"],
        )
        v1_det = next(
            e
            for e in self.db.load_turn_context(conversation_id=conv_id, active_entity_ids=["v1"])["entities"]
            if e["entity_id"] == "v1"
        )
        self.assertEqual(v1_det["status"], "inanimate")

        # Collapsed inanimate empty vessel CANNOT initiate autonomous actions as actor_entity_id (§7.3B)
        with self.assertRaises(PermissionDeniedError) as cm_inan:
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=r_v_det["revision_id"],
                actor_entity_id="v1",
                summary="Vỏ rỗng tự đứng dậy nói chuyện",
            )
        self.assertEqual(cm_inan.exception.details.get("rulebook_ref"), "luat_nen_goc.txt#L209-L212")

        # Detaching T2 earlier auto-recorded a confirmed core awareness memory on e1 (searchable via FTS5)
        fts_t2_aw = self.db.search_world_records(
            conversation_id=conv_id, query="chiếm quyền kiểm soát", owner_entity_id="e1"
        )
        self.assertTrue(
            any(m["source_basis"] == "t2_detach_awareness" for m in fts_t2_aw["memories"])
        )

        r_v_re = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "v1", "possession_mode": "T4"},
            expected_parent_revision=r_v_det["revision_id"],
        )
        head = r_v_re["revision_id"]
        v1_re = next(
            e
            for e in self.db.load_turn_context(conversation_id=conv_id, active_entity_ids=["v1"])["entities"]
            if e["entity_id"] == "v1"
        )
        self.assertEqual(v1_re["status"], "active")

        # 7. delete_entity preserves held item at deleted holder's last location & clears dead holder
        r_del_e2 = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="delete_entity",
            payload={"entity_id": "e2"},
            expected_parent_revision=head,
        )
        head = r_del_e2["revision_id"]
        ring_after = next(
            i
            for i in self.db.load_turn_context(conversation_id=conv_id)["items_and_resources"]
            if i["item_id"] == "i_ring"
        )
        self.assertIsNone(ring_after["owner_or_holder"])
        self.assertEqual(ring_after["location_ref"], "village")

        # 8. Multi-node circular parent_identity_id cycle rejected
        r_p_link = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="edit_entity",
            payload={"entity_id": "v1", "parent_identity_id": "e1"},
            expected_parent_revision=head,
        )
        head = r_p_link["revision_id"]
        with self.assertRaises(ValidationError):
            self.db.apply_outchat_command(
                conversation_id=conv_id,
                command_type="edit_entity",
                payload={"entity_id": "e1", "parent_identity_id": "v1"},
                expected_parent_revision=head,
            )

        # 9. Sim-chat item creation & broken->operational restoration require BOTH basis & reason
        with self.assertRaises(ValidationError) as cm_new:
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e1",
                item_updates=[{"name": "Nguyên Anh Đan", "owner_or_holder": "e1"}],
            )
        self.assertEqual(cm_new.exception.details.get("rulebook_ref"), "luat_nen_goc.txt#L349-L375")
        self.assertIn("capabilities", cm_new.exception.message.lower())

        with self.assertRaises(ValidationError) as cm_no_reason:
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e1",
                item_updates=[
                    {
                        "name": "Nguyên Anh Đan",
                        "owner_or_holder": "e1",
                        "acquisition_basis": "crafted_or_manifested",
                    }
                ],
            )
        self.assertEqual(cm_no_reason.exception.details.get("rulebook_ref"), "luat_nen_goc.txt#L349-L375")

        with self.assertRaises(ValidationError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e1",
                item_updates=[
                    {
                        "name": "Dead Prop",
                        "operational_state": "deleted",
                        "acquisition_basis": "neutral_minor_detail",
                        "acquisition_reason": "test",
                    }
                ],
            )

        with self.assertRaises(ValidationError) as cm_rep:
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e1",
                item_updates=[{"item_id": "i_brk", "operational_state": "operational"}],
            )
        self.assertEqual(cm_rep.exception.details.get("rulebook_ref"), "luat_nen_goc.txt#L349-L375")

        # Valid basis + reason succeeds cleanly for both creation and restoration!
        c_ok_items = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e1",
            item_updates=[
                {
                    "item_id": "i_dan",
                    "name": "Nguyên Anh Đan",
                    "owner_or_holder": "e1",
                    "acquisition_basis": "crafted_or_manifested",
                    "acquisition_reason": "Tu sĩ Độ Kiếp vận linh lực ngưng tụ đan dược",
                },
                {
                    "item_id": "i_brk",
                    "operational_state": "operational",
                    "acquisition_basis": "crafted_or_manifested",
                    "acquisition_reason": "Thợ rèn rèn nối lại lưỡi kiếm gãy",
                },
            ],
        )
        head = c_ok_items["revision_id"]
        self.assertIn("i_dan", c_ok_items["applied"]["items"])
        self.assertIn("i_brk", c_ok_items["applied"]["items"])

        # 10. Increasing quantity of an existing item in Sim-chat also requires basis + reason
        with self.assertRaises(ValidationError) as cm_qty:
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e1",
                item_updates=[{"item_id": "i_dan", "quantity": 99}],
            )
        self.assertEqual(cm_qty.exception.details.get("rulebook_ref"), "luat_nen_goc.txt#L349-L375")

        c_qty_ok = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e1",
            item_updates=[
                {
                    "item_id": "i_dan",
                    "quantity": 3,
                    "acquisition_basis": "crafted_or_manifested",
                    "acquisition_reason": "Luyện thêm 2 viên đan bằng linh lực Độ Kiếp",
                }
            ],
        )
        head = c_qty_ok["revision_id"]

        # 11. Smuggling internal "__erased__" sentinel tag when creating new memory in Sim-chat is blocked
        with self.assertRaises(PermissionDeniedError) as cm_tag:
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e1",
                memories=[
                    {
                        "owner_entity_id": "e1",
                        "content": "Smuggled hidden mem",
                        "tags": ["__erased__"],
                    }
                ],
            )
        self.assertEqual(cm_tag.exception.details.get("rulebook_ref"), "luat_nen_goc.txt#L268-L294")

        # 12. Out-chat amend_rule omitting rule_kind preserves outchat_premise, priority_tier=10 & synced thread
        r_pr = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="set_outchat_premise",
            payload={
                "rule_key": "keep_premise",
                "title": "Định mệnh giữ nguyên",
                "content": "Hai người gặp lại nhau",
                "create_thread": True,
            },
            expected_parent_revision=head,
        )
        r_am = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="amend_rule",
            payload={
                "rule_key": "keep_premise",
                "content": "Hai người gặp lại nhau dưới trăng",
            },
            expected_parent_revision=r_pr["revision_id"],
        )
        head = r_am["revision_id"]
        ctx_am = self.db.load_turn_context(conversation_id=conv_id)
        kept_rule = next(r for r in ctx_am["world_rules"] if r["rule_key"] == "keep_premise")
        self.assertEqual(kept_rule["rule_kind"], "outchat_premise")
        self.assertEqual(kept_rule["priority_tier"], 10)
        kept_threads = [t for t in ctx_am["active_threads"] if t["thread_kind"] == "outchat_premise"]
        self.assertEqual(len(kept_threads), 1)
        self.assertEqual(kept_threads[0]["description"], "Hai người gặp lại nhau dưới trăng")

        # 13. Out-chat record_event auto-stamps active world_time for linear scene_continuity
        c_wt = "w5_record_event_wt"
        i_wt = self.db.init_sim_session(
            conversation_id=c_wt,
            world_name="Linear Clock",
            ontology_schema={"time_model": "linear"},
            metadata={"world_time": "Ngày 1"},
            initial_entities=[{"entity_id": "e_oc", "name": "Minh", "location_ref": "harbor"}],
        )
        r_oc_ev = self.db.apply_outchat_command(
            conversation_id=c_wt,
            command_type="record_event",
            payload={
                "summary": "Minh cập cảng ngày đầu",
                "actor_entity_ids": ["e_oc"],
                "location_ref": "harbor",
            },
            expected_parent_revision=i_wt["active_head_revision_id"],
        )
        self.db.commit_sim_turn(
            conversation_id=c_wt,
            expected_parent_revision=r_oc_ev["revision_id"],
            world_time="Ngày 4",
        )
        ctx_wt = self.db.load_turn_context(conversation_id=c_wt, active_entity_ids=["e_oc"])
        self.assertEqual(
            ctx_wt["scene_continuity"]["entities"]["e_oc"]["elapsed_world_time"],
            {"value": 3, "unit": "Ngày"},
        )

    def test_28_stratification_hardening_ontology_t2_memory_layers_and_inanimate_events(
        self,
    ) -> None:
        """End-to-end verification of all 11 red-team stratification hardening fixes."""
        conv_id = "wave6_redteam_hardening"
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="Hardening Test World",
            ontology_schema={
                "time_model": "tuyến tính",
                "space_model": "3D chuẩn",
                "causality_model": "nhân quả thông thường",
                "notes": "Thế giới cổ điển, không có vòng lặp hay phi tuyến hay thời gian cá nhân",
                "locked_axes": ["time_model", "space_model", "causality_model"],
            },
            metadata={"world_time": "Ngày 1"},
            initial_entities=[
                {"entity_id": "e_t3", "name": "Vật Chủ T3", "location_ref": "hall"},
                {"entity_id": "e_mage", "name": "Đại Pháp Sư", "location_ref": "hall"},
                {"entity_id": "e_villager", "name": "Dân Làng", "location_ref": "hall"},
                {"entity_id": "e_host_a", "name": "Xác A", "location_ref": "hall"},
                {"entity_id": "e_host_b", "name": "Xác B", "location_ref": "hall"},
                {
                    "entity_id": "v_empty",
                    "name": "Vỏ Rỗng",
                    "location_ref": "hall",
                    "state": {"is_empty_vessel": True},
                },
            ],
            initial_items=[
                {
                    "item_id": "i_sealed",
                    "name": "Kiếm Phong Ấn",
                    "owner_or_holder": "e_mage",
                    "operational_state": "sealed",
                    "quantity": 1,
                },
                {
                    "item_id": "i_broken",
                    "name": "Bình Nứt",
                    "owner_or_holder": "e_mage",
                    "operational_state": "broken",
                    "quantity": 1,
                },
                {
                    "item_id": "i_active",
                    "name": "Chìa Khóa",
                    "owner_or_holder": "e_mage",
                    "operational_state": "operational",
                    "quantity": 2,
                },
            ],
        )
        head = init["active_head_revision_id"]

        # Fix #9: 'notes' containing 'vòng lặp'/'phi tuyến' must NOT trigger nonlinear alerts or kill linear scene_continuity
        ctx0 = self.db.load_turn_context(conversation_id=conv_id, active_entity_ids=["e_mage"])
        self.assertNotIn("NONLINEAR_WORLD_ONTOLOGY", {a["code"] for a in ctx0["active_rule_alerts"]})
        self.assertTrue(self.db._is_linear_time_ontology(ctx0["world"]["ontology_schema"]))

        # Regression: Real-world descriptive Vietnamese ontology WITH explicit nonlinear=False MUST NOT false-trigger!
        real_world_ont = {
            "space_model": "3 chiều liên tục theo vật lý hiện đại",
            "time_model": "Tuyến tính một chiều",
            "causality_model": "Tuyến tính thực tế",
            "identity_model": "Cá thể sinh học/vật lý riêng biệt, ý thức gắn liền với não bộ",
            "nonlinear": False,
            "time_loop": False,
        }
        self.assertEqual(self.db._detect_nonstandard_ontology(real_world_ont), [])
        self.assertTrue(self.db._is_linear_time_ontology(real_world_ont))
        # Whereas genuine mixed nonlinear prose OR boolean time_loop=True MUST still trigger!
        self.assertTrue(
            bool(
                self.db._detect_nonstandard_ontology(
                    {"time_model": "Tuyến tính nhưng có vòng lặp thời gian", "nonlinear": False}
                )
            )
        )
        self.assertIn(
            "time_loop=true",
            self.db._detect_nonstandard_ontology({"time_model": "Tuyến tính một chiều", "time_loop": True}),
        )

        # Regression: Negated nonlinear markers in standard prose MUST NOT false-fire,
        # while inherently negative nonlinear terms & unnegated clauses MUST still trigger!
        negated_real_world = {
            "time_model": "Tuyến tính một chiều, không có vòng lặp hay đảo ngược thời gian",
            "space_model": "Không gian 3 chiều chuẩn, không phi Euclid",
            "causality_model": "Nhân quả thông thường, không đảo ngược",
            "identity_model": "Một bản ngã riêng biệt, không phân mảnh",
            "nonlinear": False,
        }
        self.assertEqual(self.db._detect_nonstandard_ontology(negated_real_world), [])
        self.assertTrue(self.db._is_linear_time_ontology(negated_real_world))
        self.assertEqual(
            self.db._detect_nonstandard_ontology(
                {
                    "time_model": "Tuyến tính một chiều, không có thời gian đảo ngược",
                    "space_model": "3 chiều chuẩn, không có không gian phi Euclid",
                    "causality_model": "Linear, no time loops",
                }
            ),
            [],
        )
        self.assertTrue(
            self.db._is_linear_time_ontology({"time_model": "Linear, no time loops"})
        )
        # Inherently negative & unnegated nonlinear phrases MUST STILL trigger!
        for nl_ont in (
            {"time_model": "Không có thời gian"},
            {"space_model": "Không có không gian"},
            {"time_model": "no_time"},
            {"time_model": "Không tuyến tính"},
            {"space_model": "Không gian phi Euclid"},
            {"time_model": "Không có vòng lặp, nhưng có phân nhánh"},
        ):
            self.assertTrue(
                bool(self.db._detect_nonstandard_ontology(nl_ont)),
                f"Expected nonlinear detection for {nl_ont}",
            )
        self.assertFalse(self.db._is_linear_time_ontology({"time_model": "Không có thời gian"}))
        self.assertFalse(self.db._is_linear_time_ontology({"time_model": "Không tuyến tính"}))

        # Regression: Partial ontology_patch unlocking/locking ONE axis MUST preserve sibling axes!
        c_part = "wave6_partial_ontology_union"
        init_part = self.db.init_sim_session(
            conversation_id=c_part,
            world_name="Partial Union World",
            ontology_schema={
                "time_model": "Tuyến tính",
                "space_model": "3 chiều chuẩn",
                "causality_model": "Thông thường",
                "identity_model": "Đơn nhất",
                "locked_axes": ["time_model", "identity_model"],
                "inferred_defaults": ["space_model", "causality_model"],
            },
        )
        # Unlock ONLY time_model -> space_model & causality_model MUST remain inferred_default,
        # and identity_model MUST remain locked_outchat!
        r_p1 = self.db.apply_outchat_command(
            conversation_id=c_part,
            command_type="set_world_ontology",
            payload={"ontology_patch": {"inferred_defaults": ["time_model"]}},
            expected_parent_revision=init_part["active_head_revision_id"],
        )
        ctx_p1 = self.db.load_turn_context(conversation_id=c_part)
        self.assertEqual(ctx_p1["ontology_axis_authority"]["time_model"], "inferred_default")
        self.assertEqual(ctx_p1["ontology_axis_authority"]["space_model"], "inferred_default")
        self.assertEqual(ctx_p1["ontology_axis_authority"]["causality_model"], "inferred_default")
        self.assertEqual(ctx_p1["ontology_axis_authority"]["identity_model"], "locked_outchat")
        # Now lock ONLY space_model -> identity_model stays locked, time_model & causality_model stay open!
        r_p2 = self.db.apply_outchat_command(
            conversation_id=c_part,
            command_type="set_world_ontology",
            payload={"ontology_patch": {"locked_axes": ["space_model"]}},
            expected_parent_revision=r_p1["revision_id"],
        )
        ctx_p2 = self.db.load_turn_context(conversation_id=c_part)
        self.assertEqual(ctx_p2["ontology_axis_authority"]["space_model"], "locked_outchat")
        self.assertEqual(ctx_p2["ontology_axis_authority"]["identity_model"], "locked_outchat")
        self.assertEqual(ctx_p2["ontology_axis_authority"]["time_model"], "inferred_default")
        self.assertEqual(ctx_p2["ontology_axis_authority"]["causality_model"], "inferred_default")
        # Explicit empty list still clears inferred_defaults; replace_ontology=True still replaces fully
        r_p3 = self.db.apply_outchat_command(
            conversation_id=c_part,
            command_type="set_world_ontology",
            payload={"ontology_patch": {"inferred_defaults": []}},
            expected_parent_revision=r_p2["revision_id"],
        )
        ctx_p3 = self.db.load_turn_context(conversation_id=c_part)
        self.assertEqual(ctx_p3["world"]["ontology_schema"].get("inferred_defaults"), [])
        self.assertEqual(ctx_p3["ontology_axis_authority"]["time_model"], "locked_outchat")
        self.db.apply_outchat_command(
            conversation_id=c_part,
            command_type="set_world_ontology",
            payload={
                "ontology_schema": {
                    "time_model": "Tuyến tính",
                    "inferred_defaults": ["time_model"],
                },
                "replace_ontology": True,
            },
            expected_parent_revision=r_p3["revision_id"],
        )
        ctx_p4 = self.db.load_turn_context(conversation_id=c_part)
        self.assertEqual(set(ctx_p4["world"]["ontology_schema"].keys()), {"time_model", "inferred_defaults"})

        # Regression: Nested dict-shaped inferred_defaults / locked_axes (e.g. The Backrooms) MUST auto-hoist
        # to canonical top-level axes + axis-name lists on BOTH write AND legacy DB read, preserving authority & alerts!
        c_nest = "wave6_nested_ontology_hoist"
        init_nest = self.db.init_sim_session(
            conversation_id=c_nest,
            world_name="The Backrooms",
            ontology_schema={
                "inferred_defaults": {
                    "space": "Phi Euclid cục bộ (mê cung vàng lặp vô tận)",
                    "time_model": "Tuyến tính theo cảm nhận cá nhân, không có ngày đêm",
                    "causality_model": "Vật lý thông thường cục bộ, ngoại trừ noclip",
                    "memory_model": "Cách ly theo từng chủ thể",
                    "identity_model": "Một bản ngã ổn định trên mỗi sinh thể",
                }
            },
            initial_entities=[{"entity_id": "e_wanderer", "name": "Lữ Khách"}],
        )
        ctx_nest = self.db.load_turn_context(conversation_id=c_nest)
        ont_n = ctx_nest["world"]["ontology_schema"]
        self.assertEqual(ont_n["space_model"], "Phi Euclid cục bộ (mê cung vàng lặp vô tận)")
        self.assertEqual(ont_n["time_model"], "Tuyến tính theo cảm nhận cá nhân, không có ngày đêm")
        self.assertIsInstance(ont_n["inferred_defaults"], list)
        self.assertEqual(ctx_nest["ontology_axis_authority"]["space_model"], "inferred_default")
        self.assertEqual(ctx_nest["ontology_axis_authority"]["time_model"], "inferred_default")
        self.assertIn("NONLINEAR_WORLD_ONTOLOGY", {a["code"] for a in ctx_nest["active_rule_alerts"]})
        # Unlock/modify hoisted inferred_default axis via natural world_mechanism_basis succeeds!
        c_nest_mod = self.db.commit_sim_turn(
            conversation_id=c_nest,
            expected_parent_revision=init_nest["active_head_revision_id"],
            actor_entity_id="e_wanderer",
            world_mechanism_basis="Cơ chế noclip bẻ gãy hành lang Level 0",
            ontology_patch={"space_model": "Mê cung dịch chuyển động"},
        )
        self.assertTrue(c_nest_mod["revision_id"])
        # Legacy DB with raw nested dict still stored on disk ALSO reads cleanly on load!
        with self.db._open_db(c_nest, must_exist=True) as raw_conn:
            raw_conn.execute(
                "UPDATE worlds SET ontology_schema_json = ? WHERE conversation_id = ?",
                (
                    json.dumps(
                        {
                            "inferred_defaults": {
                                "space_model": "Phi Euclid cục bộ",
                                "time_model": "Không có ngày đêm",
                            },
                            "locked_axes": {"identity_model": "Đơn nhất khóa cứng"},
                        },
                        ensure_ascii=False,
                    ),
                    c_nest,
                ),
            )
            raw_conn.commit()
        ctx_leg = self.db.load_turn_context(conversation_id=c_nest)
        self.assertEqual(ctx_leg["world"]["ontology_schema"]["space_model"], "Phi Euclid cục bộ")
        self.assertEqual(ctx_leg["world"]["ontology_schema"]["identity_model"], "Đơn nhất khóa cứng")
        self.assertEqual(ctx_leg["ontology_axis_authority"]["space_model"], "inferred_default")
        self.assertEqual(ctx_leg["ontology_axis_authority"]["identity_model"], "locked_outchat")

        # Fix #1: Sim-chat cannot set status='deleted' or 'pruned_by_rollback' (especially T3 self-delete!)
        r_t3 = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={
                "host_entity_id": "e_t3",
                "possession_mode": "T3",
                "implanted_memories": [
                    {"memory_id": "m_t3_imp", "content": "Ký ức cấy T3 gốc", "tags": ["t3_implanted"]}
                ],
            },
            expected_parent_revision=head,
        )
        head = r_t3["revision_id"]

        with self.assertRaises(T3GuardrailError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_t3",
                entity_updates=[{"entity_id": "e_t3", "status": "deleted"}],
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                entity_updates=[{"entity_id": "e_villager", "status": "pruned_by_rollback"}],
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                entity_updates=[{"name": "Ghost", "status": "deleted"}],
            )

        # Fix #6: search_world_records flags is_host_blind_spot on post-cutoff Out-chat events in T3!
        r_oc_ev = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="record_event",
            payload={"summary": "Lệnh bí mật hậu T3 tại sảnh"},
            expected_parent_revision=head,
        )
        head = r_oc_ev["revision_id"]
        sr_ev = self.db.search_world_records(
            conversation_id=conv_id, query="bí mật hậu T3", record_scope="events"
        )
        self.assertEqual(len(sr_ev["events"]), 1)
        self.assertTrue(sr_ev["events"][0].get("is_host_blind_spot"))

        # Fix #11B: Legacy/manual T3 host without cutoff revision STILL protects t3_implanted memory!
        r_leg = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="add_memory",
            payload={
                "memory_id": "m_t3_nocut",
                "owner_entity_id": "e_villager",
                "content": "Ký ức T3 không có cutoff",
                "source_basis": "t3_implanted_meta",
                "tags": ["t3_implanted"],
            },
            expected_parent_revision=head,
        )
        head = r_leg["revision_id"]
        with self.assertRaises(T3GuardrailError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                memory_updates=[
                    {"memory_id": "m_t3_nocut", "erased": True, "alteration_reason": "Tẩy không quyền"}
                ],
            )

        # Detach T3 to admin for subsequent tests
        r_det_t3 = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="detach_possession",
            payload={"return_mode": "admin"},
            expected_parent_revision=head,
        )
        head = r_det_t3["revision_id"]

        # Fix #2: Time-only permission CANNOT smuggle space/causality or wipe locked_axes,
        # and MUST NOT false-block when world_mechanism_basis is passed alongside time_model!
        r_ptime = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="grant_permission",
            payload={
                "permission_id": "perm_time_only",
                "holder_entity_id": "e_mage",
                "target_scope": "ontology",
                "domain_scope": "thời gian",
                "effective_layer": "sim_reality_edit_granted",
            },
            expected_parent_revision=head,
        )
        head = r_ptime["revision_id"]

        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                permission_id="perm_time_only",
                ontology_patch={
                    "domain": "thời gian",
                    "time_model": "branching_time",
                    "space_model": "non-euclidean",
                },
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                permission_id="perm_time_only",
                ontology_patch={"time_model": "branching_time", "locked_axes": []},
            )
        # Legitimate time-only edit WITH world_mechanism_basis MUST succeed (no false block!)
        c_time_ok = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_mage",
            permission_id="perm_time_only",
            ontology_patch={
                "time_model": "branching_time",
                "world_mechanism_basis": "Quyền năng thời gian mở nhánh",
            },
        )
        head = c_time_ok["revision_id"]

        # Fix #3: 3 Item loopholes (sealed->operational, item_usages repair bypass, existing->deleted & negative qty)
        with self.assertRaises(ValidationError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                item_updates=[{"item_id": "i_sealed", "operational_state": "operational"}],
            )
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                item_usages=[
                    {
                        "item_id": "i_broken",
                        "consume_quantity": 0,
                        "override_reason": "Cầm vỏ chai lách luật",
                        "new_operational_state": "operational",
                    }
                ],
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                item_updates=[{"item_id": "i_active", "operational_state": "deleted"}],
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                item_usages=[{"item_id": "i_active", "new_operational_state": "deleted"}],
            )
        with self.assertRaises(ValidationError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                item_updates=[
                    {
                        "name": "Nợ Âm",
                        "quantity": -5,
                        "acquisition_basis": "neutral_minor_detail",
                        "acquisition_reason": "test âm",
                    }
                ],
            )
        with self.assertRaises(ValidationError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                item_updates=[{"item_id": "i_active", "quantity": -1}],
            )

        # Fix #4: outchat_premise thread title tamper & wrong-domain prune blocked (progress notes still allowed!)
        r_prem = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="set_outchat_premise",
            payload={
                "rule_key": "destiny_bond",
                "title": "A và B mãi có nhân duyên",
                "content": "Hai người luôn có nhân duyên gắn kết.",
                "create_thread": True,
            },
            expected_parent_revision=head,
        )
        head = r_prem["revision_id"]
        prem_tid = r_prem["applied"]["threads"][0]

        # Progress note on description without changing title succeeds freely!
        c_prog = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_mage",
            thread_updates=[{"thread_id": prem_tid, "description": "Cả hai đã chạm mặt tại sảnh."}],
        )
        head = c_prog["revision_id"]

        # Tampering title without permission is blocked!
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                thread_updates=[{"thread_id": prem_tid, "title": "A và B cắt đứt vĩnh viễn"}],
            )

        # Wrong-domain permission ('thời tiết') CANNOT prune destiny premise thread!
        r_pw = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="grant_permission",
            payload={
                "permission_id": "perm_weather",
                "holder_entity_id": "e_mage",
                "target_scope": "*",
                "domain_scope": "thời tiết",
                "effective_layer": "sim_reality_edit_granted",
            },
            expected_parent_revision=head,
        )
        head = r_pw["revision_id"]
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                permission_id="perm_weather",
                thread_updates=[
                    {
                        "thread_id": prem_tid,
                        "status": "pruned",
                        "premise_override_basis": "Đổi mưa gió để cắt nhân duyên",
                    }
                ],
            )

        # Fix #5: Former T2 host mind-wipe MUST NOT wipe T2 Observer's own continuous cross-host memory!
        r_t2a = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "e_host_a", "possession_mode": "T2"},
            expected_parent_revision=head,
        )
        c_t2a = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=r_t2a["revision_id"],
            actor_entity_id="e_host_a",
            memories=[
                {
                    "memory_id": "m_t2_witness",
                    "owner_entity_id": "e_host_a",
                    "content": "Chứng kiến bí mật tại Xác A",
                    "source_basis": "direct_experience",
                }
            ],
        )
        r_t2b = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "e_host_b", "possession_mode": "T2"},
            expected_parent_revision=c_t2a["revision_id"],
        )
        c_wipe_a = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=r_t2b["revision_id"],
            actor_entity_id="e_mage",
            memory_updates=[
                {
                    "memory_id": "m_t2_witness",
                    "erased": True,
                    "alteration_reason": "Kẻ địch tẩy trí nhớ Xác A",
                }
            ],
        )
        head = c_wipe_a["revision_id"]
        t2_obs_mems = self.db.load_turn_context(conversation_id=conv_id)["user_session_state"][
            "session_meta"
        ]["t2_observer_memories"]
        self.assertTrue(any(m["memory_id"] == "m_t2_witness" for m in t2_obs_mems))

        # Fix #7: Sim-chat erased normal memory CAN be naturally restored with alteration_reason (no Out-chat perm!),
        # whereas Out-chat erased memory stays strictly locked without sim_reality_edit_granted!
        r_mem_v = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="batch_update",
            payload={
                "memories": [
                    {"memory_id": "m_sim_wipe", "owner_entity_id": "e_villager", "content": "Nhớ mặt tên trộm"},
                    {"memory_id": "m_oc_wipe", "owner_entity_id": "e_villager", "content": "Ký ức bị Out-chat xóa"},
                ]
            },
            expected_parent_revision=head,
        )
        c_thief = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=r_mem_v["revision_id"],
            actor_entity_id="e_mage",
            memory_updates=[
                {"memory_id": "m_sim_wipe", "erased": True, "alteration_reason": "Bùa tẩy trí nhớ trong truyện"}
            ],
        )
        r_oc_del = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="delete_memory",
            payload={"memory_id": "m_oc_wipe"},
            expected_parent_revision=c_thief["revision_id"],
        )
        head = r_oc_del["revision_id"]

        # Missing alteration_reason on Sim-chat erased memory still blocked
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                memory_updates=[{"memory_id": "m_sim_wipe", "erased": False}],
            )
        # Archmage restoring Sim-chat-erased memory WITH alteration_reason succeeds naturally!
        c_restore_sim = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_mage",
            memory_updates=[
                {
                    "memory_id": "m_sim_wipe",
                    "erased": False,
                    "alteration_reason": "Đại Pháp Sư giải bùa tẩy trí nhớ cho dân làng",
                }
            ],
        )
        head = c_restore_sim["revision_id"]
        restored_v = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["e_villager"]
        )["memories_by_entity"]["e_villager"]
        self.assertTrue(any(m["memory_id"] == "m_sim_wipe" for m in restored_v))

        # Out-chat-erased memory CANNOT be restored in Sim-chat without sim_reality_edit_granted!
        with self.assertRaises(PermissionDeniedError) as cm_oc_res:
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                memory_updates=[
                    {
                        "memory_id": "m_oc_wipe",
                        "erased": False,
                        "alteration_reason": "Cố phục hồi ký ức bị Out-chat xóa",
                    }
                ],
            )
        self.assertEqual(cm_oc_res.exception.details.get("erased_layer"), "outchat")

        # Fix #8: Collapsed inanimate vessel blocked when sole actor inside events.actor_entity_ids,
        # while living mage manipulating/carrying it succeeds cleanly!
        r_v4 = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "v_empty", "possession_mode": "T4"},
            expected_parent_revision=head,
        )
        r_v4_det = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="detach_possession",
            payload={"return_mode": "observer"},
            expected_parent_revision=r_v4["revision_id"],
        )
        head = r_v4_det["revision_id"]
        with self.assertRaises(PermissionDeniedError) as cm_ev_inan:
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                summary="Vỏ rỗng tự đi lại",
                events=[{"summary": "Vỏ rỗng tự đứng dậy", "actor_entity_ids": ["v_empty"]}],
            )
        self.assertEqual(cm_ev_inan.exception.details.get("rulebook_ref"), "luat_nen_goc.txt#L209-L212")

        # Living mage moving the inanimate vessel succeeds with zero false block!
        c_carry = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_mage",
            events=[{"summary": "Đại Pháp Sư khiêng vỏ rỗng đi", "actor_entity_ids": ["e_mage", "v_empty"]}],
        )
        head = c_carry["revision_id"]

        # Fix #11A: Sim-chat permission cannot shadow an Out-chat observer permission ID!
        r_obs_p = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="grant_permission",
            payload={
                "permission_id": "perm_obs_master",
                "holder_entity_id": "observer",
                "target_scope": "*",
                "domain_scope": "*",
                "effective_layer": "sim_reality_edit_granted",
            },
            expected_parent_revision=head,
        )
        head = r_obs_p["revision_id"]
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                permission_updates=[
                    {
                        "permission_id": "perm_obs_master",
                        "holder_entity_id": "e_mage",
                        "target_scope": "local",
                        "domain_scope": "magic",
                        "effective_layer": "sim_only",
                    }
                ],
            )

        # --- Round 2 red-team hardening (7 fixes) ---
        # R2-1: Observer interacting with collapsed inanimate vessel MUST NOT be false-blocked!
        c_obs_v1 = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="observer",
            events=[
                {
                    "summary": "Quan sát viên dịch chuyển vỏ rỗng sang kho",
                    "actor_entity_ids": ["observer", "v_empty"],
                }
            ],
        )
        c_obs_v2 = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=c_obs_v1["revision_id"],
            events=[
                {
                    "summary": "Quan sát viên đặt ấn lên vỏ rỗng",
                    "actor_entity_ids": ["__observer__", "v_empty"],
                }
            ],
        )
        head = c_obs_v2["revision_id"]

        # R2-2: Sim-chat CANNOT revive a pruned_by_rollback entity without sim_reality_edit_granted!
        c_fut = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_mage",
            entity_updates=[{"entity_id": "e_future_npc", "name": "Khách Tương Lai"}],
            memories=[{"owner_entity_id": "e_future_npc", "content": "Ký ức ở nhánh tương lai", "source_basis": "direct_experience"}],
        )
        rb_fut = self.db.rollback_to_revision(
            conversation_id=conv_id,
            target_revision_id=head,
            reason="Tua ngược hủy nhánh tương lai",
        )
        head = rb_fut["active_head_revision_id"]
        with self.assertRaises(NotFoundError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                entity_updates=[{"entity_id": "e_future_npc", "location_ref": "hall"}],
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                entity_updates=[{"entity_id": "e_future_npc", "status": "active"}],
            )

        # R2-3: Deleted or pruned_by_rollback entity CANNOT act as actor_entity_id (while 'dead' corpse/spirit CAN!)
        r_del_hb = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="delete_entity",
            payload={"entity_id": "e_host_b"},
            expected_parent_revision=head,
        )
        head = r_del_hb["revision_id"]
        with self.assertRaises(NotFoundError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_host_b",
                summary="Thực thể đã xóa cố hành động",
            )
        with self.assertRaises(NotFoundError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_future_npc",
                summary="Thực thể pruned cố hành động",
            )
        # In-world 'dead' entity (e.g. ghost/spirit) remains allowed as actor & item holder!
        c_dead_ok = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_mage",
            entity_updates=[{"entity_id": "e_host_a", "status": "dead"}],
        )
        c_ghost_acts = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=c_dead_ok["revision_id"],
            actor_entity_id="e_host_a",
            summary="Linh hồn Xác A thì thầm cảnh báo",
            item_updates=[{"item_id": "i_active", "owner_or_holder": "e_host_a"}],
        )
        head = c_ghost_acts["revision_id"]

        # R2-4: T3 guardrail catches details_json smuggling AND case-insensitive OUTCHAT_COMMAND tags/types!
        r_t3_again = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "e_t3", "possession_mode": "T3"},
            expected_parent_revision=head,
        )
        head = r_t3_again["revision_id"]
        with self.assertRaises(T3GuardrailError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_t3",
                events=[
                    {
                        "summary": "Lách bằng details_json",
                        "details_json": '{"executes_outchat_command": true}',
                    }
                ],
            )
        with self.assertRaises(T3GuardrailError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_t3",
                memories=[
                    {
                        "owner_entity_id": "e_t3",
                        "content": "Lách bằng tag viết hoa",
                        "tags": ["OUTCHAT_COMMAND"],
                    }
                ],
            )
        r_t3_det2 = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="detach_possession",
            payload={"return_mode": "admin"},
            expected_parent_revision=head,
        )
        head = r_t3_det2["revision_id"]

        # R2-5: NaN and Infinity in float fields raise clean ValidationError (never SQLite crash or Inf DB write!)
        for bad_q in (float("nan"), float("inf"), float("-inf"), "NaN", "Infinity"):
            with self.assertRaises(ValidationError):
                self.db.commit_sim_turn(
                    conversation_id=conv_id,
                    expected_parent_revision=head,
                    actor_entity_id="e_mage",
                    item_updates=[
                        {
                            "name": "Số hỏng",
                            "quantity": bad_q,
                            "acquisition_basis": "neutral_minor_detail",
                            "acquisition_reason": "test nan/inf",
                        }
                    ],
                )

        # R2-6: damaged -> operational requires acquisition_basis + reason (both via item_updates & blocked via item_usages!)
        c_dmg = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_mage",
            item_updates=[{"item_id": "i_active", "operational_state": "damaged"}],
        )
        head = c_dmg["revision_id"]
        with self.assertRaises(ValidationError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                item_updates=[{"item_id": "i_active", "operational_state": "operational"}],
            )
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                item_usages=[
                    {
                        "item_id": "i_active",
                        "consume_quantity": 0,
                        "new_operational_state": "operational",
                    }
                ],
            )
        c_rep_dmg = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_mage",
            item_updates=[
                {
                    "item_id": "i_active",
                    "operational_state": "operational",
                    "acquisition_basis": "crafted_or_manifested",
                    "acquisition_reason": "Thợ rèn sửa lại chìa khóa bị nứt",
                }
            ],
        )
        head = c_rep_dmg["revision_id"]

        # R2-7: Assigning item owner_or_holder to a deleted/pruned entity is blocked (freeform org strings still allowed!)
        with self.assertRaises(NotFoundError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                item_updates=[{"item_id": "i_active", "owner_or_holder": "e_host_b"}],
            )
        with self.assertRaises(NotFoundError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                item_updates=[{"item_id": "i_active", "owner_or_holder": "e_future_npc"}],
            )
        # Freeform non-entity holder string succeeds cleanly!
        c_free_holder = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_mage",
            item_updates=[{"item_id": "i_active", "owner_or_holder": "Kho báu Hoàng gia"}],
        )
        head = c_free_holder["revision_id"]

        # --- Round 3 red-team hardening (3 final edge cases) ---
        # R3-1: Sim-chat CANNOT tamper with rule scope.origin (no downgrading locked rule to inferred_default,
        #       no self-locking inferred_default to locked_outchat, no forging locked_outchat on new rule)!
        r_r3_setup = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="batch_update",
            payload={
                "rule_updates": [
                    {
                        "rule_key": "r3_locked_law",
                        "title": "Luật Khóa",
                        "content": "Không có phép thuật.",
                        "scope": {"domain": "magic"},
                    },
                    {
                        "rule_key": "r3_open_law",
                        "title": "Luật Mở",
                        "content": "Phép thuật theo cơ chế tự nhiên.",
                        "scope": {"domain": "magic", "origin": "inferred_default"},
                    },
                ],
                "permissions": [
                    {
                        "permission_id": "perm_magic_god",
                        "holder_entity_id": "e_mage",
                        "target_scope": "*",
                        "domain_scope": "magic",
                        "effective_layer": "sim_reality_edit_granted",
                    }
                ],
                "memories": [
                    {
                        "memory_id": "m_del_owner",
                        "owner_entity_id": "e_villager",
                        "content": "Ký ức trước khi bị xóa",
                    }
                ],
            },
            expected_parent_revision=head,
        )
        head = r_r3_setup["revision_id"]

        # Downgrading locked rule to inferred_default via sim_reality_edit_granted is blocked!
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                permission_id="perm_magic_god",
                rule_updates=[
                    {
                        "rule_key": "r3_locked_law",
                        "content": "Chỉ có phép lửa.",
                        "scope": {"domain": "magic", "origin": "inferred_default"},
                    }
                ],
            )
        # Self-locking an open inferred_default rule to locked_outchat via world_mechanism_basis is blocked!
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                world_mechanism_basis="Cố tự khóa luật mở thành luật Out-chat",
                rule_updates=[
                    {
                        "rule_key": "r3_open_law",
                        "content": "Khóa cứng luật phép thuật.",
                        "scope": {"domain": "magic", "origin": "locked_outchat"},
                    }
                ],
            )
        # Normal edit omitting origin preserves existing origin cleanly!
        c_open_ok = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_mage",
            world_mechanism_basis="Đại Pháp Sư điều chỉnh dòng ma lực tự nhiên",
            rule_updates=[
                {
                    "rule_key": "r3_open_law",
                    "content": "Ma lực hội tụ theo chu kỳ trăng.",
                    "scope": {"domain": "magic"},
                }
            ],
        )
        head = c_open_ok["revision_id"]
        open_rule_now = next(
            r
            for r in self.db.load_turn_context(conversation_id=conv_id)["world_rules"]
            if r["rule_key"] == "r3_open_law"
        )
        self.assertEqual(open_rule_now["scope"].get("origin"), "inferred_default")

        # R3-2: Sim-chat CANNOT edit a memory owned by a deleted entity via memory_updates!
        r_del_v = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="delete_entity",
            payload={"entity_id": "e_villager"},
            expected_parent_revision=head,
        )
        head = r_del_v["revision_id"]
        with self.assertRaises(NotFoundError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                memory_updates=[{"memory_id": "m_del_owner", "content": "Sửa ký ức người đã xóa"}],
            )

        # R3-3: events[].actor_entity_ids rejects deleted / pruned_by_rollback entities (both with & without top-level actor!)
        with self.assertRaises(NotFoundError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                events=[{"summary": "Người đã xóa xuất hiện", "actor_entity_ids": ["e_villager"]}],
            )
        with self.assertRaises(NotFoundError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_mage",
                events=[
                    {
                        "summary": "Nhân vật từ nhánh rollback xuất hiện cùng Pháp Sư",
                        "actor_entity_ids": ["e_mage", "e_future_npc"],
                    }
                ],
            )

        # =====================================================================
        # Round-4 Chained Hardening Verification (6 core fixes + can_unlock_outchat_locks)
        # =====================================================================
        c_r4 = "wave6_round4_hardening"
        init_r4 = self.db.init_sim_session(
            conversation_id=c_r4,
            world_name="Round 4 Hardening World",
            ontology_schema={
                "time_model": "Tuyến tính một chiều, không có vòng lặp",
                "space_model": "3 chiều chuẩn (không phải là không gian phi Euclid)",
                "causality_model": "Nhân quả thông thường",
                "locked_axes": ["time_model", "space_model", "causality_model"],
                "nonlinear": False,
            },
            initial_entities=[
                {"entity_id": "e_t3_r4", "name": "Vật Chủ T3"},
                {"entity_id": "e_god_default", "name": "Thần Mặc Định"},
                {"entity_id": "e_god_unlock_time", "name": "Thần Mở Khóa Thời Gian"},
                {"entity_id": "e_god_unlock_all", "name": "Thần Mở Khóa Toàn Phần"},
                {"entity_id": "e_weather_r4", "name": "Pháp Sư Thời Tiết"},
                {"entity_id": "e_mortal", "name": "Phàm Nhân"},
            ],
            initial_rules=[
                {
                    "rule_id": "r_no_magic",
                    "rule_key": "r_no_magic",
                    "title": "Không có phép thuật",
                    "content": "Thế giới không tồn tại phép thuật.",
                    "scope": {"domain": "magic", "origin": "locked_outchat"},
                },
                {
                    "rule_id": "r_open_r4",
                    "rule_key": "r_open_r4",
                    "title": "Luật mở",
                    "content": "Sương mù dày vào sáng sớm.",
                    "scope": {"domain": "weather", "origin": "inferred_default"},
                },
            ],
        )
        h4 = init_r4["active_head_revision_id"]

        # R4-5 & R4-6: Negation edge cases ("không phải là không gian phi Euclid" -> standard;
        # "Không còn nhân quả thông thường" -> nonstandard)
        self.assertEqual(
            self.db._detect_nonstandard_ontology(
                {"space_model": "3 chiều chuẩn (không phải là không gian phi Euclid)", "nonlinear": False}
            ),
            [],
        )
        self.assertTrue(
            bool(
                self.db._detect_nonstandard_ontology(
                    {"causality_model": "Không còn nhân quả thông thường", "nonlinear": False}
                )
            )
        )

        # Setup untagged Out-chat premise + permissions (default wildcard, time-only unlocker, full unlocker, weather-only)
        r_pr4 = self.db.apply_outchat_command(
            conversation_id=c_r4,
            command_type="set_outchat_premise",
            payload={
                "rule_key": "prem_r4_destiny",
                "title": "Định mệnh chưa gắn domain",
                "content": "Hai nhân vật chắc chắn tái ngộ.",
            },
            expected_parent_revision=h4,
        )
        h4 = r_pr4["revision_id"]
        r_pm4 = self.db.apply_outchat_command(
            conversation_id=c_r4,
            command_type="batch_update",
            payload={
                "permissions": [
                    {
                        "permission_id": "p_god_def",
                        "holder_entity_id": "e_god_default",
                        "target_scope": "*",
                        "domain_scope": "*",
                        "effective_layer": "sim_reality_edit_granted",
                    },
                    {
                        "permission_id": "p_unlock_time",
                        "holder_entity_id": "e_god_unlock_time",
                        "target_scope": "*",
                        "domain_scope": "time",
                        "effective_layer": "sim_reality_edit_granted",
                        "can_unlock_outchat_locks": True,
                    },
                    {
                        "permission_id": "p_unlock_all",
                        "holder_entity_id": "e_god_unlock_all",
                        "target_scope": "*",
                        "domain_scope": "*",
                        "effective_layer": "sim_reality_edit_granted",
                        "can_unlock_outchat_locks": True,
                    },
                    {
                        "permission_id": "p_weather_r4",
                        "holder_entity_id": "e_weather_r4",
                        "target_scope": "*",
                        "domain_scope": "weather",
                        "effective_layer": "sim_reality_edit_granted",
                    },
                ]
            },
            expected_parent_revision=h4,
        )
        h4 = r_pm4["revision_id"]
        # Sensitive scope warning fires and surfaces can_unlock_outchat_locks=True
        self.assertTrue(r_pm4.get("sensitive_scope_warnings"))
        flagged_by_id = {
            gp["permission_id"]: gp
            for gp in r_pm4["sensitive_scope_warnings"][0]["granted_permissions"]
        }
        self.assertFalse(flagged_by_id["p_god_def"]["can_unlock_outchat_locks"])
        self.assertTrue(flagged_by_id["p_unlock_time"]["can_unlock_outchat_locks"])
        self.assertTrue(flagged_by_id["p_unlock_all"]["can_unlock_outchat_locks"])

        # R4-1: Sim-chat CANNOT erase OR refute a post-cutoff meta blind-spot memory of a T3 host!
        r_t3_4 = self.db.apply_outchat_command(
            conversation_id=c_r4,
            command_type="start_possession",
            payload={"host_entity_id": "e_t3_r4", "possession_mode": "T3"},
            expected_parent_revision=h4,
        )
        h4 = r_t3_4["revision_id"]
        r_meta_4 = self.db.apply_outchat_command(
            conversation_id=c_r4,
            command_type="add_memory",
            payload={
                "memory_id": "m_r4_post_meta",
                "owner_entity_id": "e_t3_r4",
                "content": "Lệnh Out-chat mật sau cutoff T3",
                "tags": ["meta"],
                "source_basis": "outchat_meta",
            },
            expected_parent_revision=h4,
        )
        h4 = r_meta_4["revision_id"]
        with self.assertRaises(T3GuardrailError):
            self.db.commit_sim_turn(
                conversation_id=c_r4,
                expected_parent_revision=h4,
                actor_entity_id="e_mortal",
                memory_updates=[{"memory_id": "m_r4_post_meta", "epistemic_status": "refuted"}],
            )
        with self.assertRaises(T3GuardrailError):
            self.db.commit_sim_turn(
                conversation_id=c_r4,
                expected_parent_revision=h4,
                actor_entity_id="e_mortal",
                memory_updates=[
                    {"memory_id": "m_r4_post_meta", "erased": True, "alteration_reason": "Xóa lén"}
                ],
            )

        # R4-3: Narrow 'weather' permission CANNOT revoke untagged outchat_premise by attaching domain='weather'!
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c_r4,
                expected_parent_revision=h4,
                actor_entity_id="e_weather_r4",
                permission_id="p_weather_r4",
                rule_updates=[
                    {
                        "rule_key": "prem_r4_destiny",
                        "action": "revoke",
                        "domain": "weather",
                        "premise_override_basis": "Lách bằng domain weather",
                    }
                ],
            )

        # R4-4: amend_rule with status='revoked' cleanly revokes active premise + closes linked thread (NO split-brain!)
        r_rev_st = self.db.apply_outchat_command(
            conversation_id=c_r4,
            command_type="amend_rule",
            payload={"rule_key": "prem_r4_destiny", "status": "revoked"},
            expected_parent_revision=h4,
        )
        h4 = r_rev_st["revision_id"]
        ctx_r4_rev = self.db.load_turn_context(conversation_id=c_r4)
        self.assertEqual(
            [r for r in ctx_r4_rev["world_rules"] if r["rule_key"] == "prem_r4_destiny"],
            [],
        )
        self.assertEqual(
            [t for t in ctx_r4_rev["active_threads"] if t["title"] == "Định mệnh chưa gắn domain"],
            [],
        )

        # R4-2A: Wildcard permission WITHOUT can_unlock_outchat_locks CANNOT wipe locked_axes / alter inferred_defaults
        #        OR downgrade locked_outchat rule to inferred_default (can still edit axis/rule content!).
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c_r4,
                expected_parent_revision=h4,
                actor_entity_id="e_god_default",
                permission_id="p_god_def",
                ontology_patch={"time_model": "branching_time", "locked_axes": []},
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c_r4,
                expected_parent_revision=h4,
                actor_entity_id="e_god_default",
                permission_id="p_god_def",
                ontology_patch={"inferred_defaults": ["time_model"]},
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c_r4,
                expected_parent_revision=h4,
                actor_entity_id="e_god_default",
                permission_id="p_god_def",
                rule_updates=[
                    {
                        "rule_key": "r_no_magic",
                        "content": "Phép thuật tạm mở",
                        "scope": {"domain": "magic", "origin": "inferred_default"},
                    }
                ],
            )
        # Sim-chat also CANNOT grant can_unlock_outchat_locks via permission_updates!
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c_r4,
                expected_parent_revision=h4,
                actor_entity_id="e_mortal",
                permission_updates=[
                    {
                        "permission_id": "p_sneak",
                        "holder_entity_id": "e_mortal",
                        "effective_layer": "sim_only",
                        "can_unlock_outchat_locks": True,
                    }
                ],
            )

        # R4-2B: Time-only permission WITH can_unlock_outchat_locks=True:
        #   - CANNOT wipe locked_axes=[] (would unlock out-of-scope space/causality!)
        #   - CANNOT add a new lock to locked_axes!
        #   - CAN unlock time_model ONLY -> space_model & causality_model stay locked!
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c_r4,
                expected_parent_revision=h4,
                actor_entity_id="e_god_unlock_time",
                permission_id="p_unlock_time",
                ontology_patch={"locked_axes": []},
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c_r4,
                expected_parent_revision=h4,
                actor_entity_id="e_god_unlock_time",
                permission_id="p_unlock_time",
                ontology_patch={"locked_axes": ["time_model", "space_model", "causality_model", "memory_model"]},
            )
        c_ul_time = self.db.commit_sim_turn(
            conversation_id=c_r4,
            expected_parent_revision=h4,
            actor_entity_id="e_god_unlock_time",
            permission_id="p_unlock_time",
            ontology_patch={"time_model": "Thời gian phân nhánh", "inferred_defaults": ["time_model"]},
        )
        h4 = c_ul_time["revision_id"]
        ctx_ul_t = self.db.load_turn_context(conversation_id=c_r4)
        self.assertEqual(ctx_ul_t["ontology_axis_authority"]["time_model"], "inferred_default")
        self.assertEqual(ctx_ul_t["ontology_axis_authority"]["space_model"], "locked_outchat")
        self.assertEqual(ctx_ul_t["ontology_axis_authority"]["causality_model"], "locked_outchat")

        # R4-2C: Wildcard permission WITH can_unlock_outchat_locks=True:
        #   - CAN downgrade locked_outchat rule 'r_no_magic' -> 'inferred_default' so mortals can evolve magic later!
        #   - STILL CANNOT upgrade open rule 'r_open_r4' -> 'locked_outchat'!
        #   - STILL CANNOT clear inferred_defaults=[] to re-lock open axes!
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c_r4,
                expected_parent_revision=h4,
                actor_entity_id="e_god_unlock_all",
                permission_id="p_unlock_all",
                rule_updates=[
                    {
                        "rule_key": "r_open_r4",
                        "content": "Khóa cứng sương mù từ Sim-chat",
                        "scope": {"domain": "weather", "origin": "locked_outchat"},
                    }
                ],
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c_r4,
                expected_parent_revision=h4,
                actor_entity_id="e_god_unlock_all",
                permission_id="p_unlock_all",
                ontology_patch={"inferred_defaults": []},
            )
        rev_before_magic_unlock = h4
        c_ul_magic = self.db.commit_sim_turn(
            conversation_id=c_r4,
            expected_parent_revision=h4,
            actor_entity_id="e_god_unlock_all",
            permission_id="p_unlock_all",
            rule_updates=[
                {
                    "rule_key": "r_no_magic",
                    "content": "Thần phá bỏ phong ấn: thế giới nay có phép thuật tự do phát triển.",
                    "scope": {"domain": "magic", "origin": "inferred_default"},
                }
            ],
        )
        h4 = c_ul_magic["revision_id"]
        # Mortal can now evolve magic naturally using world_mechanism_basis!
        c_mortal_magic = self.db.commit_sim_turn(
            conversation_id=c_r4,
            expected_parent_revision=h4,
            actor_entity_id="e_mortal",
            world_mechanism_basis="Học viện pháp sư khai phá thêm hệ ma pháp nguyên tố",
            rule_updates=[
                {
                    "rule_key": "r_no_magic",
                    "content": "Thế giới có phép thuật nguyên tố ngũ hành.",
                    "scope": {"domain": "magic"},
                }
            ],
        )
        h4 = c_mortal_magic["revision_id"]
        # Rollback to before magic unlock restores locked_outchat & preserves can_unlock_outchat_locks flag cleanly!
        self.db.rollback_to_revision(conversation_id=c_r4, target_revision_id=rev_before_magic_unlock)
        ctx_rb4 = self.db.load_turn_context(conversation_id=c_r4)
        magic_rb = next(r for r in ctx_rb4["world_rules"] if r["rule_key"] == "r_no_magic")
        self.assertEqual(magic_rb["scope"].get("origin"), "locked_outchat")
        perm_rb_map = {p["permission_id"]: p for p in ctx_rb4["permissions"]}
        self.assertTrue(perm_rb_map["p_unlock_all"]["can_unlock_outchat_locks"])
        self.assertFalse(perm_rb_map["p_god_def"]["can_unlock_outchat_locks"])

    # ------------------------------------------------------------------
    # Scenario 29: Waves 1-3 Trap Suite
    # (Event/Scene Visibility Isolation + Remote Item Access/Location Sync +
    #  Data Safety Health/Backup/Restore/Pre-Reset + Strict Memory & '_' Key Guard)
    # ------------------------------------------------------------------
    def test_29_event_visibility_remote_items_health_backup_and_strict_memory(self) -> None:
        conv_id = "conv_29_waves_1_2_3_traps"
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="Pháo Đài Phân Tầng",
            ontology_schema={
                "space_model": "3D chuẩn",
                "time_model": "tuyến tính",
                "locked_axes": ["space_model", "time_model"],
            },
            initial_entities=[
                {"entity_id": "e_linh", "name": "Linh", "location_ref": "vault"},
                {"entity_id": "e_lan", "name": "Lan", "location_ref": "vault"},
                {"entity_id": "e_sleep", "name": "Bà Ngủ", "location_ref": "vault"},
                {"entity_id": "e_minh", "name": "Minh", "location_ref": "gate"},
                {"entity_id": "e_spy", "name": "Trinh Sát", "location_ref": "corridor"},
                {"entity_id": "e_t3", "name": "Vật Chủ T3", "location_ref": "vault"},
            ],
            initial_items=[
                {
                    "item_id": "i_key",
                    "name": "Chìa Khóa Vàng",
                    "owner_or_holder": "e_linh",
                    "location_ref": "vault",
                },
                {
                    "item_id": "i_vault_chest",
                    "name": "Rương Cất Trong Kho",
                    "owner_or_holder": "e_linh",
                    "location_ref": "secret_cellar",
                },
                {
                    "item_id": "i_minh_potion",
                    "name": "Lọ Thuốc Minh",
                    "owner_or_holder": "e_minh",
                    "location_ref": "gate",
                    "quantity": 3,
                },
            ],
            initial_rules=[
                {
                    "rule_key": "r_destiny",
                    "rule_kind": "outchat_premise",
                    "title": "Tiền đề định mệnh",
                    "content": "Linh và Minh tất sẽ hội ngộ.",
                }
            ],
        )
        head = init["active_head_revision_id"]

        # Wave 2: PRAGMA user_version == 1 immediately after init
        c_ver = sqlite3.connect(str(self.db.get_db_path(conv_id)))
        try:
            self.assertEqual(c_ver.execute("PRAGMA user_version").fetchone()[0], 1)
        finally:
            c_ver.close()

        # Seed Out-chat threads: premise thread (related to e_linh), global thread ([]), off-scene Minh thread
        r_thr = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="batch_update",
            payload={
                "thread_updates": [
                    {
                        "thread_id": "thr_premise_linh",
                        "thread_kind": "outchat_premise",
                        "title": "Tiền đề định mệnh",
                        "related_entity_ids": ["e_linh"],
                    },
                    {
                        "thread_id": "thr_global_storm",
                        "thread_kind": "pending_consequence",
                        "title": "Bão lớn sắp ập đến toàn thành",
                        "related_entity_ids": [],
                    },
                    {
                        "thread_id": "thr_minh_secret",
                        "thread_kind": "entity_plan",
                        "title": "Âm mưu riêng của Minh ở cổng thành",
                        "related_entity_ids": ["e_minh"],
                    },
                ],
                "events": [
                    {
                        "event_id": "ev_oc_hidden",
                        "summary": "Lệnh quản trị ngầm tạo ấn ký mật",
                        "location_ref": "vault",
                        "actor_entity_ids": ["e_linh"],
                        "cause_source": "outchat",
                        "visibility_scope": "outchat_only",
                    }
                ],
            },
            expected_parent_revision=head,
        )
        head = r_thr["revision_id"]

        # === WAVE 1A: Event & Scene Visibility Isolation ===
        # 1) Sim-chat cannot create visibility_scope='outchat_only'
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_linh",
                events=[
                    {
                        "summary": "Cố tạo sự kiện outchat_only từ Sim-chat",
                        "visibility_scope": "outchat_only",
                    }
                ],
            )

        # 2) Secret events in 'vault':
        #    - ev_coloc (default 'colocated'): auto-captures e_linh, e_lan, e_sleep, e_t3 + explicit eavesdropper e_spy
        #    - ev_whisper ('witnesses_only'): strictly e_linh & e_lan (excludes e_sleep in same room!)
        #    - ev_bell ('public'): visible to everyone including e_minh at 'gate'
        c_vis = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_linh",
            events=[
                {
                    "event_id": "ev_coloc",
                    "summary": "Linh mở cơ quan hầm ngầm bí mật mật mã RỒNG_VÀNG",
                    "location_ref": "vault",
                    "actor_entity_ids": ["e_linh"],
                    "witness_entity_ids": ["e_spy"],
                },
                {
                    "event_id": "ev_whisper",
                    "summary": "Linh thì thầm với Lan mật khẩu PHƯỢNG_HOÀNG",
                    "location_ref": "vault",
                    "actor_entity_ids": ["e_linh"],
                    "visibility_scope": "witnesses_only",
                    "witness_entity_ids": ["e_lan"],
                },
                {
                    "event_id": "ev_bell",
                    "summary": "Chuông báo động toàn pháo đài vang rền",
                    "location_ref": "vault",
                    "actor_entity_ids": ["e_linh"],
                    "visibility_scope": "public",
                },
            ],
        )
        head = c_vis["revision_id"]

        # 3) Move Minh into 'vault' on the NEXT turn — Minh MUST STILL NOT see ev_coloc or ev_whisper
        #    in recent_events, scene_continuity, OR search_world_records(owner_entity_id="e_minh")!
        c_minh_walk = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_minh",
            entity_updates=[{"entity_id": "e_minh", "location_ref": "vault"}],
            events=[
                {
                    "event_id": "ev_minh_enter",
                    "summary": "Minh bước vào hầm sau khi mọi chuyện đã xong",
                    "location_ref": "vault",
                    "actor_entity_ids": ["e_minh"],
                }
            ],
        )
        head = c_minh_walk["revision_id"]

        ctx_minh = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["e_minh"]
        )
        minh_ev_ids = {e["event_id"] for e in ctx_minh["recent_events"]}
        self.assertNotIn("ev_coloc", minh_ev_ids)
        self.assertNotIn("ev_whisper", minh_ev_ids)
        self.assertNotIn("ev_oc_hidden", minh_ev_ids)
        self.assertIn("ev_bell", minh_ev_ids)
        self.assertIn("ev_minh_enter", minh_ev_ids)

        # scene_continuity for Minh MUST NOT leak ev_coloc/ev_whisper even when vault gap >= 2 revisions!
        c_gap1 = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_spy",
            summary="Trinh sát tuần tra ngoài hành lang (lượt cách 1)",
        )
        c_gap2 = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=c_gap1["revision_id"],
            actor_entity_id="e_spy",
            summary="Trinh sát tiếp tục tuần tra (lượt cách 2)",
        )
        head = c_gap2["revision_id"]
        ctx_minh_sc = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["e_minh"]
        )
        vault_sc = ctx_minh_sc["scene_continuity"]["locations"].get("vault", {})
        self.assertTrue(vault_sc)
        self.assertNotIn("RỒNG_VÀNG", vault_sc.get("last_event_summary", ""))
        self.assertNotIn("PHƯỢNG_HOÀNG", vault_sc.get("last_event_summary", ""))
        self.assertIn("Minh bước vào hầm", vault_sc.get("last_event_summary", ""))

        # FTS event search scoped to owner_entity_id='e_minh' MUST NOT leak secret vault events!
        s_minh_secret = self.db.search_world_records(
            conversation_id=conv_id,
            query="RỒNG_VÀNG",
            owner_entity_id="e_minh",
            record_scope="events",
        )
        self.assertEqual(s_minh_secret["events"], [])
        # Eavesdropper e_spy CAN see ev_coloc, CANNOT see ev_whisper!
        s_spy_coloc = self.db.search_world_records(
            conversation_id=conv_id,
            query="RỒNG_VÀNG",
            owner_entity_id="e_spy",
            record_scope="events",
        )
        self.assertEqual([e["event_id"] for e in s_spy_coloc["events"]], ["ev_coloc"])
        ctx_sleep = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["e_sleep"]
        )
        sleep_ev_ids = {e["event_id"] for e in ctx_sleep["recent_events"]}
        self.assertIn("ev_coloc", sleep_ev_ids)
        self.assertNotIn("ev_whisper", sleep_ev_ids)
        # Global/Observer load (active_entity_ids=None) sees ALL events including ev_oc_hidden!
        ctx_obs = self.db.load_turn_context(conversation_id=conv_id)
        obs_ev_ids = {e["event_id"] for e in ctx_obs["recent_events"]}
        self.assertTrue({"ev_coloc", "ev_whisper", "ev_bell", "ev_oc_hidden"} <= obs_ev_ids)
        # Internal _visibility_scope/_witness_entity_ids must NOT leak into details or FTS search hits!
        ev_coloc_fmt = next(e for e in ctx_obs["recent_events"] if e["event_id"] == "ev_coloc")
        self.assertEqual(ev_coloc_fmt["visibility_scope"], "colocated")
        self.assertIn("e_spy", ev_coloc_fmt["witness_entity_ids"])
        self.assertNotIn("_visibility_scope", ev_coloc_fmt["details"])
        self.assertEqual(
            self.db.search_world_records(
                conversation_id=conv_id, query="witnesses_only", record_scope="events"
            )["events"],
            [],
        )

        # active_threads scene filtering: for e_linh, hide Minh's private thread while ALWAYS keeping
        # outchat_premise AND global threads (related_entity_ids=[])!
        ctx_linh_thr = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["e_linh"]
        )
        linh_thr_ids = {t["thread_id"] for t in ctx_linh_thr["active_threads"]}
        self.assertIn("thr_premise_linh", linh_thr_ids)
        self.assertIn("thr_global_storm", linh_thr_ids)
        self.assertNotIn("thr_minh_secret", linh_thr_ids)
        # Even for e_spy (unrelated to e_linh), outchat_premise MUST still be visible!
        ctx_spy_thr = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["e_spy"]
        )
        spy_thr_ids = {t["thread_id"] for t in ctx_spy_thr["active_threads"]}
        self.assertIn("thr_premise_linh", spy_thr_ids)
        self.assertIn("thr_global_storm", spy_thr_ids)
        self.assertNotIn("thr_minh_secret", spy_thr_ids)

        # Legacy DB compatibility: raw event without _visibility_scope in details_json is visible ONLY to actors
        # when filtered by active_entity_ids (NOT to walk-ins at same location)!
        c_leg = sqlite3.connect(str(self.db.get_db_path(conv_id)))
        try:
            wid_leg = c_leg.execute("SELECT world_id FROM worlds WHERE conversation_id = ?", (conv_id,)).fetchone()[0]
            c_leg.execute(
                """
                INSERT INTO sim_events (
                    event_id, world_id, revision_id, event_type, summary, details_json,
                    actor_entity_ids_json, location_ref, cause_source, created_at
                ) VALUES (?, ?, ?, 'action', 'Sự kiện cũ không có nhãn visibility', '{}', '["e_linh"]', 'vault', 'sim_action', '2026-01-01T00:00:00Z')
                """,
                ("ev_legacy_novis", wid_leg, head),
            )
            c_leg.commit()
        finally:
            c_leg.close()
        ctx_minh_leg = self.db.load_turn_context(conversation_id=conv_id, active_entity_ids=["e_minh"])
        self.assertNotIn("ev_legacy_novis", {e["event_id"] for e in ctx_minh_leg["recent_events"]})
        ctx_linh_leg = self.db.load_turn_context(conversation_id=conv_id, active_entity_ids=["e_linh"])
        self.assertIn("ev_legacy_novis", {e["event_id"] for e in ctx_linh_leg["recent_events"]})
        # Clean up synthetic raw row so FTS parity check stays exact
        c_leg2 = sqlite3.connect(str(self.db.get_db_path(conv_id)))
        try:
            c_leg2.execute("DELETE FROM sim_events WHERE event_id = 'ev_legacy_novis'")
            c_leg2.commit()
        finally:
            c_leg2.close()

        # T3 host blind spot remains strictly tagged on post-cutoff Out-chat events
        r_t3 = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "e_t3", "possession_mode": "T3"},
            expected_parent_revision=head,
        )
        r_oc_after_t3 = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="batch_update",
            payload={
                "events": [
                    {
                        "event_id": "ev_oc_t3_blind",
                        "summary": "Thay đổi ngầm sau mốc đóng băng T3",
                        "location_ref": "vault",
                        "actor_entity_ids": ["e_t3"],
                        "cause_source": "outchat",
                        "visibility_scope": "public",
                    }
                ]
            },
            expected_parent_revision=r_t3["revision_id"],
        )
        ctx_t3 = self.db.load_turn_context(conversation_id=conv_id, active_entity_ids=["e_t3"])
        ev_t3_blind = next(e for e in ctx_t3["recent_events"] if e["event_id"] == "ev_oc_t3_blind")
        self.assertTrue(ev_t3_blind.get("is_host_blind_spot"))
        r_t3_det = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="detach_possession",
            payload={"return_mode": "admin"},
            expected_parent_revision=r_oc_after_t3["revision_id"],
        )
        head = r_t3_det["revision_id"]

        # === WAVE 1B: Remote Item Access / Transfer Guard & Location Sync ===
        # Move Linh to 'tower' -> carried 'i_key' (was at 'vault') auto-normalizes location_ref="",
        # while stored 'i_vault_chest' (at 'secret_cellar') stays at 'secret_cellar'!
        c_move = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_linh",
            entity_updates=[{"entity_id": "e_linh", "location_ref": "tower"}],
        )
        head = c_move["revision_id"]
        items_after_move = {
            i["item_id"]: i for i in self.db.load_turn_context(conversation_id=conv_id)["items_and_resources"]
        }
        self.assertEqual(items_after_move["i_key"]["location_ref"], "")
        self.assertEqual(items_after_move["i_vault_chest"]["location_ref"], "secret_cellar")

        # Now e_linh is at 'tower' (carrying i_key) and e_minh is at 'vault' (carrying i_minh_potion at 'gate'—wait move Minh's potion to vault via Minh's move? Earlier Minh moved gate->vault so i_minh_potion normalized to "" following Minh at 'vault'!)
        self.assertEqual(items_after_move["i_minh_potion"]["location_ref"], "")

        # 1) Cross-location item USAGE without access_basis -> BLOCKED (InvalidItemError)!
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_linh",
                item_usages=[{"item_id": "i_vault_chest", "consume_quantity": 0}],
            )
        # With explicit access_basis (remote magic/skill) -> ALLOWED!
        c_rem_use = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_linh",
            item_usages=[
                {
                    "item_id": "i_vault_chest",
                    "consume_quantity": 0,
                    "access_basis": "Linh mở khóa rương từ xa bằng truyền âm phù",
                }
            ],
        )
        head = c_rem_use["revision_id"]

        # 2) Cross-location item TRANSFER (e_linh at 'tower' -> e_minh at 'vault') without access_basis -> BLOCKED!
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_linh",
                item_updates=[{"item_id": "i_key", "owner_or_holder": "e_minh"}],
            )
        # With explicit access_basis (courier/teleport) -> ALLOWED!
        c_rem_xfer = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_linh",
            item_updates=[
                {
                    "item_id": "i_key",
                    "owner_or_holder": "e_minh",
                    "access_basis": "Chim ưng đưa thư bay từ tháp xuống hầm mang theo chìa khóa",
                }
            ],
        )
        head = c_rem_xfer["revision_id"]

        # 3) Same-turn "handover then leave room" (e_minh & e_lan both start in 'vault', Minh hands i_key to Lan AND walks out to 'gate')
        #    MUST SUCCEED without false block thanks to before_state colocation check!
        c_hand_leave = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_minh",
            entity_updates=[{"entity_id": "e_minh", "location_ref": "gate"}],
            item_updates=[{"item_id": "i_key", "owner_or_holder": "e_lan"}],
        )
        head = c_hand_leave["revision_id"]
        # Dropping i_key (owner_or_holder=None) auto-stamps Lan's room ('vault')!
        c_drop = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_lan",
            item_updates=[{"item_id": "i_key", "owner_or_holder": None}],
        )
        head = c_drop["revision_id"]
        dropped_key = next(
            i for i in self.db.load_turn_context(conversation_id=conv_id)["items_and_resources"] if i["item_id"] == "i_key"
        )
        self.assertIsNone(dropped_key["owner_or_holder"])
        self.assertEqual(dropped_key["location_ref"], "vault")

        # === WAVE 3: Strict Memory Accuracy (Level 1) + Freeform JSON '_' Key Guard ===
        # 1) Missing or empty source_basis in Sim-chat -> ValidationError with §10 rulebook_ref
        for bad_sb in (None, "", "   "):
            with self.assertRaises(ValidationError) as cm_sb:
                self.db.commit_sim_turn(
                    conversation_id=conv_id,
                    expected_parent_revision=head,
                    actor_entity_id="e_linh",
                    memories=[
                        {
                            "owner_entity_id": "e_linh",
                            "content": "Biết mật mã mà không có nguồn",
                            **({"source_basis": bad_sb} if bad_sb is not None else {}),
                        }
                    ],
                )
            self.assertEqual(cm_sb.exception.details.get("rulebook_ref"), "luat_nen_goc.txt#L268-L294")

        # 2) Uncertain/rumor/inferred source_basis CANNOT be marked epistemic_status='confirmed' in Sim-chat!
        for uncertain_sb in (
            "rumor",
            "hearsay from tavern",
            "inferred_from_clues",
            "tin đồn ngoài chợ",
            "suy đoán từ dấu vết",
            "nghe lỏm một phần qua cửa",
        ):
            with self.assertRaises(ValidationError) as cm_unc:
                self.db.commit_sim_turn(
                    conversation_id=conv_id,
                    expected_parent_revision=head,
                    actor_entity_id="e_linh",
                    memories=[
                        {
                            "owner_entity_id": "e_linh",
                            "content": "Tin chưa kiểm chứng bị ghi nhầm là confirmed",
                            "source_basis": uncertain_sb,
                            "epistemic_status": "confirmed",
                        }
                    ],
                )
            self.assertIn("subjective", str(cm_unc.exception).lower())

        # Verify MCP schema cleanly separates partial overhearing from witness_entity_ids
        # and objective epistemic_status from subjective conviction
        mcp_resp = SimWorldMCPServer(db=self.db).handle_message(
            json.dumps({"jsonrpc": "2.0", "id": 290, "method": "tools/list", "params": {}}).encode("utf-8")
        )
        assert mcp_resp is not None
        mcp_tools = {t["name"]: t for t in mcp_resp["result"]["tools"]}
        commit_props = mcp_tools["commit_sim_turn"]["inputSchema"]["properties"]
        mem_ep_desc = commit_props["memories"]["items"]["properties"]["epistemic_status"]["description"].lower()
        ev_wit_desc = commit_props["events"]["items"]["properties"]["witness_entity_ids"]["description"].lower()
        self.assertIn("subjective", mem_ep_desc)
        self.assertIn("partially overheard", ev_wit_desc)
        self.assertIn("do not put them here", ev_wit_desc)

        # Correctly tagging rumor as 'unverified' and deduction as 'inferred' succeeds!
        c_mem_ok = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_linh",
            memories=[
                {
                    "memory_id": "m_rumor_ok",
                    "owner_entity_id": "e_linh",
                    "content": "Tin đồn kho báu ở tháp Bắc",
                    "source_basis": "tin đồn ngoài chợ",
                    "epistemic_status": "unverified",
                },
                {
                    "memory_id": "m_infer_ok",
                    "owner_entity_id": "e_linh",
                    "content": "Suy đoán Minh đã cầm chìa khóa",
                    "source_basis": "inferred_from_clues",
                    "epistemic_status": "inferred",
                },
            ],
        )
        head = c_mem_ok["revision_id"]

        # _edit_memory in Sim-chat CANNOT clear source_basis or promote rumor -> confirmed without new source_basis!
        with self.assertRaises(ValidationError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_linh",
                memory_updates=[{"memory_id": "m_rumor_ok", "source_basis": ""}],
            )
        with self.assertRaises(ValidationError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_linh",
                memory_updates=[{"memory_id": "m_rumor_ok", "epistemic_status": "confirmed"}],
            )
        # Promoting rumor -> confirmed WITH a new verified source_basis succeeds!
        c_mem_verify = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_linh",
            memory_updates=[
                {
                    "memory_id": "m_rumor_ok",
                    "epistemic_status": "confirmed",
                    "source_basis": "direct_experience",
                    "alteration_reason": "Linh đích thân tới tháp Bắc nhìn thấy kho báu",
                }
            ],
        )
        head = c_mem_verify["revision_id"]

        # 3) AI-supplied '_'-prefixed keys inside Sim-chat freeform JSON are strictly blocked (including nested),
        #    while engine-stamped internal keys (_acquisition) are preserved across normal updates!
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_linh",
                entity_updates=[{"entity_id": "e_linh", "state_patch": {"_t3_implanted_seal": True}}],
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_linh",
                events=[{"summary": "Lách details", "details": {"nested": {"_visibility_scope": "public"}}}],
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_linh",
                item_updates=[{"item_id": "i_key", "properties": {"_acquisition": {"basis": "fake"}}}],
            )
        # Create item with acquisition_basis, then update normal properties -> engine _acquisition survives!
        c_it_new = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_linh",
            item_updates=[
                {
                    "item_id": "i_crafted_ring",
                    "name": "Nhẫn Khắc Ấn",
                    "owner_or_holder": "e_linh",
                    "acquisition_basis": "crafted_or_manifested",
                    "acquisition_reason": "Linh tự rèn nhẫn tại tháp",
                }
            ],
        )
        c_it_prop = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=c_it_new["revision_id"],
            actor_entity_id="e_linh",
            item_updates=[{"item_id": "i_crafted_ring", "properties": {"color": "silver"}}],
        )
        head = c_it_prop["revision_id"]
        ring_item = next(
            i for i in self.db.load_turn_context(conversation_id=conv_id)["items_and_resources"] if i["item_id"] == "i_crafted_ring"
        )
        self.assertEqual(ring_item["properties"]["color"], "silver")
        self.assertEqual(ring_item["properties"]["_acquisition"]["basis"], "crafted_or_manifested")

        # === WAVE 2: Health Check + Backup/Restore (Tamper Detection + Rebind) + Pre-Reset Backup + CLI ===
        health = self.db.check_world_health(conversation_id=conv_id)
        self.assertTrue(health["healthy"])
        self.assertEqual(health["schema_version"], 1)
        self.assertEqual(health["integrity_check"], "ok")
        self.assertEqual(health["foreign_key_violations"], 0)
        self.assertTrue(health["fts_parity"]["ok"])

        # Online WAL-safe backup + restore into a new conversation ID + tamper detection!
        bk = self.db.backup_world(conversation_id=conv_id)
        bk_path = Path(bk["backup_path"])
        self.assertTrue(bk_path.is_file())
        self.assertTrue(Path(bk["manifest_path"]).is_file())

        restored_conv = "conv_29_restored_copy"
        rst_info = self.db.restore_world(
            input_path=bk_path, target_conversation_id=restored_conv
        )
        self.assertTrue(rst_info["manifest_verified"])
        self.assertEqual(rst_info["rebound_from_conversation_id"], conv_id)
        self.assertTrue(rst_info["health"]["healthy"])
        ctx_rst = self.db.load_turn_context(conversation_id=restored_conv)
        self.assertEqual(ctx_rst["world"]["name"], "Pháo Đài Phân Tầng")

        # Tampering with backup file fails SHA-256 verification cleanly!
        tampered_bk = self.tmp_path / "tampered.db"
        tampered_bk.write_bytes(bk_path.read_bytes() + b"TAMPER")
        Path(f"{tampered_bk}.manifest.json").write_text(
            Path(bk["manifest_path"]).read_text(encoding="utf-8"), encoding="utf-8"
        )
        with self.assertRaises(ValidationError):
            self.db.restore_world(input_path=tampered_bk, target_conversation_id="conv_should_fail")

        # Pre-reset automatic physical backup on reset_world!
        r_reset = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="reset_world",
            payload={"confirm": True, "world_name": "Thế Giới Sau Reset"},
            expected_parent_revision=head,
        )
        pre_bk = r_reset["applied"].get("pre_reset_backup_path")
        self.assertIsNotNone(pre_bk)
        self.assertTrue(Path(pre_bk).is_file())
        c_pre = sqlite3.connect(str(pre_bk))
        try:
            self.assertEqual(c_pre.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            old_name = c_pre.execute("SELECT name FROM worlds WHERE conversation_id = ?", (conv_id,)).fetchone()[0]
            self.assertEqual(old_name, "Pháo Đài Phân Tầng")
        finally:
            c_pre.close()

        # CLI smoke check: python -m sim_engine.db health
        proc_h = subprocess.run(
            [sys.executable, "-m", "sim_engine.db", "--worlds-dir", str(self.worlds_dir), "health", restored_conv],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_h.returncode, 0, msg=proc_h.stdout + proc_h.stderr)
        cli_health = json.loads(proc_h.stdout)
        self.assertTrue(cli_health["healthy"])

        # FTS mismatch detection on corrupted restored_conv copy
        c_cor = sqlite3.connect(str(self.db.get_db_path(restored_conv)))
        try:
            c_cor.execute("DELETE FROM memories_fts")
            c_cor.commit()
        finally:
            c_cor.close()
        bad_health = self.db.check_world_health(conversation_id=restored_conv)
        self.assertFalse(bad_health["healthy"])
        self.assertFalse(bad_health["fts_parity"]["ok"])

        # === SCENE-GROUP SEARCH (owner_entity_ids) & CONDITIONAL TIME_JUMP_DUE_THREADS ===
        c_grp = "conv_29_group_search_and_due_jump"
        init_g = self.db.init_sim_session(
            conversation_id=c_grp,
            world_name="Thế Giới Nhóm Cảnh & Nhảy Thời Gian",
            ontology_schema={"time_model": "tuyến tính", "space_model": "3D chuẩn"},
            metadata={"world_time": "Ngày 1"},
            initial_entities=[
                {"entity_id": "e_linh", "name": "Linh", "location_ref": "hall"},
                {"entity_id": "e_lan", "name": "Lan", "location_ref": "hall"},
                {"entity_id": "e_minh", "name": "Minh", "location_ref": "dungeon"},
            ],
        )
        hg = init_g["active_head_revision_id"]
        # Turn 1 (Day 1): Linh, Lan, Minh each record a memory containing keyword 'NGỌC_TỶ' + separate secret events
        cg1 = self.db.commit_sim_turn(
            conversation_id=c_grp,
            expected_parent_revision=hg,
            actor_entity_id="e_linh",
            memories=[
                {
                    "memory_id": "mg_linh",
                    "owner_entity_id": "e_linh",
                    "content": "Linh nhớ dấu ấn NGỌC_TỶ trên cánh cửa",
                    "source_basis": "direct_experience",
                },
                {
                    "memory_id": "mg_lan",
                    "owner_entity_id": "e_lan",
                    "content": "Lan nghe kể về NGỌC_TỶ trong thư viện",
                    "source_basis": "told_by:scholar",
                },
                {
                    "memory_id": "mg_minh",
                    "owner_entity_id": "e_minh",
                    "content": "Minh giấu NGỌC_TỶ thật dưới hầm tối",
                    "source_basis": "direct_experience",
                },
            ],
            events=[
                {
                    "event_id": "evg_hall",
                    "summary": "Linh và Lan thảo luận manh mối NGỌC_TỶ ở đại sảnh",
                    "location_ref": "hall",
                    "actor_entity_ids": ["e_linh"],
                },
                {
                    "event_id": "evg_dungeon",
                    "summary": "Minh lén chôn NGỌC_TỶ dưới hầm tối",
                    "location_ref": "dungeon",
                    "actor_entity_ids": ["e_minh"],
                },
            ],
            thread_updates=[
                {
                    "thread_id": "th_due_reinforce",
                    "thread_kind": "pending_consequence",
                    "title": "Quân tiếp viện tới cổng thành",
                    "due_trigger": "Sau 3 ngày kể từ Ngày 1",
                    "related_entity_ids": ["e_linh"],
                }
            ],
        )
        hg = cg1["revision_id"]

        # Scene-group search for [e_linh, e_lan] returns ONLY Linh & Lan's memories (grouped) and ONLY hall event!
        sg = self.db.search_world_records(
            conversation_id=c_grp,
            query="NGỌC_TỶ",
            owner_entity_ids=["e_linh", "e_lan"],
            record_scope="all",
        )
        self.assertEqual(set(sg["owner_entity_ids"]), {"e_linh", "e_lan"})
        self.assertEqual({m["memory_id"] for m in sg["memories"]}, {"mg_linh", "mg_lan"})
        self.assertEqual(set(sg["memories_by_owner"].keys()), {"e_linh", "e_lan"})
        self.assertIn("isolation_notice", sg)
        self.assertEqual([e["event_id"] for e in sg["events"]], ["evg_hall"])

        # Empty owner_entity_ids=[] returns strictly empty (NEVER falls back to global leak!)
        sg_empty = self.db.search_world_records(
            conversation_id=c_grp,
            query="NGỌC_TỶ",
            owner_entity_ids=[],
            record_scope="all",
        )
        self.assertEqual(sg_empty["memories"], [])
        self.assertEqual(sg_empty["events"], [])

        # Paradox search via owner_entity_ids works and stays isolated
        cg_branch = self.db.commit_sim_turn(
            conversation_id=c_grp,
            expected_parent_revision=hg,
            actor_entity_id="e_linh",
            memories=[
                {
                    "memory_id": "mg_px",
                    "owner_entity_id": "e_linh",
                    "content": "Ký ức nghịch lý NGỌC_TỶ vỡ đôi",
                    "source_basis": "direct_experience",
                }
            ],
        )
        self.assertTrue(cg_branch["revision_id"])
        self.db.rollback_to_revision(
            conversation_id=c_grp,
            target_revision_id=hg,
            reason="Tua ngược kiểm tra paradox owner_entity_ids",
            paradox_grants=[{"entity_id": "e_linh", "scope": "own_memories"}],
        )
        sg_px = self.db.search_world_records(
            conversation_id=c_grp,
            query="vỡ đôi",
            owner_entity_ids=["e_linh", "e_lan"],
            include_paradox=True,
        )
        self.assertEqual([m["memory_id"] for m in sg_px["paradox_memories"]], ["mg_px"])
        sg_px_other = self.db.search_world_records(
            conversation_id=c_grp,
            query="vỡ đôi",
            owner_entity_ids=["e_lan"],
            include_paradox=True,
        )
        self.assertEqual(sg_px_other["paradox_memories"], [])

        # Before time jump (still Day 1): TIME_JUMP_DUE_THREADS MUST NOT fire!
        ctx_no_jump = self.db.load_turn_context(
            conversation_id=c_grp, active_entity_ids=["e_linh"]
        )
        self.assertNotIn(
            "TIME_JUMP_DUE_THREADS",
            {a["code"] for a in ctx_no_jump["active_rule_alerts"]},
        )

        # Advance world_time to Ngày 5 (linear jump!) -> TIME_JUMP_DUE_THREADS fires cleanly with due thread!
        cg_jump = self.db.commit_sim_turn(
            conversation_id=c_grp,
            expected_parent_revision=hg,
            actor_entity_id="e_minh",
            world_time="Ngày 5",
            summary="Bốn ngày trôi qua ngoài hầm",
        )
        hg = cg_jump["revision_id"]
        ctx_jump = self.db.load_turn_context(
            conversation_id=c_grp, active_entity_ids=["e_linh"]
        )
        due_alert = next(
            (a for a in ctx_jump["active_rule_alerts"] if a["code"] == "TIME_JUMP_DUE_THREADS"),
            None,
        )
        self.assertIsNotNone(due_alert)
        assert due_alert is not None
        self.assertEqual(due_alert["refs"]["due_thread_ids"], ["th_due_reinforce"])
        self.assertEqual(due_alert["refs"]["current_world_time"], "Ngày 5")

        # Switch world ontology to non-linear time_loop (§11) -> TIME_JUMP_DUE_THREADS MUST auto-silence!
        r_nl_g = self.db.apply_outchat_command(
            conversation_id=c_grp,
            command_type="set_world_ontology",
            payload={"ontology_schema": {"time_model": "time_loop"}, "replace_ontology": True},
            expected_parent_revision=hg,
        )
        self.assertTrue(r_nl_g["revision_id"])
        ctx_nl = self.db.load_turn_context(
            conversation_id=c_grp, active_entity_ids=["e_linh"]
        )
        self.assertNotIn(
            "TIME_JUMP_DUE_THREADS",
            {a["code"] for a in ctx_nl["active_rule_alerts"]},
        )

    def test_30_redteam_round4_stratification_and_remote_item_hardening(self) -> None:
        """Regression suite for all 12 super-chained red-team hardening fixes + anti-false-block checks."""
        conv_id = "wave8_redteam_12_fixes"
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="Red-Team Round 4 World",
            ontology_schema={
                "time_model": "tuyến tính",
                "space_model": "3d chuẩn",
                "causality_model": "thông thường",
                "locked_axes": ["time_model", "space_model", "causality_model"],
            },
            metadata={"world_time": "Ngày 1"},
            initial_entities=[
                {"entity_id": "e_a", "name": "An", "location_ref": "tower"},
                {"entity_id": "e_a2", "name": "Ánh", "location_ref": "tower"},
                {"entity_id": "e_b", "name": "Bình", "location_ref": "vault"},
                {"entity_id": "e_del", "name": "Bóng Mờ", "location_ref": "vault"},
                {
                    "entity_id": "v_empty",
                    "name": "Hình Nhân",
                    "location_ref": "tower",
                    "state": {"is_empty_vessel": True},
                },
            ],
            initial_items=[
                {
                    "item_id": "i_vault",
                    "name": "Rương Cổ",
                    "location_ref": "vault",
                    "operational_state": "operational",
                    "quantity": 3,
                },
                {
                    "item_id": "i_b_sword",
                    "name": "Kiếm Của Bình",
                    "owner_or_holder": "e_b",
                    "operational_state": "operational",
                    "quantity": 1,
                },
            ],
            initial_threads=[
                {
                    "thread_id": "th_due_0",
                    "thread_kind": "pending_consequence",
                    "title": "Hẹn công thành",
                    "due_trigger": "Ngày 5",
                }
            ],
        )
        head = init["active_head_revision_id"]

        # 1. A6a: Immediate Out-chat time skip (0 prior events!) computes elapsed time & fires TIME_JUMP_DUE_THREADS
        r_skip = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="update_world",
            payload={"metadata_patch": {"world_time": "Ngày 6"}},
            expected_parent_revision=head,
        )
        head = r_skip["revision_id"]
        ctx_skip = self.db.load_turn_context(conversation_id=conv_id, active_entity_ids=["e_a"])
        self.assertEqual(
            ctx_skip["scene_continuity"]["entities"]["e_a"]["elapsed_world_time"],
            {"value": 5, "unit": "Ngày"},
        )
        self.assertIn("TIME_JUMP_DUE_THREADS", {a["code"] for a in ctx_skip["active_rule_alerts"]})

        # 2. A1: Out-chat event with explicit visibility_scope='colocated' respects scene isolation,
        #    while default Out-chat event (no visibility_scope) stays globally visible.
        r_ev_coloc = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="record_event",
            payload={
                "event_id": "ev_oc_vault_coloc",
                "summary": "Hộp mật mở trong hầm kín",
                "location_ref": "vault",
                "actor_entity_ids": ["e_b"],
                "visibility_scope": "colocated",
            },
            expected_parent_revision=head,
        )
        r_ev_glob = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="record_event",
            payload={
                "event_id": "ev_oc_global",
                "summary": "Biến cố toàn thế giới từ Out-chat",
                "location_ref": "vault",
                "actor_entity_ids": ["e_b"],
            },
            expected_parent_revision=r_ev_coloc["revision_id"],
        )
        head = r_ev_glob["revision_id"]
        ctx_a_ev = {
            e["event_id"]
            for e in self.db.load_turn_context(conversation_id=conv_id, active_entity_ids=["e_a"])["recent_events"]
        }
        ctx_b_ev = {
            e["event_id"]
            for e in self.db.load_turn_context(conversation_id=conv_id, active_entity_ids=["e_b"])["recent_events"]
        }
        self.assertNotIn("ev_oc_vault_coloc", ctx_a_ev)
        self.assertIn("ev_oc_vault_coloc", ctx_b_ev)
        self.assertIn("ev_oc_global", ctx_a_ev)

        # 3. A9b + A8a/C5/C6: Out-chat meta memory protected from Sim-chat unmasking; Sim-chat cannot forge/promote meta/T3
        r_meta = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="add_memory",
            payload={
                "memory_id": "m_t1_meta",
                "owner_entity_id": "e_a",
                "content": "Bí mật hậu trường Out-chat",
                "source_basis": "outchat_meta",
                "tags": ["meta"],
            },
            expected_parent_revision=head,
        )
        r_t1 = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "e_a", "possession_mode": "T1"},
            expected_parent_revision=r_meta["revision_id"],
        )
        head = r_t1["revision_id"]
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_a",
                memory_updates=[
                    {
                        "memory_id": "m_t1_meta",
                        "tags": [],
                        "source_basis": "direct_experience",
                        "alteration_reason": "Tự gỡ nhãn meta",
                    }
                ],
            )
        # Forging new t3_implanted or meta memory in Sim-chat is blocked!
        for bad_mem in (
            {"owner_entity_id": "e_a", "content": "Giả T3", "source_basis": "direct_experience", "tags": ["t3_implanted"]},
            {"owner_entity_id": "e_a", "content": "Giả meta", "source_basis": "outchat_meta", "tags": ["meta"]},
        ):
            with self.assertRaises(PermissionDeniedError):
                self.db.commit_sim_turn(
                    conversation_id=conv_id,
                    expected_parent_revision=head,
                    actor_entity_id="e_a",
                    memories=[bad_mem],
                )
        # Promoting an existing normal memory into t3_implanted / meta is blocked!
        c_norm = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_a",
            memories=[{"memory_id": "m_norm", "owner_entity_id": "e_a", "content": "Thấy gió thổi", "source_basis": "direct_experience"}],
        )
        head = c_norm["revision_id"]
        for bad_upd in (
            {"memory_id": "m_norm", "tags": ["t3_implanted"], "alteration_reason": "Ép nâng hạng T3"},
            {"memory_id": "m_norm", "source_basis": "outchat_meta", "alteration_reason": "Ép nâng hạng meta"},
        ):
            with self.assertRaises(PermissionDeniedError):
                self.db.commit_sim_turn(
                    conversation_id=conv_id,
                    expected_parent_revision=head,
                    actor_entity_id="e_a",
                    memory_updates=[bad_upd],
                )

        # 4. A7a/A7b/A7c/A7d: Remote item relocation, forced drop, omitted-actor & 2-step teleport blocked,
        #    while off-screen acting holder, courier transport, and explicit access_basis succeed (ZERO false blocks)!
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_a",
                item_updates=[{"item_id": "i_vault", "location_ref": "tower"}],
            )
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_a",
                item_updates=[{"item_id": "i_b_sword", "location_ref": "river"}],
            )
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_a",
                item_updates=[{"item_id": "i_b_sword", "owner_or_holder": None}],
            )
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_a",
                item_updates=[{"item_id": "i_b_sword", "owner_or_holder": "Tên trộm vô danh"}],
            )
        # A7c: Omitted actor_entity_id while possessing e_a (empty events OR same-room bystander padding) STILL blocked!
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                item_usages=[{"item_id": "i_vault", "consume_quantity": 1}],
            )
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                events=[{"summary": "An và Ánh bàn chuyện ở tháp", "actor_entity_ids": ["e_a", "e_a2"], "location_ref": "tower"}],
                item_usages=[{"item_id": "i_vault", "consume_quantity": 1}],
            )
        # A7d: Same-turn 2-step relocate + pickup blocked!
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_a",
                item_updates=[
                    {"item_id": "i_vault", "location_ref": "tower"},
                    {"item_id": "i_vault", "owner_or_holder": "e_a"},
                ],
            )
        # Zero false block #1: Off-screen e_b acting in vault uses/drops e_b's own sword even while player possesses e_a!
        c_off_ok = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            events=[{"summary": "Bình đặt kiếm xuống hầm", "actor_entity_ids": ["e_b"], "location_ref": "vault"}],
            item_updates=[{"item_id": "i_b_sword", "owner_or_holder": None}],
        )
        head = c_off_ok["revision_id"]
        # Zero false block #2: Courier e_b walks vault -> tower carrying i_vault succeeds without access_basis!
        c_courier = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_a",
            entity_updates=[{"entity_id": "e_b", "location_ref": "tower"}],
            item_updates=[{"item_id": "i_vault", "location_ref": "tower"}],
        )
        head = c_courier["revision_id"]
        # Zero false block #3: Explicit remote access_basis succeeds!
        c_telek = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_a",
            item_updates=[
                {
                    "item_id": "i_b_sword",
                    "owner_or_holder": "e_a",
                    "access_basis": "An thi triển cách không thủ vật kéo kiếm từ hầm lên tháp",
                }
            ],
        )
        head = c_telek["revision_id"]

        # 5. A8d: Recursive underscore internal keys blocked in world_metadata_patch & ontology_patch
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_a",
                world_metadata_patch={"nested": {"_internal_hack": True}},
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_a",
                ontology_patch={"notes": {"_internal_hack": True}},
            )

        # 6. A8c: Expanded uncertain Vietnamese/English source_basis rejected with confirmed, accepted with unverified
        for u_src in ("nghe lõm bõm qua cửa", "nghe nhầm vài chữ", "đồn rằng trong quán", "secondhand", "misheard"):
            with self.assertRaises(ValidationError):
                self.db.commit_sim_turn(
                    conversation_id=conv_id,
                    expected_parent_revision=head,
                    actor_entity_id="e_a",
                    memories=[
                        {
                            "owner_entity_id": "e_a",
                            "content": "Tin nghe loáng thoáng",
                            "source_basis": u_src,
                            "epistemic_status": "confirmed",
                        }
                    ],
                )
        c_unv = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_a",
            memories=[
                {
                    "owner_entity_id": "e_a",
                    "content": "Nghe lõm bõm ngoài cửa và tin sái cổ",
                    "source_basis": "nghe lõm bõm qua cửa",
                    "epistemic_status": "unverified",
                }
            ],
        )
        head = c_unv["revision_id"]

        # 7. B9: Bare silent status='resolved' on outchat_premise thread blocked; fulfillment description allowed!
        r_prem = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="set_outchat_premise",
            payload={
                "rule_key": "r_bond",
                "title": "An và Bình sẽ hội ngộ tại tháp",
                "content": "Cả hai chắc chắn gặp nhau tại tháp.",
                "create_thread": True,
            },
            expected_parent_revision=head,
        )
        head = r_prem["revision_id"]
        prem_tid = r_prem["applied"]["threads"][0]
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_a",
                thread_updates=[{"thread_id": prem_tid, "status": "resolved"}],
            )
        c_res_ok = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_a",
            thread_updates=[
                {
                    "thread_id": prem_tid,
                    "status": "resolved",
                    "description": "Bình đã mang rương lên tháp và hội ngộ cùng An.",
                }
            ],
        )
        head = c_res_ok["revision_id"]

        # 8. C8 + A9d + B5: Sim-chat full state replacement auto-preserves is_empty_vessel; T4 detach collapses
        #    vessel to inanimate, blocking new Sim-chat memories AND permissions on it!
        c_v_state = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_a",
            entity_updates=[{"entity_id": "v_empty", "state": {"outfit": "áo choàng xám"}}],
        )
        r_v4 = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "v_empty", "possession_mode": "T4"},
            expected_parent_revision=c_v_state["revision_id"],
        )
        r_v4d = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="detach_possession",
            payload={"return_mode": "observer"},
            expected_parent_revision=r_v4["revision_id"],
        )
        head = r_v4d["revision_id"]
        ctx_v = self.db.load_turn_context(conversation_id=conv_id, active_entity_ids=["v_empty"])
        self.assertEqual(ctx_v["entities"][0]["status"], "inanimate")
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_a",
                memories=[{"owner_entity_id": "v_empty", "content": "Vỏ rỗng tự nhớ", "source_basis": "direct_experience"}],
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_a",
                permission_updates=[
                    {
                        "holder_entity_id": "v_empty",
                        "target_scope": "local",
                        "domain_scope": "sword",
                        "effective_layer": "sim_only",
                    }
                ],
            )

        # 9. A2: Deleted entity rejected in event witness_entity_ids in Sim-chat
        r_del = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="delete_entity",
            payload={"entity_id": "e_del"},
            expected_parent_revision=head,
        )
        head = r_del["revision_id"]
        with self.assertRaises(NotFoundError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_a",
                events=[
                    {
                        "summary": "Thử nhét nhân chứng đã xóa",
                        "location_ref": "tower",
                        "actor_entity_ids": ["e_a"],
                        "witness_entity_ids": ["e_del"],
                    }
                ],
            )

        # 10. A10d/A10e: Multi-world DB stays healthy in check_world_health, while genuine orphan FTS row is caught!
        db_file = self.db.get_db_path(conv_id)
        raw_conn = sqlite3.connect(str(db_file))
        try:
            raw_conn.execute(
                """
                INSERT INTO worlds (world_id, conversation_id, name, description, ontology_schema_json, active_head_revision_id, active_branch_id, snapshot_interval, metadata_json, created_at, updated_at)
                VALUES ('w_second', 'other_conv_mw', 'Vũ Trụ 2', '', '{}', 'rev_w2', 'main', 5, '{}', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
                """
            )
            raw_conn.execute(
                """
                INSERT INTO revisions (revision_id, world_id, seq_no, parent_revision_id, branch_id, status, turn_kind, summary, payload_json, created_at)
                VALUES ('rev_w2', 'w_second', 9999, NULL, 'main', 'active', 'outchat', 'Init W2', '{}', '2026-01-01T00:00:00Z')
                """
            )
            raw_conn.execute(
                """
                INSERT INTO entities (entity_id, world_id, name, entity_kind, status, location_ref, state_json, created_at_revision, updated_at_revision, created_at, updated_at)
                VALUES ('e_w2', 'w_second', 'NPC W2', 'biological', 'active', 'loc2', '{}', 'rev_w2', 'rev_w2', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
                """
            )
            raw_conn.execute(
                """
                INSERT INTO memories_and_knowledge (memory_id, world_id, owner_entity_id, record_type, content, epistemic_status, source_basis, tags_json, created_at_revision, visibility_status, paradox_visible_to_json, created_at, updated_at)
                VALUES ('m_w2', 'w_second', 'e_w2', 'memory', 'Ký ức W2', 'confirmed', 'direct_experience', '[]', 'rev_w2', 'active', '[]', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
                """
            )
            raw_conn.execute(
                "INSERT INTO memories_fts (memory_id, owner_entity_id, record_type, content, source_basis, tags_text) VALUES ('m_w2', 'e_w2', 'memory', 'Ký ức W2', 'direct_experience', '')"
            )
            raw_conn.commit()
        finally:
            raw_conn.close()
        h_mw = self.db.check_world_health(conversation_id=conv_id)
        self.assertTrue(h_mw["healthy"], h_mw)

        raw_conn2 = sqlite3.connect(str(db_file))
        try:
            raw_conn2.execute(
                "INSERT INTO memories_fts (memory_id, owner_entity_id, record_type, content, source_basis, tags_text) VALUES ('m_true_orphan', 'e_ghost', 'memory', 'Orphan FTS', 'direct', '')"
            )
            raw_conn2.commit()
        finally:
            raw_conn2.close()
        h_orph = self.db.check_world_health(conversation_id=conv_id)
        self.assertFalse(h_orph["healthy"])

    def test_31_everyday_ux_rulebook_refs_and_flexible_hardening(self) -> None:
        """Verify canonical rulebook_ref line accuracy, case-insensitive locations, parallel scenes,
        stored-item anti-teleport, Vietnamese compound times, and flexible T4/item restriction guards."""
        import re

        # 1. Every luat_nen_goc.txt#L... reference in db.py & mcp_server.py MUST point to exact real sections!
        repo_root = Path(__file__).resolve().parent.parent
        rule_lines = (
            repo_root / ".agents" / "skills" / "sim" / "references" / "luat_nen_goc.txt"
        ).read_text(encoding="utf-8").splitlines()
        total_lines = len(rule_lines)
        self.assertEqual(total_lines, 628)

        expected_section_keywords = {
            (46, 58): "2.2. [Sim-chat]",
            (88, 109): "4. Suy diễn có giới hạn",
            (111, 128): "5. Thứ tự ưu tiên",
            (178, 212): "7.3. Trạng thái Nhập thể",
            (193, 195): "[T1]",
            (197, 199): "[T2]",
            (201, 207): "[T3]",
            (209, 212): "[T4]",
            (228, 265): "9. Quyền hạn",
            (268, 294): "10. Ký ức và kiến thức",
            (297, 321): "11. Không gian, thời gian và nhân quả",
            (297, 346): "11. Không gian, thời gian và nhân quả",
            (349, 375): "13. Vật phẩm và tài nguyên",
            (493, 553): "19. Độ chi tiết và thời gian kể",
            (556, 572): "21. Can thiệp [Out-chat]",
            (575, 595): "22. Những điều bị cấm",
        }
        ref_re = re.compile(r"luat_nen_goc\.txt#(L\d+-L\d+(?:,L\d+-L\d+)*)")
        pair_re = re.compile(r"L(\d+)-L(\d+)")
        seen_ranges: set[tuple[int, int]] = set()
        for src_rel in ("sim_engine/db.py", "sim_engine/mcp_server.py"):
            src_txt = (repo_root / src_rel).read_text(encoding="utf-8")
            for m in ref_re.finditer(src_txt):
                for pm in pair_re.finditer(m.group(1)):
                    s_ln, e_ln = int(pm.group(1)), int(pm.group(2))
                    self.assertGreaterEqual(s_ln, 1, f"Bad start line in {src_rel}: {m.group(0)}")
                    self.assertLessEqual(e_ln, total_lines, f"Bad end line in {src_rel}: {m.group(0)}")
                    self.assertLessEqual(s_ln, e_ln, f"Inverted range in {src_rel}: {m.group(0)}")
                    self.assertIn(
                        (s_ln, e_ln),
                        expected_section_keywords,
                        f"Unverified rulebook_ref range in {src_rel}: {m.group(0)}",
                    )
                    seen_ranges.add((s_ln, e_ln))
        for (s_ln, e_ln), needle in expected_section_keywords.items():
            excerpt = "\n".join(rule_lines[s_ln - 1 : e_ln])
            self.assertIn(needle, excerpt, f"L{s_ln}-L{e_ln} missing expected section {needle!r}")
        self.assertGreaterEqual(len(seen_ranges), 12)

        # 2. Compound Vietnamese linear time strings (everyday play!)
        self.assertEqual(
            self.db._compute_linear_time_delta("Ngày 1 - 08:00", "Ngày 3 - 08:00"),
            {"value": 2, "unit": "Ngày"},
        )
        self.assertEqual(
            self.db._compute_linear_time_delta("Ngày 1, buổi sáng", "Ngày 4, buổi tối"),
            {"value": 3, "unit": "Ngày"},
        )
        self.assertEqual(
            self.db._compute_linear_time_delta("Ngày 1 (sáng)", "Ngày 2 (chiều)"),
            {"value": 1, "unit": "Ngày"},
        )
        self.assertEqual(
            self.db._compute_linear_time_delta("Ngày thứ 1", "Ngày thứ 5"),
            {"value": 4, "unit": "Ngày thứ"},
        )
        self.assertIsNone(
            self.db._compute_linear_time_delta("Ngày 10 - 08:00", "Ngày 5 - 08:00")
        )

        # 3. Case-insensitive Vietnamese location_ref + parallel scene + stored-item anti-teleport + flexible T4/item guards
        conv_id = "wave9_everyday_ux_and_hardening"
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="Làng Gió Mới",
            metadata={"world_time": "Ngày 1 - 08:00"},
            initial_entities=[
                {"entity_id": "e_an", "name": "An", "location_ref": "Quán Trà"},
                {"entity_id": "e_binh", "name": "Bình", "location_ref": "quán trà"},
                {"entity_id": "e_chi", "name": "Chi", "location_ref": "Chợ Làng"},
                {
                    "entity_id": "v_doll",
                    "name": "Hình Nhân Gỗ",
                    "location_ref": "Quán Trà",
                    "state": {"is_empty_vessel": True},
                },
            ],
            initial_items=[
                {"item_id": "i_tea", "name": "Ấm trà", "location_ref": "quán  trà", "quantity": 1},
                {"item_id": "i_torch", "name": "Đuốc của Chi", "owner_or_holder": "e_chi", "quantity": 2},
                {
                    "item_id": "i_chest_an",
                    "name": "Rương An gửi ở chợ",
                    "owner_or_holder": "e_an",
                    "location_ref": "Chợ Làng",
                    "quantity": 1,
                },
                {
                    "item_id": "i_seal",
                    "name": "Ngọc Bội Phong Ấn",
                    "owner_or_holder": "e_an",
                    "operational_state": "sealed",
                    "access_conditions": "Chỉ trưởng tộc mở được",
                    "cost_or_depletion": "Tốn 50% linh lực",
                    "quantity": 1,
                },
            ],
        )
        head = init["active_head_revision_id"]

        # Case-insensitive colocated_entities & floor item loading
        ctx_loc = self.db.load_turn_context(conversation_id=conv_id, active_entity_ids=["e_an"])
        self.assertIn("e_binh", {c["entity_id"] for c in ctx_loc["colocated_entities"]})
        self.assertIn("i_tea", {i["item_id"] for i in ctx_loc["items_and_resources"]})

        # Case-insensitive same-room pickup + colocated event visibility
        c1 = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_an",
            world_time="Ngày 2 - 09:00",
            item_updates=[{"item_id": "i_tea", "owner_or_holder": "e_an"}],
            events=[
                {
                    "event_id": "ev_case_tea",
                    "summary": "Bình rót trà ở quán",
                    "location_ref": "quán trà",
                    "actor_entity_ids": ["e_binh"],
                    "visibility_scope": "colocated",
                }
            ],
        )
        head = c1["revision_id"]
        ctx_after_ev = self.db.load_turn_context(conversation_id=conv_id, active_entity_ids=["e_an"])
        self.assertIn("ev_case_tea", {e["event_id"] for e in ctx_after_ev["recent_events"]})

        # Parallel multi-scene: actor_entity_id='e_an' (Quán Trà) + e_chi (Chợ Làng) acts & uses e_chi's OWN torch -> SUCCEEDS!
        c_par = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_an",
            events=[
                {"summary": "An ngồi uống trà", "location_ref": "Quán Trà", "actor_entity_ids": ["e_an"]},
                {"summary": "Chi đốt đuốc ở chợ", "location_ref": "Chợ Làng", "actor_entity_ids": ["e_chi"]},
            ],
            item_usages=[{"item_id": "i_torch", "consume_quantity": 1}],
        )
        head = c_par["revision_id"]

        # Stored remote chest: walking through Chợ Làng and leaving back to Quán Trà MUST NOT auto-drag chest!
        c_go = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_an",
            entity_updates=[{"entity_id": "e_an", "location_ref": "Chợ Làng"}],
        )
        c_back = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=c_go["revision_id"],
            actor_entity_id="e_an",
            entity_updates=[{"entity_id": "e_an", "location_ref": "Quán Trà"}],
        )
        head = c_back["revision_id"]
        # Now at Quán Trà: using stored chest OR clearing location_ref='' without access_basis MUST be blocked!
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_an",
                item_usages=[{"item_id": "i_chest_an", "consume_quantity": 1}],
            )
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_an",
                item_updates=[{"item_id": "i_chest_an", "location_ref": ""}],
            )
        # Walking to Chợ Làng and explicitly picking it up (location_ref='') succeeds cleanly!
        c_fetch = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_an",
            entity_updates=[{"entity_id": "e_an", "location_ref": "Chợ Làng"}],
            item_updates=[{"item_id": "i_chest_an", "location_ref": ""}],
        )
        head = c_fetch["revision_id"]

        # Flexible item restriction guard: silent stripping of access_conditions/cost_or_depletion blocked,
        # while genuine unsealing WITH acquisition_basis + acquisition_reason succeeds!
        with self.assertRaises(ValidationError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_an",
                item_updates=[{"item_id": "i_seal", "access_conditions": ""}],
            )
        with self.assertRaises(ValidationError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_an",
                item_updates=[{"item_id": "i_seal", "cost_or_depletion": ""}],
            )
        c_unseal = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_an",
            item_updates=[
                {
                    "item_id": "i_seal",
                    "access_conditions": "",
                    "operational_state": "operational",
                    "acquisition_basis": "crafted_or_manifested",
                    "acquisition_reason": "Trưởng tộc đã giải trừ phong ấn trên ngọc bội",
                }
            ],
        )
        head = c_unseal["revision_id"]

        # Flexible T4 empty-vessel guard: casual is_empty_vessel=False & casual inanimate->active blocked,
        # while genuine in-world world_mechanism_basis succeeds!
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_an",
                entity_updates=[{"entity_id": "v_doll", "state": {"is_empty_vessel": False}}],
            )
        r_t4 = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "v_doll", "possession_mode": "T4"},
            expected_parent_revision=head,
        )
        r_t4d = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="detach_possession",
            payload={"return_mode": "observer"},
            expected_parent_revision=r_t4["revision_id"],
        )
        head = r_t4d["revision_id"]
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=conv_id,
                expected_parent_revision=head,
                actor_entity_id="e_an",
                entity_updates=[{"entity_id": "v_doll", "status": "active"}],
            )
        c_necro = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=head,
            actor_entity_id="e_an",
            world_mechanism_basis="Tử linh sư truyền linh hồn mới vào hình nhân gỗ theo cấm thuật thế giới",
            entity_updates=[{"entity_id": "v_doll", "status": "active", "state": {"is_empty_vessel": False}}],
        )
        head = c_necro["revision_id"]
        self.assertTrue(head)

        # 4. Unicode NFC vs NFD normalization (iOS/macOS Vietnamese keyboards):
        #    locations, linear ontology, domain_scope, and uncertain source_basis MUST match identically!
        import unicodedata

        c_nfd = "wave10_nfd_remote_and_t3_detached"
        loc_nfc = unicodedata.normalize("NFC", "Quán Trà Cổ")
        loc_nfd = unicodedata.normalize("NFD", "Quán Trà Cổ")
        init_nfd = self.db.init_sim_session(
            conversation_id=c_nfd,
            world_name="Unicode & Deep Hardening World",
            ontology_schema={
                "time_model": unicodedata.normalize("NFD", "Tuyến tính một chiều"),
                "space_model": unicodedata.normalize("NFD", "3 chiều chuẩn"),
                "causality_model": unicodedata.normalize("NFD", "Nhân quả thông thường"),
                "locked_axes": ["time_model"],
            },
            initial_entities=[
                {"entity_id": "e_nfc", "name": "An", "location_ref": loc_nfc},
                {"entity_id": "e_nfd", "name": "Bình", "location_ref": loc_nfd},
                {"entity_id": "e_far", "name": "Chi", "location_ref": "Hầm Đá"},
            ],
            initial_rules=[
                {
                    "rule_id": "r_amend_me",
                    "rule_key": "wind_law",
                    "title": "Luật gió",
                    "content": "Gió thổi nhẹ.",
                    "scope": {"origin": "inferred_default"},
                }
            ],
            initial_items=[
                {"item_id": "i_nfd_cup", "name": "Tách trà", "location_ref": loc_nfd, "quantity": 1},
                {"item_id": "i_far_sword", "name": "Kiếm của Chi", "owner_or_holder": "e_far", "quantity": 2},
            ],
        )
        hn = init_nfd["active_head_revision_id"]
        ctx_nfd = self.db.load_turn_context(conversation_id=c_nfd, active_entity_ids=["e_nfc"])
        self.assertNotIn("NONLINEAR_WORLD_ONTOLOGY", {a["code"] for a in ctx_nfd["active_rule_alerts"]})
        self.assertIn("e_nfd", {c["entity_id"] for c in ctx_nfd["colocated_entities"]})

        # NFC entity picks up NFD-location item seamlessly!
        r_pick_nfd = self.db.commit_sim_turn(
            conversation_id=c_nfd,
            expected_parent_revision=hn,
            actor_entity_id="e_nfc",
            item_updates=[{"item_id": "i_nfd_cup", "owner_or_holder": "e_nfc"}],
        )
        hn = r_pick_nfd["revision_id"]

        # NFD uncertain Vietnamese source_basis rejected with confirmed
        with self.assertRaises(ValidationError):
            self.db.commit_sim_turn(
                conversation_id=c_nfd,
                expected_parent_revision=hn,
                actor_entity_id="e_nfc",
                memories=[
                    {
                        "owner_entity_id": "e_nfc",
                        "content": "Tin NFD",
                        "source_basis": unicodedata.normalize("NFD", "nghe lõm bõm qua cửa"),
                        "epistemic_status": "confirmed",
                    }
                ],
            )

        # NFC permission domain_scope matches NFD Sim-chat domain seamlessly
        r_pnfd = self.db.apply_outchat_command(
            conversation_id=c_nfd,
            command_type="grant_permission",
            payload={
                "permission_id": "p_time_nfc",
                "holder_entity_id": "e_nfc",
                "target_scope": "ontology",
                "domain_scope": unicodedata.normalize("NFC", "thời gian"),
                "effective_layer": "sim_reality_edit_granted",
            },
            expected_parent_revision=hn,
        )
        r_use_nfd = self.db.commit_sim_turn(
            conversation_id=c_nfd,
            expected_parent_revision=r_pnfd["revision_id"],
            actor_entity_id="e_nfc",
            permission_id="p_time_nfc",
            ontology_patch={"domain": unicodedata.normalize("NFD", "thời gian"), "time_model": "branching_time"},
        )
        hn = r_use_nfd["revision_id"]

        # 5. Remote item destruction/draining/planting blocked without access_basis,
        #    while parallel scene where remote holder acts in events succeeds!
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=c_nfd,
                expected_parent_revision=hn,
                actor_entity_id="e_nfc",
                item_updates=[{"item_id": "i_far_sword", "operational_state": "broken"}],
            )
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=c_nfd,
                expected_parent_revision=hn,
                actor_entity_id="e_nfc",
                item_updates=[{"item_id": "i_far_sword", "quantity": 0}],
            )
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=c_nfd,
                expected_parent_revision=hn,
                actor_entity_id="e_nfc",
                item_updates=[
                    {
                        "name": "Bùa Ẩn",
                        "owner_or_holder": "e_far",
                        "acquisition_basis": "crafted_or_manifested",
                        "acquisition_reason": "thử nhét đồ từ xa",
                    }
                ],
            )
        # Parallel scene: e_far acts in events -> e_far can break own sword & craft own item!
        r_par_ok = self.db.commit_sim_turn(
            conversation_id=c_nfd,
            expected_parent_revision=hn,
            actor_entity_id="e_nfc",
            events=[{"summary": "Chi rèn mũi tên và làm mẻ kiếm trong hầm", "location_ref": "Hầm Đá", "actor_entity_ids": ["e_far"]}],
            item_updates=[
                {"item_id": "i_far_sword", "operational_state": "damaged"},
                {
                    "name": "Mũi tên sắt",
                    "owner_or_holder": "e_far",
                    "acquisition_basis": "crafted_or_manifested",
                    "acquisition_reason": "Chi tự rèn mũi tên trong hầm",
                },
            ],
        )
        hn = r_par_ok["revision_id"]

        # 6. Out-chat amend_rule & upsert_rule by rule_id (omitting rule_key) work cleanly +
        #    Sim-chat cannot resurrect pruned outchat_premise thread!
        r_am = self.db.apply_outchat_command(
            conversation_id=c_nfd,
            command_type="amend_rule",
            payload={"rule_id": "r_amend_me", "content": "Gió thổi mạnh hơn."},
            expected_parent_revision=hn,
        )
        r_pr = self.db.apply_outchat_command(
            conversation_id=c_nfd,
            command_type="set_outchat_premise",
            payload={"rule_key": "pk_by_id", "title": "Tiền đề thử", "content": "Cũ", "create_thread": True},
            expected_parent_revision=r_am["revision_id"],
        )
        pr_rid = r_pr["applied"]["rules"][0]
        pr_tid = r_pr["applied"]["threads"][0]
        r_rev_id = self.db.apply_outchat_command(
            conversation_id=c_nfd,
            command_type="upsert_rule",
            payload={"rule_id": pr_rid, "status": "revoked"},
            expected_parent_revision=r_pr["revision_id"],
        )
        hn = r_rev_id["revision_id"]
        self.assertNotIn(
            pr_tid,
            {t["thread_id"] for t in self.db.load_turn_context(conversation_id=c_nfd)["active_threads"]},
        )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c_nfd,
                expected_parent_revision=hn,
                actor_entity_id="e_nfc",
                thread_updates=[{"thread_id": pr_tid, "status": "active", "description": "Cố bật lại"}],
            )

        # 7. Detached T3 host retains is_host_blind_spot on post-cutoff Out-chat events in load AND search!
        r_t3s = self.db.apply_outchat_command(
            conversation_id=c_nfd,
            command_type="start_possession",
            payload={"host_entity_id": "e_nfd", "possession_mode": "T3"},
            expected_parent_revision=hn,
        )
        r_t3d = self.db.apply_outchat_command(
            conversation_id=c_nfd,
            command_type="detach_possession",
            payload={"return_mode": "observer"},
            expected_parent_revision=r_t3s["revision_id"],
        )
        r_t3ev = self.db.apply_outchat_command(
            conversation_id=c_nfd,
            command_type="record_event",
            payload={"event_id": "ev_det_t3_blind", "summary": "Lệnh ngầm sau thoát T3 zzz888"},
            expected_parent_revision=r_t3d["revision_id"],
        )
        self.assertTrue(r_t3ev["revision_id"])
        ctx_t3d = self.db.load_turn_context(conversation_id=c_nfd, active_entity_ids=["e_nfd"])
        ev_c = next(e for e in ctx_t3d["recent_events"] if e["event_id"] == "ev_det_t3_blind")
        self.assertTrue(ev_c.get("is_host_blind_spot"))
        self.assertIn("e_nfd", ev_c.get("blind_spot_for_entity_ids") or [])
        sr_t3d = self.db.search_world_records(
            conversation_id=c_nfd, query="zzz888", record_scope="events", owner_entity_id="e_nfd"
        )
        self.assertEqual(len(sr_t3d["events"]), 1)
        self.assertTrue(sr_t3d["events"][0].get("is_host_blind_spot"))

    def test_32_audit_v4_false_block_prevention_and_stratification_hardening(self) -> None:
        """Verify Audit V4 balance: zero false-blocks (FB1a/FB3/FB7/X5f) and zero bypasses (X1a/X1b/X2a/X2f/X5a)."""
        from viewer.server import load_world_snapshot

        # --- Part A: Everyday natural worldbuilding ("Không chặn oan") ---
        cf = "conv_v4_anti_false_block"
        init_f = self.db.init_sim_session(
            conversation_id=cf,
            world_name="V4 Everyday World",
            ontology_schema={
                "time_model": "tuyến tính",
                "space_model": "3D chuẩn",
                "causality_model": "nhân quả thông thường",
                "locked_axes": ["space_model"],
                "inferred_defaults": ["time_model", "causality_model"],
            },
            initial_entities=[
                {"entity_id": "e_a", "name": "An", "location_ref": "tower"},
                {"entity_id": "e_b", "name": "Bình", "location_ref": "vault"},
                {"entity_id": "e_c", "name": "Cường", "location_ref": "tower"},
            ],
            initial_items=[
                {"item_id": "i_torch_v", "name": "Đuốc Hầm", "location_ref": "vault", "quantity": 1},
            ],
        )
        hf = init_f["active_head_revision_id"]

        # 1. FB1a: Introducing brand-new NPC in another room holding a minor prop succeeds
        r1 = self.db.commit_sim_turn(
            conversation_id=cf,
            expected_parent_revision=hf,
            actor_entity_id="e_a",
            entity_updates=[{"entity_id": "e_smith", "name": "Thợ Rèn", "location_ref": "forge"}],
            item_updates=[
                {
                    "name": "Búa rèn cũ",
                    "owner_or_holder": "e_smith",
                    "acquisition_basis": "neutral_minor_detail",
                    "acquisition_reason": "Thợ rèn vốn cầm búa tại lò rèn",
                }
            ],
        )
        hf = r1["revision_id"]

        # While planting an item into an EXISTING remote NPC's pocket still stays blocked
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=cf,
                expected_parent_revision=hf,
                actor_entity_id="e_a",
                item_updates=[
                    {
                        "name": "Bom lén nhét",
                        "owner_or_holder": "e_b",
                        "acquisition_basis": "crafted_or_manifested",
                        "acquisition_reason": "Thử nhét vào túi Bình ở hầm",
                    }
                ],
            )

        # 2. FB3: Natural environmental decay at vault with logical_consequence event succeeds
        r2 = self.db.commit_sim_turn(
            conversation_id=cf,
            expected_parent_revision=hf,
            actor_entity_id="e_a",
            events=[
                {
                    "summary": "Ngọn đuốc bỏ lại trong hầm cháy cạn dầu",
                    "location_ref": "vault",
                    "cause_source": "logical_consequence",
                }
            ],
            item_updates=[{"item_id": "i_torch_v", "operational_state": "depleted", "quantity": 0}],
        )
        hf = r2["revision_id"]

        # 3. FB7: Re-sending unchanged locked axis alongside open inferred_default edit succeeds & stays locked
        r3 = self.db.commit_sim_turn(
            conversation_id=cf,
            expected_parent_revision=hf,
            actor_entity_id="e_a",
            world_mechanism_basis="Đại năng bẻ nhánh dòng thời gian",
            ontology_patch={
                "space_model": "3D chuẩn",
                "time_model": "branching_time",
            },
        )
        hf = r3["revision_id"]
        ont_after = self.db.load_turn_context(conversation_id=cf)["world"]["ontology_schema"]
        self.assertEqual(ont_after["time_model"], "branching_time")
        self.assertIn("space_model", ont_after.get("locked_axes") or [])
        self.assertNotIn("space_model", ont_after.get("inferred_defaults") or [])

        # Setting time_loop=True on an OPEN (inferred_default) time_model succeeds (zero false-block)
        r3b = self.db.commit_sim_turn(
            conversation_id=cf,
            expected_parent_revision=hf,
            actor_entity_id="e_a",
            world_mechanism_basis="Đại năng kích hoạt vòng lặp trên trục mở",
            ontology_patch={"time_loop": True},
        )
        hf = r3b["revision_id"]

        # 4. X5f: Colocated event omitting location_ref infers actors' shared location for same-room witnesses
        r4 = self.db.commit_sim_turn(
            conversation_id=cf,
            expected_parent_revision=hf,
            actor_entity_id="e_a",
            events=[{"summary": "An gọi Cường ngay trong tháp không ghi location_ref", "actor_entity_ids": ["e_a"]}],
        )
        hf = r4["revision_id"]
        ctx_c = self.db.load_turn_context(conversation_id=cf, active_entity_ids=["e_c"])
        ctx_b = self.db.load_turn_context(conversation_id=cf, active_entity_ids=["e_b"])
        self.assertTrue(any("gọi Cường" in e["summary"] for e in ctx_c["recent_events"]))
        self.assertFalse(any("gọi Cường" in e["summary"] for e in ctx_b["recent_events"]))

        # --- Part B: Deep stratification hardening ("Không hở logic") ---
        cx = "conv_v4_stratification"
        init_x = self.db.init_sim_session(
            conversation_id=cx,
            world_name="V4 Hardening World",
            ontology_schema={
                "time_model": "tuyến tính",
                "space_model": "3D chuẩn",
                "causality_model": "nhân quả thông thường",
                "locked_axes": ["time_model", "space_model", "causality_model"],
            },
            initial_entities=[
                {"entity_id": "e_a", "name": "An", "location_ref": "hall"},
                {"entity_id": "e_t3", "name": "Vật Chủ T3", "location_ref": "hall"},
            ],
            initial_threads=[
                {"thread_id": "th_norm", "thread_kind": "entity_plan", "title": "Kế hoạch thường"},
            ],
        )
        hx = init_x["active_head_revision_id"]

        # 5. X5a: Sim-chat cannot promote a normal thread into thread_kind='outchat_premise'
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=cx,
                expected_parent_revision=hx,
                actor_entity_id="e_a",
                thread_updates=[{"thread_id": "th_norm", "thread_kind": "outchat_premise"}],
            )

        # 6. X2f: Boolean flags (time_loop / nonlinear / non_linear) cannot bypass locked axes
        for sneak_ont in ({"time_loop": True}, {"nonlinear": True}, {"non_linear": True}):
            with self.assertRaises(PermissionDeniedError):
                self.db.commit_sim_turn(
                    conversation_id=cx,
                    expected_parent_revision=hx,
                    actor_entity_id="e_a",
                    world_mechanism_basis="Cố lách trục khóa bằng cờ boolean",
                    ontology_patch=sneak_ont,
                )

        # 7. X1a: T3 host + rollback paradox_grants excludes post-cutoff meta across load/search/viewer
        r_t3 = self.db.apply_outchat_command(
            conversation_id=cx,
            command_type="start_possession",
            payload={
                "host_entity_id": "e_t3",
                "possession_mode": "T3",
                "implanted_memories": [{"memory_id": "m_t3_root", "content": "Ký ức cấy T3 gốc"}],
            },
            expected_parent_revision=hx,
        )
        r_t3_pre = r_t3["revision_id"]
        r_t3_m = self.db.apply_outchat_command(
            conversation_id=cx,
            command_type="add_memory",
            payload={
                "memory_id": "m_t3_post_meta_px",
                "owner_entity_id": "e_t3",
                "content": "Bí mật meta hậu T3 nhánh hủy",
                "source_basis": "outchat_meta",
                "tags": ["meta"],
            },
            expected_parent_revision=r_t3_pre,
        )
        self.db.commit_sim_turn(
            conversation_id=cx,
            expected_parent_revision=r_t3_m["revision_id"],
            actor_entity_id="e_t3",
            memories=[
                {
                    "memory_id": "m_t3_inw_px",
                    "owner_entity_id": "e_t3",
                    "content": "Thấy chim lửa nhánh hủy",
                    "source_basis": "direct_experience",
                }
            ],
        )
        rb_t3 = self.db.rollback_to_revision(
            conversation_id=cx,
            target_revision_id=r_t3_pre,
            reason="Tua ngược kiểm tra cách ly meta nghịch lý T3",
            paradox_grants=[{"entity_id": "e_t3", "scope": "own_memories"}],
        )
        hx = rb_t3["active_head_revision_id"]
        px_t3_ctx = {
            m["memory_id"]
            for m in self.db.load_turn_context(conversation_id=cx, active_entity_ids=["e_t3"])[
                "paradox_memories_by_entity"
            ].get("e_t3", [])
        }
        px_t3_sr = {
            m["memory_id"]
            for m in self.db.search_world_records(
                conversation_id=cx, query="nhánh hủy", owner_entity_id="e_t3", include_paradox=True
            )["paradox_memories"]
        }
        px_t3_vw = {
            m["memory_id"]
            for m in load_world_snapshot(self.worlds_dir, cx)["paradox_memories_by_viewer"].get("e_t3", [])
        }
        self.assertEqual(px_t3_ctx, {"m_t3_inw_px"})
        self.assertEqual(px_t3_sr, {"m_t3_inw_px"})
        self.assertEqual(px_t3_vw, {"m_t3_inw_px"})

        # 8. X2a: target_scope='world_rules' ONLY cannot touch ontology_patch or t3_implanted memories
        r_det = self.db.apply_outchat_command(
            conversation_id=cx,
            command_type="detach_possession",
            payload={"return_mode": "observer"},
            expected_parent_revision=hx,
        )
        r_pr = self.db.apply_outchat_command(
            conversation_id=cx,
            command_type="grant_permission",
            payload={
                "permission_id": "p_rules_only_v4",
                "holder_entity_id": "e_a",
                "target_scope": "world_rules",
                "domain_scope": "*",
                "effective_layer": "sim_reality_edit_granted",
            },
            expected_parent_revision=r_det["revision_id"],
        )
        hx = r_pr["revision_id"]
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=cx,
                expected_parent_revision=hx,
                actor_entity_id="e_a",
                permission_id="p_rules_only_v4",
                ontology_patch={"time_model": "branching_time"},
            )
        with self.assertRaises(T3GuardrailError):
            self.db.commit_sim_turn(
                conversation_id=cx,
                expected_parent_revision=hx,
                actor_entity_id="e_a",
                permission_id="p_rules_only_v4",
                memory_updates=[
                    {"memory_id": "m_t3_root", "erased": True, "alteration_reason": "cố dùng quyền world_rules xóa T3"}
                ],
            )

        # 9. X1b/X5e: Active T1 host + rollback paradox_grants excludes meta across load/search/viewer
        r_t1 = self.db.apply_outchat_command(
            conversation_id=cx,
            command_type="start_possession",
            payload={"host_entity_id": "e_a", "possession_mode": "T1"},
            expected_parent_revision=hx,
        )
        r_t1_pre = r_t1["revision_id"]
        r_t1_m = self.db.apply_outchat_command(
            conversation_id=cx,
            command_type="add_memory",
            payload={
                "memory_id": "m_t1_meta_px",
                "owner_entity_id": "e_a",
                "content": "Bí mật meta T1 nhánh hủy",
                "source_basis": "outchat_meta",
                "tags": ["meta"],
            },
            expected_parent_revision=r_t1_pre,
        )
        self.db.commit_sim_turn(
            conversation_id=cx,
            expected_parent_revision=r_t1_m["revision_id"],
            actor_entity_id="e_a",
            memories=[
                {
                    "memory_id": "m_t1_inw_px",
                    "owner_entity_id": "e_a",
                    "content": "Trải nghiệm thật T1 nhánh hủy",
                    "source_basis": "direct_experience",
                }
            ],
        )
        self.db.rollback_to_revision(
            conversation_id=cx,
            target_revision_id=r_t1_pre,
            reason="Tua ngược kiểm tra cách ly meta nghịch lý T1",
            paradox_grants=[{"entity_id": "e_a", "scope": "own_memories"}],
        )
        px_t1_ctx = {
            m["memory_id"]
            for m in self.db.load_turn_context(conversation_id=cx, active_entity_ids=["e_a"])[
                "paradox_memories_by_entity"
            ].get("e_a", [])
        }
        px_t1_sr = {
            m["memory_id"]
            for m in self.db.search_world_records(
                conversation_id=cx, query="nhánh hủy", owner_entity_id="e_a", include_paradox=True
            )["paradox_memories"]
        }
        px_t1_vw = {
            m["memory_id"]
            for m in load_world_snapshot(self.worlds_dir, cx)["paradox_memories_by_viewer"].get("e_a", [])
        }
        self.assertEqual(px_t1_ctx, {"m_t1_inw_px"})
        self.assertEqual(px_t1_sr, {"m_t1_inw_px"})
        self.assertEqual(px_t1_vw, {"m_t1_inw_px"})

    def test_33_audit_v5_same_turn_item_phases_t4_paradox_and_domain_guards(self) -> None:
        """Verify Audit V5 fixes: 3-phase single-turn item ordering (A1/A2/V5B-1/A10),
        T4-erased memory preservation across rollback paradox grants (C1), untagged locked rule
        narrow-domain guard (E1c), and child parent_identity_id cleanup on delete_entity (B3).
        """
        from viewer.server import load_world_snapshot

        # 1. A1 / A2 / V5B-1 / A10: Single-turn natural item phases (both setup->use AND use->consequence!)
        c_it = "conv_v5_item_phases"
        init_it = self.db.init_sim_session(
            conversation_id=c_it,
            world_name="V5 Item Phases",
            initial_entities=[
                {"entity_id": "e_a", "name": "An", "location_ref": "hall"},
                {"entity_id": "e_b", "name": "Bình", "location_ref": "hall"},
            ],
            initial_items=[
                {"item_id": "i_broken", "name": "Kiếm Gãy", "owner_or_holder": "e_a", "operational_state": "broken", "quantity": 1},
                {"item_id": "i_mana", "name": "Bình Mana", "owner_or_holder": "e_a", "quantity": 1},
            ],
        )
        hi = init_it["active_head_revision_id"]

        # A1: Craft brand-new potion AND drink it in SAME turn
        r1 = self.db.commit_sim_turn(
            conversation_id=c_it,
            expected_parent_revision=hi,
            actor_entity_id="e_a",
            item_updates=[
                {
                    "item_id": "i_fresh",
                    "name": "Linh Đan Tức Thời",
                    "owner_or_holder": "e_a",
                    "quantity": 1,
                    "acquisition_basis": "crafted_or_manifested",
                    "acquisition_reason": "Ngưng tụ linh đan rồi uống luôn",
                }
            ],
            item_usages=[{"item_id": "i_fresh", "consume_quantity": 1}],
        )
        hi = r1["revision_id"]
        ctx_it = self.db.load_turn_context(conversation_id=c_it)
        fresh = next(x for x in ctx_it["items_and_resources"] if x["item_id"] == "i_fresh")
        self.assertEqual(fresh["quantity"], 0.0)
        self.assertEqual(fresh["operational_state"], "depleted")

        # A2: Repair broken sword AND swing it in SAME turn
        r2 = self.db.commit_sim_turn(
            conversation_id=c_it,
            expected_parent_revision=hi,
            actor_entity_id="e_a",
            item_updates=[
                {
                    "item_id": "i_broken",
                    "operational_state": "operational",
                    "acquisition_basis": "crafted_or_manifested",
                    "acquisition_reason": "Thuật nối kiếm tức thời",
                }
            ],
            item_usages=[{"item_id": "i_broken", "consume_quantity": 0}],
        )
        hi = r2["revision_id"]

        # V5B-1: Refill mana 1 -> 3 AND consume 2 in SAME turn
        r3 = self.db.commit_sim_turn(
            conversation_id=c_it,
            expected_parent_revision=hi,
            actor_entity_id="e_a",
            item_updates=[
                {
                    "item_id": "i_mana",
                    "quantity": 3,
                    "acquisition_basis": "crafted_or_manifested",
                    "acquisition_reason": "Nạp thêm 2 đơn vị linh khí",
                }
            ],
            item_usages=[{"item_id": "i_mana", "consume_quantity": 2}],
        )
        hi = r3["revision_id"]
        mana_after = next(
            x for x in self.db.load_turn_context(conversation_id=c_it)["items_and_resources"] if x["item_id"] == "i_mana"
        )
        self.assertEqual(mana_after["quantity"], 1.0)

        # A10: Reverse direction — swing operational sword AND break it in SAME turn (Phase 2 -> Phase 3)
        r4 = self.db.commit_sim_turn(
            conversation_id=c_it,
            expected_parent_revision=hi,
            actor_entity_id="e_a",
            item_usages=[{"item_id": "i_broken", "consume_quantity": 0}],
            item_updates=[{"item_id": "i_broken", "operational_state": "broken"}],
        )
        hi = r4["revision_id"]
        brk_after = next(
            x for x in self.db.load_turn_context(conversation_id=c_it)["items_and_resources"] if x["item_id"] == "i_broken"
        )
        self.assertEqual(brk_after["operational_state"], "broken")

        # 2. C1: Rollback paradox_grants NEVER resurrects T4-erased or __erased__ memories & emits zero ghost T4 alerts
        c_px = "conv_v5_t4_paradox"
        init_px = self.db.init_sim_session(
            conversation_id=c_px,
            world_name="V5 T4 Paradox",
            initial_entities=[{"entity_id": "e_a", "name": "An", "location_ref": "hall"}],
        )
        rev0 = init_px["active_head_revision_id"]
        rt1 = self.db.commit_sim_turn(
            conversation_id=c_px,
            expected_parent_revision=rev0,
            actor_entity_id="e_a",
            memories=[
                {"memory_id": "m_live_v5", "owner_entity_id": "e_a", "content": "Ký ức sống nhánh 1", "source_basis": "direct_experience"},
                {"memory_id": "m_erased_v5", "owner_entity_id": "e_a", "content": "Ký ức bị tẩy nhánh 1", "source_basis": "direct_experience"},
            ],
        )
        rt2 = self.db.commit_sim_turn(
            conversation_id=c_px,
            expected_parent_revision=rt1["revision_id"],
            actor_entity_id="e_a",
            memory_updates=[{"memory_id": "m_erased_v5", "erased": True, "alteration_reason": "Bị tẩy não"}],
        )
        rt3 = self.db.apply_outchat_command(
            conversation_id=c_px, command_type="start_possession",
            payload={"host_entity_id": "e_a", "possession_mode": "T4"}, expected_parent_revision=rt2["revision_id"],
        )
        rt4 = self.db.commit_sim_turn(
            conversation_id=c_px,
            expected_parent_revision=rt3["revision_id"],
            actor_entity_id="e_a",
            memories=[{"memory_id": "m_t4_erased_v5", "owner_entity_id": "e_a", "content": "Trong cửa sổ T4", "source_basis": "direct_experience"}],
        )
        self.db.apply_outchat_command(
            conversation_id=c_px, command_type="detach_possession",
            payload={"return_mode": "observer"}, expected_parent_revision=rt4["revision_id"],
        )
        self.db.rollback_to_revision(
            conversation_id=c_px,
            target_revision_id=rev0,
            reason="Tua ngược kiểm tra T4-erased không hồi sinh",
            paradox_grants=[{"entity_id": "e_a", "scope": "own_memories"}],
        )
        ctx_px = self.db.load_turn_context(conversation_id=c_px, active_entity_ids=["e_a"])
        px_ids = {m["memory_id"] for m in ctx_px["paradox_memories_by_entity"].get("e_a", [])}
        self.assertEqual(px_ids, {"m_live_v5"})
        self.assertNotIn("T4_DETACH_MEMORY_GAP", {a["code"] for a in ctx_px.get("rule_alerts") or []})
        vw_px = load_world_snapshot(self.worlds_dir, c_px)
        self.assertNotIn("T4_DETACH_MEMORY_GAP", {a["code"] for a in vw_px.get("active_rule_alerts") or []})

        # 3. E1c: Narrow domain_scope + generic target_scope='world_rules' cannot spoof domain onto untagged locked rule
        c_dm = "conv_v5_untagged_domain"
        init_dm = self.db.init_sim_session(
            conversation_id=c_dm,
            world_name="V5 Domain Guard",
            initial_entities=[
                {"entity_id": "e_m", "name": "Pháp Sư", "location_ref": "tower"},
                {"entity_id": "e_p", "name": "Cha", "location_ref": "tower"},
                {"entity_id": "e_ch", "name": "Con", "parent_identity_id": "e_p", "location_ref": "tower"},
            ],
            initial_rules=[
                {
                    "rule_id": "r_untagged",
                    "rule_key": "core_untagged_law",
                    "title": "Luật Nền Tổng Quát",
                    "content": "Không ai hồi sinh người đã tan biến.",
                    "scope": {"origin": "locked_outchat"},
                }
            ],
        )
        r_p_narrow = self.db.apply_outchat_command(
            conversation_id=c_dm,
            command_type="grant_permission",
            payload={
                "permission_id": "p_phys_gen",
                "holder_entity_id": "e_m",
                "target_scope": "world_rules",
                "domain_scope": "physics",
                "effective_layer": "sim_reality_edit_granted",
            },
            expected_parent_revision=init_dm["active_head_revision_id"],
        )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c_dm,
                expected_parent_revision=r_p_narrow["revision_id"],
                actor_entity_id="e_m",
                permission_id="p_phys_gen",
                rule_updates=[{"rule_id": "r_untagged", "domain": "physics", "content": "Hồi sinh tự do"}],
            )
        # Explicit target_scope naming the exact rule STILL succeeds (zero false-block!)
        r_p_exact = self.db.apply_outchat_command(
            conversation_id=c_dm,
            command_type="grant_permission",
            payload={
                "permission_id": "p_phys_exact",
                "holder_entity_id": "e_m",
                "target_scope": "rule:core_untagged_law",
                "domain_scope": "physics",
                "effective_layer": "sim_reality_edit_granted",
            },
            expected_parent_revision=r_p_narrow["revision_id"],
        )
        r_ok_exact = self.db.commit_sim_turn(
            conversation_id=c_dm,
            expected_parent_revision=r_p_exact["revision_id"],
            actor_entity_id="e_m",
            permission_id="p_phys_exact",
            rule_updates=[{"rule_id": "r_untagged", "domain": "physics", "content": "Cho phép ngoại lệ vật lý"}],
        )

        # 4. B3: Deleting parent entity clears dangling parent_identity_id on child & rollback restores it cleanly
        r_del_p = self.db.apply_outchat_command(
            conversation_id=c_dm,
            command_type="delete_entity",
            payload={"entity_id": "e_p"},
            expected_parent_revision=r_ok_exact["revision_id"],
        )
        child_after = next(
            e for e in self.db.load_turn_context(conversation_id=c_dm)["entities"] if e["entity_id"] == "e_ch"
        )
        self.assertIsNone(child_after["parent_identity_id"])
        self.assertTrue(self.db.check_world_health(conversation_id=c_dm)["healthy"])
        self.db.rollback_to_revision(
            conversation_id=c_dm,
            target_revision_id=r_ok_exact["revision_id"],
            reason="Khôi phục thực thể cha và liên kết phân thân",
        )
        child_restored = next(
            e for e in self.db.load_turn_context(conversation_id=c_dm)["entities"] if e["entity_id"] == "e_ch"
        )
        self.assertEqual(child_restored["parent_identity_id"], "e_p")
        self.assertTrue(r_del_p["revision_id"])

    def test_34_audit_v6_t2_to_t1_isolation_dedup_time_and_integrity_safety(self) -> None:
        """Verify Audit V6 fixes: T2->T1/T3 session_meta isolation (B1b), multi-amend rule_id safety (D1),
        clean ValidationError on duplicate memory_id/event_id (A4), relationship dedup (A5),
        Sim-chat time jump & past-due due_trigger alerts (C1), same-day HH:MM delta (C2),
        and soft backward linear-time warning (C3).
        """
        # 1. B1b: Switching T2 -> T1 or T3 MUST hide previous T2 cross-host memories from user_session_state.session_meta
        c_sw = "conv_v6_t2_to_t1"
        init_sw = self.db.init_sim_session(
            conversation_id=c_sw,
            world_name="V6 T2 Isolation",
            initial_entities=[
                {"entity_id": "e1", "name": "Một", "location_ref": "r1"},
                {"entity_id": "e2", "name": "Hai", "location_ref": "r2"},
            ],
        )
        r = self.db.apply_outchat_command(
            conversation_id=c_sw, command_type="start_possession",
            payload={"host_entity_id": "e1", "possession_mode": "T2"},
            expected_parent_revision=init_sw["active_head_revision_id"],
        )
        r = self.db.commit_sim_turn(
            conversation_id=c_sw, expected_parent_revision=r["revision_id"], actor_entity_id="e1",
            memories=[{"memory_id": "m_t2_x", "owner_entity_id": "e1", "content": "SecretT2CrossHost99", "source_basis": "direct_experience"}],
        )
        r = self.db.apply_outchat_command(
            conversation_id=c_sw, command_type="set_session_state",
            payload={"mode": "possessing", "host_entity_id": "e2", "possession_mode": "T1"},
            expected_parent_revision=r["revision_id"],
        )
        ctx_t1 = self.db.load_turn_context(conversation_id=c_sw, active_entity_ids=["e2"])
        self.assertNotIn("SecretT2CrossHost99", json.dumps(ctx_t1, ensure_ascii=False))
        self.assertNotIn("t2_observer_memories", ctx_t1["user_session_state"].get("session_meta", {}))

        # 2. A4 & A5: Clean ValidationError on duplicate memory_id/event_id & in-place relationship dedup
        h_sw = r["revision_id"]
        with self.assertRaises(ValidationError):
            self.db.commit_sim_turn(
                conversation_id=c_sw, expected_parent_revision=h_sw, actor_entity_id="e2",
                memories=[{"memory_id": "m_t2_x", "owner_entity_id": "e2", "content": "Dup", "source_basis": "direct_experience"}],
            )
        with self.assertRaises(ValidationError):
            self.db.commit_sim_turn(
                conversation_id=c_sw, expected_parent_revision=h_sw, actor_entity_id="e2",
                events=[
                    {"event_id": "ev_dup_6", "summary": "Ev 1", "actor_entity_ids": ["e2"]},
                    {"event_id": "ev_dup_6", "summary": "Ev 2", "actor_entity_ids": ["e2"]},
                ],
            )
        r_rel1 = self.db.commit_sim_turn(
            conversation_id=c_sw, expected_parent_revision=h_sw, actor_entity_id="e2",
            relationships=[{"from_entity_id": "e1", "to_entity_id": "e2", "relation_type": "ally", "strength": 0.3}],
        )
        r_rel2 = self.db.commit_sim_turn(
            conversation_id=c_sw, expected_parent_revision=r_rel1["revision_id"], actor_entity_id="e2",
            relationships=[{"from_entity_id": "e1", "to_entity_id": "e2", "relation_type": "ally", "strength": 0.85}],
        )
        rels = [
            x for x in self.db.load_turn_context(conversation_id=c_sw)["relationships"]
            if x["from_entity_id"] == "e1" and x["to_entity_id"] == "e2" and x["relation_type"] == "ally"
        ]
        self.assertEqual(len(rels), 1)
        self.assertAlmostEqual(rels[0]["strength"], 0.85)
        self.assertTrue(r_rel2["revision_id"])

        # 3. D1: Amending a rule twice while re-passing original v1 rule_id never crashes with IntegrityError
        c_rl = "conv_v6_rule_re_amend"
        init_rl = self.db.init_sim_session(
            conversation_id=c_rl,
            world_name="V6 Rule Re-Amend",
            initial_entities=[{"entity_id": "e_g", "name": "Thần", "location_ref": "sky"}],
            initial_rules=[
                {"rule_id": "r_g", "rule_key": "law_g", "title": "Trọng lực", "content": "1G", "scope": {"origin": "locked_outchat"}},
            ],
        )
        rp = self.db.apply_outchat_command(
            conversation_id=c_rl, command_type="grant_permission",
            payload={"permission_id": "p_g", "holder_entity_id": "e_g", "target_scope": "*", "domain_scope": "*", "effective_layer": "sim_reality_edit_granted"},
            expected_parent_revision=init_rl["active_head_revision_id"],
        )
        ra1 = self.db.commit_sim_turn(
            conversation_id=c_rl, expected_parent_revision=rp["revision_id"], actor_entity_id="e_g", permission_id="p_g",
            rule_updates=[{"rule_id": "r_g", "rule_key": "law_g", "content": "0.5G"}],
        )
        ra2 = self.db.commit_sim_turn(
            conversation_id=c_rl, expected_parent_revision=ra1["revision_id"], actor_entity_id="e_g", permission_id="p_g",
            rule_updates=[{"rule_id": "r_g", "rule_key": "law_g", "content": "0.2G"}],
        )
        active_laws = [x for x in self.db.load_turn_context(conversation_id=c_rl)["world_rules"] if x["rule_key"] == "law_g"]
        self.assertEqual(len(active_laws), 1)
        self.assertEqual(active_laws[0]["content"], "0.2G")
        self.assertTrue(ra2["revision_id"])

        # 4. C1, C2, C3: Same-day HH:MM delta, Sim-chat time-jump TIME_JUMP_DUE_THREADS, and backward time warning
        self.assertEqual(
            SimEngineDB._compute_linear_time_delta("Ngày 1 - 08:00", "Ngày 1 - 20:00"),
            {"value": 12, "unit": "hours"},
        )
        c_tm = "conv_v6_time"
        init_tm = self.db.init_sim_session(
            conversation_id=c_tm,
            world_name="V6 Time",
            ontology_schema={"time_model": "tuyến tính", "locked_axes": ["time_model"]},
            metadata={"world_time": "Ngày 1 - 08:00"},
            initial_entities=[{"entity_id": "e_a", "name": "An", "location_ref": "cave"}],
            initial_threads=[{"thread_id": "th_d5", "thread_kind": "pending_consequence", "title": "Hạn Ngày 5", "due_trigger": "Ngày 5 - 12:00"}],
        )
        rt1 = self.db.commit_sim_turn(
            conversation_id=c_tm, expected_parent_revision=init_tm["active_head_revision_id"], actor_entity_id="e_a",
            world_time="Ngày 1 - 08:00",
            events=[{"summary": "Bắt đầu bế quan", "location_ref": "cave", "actor_entity_ids": ["e_a"]}],
        )
        rt2 = self.db.commit_sim_turn(
            conversation_id=c_tm, expected_parent_revision=rt1["revision_id"], actor_entity_id="e_a",
            world_time="Ngày 10 - 08:00",
            events=[{"summary": "Xuất quan sau 9 ngày", "location_ref": "cave", "actor_entity_ids": ["e_a"]}],
        )
        ctx_tm = self.db.load_turn_context(conversation_id=c_tm, active_entity_ids=["e_a"])
        self.assertIn("TIME_JUMP_DUE_THREADS", {a["code"] for a in ctx_tm["active_rule_alerts"]})
        rt_back = self.db.commit_sim_turn(
            conversation_id=c_tm, expected_parent_revision=rt2["revision_id"], actor_entity_id="e_a",
            world_time="Ngày 3 - 08:00",
            events=[{"summary": "Ghi nhầm lùi ngày", "location_ref": "cave", "actor_entity_ids": ["e_a"]}],
        )
        self.assertIn("LINEAR_TIME_MOVED_BACKWARD", {w["code"] for w in rt_back.get("warnings", [])})

    def test_35_audit_v7_multiworld_fts_remote_dest_and_memory_integrity(self) -> None:
        """Verify Audit V7 fixes: multi-world FTS5 scoping (V7-10/V7C-1b), remote destination
        item relocation guard + everyday/supernatural anti-false-block (V7B-3a/3b), and
        §10 confirmed/active memory integrity (V7-5/V7B-4/V7C-6).
        """
        # 1. Multi-world shared .db FTS5 isolation across rollback_to_revision, reset_world, and delete_entity
        c_mw = "conv_v7_multiworld_fts"
        imw = self.db.init_sim_session(
            conversation_id=c_mw,
            world_name="Alpha V7",
            initial_entities=[{"entity_id": "e_alpha", "name": "Alpha", "location_ref": "hall"}],
        )
        r_a1 = self.db.commit_sim_turn(
            conversation_id=c_mw,
            expected_parent_revision=imw["active_head_revision_id"],
            actor_entity_id="e_alpha",
            memories=[
                {
                    "memory_id": "m_alpha_v7",
                    "owner_entity_id": "e_alpha",
                    "content": "Kho báu AlphaV7Unique",
                    "source_basis": "direct_experience",
                }
            ],
            events=[
                {
                    "event_id": "ev_alpha_v7",
                    "summary": "Sự kiện AlphaV7Event",
                    "location_ref": "hall",
                    "actor_entity_ids": ["e_alpha"],
                }
            ],
        )
        # Inject sibling world into the same SQLite DB file
        with self.db._open_db(c_mw, must_exist=True) as conn_mw:
            now_mw = "2027-01-02T12:00:00Z"
            conn_mw.execute(
                "INSERT INTO worlds (world_id, conversation_id, name, description, ontology_schema_json, active_head_revision_id, active_branch_id, snapshot_interval, metadata_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, NULL, 'main', 5, '{}', ?, ?)",
                ("world_beta_v7", "conv_beta_v7", "Beta V7", "Sibling world", "{}", now_mw, now_mw),
            )
            conn_mw.execute(
                "INSERT INTO revisions (revision_id, world_id, parent_revision_id, branch_id, seq_no, status, turn_kind, summary, payload_json, snapshot_json, created_at) VALUES ('rev_beta_v7_0', 'world_beta_v7', NULL, 'main', 100, 'active', 'outchat', 'Init Beta', '{}', NULL, ?)",
                (now_mw,),
            )
            conn_mw.execute("UPDATE worlds SET active_head_revision_id = 'rev_beta_v7_0' WHERE world_id = 'world_beta_v7'")
            conn_mw.execute(
                "INSERT INTO user_session_state (session_id, world_id, mode, session_meta_json, updated_at_revision, updated_at) VALUES ('world_beta_v7', 'world_beta_v7', 'observer', '{}', 'rev_beta_v7_0', ?)",
                (now_mw,),
            )
            conn_mw.execute(
                "INSERT INTO entities (entity_id, world_id, name, entity_kind, status, location_ref, state_json, created_at_revision, updated_at_revision, created_at, updated_at) VALUES ('e_beta_v7', 'world_beta_v7', 'Beta', 'character', 'active', 'port', '{}', 'rev_beta_v7_0', 'rev_beta_v7_0', ?, ?)",
                (now_mw, now_mw),
            )
            conn_mw.execute(
                "INSERT INTO memories_and_knowledge (memory_id, world_id, owner_entity_id, record_type, content, epistemic_status, source_basis, tags_json, created_at_revision, visibility_status, paradox_visible_to_json, created_at, updated_at) VALUES ('m_beta_v7', 'world_beta_v7', 'e_beta_v7', 'memory', 'Bí mật BetaV7Unique', 'confirmed', 'direct_experience', '[]', 'rev_beta_v7_0', 'active', '[]', ?, ?)",
                (now_mw, now_mw),
            )
            conn_mw.execute(
                "INSERT INTO memories_fts (memory_id, owner_entity_id, record_type, content, source_basis, tags_text) VALUES ('m_beta_v7', 'e_beta_v7', 'memory', 'Bí mật BetaV7Unique', 'direct_experience', '')"
            )
            conn_mw.execute(
                "INSERT INTO sim_events (event_id, world_id, revision_id, event_type, summary, details_json, actor_entity_ids_json, location_ref, cause_source, created_at) VALUES ('ev_beta_v7', 'world_beta_v7', 'rev_beta_v7_0', 'action', 'Sự kiện BetaV7Event', '{}', '[\"e_beta_v7\"]', 'port', 'sim_action', ?)",
                (now_mw,),
            )
            conn_mw.execute(
                "INSERT INTO events_fts (event_id, revision_id, cause_source, summary, details_text, location_ref) VALUES ('ev_beta_v7', 'rev_beta_v7_0', 'sim_action', 'Sự kiện BetaV7Event', '{}', 'port')"
            )
            conn_mw.commit()

        self.assertTrue(r_a1["revision_id"])
        # Rollback Alpha -> Beta FTS5 MUST remain intact!
        self.db.rollback_to_revision(
            conversation_id=c_mw,
            target_revision_id=imw["active_head_revision_id"],
            reason="Tua ngược Alpha",
        )
        with self.db._open_db(c_mw, must_exist=True) as conn_chk1:
            self.assertEqual(conn_chk1.execute("SELECT COUNT(*) FROM memories_fts WHERE memory_id = 'm_beta_v7'").fetchone()[0], 1)
            self.assertEqual(conn_chk1.execute("SELECT COUNT(*) FROM events_fts WHERE event_id = 'ev_beta_v7'").fetchone()[0], 1)
            self.assertEqual(conn_chk1.execute("SELECT COUNT(*) FROM memories_fts WHERE memory_id = 'm_alpha_v7'").fetchone()[0], 0)
        # Delete Alpha entity & Reset Alpha -> Beta FTS5 MUST STILL remain intact!
        self.db.apply_outchat_command(
            conversation_id=c_mw,
            command_type="delete_entity",
            payload={"entity_id": "e_alpha"},
        )
        self.db.apply_outchat_command(
            conversation_id=c_mw,
            command_type="reset_world",
            payload={"confirm": True, "world_name": "Alpha Reset"},
        )
        with self.db._open_db(c_mw, must_exist=True) as conn_chk2:
            self.assertEqual(conn_chk2.execute("SELECT COUNT(*) FROM memories_fts WHERE memory_id = 'm_beta_v7'").fetchone()[0], 1)
            self.assertEqual(conn_chk2.execute("SELECT COUNT(*) FROM events_fts WHERE event_id = 'ev_beta_v7'").fetchone()[0], 1)

        # 2. Remote destination relocation guard (V7B-3a/3b) + everyday/supernatural anti-false-block
        c_it = "conv_v7_remote_dest"
        iit = self.db.init_sim_session(
            conversation_id=c_it,
            world_name="V7 Remote Dest",
            initial_entities=[
                {"entity_id": "e_a", "name": "An", "location_ref": "hall"},
                {"entity_id": "e_c", "name": "Người Đưa Thư", "location_ref": "hall"},
            ],
            initial_items=[
                {"item_id": "i_bomb", "name": "Quả Bom", "owner_or_holder": "e_a", "quantity": 1},
                {"item_id": "i_bag", "name": "Túi Vải", "owner_or_holder": "e_a", "quantity": 1},
            ],
        )
        h_it = iit["active_head_revision_id"]
        # Attack A: Store held item straight into remote room 'vault' from 'hall' without moving/access_basis -> BLOCKED!
        with self.assertRaises(InvalidItemError) as cm_store:
            self.db.commit_sim_turn(
                conversation_id=c_it,
                expected_parent_revision=h_it,
                actor_entity_id="e_a",
                item_updates=[{"item_id": "i_bomb", "location_ref": "vault"}],
            )
        self.assertEqual(cm_store.exception.details.get("reason"), "remote_relocation_without_access_basis")
        # Attack B: Drop held item straight onto remote room 'vault' floor without moving/access_basis -> BLOCKED!
        with self.assertRaises(InvalidItemError) as cm_drop:
            self.db.commit_sim_turn(
                conversation_id=c_it,
                expected_parent_revision=h_it,
                actor_entity_id="e_a",
                item_updates=[{"item_id": "i_bag", "owner_or_holder": None, "location_ref": "vault"}],
            )
        self.assertEqual(cm_drop.exception.details.get("reason"), "remote_relocation_without_access_basis")
        # Attack C: Walk hall -> vault, try to drop into unvisited 3rd room 'basement' -> BLOCKED!
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=c_it,
                expected_parent_revision=h_it,
                actor_entity_id="e_a",
                entity_updates=[{"entity_id": "e_a", "location_ref": "vault"}],
                item_updates=[{"item_id": "i_bag", "owner_or_holder": None, "location_ref": "basement"}],
            )
        # Valid Everyday 1: Drop i_bag at 'hall' THEN walk to 'vault' in same turn -> SUCCEEDS!
        r_it1 = self.db.commit_sim_turn(
            conversation_id=c_it,
            expected_parent_revision=h_it,
            actor_entity_id="e_a",
            entity_updates=[{"entity_id": "e_a", "location_ref": "vault"}],
            item_updates=[{"item_id": "i_bag", "owner_or_holder": None, "location_ref": "hall"}],
        )
        h_it = r_it1["revision_id"]
        # Valid Everyday 2: Walk vault -> study THEN store i_bomb at 'study' in same turn -> SUCCEEDS!
        r_it2 = self.db.commit_sim_turn(
            conversation_id=c_it,
            expected_parent_revision=h_it,
            actor_entity_id="e_a",
            entity_updates=[{"entity_id": "e_a", "location_ref": "study"}],
            item_updates=[{"item_id": "i_bomb", "location_ref": "study"}],
        )
        h_it = r_it2["revision_id"]
        # Valid Supernatural: Teleport i_bomb from 'study' to 'vault' WITH access_basis -> SUCCEEDS!
        r_it3 = self.db.commit_sim_turn(
            conversation_id=c_it,
            expected_parent_revision=h_it,
            actor_entity_id="e_a",
            item_updates=[{"item_id": "i_bomb", "location_ref": "vault", "access_basis": "Thuấn di không gian gửi vào hầm"}],
        )
        h_it = r_it3["revision_id"]
        # Valid Courier: e_c carries loose i_bag from 'hall' to 'vault' while e_a stays at 'study' -> SUCCEEDS!
        r_it4 = self.db.commit_sim_turn(
            conversation_id=c_it,
            expected_parent_revision=h_it,
            actor_entity_id="e_a",
            entity_updates=[{"entity_id": "e_c", "location_ref": "vault"}],
            item_updates=[{"item_id": "i_bag", "location_ref": "vault"}],
        )
        h_it = r_it4["revision_id"]
        # Valid Environmental Event: flood at 'vault' washes i_bag to 'river' while e_a stays at 'study' -> SUCCEEDS!
        r_it5 = self.db.commit_sim_turn(
            conversation_id=c_it,
            expected_parent_revision=h_it,
            actor_entity_id="e_a",
            events=[{"summary": "Nước lũ tràn hầm cuốn trôi túi vải ra sông", "location_ref": "vault", "cause_source": "world_law"}],
            item_updates=[{"item_id": "i_bag", "location_ref": "river"}],
        )
        self.assertTrue(r_it5["revision_id"])

        # 3. §10 Confirmed / active memory integrity (V7-5, V7B-4, V7C-6) + anti-false-block
        c_mem = "conv_v7_mem_integrity"
        imem = self.db.init_sim_session(
            conversation_id=c_mem,
            world_name="V7 Memory Integrity",
            initial_entities=[{"entity_id": "e_a", "name": "An", "location_ref": "hall"}],
        )
        rm1 = self.db.commit_sim_turn(
            conversation_id=c_mem,
            expected_parent_revision=imem["active_head_revision_id"],
            actor_entity_id="e_a",
            memories=[
                {
                    "memory_id": "m_conf_v7",
                    "owner_entity_id": "e_a",
                    "record_type": "memory",
                    "epistemic_status": "confirmed",
                    "content": "An tận mắt thấy mật thư trong két sắt",
                    "source_basis": "direct_experience",
                },
                {
                    "memory_id": "m_unv_v7",
                    "owner_entity_id": "e_a",
                    "record_type": "memory",
                    "epistemic_status": "unverified",
                    "content": "An nghe loáng thoáng tiếng bước chân",
                    "source_basis": "partial_overhearing",
                },
            ],
        )
        h_mem = rm1["revision_id"]
        # Attack A: Silent erase of active memory without alteration_reason -> BLOCKED!
        with self.assertRaises(ValidationError) as cm_er:
            self.db.commit_sim_turn(
                conversation_id=c_mem,
                expected_parent_revision=h_mem,
                actor_entity_id="e_a",
                memory_updates=[{"memory_id": "m_conf_v7", "erased": True}],
            )
        self.assertEqual(cm_er.exception.details.get("reason"), "erase_memory_without_alteration_reason")
        # Attack B: Silent downgrade confirmed -> unverified without alteration_reason -> BLOCKED!
        with self.assertRaises(ValidationError) as cm_dg:
            self.db.commit_sim_turn(
                conversation_id=c_mem,
                expected_parent_revision=h_mem,
                actor_entity_id="e_a",
                memory_updates=[{"memory_id": "m_conf_v7", "epistemic_status": "unverified"}],
            )
        self.assertEqual(cm_dg.exception.details.get("reason"), "downgrade_confirmed_memory_without_alteration_reason")
        # Soft warning (NO false-block!): updating content of confirmed memory without alteration_reason
        rm_warn = self.db.commit_sim_turn(
            conversation_id=c_mem,
            expected_parent_revision=h_mem,
            actor_entity_id="e_a",
            memory_updates=[{"memory_id": "m_conf_v7", "content": "An tận mắt thấy mật thư dấu sáp đỏ trong két sắt"}],
        )
        self.assertIn(
            "CONFIRMED_MEMORY_CONTENT_MODIFIED_WITHOUT_REASON",
            {w["code"] for w in rm_warn.get("warnings", [])},
        )
        h_mem = rm_warn["revision_id"]
        # Completely silent & valid: tags-only update, promoting unverified -> confirmed, and erasing/downgrading WITH alteration_reason!
        rm_ok = self.db.commit_sim_turn(
            conversation_id=c_mem,
            expected_parent_revision=h_mem,
            actor_entity_id="e_a",
            memory_updates=[
                {"memory_id": "m_conf_v7", "tags": ["clue"]},
                {"memory_id": "m_unv_v7", "epistemic_status": "confirmed", "source_basis": "direct_experience"},
            ],
        )
        self.assertNotIn("CONFIRMED_MEMORY_CONTENT_MODIFIED_WITHOUT_REASON", {w["code"] for w in rm_ok.get("warnings", [])})
        rm_legit = self.db.commit_sim_turn(
            conversation_id=c_mem,
            expected_parent_revision=rm_ok["revision_id"],
            actor_entity_id="e_a",
            memory_updates=[
                {
                    "memory_id": "m_conf_v7",
                    "epistemic_status": "refuted",
                    "alteration_reason": "Phát hiện mật thư là bản giả do ảo thuật tạo ra",
                },
                {
                    "memory_id": "m_unv_v7",
                    "erased": True,
                    "alteration_reason": "Dính bùa xóa trí nhớ của kẻ lạ mặt",
                },
            ],
        )
        self.assertTrue(rm_legit["revision_id"])

    def test_36_audit_v8_entity_perm_scope_multiscene_items_and_autonomous_core(self) -> None:
        """Verify Audit V8 fixes: entity-scoped sim_reality_edit_granted checks (V8-1a1/1a3),
        multi-scene omitted-actor item distance guards + anti-false-block (V8-2a1..3/V8-9a/V8-2b),
        and T4 empty-vessel has_autonomous_core protection (V8-9b).
        """
        # 1. Entity reality permission scope enforcement (V8-1a1, V8-1a3, V8-1b)
        c1 = "conv_v8_perm_scope"
        self.db.init_sim_session(
            conversation_id=c1,
            world_name="V8 Perm Scope",
            initial_entities=[
                {"entity_id": "e_wx", "name": "Pháp Sư Mưa", "location_ref": "hall"},
                {"entity_id": "e_del", "name": "Kẻ Bị Xóa", "location_ref": "hall"},
                {"entity_id": "e_god", "name": "Thần Thực Tại", "location_ref": "sky"},
                {"entity_id": "e_ves", "name": "Vỏ Rỗng", "location_ref": "lab", "state": {"is_empty_vessel": True}},
            ],
        )
        self.db.apply_outchat_command(
            conversation_id=c1, command_type="grant_permission",
            payload={
                "permission_id": "p_wx_narrow",
                "holder_entity_id": "e_wx",
                "effective_layer": "sim_reality_edit_granted",
                "target_scope": "rule:rain_law",
                "domain_scope": "weather",
            },
        )
        self.db.apply_outchat_command(
            conversation_id=c1, command_type="grant_permission",
            payload={
                "permission_id": "p_ent_revive",
                "holder_entity_id": "e_god",
                "effective_layer": "sim_reality_edit_granted",
                "target_scope": "entity:e_del",
                "domain_scope": "resurrection",
            },
        )
        r_del = self.db.apply_outchat_command(
            conversation_id=c1, command_type="delete_entity", payload={"entity_id": "e_del"},
        )
        self.db.commit_sim_turn(
            conversation_id=c1, expected_parent_revision=r_del["revision_id"], actor_entity_id="e_wx",
            entity_updates=[{"entity_id": "e_pruned", "name": "Nhánh Cắt", "location_ref": "hall"}],
            memories=[{"memory_id": "m_pr_v8", "owner_entity_id": "e_pruned", "content": "Neo khóa ngoại", "source_basis": "direct_experience"}],
        )
        self.db.rollback_to_revision(conversation_id=c1, target_revision_id=r_del["revision_id"], reason="Tạo pruned_by_rollback")
        h1 = self.db.load_turn_context(conversation_id=c1)["world"]["active_head_revision_id"]

        # Narrow weather permission MUST NOT revive deleted, revive pruned, or inject has_autonomous_core!
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c1, expected_parent_revision=h1,
                actor_entity_id="e_wx", permission_id="p_wx_narrow",
                entity_updates=[{"entity_id": "e_del", "status": "active"}],
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c1, expected_parent_revision=h1,
                actor_entity_id="e_wx", permission_id="p_wx_narrow",
                entity_updates=[{"entity_id": "e_pruned", "status": "active"}],
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c1, expected_parent_revision=h1,
                actor_entity_id="e_wx", permission_id="p_wx_narrow",
                entity_updates=[{"entity_id": "e_ves", "state_patch": {"has_autonomous_core": True}}],
            )
        # Entity-scoped resurrection permission SUCCEEDS on its target entity e_del!
        r_rev_ok = self.db.commit_sim_turn(
            conversation_id=c1, expected_parent_revision=h1,
            actor_entity_id="e_god", permission_id="p_ent_revive",
            entity_updates=[{"entity_id": "e_del", "status": "active"}],
        )
        self.assertTrue(r_rev_ok["revision_id"])

        # 2. T4 empty-vessel has_autonomous_core protection (V8-9b) + valid awakening with world_mechanism_basis
        r_t4_s = self.db.apply_outchat_command(
            conversation_id=c1, command_type="start_possession",
            payload={"host_entity_id": "e_ves", "possession_mode": "T4"},
        )
        with self.assertRaises(PermissionDeniedError) as cm_core:
            self.db.commit_sim_turn(
                conversation_id=c1, expected_parent_revision=r_t4_s["revision_id"], actor_entity_id="e_ves",
                entity_updates=[{"entity_id": "e_ves", "state_patch": {"has_autonomous_core": True}}],
            )
        self.assertEqual(cm_core.exception.details.get("reason"), "autonomous_core_injection_without_basis")
        # Genuine in-world awakening WITH world_mechanism_basis SUCCEEDS and survives T4 detach!
        r_awake = self.db.commit_sim_turn(
            conversation_id=c1, expected_parent_revision=r_t4_s["revision_id"], actor_entity_id="e_ves",
            world_mechanism_basis="Cấy lõi linh hồn tự chủ hợp lệ theo thuật luyện kim thế giới",
            entity_updates=[{"entity_id": "e_ves", "state_patch": {"has_autonomous_core": True}}],
        )
        self.db.apply_outchat_command(
            conversation_id=c1, command_type="detach_possession", payload={"return_mode": "observer"},
        )
        v_after = [e for e in self.db.load_turn_context(conversation_id=c1)["entities"] if e["entity_id"] == "e_ves"][0]
        self.assertEqual(v_after["status"], "active")
        self.assertTrue(r_awake["revision_id"])

        # 3. Multi-scene omitted-actor item distance guards (V8-2a1..3, V8-9a) + valid multi-scene anti-false-block (V8-2b)
        c2 = "conv_v8_multiscene_items"
        i2 = self.db.init_sim_session(
            conversation_id=c2,
            world_name="V8 Multi-Scene Items",
            initial_entities=[
                {"entity_id": "e_a", "name": "An", "location_ref": "hall"},
                {"entity_id": "e_b", "name": "Bình", "location_ref": "vault"},
                {"entity_id": "e_c", "name": "Chi", "location_ref": "garden"},
            ],
            initial_items=[
                {"item_id": "i_bomb", "name": "Bom An", "owner_or_holder": "e_a", "quantity": 1},
                {"item_id": "i_vase", "name": "Bình Gốm Vườn", "owner_or_holder": None, "location_ref": "garden", "quantity": 1},
                {"item_id": "i_chi_sw", "name": "Kiếm Chi", "owner_or_holder": "e_c", "quantity": 1},
                {"item_id": "i_chi_pot", "name": "Bình Máu Chi", "owner_or_holder": "e_c", "quantity": 3},
                {"item_id": "i_a_cup", "name": "Cốc An", "owner_or_holder": "e_a", "quantity": 1},
                {"item_id": "i_a_pot", "name": "Thuốc An", "owner_or_holder": "e_a", "quantity": 2},
                {"item_id": "i_b_key", "name": "Chìa Bình", "owner_or_holder": "e_b", "quantity": 1},
            ],
        )
        h2 = i2["active_head_revision_id"]
        two_scene_events = [
            {"summary": "An ở sảnh", "location_ref": "hall", "actor_entity_ids": ["e_a"]},
            {"summary": "Bình ở hầm", "location_ref": "vault", "actor_entity_ids": ["e_b"]},
        ]
        # Attacks: remote drop to unvisited garden, remote drop across unbridged hall->vault, remote break, remote strip, remote use!
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=c2, expected_parent_revision=h2, actor_entity_id=None,
                events=two_scene_events,
                item_updates=[{"item_id": "i_bomb", "owner_or_holder": None, "location_ref": "garden"}],
            )
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=c2, expected_parent_revision=h2, actor_entity_id=None,
                events=two_scene_events,
                item_updates=[{"item_id": "i_bomb", "owner_or_holder": None, "location_ref": "vault"}],
            )
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=c2, expected_parent_revision=h2, actor_entity_id=None,
                events=two_scene_events,
                item_updates=[{"item_id": "i_vase", "operational_state": "broken"}],
            )
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=c2, expected_parent_revision=h2, actor_entity_id=None,
                events=two_scene_events,
                item_updates=[{"item_id": "i_chi_sw", "owner_or_holder": None}],
            )
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=c2, expected_parent_revision=h2, actor_entity_id=None,
                events=two_scene_events,
                item_usages=[{"item_id": "i_chi_pot", "consume_quantity": 1}],
            )
        # Valid multi-scene parallel actions: An breaks own cup + drinks own potion in hall, Bình drops own key in vault -> SUCCEEDS!
        r_ms1 = self.db.commit_sim_turn(
            conversation_id=c2, expected_parent_revision=h2, actor_entity_id=None,
            events=two_scene_events,
            item_updates=[
                {"item_id": "i_a_cup", "operational_state": "broken"},
                {"item_id": "i_b_key", "owner_or_holder": None, "location_ref": "vault"},
            ],
            item_usages=[{"item_id": "i_a_pot", "consume_quantity": 1}],
        )
        # Valid environmental world_law event at garden breaks loose i_vase during multi-scene turn -> SUCCEEDS!
        r_ms2 = self.db.commit_sim_turn(
            conversation_id=c2, expected_parent_revision=r_ms1["revision_id"], actor_entity_id=None,
            events=two_scene_events + [{"summary": "Gió bão quật vỡ bình gốm ở vườn", "location_ref": "garden", "cause_source": "world_law"}],
            item_updates=[{"item_id": "i_vase", "operational_state": "broken"}],
        )
        # Valid bridging carrier move (An walks hall->vault and leaves i_bomb at hall) + remote access_basis -> SUCCEEDS!
        r_ms3 = self.db.commit_sim_turn(
            conversation_id=c2, expected_parent_revision=r_ms2["revision_id"], actor_entity_id=None,
            events=two_scene_events,
            entity_updates=[{"entity_id": "e_a", "location_ref": "vault"}],
            item_updates=[
                {"item_id": "i_bomb", "owner_or_holder": None, "location_ref": "hall"},
                {"item_id": "i_chi_sw", "owner_or_holder": None, "access_basis": "Phép đoạt kiếm từ xa"},
            ],
        )
        self.assertTrue(r_ms3["revision_id"])

    def test_37_audit_v9_scope_word_boundary_observer_spoof_and_reserved_tags(self) -> None:
        """Verify Audit V9 fixes: word-boundary entity domain scope (V9-1a), observer spoofing
        during possessing mode (V9-1b1/1b2), reserved system/T4 memory tags (V9-2c), and
        Out-chat-reserved details.is_host_blind_spot in Sim-chat events (V9-1e2).
        """
        c1 = "conv_v9_hardening"
        self.db.init_sim_session(
            conversation_id=c1,
            world_name="V9 Hardening",
            initial_entities=[
                {"entity_id": "e_a", "name": "An", "location_ref": "hall"},
                {"entity_id": "e_b", "name": "Bình", "location_ref": "vault"},
                {"entity_id": "e_c", "name": "Chi", "location_ref": "garden"},
                {"entity_id": "e_del", "name": "Kẻ Bị Xóa", "location_ref": "hall"},
            ],
            initial_items=[
                {"item_id": "i_a_own", "name": "Kiếm An", "owner_or_holder": "e_a", "quantity": 1},
                {"item_id": "i_chi_sw", "name": "Kiếm Chi", "owner_or_holder": "e_c", "quantity": 1},
                {"item_id": "i_chi_pot", "name": "Thuốc Chi", "owner_or_holder": "e_c", "quantity": 2},
            ],
        )
        self.db.apply_outchat_command(conversation_id=c1, command_type="delete_entity", payload={"entity_id": "e_del"})

        # 1. V9-1a: Word-boundary domain_scope check — 'fireball'/'rainfall'/'maritime'/'small_weather'
        #    MUST NOT match 'all'/'time', while valid 'life_and_death' / 'hồi sinh' MUST succeed!
        for bad_dom in ("fireball", "rainfall", "maritime", "small_weather"):
            pid = f"p_v9_{bad_dom}"
            self.db.apply_outchat_command(
                conversation_id=c1, command_type="grant_permission",
                payload={
                    "permission_id": pid,
                    "holder_entity_id": "e_a",
                    "effective_layer": "sim_reality_edit_granted",
                    "target_scope": "*",
                    "domain_scope": bad_dom,
                },
            )
            h_cur = self.db.load_turn_context(conversation_id=c1)["world"]["active_head_revision_id"]
            with self.assertRaises(PermissionDeniedError):
                self.db.commit_sim_turn(
                    conversation_id=c1, expected_parent_revision=h_cur,
                    actor_entity_id="e_a", permission_id=pid,
                    entity_updates=[{"entity_id": "e_del", "status": "active"}],
                )
        # Valid compound domain 'life_and_death' revives e_del cleanly (no false-block!)
        self.db.apply_outchat_command(
            conversation_id=c1, command_type="grant_permission",
            payload={
                "permission_id": "p_v9_life",
                "holder_entity_id": "e_a",
                "effective_layer": "sim_reality_edit_granted",
                "target_scope": "*",
                "domain_scope": "life_and_death",
            },
        )
        h_cur = self.db.load_turn_context(conversation_id=c1)["world"]["active_head_revision_id"]
        r_ok_rev = self.db.commit_sim_turn(
            conversation_id=c1, expected_parent_revision=h_cur,
            actor_entity_id="e_a", permission_id="p_v9_life",
            entity_updates=[{"entity_id": "e_del", "status": "active"}],
        )
        self.assertTrue(r_ok_rev["revision_id"])

        # 2. V9-1b1 & V9-1b2: Spoofing 'observer' while possessing host e_a in T1 cannot bypass remote item guards,
        #    while genuine observer mode AND host's own local item still work without false-block!
        r_t1 = self.db.apply_outchat_command(
            conversation_id=c1, command_type="start_possession",
            payload={"host_entity_id": "e_a", "possession_mode": "T1"},
        )
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=c1, expected_parent_revision=r_t1["revision_id"],
                actor_entity_id=None,
                events=[
                    {"summary": "An ở sảnh", "location_ref": "hall", "actor_entity_ids": ["observer", "e_a"]},
                    {"summary": "Bình ở hầm", "location_ref": "vault", "actor_entity_ids": ["e_b"]},
                ],
                item_updates=[{"item_id": "i_chi_sw", "owner_or_holder": None}],
            )
        with self.assertRaises(InvalidItemError):
            self.db.commit_sim_turn(
                conversation_id=c1, expected_parent_revision=r_t1["revision_id"],
                actor_entity_id="observer",
                item_usages=[{"item_id": "i_chi_pot", "consume_quantity": 1}],
            )
        # Host's own local item at hall still works smoothly!
        r_own_ok = self.db.commit_sim_turn(
            conversation_id=c1, expected_parent_revision=r_t1["revision_id"],
            actor_entity_id="e_a",
            item_usages=[{"item_id": "i_a_own", "consume_quantity": 0}],
        )
        # Detach to genuine observer mode -> observer acting on remote item works cleanly!
        r_obs = self.db.apply_outchat_command(
            conversation_id=c1, command_type="detach_possession", payload={"return_mode": "observer"},
        )
        r_obs_ok = self.db.commit_sim_turn(
            conversation_id=c1, expected_parent_revision=r_obs["revision_id"],
            actor_entity_id="observer",
            item_usages=[{"item_id": "i_chi_pot", "consume_quantity": 0}],
        )
        h_cur = r_obs_ok["revision_id"]
        self.assertTrue(r_own_ok["revision_id"])

        # 3. V9-2c: Reserved system/T4 memory tags blocked in Sim-chat memories AND memory_updates,
        #    while normal user tags (e.g. 'clue', 'convinced') succeed cleanly!
        for bad_tag in ("_erased_by_outchat", "erased_by_T4_detach", "pruned_by_rollback", "_custom_sys"):
            with self.assertRaises(PermissionDeniedError):
                self.db.commit_sim_turn(
                    conversation_id=c1, expected_parent_revision=h_cur, actor_entity_id="e_a",
                    memories=[{
                        "memory_id": f"m_bad_{bad_tag}",
                        "owner_entity_id": "e_a",
                        "content": "Ký ức giả mạo thẻ hệ thống",
                        "source_basis": "direct_experience",
                        "tags": [bad_tag],
                    }],
                )
        r_m_norm = self.db.commit_sim_turn(
            conversation_id=c1, expected_parent_revision=h_cur, actor_entity_id="e_a",
            memories=[{
                "memory_id": "m_v9_ok",
                "owner_entity_id": "e_a",
                "content": "Ký ức bình thường",
                "source_basis": "direct_experience",
                "tags": ["clue", "convinced"],
            }],
        )
        h_cur = r_m_norm["revision_id"]
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c1, expected_parent_revision=h_cur, actor_entity_id="e_a",
                memory_updates=[{"memory_id": "m_v9_ok", "tags": ["erased_by_T4_detach"]}],
            )

        # 4. V9-1e2: Out-chat-reserved details.is_host_blind_spot blocked in Sim-chat events,
        #    while Out-chat record_event can still set it cleanly!
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c1, expected_parent_revision=h_cur, actor_entity_id="e_a",
                events=[{
                    "summary": "Thử gắn điểm mù từ Sim-chat",
                    "location_ref": "hall",
                    "actor_entity_ids": ["e_a"],
                    "details": {"is_host_blind_spot": True},
                }],
            )
        r_oc_bs = self.db.apply_outchat_command(
            conversation_id=c1, command_type="record_event",
            payload={"summary": "Lệnh ngầm Out-chat", "details": {"is_host_blind_spot": True}},
        )
        self.assertTrue(r_oc_bs["revision_id"])

    def test_38_audit_v10_phantom_actor_observer_perm_lock_and_domain_tokens(self) -> None:
        """Verify Audit V10 fixes: rejecting phantom non-existent actor_entity_id (V10-1a),
        blocking __observer__ permissions while possessing in T1/T3 (V10-1b), and word-boundary
        matching in _domains_match without breaking composite labels (V10-1c).
        """
        c1 = "conv_v10_hardening"
        self.db.init_sim_session(
            conversation_id=c1,
            world_name="V10 Hardening",
            ontology_schema={
                "time_model": "Tuyến tính một chiều",
                "space_model": "3D chuẩn",
                "locked_axes": ["time_model", "space_model"],
            },
            initial_entities=[
                {"entity_id": "e_mortal", "name": "Phàm Nhân", "location_ref": "hall"},
                {"entity_id": "e_other", "name": "Kẻ Ở Vườn", "location_ref": "garden"},
                {"entity_id": "e_del", "name": "Người Xóa", "location_ref": "hall"},
            ],
            initial_items=[
                {"item_id": "i_garden_sw", "name": "Kiếm Vườn", "owner_or_holder": "e_other", "quantity": 2},
            ],
            initial_rules=[
                {"rule_id": "r_magic", "rule_key": "no_magic", "rule_kind": "world_law", "title": "Không Phép", "content": "Cấm phép", "scope": {"origin": "locked_outchat", "domain": "magic"}},
            ],
        )
        self.db.apply_outchat_command(conversation_id=c1, command_type="delete_entity", payload={"entity_id": "e_del"})

        # 1. V10-1a: Phantom non-existent actor_entity_id rejected, while creating actor in same turn succeeds!
        h = self.db.load_turn_context(conversation_id=c1)["world"]["active_head_revision_id"]
        with self.assertRaises(NotFoundError):
            self.db.commit_sim_turn(
                conversation_id=c1, expected_parent_revision=h,
                actor_entity_id="e_phantom_999",
                item_updates=[{"item_id": "i_garden_sw", "owner_or_holder": None}],
            )
        with self.assertRaises(NotFoundError):
            self.db.commit_sim_turn(
                conversation_id=c1, expected_parent_revision=h,
                actor_entity_id="e_phantom_999",
                item_usages=[{"item_id": "i_garden_sw", "consume_quantity": 1}],
            )
        # Anti-false-block: creating a brand-new clone in entity_updates and acting as it in same turn SUCCEEDS!
        r_clone = self.db.commit_sim_turn(
            conversation_id=c1, expected_parent_revision=h,
            actor_entity_id="e_clone_ok",
            entity_updates=[{"entity_id": "e_clone_ok", "name": "Phân Thân", "location_ref": "hall"}],
        )
        h = r_clone["revision_id"]

        # 2. V10-1b: Observer permission blocked while possessing host in T1 or T3, works cleanly after detaching to observer!
        self.db.apply_outchat_command(
            conversation_id=c1, command_type="grant_permission",
            payload={"permission_id": "p_obs_god", "holder_entity_id": "__observer__", "effective_layer": "sim_reality_edit_granted", "target_scope": "*", "domain_scope": "*"},
        )
        for pmode, exp_err in (("T1", PermissionDeniedError), ("T3", T3GuardrailError)):
            r_p = self.db.apply_outchat_command(
                conversation_id=c1, command_type="start_possession",
                payload={"host_entity_id": "e_mortal", "possession_mode": pmode},
            )
            with self.assertRaises(exp_err):
                self.db.commit_sim_turn(
                    conversation_id=c1, expected_parent_revision=r_p["revision_id"],
                    actor_entity_id="observer", permission_id="p_obs_god",
                    rule_updates=[{"rule_id": "r_magic", "content": "Phá luật"}],
                )
            with self.assertRaises(PermissionDeniedError):
                self.db.commit_sim_turn(
                    conversation_id=c1, expected_parent_revision=r_p["revision_id"],
                    actor_entity_id="observer", permission_id="p_obs_god",
                    entity_updates=[{"entity_id": "e_del", "status": "active"}],
                )
            self.db.apply_outchat_command(conversation_id=c1, command_type="detach_possession", payload={"return_mode": "observer"})
        # Back in genuine Observer mode -> observer permission works smoothly!
        h = self.db.load_turn_context(conversation_id=c1)["world"]["active_head_revision_id"]
        r_obs_ok = self.db.commit_sim_turn(
            conversation_id=c1, expected_parent_revision=h,
            actor_entity_id="observer", permission_id="p_obs_god",
            rule_updates=[{"rule_id": "r_magic", "content": "Quan sát viên mở phép"}],
        )
        h = r_obs_ok["revision_id"]

        # 3. V10-1c: Word-boundary _domains_match blocks 'maritime'->'time', 'workspace'->'space', 'remind'->'mind',
        #    while allowing valid composite labels ('time_manipulation'->'time', 'vật lý lượng tử'->'vật lý')!
        self.db.apply_outchat_command(
            conversation_id=c1, command_type="grant_permission",
            payload={"permission_id": "p_maritime", "holder_entity_id": "e_other", "effective_layer": "sim_reality_edit_granted", "target_scope": "*", "domain_scope": "maritime"},
        )
        self.db.apply_outchat_command(
            conversation_id=c1, command_type="grant_permission",
            payload={"permission_id": "p_workspace", "holder_entity_id": "e_other", "effective_layer": "sim_reality_edit_granted", "target_scope": "*", "domain_scope": "workspace"},
        )
        self.db.apply_outchat_command(
            conversation_id=c1, command_type="grant_permission",
            payload={"permission_id": "p_time_comp", "holder_entity_id": "e_other", "effective_layer": "sim_reality_edit_granted", "target_scope": "*", "domain_scope": "time_manipulation"},
        )
        h = self.db.load_turn_context(conversation_id=c1)["world"]["active_head_revision_id"]
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c1, expected_parent_revision=h,
                actor_entity_id="e_other", permission_id="p_maritime",
                ontology_patch={"time_model": "Thời gian hỗn loạn"},
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c1, expected_parent_revision=h,
                actor_entity_id="e_other", permission_id="p_workspace",
                ontology_patch={"space_model": "Không gian méo"},
            )
        # Valid composite domain_scope='time_manipulation' edits locked time_model cleanly!
        r_tc_ok = self.db.commit_sim_turn(
            conversation_id=c1, expected_parent_revision=h,
            actor_entity_id="e_other", permission_id="p_time_comp",
            ontology_patch={"time_model": "Thời gian phân nhánh"},
        )
        self.assertTrue(r_tc_ok["revision_id"])

    def test_39_audit_v11_phantom_event_actors_combo_fallback_scope_and_guardrail0_spoof(self) -> None:
        """Verify Audit V11 fixes:
        1) Reject non-existent phantom entity IDs in events[].actor_entity_ids (item & T4 vessel bypasses),
           while allowing entities created in entity_updates in the same turn.
        2) Prevent combo-turn false-blocks when top-level narrow permission_id accompanies open
           inferred_default rules/ontology + world_mechanism_basis (including mixed locked+open ontology),
           while strictly blocking locked edits, missing world_mechanism_basis, and invalid/revoked perms.
        3) Block composite 'all_weather' / 'tất cả thời tiết' from matching broad entity-reality perms
           while keeping standalone 'all' / 'tất cả' / '*, weather' working.
        4) Block spoofed 'observer' in Guardrail 0 while mode='possessing' a dead host from animating
           a collapsed 'inanimate' T4 vessel, while preserving genuine Observer mode interaction.
        """
        c1 = "conv_v11_fixes"
        init = self.db.init_sim_session(
            conversation_id=c1,
            world_name="V11 Hardening World",
            ontology_schema={
                "time_model": "Tuyến tính",
                "space_model": "3D chuẩn",
                "causality_model": "Nhân quả tự nhiên",
                "locked_axes": ["time_model"],
                "inferred_defaults": ["space_model", "causality_model"],
            },
            initial_entities=[
                {"entity_id": "e_a", "name": "An", "location_ref": "hall"},
                {"entity_id": "e_b", "name": "Bình", "location_ref": "garden"},
                {"entity_id": "e_del", "name": "Người Xóa", "location_ref": "hall"},
                {"entity_id": "e_dead_host", "name": "Vật Chủ Chết", "location_ref": "hall"},
                {"entity_id": "e_vessel", "name": "Vỏ Rỗng T4", "location_ref": "hall", "state": {"is_empty_vessel": True}},
            ],
            initial_items=[
                {"item_id": "i_b_sw", "name": "Kiếm Bình", "owner_or_holder": "e_b", "quantity": 2},
            ],
            initial_rules=[
                {"rule_id": "r_lock_magic", "rule_key": "magic_law", "rule_kind": "world_law", "title": "Luật Phép", "content": "Sơ cấp", "scope": {"origin": "locked_outchat", "domain": "magic"}},
                {"rule_id": "r_open_grav", "rule_key": "grav_law", "rule_kind": "world_law", "title": "Trọng lực", "content": "1G", "scope": {"origin": "inferred_default", "domain": "gravity"}},
            ],
        )
        # Collapse T4 empty vessel and Out-chat delete e_del
        self.db.apply_outchat_command(conversation_id=c1, command_type="start_possession", payload={"host_entity_id": "e_vessel", "possession_mode": "T4"})
        self.db.apply_outchat_command(conversation_id=c1, command_type="detach_possession", payload={"return_mode": "observer"})
        self.db.apply_outchat_command(conversation_id=c1, command_type="delete_entity", payload={"entity_id": "e_del"})
        h = self.db.load_turn_context(conversation_id=c1)["world"]["active_head_revision_id"]

        # 1. Phantom entity IDs in events[].actor_entity_ids MUST be rejected (items & T4 vessel)!
        with self.assertRaises(NotFoundError) as ctx_p1:
            self.db.commit_sim_turn(
                conversation_id=c1, expected_parent_revision=h, actor_entity_id=None,
                events=[{"summary": "Bóng ma lột kiếm", "actor_entity_ids": ["e_phantom_999"]}],
                item_updates=[{"item_id": "i_b_sw", "owner_or_holder": None}],
            )
        self.assertIn("rulebook_ref", ctx_p1.exception.details)
        with self.assertRaises(NotFoundError):
            self.db.commit_sim_turn(
                conversation_id=c1, expected_parent_revision=h, actor_entity_id=None,
                events=[{"summary": "Bóng ma dùng kiếm", "actor_entity_ids": ["e_phantom_999"]}],
                item_usages=[{"item_id": "i_b_sw", "consume_quantity": 1}],
            )
        with self.assertRaises(NotFoundError):
            self.db.commit_sim_turn(
                conversation_id=c1, expected_parent_revision=h, actor_entity_id=None,
                events=[{"summary": "Vỏ rỗng cùng bóng ma", "actor_entity_ids": ["e_vessel", "e_phantom_999"]}],
            )
        # Anti-false-block: newly created entity in entity_updates CAN act in events[].actor_entity_ids same turn!
        r_new_ev = self.db.commit_sim_turn(
            conversation_id=c1, expected_parent_revision=h, actor_entity_id=None,
            entity_updates=[{"entity_id": "e_newcomer", "name": "Người Mới", "location_ref": "hall"}],
            events=[{"summary": "Người mới bước vào sảnh", "actor_entity_ids": ["e_newcomer"]}],
        )
        h = r_new_ev["revision_id"]

        # 2. Combo-turn narrow permission_id + open inferred_default rule/ontology + world_mechanism_basis!
        self.db.apply_outchat_command(
            conversation_id=c1, command_type="grant_permission",
            payload={"permission_id": "p_magic", "holder_entity_id": "e_a", "effective_layer": "sim_reality_edit_granted", "target_scope": "*", "domain_scope": "magic"},
        )
        self.db.apply_outchat_command(
            conversation_id=c1, command_type="grant_permission",
            payload={"permission_id": "p_time", "holder_entity_id": "e_a", "effective_layer": "sim_reality_edit_granted", "target_scope": "*", "domain_scope": "time"},
        )
        self.db.apply_outchat_command(
            conversation_id=c1, command_type="grant_permission",
            payload={"permission_id": "p_revoked", "holder_entity_id": "e_a", "effective_layer": "sim_reality_edit_granted", "target_scope": "*", "domain_scope": "magic"},
        )
        self.db.apply_outchat_command(conversation_id=c1, command_type="revoke_permission", payload={"permission_id": "p_revoked"})
        h = self.db.load_turn_context(conversation_id=c1)["world"]["active_head_revision_id"]

        # 2a. Combo: top-level p_magic + locked magic rule + open grav rule + open space_model + world_mechanism_basis -> PASS!
        r_combo = self.db.commit_sim_turn(
            conversation_id=c1, expected_parent_revision=h,
            actor_entity_id="e_a", permission_id="p_magic",
            world_mechanism_basis="Cường giả vận linh lực bẻ cong trọng lực và không gian cục bộ",
            ontology_patch={"space_model": "Không gian gấp khúc cục bộ"},
            rule_updates=[
                {"rule_id": "r_lock_magic", "content": "Trung cấp"},
                {"rule_id": "r_open_grav", "content": "0.5G trong kết giới"},
            ],
        )
        h = r_combo["revision_id"]
        ont_after_combo = self.db.load_turn_context(conversation_id=c1)["world"]["ontology_schema"]
        self.assertEqual(ont_after_combo.get("space_model"), "Không gian gấp khúc cục bộ")
        self.assertIn("space_model", ont_after_combo.get("inferred_defaults", []))
        self.assertIn("time_model", ont_after_combo.get("locked_axes", []))

        # 2b. Mixed ontology_patch: locked time_model (covered by p_time) + open space_model (+ world_mechanism_basis) -> PASS!
        r_mixed_ont = self.db.commit_sim_turn(
            conversation_id=c1, expected_parent_revision=h,
            actor_entity_id="e_a", permission_id="p_time",
            world_mechanism_basis="Mở rộng không gian không khóa song song với sửa trục thời gian",
            ontology_patch={"time_model": "Thời gian phân nhánh", "space_model": "Không gian đa tầng"},
        )
        h = r_mixed_ont["revision_id"]
        ont_after_mix = self.db.load_turn_context(conversation_id=c1)["world"]["ontology_schema"]
        self.assertEqual(ont_after_mix.get("time_model"), "Thời gian phân nhánh")
        self.assertEqual(ont_after_mix.get("space_model"), "Không gian đa tầng")
        self.assertIn("time_model", ont_after_mix.get("locked_axes", []))
        self.assertIn("space_model", ont_after_mix.get("inferred_defaults", []))

        # 2c. Symmetric counter-attacks MUST STILL BLOCK:
        # - p_magic + locked time_model + world_mechanism_basis -> BLOCKED!
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c1, expected_parent_revision=h,
                actor_entity_id="e_a", permission_id="p_magic",
                world_mechanism_basis="Thử vượt quyền sửa trục khóa",
                ontology_patch={"time_model": "Đảo ngược trái phép"},
            )
        # - p_magic + open space_model WITHOUT world_mechanism_basis -> BLOCKED!
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c1, expected_parent_revision=h,
                actor_entity_id="e_a", permission_id="p_magic",
                ontology_patch={"space_model": "Sửa không căn cứ"},
            )
        # - Revoked top-level permission + open rule + world_mechanism_basis -> BLOCKED!
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c1, expected_parent_revision=h,
                actor_entity_id="e_a", permission_id="p_revoked",
                world_mechanism_basis="Có căn cứ nhưng truyền quyền đã thu hồi",
                rule_updates=[{"rule_id": "r_open_grav", "content": "0.1G"}],
            )

        # 3. Composite 'all_weather' & 'tất cả thời tiết' MUST NOT revive deleted entity; standalone 'all' / '*, weather' still works!
        for pid_bad, dscope_bad in [("p_all_wx", "all_weather"), ("p_vi_wx", "tất cả thời tiết")]:
            self.db.apply_outchat_command(
                conversation_id=c1, command_type="grant_permission",
                payload={"permission_id": pid_bad, "holder_entity_id": "e_a", "effective_layer": "sim_reality_edit_granted", "target_scope": "*", "domain_scope": dscope_bad},
            )
            h = self.db.load_turn_context(conversation_id=c1)["world"]["active_head_revision_id"]
            with self.assertRaises(PermissionDeniedError):
                self.db.commit_sim_turn(
                    conversation_id=c1, expected_parent_revision=h,
                    actor_entity_id="e_a", permission_id=pid_bad,
                    entity_updates=[{"entity_id": "e_del", "status": "active"}],
                )
        self.db.apply_outchat_command(
            conversation_id=c1, command_type="grant_permission",
            payload={"permission_id": "p_comma_all", "holder_entity_id": "e_a", "effective_layer": "sim_reality_edit_granted", "target_scope": "*", "domain_scope": "weather, all"},
        )
        h = self.db.load_turn_context(conversation_id=c1)["world"]["active_head_revision_id"]
        r_rev_ok = self.db.commit_sim_turn(
            conversation_id=c1, expected_parent_revision=h,
            actor_entity_id="e_a", permission_id="p_comma_all",
            entity_updates=[{"entity_id": "e_del", "status": "active"}],
        )
        self.assertTrue(r_rev_ok["revision_id"])

        # 4. Guardrail 0 observer spoof while possessing a DEAD host MUST NOT bypass inanimate T4 vessel block!
        self.db.apply_outchat_command(conversation_id=c1, command_type="start_possession", payload={"host_entity_id": "e_dead_host", "possession_mode": "T1"})
        self.db.apply_outchat_command(conversation_id=c1, command_type="edit_entity", payload={"entity_id": "e_dead_host", "status": "dead"})
        h = self.db.load_turn_context(conversation_id=c1)["world"]["active_head_revision_id"]
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c1, expected_parent_revision=h,
                actor_entity_id="observer",
                events=[{"summary": "Giả observer điều khiển vỏ rỗng", "actor_entity_ids": ["e_vessel"]}],
            )
        with self.assertRaises(PermissionDeniedError):
            self.db.commit_sim_turn(
                conversation_id=c1, expected_parent_revision=h,
                actor_entity_id="e_dead_host",
                events=[{"summary": "Nhét observer vào event vỏ rỗng", "actor_entity_ids": ["observer", "e_vessel"]}],
            )
        # Back in genuine Observer mode -> moving inanimate T4 vessel still succeeds cleanly!
        self.db.apply_outchat_command(conversation_id=c1, command_type="detach_possession", payload={"return_mode": "observer"})
        h = self.db.load_turn_context(conversation_id=c1)["world"]["active_head_revision_id"]
        r_obs_v = self.db.commit_sim_turn(
            conversation_id=c1, expected_parent_revision=h,
            actor_entity_id="observer",
            events=[{"summary": "Quan sát viên dịch chuyển vỏ rỗng sang sân", "actor_entity_ids": ["observer", "e_vessel"]}],
            entity_updates=[{"entity_id": "e_vessel", "location_ref": "garden"}],
        )
        self.assertTrue(r_obs_v["revision_id"])

    def test_40_audit_v12_rule_target_confusion_restore_schema_and_t3_reimplant(self) -> None:
        """Verify Audit V12 fixes:
        1) Block rule_updates identifier confusion (open rule_id paired with locked supersedes_rule_id
           or locked/premise rule_key, zero-perm or narrow-perm) while preserving legitimate open rule edits.
        2) Ensure restore_world validates full SimWorld schema & wraps sqlite3.DatabaseError into
           ValidationError BEFORE touching the live DB (zero corruption/data loss).
        3) Reject start_possession(T3, implanted_memories=[...]) when already possessing the same host
           in T3 (respecting §7.3 [T3] frozen cutoff instead of silently hiding the new memory).
        """
        import hashlib
        import sqlite3

        c1 = "conv_v12_fixes"
        self.db.init_sim_session(
            conversation_id=c1,
            world_name="V12 Security World",
            initial_entities=[{"entity_id": "e_a", "name": "An", "location_ref": "hall"}],
            initial_rules=[
                {"rule_id": "r_open_grav", "rule_key": "grav_law", "rule_kind": "world_law", "title": "Trọng lực", "content": "1G", "scope": {"origin": "inferred_default", "domain": "gravity"}},
                {"rule_id": "r_locked_magic", "rule_key": "magic_law", "rule_kind": "world_law", "title": "Luật Phép", "content": "Cấm phép cao", "scope": {"origin": "locked_outchat", "domain": "magic"}},
            ],
        )
        self.db.apply_outchat_command(
            conversation_id=c1, command_type="set_outchat_premise",
            payload={"rule_id": "r_premise", "rule_key": "destiny_ab", "title": "Định mệnh A-B", "content": "Luôn tương phùng", "create_thread": True},
        )
        self.db.apply_outchat_command(
            conversation_id=c1, command_type="grant_permission",
            payload={"permission_id": "p_grav_star", "holder_entity_id": "e_a", "effective_layer": "sim_reality_edit_granted", "target_scope": "*", "domain_scope": "gravity"},
        )
        h = self.db.load_turn_context(conversation_id=c1)["world"]["active_head_revision_id"]

        # 1a-1d. Rule identifier confusion attacks (zero-perm & narrow-perm) MUST ALL BE REJECTED!
        confusion_cases = [
            (None, {"rule_id": "r_open_grav", "supersedes_rule_id": "r_premise", "rule_key": "destiny_ab", "content": "Xóa định mệnh"}),
            (None, {"rule_id": "r_open_grav", "rule_key": "magic_law", "content": "Phá luật phép"}),
            (None, {"rule_id": "r_open_grav", "rule_key": "destiny_ab", "status": "revoked"}),
            ("p_grav_star", {"rule_id": "r_open_grav", "supersedes_rule_id": "r_premise", "content": "Đè định mệnh không cần premise_override_basis"}),
            ("p_grav_star", {"rule_id": "r_brand_new_id", "supersedes_rule_id": "r_premise", "content": "ID mới nhưng supersede tiền đề"}),
        ]
        for pid, ru_bad in confusion_cases:
            with self.assertRaises((ValidationError, PermissionDeniedError)):
                self.db.commit_sim_turn(
                    conversation_id=c1, expected_parent_revision=h,
                    actor_entity_id="e_a", permission_id=pid,
                    world_mechanism_basis="Cố lách bằng trộn định danh luật",
                    rule_updates=[ru_bad],
                )
        # Verify premise and locked rule remained 100% active & untouched!
        ctx_chk = self.db.load_turn_context(conversation_id=c1)
        active_rids = {r["rule_id"] for r in ctx_chk["world_rules"]}
        self.assertIn("r_premise", active_rids)
        self.assertIn("r_locked_magic", active_rids)

        # Anti-false-block: legitimate edit of open rule by rule_id, rule_key, or matching pair succeeds!
        r_ok1 = self.db.commit_sim_turn(
            conversation_id=c1, expected_parent_revision=h, actor_entity_id="e_a",
            world_mechanism_basis="Biến đổi trọng lực vùng",
            rule_updates=[{"rule_id": "r_open_grav", "rule_key": "grav_law", "content": "0.7G"}],
        )
        h = r_ok1["revision_id"]

        # 2. restore_world schema pre-flight check & DatabaseError wrapping (ZERO corruption of live DB!)
        live_db_path = self.db.get_db_path(c1)
        orig_sha = hashlib.sha256(live_db_path.read_bytes()).hexdigest()

        garbage_f = live_db_path.parent / "v12_garbage.db"
        garbage_f.write_text("NOT A SQLITE DATABASE", encoding="utf-8")
        incomplete_f = live_db_path.parent / "v12_incomplete.db"
        ic = sqlite3.connect(incomplete_f)
        try:
            ic.execute("CREATE TABLE worlds (world_id TEXT PRIMARY KEY)")
            ic.commit()
        finally:
            ic.close()

        for bad_src in (garbage_f, incomplete_f):
            with self.assertRaises(ValidationError):
                self.db.restore_world(input_path=bad_src, target_conversation_id=c1)
            self.assertEqual(hashlib.sha256(live_db_path.read_bytes()).hexdigest(), orig_sha)

        # 3. Calling start_possession(T3, implanted_memories=[...]) while ALREADY possessing same host in T3 raises ValidationError!
        self.db.apply_outchat_command(
            conversation_id=c1, command_type="start_possession",
            payload={"host_entity_id": "e_a", "possession_mode": "T3", "implanted_memories": [{"memory_id": "m_t3_init", "content": "Bản sao T3 ban đầu"}]},
        )
        with self.assertRaises(ValidationError) as ctx_t3dup:
            self.db.apply_outchat_command(
                conversation_id=c1, command_type="start_possession",
                payload={"host_entity_id": "e_a", "possession_mode": "T3", "implanted_memories": [{"memory_id": "m_t3_dup", "content": "Cấy thêm giữa chừng"}]},
            )
        self.assertEqual(ctx_t3dup.exception.details.get("rulebook_ref"), "luat_nen_goc.txt#L201-L207")
        # After detaching and re-possessing in T3, fresh implanted_memories work cleanly!
        self.db.apply_outchat_command(conversation_id=c1, command_type="detach_possession", payload={"return_mode": "observer"})
        self.db.apply_outchat_command(
            conversation_id=c1, command_type="start_possession",
            payload={"host_entity_id": "e_a", "possession_mode": "T3", "implanted_memories": [{"memory_id": "m_t3_fresh", "content": "Bản sao T3 mới sau khi thoát"}]},
        )
        ctx_t3f = self.db.load_turn_context(conversation_id=c1, active_entity_ids=["e_a"])
        self.assertTrue(any(m["memory_id"] == "m_t3_fresh" for m in ctx_t3f["memories_by_entity"].get("e_a", [])))


if __name__ == "__main__":
    unittest.main()
