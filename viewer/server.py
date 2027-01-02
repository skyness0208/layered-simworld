"""Read-only local web viewer server ("Sổ tay Thế giới" / World Atlas) for SimWorld SQLite databases.

Design guarantees:
- Pure Python 3.14 standard library only (`http.server`, `sqlite3`, `json`, `urllib`, ...).
- Listens strictly on loopback `127.0.0.1` starting at port `8765`, automatically
  probing subsequent ports if occupied (with `allow_reuse_address = False` so
  Windows port collisions are accurately detected).
- Strictly read-only: opens every `data/worlds/*.db` file via SQLite URI
  `file:<path>?mode=ro` with `timeout=2.0`, `PRAGMA query_only = ON`, and
  `PRAGMA busy_timeout = 2000`. Never writes, never acquires write locks, and
  rejects all non-GET/HEAD HTTP methods with 405.
- Supports multiple worlds / universes inside a single session `.db` file via
  `GET /api/world/<conversation_id>?world_id=...` and `worlds_in_session`.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sqlite3
import sys
import threading
import unicodedata
import urllib.parse
import webbrowser
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

LOCALHOST = "127.0.0.1"
DEFAULT_PORT = 8765
MAX_PORT_SCAN = 100
DEFAULT_SQLITE_TIMEOUT = 2.0

VIEWER_DIR = Path(__file__).resolve().parent
REPO_ROOT = VIEWER_DIR.parent
DEFAULT_WORLDS_DIR = REPO_ROOT / "data" / "worlds"
INDEX_HTML_PATH = VIEWER_DIR / "index.html"

_SAFE_CONV_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_WORLD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
VALID_MEMORY_STATUS_FILTERS = frozenset(
    {"active", "erased_by_T4_detach", "pruned_by_rollback", "paradox"}
)
DEFAULT_AUTO_MEMORY_WINDOW = 40
_VIEWER_CORE_MEMORY_TAGS = frozenset(
    {
        "core",
        "foundational",
        "identity",
        "origin",
        "secret",
        "premise",
        "meta",
        "t3_implanted",
        "cốt lõi",
        "nền tảng",
        "bản ngã",
    }
)
_VIEWER_CORE_SOURCE_PREFIXES = ("outchat", "t3_implanted", "core", "origin")
_VIEWER_EPISTEMIC_RANK = {
    "confirmed": 4,
    "inferred": 3,
    "unverified": 2,
    "unknown": 1,
    "refuted": 0,
}


def _compute_auto_window_memory_ids(
    active_mems_asc: list[dict[str, Any]],
    limit: int = DEFAULT_AUTO_MEMORY_WINDOW,
) -> set[str]:
    """Mirror SimEngineDB._select_entity_memories_window (read-only) for Atlas window badges."""
    total = len(active_mems_asc)
    if limit is None or total <= limit:
        return {str(m["memory_id"]) for m in active_mems_asc}
    if limit <= 0:
        return set()
    if limit == 1:
        return {str(active_mems_asc[-1]["memory_id"])}

    def _is_core(mem: dict[str, Any]) -> bool:
        if mem.get("epistemic_status") == "refuted":
            return False
        tags = mem.get("tags") or []
        if isinstance(tags, list):
            for tag in tags:
                if str(tag).strip().lower() in _VIEWER_CORE_MEMORY_TAGS:
                    return True
        src = str(mem.get("source_basis") or "").strip().lower()
        return bool(src and src.startswith(_VIEWER_CORE_SOURCE_PREFIXES))

    selected: set[int] = set()
    core_indices = [i for i, m in enumerate(active_mems_asc) if _is_core(m)]
    core_indices.sort(
        key=lambda i: (active_mems_asc[i].get("epistemic_status") != "confirmed", i)
    )
    core_cap = max(1, limit // 2)
    for idx in core_indices[:core_cap]:
        selected.add(idx)

    remaining_slots = limit - len(selected)
    if remaining_slots > 0:
        pool = [i for i in range(total) if i not in selected]
        recent_cap = min(len(pool), (remaining_slots + 1) // 2)
        for idx in pool[-recent_cap:]:
            selected.add(idx)

        slots_left = limit - len(selected)
        if slots_left > 0:
            pool2 = [i for i in pool if i not in selected]
            pool2.sort(
                key=lambda i: (
                    _VIEWER_EPISTEMIC_RANK.get(
                        str(active_mems_asc[i].get("epistemic_status") or ""), 1
                    ),
                    i,
                ),
                reverse=True,
            )
            for idx in pool2[:slots_left]:
                selected.add(idx)

    return {str(active_mems_asc[i]["memory_id"]) for i in selected}


class ViewerError(Exception):
    """Structured HTTP-friendly error raised by read-only viewer queries."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _safe_json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return default


def _mtime_to_iso(mtime: float) -> str:
    return (
        datetime.fromtimestamp(mtime, tz=timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def validate_conversation_id(conversation_id: str) -> str:
    if (
        not isinstance(conversation_id, str)
        or not _SAFE_CONV_ID_RE.match(conversation_id)
        or ".." in conversation_id
    ):
        raise ViewerError(
            HTTPStatus.BAD_REQUEST,
            "INVALID_CONVERSATION_ID",
            "Mã phiên chơi không hợp lệ.",
        )
    return conversation_id


def validate_world_id(world_id: str) -> str:
    if (
        not isinstance(world_id, str)
        or not _SAFE_WORLD_ID_RE.match(world_id)
        or ".." in world_id
    ):
        raise ViewerError(
            HTTPStatus.BAD_REQUEST,
            "INVALID_WORLD_ID",
            "Mã thế giới / vũ trụ không hợp lệ.",
        )
    return world_id


def build_readonly_sqlite_uri(db_path: Path) -> str:
    """Build a properly percent-encoded SQLite read-only URI (`file:<path>?mode=ro`)."""
    return f"{db_path.resolve().as_uri()}?mode=ro"


@contextlib.contextmanager
def open_readonly_db(
    db_path: Path, *, timeout: float = DEFAULT_SQLITE_TIMEOUT
) -> Iterator[sqlite3.Connection]:
    """Open an existing SQLite database strictly read-only without write locks."""
    if not db_path.is_file():
        raise FileNotFoundError(str(db_path))
    uri = build_readonly_sqlite_uri(db_path)
    conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON;")
        conn.execute(f"PRAGMA busy_timeout = {max(100, int(timeout * 1000))};")
        yield conn
    finally:
        conn.close()


_ONTOLOGY_AXIS_ALIAS_MAP: dict[str, str] = {
    "time": "time_model",
    "temporal": "time_model",
    "temporal_model": "time_model",
    "space": "space_model",
    "spatial": "space_model",
    "spatial_model": "space_model",
    "causality": "causality_model",
    "causal": "causality_model",
    "causal_model": "causality_model",
    "identity": "identity_model",
    "self": "identity_model",
    "self_model": "identity_model",
    "memory": "memory_model",
}
_ONTOLOGY_META_KEYS = frozenset(
    {"locked_axes", "inferred_defaults", "note", "notes", "description"}
)


def _norm_ontology_axis(key: str) -> str:
    k = str(key).strip().lower()
    return _ONTOLOGY_AXIS_ALIAS_MAP.get(k, k)


def _canonicalize_ontology_schema(ontology: Any) -> dict[str, Any]:
    """Hoist nested dict-shaped `inferred_defaults`/`locked_axes` to top-level canonical axis keys
    for backward compatibility with worlds created with nested ontology payloads.
    """
    if not isinstance(ontology, dict):
        return {}
    raw_inf = ontology.get("inferred_defaults")
    raw_lck = ontology.get("locked_axes")
    needs_hoist = (
        isinstance(raw_inf, dict)
        or isinstance(raw_lck, dict)
        or (isinstance(raw_inf, list) and any(isinstance(x, dict) for x in raw_inf))
        or (isinstance(raw_lck, list) and any(isinstance(x, dict) for x in raw_lck))
    )
    if not needs_hoist:
        return dict(ontology)

    out = dict(ontology)
    existing_top = {
        _norm_ontology_axis(k)
        for k, v in out.items()
        if k not in _ONTOLOGY_META_KEYS
        and v is not None
        and not (isinstance(v, str) and v.strip() == "")
    }

    def _extract_group(raw_val: Any) -> list[str]:
        names: list[str] = []
        seen: set[str] = set()
        entries: list[Any] = [raw_val] if isinstance(raw_val, dict) else (list(raw_val) if isinstance(raw_val, list) else [])
        for entry in entries:
            if isinstance(entry, str) and entry.strip():
                canon = _norm_ontology_axis(entry)
                if canon not in seen:
                    names.append(entry.strip())
                    seen.add(canon)
            elif isinstance(entry, dict):
                for ak, av in entry.items():
                    if not isinstance(ak, str) or not ak.strip() or ak in _ONTOLOGY_META_KEYS:
                        continue
                    canon = _norm_ontology_axis(ak)
                    if canon not in seen:
                        names.append(canon)
                        seen.add(canon)
                    if av is not None and not (isinstance(av, str) and av.strip() == ""):
                        if canon not in existing_top:
                            for old_k in list(out.keys()):
                                if old_k != canon and old_k not in _ONTOLOGY_META_KEYS and _norm_ontology_axis(old_k) == canon:
                                    del out[old_k]
                            out[canon] = av
        return names

    if "inferred_defaults" in out:
        out["inferred_defaults"] = _extract_group(raw_inf)
    if "locked_axes" in out:
        lck_names = _extract_group(raw_lck)
        out["locked_axes"] = lck_names
        if isinstance(out.get("inferred_defaults"), list):
            lck_set = {_norm_ontology_axis(x) for x in lck_names if isinstance(x, str)}
            out["inferred_defaults"] = [
                x for x in out["inferred_defaults"]
                if not (isinstance(x, str) and _norm_ontology_axis(x) in lck_set)
            ]
    return out


_ONTOLOGY_NEGATION_PREFIX_RE = re.compile(
    r"(?:^|[\s,;.(/:-])(?:"
    r"không(?:\s+hề)?(?:\s+(?:có|tồn\s+tại|xảy\s+ra|bị|phải(?:\s+là)?|còn|mang(?:\s+tính)?|tuân\s+theo|thể))?(?:\s+(?:bất\s+kỳ|hiện\s+tượng|sự|tính|các))?"
    r"|khong(?:\s+he)?(?:\s+(?:co|ton\s+tai|xay\s+ra|bi|phai(?:\s+la)?|con|mang(?:\s+tinh)?|tuan\s+theo|the))?"
    r"|chưa(?:\s+(?:có|tồn\s+tại|bị))?"
    r"|chua(?:\s+(?:co|ton\s+tai|bi))?"
    r"|no(?:\s+longer)?|not(?:\s+a)?|without|never|non-existent|neither|lacks|free\s+of"
    r"|(?:"
    r"không(?:\s+hề)?\s+(?:có|tồn\s+tại|xảy\s+ra|phải(?:\s+là)?|bị|còn|tuân\s+theo)"
    r"|khong(?:\s+he)?\s+(?:co|ton\s+tai|phai(?:\s+la)?|bi|con|tuan\s+theo)"
    r"|chưa\s+có|chua\s+co|no|without|never|neither"
    r")\s+(?:"
    r"(?:dòng\s+)?thời\s+gian|(?:dong\s+)?thoi\s+gian|không\s+gian|khong\s+gian|nhân\s+quả|nhan\s+qua|bản\s+ngã|ban\s+nga|ký\s+ức|ky\s+uc|time|space|spatial|temporal|causal|causality|identity|memory"
    r"|(?:[^\s,;.:()/\n]+\s+){1,4}(?:hay|hoặc|hoac|or|nor)"
    r")"
    r")\s+$"
)
_NO_TIME_MODIFIER_RE = re.compile(
    r"^\s+(?:loop|travel|paradox|branch|revers|warp|dilat|skip|jump|anomali|anomaly)"
)
_KHONG_CO_THOI_GIAN_MODIFIER_RE = re.compile(
    r"^\s+(?:đảo\s+ngược|dao\s+nguoc|vòng\s+lặp|vong\s+lap|lặp|lap|phân\s+nhánh|phan\s+nhanh|phi\s+tuyến|phi\s+tuyen|song\s+song|nhiều\s+chiều)"
)
_KHONG_CO_KHONG_GIAN_MODIFIER_RE = re.compile(
    r"^\s+(?:phi\s+euclid|đa\s+chiều|da\s+chieu|nhiều\s+chiều|nhieu\s+chieu|4\s+chiều|5\s+chiều|phân\s+mảnh|phan\s+manh|phi\s+tuyến|phi\s+tuyen|non-euclidean|fractal|hyperbolic)"
)


def _contains_unnegated_marker(text: str, marker: str) -> bool:
    if not text or not marker or marker not in text:
        return False
    if marker.startswith(("không ", "khong ", "no ", "no_")):
        if marker == "no time":
            for m in re.finditer(re.escape(marker), text):
                if not _NO_TIME_MODIFIER_RE.match(text[m.end() : m.end() + 32]):
                    return True
            return False
        if marker in ("không có thời gian", "khong co thoi gian"):
            for m in re.finditer(re.escape(marker), text):
                if not _KHONG_CO_THOI_GIAN_MODIFIER_RE.match(text[m.end() : m.end() + 40]):
                    return True
            return False
        if marker in ("không có không gian", "khong co khong gian"):
            for m in re.finditer(re.escape(marker), text):
                if not _KHONG_CO_KHONG_GIAN_MODIFIER_RE.match(text[m.end() : m.end() + 40]):
                    return True
            return False
        return True
    for m in re.finditer(re.escape(marker), text):
        start = m.start()
        win_start = max(0, start - 96)
        prefix = text[win_start:start]
        neg_m = _ONTOLOGY_NEGATION_PREFIX_RE.search(prefix)
        if neg_m and (
            win_start == 0 or neg_m.start() > 0 or not text[win_start - 1].isalnum()
        ):
            continue
        return True
    return False


def _detect_nonstandard_ontology(ontology: Any) -> list[str]:
    if not isinstance(ontology, dict) or not ontology:
        return []
    ontology = _canonicalize_ontology_schema(ontology)
    triggers: list[str] = []
    if ontology.get("nonlinear") is True or ontology.get("non_linear") is True:
        triggers.append("nonlinear=true")
    standard_defaults = {
        "time": {
            "linear", "standard", "classical", "minimal_default", "default",
            "tuyến tính", "tuyen tinh", "thời gian tuyến tính", "thoi gian tuyen tinh",
            "chuẩn", "chuan", "thông thường", "thong thuong", "bình thường", "binh thuong",
            "mặc định", "mac dinh", "cổ điển", "co dien", "",
        },
        "time_model": {
            "linear", "standard", "classical", "minimal_default", "default",
            "tuyến tính", "tuyen tinh", "thời gian tuyến tính", "thoi gian tuyen tinh",
            "chuẩn", "chuan", "thông thường", "thong thuong", "bình thường", "binh thuong",
            "mặc định", "mac dinh", "cổ điển", "co dien", "",
        },
        "causality": {
            "linear", "standard", "deterministic", "classical", "minimal_default", "default",
            "tuyến tính", "tuyen tinh", "nhân quả thông thường", "nhan qua thong thuong",
            "nhân quả tuyến tính", "nhan qua tuyen tinh", "tất định",
            "chuẩn", "chuan", "thông thường", "thong thuong", "bình thường", "mặc định", "",
        },
        "causality_model": {
            "linear", "standard", "deterministic", "classical", "minimal_default", "default",
            "tuyến tính", "tuyen tinh", "nhân quả thông thường", "nhan qua thong thuong",
            "nhân quả tuyến tính", "nhan qua tuyen tinh", "tất định",
            "chuẩn", "chuan", "thông thường", "thong thuong", "bình thường", "mặc định", "",
        },
        "space": {
            "euclidean", "euclid", "standard", "3d", "3d chuẩn", "không gian 3d",
            "liên tục", "classical", "minimal_default", "default",
            "chuẩn", "chuan", "thông thường", "bình thường", "mặc định", "",
        },
        "space_model": {
            "euclidean", "euclid", "standard", "3d", "3d chuẩn", "không gian 3d",
            "liên tục", "classical", "minimal_default", "default",
            "chuẩn", "chuan", "thông thường", "bình thường", "mặc định", "",
        },
        "identity": {
            "singular", "standard", "unified", "minimal_default", "default",
            "đơn nhất", "don nhat", "cá nhân", "một bản ngã", "thống nhất",
            "chuẩn", "thông thường", "bình thường", "mặc định", "",
        },
        "identity_model": {
            "singular", "standard", "unified", "minimal_default", "default",
            "đơn nhất", "don nhat", "cá nhân", "một bản ngã", "thống nhất",
            "chuẩn", "thông thường", "bình thường", "mặc định", "",
        },
        "memory": {
            "standard", "personal", "individual", "minimal_default", "default",
            "cá nhân", "thông thường", "chuẩn", "mặc định", "",
        },
        "memory_model": {
            "standard", "personal", "individual", "minimal_default", "default",
            "cá nhân", "thông thường", "chuẩn", "mặc định", "",
        },
    }
    nonstandard_axis_markers = (
        "nonlinear", "non-linear", "non_linear", "phi tuyến", "phi tuyen",
        "time_loop", "timeloop", "vòng lặp", "vong lap", "branching", "phân nhánh", "phan nhanh",
        "timeless", "no_time", "no time", "phi thời gian", "phi thoi gian",
        "không có thời gian", "khong co thoi gian", "personal_time", "thời gian cá nhân",
        "retrocausal", "acausal", "phi nhân quả", "đảo ngược", "dao nguoc",
        "multiple_presents", "nhiều hiện tại", "paradox", "nghịch lý",
        "multiverse", "đa vũ trụ", "parallel_time", "cyclic", "tuần hoàn",
        "non-euclidean", "non_euclidean", "noneuclidean", "phi euclid", "hyperbolic", "fractal",
        "4d", "5d", "4 chiều", "đa chiều", "nhiều chiều", "multi_dimensional", "multidimensional",
        "non-3d", "no_space", "không có không gian", "phi không gian",
        "fragmented", "phân mảnh", "collective", "tập thể", "hive", "shared", "chia sẻ",
        "fluid", "biến chuyển", "multiple_selves", "đa bản ngã", "nhiều bản ngã", "vô ngã",
    )
    standard_positive_phrases = {
        "time": (
            "linear", "tuyến tính", "tuyen tinh", "một chiều", "mot chieu",
            "standard", "classical", "normal", "real-world", "real world",
            "đời thực", "doi thuc", "thực tế", "thuc te", "hiện thực",
            "thông thường", "bình thường", "chuẩn", "mặc định", "cổ điển",
            "vật lý hiện đại", "default",
        ),
        "causality": (
            "linear", "tuyến tính", "tuyen tinh", "deterministic", "tất định",
            "standard", "classical", "normal", "real-world", "real world",
            "đời thực", "doi thuc", "thực tế", "thuc te", "hiện thực",
            "thông thường", "bình thường", "chuẩn", "mặc định", "cổ điển",
            "vật lý hiện đại", "nhân quả thông thường", "default",
        ),
        "space": (
            "euclidean", "euclid", "3d", "3 chiều", "3 chieu", "ba chiều", "ba chieu",
            "liên tục", "lien tuc", "standard", "classical", "normal",
            "real-world", "real world", "đời thực", "doi thuc", "thực tế", "thuc te",
            "thông thường", "bình thường", "chuẩn", "mặc định", "cổ điển",
            "vật lý hiện đại", "default",
        ),
        "identity": (
            "singular", "unified", "individual", "personal", "distinct", "separate",
            "đơn nhất", "don nhat", "cá nhân", "ca nhan", "cá thể", "ca the",
            "riêng biệt", "rieng biet", "độc lập", "doc lap", "thống nhất",
            "một bản ngã", "sinh học", "não bộ", "standard", "normal",
            "real-world", "real world", "đời thực", "doi thuc", "thực tế", "thuc te",
            "thông thường", "bình thường", "chuẩn", "mặc định", "default",
        ),
        "memory": (
            "individual", "personal", "isolated", "private", "cá nhân", "ca nhan",
            "cá thể", "ca the", "riêng biệt", "rieng biet", "độc lập", "tách biệt",
            "standard", "normal", "đời thực", "thực tế", "thông thường",
            "bình thường", "chuẩn", "mặc định", "default",
        ),
    }

    def _is_std_axis(axis_group: str, raw_val: str, exact_set: set[str]) -> bool:
        low = unicodedata.normalize("NFC", raw_val.strip()).lower()
        if low in exact_set:
            return True
        if any(_contains_unnegated_marker(low, m) for m in nonstandard_axis_markers):
            return False
        return any(
            _contains_unnegated_marker(low, p)
            for p in standard_positive_phrases.get(axis_group, ())
        )

    axis_groups = {
        "time": "time",
        "time_model": "time",
        "causality": "causality",
        "causality_model": "causality",
        "space": "space",
        "space_model": "space",
        "identity": "identity",
        "identity_model": "identity",
        "memory": "memory",
        "memory_model": "memory",
    }
    for key, std_vals in standard_defaults.items():
        val = ontology.get(key)
        if isinstance(val, str) and not _is_std_axis(axis_groups[key], val, std_vals):
            triggers.append(f"{key}={val}")
        elif isinstance(val, (dict, list)) and val:
            triggers.append(f"{key}=custom")

    # Scan ONLY string values and boolean-True keys (never false-matching key names like nonlinear=false)
    val_texts: list[str] = []
    true_flags: list[str] = []
    skip_keys = {"locked_axes", "inferred_defaults", "note", "notes", "description", "nonlinear", "non_linear"}

    def _walk(node: Any) -> None:
        if isinstance(node, str):
            val_texts.append(unicodedata.normalize("NFC", node).lower())
        elif isinstance(node, dict):
            for k, v in node.items():
                if k in skip_keys:
                    continue
                if isinstance(v, bool):
                    if v is True:
                        true_flags.append(str(k).lower())
                else:
                    _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(ontology)
    nl_kws = (
        "nonlinear",
        "non-linear",
        "non_linear",
        "phi tuyến",
        "phi tuyen",
        "không tuyến tính",
        "khong tuyen tinh",
        "time_loop",
        "timeloop",
        "vòng lặp",
        "vong lap",
        "branching_time",
        "timeless",
        "no_time",
        "phi thời gian",
        "phi thoi gian",
        "không có thời gian",
        "personal_time",
        "thời gian cá nhân",
        "retrocausal",
        "acausal",
        "multiple_presents",
        "nhiều hiện tại",
        "fragmented",
    )
    for fk in true_flags:
        if any(kw in fk for kw in nl_kws) and f"{fk}=true" not in triggers:
            triggers.append(f"{fk}=true")
    for kw in nl_kws:
        if (
            any(_contains_unnegated_marker(t, kw) for t in val_texts)
            and f"keyword:{kw}" not in triggers
        ):
            triggers.append(f"keyword:{kw}")
    return triggers


def _extract_location_maps(
    world_meta: Any,
    entities_raw: list[dict[str, Any]],
    items_raw: list[dict[str, Any]],
) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """Resolve friendly location names and descriptions from world metadata & properties."""
    name_map: dict[str, str] = {}
    details_map: dict[str, dict[str, str]] = {}

    if isinstance(world_meta, dict):
        for container_key in ("locations", "areas", "places", "regions", "zones"):
            container = world_meta.get(container_key)
            if isinstance(container, dict):
                for loc_id, val in container.items():
                    key = str(loc_id).strip()
                    if not key:
                        continue
                    if isinstance(val, dict):
                        label = str(
                            val.get("name") or val.get("title") or val.get("label") or key
                        ).strip()
                        desc = str(val.get("description") or "").strip()
                        name_map[key] = label
                        details_map[key] = {"name": label, "description": desc}
                    elif isinstance(val, str) and val.strip():
                        name_map[key] = val.strip()
                        details_map[key] = {"name": val.strip(), "description": ""}
            elif isinstance(container, list):
                for entry in container:
                    if not isinstance(entry, dict):
                        continue
                    key = str(
                        entry.get("id")
                        or entry.get("location_id")
                        or entry.get("ref")
                        or entry.get("key")
                        or ""
                    ).strip()
                    label = str(
                        entry.get("name") or entry.get("title") or entry.get("label") or ""
                    ).strip()
                    if key and label:
                        desc = str(entry.get("description") or "").strip()
                        name_map[key] = label
                        details_map[key] = {"name": label, "description": desc}

    # Supplement from item properties / entity state when a ref isn't already mapped
    for item in items_raw:
        ref = str(item.get("location_ref") or "").strip()
        props = item.get("properties")
        if ref and ref not in name_map and isinstance(props, dict):
            loc_label = props.get("location_name") or props.get("location")
            if isinstance(loc_label, str) and loc_label.strip() and loc_label.strip() != ref:
                name_map[ref] = loc_label.strip()
                details_map.setdefault(
                    ref, {"name": loc_label.strip(), "description": ""}
                )

    for ent in entities_raw:
        ref = str(ent.get("location_ref") or "").strip()
        st = ent.get("state")
        if ref and ref not in name_map and isinstance(st, dict):
            loc_label = st.get("location_name")
            if isinstance(loc_label, str) and loc_label.strip() and loc_label.strip() != ref:
                name_map[ref] = loc_label.strip()
                details_map.setdefault(
                    ref, {"name": loc_label.strip(), "description": ""}
                )

    return name_map, details_map


def _join_names(entity_ids: list[str], name_map: dict[str, str]) -> str:
    seen: list[str] = []
    for eid in entity_ids:
        label = name_map.get(eid, eid)
        if label not in seen:
            seen.append(label)
    return ", ".join(seen) if seen else "Một thực thể"


def _build_rule_alerts(
    *,
    world: dict[str, Any],
    session: dict[str, Any] | None,
    entities: list[dict[str, Any]],
    entity_name_map: dict[str, str],
    active_rules: list[dict[str, Any]],
    active_threads: list[dict[str, Any]],
    active_permissions: list[dict[str, Any]],
    all_memories: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    alerts: list[dict[str, Any]] = []
    sess = session or {}
    sess_meta = sess.get("session_meta") if isinstance(sess.get("session_meta"), dict) else {}

    if sess.get("mode") == "possessing" and sess.get("possession_mode") == "T1":
        host_id = sess.get("host_entity_id")
        host_name = entity_name_map.get(host_id, "vật chủ") if host_id else "vật chủ"
        alerts.append(
            {
                "code": "T1_META_LOCKED",
                "severity": "medium",
                "title": "Đang nhập thể tầng T1 — Nhập vai cốt lõi",
                "message": (
                    f"Bạn đang đồng hóa hoàn toàn vào {host_name}; kiến thức ngoài đời bị khóa "
                    "và mọi hành động dựa trên hiểu biết thật của vật chủ."
                ),
                "refs": {"host_entity_id": host_id},
            }
        )

    if sess.get("mode") == "possessing" and sess.get("possession_mode") == "T2":
        host_id = sess.get("host_entity_id")
        host_name = entity_name_map.get(host_id, "vật chủ") if host_id else "vật chủ"
        alerts.append(
            {
                "code": "T2_OBSERVER_ACTIVE",
                "severity": "medium",
                "title": "Đang nhập thể tầng T2 — Thực thể Quan sát",
                "message": (
                    f"Bạn mang theo ký ức liên tục xuyên qua các vật chứa khi nhập vào {host_name}; "
                    "khi rời đi, vật chủ sẽ nhận thức rõ mình vừa bị thực thể lạ chiếm xác."
                ),
                "refs": {"host_entity_id": host_id},
            }
        )

    raw_t2_detached = list(sess_meta.get("t2_detached_host_entity_ids") or [])
    if sess_meta.get("last_t2_detached_host_entity_id"):
        last_t2_id = str(sess_meta["last_t2_detached_host_entity_id"])
        if last_t2_id not in raw_t2_detached:
            raw_t2_detached.append(last_t2_id)
    active_ent_ids = {e["entity_id"] for e in entities}
    active_t2_detached = [
        str(eid)
        for eid in raw_t2_detached
        if str(eid) in active_ent_ids
        and not (
            sess.get("mode") == "possessing"
            and sess.get("possession_mode") == "T2"
            and sess.get("host_entity_id") == str(eid)
        )
    ]
    if active_t2_detached:
        detached_t2_names = _join_names(active_t2_detached, entity_name_map)
        alerts.append(
            {
                "code": "T2_HOST_DETACHED_AWARENESS",
                "severity": "medium",
                "title": "Vật chủ T2 nhận thức việc bị chiếm xác",
                "message": (
                    f"{detached_t2_names} nhận thức rõ ràng mình vừa bị một thực thể lạ chiếm xác điều khiển."
                ),
                "refs": {
                    "host_entity_id": active_t2_detached[-1],
                    "host_entity_ids": active_t2_detached,
                },
            }
        )

    t3_entities = [
        e["entity_id"]
        for e in entities
        if isinstance(e.get("state"), dict)
        and (
            e["state"].get("possession_mode") == "T3"
            or e["state"].get("t3_implanted") is True
        )
    ]
    if (
        sess.get("mode") == "possessing" and sess.get("possession_mode") == "T3"
    ) or t3_entities:
        host_id = sess.get("host_entity_id") or (t3_entities[0] if t3_entities else None)
        host_name = entity_name_map.get(host_id, "vật chủ") if host_id else "vật chủ"
        alerts.append(
            {
                "code": "T3_HOST_ACTIVE",
                "severity": "critical",
                "title": "Đang nhập thể tầng T3 — Ký ức Xuyên thấu",
                "message": (
                    f"Ký ức tầng trên của {host_name} đã bị đóng băng tại thời điểm bắt đầu "
                    f"nhập thể. Dù nhận thức được hệ thống, {host_name} tuyệt đối không có quyền "
                    "thực thi lệnh quản trị."
                ),
                "refs": {
                    "host_entity_id": sess.get("host_entity_id"),
                    "implanted_meta_cutoff_revision": sess.get(
                        "implanted_meta_cutoff_revision"
                    ),
                    "flagged_entity_ids": t3_entities,
                },
            }
        )

    t4_entities = [
        e["entity_id"]
        for e in entities
        if isinstance(e.get("state"), dict)
        and e["state"].get("possession_mode") == "T4"
    ]
    if (
        sess.get("mode") == "possessing" and sess.get("possession_mode") == "T4"
    ) or t4_entities:
        host_id = sess.get("host_entity_id") or (t4_entities[0] if t4_entities else None)
        host_name = entity_name_map.get(host_id, "vật chủ") if host_id else "vật chủ"
        alerts.append(
            {
                "code": "T4_POSSESSION_ACTIVE",
                "severity": "high",
                "title": "Đang nhập thể tầng T4 — Đoạt xá vô hình",
                "message": (
                    f"Khi bạn rời khỏi {host_name}, toàn bộ ký ức hình thành trong khoảng thời gian "
                    "nhập thể sẽ bị xóa trắng, nhưng đồ vật và dấu vết vật lý vẫn giữ nguyên."
                ),
                "refs": {
                    "host_entity_id": sess.get("host_entity_id"),
                    "linked_at_revision": sess.get("linked_at_revision"),
                    "flagged_entity_ids": t4_entities,
                },
            }
        )

    t4_erased_counts: dict[str, int] = {}
    for mem in all_memories:
        if (
            mem["visibility_status"] == "erased_by_T4_detach"
            and mem.get("revision_status") == "active"
            and mem["owner_entity_id"] in active_ent_ids
        ):
            eid = mem["owner_entity_id"]
            t4_erased_counts[eid] = t4_erased_counts.get(eid, 0) + 1
    if t4_erased_counts:
        affected_names = _join_names(list(t4_erased_counts.keys()), entity_name_map)
        total_erased = sum(t4_erased_counts.values())
        alerts.append(
            {
                "code": "T4_DETACH_MEMORY_GAP",
                "severity": "high",
                "title": "Có khoảng trống ký ức sau khi tách T4",
                "message": (
                    f"{affected_names} đã quên giai đoạn từng bị nhập thể T4 "
                    f"({total_erased} ký ức bị xóa), nhưng đồ vật và hậu quả vật lý vẫn còn nguyên."
                ),
                "refs": {"erased_memory_counts_by_entity": t4_erased_counts},
            }
        )

    premise_rules = [
        {"rule_id": r["rule_id"], "rule_key": r["rule_key"], "title": r["title"]}
        for r in active_rules
        if r["rule_kind"] == "outchat_premise"
    ]
    linked_premise_tids = {
        str((r.get("scope") or {}).get("_linked_thread_id") or "").strip()
        for r in active_rules
        if r["rule_kind"] == "outchat_premise" and isinstance(r.get("scope"), dict)
    } - {""}
    premise_threads = [
        {"thread_id": t["thread_id"], "title": t["title"]}
        for t in active_threads
        if t["thread_kind"] == "outchat_premise"
    ]
    if premise_rules or premise_threads:
        standalone_premise_threads = [
            t for t in premise_threads if str(t.get("thread_id") or "").strip() not in linked_premise_tids
        ]
        total_premises = len(premise_rules) + len(standalone_premise_threads)
        alerts.append(
            {
                "code": "OUTCHAT_PREMISE_ACTIVE",
                "severity": "high",
                "title": "Có tiền đề định mệnh đang chi phối thế giới",
                "message": (
                    f"Hiện có {total_premises} tiền đề từ tầng Quản trị giữ độ ưu tiên cao nhất "
                    "trong mọi diễn biến cho đến khi bạn thu hồi."
                ),
                "refs": {
                    "premise_rules": premise_rules,
                    "premise_threads": premise_threads,
                },
            }
        )

    nonstandard_triggers = _detect_nonstandard_ontology(world.get("ontology_schema"))
    if nonstandard_triggers:
        alerts.append(
            {
                "code": "NONLINEAR_WORLD_ONTOLOGY",
                "severity": "medium",
                "title": "Thế giới vận hành theo quy luật đặc thù / phi tuyến",
                "message": (
                    "Không gian, thời gian, nhân quả hoặc bản sắc tại đây không tuân theo "
                    "mô hình tuyến tính thông thường."
                ),
                "refs": {"triggers": nonstandard_triggers},
            }
        )

    paradox_holders: dict[str, list[str]] = {}
    for mem in all_memories:
        if mem["is_paradox"]:
            for viewer_id in mem["paradox_visible_to"]:
                if viewer_id in active_ent_ids:
                    paradox_holders.setdefault(viewer_id, []).append(mem["memory_id"])
    if paradox_holders:
        holder_names = _join_names(list(paradox_holders.keys()), entity_name_map)
        alerts.append(
            {
                "code": "PARADOX_MEMORY_ACTIVE",
                "severity": "medium",
                "title": "Ký ức nghịch lý đang tồn tại",
                "message": (
                    f"{holder_names} vẫn lưu giữ ký ức từ một nhánh thực tại đã bị hoàn tác; "
                    "các thực thể khác hoàn toàn không biết điều này."
                ),
                "refs": {"paradox_memories_by_viewer": paradox_holders},
            }
        )

    reality_perms = [
        {
            "permission_id": p["permission_id"],
            "holder_entity_id": p["holder_entity_id"],
            "target_scope": p["target_scope"],
            "domain_scope": p["domain_scope"],
            "conditions": p.get("conditions", ""),
            "limits": p.get("limits", ""),
        }
        for p in active_permissions
        if p["effective_layer"] == "sim_reality_edit_granted"
        and (
            p["holder_entity_id"] == "__observer__"
            or p["holder_entity_id"] in active_ent_ids
        )
    ]
    if reality_perms:
        perm_name_map = {**entity_name_map, "__observer__": "Quan sát viên"}
        holder_names = _join_names(
            [p["holder_entity_id"] for p in reality_perms], perm_name_map
        )
        alerts.append(
            {
                "code": "SIM_REALITY_EDIT_PERMISSION_ACTIVE",
                "severity": "info",
                "title": "Có thực thể giữ quyền sửa đổi luật thế giới",
                "message": (
                    f"{holder_names} được phép thay đổi quy luật thế giới trong phạm vi "
                    "đã cấp ngay trong diễn biến."
                ),
                "refs": {"permissions": reality_perms},
            }
        )

    return alerts


def _summarize_world_row(
    conn: sqlite3.Connection,
    tables: set[str],
    w_row: sqlite3.Row,
    conv_id: str,
) -> dict[str, Any]:
    """Build a compact read-only summary for one world row inside a session DB."""
    world_id = str(w_row["world_id"])

    sess_row = None
    host_id: str | None = None
    host_name: str | None = None
    if "user_session_state" in tables:
        sess_row = conn.execute(
            "SELECT mode, possession_mode, host_entity_id FROM user_session_state WHERE world_id = ?",
            (world_id,),
        ).fetchone()
        if sess_row is not None and sess_row["host_entity_id"]:
            host_id = str(sess_row["host_entity_id"])
            if "entities" in tables:
                h_row = conn.execute(
                    "SELECT name FROM entities WHERE world_id = ? AND entity_id = ?",
                    (world_id, host_id),
                ).fetchone()
                if h_row is not None:
                    host_name = str(h_row["name"])

    entity_count = 0
    if "entities" in tables:
        entity_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM entities WHERE world_id = ? AND status NOT IN ('pruned_by_rollback', 'deleted')",
                (world_id,),
            ).fetchone()[0]
        )

    active_rule_count = 0
    if "world_rules" in tables:
        active_rule_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM world_rules WHERE world_id = ? AND status = 'active'",
                (world_id,),
            ).fetchone()[0]
        )

    raw_wm = _safe_json_loads(w_row["metadata_json"], {})
    r_floor = (
        int(raw_wm["_reset_floor_seq"])
        if isinstance(raw_wm, dict)
        and isinstance(raw_wm.get("_reset_floor_seq"), int)
        and not isinstance(raw_wm.get("_reset_floor_seq"), bool)
        and raw_wm["_reset_floor_seq"] > 0
        else 0
    )

    revision_count = 0
    pruned_revision_count = 0
    if "revisions" in tables:
        rev_stats = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'pruned_branch' THEN 1 ELSE 0 END) AS pruned
            FROM revisions WHERE world_id = ? AND seq_no >= ?
            """,
            (world_id, r_floor),
        ).fetchone()
        revision_count = int(rev_stats["total"] or 0)
        pruned_revision_count = int(rev_stats["pruned"] or 0)

    memory_count = 0
    if "memories_and_knowledge" in tables:
        if "revisions" in tables and "entities" in tables:
            m_rows_sum = conn.execute(
                """
                SELECT m.tags_json
                FROM memories_and_knowledge m
                LEFT JOIN revisions r ON r.revision_id = m.created_at_revision
                LEFT JOIN entities e ON e.entity_id = m.owner_entity_id AND e.world_id = m.world_id
                WHERE m.world_id = ?
                  AND COALESCE(r.seq_no, 0) >= ?
                  AND (e.status IS NULL OR e.status != 'deleted')
                """,
                (world_id, r_floor),
            ).fetchall()
            for mr in m_rows_sum:
                m_tags = _safe_json_loads(mr["tags_json"], [])
                if not (isinstance(m_tags, list) and any(str(t) == "__erased__" for t in m_tags)):
                    memory_count += 1
        else:
            memory_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM memories_and_knowledge WHERE world_id = ?",
                    (world_id,),
                ).fetchone()[0]
            )

    audit_count = 0
    if "outchat_audit_log" in tables:
        audit_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM outchat_audit_log WHERE world_id = ?",
                (world_id,),
            ).fetchone()[0]
        )

    active_head = w_row["active_head_revision_id"]
    return {
        "conversation_id": conv_id,
        "db_conversation_id": w_row["conversation_id"],
        "world_id": world_id,
        "name": w_row["name"],
        "description": w_row["description"],
        "active_head_revision": active_head,
        "active_head_revision_id": active_head,
        "active_branch_id": w_row["active_branch_id"],
        "session_mode": sess_row["mode"] if sess_row else None,
        "possession_mode": sess_row["possession_mode"] if sess_row else None,
        "host_entity_id": host_id,
        "host_entity_name": host_name,
        "entity_count": entity_count,
        "active_rule_count": active_rule_count,
        "revision_count": revision_count,
        "pruned_revision_count": pruned_revision_count,
        "memory_count": memory_count,
        "audit_count": audit_count,
        "created_at": w_row["created_at"],
        "updated_at": w_row["updated_at"],
    }


def _pick_default_world_row(
    world_rows: list[sqlite3.Row], conv_id: str
) -> sqlite3.Row:
    """Choose the default world inside a session DB when `?world_id` is omitted.

    Prefers the most recently updated world; breaks ties by matching `conversation_id`,
    then earliest `created_at` / `world_id`.
    """
    return sorted(
        world_rows,
        key=lambda r: (
            str(r["updated_at"] or ""),
            1 if str(r["conversation_id"]) == conv_id else 0,
            str(r["created_at"] or ""),
        ),
        reverse=True,
    )[0]


def list_worlds(
    worlds_dir: Path, *, timeout: float = DEFAULT_SQLITE_TIMEOUT
) -> dict[str, Any]:
    """Read-only scan of all `.db` files in `worlds_dir` (multi-world session aware)."""
    worlds_dir = Path(worlds_dir)
    if not worlds_dir.exists() or not worlds_dir.is_dir():
        return {
            "worlds_dir": str(worlds_dir),
            "worlds_dir_exists": False,
            "read_only": True,
            "count": 0,
            "worlds": [],
            "unreadable_files": [],
        }

    worlds: list[dict[str, Any]] = []
    unreadable_files: list[dict[str, str]] = []

    for db_path in sorted(worlds_dir.glob("*.db")):
        if not db_path.is_file():
            continue
        try:
            st = db_path.stat()
            file_mtime = _mtime_to_iso(st.st_mtime)
            file_size = st.st_size
        except OSError as exc:
            unreadable_files.append({"file_name": db_path.name, "error": str(exc)})
            continue

        try:
            with open_readonly_db(db_path, timeout=timeout) as conn:
                tables = {
                    row["name"]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
                if "worlds" not in tables:
                    unreadable_files.append(
                        {
                            "file_name": db_path.name,
                            "error": "Không tìm thấy bảng thế giới trong tệp dữ liệu.",
                        }
                    )
                    continue

                all_w_rows = conn.execute(
                    "SELECT * FROM worlds ORDER BY created_at ASC, world_id ASC"
                ).fetchall()
                if not all_w_rows:
                    unreadable_files.append(
                        {
                            "file_name": db_path.name,
                            "error": "Cơ sở dữ liệu chưa có bản ghi thế giới nào.",
                        }
                    )
                    continue

                conv_id = db_path.stem
                worlds_in_session = [
                    _summarize_world_row(conn, tables, row, conv_id)
                    for row in all_w_rows
                ]
                default_row = _pick_default_world_row(all_w_rows, conv_id)
                default_summary = next(
                    item
                    for item in worlds_in_session
                    if item["world_id"] == default_row["world_id"]
                )
                latest_updated = max(
                    (str(item.get("updated_at") or "") for item in worlds_in_session),
                    default="",
                )

                worlds.append(
                    {
                        **default_summary,
                        "updated_at": latest_updated or default_summary["updated_at"],
                        "world_count": len(worlds_in_session),
                        "worlds_in_session": worlds_in_session,
                        "file_name": db_path.name,
                        "file_size_bytes": file_size,
                        "file_mtime": file_mtime,
                    }
                )
        except (sqlite3.Error, OSError) as exc:
            unreadable_files.append({"file_name": db_path.name, "error": str(exc)})

    worlds.sort(
        key=lambda item: (item.get("updated_at") or "", item.get("file_mtime") or ""),
        reverse=True,
    )
    return {
        "worlds_dir": str(worlds_dir),
        "worlds_dir_exists": True,
        "read_only": True,
        "count": len(worlds),
        "worlds": worlds,
        "unreadable_files": unreadable_files,
    }


def load_world_snapshot(
    worlds_dir: Path,
    conversation_id: str,
    *,
    world_id: str | None = None,
    owner_entity_id: str | None = None,
    memory_status: str | None = None,
    timeout: float = DEFAULT_SQLITE_TIMEOUT,
) -> dict[str, Any]:
    """Load the full read-only structured state of a single world within a session DB."""
    conv_id = validate_conversation_id(conversation_id)
    requested_world_id = validate_world_id(world_id) if world_id is not None else None
    if memory_status is not None and memory_status not in VALID_MEMORY_STATUS_FILTERS:
        raise ViewerError(
            HTTPStatus.BAD_REQUEST,
            "INVALID_MEMORY_STATUS",
            f"Trạng thái ký ức không hợp lệ: {memory_status!r}.",
        )

    worlds_root = Path(worlds_dir).resolve()
    db_path = (worlds_root / f"{conv_id}.db").resolve()
    if db_path.parent != worlds_root:
        raise ViewerError(
            HTTPStatus.BAD_REQUEST,
            "INVALID_PATH",
            "Đường dẫn cơ sở dữ liệu vượt ngoài thư mục data/worlds/.",
        )
    if not db_path.is_file():
        raise ViewerError(
            HTTPStatus.NOT_FOUND,
            "WORLD_NOT_FOUND",
            f"Không tìm thấy tệp phiên chơi '{conv_id}.db'.",
        )

    try:
        with open_readonly_db(db_path, timeout=timeout) as conn:
            tables = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            if "worlds" not in tables:
                raise ViewerError(
                    HTTPStatus.NOT_FOUND,
                    "WORLD_RECORD_MISSING",
                    f"Tệp '{conv_id}.db' chưa có bảng worlds.",
                )

            all_w_rows = conn.execute(
                "SELECT * FROM worlds ORDER BY created_at ASC, world_id ASC"
            ).fetchall()
            if not all_w_rows:
                raise ViewerError(
                    HTTPStatus.NOT_FOUND,
                    "WORLD_RECORD_MISSING",
                    f"Tệp '{conv_id}.db' chưa có bản ghi thế giới nào.",
                )

            if requested_world_id is not None:
                w_row = next(
                    (r for r in all_w_rows if str(r["world_id"]) == requested_world_id),
                    None,
                )
                if w_row is None:
                    raise ViewerError(
                        HTTPStatus.NOT_FOUND,
                        "WORLD_ID_NOT_FOUND",
                        f"Không tìm thấy thế giới / vũ trụ '{requested_world_id}' trong phiên này.",
                    )
            else:
                w_row = _pick_default_world_row(all_w_rows, conv_id)

            w = dict(w_row)
            selected_world_id = str(w["world_id"])
            active_head = w["active_head_revision_id"]

            worlds_in_session = []
            for row in all_w_rows:
                summary = _summarize_world_row(conn, tables, row, conv_id)
                summary["is_selected"] = summary["world_id"] == selected_world_id
                worlds_in_session.append(summary)

            raw_world_meta = _safe_json_loads(w["metadata_json"], {})
            if not isinstance(raw_world_meta, dict):
                raw_world_meta = {}
            reset_floor_seq = (
                int(raw_world_meta["_reset_floor_seq"])
                if isinstance(raw_world_meta.get("_reset_floor_seq"), int)
                and not isinstance(raw_world_meta.get("_reset_floor_seq"), bool)
                and raw_world_meta["_reset_floor_seq"] > 0
                else 0
            )
            world_meta = {
                k: v for k, v in raw_world_meta.items() if k != "_reset_floor_seq"
            }
            ont_schema_obj = _canonicalize_ontology_schema(
                _safe_json_loads(w["ontology_schema_json"], {})
            )
            _norm_ax = _norm_ontology_axis
            _locked_norm = {
                _norm_ax(x)
                for x in (ont_schema_obj.get("locked_axes") if isinstance(ont_schema_obj.get("locked_axes"), list) else [])
                if isinstance(x, str) and x.strip()
            }
            _inferred_norm = {
                _norm_ax(x)
                for x in (ont_schema_obj.get("inferred_defaults") if isinstance(ont_schema_obj.get("inferred_defaults"), list) else [])
                if isinstance(x, str) and x.strip()
            }
            ont_axis_authority: dict[str, str] = {}
            for _ax in sorted(_locked_norm):
                ont_axis_authority[_ax] = "locked_outchat"
            for _ax in sorted(_inferred_norm):
                ont_axis_authority.setdefault(_ax, "inferred_default")
            for _k, _v in ont_schema_obj.items():
                if _k in ("locked_axes", "inferred_defaults", "note", "notes", "description"):
                    continue
                _ax = _norm_ax(_k)
                if _ax in _locked_norm:
                    ont_axis_authority[_ax] = "locked_outchat"
                elif _ax in _inferred_norm or (
                    isinstance(_v, str) and _v.strip().lower() in ("", "minimal_default")
                ):
                    ont_axis_authority[_ax] = "inferred_default"
                else:
                    ont_axis_authority[_ax] = "locked_outchat"

            world_info = {
                "world_id": selected_world_id,
                "conversation_id": w["conversation_id"],
                "name": w["name"],
                "description": w["description"],
                "ontology_schema": ont_schema_obj,
                "ontology_axis_authority": ont_axis_authority,
                "active_head_revision": active_head,
                "active_head_revision_id": active_head,
                "active_branch_id": w["active_branch_id"],
                "snapshot_interval": w["snapshot_interval"],
                "metadata": world_meta,
                "created_at": w["created_at"],
                "updated_at": w["updated_at"],
            }

            # 1. Entities (active & pruned_by_rollback)
            ent_rows = conn.execute(
                "SELECT * FROM entities WHERE world_id = ? ORDER BY name ASC, entity_id ASC",
                (selected_world_id,),
            ).fetchall()
            entity_name_map: dict[str, str] = {}
            entities_raw: list[dict[str, Any]] = []
            for r in ent_rows:
                rd = dict(r)
                entity_name_map[rd["entity_id"]] = rd["name"]
                entities_raw.append(
                    {
                        "entity_id": rd["entity_id"],
                        "name": rd["name"],
                        "entity_kind": rd["entity_kind"],
                        "parent_identity_id": rd["parent_identity_id"],
                        "status": rd["status"],
                        "location_ref": rd["location_ref"],
                        "state": _safe_json_loads(rd["state_json"], {}),
                        "created_at_revision": rd["created_at_revision"],
                        "updated_at_revision": rd["updated_at_revision"],
                        "created_at": rd["created_at"],
                        "updated_at": rd["updated_at"],
                    }
                )

            # 2. User session state (current mode & T1-T4)
            sess_row = conn.execute(
                "SELECT * FROM user_session_state WHERE world_id = ?",
                (selected_world_id,),
            ).fetchone()
            user_session_state: dict[str, Any] | None = None
            if sess_row is not None:
                sd = dict(sess_row)
                host_id = sd["host_entity_id"]
                user_session_state = {
                    "session_id": sd["session_id"],
                    "mode": sd["mode"],
                    "host_entity_id": host_id,
                    "host_entity_name": entity_name_map.get(host_id) if host_id else None,
                    "possession_mode": sd["possession_mode"],
                    "linked_at_revision": sd["linked_at_revision"],
                    "implanted_meta_cutoff_revision": sd["implanted_meta_cutoff_revision"],
                    "detached_at_revision": sd["detached_at_revision"],
                    "session_meta": _safe_json_loads(sd["session_meta_json"], {}),
                    "updated_at_revision": sd["updated_at_revision"],
                    "updated_at": sd["updated_at"],
                }

            # 3. Revisions & tree structure
            rev_rows = conn.execute(
                "SELECT * FROM revisions WHERE world_id = ? ORDER BY seq_no ASC",
                (selected_world_id,),
            ).fetchall()
            rev_by_id: dict[str, dict[str, Any]] = {}
            children_map: dict[str, list[str]] = {}
            for r in rev_rows:
                rd = dict(r)
                rid = rd["revision_id"]
                pid = rd["parent_revision_id"]
                rev_by_id[rid] = rd
                if pid is not None:
                    children_map.setdefault(pid, []).append(rid)

            # Determine active ancestor chain starting from active_head_revision_id
            active_chain_ids: set[str] = set()
            cur_id = active_head
            guard = 0
            while cur_id and cur_id in rev_by_id and guard <= len(rev_by_id):
                active_chain_ids.add(cur_id)
                cur_id = rev_by_id[cur_id]["parent_revision_id"]
                guard += 1

            # Compute depth for each revision
            depth_map: dict[str, int] = {}

            def _get_depth(rid: str) -> int:
                if rid in depth_map:
                    return depth_map[rid]
                seen: set[str] = set()
                chain: list[str] = []
                node: str | None = rid
                while node and node in rev_by_id and node not in depth_map and node not in seen:
                    seen.add(node)
                    chain.append(node)
                    node = rev_by_id[node]["parent_revision_id"]
                base = depth_map[node] + 1 if node in depth_map else 0
                for idx, item_id in enumerate(reversed(chain)):
                    depth_map[item_id] = base + idx
                return depth_map.get(rid, 0)

            for rid in rev_by_id:
                _get_depth(rid)

            # 4. Items & resources (loaded before location map so properties can aid location names)
            entity_loc_map = {
                str(e["entity_id"]): str(e.get("location_ref") or "")
                for e in entities_raw
            }
            item_rows = conn.execute(
                "SELECT * FROM items_and_resources WHERE world_id = ? AND operational_state != 'deleted' ORDER BY name ASC, item_id ASC",
                (selected_world_id,),
            ).fetchall()
            items_and_resources: list[dict[str, Any]] = []
            items_by_holder: dict[str, list[dict[str, Any]]] = {}
            for r in item_rows:
                itd = dict(r)
                holder = itd["owner_or_holder"]
                holder_loc_ref = entity_loc_map.get(holder, "") if holder else ""
                item = {
                    "item_id": itd["item_id"],
                    "name": itd["name"],
                    "item_kind": itd["item_kind"],
                    "owner_or_holder": holder,
                    "owner_or_holder_name": entity_name_map.get(holder, holder)
                    if holder
                    else None,
                    "holder_location_ref": holder_loc_ref,
                    "location_ref": itd["location_ref"],
                    "operational_state": itd["operational_state"],
                    "quantity": itd["quantity"],
                    "access_conditions": itd["access_conditions"],
                    "cost_or_depletion": itd["cost_or_depletion"],
                    "properties": _safe_json_loads(itd["properties_json"], {}),
                    "created_at_revision": itd["created_at_revision"],
                    "updated_at_revision": itd["updated_at_revision"],
                    "created_at": itd["created_at"],
                    "updated_at": itd["updated_at"],
                }
                items_and_resources.append(item)
                if holder:
                    items_by_holder.setdefault(holder, []).append(item)

            location_name_map, location_details_map = _extract_location_maps(
                world_meta, entities_raw, items_and_resources
            )

            # 5. Events grouped by revision (plus recent active events)
            evt_rows = conn.execute(
                """
                SELECT e.*, r.seq_no AS revision_seq_no, r.status AS revision_status
                FROM sim_events e
                LEFT JOIN revisions r ON r.revision_id = e.revision_id
                WHERE e.world_id = ?
                ORDER BY COALESCE(r.seq_no, 0) ASC, e.created_at ASC
                """,
                (selected_world_id,),
            ).fetchall()
            events_by_rev: dict[str, list[dict[str, Any]]] = {}
            active_events: list[dict[str, Any]] = []
            for r in evt_rows:
                ed = dict(r)
                actor_ids = _safe_json_loads(ed["actor_entity_ids_json"], [])
                loc_ref = ed["location_ref"]
                raw_ev_det = _safe_json_loads(ed["details_json"], {})
                ev_det = dict(raw_ev_det) if isinstance(raw_ev_det, dict) else {}
                ev_vis_scope = ev_det.pop("_visibility_scope", None)
                ev_witness_ids = ev_det.pop("_witness_entity_ids", None)
                formatted_evt = {
                    "event_id": ed["event_id"],
                    "revision_id": ed["revision_id"],
                    "revision_seq_no": ed["revision_seq_no"],
                    "revision_status": ed["revision_status"],
                    "event_type": ed["event_type"],
                    "summary": ed["summary"],
                    "details": ev_det,
                    "actor_entity_ids": actor_ids,
                    "actor_entity_names": [
                        entity_name_map.get(aid, aid) for aid in actor_ids
                    ],
                    "location_ref": loc_ref,
                    "location_name": location_name_map.get(loc_ref, loc_ref)
                    if loc_ref
                    else "",
                    "cause_source": ed["cause_source"],
                    "created_at": ed["created_at"],
                }
                if ev_vis_scope is not None:
                    formatted_evt["visibility_scope"] = ev_vis_scope
                if isinstance(ev_witness_ids, list):
                    formatted_evt["witness_entity_ids"] = ev_witness_ids
                    formatted_evt["witness_entity_names"] = [
                        entity_name_map.get(wid, wid) for wid in ev_witness_ids
                    ]
                ev_seq = ed["revision_seq_no"]
                if reset_floor_seq > 0 and (
                    ev_seq is None or int(ev_seq) < reset_floor_seq
                ):
                    continue
                events_by_rev.setdefault(ed["revision_id"], []).append(formatted_evt)
                if ed["revision_status"] == "active":
                    active_events.append(formatted_evt)

            # 6. Permissions (loaded before rules so rule amendments can resolve holder name)
            perm_rows = conn.execute(
                """
                SELECT * FROM permissions
                WHERE world_id = ?
                ORDER BY
                    CASE status WHEN 'active' THEN 0 ELSE 1 END ASC,
                    holder_entity_id ASC,
                    permission_id ASC
                """,
                (selected_world_id,),
            ).fetchall()
            unlock_perm_ids: set[str] = set()
            if user_session_state and isinstance(user_session_state.get("session_meta"), dict):
                raw_u = user_session_state["session_meta"].get("_unlock_capable_permission_ids")
                if isinstance(raw_u, list):
                    unlock_perm_ids = {str(x) for x in raw_u if isinstance(x, str)}
            permissions: list[dict[str, Any]] = []
            perms_by_holder: dict[str, list[dict[str, Any]]] = {}
            perm_by_id: dict[str, dict[str, Any]] = {}
            for r in perm_rows:
                pd = dict(r)
                item = {
                    "permission_id": pd["permission_id"],
                    "holder_entity_id": pd["holder_entity_id"],
                    "holder_entity_name": entity_name_map.get(
                        pd["holder_entity_id"], pd["holder_entity_id"]
                    ),
                    "target_scope": pd["target_scope"],
                    "domain_scope": pd["domain_scope"],
                    "conditions": pd["conditions"],
                    "limits": pd["limits"],
                    "effective_layer": pd["effective_layer"],
                    "status": pd["status"],
                    "can_unlock_outchat_locks": pd["permission_id"] in unlock_perm_ids,
                    "granted_at_revision": pd["granted_at_revision"],
                    "updated_at_revision": pd["updated_at_revision"],
                    "created_at": pd["created_at"],
                    "updated_at": pd["updated_at"],
                }
                permissions.append(item)
                perm_by_id[pd["permission_id"]] = item
                perms_by_holder.setdefault(pd["holder_entity_id"], []).append(item)
            if user_session_state and isinstance(user_session_state.get("session_meta"), dict):
                obs_perms = user_session_state["session_meta"].get("observer_permissions")
                if isinstance(obs_perms, list):
                    for op in obs_perms:
                        if not isinstance(op, dict):
                            continue
                        obs_pid = str(op.get("permission_id") or "")
                        obs_item = {
                            "permission_id": obs_pid,
                            "holder_entity_id": "__observer__",
                            "holder_entity_name": "Quan sát viên",
                            "target_scope": op.get("target_scope", "*"),
                            "domain_scope": op.get("domain_scope", "*"),
                            "conditions": op.get("conditions", ""),
                            "limits": op.get("limits", ""),
                            "effective_layer": op.get("effective_layer", "sim_only"),
                            "status": op.get("status", "active"),
                            "can_unlock_outchat_locks": obs_pid in unlock_perm_ids,
                            "granted_at_revision": op.get("granted_at_revision", ""),
                            "updated_at_revision": op.get("updated_at_revision", ""),
                            "created_at": op.get("created_at", ""),
                            "updated_at": op.get("updated_at", ""),
                        }
                        permissions.append(obs_item)
                        if obs_item["permission_id"]:
                            perm_by_id[obs_item["permission_id"]] = obs_item
            active_permissions = [p for p in permissions if p["status"] == "active"]

            # 7. World rules (active & historical)
            rule_rows = conn.execute(
                """
                SELECT * FROM world_rules
                WHERE world_id = ?
                ORDER BY
                    CASE status WHEN 'active' THEN 0 WHEN 'superseded' THEN 1 ELSE 2 END ASC,
                    priority_tier ASC,
                    rule_version DESC,
                    created_at DESC
                """,
                (selected_world_id,),
            ).fetchall()
            world_rules: list[dict[str, Any]] = []
            rule_title_map: dict[str, str] = {}
            for r in rule_rows:
                rd = dict(r)
                perm_ref = perm_by_id.get(rd["granted_by_permission_id"] or "")
                rule_item = {
                    "rule_id": rd["rule_id"],
                    "rule_key": rd["rule_key"],
                    "rule_version": rd["rule_version"],
                    "priority_tier": rd["priority_tier"],
                    "rule_kind": rd["rule_kind"],
                    "title": rd["title"],
                    "content": rd["content"],
                    "scope": _safe_json_loads(rd["scope_json"], {}),
                    "status": rd["status"],
                    "supersedes_rule_id": rd["supersedes_rule_id"],
                    "granted_by_permission_id": rd["granted_by_permission_id"],
                    "granted_by_entity_name": perm_ref["holder_entity_name"]
                    if perm_ref
                    else None,
                    "created_at_revision": rd["created_at_revision"],
                    "updated_at_revision": rd["updated_at_revision"],
                    "created_at": rd["created_at"],
                    "updated_at": rd["updated_at"],
                }
                world_rules.append(rule_item)
                rule_title_map.setdefault(rd["rule_id"], rd["title"])
                rule_title_map.setdefault(rd["rule_key"], rd["title"])
                rule_title_map.setdefault(f"rule:{rd['rule_key']}", rd["title"])
                rule_title_map.setdefault(f"rule:{rd['rule_id']}", rd["title"])
            active_rules = [r for r in world_rules if r["status"] == "active"]

            # 8. Relationships
            rel_rows = conn.execute(
                """
                SELECT * FROM relationships
                WHERE world_id = ?
                ORDER BY
                    CASE status WHEN 'active' THEN 0 ELSE 1 END ASC,
                    relationship_id ASC
                """,
                (selected_world_id,),
            ).fetchall()
            relationships: list[dict[str, Any]] = []
            rel_out_map: dict[str, list[dict[str, Any]]] = {}
            rel_in_map: dict[str, list[dict[str, Any]]] = {}
            for r in rel_rows:
                reld = dict(r)
                rel_item = {
                    "relationship_id": reld["relationship_id"],
                    "from_entity_id": reld["from_entity_id"],
                    "from_entity_name": entity_name_map.get(
                        reld["from_entity_id"], reld["from_entity_id"]
                    ),
                    "to_entity_id": reld["to_entity_id"],
                    "to_entity_name": entity_name_map.get(
                        reld["to_entity_id"], reld["to_entity_id"]
                    ),
                    "relation_type": reld["relation_type"],
                    "strength": reld["strength"],
                    "details": _safe_json_loads(reld["details_json"], {}),
                    "status": reld["status"],
                    "created_at_revision": reld["created_at_revision"],
                    "updated_at_revision": reld["updated_at_revision"],
                }
                relationships.append(rel_item)
                rel_out_map.setdefault(reld["from_entity_id"], []).append(rel_item)
                rel_in_map.setdefault(reld["to_entity_id"], []).append(rel_item)

            # 9. Threads
            thread_rows = conn.execute(
                """
                SELECT * FROM active_threads
                WHERE world_id = ?
                ORDER BY
                    CASE status WHEN 'active' THEN 0 WHEN 'resolved' THEN 1 ELSE 2 END ASC,
                    priority ASC,
                    created_at ASC
                """,
                (selected_world_id,),
            ).fetchall()
            all_threads: list[dict[str, Any]] = []
            for r in thread_rows:
                td = dict(r)
                rel_eids = _safe_json_loads(td["related_entity_ids_json"], [])
                all_threads.append(
                    {
                        "thread_id": td["thread_id"],
                        "thread_kind": td["thread_kind"],
                        "title": td["title"],
                        "description": td["description"],
                        "related_entity_ids": rel_eids,
                        "related_entity_names": [
                            entity_name_map.get(eid, eid) for eid in rel_eids
                        ],
                        "priority": td["priority"],
                        "due_trigger": td["due_trigger"],
                        "status": td["status"],
                        "created_at_revision": td["created_at_revision"],
                        "updated_at_revision": td["updated_at_revision"],
                        "created_at": td["created_at"],
                        "updated_at": td["updated_at"],
                    }
                )
            active_threads = [t for t in all_threads if t["status"] == "active"]

            # 10. Memories & knowledge (with T3 cutoff, T4 detach, rollback & paradox tags)
            t3_cutoff_by_entity: dict[str, int] = {}
            for ent in entities_raw:
                st = ent.get("state")
                if isinstance(st, dict) and (
                    st.get("t3_implanted") is True or st.get("possession_mode") == "T3"
                ):
                    c_rev = st.get("t3_implanted_meta_cutoff_revision") or st.get(
                        "implanted_meta_cutoff_revision"
                    )
                    if isinstance(c_rev, str) and c_rev in rev_by_id:
                        t3_cutoff_by_entity[ent["entity_id"]] = int(
                            rev_by_id[c_rev]["seq_no"]
                        )
            if (
                user_session_state
                and user_session_state["mode"] == "possessing"
                and user_session_state["possession_mode"] == "T3"
                and user_session_state["host_entity_id"]
            ):
                cutoff_rev = user_session_state.get("implanted_meta_cutoff_revision")
                if cutoff_rev and cutoff_rev in rev_by_id:
                    t3_cutoff_by_entity[user_session_state["host_entity_id"]] = int(
                        rev_by_id[cutoff_rev]["seq_no"]
                    )

            active_t1_host_id = (
                str(user_session_state["host_entity_id"])
                if user_session_state
                and user_session_state["mode"] == "possessing"
                and user_session_state["possession_mode"] == "T1"
                and user_session_state.get("host_entity_id")
                else None
            )

            mem_rows = conn.execute(
                """
                SELECT
                    m.*,
                    r.seq_no AS revision_seq_no,
                    r.status AS revision_status,
                    r.branch_id AS revision_branch_id
                FROM memories_and_knowledge m
                LEFT JOIN revisions r ON r.revision_id = m.created_at_revision
                WHERE m.world_id = ?
                ORDER BY COALESCE(r.seq_no, 0) DESC, m.created_at DESC, m.rowid DESC
                """,
                (selected_world_id,),
            ).fetchall()

            all_memories: list[dict[str, Any]] = []
            mem_counts_by_rev: dict[str, int] = {}
            mem_counts_by_owner: dict[str, dict[str, int]] = {}
            paradox_memories_by_viewer: dict[str, list[dict[str, Any]]] = {}

            for r in mem_rows:
                md = dict(r)
                tags = _safe_json_loads(md["tags_json"], [])
                rev_seq = md["revision_seq_no"]
                if reset_floor_seq > 0 and (
                    rev_seq is None or int(rev_seq) < reset_floor_seq
                ):
                    continue
                if isinstance(tags, list) and any(str(t) == "__erased__" for t in tags):
                    continue
                paradox_to = _safe_json_loads(md["paradox_visible_to_json"], [])
                vis = md["visibility_status"]
                ep = md["epistemic_status"]

                src_lower = str(md["source_basis"] or "").strip().lower()
                is_meta = (
                    isinstance(tags, list)
                    and any(str(t).strip().lower() == "meta" for t in tags)
                ) or (
                    src_lower in {
                        "meta",
                        "outchat_meta",
                        "system_meta",
                        "t3_implanted_meta",
                        "outchat_command_execution",
                        "outchat_execution",
                    }
                    or "meta" in src_lower
                )
                is_t3_implant_tag = (
                    isinstance(tags, list)
                    and any(str(t).strip().lower() == "t3_implanted" for t in tags)
                ) or src_lower in {"t3_implanted", "t3_implanted_meta"}
                effective_paradox_to: list[str] = []
                if isinstance(paradox_to, list):
                    for viewer_id in paradox_to:
                        vid_s = str(viewer_id)
                        if is_meta:
                            v_t3_cut = t3_cutoff_by_entity.get(vid_s)
                            if active_t1_host_id is not None and vid_s == active_t1_host_id:
                                is_own_t3_imp = (
                                    v_t3_cut is not None
                                    and str(md["owner_entity_id"]) == vid_s
                                    and is_t3_implant_tag
                                    and rev_seq is not None
                                    and int(rev_seq) <= v_t3_cut
                                )
                                if not is_own_t3_imp:
                                    continue
                            if (
                                v_t3_cut is not None
                                and rev_seq is not None
                                and int(rev_seq) > v_t3_cut
                            ):
                                continue
                        effective_paradox_to.append(vid_s)
                is_paradox = len(effective_paradox_to) > 0
                status_tags = [vis]
                if is_paradox and "paradox" not in status_tags:
                    status_tags.append("paradox")
                display_status = "paradox" if is_paradox else vis

                owner_t3_cutoff = t3_cutoff_by_entity.get(md["owner_entity_id"])
                t3_hidden = bool(
                    owner_t3_cutoff is not None
                    and vis == "active"
                    and is_meta
                    and rev_seq is not None
                    and int(rev_seq) > owner_t3_cutoff
                )
                owner_own_t3_implant = bool(
                    owner_t3_cutoff is not None
                    and is_t3_implant_tag
                    and rev_seq is not None
                    and int(rev_seq) <= owner_t3_cutoff
                )
                t1_hidden = bool(
                    active_t1_host_id is not None
                    and md["owner_entity_id"] == active_t1_host_id
                    and vis == "active"
                    and is_meta
                    and not owner_own_t3_implant
                )

                mem_item = {
                    "memory_id": md["memory_id"],
                    "owner_entity_id": md["owner_entity_id"],
                    "owner_entity_name": entity_name_map.get(
                        md["owner_entity_id"], md["owner_entity_id"]
                    ),
                    "record_type": md["record_type"],
                    "content": md["content"],
                    "epistemic_status": ep,
                    "source_basis": md["source_basis"],
                    "tags": tags if isinstance(tags, list) else [],
                    "created_at_revision": md["created_at_revision"],
                    "revision_seq_no": rev_seq,
                    "revision_status": md["revision_status"],
                    "revision_branch_id": md["revision_branch_id"],
                    "visibility_status": vis,
                    "display_status": display_status,
                    "status_tags": status_tags,
                    "is_paradox": is_paradox,
                    "paradox_visible_to": effective_paradox_to,
                    "paradox_visible_to_names": [
                        entity_name_map.get(eid, eid)
                        for eid in effective_paradox_to
                    ],
                    "t3_hidden_post_cutoff": t3_hidden,
                    "t1_hidden_meta": t1_hidden,
                    "created_at": md["created_at"],
                    "updated_at": md["updated_at"],
                }
                all_memories.append(mem_item)
                mem_counts_by_rev[md["created_at_revision"]] = (
                    mem_counts_by_rev.get(md["created_at_revision"], 0) + 1
                )

                owner_bucket = mem_counts_by_owner.setdefault(
                    md["owner_entity_id"],
                    {
                        "total": 0,
                        "active": 0,
                        "confirmed": 0,
                        "inferred_or_unverified": 0,
                        "refuted": 0,
                        "erased_by_T4_detach": 0,
                        "pruned_by_rollback": 0,
                        "paradox": 0,
                        "in_auto_window": 0,
                        "outside_auto_window": 0,
                    },
                )
                owner_bucket["total"] += 1
                if vis in owner_bucket:
                    owner_bucket[vis] += 1
                if vis == "active":
                    if ep == "confirmed":
                        owner_bucket["confirmed"] += 1
                    elif ep in ("inferred", "unverified", "unknown"):
                        owner_bucket["inferred_or_unverified"] += 1
                    elif ep == "refuted":
                        owner_bucket["refuted"] += 1
                if is_paradox:
                    owner_bucket["paradox"] += 1
                    for viewer_id in mem_item["paradox_visible_to"]:
                        paradox_memories_by_viewer.setdefault(viewer_id, []).append(
                            mem_item
                        )

            # Mark which active memories sit inside the default 40-memory auto-context window
            # vs outside (requiring FTS5 search_world_records recall) — purely read-only Atlas metadata!
            active_mems_by_owner_desc: dict[str, list[dict[str, Any]]] = {}
            for m in all_memories:
                m["in_auto_context_window"] = False
                if (
                    m["visibility_status"] == "active"
                    and m.get("revision_status") == "active"
                    and not m.get("t3_hidden_post_cutoff")
                    and not m.get("t1_hidden_meta")
                ):
                    active_mems_by_owner_desc.setdefault(m["owner_entity_id"], []).append(m)
            for oid, desc_list in active_mems_by_owner_desc.items():
                asc_list = list(reversed(desc_list))
                in_win_ids = _compute_auto_window_memory_ids(
                    asc_list, limit=DEFAULT_AUTO_MEMORY_WINDOW
                )
                ob = mem_counts_by_owner.get(oid)
                for m in desc_list:
                    in_win = m["memory_id"] in in_win_ids
                    m["in_auto_context_window"] = in_win
                    if ob is not None:
                        if in_win:
                            ob["in_auto_window"] += 1
                        else:
                            ob["outside_auto_window"] += 1

            # Optional query filtering for API callers
            filtered_memories = all_memories
            if owner_entity_id is not None:
                filtered_memories = [
                    m for m in filtered_memories if m["owner_entity_id"] == owner_entity_id
                ]
            if memory_status is not None:
                filtered_memories = [
                    m for m in filtered_memories if memory_status in m["status_tags"]
                ]

            memories_by_owner: dict[str, list[dict[str, Any]]] = {}
            for m in filtered_memories:
                memories_by_owner.setdefault(m["owner_entity_id"], []).append(m)

            memory_summary = {
                "total": len(all_memories),
                "active": sum(1 for m in all_memories if m["visibility_status"] == "active"),
                "confirmed": sum(
                    1
                    for m in all_memories
                    if m["visibility_status"] == "active"
                    and m["epistemic_status"] == "confirmed"
                ),
                "inferred_or_unverified": sum(
                    1
                    for m in all_memories
                    if m["visibility_status"] == "active"
                    and m["epistemic_status"] in ("inferred", "unverified", "unknown")
                ),
                "refuted": sum(
                    1
                    for m in all_memories
                    if m["visibility_status"] == "active"
                    and m["epistemic_status"] == "refuted"
                ),
                "erased_by_T4_detach": sum(
                    1
                    for m in all_memories
                    if m["visibility_status"] == "erased_by_T4_detach"
                ),
                "pruned_by_rollback": sum(
                    1
                    for m in all_memories
                    if m["visibility_status"] == "pruned_by_rollback"
                ),
                "paradox": sum(1 for m in all_memories if m["is_paradox"]),
                "t3_hidden_post_cutoff": sum(
                    1 for m in all_memories if m["t3_hidden_post_cutoff"]
                ),
                "auto_window_limit": DEFAULT_AUTO_MEMORY_WINDOW,
                "in_auto_window": sum(
                    1
                    for m in all_memories
                    if m["visibility_status"] == "active" and m.get("in_auto_context_window")
                ),
                "outside_auto_window": sum(
                    1
                    for m in all_memories
                    if m["visibility_status"] == "active"
                    and m.get("revision_status") == "active"
                    and not m.get("t3_hidden_post_cutoff")
                    and not m.get("in_auto_context_window")
                ),
            }

            # Enrich items with resolved location_name
            for it in items_and_resources:
                loc_ref = it["location_ref"]
                it["location_name"] = (
                    location_name_map.get(loc_ref, loc_ref) if loc_ref else ""
                )

            # Enrich entities now that permissions/items/relationships/memories are ready
            entities: list[dict[str, Any]] = []
            pruned_entities: list[dict[str, Any]] = []
            deleted_entities: list[dict[str, Any]] = []
            for ent in entities_raw:
                eid = ent["entity_id"]
                loc_ref = ent["location_ref"]
                enriched = {
                    **ent,
                    "location_name": location_name_map.get(loc_ref, loc_ref)
                    if loc_ref
                    else "",
                    "parent_identity_name": entity_name_map.get(
                        ent["parent_identity_id"]
                    )
                    if ent["parent_identity_id"]
                    else None,
                    "permissions": perms_by_holder.get(eid, []),
                    "items": items_by_holder.get(eid, []),
                    "relationships_out": rel_out_map.get(eid, []),
                    "relationships_in": rel_in_map.get(eid, []),
                    "memory_counts": mem_counts_by_owner.get(
                        eid,
                        {
                            "total": 0,
                            "active": 0,
                            "confirmed": 0,
                            "inferred_or_unverified": 0,
                            "refuted": 0,
                            "erased_by_T4_detach": 0,
                            "pruned_by_rollback": 0,
                            "paradox": 0,
                            "in_auto_window": 0,
                            "outside_auto_window": 0,
                        },
                    ),
                }
                if ent["status"] == "pruned_by_rollback":
                    pruned_entities.append(enriched)
                elif ent["status"] == "deleted":
                    deleted_entities.append(enriched)
                else:
                    entities.append(enriched)

            # 11. Build formatted revision list with branch tree metadata
            #     (exclude pre-reset_world revisions so Timeline & Quick Search stay clean after reset)
            revisions: list[dict[str, Any]] = []
            branches_seen: set[str] = set()
            for r in rev_rows:
                rd = dict(r)
                if reset_floor_seq > 0 and int(rd["seq_no"]) < reset_floor_seq:
                    continue
                rid = rd["revision_id"]
                payload_meta = _safe_json_loads(rd["payload_json"], {})
                command_type = (
                    payload_meta.get("command_type")
                    if isinstance(payload_meta, dict)
                    else None
                )
                branches_seen.add(rd["branch_id"])
                rev_events = events_by_rev.get(rid, [])
                revisions.append(
                    {
                        "revision_id": rid,
                        "seq_no": rd["seq_no"],
                        "parent_revision_id": rd["parent_revision_id"],
                        "branch_id": rd["branch_id"],
                        "status": rd["status"],
                        "turn_kind": rd["turn_kind"],
                        "summary": rd["summary"],
                        "command_type": command_type,
                        "has_snapshot": rd["snapshot_json"] is not None,
                        "is_active_head": rid == active_head,
                        "is_on_active_chain": rid in active_chain_ids,
                        "children_ids": children_map.get(rid, []),
                        "depth": depth_map.get(rid, 0),
                        "event_count": len(rev_events),
                        "memory_count": mem_counts_by_rev.get(rid, 0),
                        "events": rev_events,
                        "created_at": rd["created_at"],
                    }
                )

            revision_summary = {
                "total": len(revisions),
                "active": sum(1 for rv in revisions if rv["status"] == "active"),
                "pruned_branch": sum(
                    1 for rv in revisions if rv["status"] == "pruned_branch"
                ),
                "branch_count": len(branches_seen),
                "active_head_revision": active_head,
                "active_head_revision_id": active_head,
                "active_branch_id": w["active_branch_id"],
            }

            # 12. Immutable Out-chat audit log
            audit_rows = conn.execute(
                """
                SELECT * FROM outchat_audit_log
                WHERE world_id = ?
                ORDER BY created_at ASC, rowid ASC
                """,
                (selected_world_id,),
            ).fetchall()
            outchat_audit_log = [
                {
                    "audit_id": r["audit_id"],
                    "command_type": r["command_type"],
                    "revision_id": r["revision_id"],
                    "target_revision_id": r["target_revision_id"],
                    "command_payload": _safe_json_loads(r["command_payload_json"], {}),
                    "result_summary": r["result_summary"],
                    "created_at": r["created_at"],
                }
                for r in audit_rows
            ]

            active_rule_alerts = _build_rule_alerts(
                world=world_info,
                session=user_session_state,
                entities=entities,
                entity_name_map=entity_name_map,
                active_rules=active_rules,
                active_threads=active_threads,
                active_permissions=active_permissions,
                all_memories=all_memories,
            )

            return {
                "conversation_id": conv_id,
                "db_file": db_path.name,
                "read_only": True,
                "worlds_in_session": worlds_in_session,
                "world": world_info,
                "user_session_state": user_session_state,
                "active_rule_alerts": active_rule_alerts,
                "active_rules": active_rules,
                "world_rules": world_rules,
                "rule_title_map": rule_title_map,
                "location_name_map": location_name_map,
                "location_details_map": location_details_map,
                "entities": entities,
                "pruned_entities": pruned_entities,
                "deleted_entities": deleted_entities,
                "entity_name_map": entity_name_map,
                "permissions": permissions,
                "items_and_resources": items_and_resources,
                "relationships": relationships,
                "active_threads": active_threads,
                "all_threads": all_threads,
                "memories_and_knowledge": filtered_memories,
                "memories_by_owner": memories_by_owner,
                "paradox_memories_by_viewer": paradox_memories_by_viewer,
                "memory_summary": memory_summary,
                "revisions": revisions,
                "revision_summary": revision_summary,
                "recent_events": active_events[-50:],
                "outchat_audit_log": outchat_audit_log,
                "summary_counts": {
                    "worlds_in_session": len(worlds_in_session),
                    "entities": len(entities),
                    "pruned_entities": len(pruned_entities),
                    "deleted_entities": len(deleted_entities),
                    "active_rules": len(active_rules),
                    "total_rules": len(world_rules),
                    "active_permissions": len(active_permissions),
                    "items": len(items_and_resources),
                    "relationships": len(relationships),
                    "active_threads": len(active_threads),
                    "memories_total": memory_summary["total"],
                    "memories_active": memory_summary["active"],
                    "memories_t4_erased": memory_summary["erased_by_T4_detach"],
                    "memories_pruned": memory_summary["pruned_by_rollback"],
                    "memories_paradox": memory_summary["paradox"],
                    "revisions_total": revision_summary["total"],
                    "revisions_active": revision_summary["active"],
                    "revisions_pruned": revision_summary["pruned_branch"],
                    "audit_entries": len(outchat_audit_log),
                },
            }
    except ViewerError:
        raise
    except sqlite3.OperationalError as exc:
        raise ViewerError(
            HTTPStatus.SERVICE_UNAVAILABLE,
            "SQLITE_READ_ERROR",
            f"Không thể đọc cơ sở dữ liệu '{conv_id}.db' ở chế độ chỉ đọc: {exc}",
        ) from exc
    except sqlite3.DatabaseError as exc:
        raise ViewerError(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            "SQLITE_DATABASE_ERROR",
            f"Cơ sở dữ liệu '{conv_id}.db' không hợp lệ hoặc bị hỏng: {exc}",
        ) from exc


class SimViewerHTTPServer(ThreadingHTTPServer):
    """Loopback-only threaded HTTP server with strict port conflict detection on Windows."""

    allow_reuse_address = False
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        worlds_dir: Path,
        *,
        index_html_path: Path = INDEX_HTML_PATH,
        sqlite_timeout: float = DEFAULT_SQLITE_TIMEOUT,
        quiet: bool = False,
    ) -> None:
        self.worlds_dir = Path(worlds_dir)
        self.index_html_path = Path(index_html_path)
        self.sqlite_timeout = float(sqlite_timeout)
        self.quiet = quiet
        super().__init__(server_address, SimViewerRequestHandler)


class SimViewerRequestHandler(BaseHTTPRequestHandler):
    """Read-only HTTP request handler serving the web UI and JSON APIs."""

    server: SimViewerHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        if not self.server.quiet:
            sys.stderr.write(
                f"[simworld-viewer] {self.address_string()} - {format % args}\n"
            )

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        cache_control: str = "no-store",
        send_body: bool = True,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if send_body and body:
            self.wfile.write(body)

    def _send_json(
        self, status: int, payload: dict[str, Any], *, send_body: bool = True
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(
            status,
            body,
            "application/json; charset=utf-8",
            cache_control="no-store",
            send_body=send_body,
        )

    def _handle_read(self, *, send_body: bool) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            try:
                html_bytes = self.server.index_html_path.read_bytes()
            except OSError as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error_code": "UI_MISSING", "message": f"Không đọc được index.html: {exc}"},
                    send_body=send_body,
                )
                return
            self._send_bytes(
                HTTPStatus.OK,
                html_bytes,
                "text/html; charset=utf-8",
                cache_control="no-cache",
                send_body=send_body,
            )
            return

        if path == "/api/health":
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "read_only": True,
                    "host": self.server.server_address[0],
                    "port": self.server.server_address[1],
                    "worlds_dir": str(self.server.worlds_dir),
                },
                send_body=send_body,
            )
            return

        if path == "/api/worlds":
            payload = list_worlds(
                self.server.worlds_dir, timeout=self.server.sqlite_timeout
            )
            self._send_json(HTTPStatus.OK, payload, send_body=send_body)
            return

        if path.startswith("/api/world/"):
            raw_segment = path[len("/api/world/") :]
            if "/" in raw_segment or not raw_segment:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {
                        "error_code": "INVALID_CONVERSATION_ID",
                        "message": "Đường dẫn phải có dạng /api/world/<conversation_id>.",
                    },
                    send_body=send_body,
                )
                return
            conv_id = urllib.parse.unquote(raw_segment)
            world_id_filter = query.get("world_id", [None])[0] or None
            owner_filter = query.get("owner_entity_id", [None])[0] or None
            status_filter = query.get("memory_status", [None])[0] or None
            try:
                payload = load_world_snapshot(
                    self.server.worlds_dir,
                    conv_id,
                    world_id=world_id_filter,
                    owner_entity_id=owner_filter,
                    memory_status=status_filter,
                    timeout=self.server.sqlite_timeout,
                )
            except ViewerError as exc:
                self._send_json(
                    exc.status,
                    {"error_code": exc.code, "message": exc.message},
                    send_body=send_body,
                )
                return
            self._send_json(HTTPStatus.OK, payload, send_body=send_body)
            return

        self._send_json(
            HTTPStatus.NOT_FOUND,
            {"error_code": "NOT_FOUND", "message": f"Không tìm thấy đường dẫn: {path}"},
            send_body=send_body,
        )

    def do_GET(self) -> None:
        self._handle_read(send_body=True)

    def do_HEAD(self) -> None:
        self._handle_read(send_body=False)

    def _reject_write_method(self) -> None:
        self._send_json(
            HTTPStatus.METHOD_NOT_ALLOWED,
            {
                "error_code": "READ_ONLY_SERVER",
                "message": "Sổ tay Thế giới SimWorld hoạt động ở chế độ tuyệt đối chỉ đọc (chỉ hỗ trợ GET/HEAD).",
            },
        )

    def do_POST(self) -> None:
        self._reject_write_method()

    def do_PUT(self) -> None:
        self._reject_write_method()

    def do_DELETE(self) -> None:
        self._reject_write_method()

    def do_PATCH(self) -> None:
        self._reject_write_method()


def create_server(
    *,
    worlds_dir: Path | str = DEFAULT_WORLDS_DIR,
    host: str = LOCALHOST,
    start_port: int = DEFAULT_PORT,
    max_tries: int = MAX_PORT_SCAN,
    sqlite_timeout: float = DEFAULT_SQLITE_TIMEOUT,
    quiet: bool = False,
) -> tuple[SimViewerHTTPServer, int]:
    """Bind to `host` (default 127.0.0.1) starting at `start_port`, stepping forward on conflict."""
    bind_host = (host or LOCALHOST).strip() or LOCALHOST
    if start_port == 0:
        server = SimViewerHTTPServer(
            (bind_host, 0),
            Path(worlds_dir),
            sqlite_timeout=sqlite_timeout,
            quiet=quiet,
        )
        return server, int(server.server_address[1])

    last_err: OSError | None = None
    for offset in range(max(1, int(max_tries))):
        candidate_port = int(start_port) + offset
        if candidate_port > 65535:
            break
        try:
            server = SimViewerHTTPServer(
                (bind_host, candidate_port),
                Path(worlds_dir),
                sqlite_timeout=sqlite_timeout,
                quiet=quiet,
            )
            return server, candidate_port
        except OSError as exc:
            last_err = exc
            continue
    raise OSError(
        f"Không tìm thấy cổng trống trên {bind_host} từ {start_port}..{start_port + max_tries - 1}: {last_err}"
    )


def _discover_local_ips() -> tuple[list[str], list[str]]:
    """Return (tailscale_ips, lan_ips) for IPv4 addresses on this machine."""
    import ipaddress
    import socket

    tailscale_net = ipaddress.ip_network("100.64.0.0/10")
    candidates: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, family=socket.AF_INET):
            ip = info[4][0]
            if ip:
                candidates.add(ip)
    except OSError:
        pass
    # Kernel route lookups (UDP connect sends zero packets) for default LAN and Tailscale MagicDNS
    for probe_ip, probe_port in (("8.8.8.8", 80), ("100.100.100.100", 53)):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect((probe_ip, probe_port))
                candidates.add(sock.getsockname()[0])
        except OSError:
            pass

    tailscale_ips: list[str] = []
    lan_ips: list[str] = []
    for raw in sorted(candidates):
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError:
            continue
        if addr.is_loopback or addr.is_link_local or addr.is_unspecified:
            continue
        if addr in tailscale_net:
            tailscale_ips.append(raw)
        elif addr.is_private:
            lan_ips.append(raw)
    return tailscale_ips, lan_ips


def _discover_phone_urls(port: int) -> tuple[list[str], list[str]]:
    """Return (tailscale_urls, lan_urls) for IPv4 addresses on this machine."""
    tailscale_ips, lan_ips = _discover_local_ips()
    return (
        [f"http://{ip}:{port}" for ip in tailscale_ips],
        [f"http://{ip}:{port}" for ip in lan_ips],
    )


def _resolve_default_worlds_dir() -> Path:
    env_dir = os.environ.get("SIMWORLD_WORLDS_DIR") or os.environ.get("SIMWORLD_DATA_DIR")
    return Path(env_dir) if env_dir else DEFAULT_WORLDS_DIR


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="SimWorld — Sổ tay Thế giới (chỉ đọc, mặc định lắng nghe cục bộ trên 127.0.0.1)."
    )
    parser.add_argument(
        "--host",
        default=LOCALHOST,
        help=f"Địa chỉ IP lắng nghe (mặc định: {LOCALHOST}; dùng 0.0.0.0 để xem trên điện thoại qua LAN/Tailscale).",
    )
    parser.add_argument(
        "--tailscale-only",
        action="store_true",
        help="Chỉ lắng nghe trên IP Tailscale (100.64.0.0/10), không mở cổng ra Wi-Fi LAN công cộng.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"Cổng bắt đầu lắng nghe (mặc định: {DEFAULT_PORT}).",
    )
    parser.add_argument(
        "--worlds-dir",
        default=str(_resolve_default_worlds_dir()),
        help="Thư mục chứa các tệp data/worlds/*.db.",
    )
    parser.add_argument(
        "--open-browser",
        action="store_true",
        help="Tự động mở trình duyệt mặc định sau khi máy chủ sẵn sàng.",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Ẩn nhật ký truy cập HTTP.",
    )
    args = parser.parse_args(argv)

    worlds_dir = Path(args.worlds_dir)
    if args.tailscale_only:
        ts_ips, _ = _discover_local_ips()
        if not ts_ips:
            sys.stderr.write(
                "[LỖI] Không phát hiện giao diện Tailscale (dải 100.64.0.0/10). "
                "Từ chối tự mở ra 0.0.0.0 để bảo vệ quyền riêng tư; hãy bật Tailscale rồi thử lại.\n"
            )
            return 2
        bind_host = ts_ips[0]
    else:
        bind_host = (args.host or LOCALHOST).strip() or LOCALHOST
    server, bound_port = create_server(
        worlds_dir=worlds_dir,
        host=bind_host,
        start_port=args.port,
        quiet=args.quiet,
    )
    display_host = LOCALHOST if bind_host in ("0.0.0.0", "::") else bind_host
    url = f"http://{display_host}:{bound_port}"

    print("=" * 64)
    print("  SimWorld — Sổ tay Thế giới (Tuyệt đối chỉ đọc)")
    if args.tailscale_only:
        print(f"  Tailscale    : {url} (chỉ mở riêng mạng Tailscale)")
    else:
        print(f"  Địa chỉ PC   : {url}")
    if bind_host in ("0.0.0.0", "::"):
        tailscale_urls, lan_urls = _discover_phone_urls(bound_port)
        print("  --- MỞ TRÊN ĐIỆN THOẠI (LAN / TAILSCALE) ---")
        if tailscale_urls:
            for ts_url in tailscale_urls:
                print(f"  Tailscale    : {ts_url}")
        else:
            print("  Tailscale    : (chưa phát hiện IP dải 100.64.0.0/10)")
        if lan_urls:
            for lan_url in lan_urls:
                print(f"  Wi-Fi (LAN)  : {lan_url}")
        else:
            print("  Wi-Fi (LAN)  : (chưa phát hiện IP nội bộ LAN)")
        print("  Lưu ý mạng   : 0.0.0.0 cho phép máy cùng Wi-Fi đọc; dùng --tailscale-only khi ở Wi-Fi công cộng.")
    print(f"  Thư mục DB   : {worlds_dir}")
    print("  Chế độ SQLite: file:<path>?mode=ro (timeout=2s, query_only=ON)")
    print("  Nhấn Ctrl+C để dừng máy chủ.")
    print("=" * 64)
    sys.stdout.flush()

    if args.open_browser:
        threading.Timer(0.25, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\nĐã dừng máy chủ Sổ tay Thế giới SimWorld.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
