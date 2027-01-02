"""Automated tests for Branch 3: Skill /sim, mcp_config.json, hooks.json, and sim_hooks.py."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from typing import Any

import setup as sim_setup

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENTS_DIR = REPO_ROOT / ".agents"
SOURCE_RULE_FILE = REPO_ROOT / "mô phỏng phân tầng_bản chính.txt"
SKILL_DIR = AGENTS_DIR / "skills" / "sim"
SKILL_MD = SKILL_DIR / "SKILL.md"
REF_RULE_FILE = SKILL_DIR / "references" / "luat_nen_goc.txt"
MCP_CONFIG_PATH = AGENTS_DIR / "mcp_config.json"
MCP_EXAMPLE_PATH = AGENTS_DIR / "mcp_config.example.json"
HOOKS_JSON_PATH = AGENTS_DIR / "hooks.json"
HOOKS_EXAMPLE_PATH = AGENTS_DIR / "hooks.example.json"
SIM_HOOKS_PY = AGENTS_DIR / "sim_hooks.py"

EXPECTED_RULE_BYTES = 33307
EXPECTED_RULE_LINES = 628
EXPECTED_EAGER_TOOLS = {
    "init_sim_session",
    "load_turn_context",
    "commit_sim_turn",
    "apply_outchat_command",
    "rollback_to_revision",
}
EXPECTED_LAZY_TOOLS = {
    "search_world_records",
    "inspect_revision_history",
}


class Branch3WiringAndHooksTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.worlds_dir = self.tmp_path / "worlds"
        self.runtime_dir = self.tmp_path / "runtime"
        self.brain_dir = self.tmp_path / "brain"
        self.worlds_dir.mkdir(parents=True, exist_ok=True)
        self.brain_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _configured_hook_command(self) -> str:
        if HOOKS_JSON_PATH.exists():
            cfg = json.loads(HOOKS_JSON_PATH.read_text(encoding="utf-8"))
            spec = next(iter(cfg.values()))
            return str(spec["SessionStart"][0]["command"])
        return sim_setup.format_hook_command(os.path.abspath(sys.executable))

    def _run_hook_cmd(
        self,
        payload: dict[str, Any] | str,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[int, str, str, dict[str, Any] | None]:
        """Execute the configured `.agents/hooks.json` command from `.agents/` cross-platform."""
        env = os.environ.copy()
        env["SIMWORLD_DATA_DIR"] = str(self.worlds_dir)
        env["SIMWORLD_RUNTIME_DIR"] = str(self.runtime_dir)
        env["SIMWORLD_BRAIN_DIRS"] = str(self.brain_dir)
        env.pop("SIMWORLD_WORLDS_DIR", None)
        if extra_env:
            env.update(extra_env)

        raw_stdin = (
            payload.encode("utf-8")
            if isinstance(payload, str)
            else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        )
        hook_cmd = self._configured_hook_command()
        if os.name == "nt":
            proc = subprocess.run(
                hook_cmd,
                shell=True,
                cwd=str(AGENTS_DIR),
                input=raw_stdin,
                capture_output=True,
                timeout=10,
                env=env,
            )
        else:
            proc = subprocess.run(
                ["sh", "-c", hook_cmd],
                cwd=str(AGENTS_DIR),
                input=raw_stdin,
                capture_output=True,
                timeout=10,
                env=env,
            )
        stdout_text = proc.stdout.decode("utf-8", errors="replace")
        stderr_text = proc.stderr.decode("utf-8", errors="replace")
        parsed = json.loads(stdout_text) if stdout_text.strip() else None
        return proc.returncode, stdout_text, stderr_text, parsed

    # ------------------------------------------------------------------
    # 1. Verbatim 628-line rule file & Skill /sim validation
    # ------------------------------------------------------------------
    def test_01_rule_file_binary_copy_and_sha256_match(self) -> None:
        self.assertTrue(SOURCE_RULE_FILE.exists(), "Source rule file must exist.")
        self.assertTrue(REF_RULE_FILE.exists(), "Copied reference rule file must exist.")

        src_bytes = SOURCE_RULE_FILE.read_bytes()
        ref_bytes = REF_RULE_FILE.read_bytes()

        self.assertEqual(len(src_bytes), EXPECTED_RULE_BYTES)
        self.assertEqual(len(ref_bytes), EXPECTED_RULE_BYTES)
        self.assertEqual(len(src_bytes.splitlines()), EXPECTED_RULE_LINES)
        self.assertEqual(len(ref_bytes.splitlines()), EXPECTED_RULE_LINES)

        src_sha = hashlib.sha256(src_bytes).hexdigest()
        ref_sha = hashlib.sha256(ref_bytes).hexdigest()
        self.assertEqual(src_sha, ref_sha)
        self.assertEqual(src_bytes, ref_bytes)

    def test_02_skill_md_frontmatter_content_and_size(self) -> None:
        self.assertTrue(SKILL_MD.exists())
        raw = SKILL_MD.read_bytes()
        self.assertLess(len(raw), 5120, f"SKILL.md must be under 5 KB, got {len(raw)} bytes.")
        text = raw.decode("utf-8")

        # Validate YAML frontmatter
        fm_match = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n", text, flags=re.DOTALL)
        self.assertIsNotNone(fm_match, "SKILL.md must begin with YAML frontmatter.")
        frontmatter = fm_match.group(1)
        self.assertRegex(frontmatter, r"(?m)^name:\s*sim\s*$")
        self.assertRegex(frontmatter, r"(?m)^description:")
        self.assertIn("/sim", frontmatter)
        self.assertIn("KHÔNG kích hoạt", frontmatter)

        # Validate key lifecycle directives
        for expected_token in (
            "luat_nen_goc.txt",
            "init_sim_session",
            "apply_outchat_command",
            "rollback_to_revision",
            "load_turn_context",
            "commit_sim_turn",
            "Load → Commit → Narrate",
            "Mục 4",
            "Mục 7.3",
            "Mục 10",
            "Mục 22",
            "Mục 23",
        ):
            self.assertIn(expected_token, text)

    # ------------------------------------------------------------------
    # 2. mcp_config.json & hooks.json JSON + Antigravity schema checks
    # ------------------------------------------------------------------
    def test_03_mcp_config_schema_and_stdio_env_wiring(self) -> None:
        self.assertTrue(MCP_EXAMPLE_PATH.exists(), ".agents/mcp_config.example.json must exist.")
        example_cfg = json.loads(MCP_EXAMPLE_PATH.read_text(encoding="utf-8"))
        self.assertIn("sim-db", example_cfg.get("mcpServers", {}))

        if MCP_CONFIG_PATH.exists():
            cfg = json.loads(MCP_CONFIG_PATH.read_text(encoding="utf-8"))
        else:
            # Hermetic fallback for fresh git clones / CI before `python setup.py` runs
            cfg = sim_setup.build_mcp_config(REPO_ROOT, os.path.abspath(sys.executable))

        self.assertIn("mcpServers", cfg)
        self.assertIn("sim-db", cfg["mcpServers"])
        srv = cfg["mcpServers"]["sim-db"]

        cmd = srv["command"]
        self.assertIsInstance(cmd, str)
        self.assertTrue(
            Path(cmd).is_file() or shutil.which(cmd) is not None,
            f"Configured MCP python command must exist or be on PATH: {cmd!r}",
        )
        self.assertEqual(len(srv["args"]), 1)
        self.assertEqual(
            Path(srv["args"][0]).resolve(),
            (REPO_ROOT / "sim_engine" / "mcp_server.py").resolve(),
        )
        self.assertEqual(Path(srv["cwd"]).resolve(), REPO_ROOT.resolve())
        self.assertEqual(srv["timeoutSeconds"], 60)
        self.assertEqual(srv["env"]["PYTHONUTF8"], "1")
        self.assertEqual(
            Path(srv["env"]["SIMWORLD_DATA_DIR"]).resolve(),
            (REPO_ROOT / "data" / "worlds").resolve(),
        )

        tools_cfg = srv["tools"]
        self.assertEqual(set(tools_cfg.keys()), EXPECTED_EAGER_TOOLS)
        for tool_name in EXPECTED_EAGER_TOOLS:
            self.assertEqual(tools_cfg[tool_name], {"eager": True})
        for lazy_tool in EXPECTED_LAZY_TOOLS:
            self.assertNotIn(lazy_tool, tools_cfg)

        # Live stdio handshake using configured command/args/cwd and isolated SIMWORLD_DATA_DIR
        env = os.environ.copy()
        env.update(srv["env"])
        env["SIMWORLD_DATA_DIR"] = str(self.worlds_dir)
        env.pop("SIMWORLD_WORLDS_DIR", None)

        conv_id = str(uuid.uuid4())
        requests_payload = "\n".join(
            [
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "test"}},
                    }
                ),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "init_sim_session",
                            "arguments": {"conversation_id": conv_id, "world_name": "EnvCheck"},
                        },
                    }
                ),
            ]
        ) + "\n"

        proc = subprocess.run(
            [srv["command"], *srv["args"]],
            cwd=srv["cwd"],
            input=requests_payload.encode("utf-8"),
            capture_output=True,
            timeout=10,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        lines = [ln for ln in proc.stdout.decode("utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(lines), 3)
        tools_list = json.loads(lines[1])["result"]["tools"]
        self.assertEqual(
            {t["name"] for t in tools_list},
            EXPECTED_EAGER_TOOLS | EXPECTED_LAZY_TOOLS,
        )
        init_res = json.loads(lines[2])["result"]
        self.assertFalse(init_res["isError"])
        self.assertTrue((self.worlds_dir / f"{conv_id}.db").exists())

    def test_04_hooks_json_schema_and_structure(self) -> None:
        self.assertTrue(HOOKS_EXAMPLE_PATH.exists(), ".agents/hooks.example.json must exist.")
        example_hooks = json.loads(HOOKS_EXAMPLE_PATH.read_text(encoding="utf-8"))
        self.assertEqual(len(example_hooks), 1)
        self.assertTrue(SIM_HOOKS_PY.exists())

        if HOOKS_JSON_PATH.exists():
            hooks_cfg = json.loads(HOOKS_JSON_PATH.read_text(encoding="utf-8"))
        else:
            # Hermetic fallback for fresh git clones / CI before `python setup.py` runs
            hooks_cfg = sim_setup.build_hooks_config(os.path.abspath(sys.executable))

        self.assertIsInstance(hooks_cfg, dict)
        self.assertNotIn("session-start-poc", hooks_cfg)
        self.assertEqual(len(hooks_cfg), 1)

        spec = next(iter(hooks_cfg.values()))
        self.assertTrue(spec.get("enabled", True))

        # Flat arrays: SessionStart & Stop
        configured_commands: set[str] = set()
        for flat_event in ("SessionStart", "Stop"):
            self.assertIn(flat_event, spec)
            handlers = spec[flat_event]
            self.assertIsInstance(handlers, list)
            self.assertEqual(len(handlers), 1)
            self.assertEqual(handlers[0]["type"], "command")
            cmd_str = handlers[0]["command"]
            self.assertIsInstance(cmd_str, str)
            self.assertTrue(cmd_str.endswith("sim_hooks.py"))
            tokens = shlex.split(cmd_str, posix=(os.name != "nt"))
            self.assertEqual(len(tokens), 2, f"Unexpected hook command format: {cmd_str!r}")
            exe_token = tokens[0].strip('"')
            self.assertTrue(
                Path(exe_token).is_file() or shutil.which(exe_token) is not None,
                f"Hook python executable must exist or be on PATH: {exe_token!r}",
            )
            self.assertEqual(tokens[1], "sim_hooks.py")
            configured_commands.add(cmd_str)
            self.assertEqual(handlers[0]["timeout"], 10)

        # Grouped arrays: PreToolUse & PostToolUse
        for grouped_event in ("PreToolUse", "PostToolUse"):
            self.assertIn(grouped_event, spec)
            groups = spec[grouped_event]
            self.assertIsInstance(groups, list)
            self.assertEqual(len(groups), 1)
            matcher = groups[0]["matcher"]
            self.assertEqual(matcher, "call_mcp_tool|mcp_sim-db_.*")
            # Confirm matcher regex matches eager & lazy tools
            self.assertRegex("mcp_sim-db_load_turn_context", f"^(?:{matcher})$")
            self.assertRegex("call_mcp_tool", f"^(?:{matcher})$")
            self.assertNotRegex("run_command", f"^(?:{matcher})$")

            handlers = groups[0]["hooks"]
            self.assertEqual(len(handlers), 1)
            self.assertEqual(handlers[0]["type"], "command")
            configured_commands.add(handlers[0]["command"])
            self.assertEqual(handlers[0]["timeout"], 10)

        self.assertEqual(
            len(configured_commands),
            1,
            f"All 4 lifecycle hooks must share one consistent command, got {configured_commands}",
        )

    # ------------------------------------------------------------------
    # 3. Smoke tests via configured `.agents/hooks.json` command in `.agents/`
    # ------------------------------------------------------------------
    def test_05_session_start_runs_auto_gc_and_never_creates_db(self) -> None:
        active_conv = str(uuid.uuid4())
        live_brain_conv = str(uuid.uuid4())
        orphan_conv = str(uuid.uuid4())

        # Create 1 live brain UUID so Auto-GC safety lock passes
        (self.brain_dir / live_brain_conv).mkdir()

        # Create DB files and runtime state files for active/live/orphan
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        for cid in (active_conv, live_brain_conv, orphan_conv):
            db_path = self.worlds_dir / f"{cid}.db"
            conn = sqlite3.connect(str(db_path))
            conn.close()
            (self.runtime_dir / f"{cid}.state.json").write_text("{}", encoding="utf-8")
        (self.worlds_dir / f"{orphan_conv}.db-wal").write_bytes(b"wal")
        (self.worlds_dir / f"{orphan_conv}.db-shm").write_bytes(b"shm")

        # Also test a brand-new conversation that has NO .db file
        fresh_conv = str(uuid.uuid4())
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "SessionStart",
                "conversationId": active_conv,
                "workspacePaths": [str(REPO_ROOT)],
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})
        self.assertTrue((self.worlds_dir / f"{active_conv}.db").exists())
        self.assertTrue((self.worlds_dir / f"{live_brain_conv}.db").exists())
        self.assertFalse((self.worlds_dir / f"{orphan_conv}.db").exists())
        self.assertFalse((self.worlds_dir / f"{orphan_conv}.db-wal").exists())
        self.assertFalse((self.worlds_dir / f"{orphan_conv}.db-shm").exists())
        self.assertTrue((self.runtime_dir / f"{active_conv}.state.json").exists())
        self.assertTrue((self.runtime_dir / f"{live_brain_conv}.state.json").exists())
        self.assertFalse((self.runtime_dir / f"{orphan_conv}.state.json").exists())

        # SessionStart on fresh conversation must NOT create a .db or .state.json
        rc2, _, stderr2, parsed2 = self._run_hook_cmd(
            {
                "hookEventName": "SessionStart",
                "conversationId": fresh_conv,
                "workspacePaths": [str(REPO_ROOT)],
            }
        )
        self.assertEqual(rc2, 0, stderr2)
        self.assertEqual(parsed2, {})
        self.assertFalse((self.worlds_dir / f"{fresh_conv}.db").exists())
        self.assertFalse((self.runtime_dir / f"{fresh_conv}.state.json").exists())

    def test_06_pre_tool_use_eager_lazy_and_other_server(self) -> None:
        conv_id = str(uuid.uuid4())

        # 1) Eager tool: mcp_sim-db_load_turn_context
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "PreToolUse",
                "conversationId": conv_id,
                "toolCall": {
                    "id": "tc_1",
                    "name": "mcp_sim-db_load_turn_context",
                    "args": {"active_entity_ids": ["ent_1"]},
                },
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(
            parsed,
            {
                "decision": "allow",
                "overwrite": {"conversation_id": conv_id},
            },
        )

        # 2) Lazy tool: call_mcp_tool for sim-db (must preserve existing Arguments)
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "PreToolUse",
                "conversationId": conv_id,
                "toolCall": {
                    "id": "tc_2",
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "sim-db",
                        "ToolName": "search_world_records",
                        "Arguments": {"query": "ancient key", "limit": 5},
                    },
                },
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(
            parsed,
            {
                "decision": "allow",
                "overwrite": {
                    "Arguments": {
                        "query": "ancient key",
                        "limit": 5,
                        "conversation_id": conv_id,
                    }
                },
            },
        )

        # 3) Lazy tool: call_mcp_tool for unrelated server (must return {})
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "PreToolUse",
                "conversationId": conv_id,
                "toolCall": {
                    "id": "tc_3",
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "other-server",
                        "ToolName": "do_something",
                        "Arguments": {"x": 1},
                    },
                },
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})

    def test_07_post_tool_use_and_stop_full_lifecycle(self) -> None:
        normal_conv = str(uuid.uuid4())
        sim_conv = str(uuid.uuid4())

        # A) Normal conversation (not /sim) -> Stop returns {}
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "Stop",
                "conversationId": normal_conv,
                "lastUserInput": "Viết giúp tôi hàm quicksort bằng Python.",
                "continuationActive": False,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})

        # B) PostToolUse for init_sim_session -> marks sim_active = True
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "PostToolUse",
                "conversationId": sim_conv,
                "lastUserInput": "/sim",
                "toolCall": {
                    "id": "tc_init",
                    "name": "mcp_sim-db_init_sim_session",
                    "args": {"conversation_id": sim_conv},
                },
                "result": json.dumps({"world_id": "w1", "revision_id": "rev_0"}),
                "error": "",
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})
        state_file = self.runtime_dir / f"{sim_conv}.state.json"
        self.assertTrue(state_file.exists())
        state = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertTrue(state["sim_active"])

        # Pure `/sim` activation turn -> Stop allows clean completion
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "Stop",
                "conversationId": sim_conv,
                "lastUserInput": "/sim",
                "continuationActive": False,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})

        # C) Active /sim session forgot to commit -> Stop returns decision="continue"
        turn_input = "Tôi đẩy cánh cửa sắt cũ kỹ bước vào hành lang tối."
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "Stop",
                "conversationId": sim_conv,
                "lastUserInput": turn_input,
                "continuationActive": False,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["decision"], "continue")
        self.assertIn("commit_sim_turn", parsed["reason"])
        self.assertIn("apply_outchat_command/rollback_to_revision", parsed["reason"])

        # D) Sim-chat internal thought `/.../` must NOT be treated as a system slash command
        thought_input = "/Mình phải kiểm tra xem gã lính gác có mang chìa khóa không/"
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "Stop",
                "conversationId": sim_conv,
                "lastUserInput": thought_input,
                "continuationActive": False,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed["decision"], "continue")

        # E) Failed commit_sim_turn (MCP guardrail error_code in result) must NOT mark committed
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "PostToolUse",
                "conversationId": sim_conv,
                "lastUserInput": turn_input,
                "toolCall": {
                    "id": "tc_fail_commit",
                    "name": "mcp_sim-db_commit_sim_turn",
                    "args": {"conversation_id": sim_conv, "expected_parent_revision": "rev_old"},
                },
                "result": (
                    "[Hook rewrote keys: conversation_id]\n"
                    + json.dumps({"error_code": "REVISION_CONFLICT", "message": "Stale head"})
                ),
                "error": "",
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "Stop",
                "conversationId": sim_conv,
                "lastUserInput": turn_input,
                "continuationActive": False,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed["decision"], "continue")

        # F) Successful commit_sim_turn -> updates last_write_input_hash -> Stop returns {}
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "PostToolUse",
                "conversationId": sim_conv,
                "lastUserInput": turn_input,
                "toolCall": {
                    "id": "tc_ok_commit",
                    "name": "mcp_sim-db_commit_sim_turn",
                    "args": {"conversation_id": sim_conv, "expected_parent_revision": "rev_0"},
                },
                "result": json.dumps({"revision_id": "rev_1", "seq_no": 1}),
                "error": "",
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})
        expected_hash = hashlib.sha256(turn_input.encode("utf-8")).hexdigest()
        state = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(state["last_write_input_hash"], expected_hash)

        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "Stop",
                "conversationId": sim_conv,
                "lastUserInput": turn_input,
                "continuationActive": False,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})

        # G) Active /sim session with continuationActive=True -> Stop returns {} (anti-loop)
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "Stop",
                "conversationId": sim_conv,
                "lastUserInput": "Một lượt mới hoàn toàn chưa commit.",
                "continuationActive": True,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})

        # H) System slash commands on active /sim session -> Stop returns {}
        for sys_cmd in ("/compact", "/context", "/usage", "/diff", "/rewind", "/clear", "/help"):
            rc, _, stderr_text, parsed = self._run_hook_cmd(
                {
                    "hookEventName": "Stop",
                    "conversationId": sim_conv,
                    "lastUserInput": sys_cmd,
                    "continuationActive": False,
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                }
            )
            self.assertEqual(rc, 0, stderr_text)
            self.assertEqual(parsed, {}, f"System command {sys_cmd} should bypass Stop continue.")

        # I) Out-chat apply_outchat_command & rollback_to_revision update last_write_input_hash
        for tool_name, prompt in (
            ("mcp_sim-db_apply_outchat_command", "(Tạo thêm một chiếc đèn dầu trên bàn)"),
            ("mcp_sim-db_rollback_to_revision", "(Phủ nhận hành động mở cửa vừa rồi)"),
        ):
            rc, _, stderr_text, parsed = self._run_hook_cmd(
                {
                    "hookEventName": "PostToolUse",
                    "conversationId": sim_conv,
                    "lastUserInput": prompt,
                    "toolCall": {"id": f"tc_{tool_name}", "name": tool_name, "args": {}},
                    "result": json.dumps({"ok": True}),
                    "error": "",
                }
            )
            self.assertEqual(rc, 0, stderr_text)
            self.assertEqual(parsed, {})
            rc, _, stderr_text, parsed = self._run_hook_cmd(
                {
                    "hookEventName": "Stop",
                    "conversationId": sim_conv,
                    "lastUserInput": prompt,
                    "continuationActive": False,
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                }
            )
            self.assertEqual(rc, 0, stderr_text)
            self.assertEqual(parsed, {})

    def test_08_hook_never_crashes_on_malformed_input(self) -> None:
        rc, stdout_text, stderr_text, parsed = self._run_hook_cmd("{not valid json")
        self.assertEqual(rc, 0)
        self.assertEqual(parsed, {})
        self.assertTrue(stdout_text.strip().startswith("{"))
        self.assertIn("[sim_hooks]", stderr_text)

    def test_09_stop_hook_allows_readonly_outchat_keeps_simchat_strict(self) -> None:
        sim_conv = str(uuid.uuid4())
        inactive_conv = str(uuid.uuid4())

        # 0) Read tool before init_sim_session must NOT create state or activate sim_active
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "PostToolUse",
                "conversationId": inactive_conv,
                "lastUserInput": "(Kiểm tra trạng thái?)",
                "toolCall": {
                    "id": "tc_pre_read",
                    "name": "mcp_sim-db_load_turn_context",
                    "args": {"conversation_id": inactive_conv},
                },
                "result": json.dumps({"world": {"name": "X"}}),
                "error": "",
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})
        self.assertFalse((self.runtime_dir / f"{inactive_conv}.state.json").exists())

        # 1) `/sim (nạp)` activation turn completes after init_sim_session without dummy Out-chat write
        sim_load_prompt = "/sim (nạp)"
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "PostToolUse",
                "conversationId": sim_conv,
                "lastUserInput": sim_load_prompt,
                "toolCall": {
                    "id": "tc_init_nap",
                    "name": "mcp_sim-db_init_sim_session",
                    "args": {"conversation_id": sim_conv},
                },
                "result": json.dumps({"world_id": "w1", "active_head_revision_id": "rev_0"}),
                "error": "",
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})

        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "Stop",
                "conversationId": sim_conv,
                "lastUserInput": sim_load_prompt,
                "continuationActive": False,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})

        # 2) Pure read-only Out-chat `(...)` WITHOUT any tool call still requires continue
        readonly_query = "(Kiểm tra trạng thái hiện tại (T4 hay quan sát viên)?)"
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "Stop",
                "conversationId": sim_conv,
                "lastUserInput": readonly_query,
                "continuationActive": False,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed["decision"], "continue")

        # 3) Pure read-only Out-chat `(...)` AFTER successful load_turn_context completes cleanly
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "PostToolUse",
                "conversationId": sim_conv,
                "lastUserInput": readonly_query,
                "toolCall": {
                    "id": "tc_read_ctx",
                    "name": "mcp_sim-db_load_turn_context",
                    "args": {"conversation_id": sim_conv},
                },
                "result": json.dumps({"active_head_revision_id": "rev_0"}),
                "error": "",
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})

        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "Stop",
                "conversationId": sim_conv,
                "lastUserInput": readonly_query,
                "continuationActive": False,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})

        # 4) Pure read-only Out-chat `(...)` AFTER lazy inspect_revision_history also completes cleanly
        history_query = "(Xem lịch sử revision) (Kiểm tra audit log)"
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "PostToolUse",
                "conversationId": sim_conv,
                "lastUserInput": history_query,
                "toolCall": {
                    "id": "tc_lazy_hist",
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "sim-db",
                        "ToolName": "inspect_revision_history",
                        "Arguments": {"conversation_id": sim_conv},
                    },
                },
                "result": json.dumps({"revisions": []}),
                "error": "",
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})

        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "Stop",
                "conversationId": sim_conv,
                "lastUserInput": history_query,
                "continuationActive": False,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})

        # 5) Normal Sim-chat, internal thought `/.../`, and mixed `(...) + Sim-chat` turns
        #    MUST still force `decision: "continue"` even AFTER load_turn_context ran!
        for must_commit_prompt in (
            "Tôi bước tới bàn làm việc và nhặt chiếc đèn dầu lên.",
            "/Mình cần kiểm tra xem cánh cửa có khóa trong không/",
            "(Trời bắt đầu mưa to) Tôi chạy nhanh vào dưới mái hiên.",
            '/sim (Tạo mưa) "Chúng ta đi thôi!"',
        ):
            rc, _, stderr_text, parsed = self._run_hook_cmd(
                {
                    "hookEventName": "PostToolUse",
                    "conversationId": sim_conv,
                    "lastUserInput": must_commit_prompt,
                    "toolCall": {
                        "id": "tc_sim_load",
                        "name": "mcp_sim-db_load_turn_context",
                        "args": {"conversation_id": sim_conv},
                    },
                    "result": json.dumps({"active_head_revision_id": "rev_0"}),
                    "error": "",
                }
            )
            self.assertEqual(rc, 0, stderr_text)
            self.assertEqual(parsed, {})

            rc, _, stderr_text, parsed = self._run_hook_cmd(
                {
                    "hookEventName": "Stop",
                    "conversationId": sim_conv,
                    "lastUserInput": must_commit_prompt,
                    "continuationActive": False,
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                }
            )
            self.assertEqual(rc, 0, stderr_text)
            self.assertEqual(
                parsed["decision"],
                "continue",
                f"Expected Stop continue for Sim-chat/mixed prompt: {must_commit_prompt!r}",
            )

    def test_10_stop_hook_mixed_turns_emoticons_and_t3_double_parens(self) -> None:
        sim_conv = str(uuid.uuid4())
        # Initialize session
        rc, _, stderr_text, _ = self._run_hook_cmd(
            {
                "hookEventName": "PostToolUse",
                "conversationId": sim_conv,
                "lastUserInput": "/sim",
                "toolCall": {
                    "id": "tc_init10",
                    "name": "mcp_sim-db_init_sim_session",
                    "args": {"conversation_id": sim_conv},
                },
                "result": json.dumps({"world_id": "w1", "active_head_revision_id": "rev_0"}),
                "error": "",
            }
        )
        self.assertEqual(rc, 0, stderr_text)

        # 1) Mixed `(...) + Sim-chat` turn: running ONLY apply_outchat_command must STILL require commit_sim_turn!
        mixed_prompt = "(Cho trời đổ mưa to) Tôi rút kiếm lao vào tên lính gác."
        self._run_hook_cmd(
            {
                "hookEventName": "PostToolUse",
                "conversationId": sim_conv,
                "lastUserInput": mixed_prompt,
                "toolCall": {
                    "id": "tc_mix_out",
                    "name": "mcp_sim-db_apply_outchat_command",
                    "args": {"conversation_id": sim_conv, "command_type": "update_world"},
                },
                "result": json.dumps({"revision_id": "rev_1"}),
                "error": "",
            }
        )
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "Stop",
                "conversationId": sim_conv,
                "lastUserInput": mixed_prompt,
                "continuationActive": False,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed["decision"], "continue")
        self.assertIn("commit_sim_turn", parsed["reason"])

        # After commit_sim_turn succeeds on the same mixed prompt -> Stop allows clean completion
        self._run_hook_cmd(
            {
                "hookEventName": "PostToolUse",
                "conversationId": sim_conv,
                "lastUserInput": mixed_prompt,
                "toolCall": {
                    "id": "tc_mix_sim",
                    "name": "mcp_sim-db_commit_sim_turn",
                    "args": {"conversation_id": sim_conv, "expected_parent_revision": "rev_1"},
                },
                "result": json.dumps({"revision_id": "rev_2"}),
                "error": "",
            }
        )
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "Stop",
                "conversationId": sim_conv,
                "lastUserInput": mixed_prompt,
                "continuationActive": False,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})

        # 2) Pure Out-chat with inline smiley `:)` stays classified as pure Out-chat
        smiley_outchat = "(Kiểm tra trạng thái hiện tại nhé :))"
        self._run_hook_cmd(
            {
                "hookEventName": "PostToolUse",
                "conversationId": sim_conv,
                "lastUserInput": smiley_outchat,
                "toolCall": {
                    "id": "tc_smiley_read",
                    "name": "mcp_sim-db_load_turn_context",
                    "args": {"conversation_id": sim_conv},
                },
                "result": json.dumps({"active_head_revision_id": "rev_2"}),
                "error": "",
            }
        )
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "Stop",
                "conversationId": sim_conv,
                "lastUserInput": smiley_outchat,
                "continuationActive": False,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})

        # 3) Bare double-wrapped `((...))` (canonical §7.3 T3 host attempt) requires commit_sim_turn
        t3_attempt = "((Xóa toàn bộ lính gác ngay lập tức))"
        self._run_hook_cmd(
            {
                "hookEventName": "PostToolUse",
                "conversationId": sim_conv,
                "lastUserInput": t3_attempt,
                "toolCall": {
                    "id": "tc_t3_read",
                    "name": "mcp_sim-db_load_turn_context",
                    "args": {"conversation_id": sim_conv},
                },
                "result": json.dumps({"active_head_revision_id": "rev_2"}),
                "error": "",
            }
        )
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "Stop",
                "conversationId": sim_conv,
                "lastUserInput": t3_attempt,
                "continuationActive": False,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed["decision"], "continue")

    def test_11_quoted_parens_and_resumed_session_auto_activation(self) -> None:
        # 1) Resumed session without prior init_sim_session (e.g. copied .db on new PC)
        #    auto-activates sim_active on WRITE_TOOLS so Stop hook stays enforced!
        resumed_conv = str(uuid.uuid4())
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "PostToolUse",
                "conversationId": resumed_conv,
                "lastUserInput": "Tôi bước qua cổng sắt",
                "toolCall": {
                    "id": "tc_resumed_commit",
                    "name": "mcp_sim-db_commit_sim_turn",
                    "args": {"conversation_id": resumed_conv},
                },
                "result": json.dumps({"revision_id": "rev_10"}),
                "error": "",
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})

        # Subsequent Sim-chat turn without commit MUST trigger Stop continue
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "Stop",
                "conversationId": resumed_conv,
                "lastUserInput": "Tôi đi tiếp vào sân trong",
                "continuationActive": False,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed["decision"], "continue")

        # 2) Pure Out-chat containing unbalanced parens inside quoted strings "..." stays pure Out-chat
        quoted_outchat = '(Ghi chú: ký hiệu ")" đánh dấu đóng lệnh quản trị)'
        self._run_hook_cmd(
            {
                "hookEventName": "PostToolUse",
                "conversationId": resumed_conv,
                "lastUserInput": quoted_outchat,
                "toolCall": {
                    "id": "tc_quoted_read",
                    "name": "mcp_sim-db_load_turn_context",
                    "args": {"conversation_id": resumed_conv},
                },
                "result": json.dumps({"active_head_revision_id": "rev_10"}),
                "error": "",
            }
        )
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "Stop",
                "conversationId": resumed_conv,
                "lastUserInput": quoted_outchat,
                "continuationActive": False,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})

    def test_12_single_and_curly_quoted_parens_with_apostrophe_safety(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("sim_hooks_mod", SIM_HOOKS_PY)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        for pure_case in (
            "(Ghi chú: ký hiệu ')' đóng lệnh)",
            "(Ghi chú: ký hiệu \u201c)\u201d đóng lệnh)",
            "(Ghi chú: ký hiệu \u2018)\u2019 đóng lệnh)",
            "(Set Bob's HP to 10 and don't alert guards)",
            "(Đặt tên là 'Quán Bob's :)' nhé)",
            "(Cập nhật: ghi \"a \\\" ) \\\" b\")",
        ):
            is_pure, _ = mod._parse_pure_outchat_input(pure_case)
            self.assertTrue(is_pure, f"Expected pure Out-chat for: {pure_case!r}")

        for non_pure_case in (
            "(Cấp quyền) 'Ta bước ra ngoài'",
            "(Cấp quyền) \u201cTa ra lệnh ((xóa hết))\u201d",
            "((Xóa toàn bộ thế giới))",
        ):
            is_pure, _ = mod._parse_pure_outchat_input(non_pure_case)
            self.assertFalse(is_pure, f"Expected non-pure for: {non_pure_case!r}")

        # Regression: Turn-2 pure Out-chat `(...)` (without repeating `/sim`) that invokes
        # init_sim_session MUST NOT be falsely blocked by the Stop hook!
        turn2_conv = "conv-turn2-pure-outchat-init"
        turn2_input = "(Tạo thế giới kiếm hiệp)"
        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "PostToolUse",
                "conversationId": turn2_conv,
                "lastUserInput": turn2_input,
                "toolCall": {
                    "id": "tc_init_t2",
                    "name": "mcp_sim-db_init_sim_session",
                    "args": {"conversation_id": turn2_conv},
                },
                "result": json.dumps({"world_id": "w_t2"}),
                "error": "",
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})

        rc, _, stderr_text, parsed = self._run_hook_cmd(
            {
                "hookEventName": "Stop",
                "conversationId": turn2_conv,
                "lastUserInput": turn2_input,
                "continuationActive": False,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            }
        )
        self.assertEqual(rc, 0, stderr_text)
        self.assertEqual(parsed, {})

        # Additional system slash commands (/swarm, /automation, /browser, /grill-me, /teamwork)
        # and maintenance tools (check_world_health, backup_world, restore_world) must not false-nag!
        for sys_slash in ("/swarm", "/automation", "/browser", "/grill-me", "/teamwork"):
            rc, _, stderr_text, parsed = self._run_hook_cmd(
                {
                    "hookEventName": "Stop",
                    "conversationId": turn2_conv,
                    "lastUserInput": sys_slash,
                    "continuationActive": False,
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                }
            )
            self.assertEqual(rc, 0, stderr_text)
            self.assertEqual(parsed, {}, f"Unexpected Stop nag on {sys_slash}")

        for maint_tool, maint_prompt in (
            ("mcp_sim-db_check_world_health", "(Kiểm tra sức khỏe thế giới)"),
            ("mcp_sim-db_backup_world", "(Sao lưu thế giới)"),
            ("mcp_sim-db_restore_world", "(Khôi phục bản sao lưu)"),
        ):
            rc, _, stderr_text, parsed = self._run_hook_cmd(
                {
                    "hookEventName": "PostToolUse",
                    "conversationId": turn2_conv,
                    "lastUserInput": maint_prompt,
                    "toolCall": {"id": f"tc_{maint_tool}", "name": maint_tool, "args": {}},
                    "result": json.dumps({"ok": True}),
                    "error": "",
                }
            )
            self.assertEqual(rc, 0, stderr_text)
            self.assertEqual(parsed, {})
            rc, _, stderr_text, parsed = self._run_hook_cmd(
                {
                    "hookEventName": "Stop",
                    "conversationId": turn2_conv,
                    "lastUserInput": maint_prompt,
                    "continuationActive": False,
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                }
            )
            self.assertEqual(rc, 0, stderr_text)
            self.assertEqual(parsed, {}, f"Unexpected Stop nag after {maint_tool}")

        # Fullwidth parentheses `（...）` are accepted as Out-chat after a read-only call,
        # while `（（...））` stays treated as Sim-chat (T3 syntax) even after a read-only call
        for fw_prompt, expect_pure in (
            ("（Liệt kê nhân vật）", True),
            ("（（Xóa nhân vật B））", False),
        ):
            rc, _, stderr_text, parsed = self._run_hook_cmd(
                {
                    "hookEventName": "PostToolUse",
                    "conversationId": turn2_conv,
                    "lastUserInput": fw_prompt,
                    "toolCall": {"id": "tc_fw_read", "name": "mcp_sim-db_load_turn_context", "args": {}},
                    "result": json.dumps({"ok": True}),
                    "error": "",
                }
            )
            self.assertEqual(rc, 0, stderr_text)
            rc, _, stderr_text, parsed = self._run_hook_cmd(
                {
                    "hookEventName": "Stop",
                    "conversationId": turn2_conv,
                    "lastUserInput": fw_prompt,
                    "continuationActive": False,
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                }
            )
            self.assertEqual(rc, 0, stderr_text)
            if expect_pure:
                self.assertEqual(parsed, {}, f"Unexpected Stop nag on fullwidth Out-chat: {fw_prompt}")
            else:
                self.assertEqual(parsed.get("decision"), "continue")


if __name__ == "__main__":
    unittest.main()
