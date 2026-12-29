#!/usr/bin/env python3
"""Cross-platform portable setup script for SimWorld (Windows / macOS / Linux).

Usage:
    python setup.py
    python setup.py --skip-tests

What this script does (pure Python stdlib, zero pip dependencies):
1. Verifies Python >= 3.10 and SQLite FTS5 support.
2. Creates `data/worlds/` and `data/runtime/` if they do not exist yet.
3. Generates machine-local `.agents/mcp_config.json` and `.agents/hooks.json`
   using the exact `sys.executable` running this script and the actual
   repository root path on this machine.
4. Runs `python -W default -m unittest discover -s tests -v` to verify 100% PASS.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

MIN_PYTHON = (3, 10)
EAGER_TOOLS = (
    "init_sim_session",
    "load_turn_context",
    "commit_sim_turn",
    "apply_outchat_command",
    "rollback_to_revision",
)
HOOK_MATCHER = "call_mcp_tool|mcp_sim-db_.*"
HOOK_TIMEOUT_SECONDS = 10
MCP_TIMEOUT_SECONDS = 60
_WIN_CMD_UNSAFE_CHARS = set('&|<>^%()!"\'')


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def check_python_version() -> str:
    if sys.version_info < MIN_PYTHON:
        raise RuntimeError(
            f"SimWorld yêu cầu Python >= {MIN_PYTHON[0]}.{MIN_PYTHON[1]}, "
            f"nhưng máy hiện đang chạy Python {sys.version.split()[0]}."
        )
    return f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"


def check_sqlite_fts5() -> str:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE VIRTUAL TABLE _fts5_probe USING fts5(content)")
        conn.execute("INSERT INTO _fts5_probe(content) VALUES (?)", ("simworld portable setup",))
        row = conn.execute(
            "SELECT content FROM _fts5_probe WHERE _fts5_probe MATCH ?", ("simworld",)
        ).fetchone()
        if not row:
            raise RuntimeError("Truy vấn kiểm thử SQLite FTS5 không trả về kết quả.")
        return sqlite3.sqlite_version
    except sqlite3.OperationalError as exc:
        raise RuntimeError(
            f"Bản Python hiện tại không hỗ trợ SQLite FTS5 ({exc}). "
            "Vui lòng cài Python chính thức (>= 3.10) có tích hợp SQLite FTS5."
        ) from exc
    finally:
        conn.close()


def _windows_short_path(path_str: str) -> str | None:
    if os.name != "nt":
        return None
    try:
        import ctypes

        buf_len = ctypes.windll.kernel32.GetShortPathNameW(path_str, None, 0)
        if buf_len <= 0:
            return None
        buf = ctypes.create_unicode_buffer(buf_len)
        res = ctypes.windll.kernel32.GetShortPathNameW(path_str, buf, buf_len)
        if res > 0 and buf.value:
            return buf.value
    except Exception:
        return None
    return None


def _needs_win_quoting(path_str: str) -> bool:
    return any(ch.isspace() or ch in _WIN_CMD_UNSAFE_CHARS for ch in path_str)


def format_hook_command(python_exe: str, *, platform_os_name: str | None = None) -> str:
    """Build a shell-safe hook command for `hooks.json` (run via `cmd /c` or `sh -c` in `.agents/`)."""
    target_os = os.name if platform_os_name is None else platform_os_name
    if target_os == "nt":
        if not _needs_win_quoting(python_exe):
            return f"{python_exe} sim_hooks.py"
        short_exe = _windows_short_path(python_exe)
        if short_exe and not _needs_win_quoting(short_exe):
            return f"{short_exe} sim_hooks.py"
        return f'"{python_exe}" sim_hooks.py'
    return f"{shlex.quote(python_exe)} sim_hooks.py"


def build_mcp_config(repo_root: Path, python_exe: str) -> dict[str, Any]:
    root = repo_root.resolve()
    mcp_server_py = root / "sim_engine" / "mcp_server.py"
    worlds_dir = root / "data" / "worlds"
    return {
        "mcpServers": {
            "sim-db": {
                "command": python_exe,
                "args": [str(mcp_server_py)],
                "cwd": str(root),
                "env": {
                    "PYTHONUTF8": "1",
                    "SIMWORLD_DATA_DIR": str(worlds_dir),
                },
                "timeoutSeconds": MCP_TIMEOUT_SECONDS,
                "tools": {tool_name: {"eager": True} for tool_name in EAGER_TOOLS},
            }
        }
    }


def build_hooks_config(
    python_exe: str, *, platform_os_name: str | None = None
) -> dict[str, Any]:
    hook_cmd = format_hook_command(python_exe, platform_os_name=platform_os_name)
    handler = {
        "type": "command",
        "command": hook_cmd,
        "timeout": HOOK_TIMEOUT_SECONDS,
    }
    return {
        "simworld-lifecycle": {
            "enabled": True,
            "SessionStart": [dict(handler)],
            "PreToolUse": [
                {
                    "matcher": HOOK_MATCHER,
                    "hooks": [dict(handler)],
                }
            ],
            "PostToolUse": [
                {
                    "matcher": HOOK_MATCHER,
                    "hooks": [dict(handler)],
                }
            ],
            "Stop": [dict(handler)],
        }
    }


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        tmp_path.write_text(content, encoding="utf-8", newline="\n")
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def configure_workspace(
    repo_root: Path,
    python_exe: str | None = None,
) -> dict[str, Any]:
    """Ensure data dirs and write machine-local `.agents/mcp_config.json` & `.agents/hooks.json`."""
    root = repo_root.resolve()
    exe = os.path.abspath(python_exe or sys.executable)

    mcp_server_py = root / "sim_engine" / "mcp_server.py"
    sim_hooks_py = root / ".agents" / "sim_hooks.py"
    if not mcp_server_py.is_file():
        raise FileNotFoundError(f"Không tìm thấy MCP server tại: {mcp_server_py}")
    if not sim_hooks_py.is_file():
        raise FileNotFoundError(f"Không tìm thấy hook handler tại: {sim_hooks_py}")

    worlds_dir = root / "data" / "worlds"
    runtime_dir = root / "data" / "runtime"
    worlds_dir.mkdir(parents=True, exist_ok=True)
    runtime_dir.mkdir(parents=True, exist_ok=True)

    mcp_config = build_mcp_config(root, exe)
    hooks_config = build_hooks_config(exe)

    mcp_config_path = root / ".agents" / "mcp_config.json"
    hooks_json_path = root / ".agents" / "hooks.json"
    _atomic_write_json(mcp_config_path, mcp_config)
    _atomic_write_json(hooks_json_path, hooks_config)

    return {
        "repo_root": str(root),
        "python_executable": exe,
        "worlds_dir": str(worlds_dir),
        "runtime_dir": str(runtime_dir),
        "mcp_config_path": str(mcp_config_path),
        "hooks_json_path": str(hooks_json_path),
        "hook_command": hooks_config["simworld-lifecycle"]["SessionStart"][0]["command"],
    }


def run_test_suite(repo_root: Path, python_exe: str) -> int:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    cmd = [python_exe, "-W", "default", "-m", "unittest", "discover", "-s", "tests", "-v"]
    proc = subprocess.run(cmd, cwd=str(repo_root), env=env)
    return proc.returncode


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()

    parser = argparse.ArgumentParser(
        description="Cài đặt SimWorld tự động trên Windows / macOS / Linux."
    )
    parser.add_argument(
        "--skip-tests",
        action="store_true",
        help="Bỏ qua bước chạy bộ kiểm thử unittest ở cuối.",
    )
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parent
    python_exe = os.path.abspath(sys.executable)

    print("=" * 68)
    print("  SimWorld — Cài đặt tự động (Windows / macOS / Linux)")
    print("=" * 68)

    try:
        py_ver = check_python_version()
        print(f"[1/5] Python          : OK (v{py_ver}) -> {python_exe}")

        sqlite_ver = check_sqlite_fts5()
        print(f"[2/5] SQLite + FTS5   : OK (SQLite v{sqlite_ver})")

        result = configure_workspace(repo_root, python_exe)
        print(f"[3/5] Thư mục dữ liệu : OK ({result['worlds_dir']}, {result['runtime_dir']})")
        print(f"[4/5] Cấu hình Agent  : OK")
        print(f"      - {result['mcp_config_path']}")
        print(f"      - {result['hooks_json_path']}")
        print(f"      - Hook command  : {result['hook_command']}")
    except Exception as exc:
        print(f"\n[LỖI CÀI ĐẶT] {exc}", file=sys.stderr)
        return 1

    if args.skip_tests:
        print("[5/5] Bộ test unittest: Đã bỏ qua (--skip-tests).")
        return 0

    print("[5/5] Đang chạy bộ kiểm thử unittest để xác nhận 100% PASS...")
    print("-" * 68)
    sys.stdout.flush()
    rc = run_test_suite(repo_root, python_exe)
    print("-" * 68)
    if rc != 0:
        print(
            f"[THẤT BẠI] Bộ kiểm thử unittest trả về mã lỗi {rc}. "
            "Vui lòng xem log phía trên.",
            file=sys.stderr,
        )
        return rc

    print("\n" + "=" * 68)
    print("  CÀI ĐẶT SIMWORLD HOÀN TẤT (100% PASS)!")
    print("  Bước tiếp theo trong Antigravity:")
    print(f"  1. Mở thư mục này làm Project: {repo_root}")
    print("  2. Bật layout 'Software Engineering' (nếu chưa bật).")
    print("  3. Khởi động lại Antigravity 1 lần để nạp MCP 'sim-db' và hooks.")
    print("  4. Mở một cuộc trò chuyện mới và gõ /sim để bắt đầu!")
    print("=" * 68)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
