"""Automated tests for Read-only Web Viewer ("Sổ tay Thế giới" / World Atlas)."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from sim_engine.db import VALID_OUTCHAT_COMMANDS, SimEngineDB
from viewer.server import (
    LOCALHOST,
    SimViewerHTTPServer,
    create_server,
    open_readonly_db,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
LAUNCHER_BAT = REPO_ROOT / "Mo_Bang_Theo_Doi.bat"


class ViewerTestSuite(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.worlds_dir = self.tmp_path / "worlds"
        self.db = SimEngineDB(worlds_dir=self.worlds_dir)
        self._servers: list[tuple[SimViewerHTTPServer, threading.Thread]] = []

    def tearDown(self) -> None:
        for srv, thr in reversed(self._servers):
            srv.shutdown()
            srv.server_close()
            thr.join(timeout=3.0)
        self._tmp.cleanup()

    def _start_viewer_server(self, worlds_dir: Path | None = None) -> str:
        target_dir = worlds_dir if worlds_dir is not None else self.worlds_dir
        srv, port = create_server(worlds_dir=target_dir, start_port=0, quiet=True)
        thr = threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thr.start()
        self._servers.append((srv, thr))
        return f"http://{LOCALHOST}:{port}"

    @staticmethod
    def _http_get(url: str) -> tuple[int, dict[str, str], bytes]:
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, dict(exc.headers.items()), exc.read()
            finally:
                exc.close()

    @staticmethod
    def _http_request(url: str, method: str) -> tuple[int, bytes]:
        req = urllib.request.Request(url, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, exc.read()
            finally:
                exc.close()

    def _seed_rich_worlds(self) -> tuple[str, str, dict[str, str]]:
        """Create two simulated worlds covering T3, T4 detach erasure, epistemic states, rollback, paradox, and audit log."""
        # --- World A: T4 detach + rule amendment + permissions/items/rels/threads + Rollback + Paradox ---
        conv_a = f"world-a-{uuid.uuid4().hex[:8]}"
        init_a = self.db.init_sim_session(
            conversation_id=conv_a,
            world_name="Trạm Thời Gian Alpha",
            description="Thế giới mô phỏng phi tuyến kiểm thử đầy đủ T4 & Rollback.",
            ontology_schema={
                "space_model": "non-euclidean",
                "time_model": "branching_time",
                "causality_model": "branching",
            },
            metadata={
                "locations": {
                    "lobby": {"name": "Sảnh Đón Trạm Alpha", "description": "Khu vực trung tâm."},
                    "bridge": {"name": "Cầu Chỉ Huy", "description": "Nơi điều khiển trạm."},
                    "vault": {"name": "Phòng Két Cổ", "description": "Kho lưu giữ vật phẩm quý."},
                }
            },
            initial_rules=[
                {
                    "rule_id": "rule_grav_v1",
                    "rule_key": "law_gravity",
                    "rule_kind": "world_law",
                    "priority_tier": 20,
                    "title": "Luật Trọng Lực",
                    "content": "Vật thể rơi xuống với gia tốc 9.8 m/s^2.",
                }
            ],
            initial_entities=[
                {
                    "entity_id": "ent_linh",
                    "name": "Linh",
                    "entity_kind": "biological",
                    "location_ref": "lobby",
                    "state": {"hp": 100},
                },
                {
                    "entity_id": "ent_minh",
                    "name": "Minh",
                    "entity_kind": "biological",
                    "location_ref": "bridge",
                    "state": {"role": "engineer"},
                },
            ],
            initial_items=[
                {
                    "item_id": "item_key",
                    "name": "Chìa Khóa Bạc",
                    "item_kind": "key",
                    "owner_or_holder": None,
                    "location_ref": "vault",
                    "operational_state": "operational",
                    "quantity": 1,
                }
            ],
            initial_threads=[
                {
                    "thread_id": "thr_orbit",
                    "thread_kind": "entity_plan",
                    "title": "Kiểm tra quỹ đạo trạm",
                    "description": "Minh cần hiệu chỉnh động cơ đẩy.",
                    "related_entity_ids": ["ent_minh"],
                    "priority": 30,
                }
            ],
        )

        # Grant sim_reality_edit_granted to ent_minh
        grant_perm = self.db.apply_outchat_command(
            conversation_id=conv_a,
            command_type="grant_permission",
            payload={
                "permission_id": "perm_grav_edit",
                "holder_entity_id": "ent_minh",
                "target_scope": "rule:law_gravity",
                "domain_scope": "physics",
                "conditions": "trong khoang trung tâm",
                "limits": "1 lần",
                "effective_layer": "sim_reality_edit_granted",
            },
            expected_parent_revision=init_a["active_head_revision_id"],
            summary="Cấp quyền sửa luật trọng lực cho Minh",
        )

        # Pre-T4 active memories (confirmed + inferred + refuted) + relationship + rule amendment v2
        pre_t4_turn = self.db.commit_sim_turn(
            conversation_id=conv_a,
            expected_parent_revision=grant_perm["revision_id"],
            actor_entity_id="ent_minh",
            permission_id="perm_grav_edit",
            summary="Linh nhớ uống trà; Minh sửa luật trọng lực nội bộ",
            rule_updates=[
                {
                    "rule_key": "law_gravity",
                    "rule_kind": "amendment",
                    "title": "Trọng lực giảm một nửa tại khoang trung tâm",
                    "content": "Gia tốc trọng trường giảm còn 4.9 m/s^2 tại cầu chỉ huy.",
                    "scope": {"domain": "physics", "location": "bridge"},
                }
            ],
            relationships=[
                {
                    "relationship_id": "rel_linh_minh",
                    "from_entity_id": "ent_linh",
                    "to_entity_id": "ent_minh",
                    "relation_type": "ally",
                    "strength": 0.85,
                    "details": {"trust": "high"},
                }
            ],
            memories=[
                {
                    "memory_id": "mem_pre_t4_linh",
                    "owner_entity_id": "ent_linh",
                    "record_type": "memory",
                    "epistemic_status": "confirmed",
                    "content": "Linh nhớ mình đang uống trà ở sảnh chính.",
                    "source_basis": "direct_experience",
                    "tags": ["daily"],
                },
                {
                    "memory_id": "mem_inferred_minh",
                    "owner_entity_id": "ent_minh",
                    "record_type": "knowledge",
                    "epistemic_status": "inferred",
                    "content": "Minh suy đoán nguồn điện dự phòng có thể chỉ trụ được thêm 2 giờ.",
                    "source_basis": "inferred",
                    "tags": ["power"],
                },
                {
                    "memory_id": "mem_refuted_minh",
                    "owner_entity_id": "ent_minh",
                    "record_type": "knowledge",
                    "epistemic_status": "refuted",
                    "content": "Giả thuyết cũ cho rằng cánh cửa kho bị kẹt do mất áp suất đã bị bác bỏ.",
                    "source_basis": "inferred",
                    "tags": ["vault"],
                },
            ],
            events=[
                {
                    "event_id": "evt_pre_t4",
                    "summary": "Minh giảm trọng lực tại cầu chỉ huy",
                    "actor_entity_ids": ["ent_minh"],
                    "location_ref": "bridge",
                    "cause_source": "sim_action",
                }
            ],
        )

        # Start T4 possession on Linh -> create memory during T4 -> detach (erases T4 memory, keeps physical item)
        t4_start = self.db.apply_outchat_command(
            conversation_id=conv_a,
            command_type="start_possession",
            payload={"host_entity_id": "ent_linh", "possession_mode": "T4"},
            expected_parent_revision=pre_t4_turn["revision_id"],
            summary="Bắt đầu nhập thân T4 vào Linh",
        )
        t4_turn = self.db.commit_sim_turn(
            conversation_id=conv_a,
            expected_parent_revision=t4_start["revision_id"],
            summary="Linh (T4) mở két lấy Chìa Khóa Bạc",
            entity_updates=[
                {
                    "entity_id": "ent_linh",
                    "location_ref": "vault",
                    "state_patch": {"scar_on_hand": True},
                }
            ],
            item_updates=[
                {
                    "item_id": "item_key",
                    "owner_or_holder": "ent_linh",
                    "location_ref": "vault",
                }
            ],
            memories=[
                {
                    "memory_id": "mem_t4_erased_linh",
                    "owner_entity_id": "ent_linh",
                    "record_type": "memory",
                    "content": "Mật mã mở két sắt là ALPHA-77 trong lúc T4 nhập thân.",
                    "source_basis": "direct_experience",
                    "tags": ["secret", "vault"],
                }
            ],
            events=[
                {
                    "event_id": "evt_t4_vault",
                    "summary": "Linh mở két và cầm Chìa Khóa Bạc",
                    "actor_entity_ids": ["ent_linh"],
                    "location_ref": "vault",
                    "cause_source": "sim_action",
                }
            ],
        )
        t4_detach = self.db.apply_outchat_command(
            conversation_id=conv_a,
            command_type="detach_possession",
            payload={"return_mode": "observer"},
            expected_parent_revision=t4_turn["revision_id"],
            summary="Tách khỏi vật chủ Linh (T4)",
        )
        checkpoint_rev = t4_detach["revision_id"]

        # Create doomed timeline branch that will be pruned by Rollback
        doomed_rev = self.db.commit_sim_turn(
            conversation_id=conv_a,
            expected_parent_revision=checkpoint_rev,
            summary="Nhánh thảm họa lò phản ứng",
            memories=[
                {
                    "memory_id": "mem_pruned_paradox_linh",
                    "owner_entity_id": "ent_linh",
                    "record_type": "memory",
                    "content": "Linh thoáng thấy khối đá đỏ thẫm xuất hiện trước vụ nổ.",
                    "source_basis": "direct_experience",
                    "tags": ["anomaly"],
                },
                {
                    "memory_id": "mem_pruned_plain_minh",
                    "owner_entity_id": "ent_minh",
                    "record_type": "memory",
                    "content": "Minh nghe còi báo động lò phản ứng bị cắt bỏ.",
                    "source_basis": "direct_experience",
                    "tags": ["alarm"],
                },
            ],
            events=[
                {
                    "event_id": "evt_meltdown",
                    "summary": "Lò phản ứng phát nổ trên tầng 4",
                    "actor_entity_ids": ["ent_linh", "ent_minh"],
                    "location_ref": "reactor",
                    "cause_source": "logical_consequence",
                }
            ],
            thread_updates=[
                {
                    "thread_id": "thr_meltdown",
                    "thread_kind": "pending_consequence",
                    "title": "Khoang thoát hiểm mất điện",
                }
            ],
        )

        rb = self.db.rollback_to_revision(
            conversation_id=conv_a,
            target_revision_id=checkpoint_rev,
            reason="Phủ nhận nhánh nổ lò phản ứng, chỉ giữ ký ức nghịch lý cho Linh",
            paradox_grants=["ent_linh"],
        )

        # --- World B: Active T3 possession with frozen meta cutoff + post-cutoff meta memory ---
        conv_b = f"world-b-{uuid.uuid4().hex[:8]}"
        self.db.init_sim_session(
            conversation_id=conv_b,
            world_name="Pháo Đài T3",
            description="Thế giới kiểm thử chế độ nhập thân T3.",
            initial_entities=[
                {
                    "entity_id": "ent_kael",
                    "name": "Kael",
                    "location_ref": "citadel",
                }
            ],
        )
        t3_start = self.db.apply_outchat_command(
            conversation_id=conv_b,
            command_type="start_possession",
            payload={"host_entity_id": "ent_kael", "possession_mode": "T3"},
            summary="Nhập thân T3 vào Kael",
        )
        t3_meta = self.db.apply_outchat_command(
            conversation_id=conv_b,
            command_type="add_memory",
            payload={
                "memory_id": "mem_t3_post_cutoff",
                "owner_entity_id": "ent_kael",
                "record_type": "knowledge",
                "content": "Ghi chú meta Out-chat sau mốc cutoff T3",
                "source_basis": "outchat_meta",
                "tags": ["meta"],
            },
            expected_parent_revision=t3_start["revision_id"],
            summary="Thêm ghi chú meta sau mốc T3",
        )
        self.db.commit_sim_turn(
            conversation_id=conv_b,
            expected_parent_revision=t3_meta["revision_id"],
            actor_entity_id="ent_kael",
            summary="Kael tuần tra hành lang",
            memories=[
                {
                    "memory_id": "mem_t3_sim_kael",
                    "owner_entity_id": "ent_kael",
                    "record_type": "memory",
                    "content": "Kael thấy gió lạnh lùa qua cổng Bắc.",
                    "source_basis": "direct_experience",
                }
            ],
        )

        refs = {
            "checkpoint_rev": checkpoint_rev,
            "doomed_rev": doomed_rev["revision_id"],
            "rollback_audit_id": rb["audit_id"],
            "t3_cutoff_rev": t3_start["revision_id"],
        }
        return conv_a, conv_b, refs

    def _seed_multi_world_session(self) -> tuple[str, str, str]:
        """Seed ONE session .db file containing 2 distinct universes (worlds) for ?world_id testing."""
        conv_multi = f"multi-universe-{uuid.uuid4().hex[:8]}"
        init_u1 = self.db.init_sim_session(
            conversation_id=conv_multi,
            world_name="Vũ trụ Đồng Hồ Cát",
            description="Vũ trụ thứ nhất vận hành theo thời gian tuần hoàn.",
            ontology_schema={"time_model": "cyclic", "space_model": "euclidean"},
            initial_rules=[
                {
                    "rule_id": "rule_u1_sand",
                    "rule_key": "law_hourglass",
                    "rule_kind": "world_law",
                    "title": "Luật Cát Ngược",
                    "content": "Mỗi khi đồng hồ cạn, ngày cũ bắt đầu lại.",
                }
            ],
            initial_entities=[
                {
                    "entity_id": "ent_u1_an",
                    "name": "An",
                    "entity_kind": "biological",
                    "location_ref": "thap_dong_ho",
                    "state": {"role": "người canh giờ"},
                }
            ],
            initial_items=[
                {
                    "item_id": "item_u1_clock",
                    "name": "Đồng Hồ Cát Cổ",
                    "item_kind": "artifact",
                    "owner_or_holder": "ent_u1_an",
                    "location_ref": "thap_dong_ho",
                    "operational_state": "operational",
                    "quantity": 1,
                }
            ],
        )
        world_1_id = init_u1["world_id"]

        # Insert a 2nd universe directly into the same session SQLite DB (strictly conforming to schema)
        world_2_id = f"world_mirror_{uuid.uuid4().hex[:8]}"
        rev_u2 = f"rev_0100_{uuid.uuid4().hex[:8]}"
        ts_u2 = "2026-12-29T01:00:00.000Z"
        db_path = self.db.get_db_path(conv_multi)
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute(
                """
                INSERT INTO worlds (
                    world_id, conversation_id, name, description,
                    ontology_schema_json, active_head_revision_id,
                    active_branch_id, snapshot_interval, metadata_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, NULL, 'main', 5, ?, ?, ?)
                """,
                (
                    world_2_id,
                    f"{conv_multi}::{world_2_id}",
                    "Vũ trụ Gương Vỡ",
                    "Vũ trụ thứ hai với không gian chồng lấn và bản sắc phân mảnh.",
                    json.dumps(
                        {
                            "space_model": "overlapping",
                            "identity_model": "fragmented",
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "locations": {
                                "loc_sanh_guong": {
                                    "name": "Sảnh Gương Vỡ",
                                    "description": "Hàng trăm mặt gương phản chiếu quá khứ khác nhau.",
                                }
                            }
                        },
                        ensure_ascii=False,
                    ),
                    ts_u2,
                    ts_u2,
                ),
            )
            next_seq = int(
                conn.execute("SELECT COALESCE(MAX(seq_no), 0) + 1 FROM revisions").fetchone()[0]
            )
            conn.execute(
                """
                INSERT INTO revisions (
                    revision_id, world_id, seq_no, parent_revision_id,
                    branch_id, status, turn_kind, summary, payload_json, snapshot_json, created_at
                ) VALUES (?, ?, ?, NULL, 'main', 'active', 'outchat', ?, ?, NULL, ?)
                """,
                (
                    rev_u2,
                    world_2_id,
                    next_seq,
                    "Khởi tạo Vũ trụ Gương Vỡ",
                    json.dumps({"command_type": "init_sim_session"}),
                    ts_u2,
                ),
            )
            conn.execute(
                "UPDATE worlds SET active_head_revision_id = ? WHERE world_id = ?",
                (rev_u2, world_2_id),
            )
            conn.execute(
                """
                INSERT INTO entities (
                    entity_id, world_id, name, entity_kind, parent_identity_id,
                    status, location_ref, state_json,
                    created_at_revision, updated_at_revision, created_at, updated_at
                ) VALUES (?, ?, ?, 'consciousness', NULL, 'active', 'loc_sanh_guong', ?, ?, ?, ?, ?)
                """,
                (
                    "ent_u2_binh",
                    world_2_id,
                    "Bình",
                    json.dumps({"role": "kẻ soi gương", "possession_mode": "T3"}, ensure_ascii=False),
                    rev_u2,
                    rev_u2,
                    ts_u2,
                    ts_u2,
                ),
            )
            conn.execute(
                """
                INSERT INTO user_session_state (
                    session_id, world_id, mode, host_entity_id, possession_mode,
                    linked_at_revision, implanted_meta_cutoff_revision, detached_at_revision,
                    session_meta_json, updated_at_revision, updated_at
                ) VALUES (?, ?, 'possessing', 'ent_u2_binh', 'T3', ?, ?, NULL, '{}', ?, ?)
                """,
                (world_2_id, world_2_id, rev_u2, rev_u2, rev_u2, ts_u2),
            )
            conn.execute(
                """
                INSERT INTO world_rules (
                    rule_id, world_id, rule_key, rule_version, priority_tier,
                    rule_kind, title, content, scope_json, status,
                    supersedes_rule_id, granted_by_permission_id,
                    created_at_revision, updated_at_revision, created_at, updated_at
                ) VALUES (?, ?, 'law_reflection', 1, 10, 'outchat_premise', ?, ?, '{}', 'active', NULL, NULL, ?, ?, ?, ?)
                """,
                (
                    "rule_u2_mirror",
                    world_2_id,
                    "Tiền đề Phản Chiếu",
                    "Mọi hình ảnh trong gương đều phản ứng độc lập với bản thể thật.",
                    rev_u2,
                    rev_u2,
                    ts_u2,
                    ts_u2,
                ),
            )
            conn.execute(
                """
                INSERT INTO items_and_resources (
                    item_id, world_id, name, item_kind, owner_or_holder,
                    location_ref, operational_state, quantity,
                    access_conditions, cost_or_depletion, properties_json,
                    created_at_revision, updated_at_revision, created_at, updated_at
                ) VALUES (?, ?, 'Mảnh Gương Bạc', 'artifact', 'ent_u2_binh', 'loc_sanh_guong', 'operational', 1.0, '', '', '{}', ?, ?, ?, ?)
                """,
                ("item_u2_shard", world_2_id, rev_u2, rev_u2, ts_u2, ts_u2),
            )
            conn.execute(
                """
                INSERT INTO memories_and_knowledge (
                    memory_id, world_id, owner_entity_id, record_type, content,
                    epistemic_status, source_basis, tags_json, created_at_revision,
                    visibility_status, paradox_visible_to_json, created_at, updated_at
                ) VALUES (?, ?, 'ent_u2_binh', 'memory', ?, 'confirmed', 'direct_experience', '["mirror"]', ?, 'active', '[]', ?, ?)
                """,
                (
                    "mem_u2_binh",
                    world_2_id,
                    "Bình nhận ra bóng mình trong gương mỉm cười trước một nhịp.",
                    rev_u2,
                    ts_u2,
                    ts_u2,
                ),
            )
            conn.execute(
                """
                INSERT INTO outchat_audit_log (
                    audit_id, world_id, command_type, revision_id, target_revision_id,
                    command_payload_json, result_summary, created_at
                ) VALUES (?, ?, 'init_sim_session', ?, NULL, '{}', 'Khởi tạo Vũ trụ Gương Vỡ', ?)
                """,
                ("aud_u2_init", world_2_id, rev_u2, ts_u2),
            )
            conn.commit()
        finally:
            conn.close()

        return conv_multi, world_1_id, world_2_id

    # ------------------------------------------------------------------
    # Test 1: Empty worlds dir & Vietnamese World Atlas 3-Space UI
    # ------------------------------------------------------------------
    def test_01_empty_worlds_dir_and_vietnamese_ui(self) -> None:
        empty_dir = self.tmp_path / "nonexistent_worlds_dir"
        base_url = self._start_viewer_server(worlds_dir=empty_dir)

        status, headers, body = self._http_get(f"{base_url}/api/worlds")
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers.get("Content-Type", ""))
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(data["count"], 0)
        self.assertEqual(data["worlds"], [])
        self.assertFalse(data["worlds_dir_exists"])
        self.assertTrue(data["read_only"])

        # Index HTML must serve the redesigned 3-space World Atlas Vietnamese UI
        html_status, html_headers, html_bytes = self._http_get(f"{base_url}/")
        self.assertEqual(html_status, 200)
        self.assertIn("text/html", html_headers.get("Content-Type", ""))
        html_text = html_bytes.decode("utf-8")

        for expected in (
            "Sổ tay Thế giới",
            "Phiên chơi",
            "Thế giới / Vũ trụ",
            "Chế độ kỹ thuật",
            "Bức tranh Thế giới",
            "Hồ sơ Thực thể &amp; Vật phẩm",
            "Dòng diễn biến &amp; Hoàn tác",
            "Làm mới",
            "Tự làm mới (3s)",
            "/sim",
            "Đang nhớ",
            "Suy luận / Chưa kiểm chứng",
            "Đã bác bỏ",
            "Đã quên sau T4",
            "Ký ức nghịch lý",
            "Nhật ký lệnh quản trị",
        ):
            self.assertIn(expected, html_text)

        # Static visible HTML shell (outside <script>/<style>) must NOT expose raw programmer jargon
        visible_shell = re.sub(
            r"<(script|style)\b[^>]*>.*?</\1>", "", html_text, flags=re.IGNORECASE | re.DOTALL
        )
        for forbidden in (
            "user_session_state",
            "ONTOLOGY_SCHEMA",
            "pruned_branch",
            "erased_by_T4_detach",
            "possessing",
        ):
            self.assertNotIn(forbidden, visible_shell)

        # Technical mode toggle must default to OFF (no checked attribute in markup)
        tech_toggle_match = re.search(r'<input\s+id="techModeToggle"[^>]*>', html_text)
        self.assertIsNotNone(tech_toggle_match)
        self.assertNotIn("checked", tech_toggle_match.group(0))

        # Every valid Out-chat command (including batch_update) must have a Vietnamese label in AUDIT_CMD_VI
        audit_map_match = re.search(
            r"const\s+AUDIT_CMD_VI\s*=\s*\{(.*?)\};", html_text, flags=re.DOTALL
        )
        self.assertIsNotNone(audit_map_match)
        audit_map_body = audit_map_match.group(1)
        self.assertIn('batch_update: "Cập nhật gộp nhiều mục"', audit_map_body)
        for cmd in sorted(VALID_OUTCHAT_COMMANDS):
            self.assertRegex(
                audit_map_body,
                rf"(?m)\b{re.escape(cmd)}\s*:",
                f"AUDIT_CMD_VI in viewer/index.html is missing Vietnamese label for '{cmd}'.",
            )

    # ------------------------------------------------------------------
    # Test 2: /api/worlds and /api/world/<id> with T3, T4, Epistemic, Rollback, Paradox & Audit
    # ------------------------------------------------------------------
    def test_02_worlds_and_world_detail_api_full_coverage(self) -> None:
        conv_a, conv_b, refs = self._seed_rich_worlds()
        base_url = self._start_viewer_server()

        # 1. GET /api/worlds
        st_list, _, raw_list = self._http_get(f"{base_url}/api/worlds")
        self.assertEqual(st_list, 200)
        worlds_resp = json.loads(raw_list.decode("utf-8"))
        self.assertEqual(worlds_resp["count"], 2)
        by_cid = {w["conversation_id"]: w for w in worlds_resp["worlds"]}
        self.assertIn(conv_a, by_cid)
        self.assertIn(conv_b, by_cid)
        self.assertEqual(by_cid[conv_a]["name"], "Trạm Thời Gian Alpha")
        self.assertEqual(by_cid[conv_a]["world_count"], 1)
        self.assertEqual(len(by_cid[conv_a]["worlds_in_session"]), 1)
        self.assertEqual(by_cid[conv_a]["active_head_revision"], refs["checkpoint_rev"])
        self.assertEqual(by_cid[conv_a]["active_head_revision_id"], refs["checkpoint_rev"])
        self.assertEqual(by_cid[conv_a]["pruned_revision_count"], 1)
        self.assertTrue(by_cid[conv_a]["updated_at"])
        self.assertEqual(by_cid[conv_b]["possession_mode"], "T3")
        self.assertEqual(by_cid[conv_b]["host_entity_name"], "Kael")

        # 2. GET /api/world/<conv_a> (T4 + Epistemic + Rollback + Paradox + Rules + Audit)
        st_a, _, raw_a = self._http_get(f"{base_url}/api/world/{conv_a}")
        self.assertEqual(st_a, 200)
        wa = json.loads(raw_a.decode("utf-8"))

        self.assertTrue(wa["read_only"])
        self.assertEqual(len(wa["worlds_in_session"]), 1)
        self.assertTrue(wa["worlds_in_session"][0]["is_selected"])
        self.assertEqual(wa["world"]["name"], "Trạm Thời Gian Alpha")
        self.assertEqual(wa["world"]["ontology_schema"]["time_model"], "branching_time")
        self.assertEqual(wa["world"]["active_head_revision"], refs["checkpoint_rev"])
        self.assertEqual(wa["location_name_map"]["bridge"], "Cầu Chỉ Huy")
        self.assertIn("rule:law_gravity", wa["rule_title_map"])

        # User session state after T4 detach
        self.assertEqual(wa["user_session_state"]["mode"], "observer")
        self.assertEqual(
            wa["user_session_state"]["detached_at_revision"], refs["checkpoint_rev"]
        )
        self.assertEqual(
            wa["user_session_state"]["session_meta"]["last_t4_erased_memory_count"], 1
        )

        # Rules: v2 active amendment + v1 superseded law, with resolved grantor name
        self.assertEqual(len(wa["active_rules"]), 1)
        self.assertEqual(wa["active_rules"][0]["rule_version"], 2)
        self.assertEqual(wa["active_rules"][0]["rule_kind"], "amendment")
        self.assertEqual(wa["active_rules"][0]["granted_by_permission_id"], "perm_grav_edit")
        self.assertEqual(wa["active_rules"][0]["granted_by_entity_name"], "Minh")
        self.assertEqual(len(wa["world_rules"]), 2)

        # Entities, permissions, items, relationships, active_threads
        self.assertEqual({e["entity_id"] for e in wa["entities"]}, {"ent_linh", "ent_minh"})
        self.assertEqual(wa["permissions"][0]["effective_layer"], "sim_reality_edit_granted")
        self.assertEqual(wa["items_and_resources"][0]["owner_or_holder"], "ent_linh")
        self.assertEqual(wa["relationships"][0]["relation_type"], "ally")
        self.assertEqual([t["thread_id"] for t in wa["active_threads"]], ["thr_orbit"])

        # Memories: verify visibility + epistemic statuses
        mems_by_id = {m["memory_id"]: m for m in wa["memories_and_knowledge"]}
        self.assertEqual(
            set(mems_by_id.keys()),
            {
                "mem_pre_t4_linh",
                "mem_inferred_minh",
                "mem_refuted_minh",
                "mem_t4_erased_linh",
                "mem_pruned_paradox_linh",
                "mem_pruned_plain_minh",
            },
        )
        self.assertEqual(mems_by_id["mem_pre_t4_linh"]["visibility_status"], "active")
        self.assertEqual(mems_by_id["mem_inferred_minh"]["epistemic_status"], "inferred")
        self.assertEqual(mems_by_id["mem_refuted_minh"]["epistemic_status"], "refuted")
        self.assertEqual(mems_by_id["mem_t4_erased_linh"]["visibility_status"], "erased_by_T4_detach")
        self.assertEqual(mems_by_id["mem_pruned_plain_minh"]["visibility_status"], "pruned_by_rollback")
        self.assertFalse(mems_by_id["mem_pruned_plain_minh"]["is_paradox"])
        self.assertEqual(mems_by_id["mem_pruned_paradox_linh"]["visibility_status"], "pruned_by_rollback")
        self.assertTrue(mems_by_id["mem_pruned_paradox_linh"]["is_paradox"])
        self.assertEqual(mems_by_id["mem_pruned_paradox_linh"]["display_status"], "paradox")
        self.assertEqual(
            mems_by_id["mem_pruned_paradox_linh"]["paradox_visible_to"], ["ent_linh"]
        )
        self.assertEqual(wa["memory_summary"]["active"], 3)
        self.assertEqual(wa["memory_summary"]["confirmed"], 1)
        self.assertEqual(wa["memory_summary"]["inferred_or_unverified"], 1)
        self.assertEqual(wa["memory_summary"]["refuted"], 1)
        self.assertEqual(wa["memory_summary"]["erased_by_T4_detach"], 1)
        self.assertEqual(wa["memory_summary"]["pruned_by_rollback"], 2)
        self.assertEqual(wa["memory_summary"]["paradox"], 1)

        # Query-param filtering on /api/world/<id>
        st_f1, _, raw_f1 = self._http_get(
            f"{base_url}/api/world/{conv_a}?owner_entity_id=ent_linh&memory_status=paradox"
        )
        self.assertEqual(st_f1, 200)
        f1 = json.loads(raw_f1.decode("utf-8"))
        self.assertEqual(
            [m["memory_id"] for m in f1["memories_and_knowledge"]],
            ["mem_pruned_paradox_linh"],
        )

        st_f2, _, raw_f2 = self._http_get(
            f"{base_url}/api/world/{conv_a}?memory_status=erased_by_T4_detach"
        )
        self.assertEqual(st_f2, 200)
        f2 = json.loads(raw_f2.decode("utf-8"))
        self.assertEqual(
            [m["memory_id"] for m in f2["memories_and_knowledge"]],
            ["mem_t4_erased_linh"],
        )

        # Revision tree distinguishes active vs pruned_branch and active head
        revs_by_id = {r["revision_id"]: r for r in wa["revisions"]}
        self.assertEqual(revs_by_id[refs["checkpoint_rev"]]["status"], "active")
        self.assertTrue(revs_by_id[refs["checkpoint_rev"]]["is_active_head"])
        self.assertEqual(revs_by_id[refs["doomed_rev"]]["status"], "pruned_branch")
        self.assertFalse(revs_by_id[refs["doomed_rev"]]["is_active_head"])
        self.assertEqual(wa["revision_summary"]["pruned_branch"], 1)

        # Immutable outchat_audit_log preserves rollback and all prior Out-chat commands
        audit_cmds = [a["command_type"] for a in wa["outchat_audit_log"]]
        self.assertIn("init_sim_session", audit_cmds)
        self.assertIn("grant_permission", audit_cmds)
        self.assertIn("start_possession", audit_cmds)
        self.assertIn("detach_possession", audit_cmds)
        self.assertIn("rollback", audit_cmds)
        rb_entries = [a for a in wa["outchat_audit_log"] if a["command_type"] == "rollback"]
        self.assertEqual(rb_entries[-1]["target_revision_id"], refs["checkpoint_rev"])

        # Alerts check (codes preserved + human-friendly Vietnamese prose)
        alert_codes_a = {a["code"] for a in wa["active_rule_alerts"]}
        self.assertIn("T4_DETACH_MEMORY_GAP", alert_codes_a)
        self.assertIn("PARADOX_MEMORY_ACTIVE", alert_codes_a)
        self.assertIn("NONLINEAR_WORLD_ONTOLOGY", alert_codes_a)
        self.assertIn("SIM_REALITY_EDIT_PERMISSION_ACTIVE", alert_codes_a)
        for alert in wa["active_rule_alerts"]:
            self.assertNotIn("erased_by_T4_detach", alert["message"])
            self.assertNotIn("implanted_meta_cutoff_revision", alert["message"])
            self.assertNotIn("sim_reality_edit_granted", alert["message"])

        # 3. GET /api/world/<conv_b> (Active T3 with frozen cutoff & hidden post-cutoff meta memory)
        st_b, _, raw_b = self._http_get(f"{base_url}/api/world/{conv_b}")
        self.assertEqual(st_b, 200)
        wb = json.loads(raw_b.decode("utf-8"))
        self.assertEqual(wb["user_session_state"]["mode"], "possessing")
        self.assertEqual(wb["user_session_state"]["possession_mode"], "T3")
        self.assertEqual(
            wb["user_session_state"]["implanted_meta_cutoff_revision"],
            refs["t3_cutoff_rev"],
        )
        self.assertIn("T3_HOST_ACTIVE", {a["code"] for a in wb["active_rule_alerts"]})
        mems_b = {m["memory_id"]: m for m in wb["memories_and_knowledge"]}
        self.assertTrue(mems_b["mem_t3_post_cutoff"]["t3_hidden_post_cutoff"])
        self.assertFalse(mems_b["mem_t3_sim_kael"]["t3_hidden_post_cutoff"])

    # ------------------------------------------------------------------
    # Test 3: Multiple Worlds / Universes inside ONE Session (?world_id=...)
    # ------------------------------------------------------------------
    def test_03_multi_world_session_with_world_id_query(self) -> None:
        conv_multi, world_1_id, world_2_id = self._seed_multi_world_session()
        db_path = self.db.get_db_path(conv_multi)
        before_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
        before_mtime_ns = db_path.stat().st_mtime_ns

        base_url = self._start_viewer_server()

        # 1. /api/worlds lists 1 session with 2 worlds_in_session
        st_list, _, raw_list = self._http_get(f"{base_url}/api/worlds")
        self.assertEqual(st_list, 200)
        list_data = json.loads(raw_list.decode("utf-8"))
        self.assertEqual(list_data["count"], 1)
        sess_entry = list_data["worlds"][0]
        self.assertEqual(sess_entry["conversation_id"], conv_multi)
        self.assertEqual(sess_entry["world_count"], 2)
        self.assertEqual(
            {w["world_id"] for w in sess_entry["worlds_in_session"]},
            {world_1_id, world_2_id},
        )

        # 2. /api/world/<conv> without ?world_id returns worlds_in_session (2 worlds) and selects latest
        st_def, _, raw_def = self._http_get(f"{base_url}/api/world/{conv_multi}")
        self.assertEqual(st_def, 200)
        w_def = json.loads(raw_def.decode("utf-8"))
        self.assertEqual(len(w_def["worlds_in_session"]), 2)
        selected_flags = [w for w in w_def["worlds_in_session"] if w["is_selected"]]
        self.assertEqual(len(selected_flags), 1)
        self.assertEqual(selected_flags[0]["world_id"], w_def["world"]["world_id"])

        # 3. Query Universe 1 explicitly via ?world_id=<world_1_id>
        st_1, _, raw_1 = self._http_get(
            f"{base_url}/api/world/{conv_multi}?world_id={urllib.parse.quote(world_1_id)}"
        )
        self.assertEqual(st_1, 200)
        w1 = json.loads(raw_1.decode("utf-8"))
        self.assertEqual(w1["world"]["world_id"], world_1_id)
        self.assertEqual(w1["world"]["name"], "Vũ trụ Đồng Hồ Cát")
        self.assertEqual([e["name"] for e in w1["entities"]], ["An"])
        self.assertEqual([r["title"] for r in w1["active_rules"]], ["Luật Cát Ngược"])
        self.assertEqual([i["name"] for i in w1["items_and_resources"]], ["Đồng Hồ Cát Cổ"])
        self.assertEqual(w1["user_session_state"]["mode"], "admin")
        w1_map = {w["world_id"]: w["is_selected"] for w in w1["worlds_in_session"]}
        self.assertTrue(w1_map[world_1_id])
        self.assertFalse(w1_map[world_2_id])

        # 4. Query Universe 2 explicitly via ?world_id=<world_2_id>
        st_2, _, raw_2 = self._http_get(
            f"{base_url}/api/world/{conv_multi}?world_id={urllib.parse.quote(world_2_id)}"
        )
        self.assertEqual(st_2, 200)
        w2 = json.loads(raw_2.decode("utf-8"))
        self.assertEqual(w2["world"]["world_id"], world_2_id)
        self.assertEqual(w2["world"]["name"], "Vũ trụ Gương Vỡ")
        self.assertEqual([e["name"] for e in w2["entities"]], ["Bình"])
        self.assertEqual([r["title"] for r in w2["active_rules"]], ["Tiền đề Phản Chiếu"])
        self.assertEqual([i["name"] for i in w2["items_and_resources"]], ["Mảnh Gương Bạc"])
        self.assertEqual(w2["location_name_map"]["loc_sanh_guong"], "Sảnh Gương Vỡ")
        self.assertEqual(w2["user_session_state"]["mode"], "possessing")
        self.assertEqual(w2["user_session_state"]["possession_mode"], "T3")
        self.assertEqual(w2["user_session_state"]["host_entity_name"], "Bình")
        self.assertEqual(len(w2["memories_and_knowledge"]), 1)
        self.assertEqual(w2["memories_and_knowledge"][0]["owner_entity_name"], "Bình")
        w2_map = {w["world_id"]: w["is_selected"] for w in w2["worlds_in_session"]}
        self.assertFalse(w2_map[world_1_id])
        self.assertTrue(w2_map[world_2_id])

        # 5. Unknown world_id returns 404; invalid world_id returns 400
        st_404, _, body_404 = self._http_get(
            f"{base_url}/api/world/{conv_multi}?world_id=world_unknown_999"
        )
        self.assertEqual(st_404, 404)
        self.assertEqual(json.loads(body_404.decode("utf-8"))["error_code"], "WORLD_ID_NOT_FOUND")

        st_400, _, body_400 = self._http_get(
            f"{base_url}/api/world/{conv_multi}?world_id=..bad"
        )
        self.assertEqual(st_400, 400)
        self.assertEqual(json.loads(body_400.decode("utf-8"))["error_code"], "INVALID_WORLD_ID")

        # 6. Multi-world DB file must remain strictly untouched (read-only)
        after_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
        after_mtime_ns = db_path.stat().st_mtime_ns
        self.assertEqual(before_sha, after_sha)
        self.assertEqual(before_mtime_ns, after_mtime_ns)

    # ------------------------------------------------------------------
    # Test 4: Strict Read-Only Guarantee (Zero DB Modification + No Write-Lock Conflict)
    # ------------------------------------------------------------------
    def test_04_strictly_readonly_never_modifies_db_or_blocks_mcp_writer(self) -> None:
        conv_a, _, _ = self._seed_rich_worlds()
        db_path = self.db.get_db_path(conv_a)

        # Capture exact pre-read digest, size, and mtime of the .db file
        before_bytes = db_path.read_bytes()
        before_sha256 = hashlib.sha256(before_bytes).hexdigest()
        before_mtime_ns = db_path.stat().st_mtime_ns

        base_url = self._start_viewer_server()

        # Perform repeated reads via both endpoints
        for _ in range(3):
            st1, _, _ = self._http_get(f"{base_url}/api/worlds")
            st2, _, _ = self._http_get(f"{base_url}/api/world/{conv_a}")
            self.assertEqual(st1, 200)
            self.assertEqual(st2, 200)

        # Verify .db file is byte-for-byte identical and unmodified
        after_bytes = db_path.read_bytes()
        after_sha256 = hashlib.sha256(after_bytes).hexdigest()
        after_mtime_ns = db_path.stat().st_mtime_ns
        self.assertEqual(before_sha256, after_sha256)
        self.assertEqual(len(before_bytes), len(after_bytes))
        self.assertEqual(before_mtime_ns, after_mtime_ns)

        # Direct open_readonly_db must forbid any SQL write
        with open_readonly_db(db_path, timeout=2.0) as ro_conn:
            with self.assertRaises(sqlite3.OperationalError):
                ro_conn.execute("DELETE FROM worlds")

        # Non-GET/HEAD HTTP methods must be rejected with 405
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            st_m, body_m = self._http_request(f"{base_url}/api/worlds", method)
            self.assertEqual(st_m, 405)
            self.assertEqual(json.loads(body_m.decode("utf-8"))["error_code"], "READ_ONLY_SERVER")

        # Concurrent active WAL write transaction (simulating live MCP server) must not be blocked
        writer = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            writer.execute("PRAGMA journal_mode=WAL;")
            writer.execute("BEGIN IMMEDIATE;")
            writer.execute(
                "UPDATE worlds SET description = 'Concurrent MCP update in progress' WHERE conversation_id = ?",
                (conv_a,),
            )
            # Viewer reads cleanly during active writer transaction without blocking or failing
            st_during, _, body_during = self._http_get(f"{base_url}/api/world/{conv_a}")
            self.assertEqual(st_during, 200)
            during_data = json.loads(body_during.decode("utf-8"))
            self.assertNotEqual(
                during_data["world"]["description"], "Concurrent MCP update in progress"
            )
            writer.execute("COMMIT;")
        finally:
            writer.close()

        # After writer commits, viewer immediately reflects committed update
        st_after, _, body_after = self._http_get(f"{base_url}/api/world/{conv_a}")
        self.assertEqual(st_after, 200)
        after_data = json.loads(body_after.decode("utf-8"))
        self.assertEqual(
            after_data["world"]["description"], "Concurrent MCP update in progress"
        )

    # ------------------------------------------------------------------
    # Test 5: Localhost-only Port Auto-Fallback & Security Validation
    # ------------------------------------------------------------------
    def test_05_port_fallback_and_input_validation(self) -> None:
        srv1, port1 = create_server(worlds_dir=self.worlds_dir, start_port=0, quiet=True)
        thr1 = threading.Thread(
            target=srv1.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thr1.start()
        self._servers.append((srv1, thr1))

        srv2, port2 = create_server(worlds_dir=self.worlds_dir, start_port=port1, quiet=True)
        thr2 = threading.Thread(
            target=srv2.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thr2.start()
        self._servers.append((srv2, thr2))

        self.assertEqual(srv1.server_address[0], LOCALHOST)
        self.assertEqual(srv2.server_address[0], LOCALHOST)
        self.assertGreater(port2, port1)

        base_url = f"http://{LOCALHOST}:{port2}"
        bad_id = urllib.parse.quote("..secret", safe="")
        st_bad, _, _ = self._http_get(f"{base_url}/api/world/{bad_id}")
        self.assertEqual(st_bad, 400)

        st_404, _, body_404 = self._http_get(f"{base_url}/api/world/nonexistent-world-123")
        self.assertEqual(st_404, 404)
        self.assertEqual(json.loads(body_404.decode("utf-8"))["error_code"], "WORLD_NOT_FOUND")

        conv_a, _, _ = self._seed_rich_worlds()
        st_bad_q, _, _ = self._http_get(
            f"{base_url}/api/world/{conv_a}?memory_status=invalid_state"
        )
        self.assertEqual(st_bad_q, 400)

    # ------------------------------------------------------------------
    # Test 6: Windows 11 Quick Launcher Batch File Verification
    # ------------------------------------------------------------------
    def test_06_windows_quick_launcher_batch_file(self) -> None:
        self.assertTrue(LAUNCHER_BAT.exists(), "Mo_Bang_Theo_Doi.bat must exist at workspace root.")
        raw = LAUNCHER_BAT.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "Batch file must not contain UTF-8 BOM.")
        text = raw.decode("utf-8")
        self.assertIn(r"python viewer\server.py", text)
        self.assertIn("http://127.0.0.1:8765", text)
        self.assertIn("--open-browser", text)

    # ------------------------------------------------------------------
    # Test 7: --tailscale-only fails closed when Tailscale is absent
    # ------------------------------------------------------------------
    def test_07_tailscale_only_fails_closed_without_tailscale_interface(self) -> None:
        from unittest import mock
        import io
        from viewer import server as viewer_server

        err_buf = io.StringIO()
        with mock.patch.object(
            viewer_server, "_discover_local_ips", return_value=([], ["192.168.1.25"])
        ), mock.patch.object(viewer_server.sys, "stderr", err_buf):
            rc = viewer_server.main(
                ["--tailscale-only", "--worlds-dir", str(self.worlds_dir)]
            )
        self.assertEqual(rc, 2)
        self.assertIn("Tailscale", err_buf.getvalue())
        self.assertIn("0.0.0.0", err_buf.getvalue())

    # ------------------------------------------------------------------
    # Test 8: Vietnamese linear ontology, observer permissions, T1/T2 alerts, deleted item hiding
    # ------------------------------------------------------------------
    def test_08_vietnamese_linear_ontology_observer_perms_and_t1_t2_alerts(self) -> None:
        conv_id = str(uuid.uuid4())
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="Thế Giới Tuyến Tính Việt",
            ontology_schema={
                "time_model": "tuyến tính",
                "space_model": "3D chuẩn",
                "causality_model": "nhân quả thông thường",
                "identity_model": "đơn nhất",
            },
            initial_entities=[{"entity_id": "ent_linh", "name": "Linh"}],
            initial_items=[
                {"item_id": "item_keep", "name": "Đèn Dầu"},
                {"item_id": "item_drop", "name": "Mảnh Rác"},
            ],
        )
        head = init["active_head_revision_id"]
        r1 = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="grant_permission",
            payload={
                "permission_id": "perm_obs",
                "holder_entity_id": "observer",
                "target_scope": "vision",
                "domain_scope": "sảnh",
                "conditions": "Bán kính 5m",
                "limits": "Chỉ quan sát",
                "effective_layer": "sim_only",
            },
            expected_parent_revision=head,
        )
        head = r1["revision_id"]
        r2 = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="grant_permission",
            payload={
                "permission_id": "perm_real",
                "holder_entity_id": "ent_linh",
                "target_scope": "*",
                "domain_scope": "vật lý",
                "conditions": "Khi cầm trượng",
                "limits": "1 lần/ngày",
                "effective_layer": "sim_reality_edit_granted",
            },
            expected_parent_revision=head,
        )
        head = r2["revision_id"]
        r3 = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="delete_item",
            payload={"item_id": "item_drop"},
            expected_parent_revision=head,
        )
        head = r3["revision_id"]
        self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "ent_linh", "possession_mode": "T2"},
            expected_parent_revision=head,
        )

        base_url = self._start_viewer_server()
        st, _, raw = self._http_get(f"{base_url}/api/world/{conv_id}")
        self.assertEqual(st, 200)
        data = json.loads(raw.decode("utf-8"))

        alert_codes = {a["code"] for a in data["active_rule_alerts"]}
        self.assertNotIn("NONLINEAR_WORLD_ONTOLOGY", alert_codes)
        self.assertIn("T2_OBSERVER_ACTIVE", alert_codes)
        real_alert = next(
            a
            for a in data["active_rule_alerts"]
            if a["code"] == "SIM_REALITY_EDIT_PERMISSION_ACTIVE"
        )
        self.assertEqual(real_alert["refs"]["permissions"][0]["conditions"], "Khi cầm trượng")
        self.assertEqual(real_alert["refs"]["permissions"][0]["limits"], "1 lần/ngày")
        self.assertEqual([i["item_id"] for i in data["items_and_resources"]], ["item_keep"])
        self.assertTrue(
            any(
                p["permission_id"] == "perm_obs"
                and p["holder_entity_name"] == "Quan sát viên"
                for p in data["permissions"]
            )
        )

    def test_09_deleted_entities_reset_floor_observer_and_t2_atlas(self) -> None:
        conv_id = "atlas_clean_chain"
        self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="Old Atlas",
            initial_mode="observer",
            initial_entities=[
                {"entity_id": "e1", "name": "Hồ Điệp"},
                {"entity_id": "e2", "name": "Sương Mù"},
            ],
        )
        # Observer reality-edit permission -> Vietnamese alert must say "Quan sát viên", NEVER "__observer__"
        self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="grant_permission",
            payload={
                "permission_id": "p_obs_edit",
                "holder_entity_id": "observer",
                "target_scope": "*",
                "domain_scope": "thời gian",
                "effective_layer": "sim_reality_edit_granted",
            },
        )
        # T2 hop e1 -> e2 + erased memory
        r_t2 = self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "e1", "possession_mode": "T2"},
        )
        c1 = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=r_t2["revision_id"],
            memories=[
                {"memory_id": "m_keep", "owner_entity_id": "e1", "content": "Ký ức giữ lại", "source_basis": "direct_experience"},
                {"memory_id": "m_wipe", "owner_entity_id": "e1", "content": "Ký ức bị tẩy", "source_basis": "direct_experience"},
            ],
            events=[{"summary": "Biến cố cũ trước khi reset", "actor_entity_ids": ["e1"]}],
        )
        self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="delete_memory",
            payload={"memory_id": "m_wipe"},
        )
        self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "e2", "possession_mode": "T2"},
        )

        base_url = self._start_viewer_server()
        st, _, raw = self._http_get(f"{base_url}/api/world/{conv_id}")
        self.assertEqual(st, 200)
        d1 = json.loads(raw.decode("utf-8"))
        real_alert = next(
            a for a in d1["active_rule_alerts"] if a["code"] == "SIM_REALITY_EDIT_PERMISSION_ACTIVE"
        )
        self.assertIn("Quan sát viên", real_alert["message"])
        self.assertNotIn("__observer__", real_alert["message"])
        mem_ids_d1 = [m["memory_id"] for m in d1["memories_and_knowledge"]]
        self.assertIn("m_keep", mem_ids_d1)
        self.assertNotIn("m_wipe", mem_ids_d1)
        self.assertTrue(
            any(
                m["owner_entity_id"] == "e1" and m["source_basis"] == "t2_detach_awareness"
                for m in d1["memories_and_knowledge"]
            )
        )
        self.assertEqual(
            [m["memory_id"] for m in d1["user_session_state"]["session_meta"]["t2_observer_memories"]],
            ["m_keep"],
        )

        # Reset world -> active entities, events, memories, and ghost alerts must ALL be clean!
        self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="reset_world",
            payload={"confirm": True, "world_name": "Fresh Atlas"},
        )
        st2, _, raw2 = self._http_get(f"{base_url}/api/world/{conv_id}")
        self.assertEqual(st2, 200)
        d2 = json.loads(raw2.decode("utf-8"))
        self.assertEqual(d2["entities"], [])
        self.assertEqual(len(d2["deleted_entities"]), 2)
        self.assertEqual(d2["recent_events"], [])
        self.assertEqual(d2["memories_and_knowledge"], [])
        self.assertEqual(d2["active_rule_alerts"], [])
        self.assertNotIn("_reset_floor_seq", d2["world"]["metadata"])

        # Verify UI template includes Observer permissions, T2 cross-host memories & Ontology authority badges
        _, _, html_bytes = self._http_get(f"{base_url}/")
        html_text = html_bytes.decode("utf-8")
        self.assertIn("Quyền hạn của Quan sát viên", html_text)
        self.assertIn("Ký ức xuyên vật chủ T2", html_text)
        self.assertIn("Khóa Quản trị", html_text)
        self.assertIn("Mặc định suy luận", html_text)

        # Verify ontology_axis_authority cleanly exposes locked_outchat vs inferred_default without false nonlinear alert
        self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="set_world_ontology",
            payload={
                "ontology_schema": {
                    "time_model": "tuyến tính",
                    "space_model": "3D chuẩn",
                    "locked_axes": ["time_model"],
                    "inferred_defaults": ["space_model"],
                },
                "replace_ontology": True,
            },
        )
        st3, _, raw3 = self._http_get(f"{base_url}/api/world/{conv_id}")
        self.assertEqual(st3, 200)
        d3 = json.loads(raw3.decode("utf-8"))
        self.assertEqual(d3["world"]["ontology_axis_authority"]["time_model"], "locked_outchat")
        self.assertEqual(d3["world"]["ontology_axis_authority"]["space_model"], "inferred_default")
        self.assertNotIn("NONLINEAR_WORLD_ONTOLOGY", {a["code"] for a in d3["active_rule_alerts"]})

    def test_10_reset_world_revisions_canonical_ontology_and_vi_labels(self) -> None:
        conv_id = "atlas_reset_revisions_clean"
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="Old Timeline World",
            initial_entities=[{"entity_id": "e1", "name": "Hiệp Sĩ"}],
        )
        self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=init["active_head_revision_id"],
            actor_entity_id="e1",
            summary="Trận chiến cũ",
            events=[{"summary": "Đánh rồng ở thế giới cũ", "actor_entity_ids": ["e1"]}],
        )
        self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="reset_world",
            payload={"confirm": True, "world_name": "New Clean World"},
        )

        base_url = self._start_viewer_server()
        st, _, raw = self._http_get(f"{base_url}/api/world/{conv_id}")
        self.assertEqual(st, 200)
        d = json.loads(raw.decode("utf-8"))
        # Pre-reset revisions and events must NOT leak into revisions list, detail counts, OR /api/worlds summary!
        self.assertEqual(len(d["revisions"]), 1)
        self.assertEqual(d["summary_counts"]["revisions_active"], 1)
        self.assertEqual(sum(len(rv.get("events", [])) for rv in d["revisions"]), 0)

        st_w, _, raw_w = self._http_get(f"{base_url}/api/worlds")
        self.assertEqual(st_w, 200)
        w_list = json.loads(raw_w.decode("utf-8"))["worlds"]
        w_entry = next(w for w in w_list if w["conversation_id"] == conv_id)
        self.assertEqual(w_entry["revision_count"], 1)
        self.assertEqual(w_entry["pruned_revision_count"], 0)

        # Notes mentioning 'vòng lặp'/'phi tuyến' AND descriptive real-world Vietnamese ontology with nonlinear=False
        # must NOT trigger false NONLINEAR_WORLD_ONTOLOGY alert, while actual non-standard keywords DO trigger!
        self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="set_world_ontology",
            payload={
                "ontology_schema": {
                    "space_model": "3 chiều liên tục theo vật lý hiện đại",
                    "time_model": "Tuyến tính một chiều",
                    "causality_model": "Tuyến tính thực tế",
                    "identity_model": "Cá thể sinh học/vật lý riêng biệt, ý thức gắn liền với não bộ",
                    "nonlinear": False,
                    "notes": "Thế giới cổ điển, không có vòng lặp hay phi tuyến",
                },
                "replace_ontology": True,
            },
        )
        st_lin, _, raw_lin = self._http_get(f"{base_url}/api/world/{conv_id}")
        self.assertEqual(st_lin, 200)
        d_lin = json.loads(raw_lin.decode("utf-8"))
        self.assertNotIn("NONLINEAR_WORLD_ONTOLOGY", {a["code"] for a in d_lin["active_rule_alerts"]})

        # Negated nonlinear terms inside axis prose itself must NOT trigger false alert in Atlas,
        # while inherently negative terms ("Không có thời gian") MUST still trigger!
        self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="set_world_ontology",
            payload={
                "ontology_schema": {
                    "time_model": "Tuyến tính một chiều, không có vòng lặp hay đảo ngược",
                    "space_model": "3 chiều chuẩn (không phải là không gian phi Euclid)",
                    "causality_model": "Nhân quả thông thường, không đảo ngược",
                    "nonlinear": False,
                },
                "replace_ontology": True,
            },
        )
        st_neg, _, raw_neg = self._http_get(f"{base_url}/api/world/{conv_id}")
        self.assertEqual(st_neg, 200)
        d_neg = json.loads(raw_neg.decode("utf-8"))
        self.assertNotIn("NONLINEAR_WORLD_ONTOLOGY", {a["code"] for a in d_neg["active_rule_alerts"]})

        self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="set_world_ontology",
            payload={
                "ontology_schema": {"causality_model": "Không còn nhân quả thông thường"},
                "replace_ontology": True,
            },
        )
        st_nocaus, _, raw_nocaus = self._http_get(f"{base_url}/api/world/{conv_id}")
        self.assertEqual(st_nocaus, 200)
        d_nocaus = json.loads(raw_nocaus.decode("utf-8"))
        self.assertIn("NONLINEAR_WORLD_ONTOLOGY", {a["code"] for a in d_nocaus["active_rule_alerts"]})

        self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="set_world_ontology",
            payload={
                "ontology_schema": {"time_model": "Không có thời gian"},
                "replace_ontology": True,
            },
        )
        st_notime, _, raw_notime = self._http_get(f"{base_url}/api/world/{conv_id}")
        self.assertEqual(st_notime, 200)
        d_notime = json.loads(raw_notime.decode("utf-8"))
        self.assertIn("NONLINEAR_WORLD_ONTOLOGY", {a["code"] for a in d_notime["active_rule_alerts"]})

        self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="set_world_ontology",
            payload={
                "ontology_schema": {"custom_axis": "vòng lặp thời gian vô hạn"},
                "replace_ontology": True,
            },
        )
        st_nl, _, raw_nl = self._http_get(f"{base_url}/api/world/{conv_id}")
        self.assertEqual(st_nl, 200)
        d_nl = json.loads(raw_nl.decode("utf-8"))
        self.assertIn("NONLINEAR_WORLD_ONTOLOGY", {a["code"] for a in d_nl["active_rule_alerts"]})

        # Legacy DB storing nested dict-shaped inferred_defaults/locked_axes (e.g. Backrooms) MUST still render
        # all hoisted axes, correct inferred_default vs locked_outchat authority, and nonlinear alert in Atlas!
        db_file = self.worlds_dir / f"{conv_id}.db"
        conn_raw = sqlite3.connect(str(db_file))
        try:
            conn_raw.execute(
                "UPDATE worlds SET ontology_schema_json = ? WHERE conversation_id = ?",
                (
                    json.dumps(
                        {
                            "inferred_defaults": {
                                "space": "Phi Euclid cục bộ (mê cung vàng)",
                                "time_model": "Tuyến tính cá nhân, không có ngày đêm",
                            },
                            "locked_axes": {"identity_model": "Một bản ngã ổn định"},
                        },
                        ensure_ascii=False,
                    ),
                    conv_id,
                ),
            )
            conn_raw.commit()
        finally:
            conn_raw.close()
        st_hoist, _, raw_hoist = self._http_get(f"{base_url}/api/world/{conv_id}")
        self.assertEqual(st_hoist, 200)
        d_hoist = json.loads(raw_hoist.decode("utf-8"))
        self.assertEqual(
            d_hoist["world"]["ontology_schema"]["space_model"],
            "Phi Euclid cục bộ (mê cung vàng)",
        )
        self.assertEqual(
            d_hoist["world"]["ontology_schema"]["identity_model"],
            "Một bản ngã ổn định",
        )
        self.assertEqual(d_hoist["world"]["ontology_axis_authority"]["space_model"], "inferred_default")
        self.assertEqual(d_hoist["world"]["ontology_axis_authority"]["identity_model"], "locked_outchat")
        self.assertIn("NONLINEAR_WORLD_ONTOLOGY", {a["code"] for a in d_hoist["active_rule_alerts"]})

        # Verify Vietnamese UI labels & canonical pickFirst ordering
        _, _, html_bytes = self._http_get(f"{base_url}/")
        html_text = html_bytes.decode("utf-8")
        self.assertIn("Vô tri / Bất động", html_text)
        self.assertIn("Nguồn thiết lập", html_text)
        self.assertIn("Cơ sở ghi đè tiền đề", html_text)
        self.assertIn("Cơ chế thế giới", html_text)
        self.assertIn("_linked_thread_id", html_text)
        self.assertIn('pickFirst(["time_model", "time"', html_text)
        self.assertIn("Quản trị (...) song hành", html_text)
        self.assertIn("Chưa vào thế giới", html_text)
        self.assertIn('set_session_state: "Đổi góc nhìn trong thế giới"', html_text)

    def test_11_viewer_holder_location_and_event_visibility_fields(self) -> None:
        conv_id = "atlas_wave1_holder_loc_and_vis"
        init = self.db.init_sim_session(
            conversation_id=conv_id,
            world_name="Atlas Wave 1",
            initial_entities=[
                {"entity_id": "e_linh", "name": "Linh", "location_ref": "vault"},
                {"entity_id": "e_lan", "name": "Lan", "location_ref": "vault"},
            ],
            initial_items=[
                {
                    "item_id": "i_sword",
                    "name": "Bảo Kiếm",
                    "owner_or_holder": "e_linh",
                    "location_ref": "vault",
                }
            ],
        )
        # Moving Linh normalizes carried i_sword location_ref="" (follows holder)
        c1 = self.db.commit_sim_turn(
            conversation_id=conv_id,
            expected_parent_revision=init["active_head_revision_id"],
            actor_entity_id="e_linh",
            entity_updates=[{"entity_id": "e_linh", "location_ref": "tower"}],
            events=[
                {
                    "event_id": "ev_secret_atlas",
                    "summary": "Linh bàn chuyện riêng với Lan",
                    "location_ref": "vault",
                    "actor_entity_ids": ["e_linh"],
                    "visibility_scope": "witnesses_only",
                    "witness_entity_ids": ["e_lan"],
                }
            ],
        )
        self.assertTrue(c1["revision_id"])

        # Seed 45 active memories on e_linh (1 core + 44 regular) to verify read-only auto-window badges (40 in / 5 out)
        mem_batch = [
            {
                "memory_id": "m_win_core_00",
                "owner_entity_id": "e_linh",
                "content": "Lời thề cốt lõi đầu đời của Linh",
                "source_basis": "outchat_established",
                "tags": ["core"],
            }
        ]
        for idx in range(1, 45):
            mem_batch.append(
                {
                    "memory_id": f"m_win_reg_{idx:02d}",
                    "owner_entity_id": "e_linh",
                    "content": f"Ký ức thường số {idx}",
                    "epistemic_status": "unverified",
                    "source_basis": "rumor",
                }
            )
        self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="batch_update",
            payload={
                "memories": mem_batch,
                "thread_updates": [
                    {
                        "thread_id": "th_due_atlas",
                        "thread_kind": "pending_consequence",
                        "title": "Hẹn gặp lúc nửa đêm",
                        "due_trigger": "Đêm nay lúc 0h",
                    }
                ],
            },
        )

        base_url = self._start_viewer_server()
        st, _, raw = self._http_get(f"{base_url}/api/world/{conv_id}")
        self.assertEqual(st, 200)
        data = json.loads(raw.decode("utf-8"))

        sword = next(i for i in data["items_and_resources"] if i["item_id"] == "i_sword")
        self.assertEqual(sword["location_ref"], "")
        self.assertEqual(sword["holder_location_ref"], "tower")

        ev = next(e for e in data["recent_events"] if e["event_id"] == "ev_secret_atlas")
        self.assertEqual(ev["visibility_scope"], "witnesses_only")
        self.assertEqual(set(ev["witness_entity_ids"]), {"e_linh", "e_lan"})
        self.assertEqual(set(ev["witness_entity_names"]), {"Linh", "Lan"})
        self.assertNotIn("_visibility_scope", ev["details"])

        # Auto-context window metadata in Atlas (40 in auto window, 5 outside -> FTS5)
        self.assertEqual(data["memory_summary"]["auto_window_limit"], 40)
        self.assertEqual(data["memory_summary"]["in_auto_window"], 40)
        self.assertEqual(data["memory_summary"]["outside_auto_window"], 5)
        mem_map = {m["memory_id"]: m for m in data["memories_and_knowledge"]}
        self.assertTrue(mem_map["m_win_core_00"]["in_auto_context_window"])
        self.assertTrue(mem_map["m_win_reg_44"]["in_auto_context_window"])
        self.assertEqual(
            sum(1 for m in data["memories_and_knowledge"] if m["in_auto_context_window"]),
            40,
        )
        self.assertEqual(
            sum(1 for m in data["memories_and_knowledge"] if not m["in_auto_context_window"]),
            5,
        )

        _, _, html_bytes = self._http_get(f"{base_url}/")
        html_text = html_bytes.decode("utf-8")
        self.assertIn("Theo người giữ", html_text)
        self.assertIn("Chỉ nhân chứng", html_text)
        self.assertIn("Nhân chứng:", html_text)
        self.assertIn("mạch sắp đến hạn", html_text)
        self.assertIn("Ngoài cửa sổ (FTS5)", html_text)
        self.assertIn("Đang nạp tự động", html_text)

        # Active T1 meta lock parity: Viewer MUST exclude meta memories of active T1 host from auto-window!
        self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="add_memory",
            payload={
                "memory_id": "m_t1_meta_locked",
                "owner_entity_id": "e_linh",
                "content": "Bí mật Out-chat bị khóa trong T1",
                "source_basis": "outchat_meta",
                "tags": ["meta"],
            },
        )
        self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="start_possession",
            payload={"host_entity_id": "e_linh", "possession_mode": "T1"},
        )
        st_t1, _, raw_t1 = self._http_get(f"{base_url}/api/world/{conv_id}")
        self.assertEqual(st_t1, 200)
        d_t1 = json.loads(raw_t1.decode("utf-8"))
        ctx_t1 = self.db.load_turn_context(
            conversation_id=conv_id, active_entity_ids=["e_linh"], memories_per_entity_limit=40
        )
        eng_t1_ids = {m["memory_id"] for m in ctx_t1["memories_by_entity"]["e_linh"]}
        atlas_t1_ids = {
            m["memory_id"]
            for m in d_t1["memories_and_knowledge"]
            if m["owner_entity_id"] == "e_linh" and m.get("in_auto_context_window")
        }
        self.assertEqual(eng_t1_ids, atlas_t1_ids)
        self.assertNotIn("m_t1_meta_locked", atlas_t1_ids)

        # NFD-decomposed Vietnamese linear ontology MUST NOT false-trigger NONLINEAR_WORLD_ONTOLOGY in Viewer!
        import unicodedata

        self.db.apply_outchat_command(
            conversation_id=conv_id,
            command_type="set_world_ontology",
            payload={
                "ontology_schema": {
                    "time_model": unicodedata.normalize("NFD", "Tuyến tính một chiều"),
                    "space_model": unicodedata.normalize("NFD", "3 chiều chuẩn"),
                    "causality_model": unicodedata.normalize("NFD", "Nhân quả thông thường"),
                },
                "replace_ontology": True,
            },
        )
        st_nfd, _, raw_nfd = self._http_get(f"{base_url}/api/world/{conv_id}")
        self.assertEqual(st_nfd, 200)
        d_nfd = json.loads(raw_nfd.decode("utf-8"))
        self.assertNotIn("NONLINEAR_WORLD_ONTOLOGY", {a["code"] for a in d_nfd["active_rule_alerts"]})


if __name__ == "__main__":
    unittest.main()
