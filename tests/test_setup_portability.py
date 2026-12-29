"""Portability & setup verification tests for SimWorld Git repository."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import setup as sim_setup
from sim_engine.gc import DEFAULT_BRAIN_DIRS, _default_brain_dirs

REPO_ROOT = Path(__file__).resolve().parent.parent
_FORBIDDEN_MACHINE_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\+Users\\+|/Users/(?!alice/)[^/\s\"']+/)",
    re.IGNORECASE,
)


class SetupAndPortabilityTestSuite(unittest.TestCase):
    def test_01_setup_configure_workspace_in_isolated_clone_with_spaces(self) -> None:
        with tempfile.TemporaryDirectory(prefix="SimWorld Clone ") as tmp:
            clone_root = Path(tmp) / "My SimWorld"
            (clone_root / "sim_engine").mkdir(parents=True)
            (clone_root / ".agents").mkdir(parents=True)
            shutil.copy2(
                REPO_ROOT / "sim_engine" / "mcp_server.py",
                clone_root / "sim_engine" / "mcp_server.py",
            )
            shutil.copy2(
                REPO_ROOT / ".agents" / "sim_hooks.py",
                clone_root / ".agents" / "sim_hooks.py",
            )

            info = sim_setup.configure_workspace(clone_root, sys.executable)

            self.assertTrue((clone_root / "data" / "worlds").is_dir())
            self.assertTrue((clone_root / "data" / "runtime").is_dir())

            mcp_cfg = json.loads(
                (clone_root / ".agents" / "mcp_config.json").read_text(encoding="utf-8")
            )
            srv = mcp_cfg["mcpServers"]["sim-db"]
            self.assertEqual(srv["command"], os.path.abspath(sys.executable))
            self.assertEqual(
                Path(srv["args"][0]).resolve(),
                (clone_root / "sim_engine" / "mcp_server.py").resolve(),
            )
            self.assertEqual(Path(srv["cwd"]).resolve(), clone_root.resolve())
            self.assertEqual(
                Path(srv["env"]["SIMWORLD_DATA_DIR"]).resolve(),
                (clone_root / "data" / "worlds").resolve(),
            )

            hooks_cfg = json.loads(
                (clone_root / ".agents" / "hooks.json").read_text(encoding="utf-8")
            )
            hook_cmd = hooks_cfg["simworld-lifecycle"]["SessionStart"][0]["command"]
            self.assertEqual(hook_cmd, info["hook_command"])
            self.assertTrue(hook_cmd.endswith("sim_hooks.py"))

            # Verify POSIX hook formatting quotes paths with spaces cleanly
            posix_cmd = sim_setup.format_hook_command(
                "/Users/alice/My Venv/bin/python3", platform_os_name="posix"
            )
            self.assertEqual(posix_cmd, "'/Users/alice/My Venv/bin/python3' sim_hooks.py")

            # Verify generated hook command actually runs inside the cloned `.agents/`
            if os.name == "nt":
                proc = subprocess.run(
                    hook_cmd,
                    shell=True,
                    cwd=str(clone_root / ".agents"),
                    input=b"{}",
                    capture_output=True,
                    timeout=10,
                )
            else:
                proc = subprocess.run(
                    ["sh", "-c", hook_cmd],
                    cwd=str(clone_root / ".agents"),
                    input=b"{}",
                    capture_output=True,
                    timeout=10,
                )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
            self.assertEqual(json.loads(proc.stdout.decode("utf-8")), {})

    def test_02_gc_default_brain_dirs_use_path_home_cross_platform(self) -> None:
        home = Path.home()
        expected = (
            home / ".gemini" / "antigravity" / "brain",
            home / ".gemini" / "antigravity-cli" / "brain",
            home / ".gemini" / "antigravity-ide" / "brain",
        )
        self.assertEqual(_default_brain_dirs(), expected)
        self.assertEqual(DEFAULT_BRAIN_DIRS, expected)

    def test_03_gitignore_gitkeep_and_templates_present(self) -> None:
        gitignore_path = REPO_ROOT / ".gitignore"
        self.assertTrue(gitignore_path.is_file(), ".gitignore must exist.")
        gitignore = gitignore_path.read_text(encoding="utf-8")
        for required_pattern in (
            "data/worlds/*.db",
            "data/worlds/*.db-wal",
            "data/worlds/*.db-shm",
            "data/runtime/*.state.json",
            "!data/worlds/.gitkeep",
            "!data/runtime/.gitkeep",
            "__pycache__/",
            "*.pyc",
            "*.bak",
            ".agents/mcp_config.json",
            ".agents/hooks.json",
        ):
            self.assertIn(required_pattern, gitignore)

        self.assertTrue((REPO_ROOT / "data" / "worlds" / ".gitkeep").is_file())
        self.assertTrue((REPO_ROOT / "data" / "runtime" / ".gitkeep").is_file())

        mcp_example = json.loads(
            (REPO_ROOT / ".agents" / "mcp_config.example.json").read_text(encoding="utf-8")
        )
        self.assertIn("sim-db", mcp_example["mcpServers"])

        hooks_example = json.loads(
            (REPO_ROOT / ".agents" / "hooks.example.json").read_text(encoding="utf-8")
        )
        self.assertIn("simworld-lifecycle", hooks_example)

    def test_04_no_hardcoded_machine_paths_in_tracked_repo_files(self) -> None:
        excluded_rel = {
            Path(".agents/mcp_config.json"),
            Path(".agents/hooks.json"),
            Path("tests/test_setup_portability.py"),
        }
        offenders: list[str] = []
        for path in REPO_ROOT.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(REPO_ROOT)
            if any(part in {".git", "__pycache__"} for part in rel.parts):
                continue
            if rel in excluded_rel:
                continue
            if path.suffix.lower() in {".db", ".db-wal", ".db-shm", ".pyc", ".pyo", ".png", ".ico"}:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            if _FORBIDDEN_MACHINE_PATH_RE.search(text):
                offenders.append(str(rel))

        self.assertEqual(
            offenders,
            [],
            f"Hardcoded machine-specific paths found in tracked files: {offenders}",
        )


if __name__ == "__main__":
    unittest.main()
