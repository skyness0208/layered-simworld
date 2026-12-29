"""Safe Auto-GC for orphaned per-conversation SQLite world databases.

Matches `data/worlds/<uuid>.db` files against live conversation UUID directories under:
- `~/.gemini/antigravity/brain`
- `~/.gemini/antigravity-cli/brain`
- `~/.gemini/antigravity-ide/brain`

Safety locks:
1. Never deletes anything if no configured brain directory exists OR if the combined
   brain directories contain fewer than `min_live_brain_uuids` (default 1) valid UUID
   directories (guards against unmounted / reset / misconfigured paths).
2. Always skips any `active_conversation_ids` passed by the caller.
3. Only considers `<uuid>.db` files whose stem is a valid UUID (never touches arbitrary
   non-UUID files).
4. Supports `dry_run=True` for safe inspection and testing.
5. Cleans companion `-wal` / `-shm` files only when deleting an orphan `.db` file, and
   handles Windows file-lock errors gracefully without crashing.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable

from .db import DEFAULT_WORLDS_DIR

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _default_brain_dirs() -> tuple[Path, Path, Path]:
    home = Path.home()
    return (
        home / ".gemini" / "antigravity" / "brain",
        home / ".gemini" / "antigravity-cli" / "brain",
        home / ".gemini" / "antigravity-ide" / "brain",
    )


DEFAULT_BRAIN_DIRS: tuple[Path, Path, Path] = _default_brain_dirs()


def is_uuid_string(value: str) -> bool:
    return bool(isinstance(value, str) and _UUID_RE.match(value))


def _collect_live_brain_uuids(
    brain_dirs: Iterable[Path],
) -> tuple[list[str], set[str]]:
    existing_dirs: list[str] = []
    live_uuids: set[str] = set()
    for bdir in brain_dirs:
        if bdir.exists() and bdir.is_dir():
            existing_dirs.append(str(bdir))
            try:
                for entry in bdir.iterdir():
                    if entry.is_dir() and is_uuid_string(entry.name):
                        live_uuids.add(entry.name.lower())
            except OSError:
                continue
    return existing_dirs, live_uuids


def run_auto_gc(
    *,
    worlds_dir: str | Path | None = None,
    runtime_dir: str | Path | None = None,
    brain_dirs: Iterable[str | Path] | None = None,
    active_conversation_id: str | None = None,
    active_conversation_ids: Iterable[str] | None = None,
    dry_run: bool = True,
    min_live_brain_uuids: int = 1,
) -> dict[str, Any]:
    """Scan `worlds_dir` (and optionally `runtime_dir`) for orphaned UUID files and safely clean them up."""
    w_dir = Path(worlds_dir) if worlds_dir is not None else DEFAULT_WORLDS_DIR
    r_dir = Path(runtime_dir) if runtime_dir is not None else None
    b_dirs = (
        [Path(p) for p in brain_dirs]
        if brain_dirs is not None
        else list(_default_brain_dirs())
    )

    protected_ids: set[str] = set()
    if active_conversation_id:
        protected_ids.add(active_conversation_id.lower())
    if active_conversation_ids:
        for cid in active_conversation_ids:
            if cid:
                protected_ids.add(str(cid).lower())

    existing_brain_dirs, live_uuids = _collect_live_brain_uuids(b_dirs)

    report: dict[str, Any] = {
        "dry_run": bool(dry_run),
        "worlds_dir": str(w_dir),
        "runtime_dir": str(r_dir) if r_dir is not None else None,
        "checked_brain_dirs": [str(p) for p in b_dirs],
        "existing_brain_dirs": existing_brain_dirs,
        "live_brain_uuid_count": len(live_uuids),
        "protected_conversation_ids": sorted(protected_ids),
        "aborted": False,
        "aborted_reason": None,
        "kept_files": [],
        "skipped_non_uuid_files": [],
        "orphan_files": [],
        "deleted_files": [],
        "deleted_sidecar_files": [],
        "kept_runtime_files": [],
        "skipped_non_uuid_runtime_files": [],
        "orphan_runtime_files": [],
        "deleted_runtime_files": [],
        "errors": [],
    }

    # Safety lock 1: brain directory must exist
    if not existing_brain_dirs:
        report["aborted"] = True
        report["aborted_reason"] = (
            "Safety lock engaged: none of the configured brain directories exist."
        )
        return report

    # Safety lock 2: brain directories must not be abnormally empty
    if len(live_uuids) < max(1, int(min_live_brain_uuids)):
        report["aborted"] = True
        report["aborted_reason"] = (
            f"Safety lock engaged: found only {len(live_uuids)} live UUID directory(ies) "
            f"in brain roots (minimum required: {max(1, int(min_live_brain_uuids))})."
        )
        return report

    if w_dir.exists() and w_dir.is_dir():
        for db_file in sorted(w_dir.glob("*.db")):
            stem = db_file.stem
            if not is_uuid_string(stem):
                report["skipped_non_uuid_files"].append(str(db_file))
                continue

            stem_lower = stem.lower()
            if stem_lower in protected_ids or stem_lower in live_uuids:
                report["kept_files"].append(str(db_file))
                continue

            report["orphan_files"].append(str(db_file))
            if dry_run:
                continue

            # Attempt actual deletion of orphan DB and companion WAL/SHM files
            try:
                db_file.unlink()
                report["deleted_files"].append(str(db_file))
            except OSError as exc:
                report["errors"].append(
                    {"file": str(db_file), "error": f"{type(exc).__name__}: {exc}"}
                )
                continue

            for suffix in ("-wal", "-shm"):
                sidecar = Path(f"{db_file}{suffix}")
                if sidecar.exists():
                    try:
                        sidecar.unlink()
                        report["deleted_sidecar_files"].append(str(sidecar))
                    except OSError as exc:
                        report["errors"].append(
                            {"file": str(sidecar), "error": f"{type(exc).__name__}: {exc}"}
                        )

    if r_dir is not None and r_dir.exists() and r_dir.is_dir():
        state_suffix = ".state.json"
        for state_file in sorted(r_dir.glob(f"*{state_suffix}")):
            if not state_file.is_file():
                continue
            cid = state_file.name[: -len(state_suffix)]
            if not is_uuid_string(cid):
                report["skipped_non_uuid_runtime_files"].append(str(state_file))
                continue

            cid_lower = cid.lower()
            if cid_lower in protected_ids or cid_lower in live_uuids:
                report["kept_runtime_files"].append(str(state_file))
                continue

            report["orphan_runtime_files"].append(str(state_file))
            if dry_run:
                continue

            try:
                state_file.unlink()
                report["deleted_runtime_files"].append(str(state_file))
            except OSError as exc:
                report["errors"].append(
                    {"file": str(state_file), "error": f"{type(exc).__name__}: {exc}"}
                )

    return report
