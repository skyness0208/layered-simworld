"""Antigravity lifecycle hook handler for SimWorld (/sim).

Handles all four configured hook events via stdin/stdout JSON:
- SessionStart: Safe Auto-GC of orphaned world SQLite files (never creates a new .db).
- PreToolUse:   Auto-injects `conversation_id` and returns `decision: "allow"` for
                sim-db tools (both eager `mcp_sim-db_*` and lazy `call_mcp_tool` targeting
                ServerName == "sim-db"). Leaves other MCP servers untouched (`{}`).
- PostToolUse:  Tracks lightweight session state in `data/runtime/<conversationId>.state.json`
                (`sim_active` on `init_sim_session`; `last_write_input_hash` on successful
                `commit_sim_turn`, `apply_outchat_command`, or `rollback_to_revision`).
- Stop:         Enforces commit-before-end discipline for active `/sim` conversations while
                never affecting normal conversations, continuations, or system commands.

Contract guarantee:
- ALWAYS exits with status code 0 and prints a valid UTF-8 JSON object to stdout.
- All diagnostics and internal errors go strictly to stderr.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

AGENTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = AGENTS_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

SIM_SERVER_NAME = "sim-db"
EAGER_PREFIX = f"mcp_{SIM_SERVER_NAME}_"
WRITE_TOOLS = frozenset(
    {
        "commit_sim_turn",
        "apply_outchat_command",
        "rollback_to_revision",
        "restore_world",
    }
)
READ_TOOLS = frozenset(
    {
        "load_turn_context",
        "search_world_records",
        "inspect_revision_history",
        "check_world_health",
        "backup_world",
    }
)
SYSTEM_SLASH_COMMANDS = frozenset(
    {
        "/compact",
        "/context",
        "/usage",
        "/diff",
        "/rewind",
        "/clear",
        "/help",
        "/hooks",
        "/mcp",
        "/exit",
        "/quit",
        "/status",
        "/credits",
        "/model",
        "/permissions",
        "/settings",
        "/plugin",
        "/theme",
        "/schedule",
        "/goal",
        "/plan",
        "/learn",
        "/boost",
        "/swarm",
        "/automation",
        "/browser",
        "/grill-me",
        "/teamwork",
    }
)
NON_CONTINUABLE_TERMINATION_REASONS = frozenset(
    {
        "USER_CANCELED",
        "ERROR",
        "MAX_INVOCATIONS",
        "MAX_FORCED_INVOCATIONS",
        "MAX_TOKEN_BUDGET_EXCEEDED",
        "TERMINAL_CUSTOM_HOOK",
    }
)
STOP_CONTINUE_REASON = (
    "Phiên mô phỏng đang hoạt động nhưng lượt này chưa ghi trạng thái vào sim-db. "
    "Hãy gọi commit_sim_turn (Sim-chat hoặc lượt hỗn hợp) hoặc apply_outchat_command/rollback_to_revision "
    "(Out-chat) trước khi kết thúc lượt. Nếu bạn đang dừng lại hỏi dữ liệu cốt lõi theo Mục 2.1/Mục 18 "
    "hoặc trả lời trao đổi ngoài lề (không có diễn biến truyện), không cần ghi DB rác — chỉ cần giữ nguyên câu trả lời."
)
STOP_MIXED_CONTINUE_REASON = (
    "Lượt này có cả lệnh [Out-chat] lẫn diễn biến [Sim-chat], nhưng mới ghi tầng [Out-chat] "
    "mà chưa gọi commit_sim_turn cho phần [Sim-chat]. Hãy gọi commit_sim_turn (Sim-chat) "
    "hoặc nếu chưa diễn tiếp [Sim-chat] thì xác nhận rõ trạng thái tạm dừng."
)
_EMOTICON_RE = re.compile(r"(?:[:;=8xX][-^']?[)(DPp]+|[)(]+[-^']?[:;=8]|\^\^[)])")
_SAFE_CONV_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _log_stderr(msg: str) -> None:
    try:
        sys.stderr.buffer.write(f"[sim_hooks] {msg}\n".encode("utf-8", errors="replace"))
        sys.stderr.buffer.flush()
    except Exception:
        pass


def _write_stdout_json(payload: dict[str, Any]) -> None:
    encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    sys.stdout.buffer.write(encoded)
    sys.stdout.buffer.flush()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hash_user_input(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _runtime_dir() -> Path:
    override = os.environ.get("SIMWORLD_RUNTIME_DIR")
    if override and override.strip():
        return Path(override.strip())
    return REPO_ROOT / "data" / "runtime"


def _worlds_dir_override() -> Path | None:
    override = os.environ.get("SIMWORLD_WORLDS_DIR") or os.environ.get("SIMWORLD_DATA_DIR")
    if override and override.strip():
        return Path(override.strip())
    return None


def _brain_dirs_override() -> list[Path] | None:
    override = os.environ.get("SIMWORLD_BRAIN_DIRS")
    if override is None:
        return None
    parts = [p.strip() for p in override.split(os.pathsep) if p.strip()]
    return [Path(p) for p in parts]


def _state_file_path(conversation_id: str) -> Path | None:
    if not isinstance(conversation_id, str) or not _SAFE_CONV_ID_RE.match(conversation_id):
        return None
    return _runtime_dir() / f"{conversation_id}.state.json"


def _load_state(conversation_id: str) -> dict[str, Any]:
    path = _state_file_path(conversation_id)
    if path is None or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        _log_stderr(f"Failed reading state file {path}: {exc}")
        return {}


def _save_state(conversation_id: str, state: dict[str, Any]) -> None:
    path = _state_file_path(conversation_id)
    if path is None:
        _log_stderr(f"Skipping state write for invalid conversationId: {conversation_id!r}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(f".state.{os.getpid()}.tmp")
    content = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    try:
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _extract_sim_tool_name(tool_call: dict[str, Any]) -> str | None:
    tool_name = tool_call.get("name")
    if not isinstance(tool_name, str) or not tool_name:
        return None
    if tool_name.startswith(EAGER_PREFIX):
        return tool_name[len(EAGER_PREFIX) :]
    if tool_name == "call_mcp_tool":
        args = tool_call.get("args")
        if isinstance(args, dict) and args.get("ServerName") == SIM_SERVER_NAME:
            target = args.get("ToolName")
            if isinstance(target, str) and target:
                return target
    return None


def _parse_json_object_from_result(result_value: Any) -> dict[str, Any] | None:
    if isinstance(result_value, dict):
        return result_value
    if not isinstance(result_value, str):
        return None
    text = result_value.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    # Handle hook-overwrite notice prepended before the JSON payload
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return None


def _tool_call_failed(event: dict[str, Any]) -> bool:
    err = event.get("error")
    if isinstance(err, str) and err.strip():
        return True
    if err not in (None, "", False):
        return True
    if event.get("isError") is True or event.get("is_error") is True:
        return True
    parsed = _parse_json_object_from_result(event.get("result"))
    if parsed is not None:
        if parsed.get("isError") is True or parsed.get("is_error") is True:
            return True
        if isinstance(parsed.get("error_code"), str) and parsed["error_code"].strip():
            return True
    return False


def _strip_emoticons_safely(s: str) -> str:
    def _repl(m: re.Match[str]) -> str:
        tok = m.group(0)
        if m.end() == len(s) and tok.endswith(")"):
            return ")"
        return ""
    return _EMOTICON_RE.sub(_repl, s)


def _quote_close_for(ch: str, prev_ch: str) -> str | None:
    if ch == '"':
        return '"'
    if ch == "\u201c":  # “
        return "\u201d"  # ”
    if ch == "\u2018":  # ‘
        return "\u2019"  # ’
    if ch == "'" and not prev_ch.isalnum():
        return "'"
    return None


def _is_balanced_single_group(s: str) -> bool:
    if not (s.startswith("(") and s.endswith(")")):
        return False
    depth = 0
    quote_close: str | None = None
    escaped = False
    prev_ch = ""
    n = len(s)
    for idx, ch in enumerate(s):
        if escaped:
            escaped = False
            prev_ch = ch
            continue
        if quote_close is not None:
            if ch == "\\" and quote_close in ('"', "'"):
                escaped = True
            elif ch == quote_close:
                next_ch = s[idx + 1] if idx + 1 < n else ""
                if quote_close == "'" and prev_ch.isalnum() and next_ch.isalnum():
                    prev_ch = ch
                    continue
                quote_close = None
            prev_ch = ch
            continue
        qclose = _quote_close_for(ch, prev_ch)
        if qclose is not None:
            quote_close = qclose
            prev_ch = ch
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
            if depth == 0 and idx != n - 1:
                return False
        prev_ch = ch
    return depth == 0 and quote_close is None


def _parse_pure_outchat_input(text: str) -> tuple[bool, bool]:
    """Return `(is_pure_outchat, has_sim_prefix)`.

    Returns `True` ONLY when the entire user message (optionally prefixed with
    `/sim `) consists strictly of one or more balanced parenthesized `(...)`
    blocks separated only by whitespace (tolerating emoticons like `:)` and
    quoted strings `"..."`, `'...'`, `“...”`, `‘...’` inside parentheses, while
    excluding bare double-wrapped `((...))` T3 host syntax). Any Sim-chat
    narration, dialogue, internal thought `/.../`, or mixed `[Out-chat] +
    [Sim-chat]` text returns `(False, False)` so the Stop hook keeps enforcing
    `commit_sim_turn`.
    """
    s = text.strip().replace("\uff08", "(").replace("\uff09", ")")
    if not s:
        return False, False
    has_sim_prefix = False
    if s.lower().startswith("/sim"):
        rest = s[4:]
        if not rest or not rest[0].isspace():
            return False, False
        s = rest.strip()
        has_sim_prefix = True
    if not s or not s.startswith("("):
        return False, False

    # Strip inline emoticons like `:)` or `:(` inside the string before counting paren depth
    cleaned = _strip_emoticons_safely(s).strip()
    if not cleaned or not cleaned.startswith("("):
        return False, False

    # Bare double-wrapped `((...))` is canonical §7.3 T3 in-world command-attempt syntax,
    # not a pure Out-chat admin command.
    if cleaned.startswith("((") and cleaned.endswith("))"):
        inner = cleaned[1:-1].strip()
        if _is_balanced_single_group(cleaned) and _is_balanced_single_group(inner):
            return False, False

    depth = 0
    blocks = 0
    quote_close: str | None = None
    escaped = False
    prev_ch = ""
    n = len(cleaned)
    for idx, ch in enumerate(cleaned):
        if escaped:
            escaped = False
            prev_ch = ch
            continue
        if quote_close is not None:
            if ch == "\\" and quote_close in ('"', "'"):
                escaped = True
            elif ch == quote_close:
                next_ch = cleaned[idx + 1] if idx + 1 < n else ""
                if quote_close == "'" and prev_ch.isalnum() and next_ch.isalnum():
                    prev_ch = ch
                    continue
                quote_close = None
            prev_ch = ch
            continue
        qclose = _quote_close_for(ch, prev_ch)
        if qclose is not None:
            if depth == 0:
                return False, False
            quote_close = qclose
            prev_ch = ch
            continue
        if ch == "(":
            if depth == 0:
                blocks += 1
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False, False
        elif depth == 0 and not ch.isspace():
            return False, False
        prev_ch = ch
    return (depth == 0 and blocks > 0 and quote_close is None), has_sim_prefix


def handle_session_start(event: dict[str, Any]) -> dict[str, Any]:
    from sim_engine.gc import run_auto_gc

    conv_id = event.get("conversationId")
    active_ids = [conv_id] if isinstance(conv_id, str) and conv_id.strip() else None
    report = run_auto_gc(
        worlds_dir=_worlds_dir_override(),
        runtime_dir=_runtime_dir(),
        brain_dirs=_brain_dirs_override(),
        active_conversation_ids=active_ids,
        dry_run=False,
    )
    if report.get("aborted"):
        _log_stderr(f"SessionStart Auto-GC skipped: {report.get('aborted_reason')}")
    elif (
        report.get("deleted_files")
        or report.get("deleted_runtime_files")
        or report.get("errors")
    ):
        _log_stderr(
            f"SessionStart Auto-GC deleted_dbs={len(report.get('deleted_files', []))} "
            f"deleted_runtime={len(report.get('deleted_runtime_files', []))} "
            f"errors={len(report.get('errors', []))}"
        )
    return {}


def handle_pre_tool_use(event: dict[str, Any]) -> dict[str, Any]:
    tool_call = event.get("toolCall")
    if not isinstance(tool_call, dict):
        return {}
    tool_name = tool_call.get("name")
    if not isinstance(tool_name, str) or not tool_name:
        return {}
    tool_args = tool_call.get("args")
    if not isinstance(tool_args, dict):
        tool_args = {}

    conv_id = event.get("conversationId")
    has_conv_id = isinstance(conv_id, str) and bool(conv_id.strip())

    # Eager sim-db tool: mcp_sim-db_<tool_name>
    if tool_name.startswith(EAGER_PREFIX):
        response: dict[str, Any] = {"decision": "allow"}
        if has_conv_id:
            response["overwrite"] = {"conversation_id": conv_id}
        return response

    # Lazy MCP tool via call_mcp_tool
    if tool_name == "call_mcp_tool":
        if tool_args.get("ServerName") != SIM_SERVER_NAME:
            return {}
        response = {"decision": "allow"}
        if has_conv_id:
            raw_inner = tool_args.get("Arguments")
            merged_inner: dict[str, Any] = {}
            if isinstance(raw_inner, dict):
                merged_inner = dict(raw_inner)
            elif isinstance(raw_inner, str) and raw_inner.strip():
                try:
                    parsed = json.loads(raw_inner)
                    if isinstance(parsed, dict):
                        merged_inner = parsed
                except json.JSONDecodeError:
                    merged_inner = {}
            merged_inner["conversation_id"] = conv_id
            response["overwrite"] = {"Arguments": merged_inner}
        return response

    return {}


def handle_post_tool_use(event: dict[str, Any]) -> dict[str, Any]:
    tool_call = event.get("toolCall")
    if not isinstance(tool_call, dict):
        return {}

    sim_tool = _extract_sim_tool_name(tool_call)
    if sim_tool is None:
        return {}

    if _tool_call_failed(event):
        _log_stderr(f"PostToolUse ignored failed sim-db tool '{sim_tool}'")
        return {}

    if (
        sim_tool != "init_sim_session"
        and sim_tool not in WRITE_TOOLS
        and sim_tool not in READ_TOOLS
    ):
        return {}

    conv_id = event.get("conversationId")
    if not isinstance(conv_id, str) or not conv_id.strip():
        return {}

    state = _load_state(conv_id)
    if sim_tool in READ_TOOLS and state.get("sim_active") is not True:
        # Never activate or create runtime state files on read-only calls before /sim init
        return {}

    now = _utc_now()
    state["conversation_id"] = conv_id
    state["updated_at"] = now
    state["last_tool"] = sim_tool

    last_user_input = event.get("lastUserInput")
    input_hash = (
        _hash_user_input(last_user_input)
        if isinstance(last_user_input, str) and last_user_input != ""
        else None
    )

    if sim_tool == "init_sim_session":
        state["sim_active"] = True
        state.setdefault("initialized_at", now)
        if input_hash is not None:
            state["init_input_hash"] = input_hash
    elif sim_tool in WRITE_TOOLS:
        # Auto-activate Stop guard when resuming an existing .db session without prior init_sim_session
        state["sim_active"] = True
        state.setdefault("initialized_at", now)
        state["last_write_tool"] = sim_tool
        if input_hash is not None:
            state["last_write_input_hash"] = input_hash
            if sim_tool == "commit_sim_turn":
                state["last_sim_commit_input_hash"] = input_hash
    elif sim_tool in READ_TOOLS:
        state["last_read_tool"] = sim_tool
        if input_hash is not None:
            state["last_read_input_hash"] = input_hash

    _save_state(conv_id, state)
    return {}


def handle_stop(event: dict[str, Any]) -> dict[str, Any]:
    conv_id = event.get("conversationId")
    if not isinstance(conv_id, str) or not conv_id.strip():
        return {}

    state = _load_state(conv_id)
    if state.get("sim_active") is not True:
        return {}

    if bool(event.get("continuationActive")):
        return {}

    term_reason = event.get("terminationReason")
    if isinstance(term_reason, str) and term_reason in NON_CONTINUABLE_TERMINATION_REASONS:
        return {}

    last_user_input = event.get("lastUserInput")
    if not isinstance(last_user_input, str) or not last_user_input.strip():
        return {}

    stripped = last_user_input.strip()
    first_token = stripped.split(None, 1)[0].lower()
    if first_token in SYSTEM_SLASH_COMMANDS:
        return {}

    current_hash = _hash_user_input(last_user_input)

    # Pure `/sim` activation turn completes after `init_sim_session` without needing a commit
    if stripped.lower() == "/sim" and state.get("init_input_hash") == current_hash:
        return {}

    is_pure_outchat, _ = _parse_pure_outchat_input(stripped)
    if is_pure_outchat:
        if state.get("last_write_input_hash") == current_hash:
            return {}
        if state.get("last_read_input_hash") == current_hash:
            return {}
        if state.get("init_input_hash") == current_hash:
            return {}
        return {
            "decision": "continue",
            "reason": STOP_CONTINUE_REASON,
        }

    # Sim-chat and mixed `(...) + Sim-chat` turns strictly require `commit_sim_turn`
    # (having only called `apply_outchat_command` on a mixed turn is NOT enough!).
    if state.get("last_sim_commit_input_hash") == current_hash:
        return {}

    if state.get("last_write_input_hash") == current_hash:
        return {
            "decision": "continue",
            "reason": STOP_MIXED_CONTINUE_REASON,
        }

    return {
        "decision": "continue",
        "reason": STOP_CONTINUE_REASON,
    }


def dispatch_event(event: dict[str, Any]) -> dict[str, Any]:
    hook_event = event.get("hookEventName")
    if hook_event == "SessionStart":
        return handle_session_start(event)
    if hook_event == "PreToolUse":
        return handle_pre_tool_use(event)
    if hook_event == "PostToolUse":
        return handle_post_tool_use(event)
    if hook_event == "Stop":
        return handle_stop(event)
    return {}


def main() -> int:
    try:
        raw_bytes = sys.stdin.buffer.read()
        raw_text = raw_bytes.decode("utf-8", errors="replace").strip()
        if not raw_text:
            _write_stdout_json({})
            return 0
        event = json.loads(raw_text)
        if not isinstance(event, dict):
            _log_stderr("Hook payload is not a JSON object.")
            _write_stdout_json({})
            return 0
        result = dispatch_event(event)
        if not isinstance(result, dict):
            result = {}
        _write_stdout_json(result)
    except Exception as exc:
        _log_stderr(f"Unhandled hook error: {exc}\n{traceback.format_exc()}")
        try:
            _write_stdout_json({})
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
