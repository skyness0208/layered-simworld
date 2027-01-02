"""Core SQLite (WAL + FTS5) storage, ACID guardrails, and Git-like revision tree for SimWorld.

One conversation corresponds to one isolated SQLite file:
    data/worlds/<conversation_id>.db

Pure Python stdlib only. No LLM calls, no inference, no prose generation.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import sqlite3
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterator

DB_SCHEMA_VERSION = 1
DEFAULT_WORLDS_DIR = Path(__file__).resolve().parent.parent / "data" / "worlds"
DEFAULT_BACKUPS_DIR = Path(__file__).resolve().parent.parent / "backups"
DEFAULT_MEMORIES_PER_ENTITY_LIMIT = 40
ERASED_MEMORY_TAG = "__erased__"
ERASED_OUTCHAT_TAG = "__erased_outchat__"
ERASED_SIM_TAG = "__erased_sim__"
_INTERNAL_ERASED_TAGS = frozenset(
    {ERASED_MEMORY_TAG, ERASED_OUTCHAT_TAG, ERASED_SIM_TAG}
)
_RESERVED_SYSTEM_MEMORY_TAG_NAMES = frozenset(
    {
        "erased_by_t4_detach",
        "pruned_by_rollback",
        "erased_by_outchat",
        "erased_by_sim",
        "t4_detach_erased",
    }
)


def _is_reserved_sim_memory_tag(tag: Any) -> bool:
    t_str = str(tag).strip()
    if not t_str:
        return False
    return (
        t_str in _INTERNAL_ERASED_TAGS
        or t_str.startswith("_")
        or t_str.lower() in _RESERVED_SYSTEM_MEMORY_TAG_NAMES
    )
INTERNAL_RESET_FLOOR_KEY = "_reset_floor_seq"
INTERNAL_EVENT_VISIBILITY_KEY = "_visibility_scope"
INTERNAL_EVENT_WITNESSES_KEY = "_witness_entity_ids"
VALID_EVENT_VISIBILITY_SCOPES = frozenset(
    {"colocated", "witnesses_only", "public", "outchat_only"}
)

_SAFE_CONV_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_TOKEN_RE = re.compile(r"\w+", re.UNICODE)
_PREFIXED_NUM_TIME_RE = re.compile(r"^\s*([^\d]+?)\s+(-?\d+(?:\.\d+)?)\s*$")
_COMPOUND_PREFIXED_NUM_TIME_RE = re.compile(
    r"^\s*([^\d]+?)\s+(-?\d+(?:\.\d+)?)"
    r"(?:\s*(?:[-–—,|/(]|\s+(?:buổi|sáng|trưa|chiều|tối|đêm|khuya|rạng|lúc|vào|morning|afternoon|evening|night|noon|midnight|at)).*)$",
    re.IGNORECASE,
)
_ISO_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CLOCK_HHMM_RE = re.compile(r"\b(\d{1,2}):(\d{2})(?::(\d{2}))?\b")


def _norm_loc(val: Any) -> str:
    """Case-, whitespace-, and Unicode-NFC-normalized canonical location key."""
    if val is None:
        return ""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", str(val).strip())).casefold()
_UNCERTAIN_SOURCE_BASIS_RE = re.compile(
    r"(?:^|[\s,;:./_(-])(?:"
    r"rumor|rumour|hearsay|gossip|speculat\w*|guess\w*|hypoth\w*|inferred|deduc\w*|unverified|unconfirmed|secondhand|alleged\w*|misheard"
    r"|overheard[_\s-]*partial|partial[_\s-]*overhear|overheard[_\s-]*fragment|fragment[_\s-]*overhear"
    r"|tin\s*đồn|tin\s*don|đồn\s*đại|don\s*dai|đồn\s*thổi|don\s*thoi|đồn\s*rằng|don\s*rang"
    r"|truyền\s*tai|truyen\s*tai|bán\s*tín\s*bán\s*nghi|ban\s*tin\s*ban\s*nghi"
    r"|nghe\s*đồn|nghe\s*don|nghe\s*phong\s*thanh|phong\s*thanh"
    r"|nghe\s*lỏm\s*một\s*phần|nghe\s*lom\s*mot\s*phan|nghe\s*một\s*phần|nghe\s*mot\s*phan"
    r"|nghe\s*lõm\s*bõm|nghe\s*lom\s*bom|nghe\s*nhầm|nghe\s*nham|nghe\s*loáng\s*thoáng|nghe\s*loang\s*thoang"
    r"|suy\s*đoán|suy\s*doan|suy\s*luận|suy\s*luan|phỏng\s*đoán|phong\s*doan|đoán\s*mò|doan\s*mo|đoán|nghi\s*ngờ|nghi\s*ngo"
    r")(?:$|[\s,;:./_)-])",
    re.IGNORECASE,
)


def _reject_internal_underscore_keys(obj: Any, *, context: str, _path: str = "") -> None:
    """Reject AI/user-supplied `_`-prefixed keys inside Sim-chat freeform JSON payloads
    so Sim-chat cannot forge or overwrite internal engine metadata (_acquisition, _visibility_scope, etc.).
    """
    if isinstance(obj, dict):
        for k, v in obj.items():
            ks = str(k)
            cur_path = f"{_path}.{ks}" if _path else ks
            if ks.startswith("_"):
                raise PermissionDeniedError(
                    f"Sim-chat freeform JSON in {context} cannot set internal underscore-prefixed key '{cur_path}'.",
                    details={
                        "context": context,
                        "forbidden_key": cur_path,
                        "rulebook_ref": "luat_nen_goc.txt#L46-L58,L575-L595",
                    },
                )
            _reject_internal_underscore_keys(v, context=context, _path=cur_path)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _reject_internal_underscore_keys(item, context=context, _path=f"{_path}[{idx}]")


def _validate_sim_memory_epistemics(
    *,
    source_basis: str,
    epistemic_status: str,
    context: str,
    require_source: bool = True,
) -> None:
    """Enforce strict §10 memory provenance & epistemic consistency in Sim-chat."""
    src_clean = unicodedata.normalize("NFC", source_basis.strip())
    if require_source and not src_clean:
        raise ValidationError(
            f"Creating a new memory in Sim-chat ({context}) requires a non-empty 'source_basis' "
            "explaining how this entity genuinely acquired the knowledge "
            "(e.g. 'direct_experience', 'told_by:<entity>', 'read_document', 'inferred_from_clues', 'rumor', 'telepathy'). "
            "Self-check §10 before retrying: verify the entity truly witnessed, heard, read, deduced, or perceived this "
            "(never fabricate or leak another entity's secret).",
            details={
                "context": context,
                "field": "source_basis",
                "rulebook_ref": "luat_nen_goc.txt#L268-L294",
            },
        )
    if epistemic_status == "confirmed" and src_clean and _UNCERTAIN_SOURCE_BASIS_RE.search(src_clean):
        raise ValidationError(
            f"Rejected per §10 ({context}): memory with uncertain/indirect/inferential source_basis "
            f"'{src_clean}' cannot use epistemic_status='confirmed'. Rumors, hearsay, partial overhearing, "
            "and inferences must use 'unverified' or 'inferred' until directly verified. "
            "Note: epistemic_status tracks objective source verification (§10), NOT the character's subjective "
            "conviction — deduce belief strength from personality and express firm belief/doubt in 'content' "
            "(and optional tags like 'convinced' or 'skeptical').",
            details={
                "context": context,
                "source_basis": src_clean,
                "epistemic_status": epistemic_status,
                "suggested_epistemic_statuses": ["unverified", "inferred"],
                "rulebook_ref": "luat_nen_goc.txt#L268-L294",
            },
        )

CORE_MEMORY_TAGS = frozenset(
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
CORE_MEMORY_SOURCE_PREFIXES = ("outchat", "t3_implanted", "core", "origin")
EPISTEMIC_RETENTION_RANK = {
    "confirmed": 4,
    "inferred": 3,
    "unverified": 2,
    "unknown": 1,
    "refuted": 0,
}

VALID_RULE_KINDS = frozenset({"world_law", "amendment", "outchat_premise"})
VALID_RULE_STATUSES = frozenset({"active", "superseded", "revoked"})
VALID_REVISION_STATUSES = frozenset({"active", "pruned_branch"})
VALID_TURN_KINDS = frozenset({"sim", "outchat", "rollback"})
VALID_SESSION_MODES = frozenset({"admin", "observer", "possessing"})
VALID_INIT_SESSION_MODES = frozenset({"admin", "observer"})
VALID_DETACH_RETURN_MODES = frozenset({"admin", "observer"})
VALID_POSSESSION_MODES = frozenset({"T1", "T2", "T3", "T4"})
VALID_PERMISSION_LAYERS = frozenset(
    {"sim_only", "sim_reality_edit_granted", "outchat_admin"}
)
VALID_PERMISSION_STATUSES = frozenset({"active", "revoked", "expired"})
VALID_PERMISSION_ACTIONS = frozenset({"grant", "upsert", "revoke", "expire"})
VALID_RULE_ACTIONS = frozenset({"upsert", "revoke"})
VALID_ITEM_OPERATIONS = frozenset({"upsert", "use", "consume"})
VALID_OPERATIONAL_STATES = frozenset(
    {"operational", "damaged", "broken", "depleted", "sealed", "disabled", "deleted"}
)
_OPERATIONAL_STATE_ALIASES: dict[str, str] = {
    "intact": "operational",
    "good": "operational",
    "working": "operational",
    "ready": "operational",
    "active": "operational",
    "normal": "operational",
    "usable": "operational",
    "hoạt động": "operational",
    "nguyên vẹn": "operational",
    "còn dùng được": "operational",
    "tốt": "operational",
    "hư hại": "damaged",
    "nứt": "damaged",
    "cracked": "damaged",
    "worn": "damaged",
    "hỏng": "broken",
    "bị hỏng": "broken",
    "gãy": "broken",
    "vỡ": "broken",
    "destroyed": "broken",
    "shattered": "broken",
    "cạn": "depleted",
    "hết": "depleted",
    "đã hết": "depleted",
    "empty": "depleted",
    "consumed": "depleted",
    "exhausted": "depleted",
    "bị phong ấn": "sealed",
    "phong ấn": "sealed",
    "locked": "sealed",
    "dormant": "sealed",
    "vô hiệu": "disabled",
    "inactive": "disabled",
    "offline": "disabled",
    "đã xóa": "deleted",
    "removed": "deleted",
}
VALID_ACQUISITION_BASES = frozenset(
    {
        "crafted_or_manifested",
        "world_consequence",
        "neutral_minor_detail",
        "outchat_premise",
    }
)
OBSERVER_HOLDER_IDS = frozenset({"observer", "__observer__"})
_DOMAIN_SYNONYM_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"physics", "vật lý", "vat ly", "physical"}),
    frozenset({"time", "thời gian", "thoi gian", "temporal"}),
    frozenset({"space", "không gian", "khong gian", "spatial"}),
    frozenset({"gravity", "trọng lực", "trong luc"}),
    frozenset({"causality", "nhân quả", "nhan qua", "causal", "fate", "destiny", "định mệnh", "dinh menh", "nhân duyên", "nhan duyen"}),
    frozenset({"magic", "ma pháp", "ma phap", "phép thuật", "phep thuat", "tu tiên", "tu tien", "cultivation", "arcane"}),
    frozenset({"memory", "ký ức", "ky uc", "memories", "mind", "tâm trí", "tam tri"}),
    frozenset({"identity", "bản ngã", "ban nga", "bản sắc", "ban sac", "soul", "linh hồn", "linh hon"}),
    frozenset({"reality", "thực tại", "thuc tai", "world", "thế giới", "the gioi"}),
)
_STANDARD_TIME_VALUES = frozenset(
    {
        "linear",
        "standard",
        "classical",
        "minimal_default",
        "default",
        "tuyến tính",
        "tuyen tinh",
        "thời gian tuyến tính",
        "thoi gian tuyen tinh",
        "chuẩn",
        "chuan",
        "thông thường",
        "thong thuong",
        "bình thường",
        "binh thuong",
        "mặc định",
        "mac dinh",
        "cổ điển",
        "co dien",
        "",
    }
)
_STANDARD_CAUSALITY_VALUES = _STANDARD_TIME_VALUES | frozenset(
    {
        "deterministic",
        "nhân quả thông thường",
        "nhan qua thong thuong",
        "nhân quả tuyến tính",
        "nhan qua tuyen tinh",
        "tất định",
    }
)
_STANDARD_SPACE_VALUES = frozenset(
    {
        "euclidean",
        "euclid",
        "standard",
        "3d",
        "3d chuẩn",
        "không gian 3d",
        "khong gian 3d",
        "liên tục",
        "lien tuc",
        "classical",
        "minimal_default",
        "default",
        "chuẩn",
        "thông thường",
        "bình thường",
        "mặc định",
        "cổ điển",
        "",
    }
)
_STANDARD_IDENTITY_VALUES = frozenset(
    {
        "singular",
        "standard",
        "unified",
        "minimal_default",
        "default",
        "đơn nhất",
        "don nhat",
        "cá nhân",
        "ca nhan",
        "một bản ngã",
        "mot ban nga",
        "thống nhất",
        "chuẩn",
        "thông thường",
        "bình thường",
        "mặc định",
        "",
    }
)
_STANDARD_MEMORY_VALUES = frozenset(
    {
        "standard",
        "personal",
        "individual",
        "isolated",
        "private",
        "minimal_default",
        "default",
        "cá nhân",
        "ca nhan",
        "cá thể",
        "ca the",
        "riêng biệt",
        "rieng biet",
        "thông thường",
        "chuẩn",
        "mặc định",
        "",
    }
)
_NONSTANDARD_AXIS_MARKERS: tuple[str, ...] = (
    "nonlinear",
    "non-linear",
    "non_linear",
    "phi tuyến",
    "phi tuyen",
    "time_loop",
    "timeloop",
    "vòng lặp",
    "vong lap",
    "branching",
    "phân nhánh",
    "phan nhanh",
    "timeless",
    "no_time",
    "no time",
    "phi thời gian",
    "phi thoi gian",
    "không có thời gian",
    "khong co thoi gian",
    "personal_time",
    "thời gian cá nhân",
    "retrocausal",
    "acausal",
    "phi nhân quả",
    "đảo ngược",
    "dao nguoc",
    "multiple_presents",
    "nhiều hiện tại",
    "paradox",
    "nghịch lý",
    "multiverse",
    "đa vũ trụ",
    "parallel_time",
    "cyclic",
    "tuần hoàn",
    "non-euclidean",
    "non_euclidean",
    "noneuclidean",
    "phi euclid",
    "hyperbolic",
    "fractal",
    "4d",
    "5d",
    "4 chiều",
    "đa chiều",
    "nhiều chiều",
    "multi_dimensional",
    "multidimensional",
    "non-3d",
    "no_space",
    "không có không gian",
    "phi không gian",
    "fragmented",
    "phân mảnh",
    "collective",
    "tập thể",
    "hive",
    "shared",
    "chia sẻ",
    "fluid",
    "biến chuyển",
    "multiple_selves",
    "đa bản ngã",
    "nhiều bản ngã",
    "vô ngã",
)
_STANDARD_POSITIVE_PHRASES: dict[str, tuple[str, ...]] = {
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
VALID_RECORD_TYPES = frozenset({"memory", "knowledge"})
VALID_EPISTEMIC_STATUSES = frozenset(
    {"confirmed", "unverified", "inferred", "unknown", "refuted"}
)
VALID_MEMORY_VISIBILITIES = frozenset(
    {"active", "erased_by_T4_detach", "pruned_by_rollback"}
)
VALID_CAUSE_SOURCES = frozenset(
    {"outchat", "sim_action", "world_law", "logical_consequence"}
)
VALID_THREAD_KINDS = frozenset(
    {"pending_consequence", "entity_plan", "outchat_premise"}
)
VALID_THREAD_STATUSES = frozenset({"active", "resolved", "pruned"})
VALID_PARADOX_SCOPES = frozenset(
    {"own_memories", "all_pruned", "all_pruned_memories", "branch"}
)
VALID_OUTCHAT_COMMANDS = frozenset(
    {
        "update_world",
        "set_world_ontology",
        "reset_world",
        "create_entity",
        "upsert_entity",
        "edit_entity",
        "delete_entity",
        "upsert_rule",
        "set_rule",
        "amend_rule",
        "revoke_rule",
        "set_outchat_premise",
        "grant_permission",
        "revoke_permission",
        "create_item",
        "upsert_item",
        "edit_item",
        "delete_item",
        "upsert_relationship",
        "edit_relationship",
        "add_memory",
        "edit_memory",
        "refute_memory",
        "delete_memory",
        "record_event",
        "upsert_thread",
        "add_thread",
        "start_possession",
        "detach_possession",
        "set_session_state",
        "batch_update",
    }
)

WORLD_UPDATE_KEYS = frozenset(
    {
        "world_name",
        "description",
        "ontology_schema",
        "ontology_patch",
        "metadata",
        "metadata_patch",
        "replace_ontology",
        "replace_metadata",
    }
)
RESET_WORLD_KEYS = frozenset(
    {"world_name", "description", "ontology_schema", "metadata", "confirm"}
)
DELETE_ENTITY_KEYS = frozenset({"entity_id"})
DELETE_ITEM_KEYS = frozenset({"item_id"})
ENTITY_KEYS = frozenset(
    {
        "entity_id",
        "name",
        "entity_kind",
        "parent_identity_id",
        "status",
        "location_ref",
        "state",
        "state_json",
        "state_patch",
    }
)
RULE_KEYS = frozenset(
    {
        "action",
        "rule_id",
        "rule_key",
        "rule_version",
        "priority_tier",
        "rule_kind",
        "title",
        "content",
        "scope",
        "scope_json",
        "status",
        "supersedes_rule_id",
    }
)
SIM_RULE_UPDATE_KEYS = RULE_KEYS | frozenset(
    {
        "permission_id",
        "actor_entity_id",
        "domain",
        "premise_override_basis",
        "world_mechanism_basis",
    }
)
REVOKE_RULE_KEYS = frozenset({"rule_id", "rule_key", "action"})
PREMISE_EXTRA_KEYS = frozenset({"create_thread", "priority"})
PERMISSION_KEYS = frozenset(
    {
        "action",
        "permission_id",
        "holder_entity_id",
        "target_scope",
        "domain_scope",
        "conditions",
        "limits",
        "effective_layer",
        "status",
        "can_unlock_outchat_locks",
    }
)
REVOKE_PERMISSION_KEYS = frozenset({"permission_id", "action"})
ITEM_KEYS = frozenset(
    {
        "item_id",
        "name",
        "item_kind",
        "owner_or_holder",
        "location_ref",
        "operational_state",
        "quantity",
        "access_conditions",
        "cost_or_depletion",
        "properties",
        "properties_json",
        "acquisition_basis",
        "acquisition_reason",
        "access_basis",
    }
)
ITEM_USAGE_KEYS = frozenset(
    {
        "item_id",
        "consume_quantity",
        "quantity",
        "new_operational_state",
        "override_reason",
        "access_basis",
    }
)
MEMORY_KEYS = frozenset(
    {
        "memory_id",
        "owner_entity_id",
        "record_type",
        "content",
        "epistemic_status",
        "source_basis",
        "tags",
        "visibility_status",
        "paradox_visible_to",
    }
)
MEMORY_UPDATE_KEYS = MEMORY_KEYS | frozenset(
    {"erased", "alteration_reason", "permission_id", "actor_entity_id"}
)
RELATIONSHIP_KEYS = frozenset(
    {
        "relationship_id",
        "from_entity_id",
        "to_entity_id",
        "relation_type",
        "strength",
        "details",
        "details_json",
        "status",
    }
)
EVENT_KEYS = frozenset(
    {
        "event_id",
        "event_type",
        "summary",
        "details",
        "details_json",
        "actor_entity_ids",
        "location_ref",
        "cause_source",
        "visibility_scope",
        "witness_entity_ids",
    }
)
THREAD_KEYS = frozenset(
    {
        "thread_id",
        "thread_kind",
        "title",
        "description",
        "related_entity_ids",
        "priority",
        "due_trigger",
        "status",
    }
)
SIM_THREAD_UPDATE_KEYS = THREAD_KEYS | frozenset(
    {"premise_override_basis", "permission_id", "actor_entity_id"}
)
SESSION_STATE_KEYS = frozenset(
    {"mode", "host_entity_id", "possession_mode", "session_meta"}
)
START_POSSESSION_KEYS = frozenset(
    {"host_entity_id", "possession_mode", "session_meta", "implanted_memories"}
)
DETACH_POSSESSION_KEYS = frozenset(
    {"return_mode", "mode", "session_meta", "preserve_vessel_state"}
)
BATCH_UPDATE_KEYS = WORLD_UPDATE_KEYS | frozenset(
    {
        "entity_updates",
        "rule_updates",
        "permissions",
        "item_updates",
        "relationships",
        "memories",
        "events",
        "thread_updates",
        "session_state",
    }
)
PARADOX_GRANT_KEYS = frozenset(
    {"entity_id", "scope", "memory_ids", "revision_ids"}
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS worlds (
    world_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    ontology_schema_json TEXT NOT NULL DEFAULT '{}',
    active_head_revision_id TEXT,
    active_branch_id TEXT NOT NULL DEFAULT 'main',
    snapshot_interval INTEGER NOT NULL DEFAULT 5 CHECK (snapshot_interval >= 1),
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS revisions (
    revision_id TEXT PRIMARY KEY,
    world_id TEXT NOT NULL REFERENCES worlds(world_id) ON DELETE CASCADE,
    seq_no INTEGER NOT NULL UNIQUE,
    parent_revision_id TEXT REFERENCES revisions(revision_id),
    branch_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'pruned_branch')),
    turn_kind TEXT NOT NULL
        CHECK (turn_kind IN ('sim', 'outchat', 'rollback')),
    summary TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    snapshot_json TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS world_rules (
    rule_id TEXT PRIMARY KEY,
    world_id TEXT NOT NULL REFERENCES worlds(world_id) ON DELETE CASCADE,
    rule_key TEXT NOT NULL,
    rule_version INTEGER NOT NULL DEFAULT 1 CHECK (rule_version >= 1),
    priority_tier INTEGER NOT NULL DEFAULT 100,
    rule_kind TEXT NOT NULL
        CHECK (rule_kind IN ('world_law', 'amendment', 'outchat_premise')),
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    scope_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'superseded', 'revoked')),
    supersedes_rule_id TEXT REFERENCES world_rules(rule_id),
    granted_by_permission_id TEXT,
    created_at_revision TEXT NOT NULL REFERENCES revisions(revision_id),
    updated_at_revision TEXT NOT NULL REFERENCES revisions(revision_id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outchat_audit_log (
    audit_id TEXT PRIMARY KEY,
    world_id TEXT NOT NULL REFERENCES worlds(world_id) ON DELETE CASCADE,
    command_type TEXT NOT NULL,
    revision_id TEXT REFERENCES revisions(revision_id),
    target_revision_id TEXT REFERENCES revisions(revision_id),
    command_payload_json TEXT NOT NULL DEFAULT '{}',
    result_summary TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS trg_outchat_audit_no_update
BEFORE UPDATE ON outchat_audit_log
BEGIN
    SELECT RAISE(ABORT, 'outchat_audit_log is immutable and cannot be updated');
END;

CREATE TRIGGER IF NOT EXISTS trg_outchat_audit_no_delete
BEFORE DELETE ON outchat_audit_log
BEGIN
    SELECT RAISE(ABORT, 'outchat_audit_log is immutable and cannot be deleted');
END;

CREATE TABLE IF NOT EXISTS entities (
    entity_id TEXT PRIMARY KEY,
    world_id TEXT NOT NULL REFERENCES worlds(world_id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    entity_kind TEXT NOT NULL DEFAULT 'biological',
    parent_identity_id TEXT REFERENCES entities(entity_id),
    status TEXT NOT NULL DEFAULT 'active',
    location_ref TEXT NOT NULL DEFAULT '',
    state_json TEXT NOT NULL DEFAULT '{}',
    created_at_revision TEXT NOT NULL REFERENCES revisions(revision_id),
    updated_at_revision TEXT NOT NULL REFERENCES revisions(revision_id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_session_state (
    session_id TEXT PRIMARY KEY,
    world_id TEXT NOT NULL UNIQUE REFERENCES worlds(world_id) ON DELETE CASCADE,
    mode TEXT NOT NULL DEFAULT 'admin'
        CHECK (mode IN ('admin', 'observer', 'possessing')),
    host_entity_id TEXT REFERENCES entities(entity_id),
    possession_mode TEXT
        CHECK (possession_mode IS NULL OR possession_mode IN ('T1', 'T2', 'T3', 'T4')),
    linked_at_revision TEXT REFERENCES revisions(revision_id),
    implanted_meta_cutoff_revision TEXT REFERENCES revisions(revision_id),
    detached_at_revision TEXT REFERENCES revisions(revision_id),
    session_meta_json TEXT NOT NULL DEFAULT '{}',
    updated_at_revision TEXT NOT NULL REFERENCES revisions(revision_id),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS permissions (
    permission_id TEXT PRIMARY KEY,
    world_id TEXT NOT NULL REFERENCES worlds(world_id) ON DELETE CASCADE,
    holder_entity_id TEXT NOT NULL REFERENCES entities(entity_id),
    target_scope TEXT NOT NULL,
    domain_scope TEXT NOT NULL,
    conditions TEXT NOT NULL DEFAULT '',
    limits TEXT NOT NULL DEFAULT '',
    effective_layer TEXT NOT NULL
        CHECK (effective_layer IN ('sim_only', 'sim_reality_edit_granted', 'outchat_admin')),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'revoked', 'expired')),
    granted_at_revision TEXT NOT NULL REFERENCES revisions(revision_id),
    updated_at_revision TEXT NOT NULL REFERENCES revisions(revision_id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS items_and_resources (
    item_id TEXT PRIMARY KEY,
    world_id TEXT NOT NULL REFERENCES worlds(world_id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    item_kind TEXT NOT NULL DEFAULT 'object',
    owner_or_holder TEXT,
    location_ref TEXT NOT NULL DEFAULT '',
    operational_state TEXT NOT NULL DEFAULT 'operational',
    quantity REAL NOT NULL DEFAULT 1.0,
    access_conditions TEXT NOT NULL DEFAULT '',
    cost_or_depletion TEXT NOT NULL DEFAULT '',
    properties_json TEXT NOT NULL DEFAULT '{}',
    created_at_revision TEXT NOT NULL REFERENCES revisions(revision_id),
    updated_at_revision TEXT NOT NULL REFERENCES revisions(revision_id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memories_and_knowledge (
    memory_id TEXT PRIMARY KEY,
    world_id TEXT NOT NULL REFERENCES worlds(world_id) ON DELETE CASCADE,
    owner_entity_id TEXT NOT NULL REFERENCES entities(entity_id),
    record_type TEXT NOT NULL
        CHECK (record_type IN ('memory', 'knowledge')),
    content TEXT NOT NULL,
    epistemic_status TEXT NOT NULL DEFAULT 'confirmed'
        CHECK (epistemic_status IN ('confirmed', 'unverified', 'inferred', 'unknown', 'refuted')),
    source_basis TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    created_at_revision TEXT NOT NULL REFERENCES revisions(revision_id),
    visibility_status TEXT NOT NULL DEFAULT 'active'
        CHECK (visibility_status IN ('active', 'erased_by_T4_detach', 'pruned_by_rollback')),
    paradox_visible_to_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    memory_id UNINDEXED,
    owner_entity_id UNINDEXED,
    record_type UNINDEXED,
    content,
    source_basis,
    tags_text,
    tokenize='unicode61'
);

CREATE TABLE IF NOT EXISTS relationships (
    relationship_id TEXT PRIMARY KEY,
    world_id TEXT NOT NULL REFERENCES worlds(world_id) ON DELETE CASCADE,
    from_entity_id TEXT NOT NULL REFERENCES entities(entity_id),
    to_entity_id TEXT NOT NULL REFERENCES entities(entity_id),
    relation_type TEXT NOT NULL,
    strength REAL,
    details_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'active',
    created_at_revision TEXT NOT NULL REFERENCES revisions(revision_id),
    updated_at_revision TEXT NOT NULL REFERENCES revisions(revision_id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sim_events (
    event_id TEXT PRIMARY KEY,
    world_id TEXT NOT NULL REFERENCES worlds(world_id) ON DELETE CASCADE,
    revision_id TEXT NOT NULL REFERENCES revisions(revision_id),
    event_type TEXT NOT NULL DEFAULT 'action',
    summary TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    actor_entity_ids_json TEXT NOT NULL DEFAULT '[]',
    location_ref TEXT NOT NULL DEFAULT '',
    cause_source TEXT NOT NULL
        CHECK (cause_source IN ('outchat', 'sim_action', 'world_law', 'logical_consequence')),
    created_at TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(
    event_id UNINDEXED,
    revision_id UNINDEXED,
    cause_source UNINDEXED,
    summary,
    details_text,
    location_ref,
    tokenize='unicode61'
);

CREATE TABLE IF NOT EXISTS active_threads (
    thread_id TEXT PRIMARY KEY,
    world_id TEXT NOT NULL REFERENCES worlds(world_id) ON DELETE CASCADE,
    thread_kind TEXT NOT NULL
        CHECK (thread_kind IN ('pending_consequence', 'entity_plan', 'outchat_premise')),
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    related_entity_ids_json TEXT NOT NULL DEFAULT '[]',
    priority INTEGER NOT NULL DEFAULT 50,
    due_trigger TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'resolved', 'pruned')),
    created_at_revision TEXT NOT NULL REFERENCES revisions(revision_id),
    updated_at_revision TEXT NOT NULL REFERENCES revisions(revision_id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_revisions_world_status ON revisions(world_id, status, seq_no);
CREATE INDEX IF NOT EXISTS idx_world_rules_world_status ON world_rules(world_id, status, priority_tier);
CREATE INDEX IF NOT EXISTS idx_entities_world_status ON entities(world_id, status);
CREATE INDEX IF NOT EXISTS idx_permissions_holder ON permissions(world_id, holder_entity_id, status);
CREATE INDEX IF NOT EXISTS idx_items_world_holder ON items_and_resources(world_id, owner_or_holder);
CREATE INDEX IF NOT EXISTS idx_memories_owner_vis ON memories_and_knowledge(world_id, owner_entity_id, visibility_status);
CREATE INDEX IF NOT EXISTS idx_memories_rev ON memories_and_knowledge(created_at_revision);
CREATE INDEX IF NOT EXISTS idx_relationships_from_to ON relationships(world_id, from_entity_id, to_entity_id);
CREATE INDEX IF NOT EXISTS idx_events_rev ON sim_events(world_id, revision_id);
CREATE INDEX IF NOT EXISTS idx_threads_world_status ON active_threads(world_id, status, priority);
CREATE INDEX IF NOT EXISTS idx_audit_world_created ON outchat_audit_log(world_id, created_at);
"""


class SimEngineError(Exception):
    """Base error for technical or guardrail failures in SimEngineDB."""

    code = "SIM_ENGINE_ERROR"

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_code": self.code,
            "message": self.message,
            "details": self.details,
        }


class ValidationError(SimEngineError, ValueError):
    code = "VALIDATION_ERROR"


class NotFoundError(SimEngineError):
    code = "NOT_FOUND"


class RevisionConflictError(SimEngineError):
    code = "REVISION_CONFLICT"


class PermissionDeniedError(SimEngineError):
    code = "PERMISSION_DENIED"


class T3GuardrailError(SimEngineError):
    code = "T3_OUTCHAT_FORBIDDEN"


class InvalidItemError(SimEngineError):
    code = "INVALID_ITEM_USAGE"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return copy.deepcopy(default)
    return json.loads(raw)


def _to_json_str(value: Any, default: Any) -> str:
    if value is None:
        return _dumps(default)
    if isinstance(value, str):
        # Validate JSON if caller already serialized it
        json.loads(value)
        return value
    return _dumps(value)


def _to_text_or_json(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return _dumps(value)


def _opt_str(data: dict[str, Any], key: str, default: str) -> str:
    val = data.get(key)
    if val is None:
        return default
    return str(val)


def _opt_int(
    data: dict[str, Any], key: str, default: int, *, context: str = ""
) -> int:
    val = data.get(key)
    if val is None:
        return default
    if isinstance(val, bool):
        raise ValidationError(
            f"Field '{key}'{f' in {context}' if context else ''} must be an integer, got boolean."
        )
    try:
        return int(val)
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            f"Field '{key}'{f' in {context}' if context else ''} must be an integer, got {val!r}."
        ) from exc


def _opt_float(
    data: dict[str, Any], key: str, default: float, *, context: str = ""
) -> float:
    val = data.get(key)
    if val is None:
        return default
    if isinstance(val, bool):
        raise ValidationError(
            f"Field '{key}'{f' in {context}' if context else ''} must be a number, got boolean."
        )
    try:
        num = float(val)
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            f"Field '{key}'{f' in {context}' if context else ''} must be a number, got {val!r}."
        ) from exc
    if not math.isfinite(num):
        raise ValidationError(
            f"Field '{key}'{f' in {context}' if context else ''} must be a finite number (NaN/Infinity not allowed), got {val!r}."
        )
    return num


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {k: row[k] for k in row.keys()}


def _escape_fts_fallback(query: str) -> str:
    tokens = _TOKEN_RE.findall(query)
    if not tokens:
        return ""
    return " ".join(f'"{t}"' for t in tokens)


def _validate_dict_keys(
    data: Any,
    allowed_keys: frozenset[str],
    *,
    context: str,
) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValidationError(
            f"{context} must be a JSON object (dict), got {type(data).__name__}.",
            details={"context": context, "allowed_keys": sorted(allowed_keys)},
        )
    unknown = sorted(set(data.keys()) - allowed_keys)
    if unknown:
        raise ValidationError(
            f"Unknown key(s) in {context}: {unknown}. "
            f"Allowed keys: {sorted(allowed_keys)}.",
            details={
                "context": context,
                "unknown_keys": unknown,
                "allowed_keys": sorted(allowed_keys),
            },
        )
    return data


def _validate_list_of_dicts(value: Any, *, context: str) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValidationError(
            f"{context} must be a list of JSON objects, got {type(value).__name__}.",
            details={"context": context},
        )
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValidationError(
                f"{context}[{idx}] must be a JSON object (dict), got {type(item).__name__}.",
                details={"context": context, "index": idx},
            )
        out.append(item)
    return out


def _normalize_operational_state(
    raw_value: Any, *, default: str = "operational", context: str = "item"
) -> str:
    if raw_value is None:
        return default
    text = unicodedata.normalize("NFC", str(raw_value).strip())
    if not text:
        return default
    lower = text.lower()
    if lower in VALID_OPERATIONAL_STATES:
        return lower
    if lower in _OPERATIONAL_STATE_ALIASES:
        return _OPERATIONAL_STATE_ALIASES[lower]
    raise ValidationError(
        f"Invalid operational_state '{raw_value}' in {context}. "
        f"Must be one of {sorted(VALID_OPERATIONAL_STATES)} "
        "(use 'properties' or 'access_conditions' for custom world-specific flavor states).",
        details={
            "operational_state": raw_value,
            "valid_operational_states": sorted(VALID_OPERATIONAL_STATES),
        },
    )


def _domains_match(rule_domain: str, domain_scope: str) -> bool:
    """Match a rule domain against a comma-separated permission domain_scope,
    handling case-insensitivity, Unicode NFC normalization, Vietnamese/English equivalents,
    and word-boundary composite labels (e.g. 'gravity_physics' <-> 'physics') without
    substring false-positives (e.g. 'maritime' != 'time', 'workspace' != 'space').
    """
    rd = unicodedata.normalize("NFC", rule_domain.strip()).lower()
    if not rd:
        return False
    allowed = {
        unicodedata.normalize("NFC", d.strip()).lower()
        for d in domain_scope.split(",")
        if d.strip()
    }
    if not allowed or allowed & {"*", "all", "global", "tất cả", "toàn bộ"}:
        return True
    if rd in allowed:
        return True
    for group in _DOMAIN_SYNONYM_GROUPS:
        if rd in group and (allowed & group):
            return True

    # Word-boundary token / multi-word phrase matching for composite labels
    # (e.g. "gravity_physics" <-> "physics", "thời gian tuyến tính" <-> "thời gian")
    rd_tokens = {t for t in re.split(r"[\s_,;/|:-]+", rd) if t}
    allowed_tokens: set[str] = set()
    for dom in allowed:
        allowed_tokens.update(t for t in re.split(r"[\s_,;/|:-]+", dom) if t)
    if rd_tokens & allowed_tokens:
        return True
    for group in _DOMAIN_SYNONYM_GROUPS:
        rd_hits_grp = bool((rd in group) or (rd_tokens & group) or any(
            " " in term and re.search(rf"(?<!\w){re.escape(term)}(?!\w)", rd)
            for term in group
        ))
        if not rd_hits_grp:
            continue
        dom_hits_grp = bool(
            (allowed & group)
            or (allowed_tokens & group)
            or any(
                " " in term and any(re.search(rf"(?<!\w){re.escape(term)}(?!\w)", dom) for dom in allowed)
                for term in group
            )
        )
        if dom_hits_grp:
            return True
    for dom in allowed:
        if " " in dom and re.search(rf"(?<!\w){re.escape(dom)}(?!\w)", rd):
            return True
        if " " in rd and re.search(rf"(?<!\w){re.escape(rd)}(?!\w)", dom):
            return True
    return False


def _is_meta_memory(tags: Any, source_basis: Any) -> bool:
    """Return True strictly for upper-layer Meta knowledge (NOT normal in-world Out-chat memories)."""
    if isinstance(tags, list):
        for tag in tags:
            if str(tag).strip().lower() == "meta":
                return True
    src = str(source_basis or "").strip().lower()
    if not src:
        return False
    if src in {
        "meta",
        "outchat_meta",
        "system_meta",
        "t3_implanted_meta",
        "outchat_command_execution",
        "outchat_execution",
    }:
        return True
    return "meta" in src


def _is_t3_implanted_memory(tags: Any, source_basis: Any) -> bool:
    """Return True when a memory record is part of a T3 host's implanted meta-memory copy."""
    if isinstance(tags, list):
        for tag in tags:
            if str(tag).strip().lower() == "t3_implanted":
                return True
    src = str(source_basis or "").strip().lower()
    return src.startswith("t3_implanted")


def _is_erased_memory(tags: Any) -> bool:
    """Return True when a memory was explicitly erased from mind/reality via internal sentinel tag."""
    if isinstance(tags, str):
        tags = _loads(tags, [])
    if isinstance(tags, list):
        return any(str(t) == ERASED_MEMORY_TAG for t in tags)
    return False


def _is_sim_only_erased_memory(tags: Any) -> bool:
    """Return True when a memory was erased strictly by an in-world Sim-chat action (not Out-chat)."""
    if isinstance(tags, str):
        tags = _loads(tags, [])
    if isinstance(tags, list):
        tag_strs = {str(t) for t in tags}
        return (
            ERASED_MEMORY_TAG in tag_strs
            and ERASED_SIM_TAG in tag_strs
            and ERASED_OUTCHAT_TAG not in tag_strs
        )
    return False


_NONSTANDARD_ONTOLOGY_KEYWORDS: tuple[str, ...] = (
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

_NEGATION_PREFIX_RE = re.compile(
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
    """Return True if `marker` appears in lowercase `text` without an explicit negation prefix.

    Inherently negative concepts (`không có thời gian`, `không có không gian`, `không tuyến tính`,
    `no_time`, `no time`, `no_space`) are never treated as negated, except when `no time` /
    `không có thời gian` / `không có không gian` directly modifies a nonlinear noun
    (e.g. `no time loops`, `không có thời gian đảo ngược`, `không có không gian phi Euclid`).
    """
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
        neg_m = _NEGATION_PREFIX_RE.search(prefix)
        if neg_m and (
            win_start == 0 or neg_m.start() > 0 or not text[win_start - 1].isalnum()
        ):
            continue
        return True
    return False


def _is_standard_ontology_axis_value(axis_group: str, val: str, exact_defaults: frozenset[str]) -> bool:
    """Return True if a string ontology axis value describes a standard linear/real-world model."""
    low = unicodedata.normalize("NFC", val.strip()).lower()
    if low in exact_defaults:
        return True
    if any(_contains_unnegated_marker(low, marker) for marker in _NONSTANDARD_AXIS_MARKERS):
        return False
    phrases = _STANDARD_POSITIVE_PHRASES.get(axis_group, ())
    return any(_contains_unnegated_marker(low, p) for p in phrases)


def _collect_ontology_value_texts_and_true_flags(obj: Any) -> tuple[list[str], list[str]]:
    """Collect only string VALUES and boolean-True KEYS from an ontology dict (never false-matching key names like nonlinear=false)."""
    texts: list[str] = []
    true_flag_keys: list[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, str):
            texts.append(unicodedata.normalize("NFC", node).lower())
        elif isinstance(node, dict):
            for k, v in node.items():
                if k in _ONTOLOGY_META_KEYS or k in ("nonlinear", "non_linear"):
                    continue
                if isinstance(v, bool):
                    if v is True:
                        true_flag_keys.append(str(k).lower())
                else:
                    _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(obj)
    return texts, true_flag_keys


_ONTOLOGY_META_KEYS = frozenset(
    {"locked_axes", "inferred_defaults", "note", "notes", "description"}
)
_ONTOLOGY_CONTROL_KEYS = frozenset(
    {
        "permission_id",
        "actor_entity_id",
        "domain",
        "premise_override_basis",
        "world_mechanism_basis",
    }
)
_ONTOLOGY_AXIS_ALIASES: dict[str, str] = {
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


def _normalize_ontology_axis(key: str) -> str:
    k = str(key).strip().lower()
    return _ONTOLOGY_AXIS_ALIASES.get(k, k)


def _ontology_values_equal(cur_val: Any, new_val: Any) -> bool:
    """Compare two ontology axis values safely (NFC-normalized strings; bool != int)."""
    if isinstance(cur_val, bool) or isinstance(new_val, bool):
        return type(cur_val) is type(new_val) and cur_val == new_val
    if isinstance(cur_val, str) and isinstance(new_val, str):
        return unicodedata.normalize("NFC", cur_val.strip()) == unicodedata.normalize(
            "NFC", new_val.strip()
        )
    return cur_val == new_val


_ONTOLOGY_FLAG_TO_AXES: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        (
            "time",
            "temporal",
            "timeloop",
            "timeless",
            "loop",
            "chronolog",
            "present",
            "thoi_gian",
            "thời gian",
            "vong_lap",
            "vòng lặp",
        ),
        "time_model",
    ),
    (
        (
            "space",
            "spatial",
            "euclid",
            "dimension",
            "khong_gian",
            "không gian",
            "chieu",
            "chiều",
        ),
        "space_model",
    ),
    (
        (
            "causal",
            "retrocausal",
            "acausal",
            "paradox",
            "nhan_qua",
            "nhân quả",
        ),
        "causality_model",
    ),
    (
        (
            "identity",
            "self_",
            "ego",
            "ban_nga",
            "bản ngã",
            "ban_sac",
            "bản sắc",
        ),
        "identity_model",
    ),
    (
        (
            "memory",
            "ky_uc",
            "ký ức",
            "tri_nho",
            "trí nhớ",
        ),
        "memory_model",
    ),
)


def _map_ontology_key_to_affected_axes(key: str) -> tuple[str, ...]:
    """Map an ontology_patch key (including boolean/custom flags like `time_loop` or `nonlinear`)
    to the canonical ontology axis(es) it governs so locked Out-chat axes cannot be bypassed.
    """
    k_norm = unicodedata.normalize("NFC", str(key).strip()).lower()
    canon = _normalize_ontology_axis(k_norm)
    if canon in ("time_model", "space_model", "causality_model", "identity_model", "memory_model"):
        return (canon,)
    if k_norm in ("nonlinear", "non_linear", "non-linear", "phi_tuyen", "phi tuyến"):
        return ("__nonlinear__",)
    matched: list[str] = []
    for markers, target_ax in _ONTOLOGY_FLAG_TO_AXES:
        if any(m in k_norm for m in markers):
            matched.append(target_ax)
    if matched:
        return tuple(matched)
    return (canon,)


def _canonicalize_ontology_schema(ontology: Any) -> dict[str, Any]:
    """Normalize ontology_schema so nested dict forms of `inferred_defaults` or `locked_axes`
    (e.g. `{"inferred_defaults": {"space_model": "Phi Euclid", ...}}`) are cleanly hoisted to
    top-level canonical axis keys and converted into canonical axis-name lists (`["space_model", ...]`).

    - Already-canonical schemas (list-shaped `locked_axes`/`inferred_defaults`) pass through unchanged.
    - Explicit non-empty top-level axis values are preserved (never overwritten by nested dicts).
    - Explicit `locked_axes` always takes precedence over `inferred_defaults` (§6/§11).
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
    existing_top_canons = {
        _normalize_ontology_axis(k)
        for k, v in out.items()
        if k not in _ONTOLOGY_META_KEYS
        and k not in _ONTOLOGY_CONTROL_KEYS
        and v is not None
        and not (isinstance(v, str) and v.strip() == "")
    }

    def _extract_group(raw_val: Any) -> list[str]:
        names: list[str] = []
        seen: set[str] = set()
        if isinstance(raw_val, dict):
            entries: list[Any] = [raw_val]
        elif isinstance(raw_val, list):
            entries = list(raw_val)
        else:
            return []
        for entry in entries:
            if isinstance(entry, str) and entry.strip():
                canon = _normalize_ontology_axis(entry)
                if canon not in seen:
                    names.append(entry.strip())
                    seen.add(canon)
            elif isinstance(entry, dict):
                for ak, av in entry.items():
                    if not isinstance(ak, str) or not ak.strip():
                        continue
                    if ak in _ONTOLOGY_META_KEYS or ak in _ONTOLOGY_CONTROL_KEYS:
                        continue
                    canon = _normalize_ontology_axis(ak)
                    if canon not in seen:
                        names.append(canon)
                        seen.add(canon)
                    if av is not None and not (isinstance(av, str) and av.strip() == ""):
                        if canon not in existing_top_canons:
                            for old_k in list(out.keys()):
                                if (
                                    old_k != canon
                                    and old_k not in _ONTOLOGY_META_KEYS
                                    and old_k not in _ONTOLOGY_CONTROL_KEYS
                                    and _normalize_ontology_axis(old_k) == canon
                                ):
                                    del out[old_k]
                            out[canon] = av
        return names

    if "inferred_defaults" in out:
        out["inferred_defaults"] = _extract_group(raw_inf)
    if "locked_axes" in out:
        lck_names = _extract_group(raw_lck)
        out["locked_axes"] = lck_names
        if isinstance(out.get("inferred_defaults"), list):
            lck_set = {
                _normalize_ontology_axis(x) for x in lck_names if isinstance(x, str)
            }
            out["inferred_defaults"] = [
                x
                for x in out["inferred_defaults"]
                if not (isinstance(x, str) and _normalize_ontology_axis(x) in lck_set)
            ]
    return out


def _merge_ontology_preserving_canonical(
    base_ont: dict[str, Any], patch_ont: dict[str, Any]
) -> dict[str, Any]:
    """Merge patch_ont into base_ont while dropping stale alias keys for the same canonical axis
    and unioning non-empty `inferred_defaults` / `locked_axes` lists so partial patches never drop
    untouched sibling axes (explicit empty list `[]` still clears the list).
    """
    merged = dict(base_ont)
    for k, v in patch_ont.items():
        if (
            k in ("locked_axes", "inferred_defaults")
            and isinstance(v, list)
            and len(v) > 0
            and isinstance(merged.get(k), list)
        ):
            combined_axes: list[Any] = []
            seen_axes: set[str] = set()
            for item in [*merged[k], *v]:
                if isinstance(item, str) and item.strip():
                    norm_ax = _normalize_ontology_axis(item)
                    if norm_ax not in seen_axes:
                        seen_axes.add(norm_ax)
                        combined_axes.append(item.strip())
                else:
                    combined_axes.append(item)
            merged[k] = combined_axes
            continue
        if k not in _ONTOLOGY_META_KEYS and k not in _ONTOLOGY_CONTROL_KEYS:
            canon = _normalize_ontology_axis(k)
            for old_k in list(merged.keys()):
                if (
                    old_k != k
                    and old_k not in _ONTOLOGY_META_KEYS
                    and old_k not in _ONTOLOGY_CONTROL_KEYS
                    and _normalize_ontology_axis(old_k) == canon
                ):
                    del merged[old_k]
        merged[k] = v
    return merged


def _get_ontology_axis_authority(ontology: Any) -> dict[str, str]:
    """Classify each ontology axis as `'locked_outchat'` or `'inferred_default'` (§6/§11).

    - Explicit `locked_axes` ALWAYS win -> `'locked_outchat'`.
    - Axes in `inferred_defaults` or with value `''` / `'minimal_default'` -> `'inferred_default'`.
    - Any other explicitly defined axis value (including legacy DBs without lists) -> `'locked_outchat'`.
    """
    if not isinstance(ontology, dict):
        return {}
    ontology = _canonicalize_ontology_schema(ontology)
    raw_locked = ontology.get("locked_axes")
    locked_norm = {
        _normalize_ontology_axis(x)
        for x in (raw_locked if isinstance(raw_locked, list) else [])
        if isinstance(x, str) and x.strip()
    }
    raw_inferred = ontology.get("inferred_defaults")
    inferred_norm = {
        _normalize_ontology_axis(x)
        for x in (raw_inferred if isinstance(raw_inferred, list) else [])
        if isinstance(x, str) and x.strip()
    }
    authority: dict[str, str] = {}
    for ax in sorted(locked_norm):
        authority[ax] = "locked_outchat"
    for ax in sorted(inferred_norm):
        if ax not in authority:
            authority[ax] = "inferred_default"
    for k, v in ontology.items():
        if k in _ONTOLOGY_META_KEYS or k in _ONTOLOGY_CONTROL_KEYS:
            continue
        ax = _normalize_ontology_axis(k)
        if ax in locked_norm:
            authority[ax] = "locked_outchat"
        elif ax in inferred_norm or (
            isinstance(v, str) and v.strip().lower() in ("", "minimal_default")
        ):
            authority[ax] = "inferred_default"
        else:
            authority[ax] = "locked_outchat"
    return authority


def _get_reset_floor_seq(world: dict[str, Any]) -> int:
    meta = _loads(world.get("metadata_json"), {})
    if isinstance(meta, dict):
        val = meta.get(INTERNAL_RESET_FLOOR_KEY)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
    return 0


def _strip_volatile_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v for k, v in row.items() if k not in ("updated_at", "updated_at_revision")
    }


def _has_meaningful_state_change(
    before: dict[str, Any], after: dict[str, Any]
) -> bool:
    if before.get("world") != after.get("world"):
        return True
    if _strip_volatile_row(before.get("user_session_state", {})) != _strip_volatile_row(
        after.get("user_session_state", {})
    ):
        return True
    if before.get("memories_visibility") != after.get("memories_visibility"):
        return True
    if before.get("paradox_memories_visibility") != after.get("paradox_memories_visibility"):
        return True
    for table_key in (
        "world_rules",
        "entities",
        "permissions",
        "items_and_resources",
        "relationships",
        "active_threads",
    ):
        b_tbl = before.get(table_key, {})
        a_tbl = after.get(table_key, {})
        if set(b_tbl.keys()) != set(a_tbl.keys()):
            return True
        for pk in a_tbl:
            if _strip_volatile_row(b_tbl[pk]) != _strip_volatile_row(a_tbl[pk]):
                return True
    return False


class SimEngineDB:
    """ACID SQLite backend for isolated per-conversation simulation worlds."""

    def __init__(self, worlds_dir: str | Path | None = None) -> None:
        self.worlds_dir = Path(worlds_dir) if worlds_dir is not None else DEFAULT_WORLDS_DIR

    def get_db_path(self, conversation_id: str) -> Path:
        if not isinstance(conversation_id, str) or not _SAFE_CONV_ID_RE.match(
            conversation_id
        ):
            raise ValidationError(
                "Invalid conversation_id. Must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ "
                "and contain no path separators.",
                details={"conversation_id": conversation_id},
            )
        if ".." in conversation_id:
            raise ValidationError(
                "Invalid conversation_id: '..' is not allowed.",
                details={"conversation_id": conversation_id},
            )
        return self.worlds_dir / f"{conversation_id}.db"

    @contextmanager
    def _open_db(
        self, conversation_id: str, *, must_exist: bool = False
    ) -> Iterator[sqlite3.Connection]:
        db_path = self.get_db_path(conversation_id)
        if must_exist and not db_path.exists():
            raise NotFoundError(
                f"Simulation database for conversation '{conversation_id}' does not exist.",
                details={"conversation_id": conversation_id, "db_path": str(db_path)},
            )
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path), isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _transaction(self, conn: sqlite3.Connection) -> Iterator[None]:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            ver_row = conn.execute("PRAGMA user_version").fetchone()
            if (int(ver_row[0]) if ver_row else 0) < DB_SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version = {DB_SCHEMA_VERSION};")
            yield
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        else:
            if conn.in_transaction:
                conn.execute("COMMIT;")

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        # executescript commits any open txn, so always call outside _transaction
        conn.executescript(SCHEMA_SQL)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        ver_row = conn.execute("PRAGMA user_version").fetchone()
        cur_ver = int(ver_row[0]) if ver_row else 0
        if cur_ver < DB_SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {DB_SCHEMA_VERSION};")

    def _get_world_row(
        self, conn: sqlite3.Connection, conversation_id: str
    ) -> dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM worlds WHERE conversation_id = ?", (conversation_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(
                f"World not initialized for conversation '{conversation_id}'.",
                details={"conversation_id": conversation_id},
            )
        return dict(row)

    def _get_session_row(
        self, conn: sqlite3.Connection, world_id: str
    ) -> dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM user_session_state WHERE world_id = ?", (world_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(
                f"Session state missing for world '{world_id}'.",
                details={"world_id": world_id},
            )
        return dict(row)

    def _next_seq_no(self, conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT COALESCE(MAX(seq_no), -1) + 1 AS nxt FROM revisions").fetchone()
        return int(row["nxt"])

    def _insert_revision(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        parent_revision_id: str | None,
        branch_id: str,
        turn_kind: str,
        summary: str,
        payload: dict[str, Any] | None = None,
        now: str | None = None,
    ) -> tuple[str, int]:
        if turn_kind not in VALID_TURN_KINDS:
            raise ValidationError(f"Invalid turn_kind: {turn_kind!r}")
        seq_no = self._next_seq_no(conn)
        revision_id = f"rev_{seq_no:04d}_{uuid.uuid4().hex[:8]}"
        ts = now or _utc_now()
        conn.execute(
            """
            INSERT INTO revisions (
                revision_id, world_id, seq_no, parent_revision_id,
                branch_id, status, turn_kind, summary, payload_json, snapshot_json, created_at
            ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, NULL, ?)
            """,
            (
                revision_id,
                world_id,
                seq_no,
                parent_revision_id,
                branch_id,
                turn_kind,
                summary,
                _dumps(payload or {}),
                ts,
            ),
        )
        return revision_id, seq_no

    def _get_ancestor_chain(
        self, conn: sqlite3.Connection, revision_id: str
    ) -> list[dict[str, Any]]:
        """Returns revisions ordered from root -> revision_id."""
        chain: list[dict[str, Any]] = []
        visited: set[str] = set()
        cur_id: str | None = revision_id
        while cur_id is not None:
            if cur_id in visited:
                raise SimEngineError(f"Cycle detected in revision tree at '{cur_id}'.")
            visited.add(cur_id)
            row = conn.execute(
                "SELECT * FROM revisions WHERE revision_id = ?", (cur_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(
                    f"Revision '{cur_id}' does not exist.",
                    details={"revision_id": cur_id},
                )
            chain.append(dict(row))
            cur_id = row["parent_revision_id"]
        chain.reverse()
        return chain

    def _capture_world_state(
        self, conn: sqlite3.Connection, world_id: str
    ) -> dict[str, Any]:
        world = dict(
            conn.execute("SELECT * FROM worlds WHERE world_id = ?", (world_id,)).fetchone()
        )
        session = dict(
            conn.execute(
                "SELECT * FROM user_session_state WHERE world_id = ?", (world_id,)
            ).fetchone()
        )
        rules = {
            r["rule_id"]: dict(r)
            for r in conn.execute(
                "SELECT * FROM world_rules WHERE world_id = ? ORDER BY rule_id",
                (world_id,),
            ).fetchall()
        }
        entities = {
            r["entity_id"]: dict(r)
            for r in conn.execute(
                "SELECT * FROM entities WHERE world_id = ? AND status != 'pruned_by_rollback' ORDER BY entity_id",
                (world_id,),
            ).fetchall()
        }
        permissions = {
            r["permission_id"]: dict(r)
            for r in conn.execute(
                "SELECT * FROM permissions WHERE world_id = ? ORDER BY permission_id",
                (world_id,),
            ).fetchall()
        }
        items = {
            r["item_id"]: dict(r)
            for r in conn.execute(
                "SELECT * FROM items_and_resources WHERE world_id = ? ORDER BY item_id",
                (world_id,),
            ).fetchall()
        }
        relationships = {
            r["relationship_id"]: dict(r)
            for r in conn.execute(
                "SELECT * FROM relationships WHERE world_id = ? ORDER BY relationship_id",
                (world_id,),
            ).fetchall()
        }
        threads = {
            r["thread_id"]: dict(r)
            for r in conn.execute(
                "SELECT * FROM active_threads WHERE world_id = ? AND status != 'pruned' ORDER BY thread_id",
                (world_id,),
            ).fetchall()
        }
        memories_visibility = {
            r["memory_id"]: {
                "visibility_status": r["visibility_status"],
                "paradox_visible_to_json": r["paradox_visible_to_json"],
                "record_type": r["record_type"],
                "content": r["content"],
                "epistemic_status": r["epistemic_status"],
                "source_basis": r["source_basis"],
                "tags_json": r["tags_json"],
            }
            for r in conn.execute(
                """
                SELECT m.memory_id, m.visibility_status, m.paradox_visible_to_json,
                       m.record_type, m.content, m.epistemic_status, m.source_basis, m.tags_json
                FROM memories_and_knowledge m
                JOIN revisions rev ON rev.revision_id = m.created_at_revision
                WHERE m.world_id = ? AND rev.status = 'active'
                ORDER BY m.memory_id
                """,
                (world_id,),
            ).fetchall()
        }
        paradox_memories_visibility = {
            r["memory_id"]: {
                "visibility_status": r["visibility_status"],
                "paradox_visible_to_json": r["paradox_visible_to_json"],
            }
            for r in conn.execute(
                """
                SELECT memory_id, visibility_status, paradox_visible_to_json
                FROM memories_and_knowledge
                WHERE world_id = ?
                  AND visibility_status = 'pruned_by_rollback'
                  AND paradox_visible_to_json != '[]'
                ORDER BY memory_id
                """,
                (world_id,),
            ).fetchall()
        }
        return {
            "world": {
                "name": world["name"],
                "description": world["description"],
                "ontology_schema_json": world["ontology_schema_json"],
                "metadata_json": world["metadata_json"],
            },
            "user_session_state": session,
            "world_rules": rules,
            "entities": entities,
            "permissions": permissions,
            "items_and_resources": items,
            "relationships": relationships,
            "active_threads": threads,
            "memories_visibility": memories_visibility,
            "paradox_memories_visibility": paradox_memories_visibility,
        }

    @staticmethod
    def _diff_world_states(
        before: dict[str, Any], after: dict[str, Any]
    ) -> dict[str, Any]:
        delta: dict[str, Any] = {}
        for single_key in ("world", "user_session_state"):
            if before.get(single_key) != after.get(single_key):
                delta[single_key] = after[single_key]
        for table_key in (
            "world_rules",
            "entities",
            "permissions",
            "items_and_resources",
            "relationships",
            "active_threads",
            "memories_visibility",
            "paradox_memories_visibility",
        ):
            b_tbl = before.get(table_key, {})
            a_tbl = after.get(table_key, {})
            upserts = {pk: row for pk, row in a_tbl.items() if b_tbl.get(pk) != row}
            deletes = [pk for pk in b_tbl if pk not in a_tbl]
            if upserts or deletes:
                delta[table_key] = {"upsert": upserts, "delete": deletes}
        return delta

    @staticmethod
    def _apply_world_state_delta(
        state: dict[str, Any], delta: dict[str, Any]
    ) -> dict[str, Any]:
        for single_key in ("world", "user_session_state"):
            if single_key in delta:
                state[single_key] = copy.deepcopy(delta[single_key])
        for table_key in (
            "world_rules",
            "entities",
            "permissions",
            "items_and_resources",
            "relationships",
            "active_threads",
            "memories_visibility",
            "paradox_memories_visibility",
        ):
            if table_key not in delta:
                continue
            tbl = state.setdefault(table_key, {})
            for pk in delta[table_key].get("delete", []):
                tbl.pop(pk, None)
            for pk, row in delta[table_key].get("upsert", {}).items():
                tbl[pk] = copy.deepcopy(row)
        return state

    def _reconstruct_state_at_revision(
        self, conn: sqlite3.Connection, target_revision_id: str
    ) -> dict[str, Any]:
        chain = self._get_ancestor_chain(conn, target_revision_id)
        snap_idx = -1
        for i in range(len(chain) - 1, -1, -1):
            if chain[i]["snapshot_json"] is not None:
                snap_idx = i
                break
        if snap_idx == -1:
            raise SimEngineError(
                f"No base snapshot found in ancestor chain of revision '{target_revision_id}'."
            )
        state = json.loads(chain[snap_idx]["snapshot_json"])
        for rev in chain[snap_idx + 1 :]:
            payload = _loads(rev["payload_json"], {})
            delta = payload.get("state_delta")
            if delta:
                self._apply_world_state_delta(state, delta)
        return state

    def _finalize_revision_snapshot_or_delta(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        revision_id: str,
        seq_no: int,
        snapshot_interval: int,
        before_state: dict[str, Any] | None,
        payload_meta: dict[str, Any],
        force_snapshot: bool = False,
    ) -> bool:
        after_state = self._capture_world_state(conn, world_id)
        branch_diverged = False
        rev_row = conn.execute(
            "SELECT parent_revision_id, branch_id FROM revisions WHERE revision_id = ?",
            (revision_id,),
        ).fetchone()
        if rev_row is not None and rev_row["parent_revision_id"]:
            parent_row = conn.execute(
                "SELECT branch_id FROM revisions WHERE revision_id = ?",
                (rev_row["parent_revision_id"],),
            ).fetchone()
            if parent_row is not None and parent_row["branch_id"] != rev_row["branch_id"]:
                # First commit on a newly rolled-back branch captures a full snapshot
                # so paradox_grants applied at rollback survive subsequent chained rollbacks.
                branch_diverged = True
        take_snapshot = (
            force_snapshot
            or branch_diverged
            or (seq_no % max(1, snapshot_interval) == 0)
        )
        final_payload = dict(payload_meta)
        if before_state is not None and not take_snapshot:
            final_payload["state_delta"] = self._diff_world_states(
                before_state, after_state
            )
        snapshot_str = _dumps(after_state) if take_snapshot else None
        conn.execute(
            "UPDATE revisions SET payload_json = ?, snapshot_json = ? WHERE revision_id = ?",
            (_dumps(final_payload), snapshot_str, revision_id),
        )
        return take_snapshot

    # ------------------------------------------------------------------
    # FTS5 Synchronization Helpers
    # ------------------------------------------------------------------

    def _index_memory_fts(
        self,
        conn: sqlite3.Connection,
        *,
        memory_id: str,
        owner_entity_id: str,
        record_type: str,
        content: str,
        source_basis: str,
        tags: list[str],
    ) -> None:
        conn.execute("DELETE FROM memories_fts WHERE memory_id = ?", (memory_id,))
        conn.execute(
            """
            INSERT INTO memories_fts (
                memory_id, owner_entity_id, record_type, content, source_basis, tags_text
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                memory_id,
                owner_entity_id,
                record_type,
                content,
                source_basis,
                " ".join(str(t) for t in tags),
            ),
        )

    def _remove_memory_fts(self, conn: sqlite3.Connection, memory_id: str) -> None:
        conn.execute("DELETE FROM memories_fts WHERE memory_id = ?", (memory_id,))

    def _index_event_fts(
        self,
        conn: sqlite3.Connection,
        *,
        event_id: str,
        revision_id: str,
        cause_source: str,
        summary: str,
        details: Any,
        location_ref: str,
    ) -> None:
        conn.execute("DELETE FROM events_fts WHERE event_id = ?", (event_id,))
        details_text = _to_text_or_json(details)
        conn.execute(
            """
            INSERT INTO events_fts (
                event_id, revision_id, cause_source, summary, details_text, location_ref
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (event_id, revision_id, cause_source, summary, details_text, location_ref),
        )

    def _rebuild_active_fts(self, conn: sqlite3.Connection, world_id: str) -> None:
        """Rebuild both FTS5 tables strictly from active-branch, post-reset, non-erased rows."""
        w_row = conn.execute(
            "SELECT metadata_json FROM worlds WHERE world_id = ?", (world_id,)
        ).fetchone()
        floor_seq = _get_reset_floor_seq(dict(w_row)) if w_row is not None else 0

        conn.execute(
            """
            DELETE FROM memories_fts
            WHERE memory_id IN (
                SELECT memory_id FROM memories_and_knowledge WHERE world_id = ?
            )
            OR memory_id NOT IN (
                SELECT memory_id FROM memories_and_knowledge
            )
            """,
            (world_id,),
        )
        active_memories = conn.execute(
            """
            SELECT m.memory_id, m.owner_entity_id, m.record_type, m.content, m.source_basis, m.tags_json
            FROM memories_and_knowledge m
            JOIN revisions r ON r.revision_id = m.created_at_revision
            JOIN entities e ON e.entity_id = m.owner_entity_id AND e.world_id = m.world_id
            WHERE m.world_id = ?
              AND r.status = 'active'
              AND r.seq_no >= ?
              AND m.visibility_status = 'active'
              AND e.status NOT IN ('pruned_by_rollback', 'deleted')
            """,
            (world_id, floor_seq),
        ).fetchall()
        for row in active_memories:
            tags = _loads(row["tags_json"], [])
            if _is_erased_memory(tags):
                continue
            conn.execute(
                """
                INSERT INTO memories_fts (
                    memory_id, owner_entity_id, record_type, content, source_basis, tags_text
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    row["memory_id"],
                    row["owner_entity_id"],
                    row["record_type"],
                    row["content"],
                    row["source_basis"],
                    " ".join(str(t) for t in tags),
                ),
            )

        conn.execute(
            """
            DELETE FROM events_fts
            WHERE event_id IN (
                SELECT event_id FROM sim_events WHERE world_id = ?
            )
            OR event_id NOT IN (
                SELECT event_id FROM sim_events
            )
            """,
            (world_id,),
        )
        active_events = conn.execute(
            """
            SELECT e.event_id, e.revision_id, e.cause_source, e.summary, e.details_json, e.location_ref
            FROM sim_events e
            JOIN revisions r ON r.revision_id = e.revision_id
            WHERE e.world_id = ?
              AND r.status = 'active'
              AND r.seq_no >= ?
            """,
            (world_id, floor_seq),
        ).fetchall()
        for row in active_events:
            raw_det = _loads(row["details_json"], {})
            if isinstance(raw_det, dict):
                fts_det = {k: v for k, v in raw_det.items() if not str(k).startswith("_")}
                details_text = _dumps(fts_det)
            else:
                details_text = row["details_json"]
            conn.execute(
                """
                INSERT INTO events_fts (
                    event_id, revision_id, cause_source, summary, details_text, location_ref
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    row["event_id"],
                    row["revision_id"],
                    row["cause_source"],
                    row["summary"],
                    details_text,
                    row["location_ref"],
                ),
            )

    # ------------------------------------------------------------------
    # Internal Mutation Helpers (always called inside _transaction)
    # ------------------------------------------------------------------

    def _require_active_entity_exists(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        entity_id: str,
        role: str,
    ) -> None:
        row = conn.execute(
            "SELECT entity_id, status FROM entities WHERE world_id = ? AND entity_id = ?",
            (world_id, entity_id),
        ).fetchone()
        if row is None or row["status"] in ("pruned_by_rollback", "deleted"):
            raise NotFoundError(
                f"{role} entity '{entity_id}' does not exist in active world.",
                details={"entity_id": entity_id, "role": role},
            )

    def _finalize_entity_deletion(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        entity_id: str,
        revision_id: str,
        now: str,
    ) -> list[str]:
        """Clean up state belonging ONLY to the deleted entity itself.

        Preserves other entities' memories, relationships, and physical items left
        behind so AI decides normal disappearance vs ontological erasure.
        """
        # 0. Preserve physical items left behind at the deleted entity's last location
        #    and clear the dangling holder reference (if AI intends ontological erasure of
        #    held items too, it calls delete_item in the same command/batch).
        del_ent_row = conn.execute(
            "SELECT location_ref FROM entities WHERE world_id = ? AND entity_id = ?",
            (world_id, entity_id),
        ).fetchone()
        last_loc = str(del_ent_row["location_ref"] or "") if del_ent_row is not None else ""
        conn.execute(
            """
            UPDATE items_and_resources
            SET location_ref = CASE WHEN TRIM(COALESCE(location_ref, '')) = '' THEN ? ELSE location_ref END,
                owner_or_holder = NULL,
                updated_at_revision = ?,
                updated_at = ?
            WHERE world_id = ? AND owner_or_holder = ? AND operational_state != 'deleted'
            """,
            (last_loc, revision_id, now, world_id, entity_id),
        )
        # 0b. Clear dangling parent_identity_id references on child entities pointing to this deleted entity
        conn.execute(
            """
            UPDATE entities
            SET parent_identity_id = NULL, updated_at_revision = ?, updated_at = ?
            WHERE world_id = ? AND parent_identity_id = ?
            """,
            (revision_id, now, world_id, entity_id),
        )
        # 1. Revoke active permissions held by the deleted entity
        conn.execute(
            """
            UPDATE permissions
            SET status = 'revoked', updated_at_revision = ?, updated_at = ?
            WHERE world_id = ? AND holder_entity_id = ? AND status = 'active'
            """,
            (revision_id, now, world_id, entity_id),
        )
        # 2. Remove the deleted entity's own memories from active FTS search (scoped to world_id)
        conn.execute(
            """
            DELETE FROM memories_fts
            WHERE owner_entity_id = ?
              AND memory_id IN (
                  SELECT memory_id FROM memories_and_knowledge WHERE world_id = ?
              )
            """,
            (entity_id, world_id),
        )
        # 3. Detach session if the deleted entity was the currently possessed host
        erased_t4_ids: list[str] = []
        sess = self._get_session_row(conn, world_id)
        if sess["mode"] == "possessing" and sess["host_entity_id"] == entity_id:
            if sess["possession_mode"] == "T4":
                erased_t4_ids = self._apply_t4_detach_memory_erasure(
                    conn,
                    world_id=world_id,
                    host_entity_id=entity_id,
                    linked_at_revision=sess["linked_at_revision"],
                    detached_at_revision=revision_id,
                    now=now,
                )
            conn.execute(
                """
                UPDATE user_session_state
                SET mode = 'observer',
                    host_entity_id = NULL,
                    possession_mode = NULL,
                    linked_at_revision = NULL,
                    implanted_meta_cutoff_revision = NULL,
                    detached_at_revision = ?,
                    updated_at_revision = ?,
                    updated_at = ?
                WHERE world_id = ?
                """,
                (revision_id, revision_id, now, world_id),
            )
        return erased_t4_ids

    def _upsert_entity(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        revision_id: str,
        data: dict[str, Any],
        now: str,
        context: str = "entity_updates",
        from_sim: bool = False,
        has_reality_edit_perm: bool = False,
        has_world_mechanism_basis: bool = False,
    ) -> str:
        _validate_dict_keys(data, ENTITY_KEYS, context=context)
        if data.get("state") is not None and not isinstance(data["state"], dict):
            raise ValidationError(
                f"{context} 'state' must be a JSON object (dict).",
                details={"context": context},
            )
        if data.get("state_patch") is not None and not isinstance(data["state_patch"], dict):
            raise ValidationError(
                f"{context} 'state_patch' must be a JSON object (dict).",
                details={"context": context},
            )
        if from_sim:
            if data.get("state") is not None:
                _reject_internal_underscore_keys(data["state"], context=f"{context}.state")
            if data.get("state_patch") is not None:
                _reject_internal_underscore_keys(data["state_patch"], context=f"{context}.state_patch")
            if data.get("state_json") is not None:
                _reject_internal_underscore_keys(
                    _loads(data.get("state_json"), {}), context=f"{context}.state_json"
                )
        entity_id = data.get("entity_id") or _new_id("ent")
        parent_identity_id = data.get("parent_identity_id")
        if parent_identity_id is not None:
            if str(parent_identity_id) == str(entity_id):
                raise ValidationError(
                    f"Entity '{entity_id}' cannot set 'parent_identity_id' to itself.",
                    details={"entity_id": entity_id},
                )
            self._require_active_entity_exists(
                conn,
                world_id=world_id,
                entity_id=str(parent_identity_id),
                role="parent_identity_id",
            )
            # Prevent N-node circular identity lineage (e.g. e1 -> e2 -> e1)
            curr_anc: str | None = str(parent_identity_id)
            visited_anc: set[str] = {str(entity_id)}
            while curr_anc is not None:
                if curr_anc in visited_anc:
                    raise ValidationError(
                        f"Setting parent_identity_id='{parent_identity_id}' on entity '{entity_id}' "
                        "would create a circular identity lineage.",
                        details={
                            "entity_id": entity_id,
                            "parent_identity_id": parent_identity_id,
                        },
                    )
                visited_anc.add(curr_anc)
                anc_row = conn.execute(
                    "SELECT parent_identity_id FROM entities WHERE world_id = ? AND entity_id = ?",
                    (world_id, curr_anc),
                ).fetchone()
                curr_anc = (
                    str(anc_row["parent_identity_id"])
                    if (anc_row is not None and anc_row["parent_identity_id"])
                    else None
                )

        existing = conn.execute(
            "SELECT * FROM entities WHERE world_id = ? AND entity_id = ?",
            (world_id, entity_id),
        ).fetchone()
        if existing is None:
            name = data.get("name")
            if not name:
                raise ValidationError(
                    f"Entity '{entity_id}' requires 'name' when created."
                )
            req_create_status = _opt_str(data, "status", "active").strip() or "active"
            if from_sim and req_create_status.lower() in ("deleted", "pruned_by_rollback"):
                raise PermissionDeniedError(
                    f"Sim-chat cannot create entity '{entity_id}' with system status '{req_create_status}'. "
                    "Use in-world status such as 'dead' or 'vanished'; administrative deletion/rollback is Out-chat only.",
                    details={
                        "entity_id": entity_id,
                        "status": req_create_status,
                        "rulebook_ref": "luat_nen_goc.txt#L46-L58,L575-L595",
                    },
                )
            state_obj = (
                data["state"]
                if data.get("state") is not None
                else _loads(data.get("state_json"), {})
            )
            if data.get("state_patch") is not None:
                state_obj = {
                    **(state_obj if isinstance(state_obj, dict) else {}),
                    **data["state_patch"],
                }
            conn.execute(
                """
                INSERT INTO entities (
                    entity_id, world_id, name, entity_kind, parent_identity_id,
                    status, location_ref, state_json,
                    created_at_revision, updated_at_revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entity_id,
                    world_id,
                    str(name),
                    _opt_str(data, "entity_kind", "biological"),
                    parent_identity_id,
                    req_create_status,
                    _opt_str(data, "location_ref", ""),
                    _dumps(state_obj),
                    revision_id,
                    revision_id,
                    now,
                    now,
                ),
            )
            return entity_id

        # Update existing (including reviving a pruned_by_rollback placeholder if re-created)
        cur = dict(existing)
        was_pruned = cur["status"] == "pruned_by_rollback"
        was_deleted = cur["status"] == "deleted"
        if from_sim and (was_deleted or was_pruned):
            cur_sys_status = cur["status"]
            req_status = data.get("status")
            req_status_norm = str(req_status).strip().lower() if req_status is not None else ""
            if req_status is None or req_status_norm == cur_sys_status:
                raise NotFoundError(
                    f"Entity '{entity_id}' has system status '{cur_sys_status}' and cannot be updated in Sim-chat.",
                    details={"entity_id": entity_id, "status": cur_sys_status},
                )
            if req_status_norm in ("deleted", "pruned_by_rollback"):
                raise PermissionDeniedError(
                    f"Sim-chat cannot set system status '{req_status_norm}' on entity '{entity_id}'.",
                    details={
                        "entity_id": entity_id,
                        "status": req_status_norm,
                        "rulebook_ref": "luat_nen_goc.txt#L46-L58,L575-L595",
                    },
                )
            if not has_reality_edit_perm:
                raise PermissionDeniedError(
                    f"Cannot revive {cur_sys_status} entity '{entity_id}' in Sim-chat without an active "
                    "'sim_reality_edit_granted' permission (use status='dead'/'vanished' for normal "
                    "in-world death/disappearance, or restore via Out-chat).",
                    details={
                        "entity_id": entity_id,
                        "status": cur_sys_status,
                        "rulebook_ref": (
                            "luat_nen_goc.txt#L556-L572" if was_pruned else "luat_nen_goc.txt#L46-L58,L575-L595"
                        ),
                    },
                )
        if from_sim and not was_deleted and not was_pruned:
            req_upd_status = str(data.get("status") or "").strip().lower()
            if req_upd_status in ("deleted", "pruned_by_rollback"):
                cur_st_check = _loads(cur["state_json"], {})
                sess_chk = conn.execute(
                    "SELECT mode, possession_mode, host_entity_id FROM user_session_state WHERE world_id = ?",
                    (world_id,),
                ).fetchone()
                is_t3_entity = (
                    isinstance(cur_st_check, dict)
                    and bool(
                        cur_st_check.get("t3_implanted") is True
                        or cur_st_check.get("possession_mode") == "T3"
                        or cur_st_check.get("t3_implanted_meta_cutoff_revision")
                    )
                ) or (
                    sess_chk is not None
                    and sess_chk["mode"] == "possessing"
                    and sess_chk["possession_mode"] == "T3"
                    and str(sess_chk["host_entity_id"] or "") == str(entity_id)
                )
                if is_t3_entity:
                    raise T3GuardrailError(
                        f"Rejected: Sim-chat cannot set system status '{req_upd_status}' on T3 entity "
                        f"'{entity_id}' to bypass T3 lock (use status='dead'/'vanished' for in-world death; "
                        "administrative deletion/rollback is Out-chat only).",
                        details={
                            "entity_id": entity_id,
                            "status": req_upd_status,
                            "rulebook_ref": "luat_nen_goc.txt#L178-L212",
                        },
                    )
                raise PermissionDeniedError(
                    f"Sim-chat cannot set system status '{req_upd_status}' on entity '{entity_id}'. "
                    "Use in-world status such as 'dead', 'vanished', or 'destroyed'; "
                    "administrative deletion/rollback is Out-chat only.",
                    details={
                        "entity_id": entity_id,
                        "status": req_upd_status,
                        "rulebook_ref": "luat_nen_goc.txt#L46-L58,L575-L595",
                    },
                )
        has_effective_fields = any(
            k != "entity_id" and (v is not None or k == "parent_identity_id")
            for k, v in data.items()
        )
        if not was_pruned and not has_effective_fields:
            raise ValidationError(
                f"Entity update for '{entity_id}' provides no fields to update. "
                f"Allowed keys: {sorted(ENTITY_KEYS)}.",
                details={"entity_id": entity_id, "allowed_keys": sorted(ENTITY_KEYS)},
            )
        cur_state = {} if was_pruned else _loads(cur["state_json"], {})
        if not isinstance(cur_state, dict):
            cur_state = {}
        had_t3_seal = bool(
            cur_state.get("t3_implanted") is True
            or cur_state.get("possession_mode") == "T3"
            or cur_state.get("t3_implanted_meta_cutoff_revision")
        )
        cur_t3_cutoff = cur_state.get("t3_implanted_meta_cutoff_revision") or cur_state.get(
            "implanted_meta_cutoff_revision"
        )

        # Guardrail: Sim-chat may NEVER tamper with or remove a T3 implant seal
        if from_sim and had_t3_seal:
            for candidate_map in (
                data.get("state") if isinstance(data.get("state"), dict) else None,
                _loads(data.get("state_json"), None)
                if data.get("state_json") is not None
                else None,
                data.get("state_patch") if isinstance(data.get("state_patch"), dict) else None,
            ):
                if not isinstance(candidate_map, dict):
                    continue
                if "t3_implanted" in candidate_map and candidate_map["t3_implanted"] is not True:
                    raise T3GuardrailError(
                        f"Rejected: Sim-chat cannot clear or tamper with 't3_implanted' seal on entity '{entity_id}'.",
                        details={"entity_id": entity_id},
                    )
                for c_key in (
                    "t3_implanted_meta_cutoff_revision",
                    "implanted_meta_cutoff_revision",
                ):
                    if c_key in candidate_map and cur_t3_cutoff and candidate_map[c_key] != cur_t3_cutoff:
                        raise T3GuardrailError(
                            f"Rejected: Sim-chat cannot alter '{c_key}' on T3 entity '{entity_id}'.",
                            details={
                                "entity_id": entity_id,
                                "implanted_meta_cutoff_revision": cur_t3_cutoff,
                            },
                        )

        if data.get("state") is not None:
            new_state = dict(data["state"])
        elif data.get("state_json") is not None:
            loaded_st = _loads(data["state_json"], {})
            new_state = dict(loaded_st) if isinstance(loaded_st, dict) else {}
        else:
            new_state = dict(cur_state)
        if data.get("state_patch") is not None:
            if not isinstance(new_state, dict):
                new_state = {}
            new_state = {**new_state, **data["state_patch"]}

        # Auto-preserve T3 implant seal across full state replacements
        # (unless Out-chat explicitly passes t3_implanted=False to unseal)
        explicit_outchat_unseal = (
            not from_sim
            and (
                (isinstance(data.get("state"), dict) and data["state"].get("t3_implanted") is False)
                or (
                    isinstance(data.get("state_patch"), dict)
                    and data["state_patch"].get("t3_implanted") is False
                )
            )
        )
        if had_t3_seal and not explicit_outchat_unseal:
            if cur_state.get("t3_implanted") is True:
                new_state["t3_implanted"] = True
            if cur_t3_cutoff:
                new_state["t3_implanted_meta_cutoff_revision"] = cur_t3_cutoff
        # Auto-preserve is_empty_vessel flag across Sim-chat full state replacements, and guard
        # explicit stripping, autonomous-core injection, or casual re-animation of T4 empty vessels (§7.3 [T4]).
        was_empty_vessel = cur_state.get("is_empty_vessel") is True
        had_autonomous_core = cur_state.get("has_autonomous_core") is True
        if from_sim and was_empty_vessel:
            if "is_empty_vessel" not in new_state:
                new_state["is_empty_vessel"] = True
            elif new_state.get("is_empty_vessel") is not True and not has_reality_edit_perm and not has_world_mechanism_basis:
                raise PermissionDeniedError(
                    f"Sim-chat cannot strip 'is_empty_vessel' on empty vessel '{entity_id}' without "
                    "'world_mechanism_basis' (e.g. genuine soul/identity awakening permitted by world rules) "
                    "or an Out-chat 'sim_reality_edit_granted' permission covering entities/reality (§7.3 [T4]).",
                    details={
                        "entity_id": entity_id,
                        "rulebook_ref": "luat_nen_goc.txt#L209-L212",
                    },
                )
            if (
                not had_autonomous_core
                and new_state.get("has_autonomous_core") is True
                and not has_reality_edit_perm
                and not has_world_mechanism_basis
            ):
                raise PermissionDeniedError(
                    f"Sim-chat cannot grant 'has_autonomous_core=True' on empty vessel '{entity_id}' without "
                    "'world_mechanism_basis' (e.g. genuine soul/core awakening permitted by world rules) "
                    "or an Out-chat 'sim_reality_edit_granted' permission covering entities/reality (§7.3 [T4]).",
                    details={
                        "entity_id": entity_id,
                        "reason": "autonomous_core_injection_without_basis",
                        "rulebook_ref": "luat_nen_goc.txt#L209-L212",
                    },
                )

        new_status = _opt_str(data, "status", "active" if was_pruned else cur["status"])
        if (
            from_sim
            and str(cur["status"] or "").lower() == "inanimate"
            and was_empty_vessel
            and str(new_status or "").lower() != "inanimate"
            and str(new_status or "").lower() not in ("deleted", "pruned_by_rollback")
            and not has_reality_edit_perm
            and not has_world_mechanism_basis
        ):
            raise PermissionDeniedError(
                f"Sim-chat cannot casually re-animate T4-collapsed inanimate empty vessel '{entity_id}' "
                f"to status='{new_status}' without 'world_mechanism_basis' (e.g. necromancy, soul infusion, "
                "or golem activation permitted by world rules) or an Out-chat 'sim_reality_edit_granted' "
                "permission (§7.3 [T4]).",
                details={
                    "entity_id": entity_id,
                    "previous_status": "inanimate",
                    "requested_status": new_status,
                    "rulebook_ref": "luat_nen_goc.txt#L209-L212",
                },
            )
        old_loc_clean = str(cur["location_ref"] or "").strip()
        new_loc_raw = _opt_str(data, "location_ref", cur["location_ref"])
        new_loc_clean = new_loc_raw.strip()
        conn.execute(
            """
            UPDATE entities
            SET name = ?,
                entity_kind = ?,
                parent_identity_id = ?,
                status = ?,
                location_ref = ?,
                state_json = ?,
                created_at_revision = ?,
                updated_at_revision = ?,
                updated_at = ?
            WHERE world_id = ? AND entity_id = ?
            """,
            (
                _opt_str(data, "name", cur["name"]),
                _opt_str(data, "entity_kind", cur["entity_kind"]),
                data["parent_identity_id"]
                if "parent_identity_id" in data
                else cur["parent_identity_id"],
                new_status,
                new_loc_raw,
                _dumps(new_state),
                revision_id if was_pruned else cur["created_at_revision"],
                revision_id,
                now,
                world_id,
                entity_id,
            ),
        )
        if not was_pruned and old_loc_clean and _norm_loc(new_loc_clean) != _norm_loc(old_loc_clean) and new_status != "deleted":
            # Carried items whose location_ref matched the holder's previous room follow the holder
            # (normalized to '' = follows holder); items explicitly stored at a separate location
            # (_stored_at_location=True) stay where stored even if the holder merely passes through!
            old_loc_norm = _norm_loc(old_loc_clean)
            held_item_rows = conn.execute(
                """
                SELECT item_id, location_ref, properties_json
                FROM items_and_resources
                WHERE world_id = ?
                  AND owner_or_holder = ?
                  AND operational_state != 'deleted'
                  AND TRIM(COALESCE(location_ref, '')) != ''
                """,
                (world_id, entity_id),
            ).fetchall()
            for hir in held_item_rows:
                if _norm_loc(hir["location_ref"]) != old_loc_norm:
                    continue
                h_props = _loads(hir["properties_json"], {})
                if isinstance(h_props, dict) and h_props.get("_stored_at_location") is True:
                    continue
                conn.execute(
                    """
                    UPDATE items_and_resources
                    SET location_ref = '', updated_at_revision = ?, updated_at = ?
                    WHERE world_id = ? AND item_id = ?
                    """,
                    (revision_id, now, world_id, hir["item_id"]),
                )
        if new_status == "deleted" and not was_deleted:
            self._finalize_entity_deletion(
                conn,
                world_id=world_id,
                entity_id=entity_id,
                revision_id=revision_id,
                now=now,
            )
        elif was_deleted and new_status != "deleted":
            # Re-index any active non-erased memories of the restored entity
            self._rebuild_active_fts(conn, world_id)
        return entity_id

    def _close_or_sync_linked_premise_thread(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        rule_row: sqlite3.Row | dict[str, Any],
        revision_id: str,
        now: str,
        sync_title: str | None = None,
        sync_content: str | None = None,
    ) -> str | None:
        """Close (prune) or sync any companion outchat_premise thread linked to rule_row."""
        if rule_row["rule_kind"] != "outchat_premise":
            return None
        r_scope = _loads(rule_row["scope_json"], {})
        linked_tid = (
            str(r_scope.get("_linked_thread_id") or "").strip()
            if isinstance(r_scope, dict)
            else ""
        )
        target_tids: list[str] = []
        if linked_tid:
            row = conn.execute(
                "SELECT thread_id FROM active_threads WHERE world_id = ? AND thread_id = ? AND status = 'active'",
                (world_id, linked_tid),
            ).fetchone()
            if row is not None:
                target_tids.append(str(row["thread_id"]))
        if not target_tids:
            # Backward compatibility for legacy DBs where set_outchat_premise(create_thread=True)
            # did not record _linked_thread_id on scope_json.
            legacy_rows = conn.execute(
                """
                SELECT thread_id FROM active_threads
                WHERE world_id = ? AND thread_kind = 'outchat_premise'
                  AND status = 'active' AND created_at_revision = ? AND title = ?
                """,
                (world_id, rule_row["created_at_revision"], rule_row["title"]),
            ).fetchall()
            target_tids = [str(r["thread_id"]) for r in legacy_rows]
        if not target_tids:
            return None
        for tid in target_tids:
            if sync_title is not None or sync_content is not None:
                conn.execute(
                    """
                    UPDATE active_threads
                    SET title = COALESCE(?, title),
                        description = COALESCE(?, description),
                        updated_at_revision = ?,
                        updated_at = ?
                    WHERE world_id = ? AND thread_id = ?
                    """,
                    (sync_title, sync_content, revision_id, now, world_id, tid),
                )
            else:
                conn.execute(
                    """
                    UPDATE active_threads
                    SET status = 'pruned',
                        updated_at_revision = ?,
                        updated_at = ?
                    WHERE world_id = ? AND thread_id = ?
                    """,
                    (revision_id, now, world_id, tid),
                )
        return target_tids[0]

    def _upsert_rule(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        revision_id: str,
        data: dict[str, Any],
        now: str,
        granted_by_permission_id: str | None = None,
        allowed_keys: frozenset[str] = RULE_KEYS,
        context: str = "rule_updates",
        from_sim: bool = False,
        allow_unlock_outchat_locks: bool = False,
    ) -> str:
        _validate_dict_keys(data, allowed_keys, context=context)
        action = _opt_str(data, "action", "upsert").lower()
        if action not in VALID_RULE_ACTIONS:
            raise ValidationError(
                f"Invalid rule action '{action}'. Must be one of {sorted(VALID_RULE_ACTIONS)}.",
                details={"action": action, "valid_actions": sorted(VALID_RULE_ACTIONS)},
            )
        if action == "revoke":
            rule_id = data.get("rule_id")
            rule_key = data.get("rule_key")
            if rule_id:
                target_row = conn.execute(
                    "SELECT * FROM world_rules WHERE world_id = ? AND rule_id = ?",
                    (world_id, rule_id),
                ).fetchone()
                if target_row is None:
                    raise NotFoundError(f"Rule '{rule_id}' not found for revocation.")
                conn.execute(
                    """
                    UPDATE world_rules
                    SET status = 'revoked', updated_at_revision = ?, updated_at = ?,
                        granted_by_permission_id = COALESCE(?, granted_by_permission_id)
                    WHERE world_id = ? AND rule_id = ?
                    """,
                    (revision_id, now, granted_by_permission_id, world_id, rule_id),
                )
                self._close_or_sync_linked_premise_thread(
                    conn,
                    world_id=world_id,
                    rule_row=target_row,
                    revision_id=revision_id,
                    now=now,
                )
                return str(rule_id)
            if rule_key:
                row = conn.execute(
                    """
                    SELECT * FROM world_rules
                    WHERE world_id = ? AND rule_key = ? AND status = 'active'
                    ORDER BY rule_version DESC LIMIT 1
                    """,
                    (world_id, rule_key),
                ).fetchone()
                if row is None:
                    raise NotFoundError(
                        f"Active rule with rule_key '{rule_key}' not found for revocation."
                    )
                conn.execute(
                    """
                    UPDATE world_rules
                    SET status = 'revoked', updated_at_revision = ?, updated_at = ?,
                        granted_by_permission_id = COALESCE(?, granted_by_permission_id)
                    WHERE world_id = ? AND rule_id = ?
                    """,
                    (
                        revision_id,
                        now,
                        granted_by_permission_id,
                        world_id,
                        row["rule_id"],
                    ),
                )
                self._close_or_sync_linked_premise_thread(
                    conn,
                    world_id=world_id,
                    rule_row=row,
                    revision_id=revision_id,
                    now=now,
                )
                return str(row["rule_id"])
            raise ValidationError("Rule revocation requires 'rule_id' or 'rule_key'.")

        if data.get("scope") is not None and not isinstance(data["scope"], dict):
            raise ValidationError(
                f"{context} 'scope' must be a JSON object (dict).",
                details={"context": context},
            )
        if from_sim:
            if data.get("scope") is not None:
                _reject_internal_underscore_keys(data["scope"], context=f"{context}.scope")
            if data.get("scope_json") is not None:
                _reject_internal_underscore_keys(
                    _loads(data.get("scope_json"), {}), context=f"{context}.scope_json"
                )
        status = _opt_str(data, "status", "active")
        if status not in VALID_RULE_STATUSES:
            raise ValidationError(
                f"Invalid rule status '{status}'. Must be one of {sorted(VALID_RULE_STATUSES)}."
            )

        rule_key = str(data.get("rule_key") or data.get("rule_id") or _new_id("rkey"))
        # Find active rule with same rule_key or explicit supersedes_rule_id BEFORE defaulting rule_kind
        # so Out-chat amend_rule omitting rule_kind preserves 'outchat_premise' & its linked thread.
        prev_row = None
        if data.get("supersedes_rule_id"):
            prev_row = conn.execute(
                "SELECT * FROM world_rules WHERE world_id = ? AND rule_id = ?",
                (world_id, data["supersedes_rule_id"]),
            ).fetchone()
            if prev_row is None:
                raise NotFoundError(
                    f"supersedes_rule_id '{data['supersedes_rule_id']}' does not exist.",
                    details={"supersedes_rule_id": data["supersedes_rule_id"]},
                )
        else:
            prev_row = conn.execute(
                """
                SELECT * FROM world_rules
                WHERE world_id = ? AND rule_key = ? AND status = 'active'
                ORDER BY rule_version DESC LIMIT 1
                """,
                (world_id, rule_key),
            ).fetchone()
            if prev_row is None and data.get("rule_id"):
                by_id_row = conn.execute(
                    "SELECT * FROM world_rules WHERE world_id = ? AND rule_id = ?",
                    (world_id, str(data["rule_id"])),
                ).fetchone()
                if by_id_row is not None:
                    prev_row = by_id_row
                    if not data.get("rule_key"):
                        rule_key = str(by_id_row["rule_key"])

        if data.get("rule_kind") is not None:
            rule_kind = str(data["rule_kind"])
        elif prev_row is not None:
            if granted_by_permission_id is not None and prev_row["rule_kind"] == "outchat_premise":
                rule_kind = "amendment"
            else:
                rule_kind = str(prev_row["rule_kind"])
        else:
            rule_kind = "world_law"
        if rule_kind not in VALID_RULE_KINDS:
            raise ValidationError(
                f"Invalid rule_kind '{rule_kind}'. Must be one of {sorted(VALID_RULE_KINDS)}."
            )

        rule_version = _opt_int(data, "rule_version", 1, context=context)
        supersedes_id = data.get("supersedes_rule_id")
        if prev_row is not None and status in ("revoked", "superseded"):
            # Avoid split-brain (old rule left 'active' alongside a dead duplicate row)
            # when caller uses amend_rule/upsert_rule with status='revoked' or 'superseded'.
            conn.execute(
                """
                UPDATE world_rules
                SET status = ?, updated_at_revision = ?, updated_at = ?,
                    granted_by_permission_id = COALESCE(?, granted_by_permission_id)
                WHERE world_id = ? AND rule_id = ?
                """,
                (status, revision_id, now, granted_by_permission_id, world_id, prev_row["rule_id"]),
            )
            self._close_or_sync_linked_premise_thread(
                conn,
                world_id=world_id,
                rule_row=prev_row,
                revision_id=revision_id,
                now=now,
            )
            return str(prev_row["rule_id"])
        if prev_row is not None and status == "active":
            if data.get("rule_version") is None:
                rule_version = int(prev_row["rule_version"]) + 1
            supersedes_id = prev_row["rule_id"]
            conn.execute(
                """
                UPDATE world_rules
                SET status = 'superseded', updated_at_revision = ?, updated_at = ?
                WHERE world_id = ? AND rule_id = ?
                """,
                (revision_id, now, world_id, prev_row["rule_id"]),
            )

        requested_rule_id = data.get("rule_id")
        if requested_rule_id:
            id_in_use = (
                conn.execute(
                    "SELECT 1 FROM world_rules WHERE rule_id = ?",
                    (str(requested_rule_id),),
                ).fetchone()
                is not None
            )
            if id_in_use:
                if prev_row is not None:
                    # Avoid primary key collision when caller passes an older or current rule_id to amend
                    cand_id = f"{requested_rule_id}_v{rule_version}"
                    while (
                        conn.execute(
                            "SELECT 1 FROM world_rules WHERE rule_id = ?",
                            (cand_id,),
                        ).fetchone()
                        is not None
                    ):
                        cand_id = f"{requested_rule_id}_v{rule_version}_{uuid.uuid4().hex[:6]}"
                    rule_id = cand_id
                else:
                    raise ValidationError(
                        f"Rule ID '{requested_rule_id}' already exists; pass its 'rule_key' or "
                        "'supersedes_rule_id' to amend it, or omit 'rule_id' to auto-generate.",
                        details={"rule_id": str(requested_rule_id)},
                    )
            else:
                rule_id = str(requested_rule_id)
        else:
            rule_id = _new_id("rule")

        title = data.get("title") or (prev_row["title"] if prev_row else rule_key)
        content = data.get("content")
        if content is None:
            if prev_row is not None:
                content = prev_row["content"]
            else:
                raise ValidationError(f"Rule '{rule_key}' requires 'content'.")

        default_priority_tier = (
            10
            if rule_kind == "outchat_premise"
            else (
                int(prev_row["priority_tier"])
                if prev_row is not None and prev_row["rule_kind"] != "outchat_premise"
                else (50 if rule_kind == "amendment" else 100)
            )
        )
        priority_tier = _opt_int(
            data, "priority_tier", default_priority_tier, context=context
        )
        scope_obj_final = (
            dict(data["scope"])
            if data.get("scope") is not None
            else (
                _loads(data.get("scope_json"), {})
                if data.get("scope_json") is not None
                else (_loads(prev_row["scope_json"], {}) if prev_row else {})
            )
        )
        if not isinstance(scope_obj_final, dict):
            scope_obj_final = {}
        if prev_row is not None and prev_row["rule_kind"] == "outchat_premise":
            prev_sc_existing = _loads(prev_row["scope_json"], {})
            prev_linked = (
                str(prev_sc_existing.get("_linked_thread_id") or "").strip()
                if isinstance(prev_sc_existing, dict)
                else ""
            )
            incoming_linked = str(scope_obj_final.get("_linked_thread_id") or "").strip()
            replacing_with_new_thread = bool(incoming_linked and incoming_linked != prev_linked)
            if rule_kind == "outchat_premise" and status == "active" and not replacing_with_new_thread:
                synced_tid = self._close_or_sync_linked_premise_thread(
                    conn,
                    world_id=world_id,
                    rule_row=prev_row,
                    revision_id=revision_id,
                    now=now,
                    sync_title=str(title),
                    sync_content=str(content),
                )
                if synced_tid:
                    scope_obj_final["_linked_thread_id"] = synced_tid
            else:
                self._close_or_sync_linked_premise_thread(
                    conn,
                    world_id=world_id,
                    rule_row=prev_row,
                    revision_id=revision_id,
                    now=now,
                )
                if not replacing_with_new_thread:
                    scope_obj_final.pop("_linked_thread_id", None)
        if data.get("premise_override_basis"):
            scope_obj_final["_premise_override_basis"] = str(data["premise_override_basis"]).strip()
        if data.get("world_mechanism_basis"):
            scope_obj_final["_world_mechanism_basis"] = str(data["world_mechanism_basis"]).strip()
            if prev_row is not None:
                prev_sc = _loads(prev_row["scope_json"], {})
                if isinstance(prev_sc, dict) and prev_sc.get("origin") == "inferred_default":
                    scope_obj_final.setdefault("origin", "inferred_default")
        if from_sim:
            prev_sc_origin = None
            if prev_row is not None:
                prev_sc_loaded = _loads(prev_row["scope_json"], {})
                if isinstance(prev_sc_loaded, dict) and prev_sc_loaded.get("origin") is not None:
                    prev_sc_origin = str(prev_sc_loaded["origin"]).strip()
            has_req_origin = (
                "origin" in scope_obj_final and scope_obj_final.get("origin") is not None
            )
            req_origin = str(scope_obj_final["origin"]).strip() if has_req_origin else None
            if prev_row is not None:
                if has_req_origin and req_origin != (prev_sc_origin or ""):
                    is_unlock_downgrade = (
                        allow_unlock_outchat_locks
                        and (req_origin or "").lower() == "inferred_default"
                        and (prev_sc_origin or "").lower() != "inferred_default"
                    )
                    if not is_unlock_downgrade:
                        if (req_origin or "").lower() == "inferred_default" and (prev_sc_origin or "").lower() != "inferred_default":
                            raise PermissionDeniedError(
                                f"Sim-chat cannot downgrade Out-chat rule authority tag 'scope.origin' on '{rule_key}' "
                                f"to 'inferred_default' unless Out-chat explicitly enabled 'can_unlock_outchat_locks=true' "
                                "on this permission (by default Sim-chat may only amend rule content while preserving Out-chat locks).",
                                details={
                                    "rule_key": rule_key,
                                    "existing_origin": prev_sc_origin,
                                    "requested_origin": req_origin,
                                    "rulebook_ref": "luat_nen_goc.txt#L46-L58,L575-L595",
                                },
                            )
                        raise PermissionDeniedError(
                            f"Sim-chat cannot alter rule authority tag 'scope.origin' on '{rule_key}' "
                            f"(existing origin={prev_sc_origin!r}, requested={req_origin!r}). "
                            "Sim-chat can never assign 'locked_outchat'; only Out-chat controls authority locks.",
                            details={
                                "rule_key": rule_key,
                                "existing_origin": prev_sc_origin,
                                "requested_origin": req_origin,
                                "rulebook_ref": "luat_nen_goc.txt#L46-L58,L575-L595",
                            },
                        )
                    scope_obj_final["origin"] = "inferred_default"
                elif prev_sc_origin:
                    scope_obj_final["origin"] = prev_sc_origin
                else:
                    scope_obj_final.pop("origin", None)
            elif has_req_origin and (req_origin or "").lower() in (
                "locked_outchat",
                "inferred_default",
            ):
                raise PermissionDeniedError(
                    f"Sim-chat cannot assign Out-chat authority tag scope.origin='{req_origin}' "
                    f"when creating rule '{rule_key}'. Only Out-chat controls rule authority locks.",
                    details={
                        "rule_key": rule_key,
                        "requested_origin": req_origin,
                        "rulebook_ref": "luat_nen_goc.txt#L46-L58,L575-L595",
                    },
                )
        scope_json = _dumps(scope_obj_final)

        conn.execute(
            """
            INSERT INTO world_rules (
                rule_id, world_id, rule_key, rule_version, priority_tier,
                rule_kind, title, content, scope_json, status,
                supersedes_rule_id, granted_by_permission_id,
                created_at_revision, updated_at_revision, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rule_id,
                world_id,
                rule_key,
                rule_version,
                priority_tier,
                rule_kind,
                str(title),
                str(content),
                scope_json,
                status,
                supersedes_id,
                granted_by_permission_id,
                revision_id,
                revision_id,
                now,
                now,
            ),
        )
        return rule_id

    def _set_permission_unlock_flag(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        permission_id: str,
        enabled: bool,
        revision_id: str,
        now: str,
    ) -> None:
        sess = self._get_session_row(conn, world_id)
        smeta = _loads(sess["session_meta_json"], {})
        if not isinstance(smeta, dict):
            smeta = {}
        raw_ids = smeta.get("_unlock_capable_permission_ids")
        unlock_ids = (
            [str(x) for x in raw_ids if isinstance(x, str) and x.strip()]
            if isinstance(raw_ids, list)
            else []
        )
        changed = False
        if enabled:
            if permission_id not in unlock_ids:
                unlock_ids.append(permission_id)
                changed = True
        else:
            if permission_id in unlock_ids:
                unlock_ids = [x for x in unlock_ids if x != permission_id]
                changed = True
        if changed:
            if unlock_ids:
                smeta["_unlock_capable_permission_ids"] = unlock_ids
            else:
                smeta.pop("_unlock_capable_permission_ids", None)
            conn.execute(
                """
                UPDATE user_session_state
                SET session_meta_json = ?, updated_at_revision = ?, updated_at = ?
                WHERE world_id = ?
                """,
                (_dumps(smeta), revision_id, now, world_id),
            )

    def _upsert_permission(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        revision_id: str,
        data: dict[str, Any],
        now: str,
        context: str = "permissions",
        from_sim: bool = False,
    ) -> str:
        _validate_dict_keys(data, PERMISSION_KEYS, context=context)
        action = _opt_str(data, "action", "grant").lower()
        if action not in VALID_PERMISSION_ACTIONS:
            raise ValidationError(
                f"Invalid permission action '{action}'. "
                f"Must be one of {sorted(VALID_PERMISSION_ACTIONS)}.",
                details={"action": action, "valid_actions": sorted(VALID_PERMISSION_ACTIONS)},
            )
        if action in ("revoke", "expire"):
            permission_id = data.get("permission_id")
            if not permission_id:
                raise ValidationError(
                    f"Permission '{action}' requires 'permission_id'."
                )
            new_status = "revoked" if action == "revoke" else "expired"
            if from_sim:
                existing_perm = conn.execute(
                    "SELECT effective_layer FROM permissions WHERE world_id = ? AND permission_id = ?",
                    (world_id, permission_id),
                ).fetchone()
                if existing_perm is not None and existing_perm["effective_layer"] != "sim_only":
                    raise PermissionDeniedError(
                        f"Sim-chat cannot {action} permission '{permission_id}' at layer "
                        f"'{existing_perm['effective_layer']}'; only 'sim_only' permissions may change in Sim-chat.",
                        details={"permission_id": permission_id, "effective_layer": existing_perm["effective_layer"]},
                    )
            res = conn.execute(
                """
                UPDATE permissions
                SET status = ?, updated_at_revision = ?, updated_at = ?
                WHERE world_id = ? AND permission_id = ?
                """,
                (new_status, revision_id, now, world_id, permission_id),
            )
            if res.rowcount > 0:
                if not from_sim:
                    self._set_permission_unlock_flag(
                        conn,
                        world_id=world_id,
                        permission_id=str(permission_id),
                        enabled=False,
                        revision_id=revision_id,
                        now=now,
                    )
                return str(permission_id)
            # Also check observer permissions stored in user_session_state.session_meta_json
            if not from_sim:
                sess = self._get_session_row(conn, world_id)
                smeta = _loads(sess["session_meta_json"], {})
                obs_perms = smeta.get("observer_permissions")
                if isinstance(obs_perms, list):
                    for item in obs_perms:
                        if isinstance(item, dict) and item.get("permission_id") == permission_id:
                            item["status"] = new_status
                            item["updated_at_revision"] = revision_id
                            item["updated_at"] = now
                            raw_u = smeta.get("_unlock_capable_permission_ids")
                            if isinstance(raw_u, list) and permission_id in raw_u:
                                rem_u = [x for x in raw_u if x != permission_id]
                                if rem_u:
                                    smeta["_unlock_capable_permission_ids"] = rem_u
                                else:
                                    smeta.pop("_unlock_capable_permission_ids", None)
                            conn.execute(
                                "UPDATE user_session_state SET session_meta_json = ?, updated_at_revision = ?, updated_at = ? WHERE world_id = ?",
                                (_dumps(smeta), revision_id, now, world_id),
                            )
                            return str(permission_id)
            raise NotFoundError(f"Permission '{permission_id}' not found.")

        raw_can_unlock = data.get("can_unlock_outchat_locks")
        if raw_can_unlock is not None and not isinstance(raw_can_unlock, bool):
            raise ValidationError(
                f"{context} 'can_unlock_outchat_locks' must be a boolean (true/false)."
            )
        if from_sim and raw_can_unlock is not None:
            raise PermissionDeniedError(
                "Sim-chat cannot set or alter 'can_unlock_outchat_locks'; only Out-chat may authorize unlocking Out-chat locks.",
                details={"rulebook_ref": "luat_nen_goc.txt#L46-L58,L575-L595"},
            )

        permission_id = data.get("permission_id") or _new_id("perm")
        holder_entity_id = data.get("holder_entity_id")
        if not holder_entity_id:
            raise ValidationError("Permission requires 'holder_entity_id'.")
        holder_str = str(holder_entity_id).strip()
        is_observer_holder = holder_str.lower() in OBSERVER_HOLDER_IDS
        if from_sim and is_observer_holder:
            raise PermissionDeniedError(
                "Sim-chat cannot grant or alter observer permissions; use apply_outchat_command."
            )
        effective_layer = _opt_str(data, "effective_layer", "sim_only")
        if effective_layer not in VALID_PERMISSION_LAYERS:
            raise ValidationError(
                f"Invalid effective_layer '{effective_layer}'. Must be one of {sorted(VALID_PERMISSION_LAYERS)}."
            )
        if from_sim and effective_layer != "sim_only":
            raise PermissionDeniedError(
                f"Sim-chat can only grant/update 'sim_only' permissions (got '{effective_layer}'). "
                "Higher layers require apply_outchat_command.",
                details={"effective_layer": effective_layer},
            )
        status = _opt_str(data, "status", "active")
        if status not in VALID_PERMISSION_STATUSES:
            raise ValidationError(
                f"Invalid permission status '{status}'. Must be one of {sorted(VALID_PERMISSION_STATUSES)}."
            )
        target_scope = _opt_str(data, "target_scope", "*")
        domain_scope = _opt_str(data, "domain_scope", "*")
        conditions = _to_text_or_json(data.get("conditions", ""))
        limits = _to_text_or_json(data.get("limits", ""))

        if is_observer_holder:
            sess = self._get_session_row(conn, world_id)
            smeta = _loads(sess["session_meta_json"], {})
            if not isinstance(smeta, dict):
                smeta = {}
            obs_perms = smeta.get("observer_permissions")
            if not isinstance(obs_perms, list):
                obs_perms = []
            record = {
                "permission_id": permission_id,
                "world_id": world_id,
                "holder_entity_id": "__observer__",
                "holder_type": "observer",
                "target_scope": target_scope,
                "domain_scope": domain_scope,
                "conditions": conditions,
                "limits": limits,
                "effective_layer": effective_layer,
                "status": status,
                "granted_at_revision": revision_id,
                "updated_at_revision": revision_id,
                "created_at": now,
                "updated_at": now,
            }
            replaced = False
            for idx, existing_obs in enumerate(obs_perms):
                if isinstance(existing_obs, dict) and existing_obs.get("permission_id") == permission_id:
                    record["granted_at_revision"] = existing_obs.get("granted_at_revision", revision_id)
                    record["created_at"] = existing_obs.get("created_at", now)
                    obs_perms[idx] = record
                    replaced = True
                    break
            if not replaced:
                obs_perms.append(record)
            smeta["observer_permissions"] = obs_perms
            if raw_can_unlock is not None:
                raw_u = smeta.get("_unlock_capable_permission_ids")
                u_list = [str(x) for x in raw_u if isinstance(x, str) and x.strip()] if isinstance(raw_u, list) else []
                if raw_can_unlock:
                    if permission_id not in u_list:
                        u_list.append(permission_id)
                    smeta["_unlock_capable_permission_ids"] = u_list
                else:
                    u_list = [x for x in u_list if x != permission_id]
                    if u_list:
                        smeta["_unlock_capable_permission_ids"] = u_list
                    else:
                        smeta.pop("_unlock_capable_permission_ids", None)
            conn.execute(
                """
                UPDATE user_session_state
                SET session_meta_json = ?, updated_at_revision = ?, updated_at = ?
                WHERE world_id = ?
                """,
                (_dumps(smeta), revision_id, now, world_id),
            )
            return permission_id

        self._require_active_entity_exists(
            conn,
            world_id=world_id,
            entity_id=holder_str,
            role="holder_entity_id",
        )

        if from_sim:
            h_stat_row = conn.execute(
                "SELECT status FROM entities WHERE world_id = ? AND entity_id = ?",
                (world_id, holder_str),
            ).fetchone()
            if h_stat_row is not None and str(h_stat_row["status"] or "").lower() == "inanimate":
                raise PermissionDeniedError(
                    f"Sim-chat cannot grant or evolve permissions for collapsed inanimate empty vessel '{holder_str}' (§7.3 [T4]).",
                    details={
                        "holder_entity_id": holder_str,
                        "status": "inanimate",
                        "rulebook_ref": "luat_nen_goc.txt#L209-L212",
                    },
                )
            sess_perm_chk = self._get_session_row(conn, world_id)
            smeta_perm_chk = _loads(sess_perm_chk["session_meta_json"], {})
            obs_perms_chk = (
                smeta_perm_chk.get("observer_permissions", [])
                if isinstance(smeta_perm_chk, dict)
                else []
            )
            if isinstance(obs_perms_chk, list) and any(
                isinstance(op, dict) and str(op.get("permission_id") or "") == permission_id
                for op in obs_perms_chk
            ):
                raise PermissionDeniedError(
                    f"Sim-chat cannot create or shadow permission '{permission_id}' because it collides "
                    "with an Out-chat observer permission.",
                    details={
                        "permission_id": permission_id,
                        "rulebook_ref": "luat_nen_goc.txt#L46-L58,L575-L595",
                    },
                )

        existing = conn.execute(
            "SELECT * FROM permissions WHERE world_id = ? AND permission_id = ?",
            (world_id, permission_id),
        ).fetchone()
        if existing is not None and from_sim and existing["effective_layer"] != "sim_only":
            raise PermissionDeniedError(
                f"Sim-chat cannot modify permission '{permission_id}' at layer '{existing['effective_layer']}'.",
                details={"permission_id": permission_id, "effective_layer": existing["effective_layer"]},
            )
        if existing is None:
            conn.execute(
                """
                INSERT INTO permissions (
                    permission_id, world_id, holder_entity_id, target_scope, domain_scope,
                    conditions, limits, effective_layer, status,
                    granted_at_revision, updated_at_revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    permission_id,
                    world_id,
                    holder_str,
                    target_scope,
                    domain_scope,
                    conditions,
                    limits,
                    effective_layer,
                    status,
                    revision_id,
                    revision_id,
                    now,
                    now,
                ),
            )
        else:
            conn.execute(
                """
                UPDATE permissions
                SET holder_entity_id = ?, target_scope = ?, domain_scope = ?,
                    conditions = ?, limits = ?, effective_layer = ?, status = ?,
                    updated_at_revision = ?, updated_at = ?
                WHERE world_id = ? AND permission_id = ?
                """,
                (
                    holder_str,
                    target_scope,
                    domain_scope,
                    conditions,
                    limits,
                    effective_layer,
                    status,
                    revision_id,
                    now,
                    world_id,
                    permission_id,
                ),
            )
        if not from_sim and raw_can_unlock is not None:
            self._set_permission_unlock_flag(
                conn,
                world_id=world_id,
                permission_id=permission_id,
                enabled=bool(raw_can_unlock),
                revision_id=revision_id,
                now=now,
            )
        return permission_id

    def _has_active_outchat_premise(
        self, conn: sqlite3.Connection, world_id: str
    ) -> bool:
        r_row = conn.execute(
            "SELECT 1 FROM world_rules WHERE world_id = ? AND status = 'active' AND rule_kind = 'outchat_premise' LIMIT 1",
            (world_id,),
        ).fetchone()
        if r_row is not None:
            return True
        t_row = conn.execute(
            "SELECT 1 FROM active_threads WHERE world_id = ? AND status = 'active' AND thread_kind = 'outchat_premise' LIMIT 1",
            (world_id,),
        ).fetchone()
        return t_row is not None

    def _upsert_item(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        revision_id: str,
        data: dict[str, Any],
        now: str,
        allowed_keys: frozenset[str] = ITEM_KEYS,
        context: str = "item_updates",
        from_sim: bool = False,
        actor_entity_id: str | None = None,
        event_actor_ids: set[str] | None = None,
        env_event_locs: set[str] | None = None,
        has_public_env_event: bool = False,
        before_entity_locs: dict[str, str] | None = None,
        before_item_states: dict[str, tuple[Any, str]] | None = None,
    ) -> str:
        _validate_dict_keys(data, allowed_keys, context=context)
        if data.get("properties") is not None and not isinstance(data["properties"], dict):
            raise ValidationError(
                f"{context} 'properties' must be a JSON object (dict).",
                details={"context": context},
            )
        if from_sim:
            if data.get("properties") is not None:
                _reject_internal_underscore_keys(data["properties"], context=f"{context}.properties")
            if data.get("properties_json") is not None:
                _reject_internal_underscore_keys(
                    _loads(data.get("properties_json"), {}), context=f"{context}.properties_json"
                )
        acq_basis = data.get("acquisition_basis")
        acq_reason = data.get("acquisition_reason")
        if acq_basis is not None:
            acq_basis_str = str(acq_basis).strip().lower()
            if acq_basis_str not in VALID_ACQUISITION_BASES:
                raise ValidationError(
                    f"Invalid acquisition_basis '{acq_basis}' in {context}. "
                    f"Must be one of {sorted(VALID_ACQUISITION_BASES)}.",
                    details={
                        "acquisition_basis": acq_basis,
                        "valid_acquisition_bases": sorted(VALID_ACQUISITION_BASES),
                    },
                )
            if acq_basis_str == "outchat_premise" and not self._has_active_outchat_premise(
                conn, world_id
            ):
                raise PermissionDeniedError(
                    "Rejected: acquisition_basis='outchat_premise' claimed in Sim-chat, "
                    "but no active Out-chat premise exists in this world.",
                    details={
                        "acquisition_basis": acq_basis_str,
                        "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                    },
                )
        else:
            acq_basis_str = None
        acq_reason_clean = str(acq_reason or "").strip()
        access_basis_clean = _opt_str(data, "access_basis", "").strip()

        req_holder = data.get("owner_or_holder")
        req_holder_row = None
        if req_holder is not None and str(req_holder).strip():
            req_holder_row = conn.execute(
                "SELECT status, location_ref FROM entities WHERE world_id = ? AND entity_id = ?",
                (world_id, str(req_holder).strip()),
            ).fetchone()
            if req_holder_row is not None and req_holder_row["status"] in ("deleted", "pruned_by_rollback"):
                raise NotFoundError(
                    f"Cannot assign item '{data.get('name') or data.get('item_id') or ''}' to entity "
                    f"'{req_holder}' because its system status is '{req_holder_row['status']}' "
                    "(deleted/pruned entities cannot hold items; freeform strings, None, or 'dead' corpses remain allowed).",
                    details={
                        "owner_or_holder": str(req_holder),
                        "entity_status": req_holder_row["status"],
                        "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                    },
                )

        item_id = data.get("item_id") or _new_id("item")
        existing = conn.execute(
            "SELECT * FROM items_and_resources WHERE world_id = ? AND item_id = ?",
            (world_id, item_id),
        ).fetchone()
        if existing is None:
            name = data.get("name")
            if not name:
                raise ValidationError(f"Item '{item_id}' requires 'name' when created.")
            op_state = _normalize_operational_state(
                data.get("operational_state"), default="operational", context=context
            )
            if from_sim and op_state == "deleted":
                raise ValidationError(
                    f"Sim-chat cannot create a brand-new item '{name}' already in operational_state='deleted'.",
                    details={
                        "item_id": item_id,
                        "operational_state": op_state,
                        "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                    },
                )
            if from_sim and (not acq_basis_str or not acq_reason_clean):
                raise ValidationError(
                    f"Creating new item '{name}' in Sim-chat requires BOTH 'acquisition_basis' "
                    f"(one of {sorted(VALID_ACQUISITION_BASES)}) AND non-empty 'acquisition_reason'. "
                    "Self-check before retrying: infer from the character's actual capabilities, realm/tier, "
                    "current state, and world laws whether they can genuinely obtain or manifest this item "
                    "(do NOT indulge the user or invent unowned items; if implausible, do not create it "
                    "and narrate failure / empty inventory instead).",
                    details={
                        "item_id": item_id,
                        "name": str(name),
                        "valid_acquisition_bases": sorted(VALID_ACQUISITION_BASES),
                        "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                    },
                )
            create_qty = _opt_float(data, "quantity", 1.0, context=context)
            if create_qty < 0:
                raise ValidationError(
                    f"Item '{name}' quantity cannot be negative (got {create_qty}).",
                    details={
                        "item_id": item_id,
                        "quantity": create_qty,
                        "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                    },
                )
            props = (
                dict(data["properties"])
                if data.get("properties") is not None
                else _loads(data.get("properties_json"), {})
            )
            if not isinstance(props, dict):
                props = {}
            if acq_basis_str or acq_reason_clean:
                props["_acquisition"] = {
                    "basis": acq_basis_str or ("sim_unspecified" if from_sim else "outchat"),
                    "reason": acq_reason_clean,
                    "revision_id": revision_id,
                }
            create_loc_raw = _opt_str(data, "location_ref", "")
            create_holder = data.get("owner_or_holder")
            ch_row = (
                conn.execute(
                    "SELECT location_ref FROM entities WHERE world_id = ? AND entity_id = ?",
                    (world_id, str(create_holder).strip()),
                ).fetchone()
                if create_holder is not None and str(create_holder).strip()
                else None
            )
            if ch_row is not None and create_loc_raw.strip():
                if _norm_loc(ch_row["location_ref"]) and _norm_loc(create_loc_raw) != _norm_loc(ch_row["location_ref"]):
                    props["_stored_at_location"] = True
            # Remote planting guard on Sim-chat creation (§13/§15):
            # Prevent actor at room A from spawning a new item directly into a non-acting entity's
            # inventory in room B without `access_basis` (parallel scenes where holder acts in `events` stay allowed!).
            if (
                from_sim
                and not access_basis_clean
                and ch_row is not None
                and actor_entity_id
                and str(actor_entity_id).strip().lower() not in OBSERVER_HOLDER_IDS
            ):
                act_id_c = str(actor_entity_id).strip()
                ch_id_c = str(create_holder).strip()
                ch_is_new_entity = (
                    before_entity_locs is not None and ch_id_c not in before_entity_locs
                )
                if (
                    ch_id_c != act_id_c
                    and not ch_is_new_entity
                    and not (event_actor_ids and ch_id_c in event_actor_ids)
                ):
                    act_row_c = conn.execute(
                        "SELECT location_ref FROM entities WHERE world_id = ? AND entity_id = ?",
                        (world_id, act_id_c),
                    ).fetchone()
                    act_loc_c_now = str(act_row_c["location_ref"] or "").strip() if act_row_c else ""
                    act_loc_c_before = (before_entity_locs or {}).get(act_id_c, "")
                    ch_loc_c_now = str(ch_row["location_ref"] or "").strip()
                    ch_loc_c_before = (before_entity_locs or {}).get(ch_id_c, "")
                    c_coloc_now = bool(act_loc_c_now and ch_loc_c_now and _norm_loc(act_loc_c_now) == _norm_loc(ch_loc_c_now))
                    c_coloc_before = bool(act_loc_c_before and ch_loc_c_before and _norm_loc(act_loc_c_before) == _norm_loc(ch_loc_c_before))
                    if act_loc_c_now and ch_loc_c_now and not c_coloc_now and not c_coloc_before:
                        raise InvalidItemError(
                            f"Cannot create new item '{name}' directly in remote entity '{ch_id_c}'s inventory "
                            f"at '{ch_loc_c_now}' while actor '{act_id_c}' is at '{act_loc_c_now}' in Sim-chat "
                            "without 'access_basis' explaining the remote mechanism (or having that entity act in 'events').",
                            details={
                                "item_id": item_id,
                                "name": str(name),
                                "target_holder": ch_id_c,
                                "target_location_ref": ch_loc_c_now,
                                "actor_entity_id": act_id_c,
                                "actor_location_ref": act_loc_c_now,
                                "reason": "remote_create_without_access_basis",
                                "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                            },
                        )
            conn.execute(
                """
                INSERT INTO items_and_resources (
                    item_id, world_id, name, item_kind, owner_or_holder,
                    location_ref, operational_state, quantity,
                    access_conditions, cost_or_depletion, properties_json,
                    created_at_revision, updated_at_revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id,
                    world_id,
                    str(name),
                    _opt_str(data, "item_kind", "object"),
                    create_holder,
                    create_loc_raw,
                    op_state,
                    create_qty,
                    _to_text_or_json(data.get("access_conditions", "")),
                    _to_text_or_json(data.get("cost_or_depletion", "")),
                    _dumps(props),
                    revision_id,
                    revision_id,
                    now,
                    now,
                ),
            )
            return item_id

        has_effective_fields = any(
            k not in ("item_id", "operation") and (v is not None or k == "owner_or_holder")
            for k, v in data.items()
        )
        if not has_effective_fields:
            raise ValidationError(
                f"Item update for '{item_id}' provides no fields to update. "
                f"Allowed keys: {sorted(allowed_keys)}.",
                details={"item_id": item_id, "allowed_keys": sorted(allowed_keys)},
            )
        cur = dict(existing)
        if from_sim and cur["operational_state"] == "deleted":
            raise InvalidItemError(
                f"Cannot update deleted item '{item_id}' in Sim-chat.",
                details={
                    "item_id": item_id,
                    "reason": "deleted",
                    "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                },
            )
        op_state = (
            _normalize_operational_state(
                data.get("operational_state"),
                default=cur["operational_state"],
                context=context,
            )
            if "operational_state" in data and data.get("operational_state") is not None
            else cur["operational_state"]
        )
        if from_sim and op_state == "deleted":
            raise PermissionDeniedError(
                f"Sim-chat cannot set existing item '{item_id}' ({cur['name']}) to operational_state='deleted'. "
                "Use 'broken', 'depleted', or 'disabled' for in-world destruction/exhaustion; "
                "administrative item deletion is Out-chat only.",
                details={
                    "item_id": item_id,
                    "operational_state": "deleted",
                    "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                },
            )
        is_restoring_state = (
            cur["operational_state"] in ("broken", "depleted", "disabled", "sealed")
            and op_state in ("operational", "damaged")
        ) or (
            cur["operational_state"] == "damaged"
            and op_state == "operational"
        )
        if (
            from_sim
            and is_restoring_state
            and (not acq_basis_str or not acq_reason_clean)
        ):
            raise ValidationError(
                f"Restoring item '{item_id}' ({cur['name']}) from '{cur['operational_state']}' to "
                f"'{op_state}' in Sim-chat requires BOTH 'acquisition_basis' "
                f"(one of {sorted(VALID_ACQUISITION_BASES)}) AND non-empty 'acquisition_reason'. "
                "Self-check before retrying: infer from the character's actual capabilities, available "
                "tools/resources, and world laws whether this restoration/unsealing is genuinely plausible "
                "(do NOT indulge the user or silently un-break/unseal/refill items without cause).",
                details={
                    "item_id": item_id,
                    "name": cur["name"],
                    "previous_operational_state": cur["operational_state"],
                    "requested_operational_state": op_state,
                    "valid_acquisition_bases": sorted(VALID_ACQUISITION_BASES),
                    "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                },
            )
        new_qty = _opt_float(data, "quantity", float(cur["quantity"]), context=context)
        if new_qty < 0:
            raise ValidationError(
                f"Item '{item_id}' ({cur['name']}) quantity cannot be negative (got {new_qty}).",
                details={
                    "item_id": item_id,
                    "quantity": new_qty,
                    "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                },
            )
        if (
            from_sim
            and "quantity" in data
            and data.get("quantity") is not None
            and new_qty > float(cur["quantity"]) + 1e-9
            and (not acq_basis_str or not acq_reason_clean)
        ):
            raise ValidationError(
                f"Increasing quantity of item '{item_id}' ({cur['name']}) from {cur['quantity']} to "
                f"{new_qty} in Sim-chat requires BOTH 'acquisition_basis' "
                f"(one of {sorted(VALID_ACQUISITION_BASES)}) AND non-empty 'acquisition_reason'. "
                "Self-check before retrying: infer from the character's actual capabilities, resources, "
                "and prior events whether gaining these extra units is genuinely plausible "
                "(do NOT indulge the user or inflate item quantities out of thin air).",
                details={
                    "item_id": item_id,
                    "name": cur["name"],
                    "previous_quantity": cur["quantity"],
                    "requested_quantity": new_qty,
                    "valid_acquisition_bases": sorted(VALID_ACQUISITION_BASES),
                    "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                },
            )
        access_basis_clean = _opt_str(data, "access_basis", "").strip()
        old_holder = cur["owner_or_holder"]
        holder_changed = "owner_or_holder" in data and data["owner_or_holder"] != old_holder
        new_holder = data["owner_or_holder"] if "owner_or_holder" in data else old_holder

        old_holder_row = None
        if old_holder is not None and str(old_holder).strip():
            old_holder_row = conn.execute(
                "SELECT status, location_ref FROM entities WHERE world_id = ? AND entity_id = ?",
                (world_id, str(old_holder).strip()),
            ).fetchone()

        effective_holder_row = req_holder_row if "owner_or_holder" in data else old_holder_row

        # Cross-location ownership transfer / pickup / relocation / forced-drop guard in Sim-chat (§13/§15):
        # Allow naturally when colocated at EITHER start-of-turn (handover before leaving)
        # OR end-of-turn (walked over then handed over). Reject only when locations are known
        # and distinct across BOTH start and end of turn without `access_basis`!
        item_loc_now = str(cur["location_ref"] or "").strip()
        if not item_loc_now and old_holder_row is not None:
            item_loc_now = str(old_holder_row["location_ref"] or "").strip()

        b_holder, b_item_loc = (before_item_states or {}).get(
            item_id, (old_holder, str(cur["location_ref"] or "").strip())
        )
        item_loc_before = b_item_loc
        if not item_loc_before and b_holder is not None and str(b_holder).strip():
            item_loc_before = (before_entity_locs or {}).get(str(b_holder).strip(), "")

        if from_sim and holder_changed and req_holder_row is not None:
            new_holder_id = str(new_holder).strip()
            recv_loc_now = str(req_holder_row["location_ref"] or "").strip()
            recv_loc_before = (before_entity_locs or {}).get(new_holder_id, "")

            colocated_before = bool(recv_loc_before and item_loc_before and _norm_loc(recv_loc_before) == _norm_loc(item_loc_before))
            colocated_now = bool(recv_loc_now and item_loc_now and _norm_loc(recv_loc_now) == _norm_loc(item_loc_now))
            distinct_known = bool(recv_loc_now and item_loc_now and _norm_loc(recv_loc_now) != _norm_loc(item_loc_now))
            if distinct_known and not colocated_before and not colocated_now and not access_basis_clean:
                raise InvalidItemError(
                    f"Cannot transfer/pick up item '{item_id}' ({cur['name']}) at '{item_loc_now}' "
                    f"to entity '{new_holder_id}' at '{recv_loc_now}' in Sim-chat without 'access_basis' "
                    "explaining the remote transfer mechanism (e.g. spatial ring, teleportation, summoning; "
                    "or move both to the same location first).",
                    details={
                        "item_id": item_id,
                        "name": cur["name"],
                        "item_location_ref": item_loc_now,
                        "target_holder": new_holder_id,
                        "target_location_ref": recv_loc_now,
                        "reason": "remote_transfer_without_access_basis",
                        "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                    },
                )

        # Also guard against remote relocation (pulling an item from another room — including
        # clearing location_ref='' on a remotely stored item!) and remote stripping
        # (setting owner_or_holder=None or a freeform holder string on a remote entity's item) without access_basis!
        explicit_loc_supplied = "location_ref" in data and data.get("location_ref") is not None
        explicit_loc_str = str(data.get("location_ref") or "").strip() if explicit_loc_supplied else ""
        # Guard against silently stripping/weakening existing access_conditions or cost_or_depletion in Sim-chat (§13)
        if from_sim:
            old_ac_str = str(cur.get("access_conditions") or "").strip()
            old_cost_str = str(cur.get("cost_or_depletion") or "").strip()
            ac_changed = (
                "access_conditions" in data
                and bool(old_ac_str)
                and _to_text_or_json(data["access_conditions"]).strip() != old_ac_str
            )
            cost_changed = (
                "cost_or_depletion" in data
                and bool(old_cost_str)
                and _to_text_or_json(data["cost_or_depletion"]).strip() != old_cost_str
            )
            if (ac_changed or cost_changed) and not (acq_basis_str and acq_reason_clean):
                raise ValidationError(
                    f"Modifying or clearing existing 'access_conditions' / 'cost_or_depletion' on item "
                    f"'{item_id}' ({cur['name']}) in Sim-chat requires 'acquisition_basis' and 'acquisition_reason' "
                    "explaining the valid in-world mechanism (e.g. unsealing, reforging, lifting curse; "
                    "self-check character capabilities per §13).",
                    details={
                        "item_id": item_id,
                        "name": cur["name"],
                        "previous_access_conditions": old_ac_str,
                        "previous_cost_or_depletion": old_cost_str,
                        "reason": "restriction_modification_without_basis",
                        "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                    },
                )

        if (
            from_sim
            and not access_basis_clean
            and actor_entity_id
            and str(actor_entity_id).strip().lower() not in OBSERVER_HOLDER_IDS
        ):
            act_id = str(actor_entity_id).strip()
            act_row = conn.execute(
                "SELECT location_ref FROM entities WHERE world_id = ? AND entity_id = ?",
                (world_id, act_id),
            ).fetchone()
            act_loc_now = str(act_row["location_ref"] or "").strip() if act_row else ""
            act_loc_before = (before_entity_locs or {}).get(act_id, "")
            actor_coloc_before = bool(act_loc_before and item_loc_before and _norm_loc(act_loc_before) == _norm_loc(item_loc_before))
            actor_coloc_now = bool(act_loc_now and item_loc_now and _norm_loc(act_loc_now) == _norm_loc(item_loc_now))
            actor_distinct_known = bool(act_loc_now and item_loc_now and _norm_loc(act_loc_now) != _norm_loc(item_loc_now))
            old_holder_str = str(old_holder).strip() if old_holder is not None else ""
            old_holder_loc_now = str(old_holder_row["location_ref"] or "").strip() if old_holder_row is not None else ""
            old_holder_loc_before = (before_entity_locs or {}).get(old_holder_str, "") if old_holder_str else ""
            old_holder_coloc = bool(
                (old_holder_loc_now and item_loc_now and _norm_loc(old_holder_loc_now) == _norm_loc(item_loc_now))
                or (old_holder_loc_before and item_loc_before and _norm_loc(old_holder_loc_before) == _norm_loc(item_loc_before))
            )
            old_holder_acted_colocated = bool(
                old_holder_str
                and old_holder_coloc
                and event_actor_ids
                and old_holder_str in event_actor_ids
            )

            # 1) Remote stripping / forced drop (owner_or_holder -> None or freeform string)
            if (
                holder_changed
                and req_holder_row is None
                and actor_distinct_known
                and not actor_coloc_before
                and not actor_coloc_now
                and not old_holder_acted_colocated
            ):
                raise InvalidItemError(
                    f"Cannot strip or reassign holder of remote item '{item_id}' ({cur['name']}) at "
                    f"'{item_loc_now}' from actor '{act_id}' at '{act_loc_now}' in Sim-chat without "
                    "'access_basis' explaining the remote mechanism (or having the colocated holder act).",
                    details={
                        "item_id": item_id,
                        "name": cur["name"],
                        "item_location_ref": item_loc_now,
                        "actor_entity_id": act_id,
                        "actor_location_ref": act_loc_now,
                        "reason": "remote_strip_without_access_basis",
                        "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                    },
                )

            # 2) Remote teleportation via location_ref change — both pulling an item from a remote
            #    source room (including clearing location_ref='' on a remotely stored item) AND
            #    pushing/dropping/storing an item straight into a remote destination room nobody reached!
            effective_target_loc = explicit_loc_str
            if explicit_loc_supplied and not effective_target_loc and effective_holder_row is not None:
                effective_target_loc = str(effective_holder_row["location_ref"] or "").strip()
            if (
                explicit_loc_supplied
                and effective_target_loc
                and item_loc_now
                and _norm_loc(effective_target_loc) != _norm_loc(item_loc_now)
            ):
                target_norm = _norm_loc(effective_target_loc)
                il_now_n_r = _norm_loc(item_loc_now)
                il_bef_n_r = _norm_loc(item_loc_before)
                src_norms_r = {n for n in (il_bef_n_r, il_now_n_r) if n}
                carrier_moved = False
                if before_entity_locs and src_norms_r:
                    cur_ent_rows = conn.execute(
                        "SELECT entity_id, location_ref FROM entities WHERE world_id = ? AND status NOT IN ('pruned_by_rollback', 'deleted')",
                        (world_id,),
                    ).fetchall()
                    for cer in cur_ent_rows:
                        ceid = str(cer["entity_id"])
                        if (
                            _norm_loc(before_entity_locs.get(ceid, "")) in src_norms_r
                            and _norm_loc(cer["location_ref"]) == target_norm
                        ):
                            carrier_moved = True
                            break
                has_matching_env_reloc = bool(
                    has_public_env_event
                    or (
                        env_event_locs
                        and (
                            target_norm in env_event_locs
                            or (il_now_n_r and il_now_n_r in env_event_locs)
                            or (il_bef_n_r and il_bef_n_r in env_event_locs)
                        )
                    )
                )
                if (
                    actor_distinct_known
                    and not actor_coloc_before
                    and not actor_coloc_now
                    and not old_holder_acted_colocated
                ):
                    env_reloc_safe = bool(
                        has_matching_env_reloc
                        and not holder_changed
                        and target_norm != _norm_loc(act_loc_now)
                    )
                    if not carrier_moved and not env_reloc_safe and (
                        target_norm == _norm_loc(act_loc_now)
                        or not old_holder_str
                        or old_holder_str == act_id
                        or old_holder_row is not None
                    ):
                        raise InvalidItemError(
                            f"Cannot relocate remote item '{item_id}' ({cur['name']}) from '{item_loc_now}' "
                            f"to '{effective_target_loc}' while actor '{act_id}' is at '{act_loc_now}' in Sim-chat "
                            "without 'access_basis' explaining the remote transport/telekinesis mechanism "
                            "(or moving a carrier from that location).",
                            details={
                                "item_id": item_id,
                                "name": cur["name"],
                                "item_location_ref": item_loc_now,
                                "requested_location_ref": effective_target_loc,
                                "actor_entity_id": act_id,
                                "actor_location_ref": act_loc_now,
                                "reason": "remote_relocation_without_access_basis",
                                "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                            },
                        )
                elif bool(act_loc_now or act_loc_before):
                    actor_reached_target = bool(
                        (act_loc_now and _norm_loc(act_loc_now) == target_norm)
                        or (act_loc_before and _norm_loc(act_loc_before) == target_norm)
                    )
                    old_holder_reached_target = bool(
                        old_holder_acted_colocated
                        and (
                            (old_holder_loc_now and _norm_loc(old_holder_loc_now) == target_norm)
                            or (old_holder_loc_before and _norm_loc(old_holder_loc_before) == target_norm)
                        )
                    )
                    new_holder_reached_target = False
                    if holder_changed and req_holder_row is not None:
                        nh_id_r = str(new_holder).strip()
                        nh_now_r = str(req_holder_row["location_ref"] or "").strip()
                        nh_bef_r = (before_entity_locs or {}).get(nh_id_r, "")
                        new_holder_reached_target = bool(
                            (nh_now_r and _norm_loc(nh_now_r) == target_norm)
                            or (nh_bef_r and _norm_loc(nh_bef_r) == target_norm)
                        )
                    if (
                        not actor_reached_target
                        and not old_holder_reached_target
                        and not new_holder_reached_target
                        and not carrier_moved
                        and not has_matching_env_reloc
                    ):
                        raise InvalidItemError(
                            f"Cannot drop, store, or relocate item '{item_id}' ({cur['name']}) from '{item_loc_now}' "
                            f"to remote destination '{effective_target_loc}' while actor '{act_id}' is at '{act_loc_now}' "
                            "in Sim-chat without 'access_basis' explaining the remote transport/throwing/spatial "
                            "mechanism (or moving the actor/carrier to the destination).",
                            details={
                                "item_id": item_id,
                                "name": cur["name"],
                                "item_location_ref": item_loc_now,
                                "requested_location_ref": effective_target_loc,
                                "actor_entity_id": act_id,
                                "actor_location_ref": act_loc_now,
                                "reason": "remote_relocation_without_access_basis",
                                "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                            },
                        )

            # 3) Remote physical alteration (breaking, depleting, draining quantity, mutating properties)
            #    of an item located in a different room without access_basis or a colocated actor in events!
            state_changed_rem = "operational_state" in data and op_state != cur["operational_state"]
            qty_changed_rem = "quantity" in data and abs(new_qty - float(cur["quantity"])) > 1e-9
            props_changed_rem = (
                data.get("properties") is not None or data.get("properties_json") is not None
            )
            if (
                (state_changed_rem or qty_changed_rem or props_changed_rem)
                and actor_distinct_known
                and not actor_coloc_before
                and not actor_coloc_now
                and not old_holder_acted_colocated
            ):
                any_coloc_ev_actor = False
                il_now_n = _norm_loc(item_loc_now)
                il_bef_n = _norm_loc(item_loc_before)
                has_matching_env_event = bool(
                    has_public_env_event
                    or (
                        env_event_locs
                        and (
                            (il_now_n and il_now_n in env_event_locs)
                            or (il_bef_n and il_bef_n in env_event_locs)
                        )
                    )
                )
                if not has_matching_env_event and event_actor_ids:
                    ev_a_list = sorted(a for a in event_actor_ids if a.lower() not in OBSERVER_HOLDER_IDS)
                    if ev_a_list:
                        ph_ev = ",".join("?" for _ in ev_a_list)
                        ev_a_rows = conn.execute(
                            f"SELECT entity_id, location_ref FROM entities WHERE world_id = ? AND entity_id IN ({ph_ev})",
                            (world_id, *ev_a_list),
                        ).fetchall()
                        for ear in ev_a_rows:
                            ea_id = str(ear["entity_id"])
                            ea_now = _norm_loc(ear["location_ref"])
                            ea_bef = _norm_loc((before_entity_locs or {}).get(ea_id, ""))
                            if (il_now_n and ea_now == il_now_n) or (il_bef_n and ea_bef == il_bef_n):
                                any_coloc_ev_actor = True
                                break
                if not any_coloc_ev_actor and not has_matching_env_event:
                    raise InvalidItemError(
                        f"Cannot modify state/quantity/properties of remote item '{item_id}' ({cur['name']}) at "
                        f"'{item_loc_now}' while actor '{act_id}' is at '{act_loc_now}' in Sim-chat without "
                        "'access_basis' explaining the remote mechanism (or having a colocated entity act in 'events').",
                        details={
                            "item_id": item_id,
                            "name": cur["name"],
                            "item_location_ref": item_loc_now,
                            "actor_entity_id": act_id,
                            "actor_location_ref": act_loc_now,
                            "reason": "remote_modify_without_access_basis",
                            "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                        },
                    )
        elif from_sim and not access_basis_clean and not actor_entity_id and event_actor_ids:
            # Multi-scene omitted-actor guard (§11/§13): when top-level actor_entity_id is omitted
            # across parallel rooms (no observer acting), items must still be reached by an active
            # scene actor, a bridging carrier moving source->destination, or a matching env event.
            has_obs_ev_m = any(
                a and str(a).strip().lower() in OBSERVER_HOLDER_IDS for a in event_actor_ids
            )
            if not has_obs_ev_m and item_loc_now:
                non_obs_ev_m = sorted(
                    str(a).strip()
                    for a in event_actor_ids
                    if a and str(a).strip().lower() not in OBSERVER_HOLDER_IDS
                )
                active_ev_locs: set[str] = set()
                if non_obs_ev_m:
                    ph_m = ",".join("?" for _ in non_obs_ev_m)
                    ev_rows_m = conn.execute(
                        f"SELECT entity_id, location_ref FROM entities WHERE world_id = ? AND entity_id IN ({ph_m})",
                        (world_id, *non_obs_ev_m),
                    ).fetchall()
                    for r_m in ev_rows_m:
                        eid_m = str(r_m["entity_id"])
                        ln_m = _norm_loc(r_m["location_ref"])
                        lb_m = _norm_loc((before_entity_locs or {}).get(eid_m, ""))
                        if ln_m:
                            active_ev_locs.add(ln_m)
                        if lb_m:
                            active_ev_locs.add(lb_m)
                if active_ev_locs:
                    il_now_m = _norm_loc(item_loc_now)
                    il_bef_m = _norm_loc(item_loc_before)
                    src_norms_m = {n for n in (il_bef_m, il_now_m) if n}
                    old_h_str_m = str(old_holder).strip() if old_holder is not None else ""
                    old_h_in_ev = bool(old_h_str_m and old_h_str_m in event_actor_ids)
                    source_reachable_m = bool(
                        (il_now_m and il_now_m in active_ev_locs)
                        or (il_bef_m and il_bef_m in active_ev_locs)
                        or old_h_in_ev
                    )
                    # M1) Remote strip in multi-scene
                    if holder_changed and req_holder_row is None and not source_reachable_m:
                        raise InvalidItemError(
                            f"Cannot strip or reassign holder of remote item '{item_id}' ({cur['name']}) at "
                            f"'{item_loc_now}' in multi-scene Sim-chat when no active event actor is at that "
                            "location without 'access_basis'.",
                            details={
                                "item_id": item_id,
                                "name": cur["name"],
                                "item_location_ref": item_loc_now,
                                "reason": "remote_strip_without_access_basis",
                                "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                            },
                        )
                    # M2) Remote cross-room relocation (pull or push/drop) in multi-scene
                    effective_target_loc_m = explicit_loc_str
                    if (
                        explicit_loc_supplied
                        and not effective_target_loc_m
                        and effective_holder_row is not None
                    ):
                        effective_target_loc_m = str(effective_holder_row["location_ref"] or "").strip()
                    if (
                        explicit_loc_supplied
                        and effective_target_loc_m
                        and _norm_loc(effective_target_loc_m) != il_now_m
                    ):
                        target_norm_m = _norm_loc(effective_target_loc_m)
                        has_env_reloc_m = bool(
                            has_public_env_event
                            or (
                                env_event_locs
                                and (
                                    target_norm_m in env_event_locs
                                    or (il_now_m and il_now_m in env_event_locs)
                                    or (il_bef_m and il_bef_m in env_event_locs)
                                )
                            )
                        )
                        same_entity_bridged = False
                        if before_entity_locs and src_norms_m:
                            cur_ent_rows_m = conn.execute(
                                "SELECT entity_id, location_ref FROM entities WHERE world_id = ? AND status NOT IN ('pruned_by_rollback', 'deleted')",
                                (world_id,),
                            ).fetchall()
                            for cer_m in cur_ent_rows_m:
                                ceid_m = str(cer_m["entity_id"])
                                locs_pair = {
                                    _norm_loc(before_entity_locs.get(ceid_m, "")),
                                    _norm_loc(cer_m["location_ref"]),
                                }
                                if (locs_pair & src_norms_m) and (target_norm_m in locs_pair):
                                    same_entity_bridged = True
                                    break
                        env_ok_m = bool(
                            has_env_reloc_m
                            and (
                                source_reachable_m
                                or (not holder_changed and target_norm_m not in active_ev_locs)
                            )
                        )
                        if not same_entity_bridged and not env_ok_m:
                            raise InvalidItemError(
                                f"Cannot drop, store, or relocate item '{item_id}' ({cur['name']}) from "
                                f"'{item_loc_now}' to remote destination '{effective_target_loc_m}' in "
                                "multi-scene Sim-chat when no actor or carrier moved between those locations "
                                "without 'access_basis'.",
                                details={
                                    "item_id": item_id,
                                    "name": cur["name"],
                                    "item_location_ref": item_loc_now,
                                    "requested_location_ref": effective_target_loc_m,
                                    "reason": "remote_relocation_without_access_basis",
                                    "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                                },
                            )
                    # M3) Remote physical alteration (state/quantity/properties) in multi-scene
                    state_changed_m = "operational_state" in data and op_state != cur["operational_state"]
                    qty_changed_m = "quantity" in data and abs(new_qty - float(cur["quantity"])) > 1e-9
                    props_changed_m = (
                        data.get("properties") is not None or data.get("properties_json") is not None
                    )
                    if (state_changed_m or qty_changed_m or props_changed_m) and not source_reachable_m:
                        has_env_mod_m = bool(
                            has_public_env_event
                            or (
                                env_event_locs
                                and (
                                    (il_now_m and il_now_m in env_event_locs)
                                    or (il_bef_m and il_bef_m in env_event_locs)
                                )
                            )
                        )
                        if not has_env_mod_m:
                            raise InvalidItemError(
                                f"Cannot modify state/quantity/properties of remote item '{item_id}' "
                                f"({cur['name']}) at '{item_loc_now}' in multi-scene Sim-chat when no active "
                                "event actor or world_law event is at that location without 'access_basis'.",
                                details={
                                    "item_id": item_id,
                                    "name": cur["name"],
                                    "item_location_ref": item_loc_now,
                                    "reason": "remote_modify_without_access_basis",
                                    "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                                },
                            )

        # Unified location convention for held vs stored vs dropped items:
        # 1) When assigned to a real entity, normalize location_ref='' (follows holder) unless
        #    caller explicitly specifies a DIFFERENT storage location_ref (e.g. kept in a vault).
        # 2) When dropped (owner_or_holder=None) from a real entity without explicit location_ref,
        #    automatically stamp the dropping holder's current location_ref.
        # 3) Freeform org holders (not in entities table) keep location_ref unchanged.
        mark_stored_flag: bool | None = None
        if holder_changed and new_holder is None and old_holder_row is not None:
            mark_stored_flag = False
            if explicit_loc_supplied and explicit_loc_str:
                final_loc = explicit_loc_str
            else:
                old_h_loc = str(old_holder_row["location_ref"] or "").strip()
                if not old_h_loc and old_holder is not None:
                    old_h_loc = (before_entity_locs or {}).get(str(old_holder).strip(), "")
                final_loc = old_h_loc or str(cur["location_ref"] or "")
        elif holder_changed and req_holder_row is not None:
            holder_cur_loc = str(req_holder_row["location_ref"] or "").strip()
            if explicit_loc_supplied and explicit_loc_str and _norm_loc(explicit_loc_str) != _norm_loc(holder_cur_loc):
                final_loc = explicit_loc_str
                mark_stored_flag = True
            else:
                final_loc = ""
                mark_stored_flag = False
        elif explicit_loc_supplied:
            if (
                effective_holder_row is not None
                and explicit_loc_str
                and _norm_loc(explicit_loc_str) == _norm_loc(effective_holder_row["location_ref"])
            ):
                final_loc = ""
                mark_stored_flag = False
            elif effective_holder_row is not None and not explicit_loc_str:
                final_loc = ""
                mark_stored_flag = False
            elif effective_holder_row is not None and explicit_loc_str:
                final_loc = explicit_loc_str
                mark_stored_flag = True
            else:
                final_loc = explicit_loc_str
        else:
            final_loc = str(cur["location_ref"] or "")

        cur_props_existing = _loads(cur["properties_json"], {})
        if not isinstance(cur_props_existing, dict):
            cur_props_existing = {}
        props = (
            dict(data["properties"])
            if data.get("properties") is not None
            else _loads(data.get("properties_json"), dict(cur_props_existing))
        )
        if not isinstance(props, dict):
            props = {}
        # Preserve existing internal system keys (e.g. _acquisition) across Sim-chat property updates
        if from_sim:
            for sys_k, sys_v in cur_props_existing.items():
                if str(sys_k).startswith("_") and sys_k not in props:
                    props[sys_k] = sys_v
        if mark_stored_flag is True:
            props["_stored_at_location"] = True
        elif mark_stored_flag is False:
            props.pop("_stored_at_location", None)
        if acq_basis_str or acq_reason_clean:
            props["_acquisition"] = {
                "basis": acq_basis_str or ("sim_unspecified" if from_sim else "outchat"),
                "reason": acq_reason_clean,
                "revision_id": revision_id,
            }
        if access_basis_clean:
            props["_last_access_basis"] = {
                "basis": access_basis_clean,
                "revision_id": revision_id,
            }
        conn.execute(
            """
            UPDATE items_and_resources
            SET name = ?,
                item_kind = ?,
                owner_or_holder = ?,
                location_ref = ?,
                operational_state = ?,
                quantity = ?,
                access_conditions = ?,
                cost_or_depletion = ?,
                properties_json = ?,
                updated_at_revision = ?,
                updated_at = ?
            WHERE world_id = ? AND item_id = ?
            """,
            (
                _opt_str(data, "name", cur["name"]),
                _opt_str(data, "item_kind", cur["item_kind"]),
                new_holder,
                final_loc,
                op_state,
                new_qty,
                _to_text_or_json(data["access_conditions"])
                if data.get("access_conditions") is not None
                else cur["access_conditions"],
                _to_text_or_json(data["cost_or_depletion"])
                if data.get("cost_or_depletion") is not None
                else cur["cost_or_depletion"],
                _dumps(props),
                revision_id,
                now,
                world_id,
                item_id,
            ),
        )
        return item_id

    def _consume_or_use_item(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        revision_id: str,
        usage: dict[str, Any],
        now: str,
        allowed_keys: frozenset[str] = ITEM_USAGE_KEYS,
        context: str = "item_usages",
        actor_entity_id: str | None = None,
        event_actor_ids: set[str] | None = None,
        before_entity_locs: dict[str, str] | None = None,
        before_item_states: dict[str, tuple[Any, str]] | None = None,
    ) -> dict[str, Any]:
        _validate_dict_keys(usage, allowed_keys, context=context)
        item_id = usage.get("item_id")
        if not item_id:
            raise InvalidItemError("Item usage entry is missing 'item_id'.")
        row = conn.execute(
            "SELECT * FROM items_and_resources WHERE world_id = ? AND item_id = ?",
            (world_id, item_id),
        ).fetchone()
        if row is None:
            raise InvalidItemError(
                f"Cannot use/consume item '{item_id}': item does not exist.",
                details={
                    "item_id": item_id,
                    "reason": "not_found",
                    "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                },
            )
        cur = dict(row)
        if cur["operational_state"] == "deleted":
            raise InvalidItemError(
                f"Cannot use/consume item '{item_id}' ({cur['name']}): item was deleted.",
                details={
                    "item_id": item_id,
                    "reason": "deleted",
                    "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                },
            )
        raw_qty = (
            usage["consume_quantity"]
            if usage.get("consume_quantity") is not None
            else usage.get("quantity")
        )
        consume_qty = (
            0.0
            if raw_qty is None
            else _opt_float({"consume_quantity": raw_qty}, "consume_quantity", 0.0, context=context)
        )
        if consume_qty < 0:
            raise InvalidItemError(
                f"consume_quantity for item '{item_id}' cannot be negative.",
                details={"item_id": item_id, "consume_quantity": consume_qty},
            )
        override_reason = _opt_str(usage, "override_reason", "").strip()
        if cur["operational_state"] not in ("operational", "damaged"):
            # Allow non-consumptive physical reuse (e.g., broken sword hilt, empty bottle)
            # ONLY when caller explicitly provides `override_reason` and `consume_quantity == 0`.
            if not (override_reason and consume_qty == 0.0):
                raise InvalidItemError(
                    f"Cannot use/consume item '{item_id}' ({cur['name']}): "
                    f"operational_state is '{cur['operational_state']}' (must be 'operational' or 'damaged'; "
                    "for non-consumptive physical reuse of a broken/depleted/sealed object, pass 'override_reason' with consume_quantity=0).",
                    details={
                        "item_id": item_id,
                        "name": cur["name"],
                        "operational_state": cur["operational_state"],
                        "reason": "not_operational",
                        "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                    },
                )
        new_qty = float(cur["quantity"]) - consume_qty
        if consume_qty > 0 and new_qty < -1e-9:
            raise InvalidItemError(
                f"Cannot consume {consume_qty} of item '{item_id}' ({cur['name']}): "
                f"only {cur['quantity']} available.",
                details={
                    "item_id": item_id,
                    "available_quantity": cur["quantity"],
                    "consume_quantity": consume_qty,
                    "reason": "insufficient_quantity",
                    "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                },
            )
        new_qty = max(0.0, new_qty)
        if usage.get("new_operational_state"):
            new_state = _normalize_operational_state(
                usage["new_operational_state"],
                default=cur["operational_state"],
                context=context,
            )
        elif consume_qty > 0 and new_qty <= 0.0:
            new_state = "depleted"
        else:
            new_state = cur["operational_state"]
        if new_state == "deleted":
            raise PermissionDeniedError(
                f"Item usage cannot set item '{item_id}' ({cur['name']}) to operational_state='deleted'; "
                "use 'broken', 'depleted', or 'disabled' for in-world destruction, or delete_item via Out-chat.",
                details={
                    "item_id": item_id,
                    "new_operational_state": "deleted",
                    "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                },
            )
        is_restoring_via_use = (
            cur["operational_state"] in ("broken", "depleted", "disabled", "sealed")
            and new_state in ("operational", "damaged")
        ) or (
            cur["operational_state"] == "damaged"
            and new_state == "operational"
        )
        if is_restoring_via_use:
            raise InvalidItemError(
                f"Cannot restore/unseal item '{item_id}' ({cur['name']}) from '{cur['operational_state']}' "
                f"to '{new_state}' via item_usages/operation='use'. Use item_updates with 'acquisition_basis' "
                "and 'acquisition_reason' so restoration plausibility is explicitly verified (§13/§15).",
                details={
                    "item_id": item_id,
                    "previous_operational_state": cur["operational_state"],
                    "requested_operational_state": new_state,
                    "reason": "restoration_via_usage_forbidden",
                    "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                },
            )

        # Remote-access enforcement (§13/§15):
        # - If actor and item have KNOWN distinct locations at BOTH start-of-turn and end-of-turn,
        #   require explicit `access_basis` (e.g. summoned weapon, spatial ring, telekinesis).
        # - If either location is unknown/empty (e.g. non-spatial worlds), never false-block.
        access_basis = _opt_str(usage, "access_basis", "").strip()
        remote_access_note: str | None = None
        if actor_entity_id:
            actor_row = conn.execute(
                "SELECT location_ref FROM entities WHERE world_id = ? AND entity_id = ?",
                (world_id, actor_entity_id),
            ).fetchone()
            actor_loc_now = str(actor_row["location_ref"] or "").strip() if actor_row else ""
            actor_loc_before = (before_entity_locs or {}).get(str(actor_entity_id), "")

            item_loc_now = str(cur.get("location_ref") or "").strip()
            holder_id = cur.get("owner_or_holder")
            holder_id_str = str(holder_id).strip() if holder_id is not None else ""
            holder_row = (
                conn.execute(
                    "SELECT location_ref FROM entities WHERE world_id = ? AND entity_id = ?",
                    (world_id, holder_id_str),
                ).fetchone()
                if holder_id_str
                else None
            )
            if not item_loc_now and holder_row is not None:
                item_loc_now = str(holder_row["location_ref"] or "").strip()

            b_holder, b_item_loc = (before_item_states or {}).get(
                item_id, (holder_id, str(cur.get("location_ref") or "").strip())
            )
            item_loc_before = b_item_loc
            if not item_loc_before and b_holder is not None and str(b_holder).strip():
                item_loc_before = (before_entity_locs or {}).get(str(b_holder).strip(), "")

            colocated_before = bool(actor_loc_before and item_loc_before and _norm_loc(actor_loc_before) == _norm_loc(item_loc_before))
            colocated_now = bool(actor_loc_now and item_loc_now and _norm_loc(actor_loc_now) == _norm_loc(item_loc_now))
            # Parallel multi-scene support: if the item's own colocated holder acted in `events`
            # this turn, allow the holder to consume/use their own item even when top-level
            # `actor_entity_id` is another character in a different scene!
            holder_loc_now = str(holder_row["location_ref"] or "").strip() if holder_row is not None else ""
            holder_loc_before = (before_entity_locs or {}).get(holder_id_str, "") if holder_id_str else ""
            holder_acted_colocated = bool(
                holder_row is not None
                and holder_id_str
                and event_actor_ids
                and holder_id_str in event_actor_ids
                and (
                    (holder_loc_now and item_loc_now and _norm_loc(holder_loc_now) == _norm_loc(item_loc_now))
                    or (holder_loc_before and item_loc_before and _norm_loc(holder_loc_before) == _norm_loc(item_loc_before))
                )
            )
            if actor_loc_now and item_loc_now and _norm_loc(actor_loc_now) != _norm_loc(item_loc_now):
                remote_access_note = (
                    f"Item '{item_id}' is at '{item_loc_now}' (holder={holder_id}) "
                    f"while actor '{actor_entity_id}' is at '{actor_loc_now}'."
                )
                if not colocated_before and not colocated_now and not holder_acted_colocated and not access_basis:
                    raise InvalidItemError(
                        f"Cannot use/consume item '{item_id}' ({cur['name']}) at '{item_loc_now}' "
                        f"from actor '{actor_entity_id}' at '{actor_loc_now}' without 'access_basis' "
                        "explaining the remote access mechanism (e.g. summoned weapon, spatial ring, telekinesis; "
                        "self-check whether the character's actual capabilities allow remote access).",
                        details={
                            "item_id": item_id,
                            "name": cur["name"],
                            "item_location_ref": item_loc_now,
                            "actor_entity_id": actor_entity_id,
                            "actor_location_ref": actor_loc_now,
                            "reason": "remote_use_without_access_basis",
                            "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                        },
                    )
            elif (not actor_loc_now or not item_loc_now) and holder_id and holder_id != actor_entity_id:
                remote_access_note = (
                    f"Item '{item_id}' is held by '{holder_id}' with unspecified location "
                    f"(actor_loc={actor_loc_now!r}, item_loc={item_loc_now!r})."
                )
        elif not access_basis and event_actor_ids:
            # Multi-scene omitted-actor usage guard (§13): require item's holder or location to match
            # at least one active non-observer actor in `events` unless observer is explicitly acting.
            has_obs_u = any(
                a and str(a).strip().lower() in OBSERVER_HOLDER_IDS for a in event_actor_ids
            )
            if not has_obs_u:
                item_loc_now_u = str(cur.get("location_ref") or "").strip()
                holder_id_u = cur.get("owner_or_holder")
                holder_id_u_str = str(holder_id_u).strip() if holder_id_u is not None else ""
                holder_row_u = (
                    conn.execute(
                        "SELECT location_ref FROM entities WHERE world_id = ? AND entity_id = ?",
                        (world_id, holder_id_u_str),
                    ).fetchone()
                    if holder_id_u_str
                    else None
                )
                if not item_loc_now_u and holder_row_u is not None:
                    item_loc_now_u = str(holder_row_u["location_ref"] or "").strip()
                b_holder_u, b_item_loc_u = (before_item_states or {}).get(
                    item_id, (holder_id_u, str(cur.get("location_ref") or "").strip())
                )
                item_loc_bef_u = b_item_loc_u
                if not item_loc_bef_u and b_holder_u is not None and str(b_holder_u).strip():
                    item_loc_bef_u = (before_entity_locs or {}).get(str(b_holder_u).strip(), "")
                non_obs_u = sorted(
                    str(a).strip()
                    for a in event_actor_ids
                    if a and str(a).strip().lower() not in OBSERVER_HOLDER_IDS
                )
                active_locs_u: set[str] = set()
                if non_obs_u:
                    ph_u = ",".join("?" for _ in non_obs_u)
                    for r_u in conn.execute(
                        f"SELECT entity_id, location_ref FROM entities WHERE world_id = ? AND entity_id IN ({ph_u})",
                        (world_id, *non_obs_u),
                    ).fetchall():
                        eid_u = str(r_u["entity_id"])
                        ln_u = _norm_loc(r_u["location_ref"])
                        lb_u = _norm_loc((before_entity_locs or {}).get(eid_u, ""))
                        if ln_u:
                            active_locs_u.add(ln_u)
                        if lb_u:
                            active_locs_u.add(lb_u)
                if active_locs_u and item_loc_now_u:
                    il_now_u = _norm_loc(item_loc_now_u)
                    il_bef_u = _norm_loc(item_loc_bef_u)
                    holder_in_ev_u = bool(holder_id_u_str and holder_id_u_str in event_actor_ids)
                    loc_in_ev_u = bool(
                        (il_now_u and il_now_u in active_locs_u)
                        or (il_bef_u and il_bef_u in active_locs_u)
                    )
                    if not holder_in_ev_u and not loc_in_ev_u:
                        raise InvalidItemError(
                            f"Cannot use/consume remote item '{item_id}' ({cur['name']}) at "
                            f"'{item_loc_now_u}' in multi-scene Sim-chat when neither its holder nor any "
                            "active event actor is at that location without 'access_basis'.",
                            details={
                                "item_id": item_id,
                                "name": cur["name"],
                                "item_location_ref": item_loc_now_u,
                                "reason": "remote_use_without_access_basis",
                                "rulebook_ref": "luat_nen_goc.txt#L349-L375",
                            },
                        )

        conn.execute(
            """
            UPDATE items_and_resources
            SET quantity = ?,
                operational_state = ?,
                updated_at_revision = ?,
                updated_at = ?
            WHERE world_id = ? AND item_id = ?
            """,
            (new_qty, new_state, revision_id, now, world_id, item_id),
        )
        result_obj: dict[str, Any] = {
            "item_id": item_id,
            "previous_quantity": cur["quantity"],
            "new_quantity": new_qty,
            "operational_state": new_state,
        }
        if override_reason:
            result_obj["override_reason"] = override_reason
        if access_basis:
            result_obj["access_basis"] = access_basis
        if remote_access_note:
            result_obj["remote_access_note"] = remote_access_note
        if cur.get("access_conditions"):
            result_obj["access_conditions"] = cur["access_conditions"]
        if cur.get("cost_or_depletion"):
            result_obj["cost_or_depletion"] = cur["cost_or_depletion"]
        return result_obj

    def _insert_memory(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        revision_id: str,
        data: dict[str, Any],
        now: str,
        context: str = "memories",
        allow_system_visibility: bool = True,
    ) -> str:
        _validate_dict_keys(data, MEMORY_KEYS, context=context)
        memory_id = data.get("memory_id") or _new_id("mem")
        if data.get("memory_id"):
            dup_mem = conn.execute(
                "SELECT 1 FROM memories_and_knowledge WHERE memory_id = ?",
                (str(memory_id),),
            ).fetchone()
            if dup_mem is not None:
                raise ValidationError(
                    f"Memory ID '{memory_id}' already exists; use 'memory_updates' (or edit_memory) "
                    "to modify an existing memory, or omit 'memory_id' to auto-generate a unique ID.",
                    details={"memory_id": str(memory_id)},
                )
        owner_entity_id = data.get("owner_entity_id")
        if not owner_entity_id:
            raise ValidationError("Memory record requires 'owner_entity_id'.")
        self._require_active_entity_exists(
            conn,
            world_id=world_id,
            entity_id=str(owner_entity_id),
            role="owner_entity_id",
        )
        record_type = _opt_str(data, "record_type", "memory")
        if record_type not in VALID_RECORD_TYPES:
            raise ValidationError(
                f"Invalid record_type '{record_type}'. Must be one of {sorted(VALID_RECORD_TYPES)}."
            )
        epistemic_status = _opt_str(data, "epistemic_status", "confirmed")
        if epistemic_status not in VALID_EPISTEMIC_STATUSES:
            raise ValidationError(
                f"Invalid epistemic_status '{epistemic_status}'. Must be one of {sorted(VALID_EPISTEMIC_STATUSES)}."
            )
        content = data.get("content")
        if not content:
            raise ValidationError("Memory record requires non-empty 'content'.")
        source_basis = _opt_str(data, "source_basis", "")
        raw_tags = data.get("tags")
        tags = [] if raw_tags is None else raw_tags
        if not isinstance(tags, list):
            raise ValidationError("Memory 'tags' must be a list of strings.")
        visibility_status = _opt_str(data, "visibility_status", "active")
        if visibility_status not in VALID_MEMORY_VISIBILITIES:
            raise ValidationError(f"Invalid visibility_status '{visibility_status}'.")
        raw_paradox = data.get("paradox_visible_to")
        paradox_list = [] if raw_paradox is None else raw_paradox
        if not isinstance(paradox_list, list):
            raise ValidationError("'paradox_visible_to' must be a list of entity IDs.")
        if not allow_system_visibility:
            own_stat_row = conn.execute(
                "SELECT status FROM entities WHERE world_id = ? AND entity_id = ?",
                (world_id, owner_entity_id),
            ).fetchone()
            if own_stat_row is not None and str(own_stat_row["status"] or "").lower() == "inanimate":
                raise PermissionDeniedError(
                    f"Sim-chat cannot create new memories for collapsed inanimate empty vessel '{owner_entity_id}' (§7.3 [T4]).",
                    details={
                        "owner_entity_id": owner_entity_id,
                        "status": "inanimate",
                        "rulebook_ref": "luat_nen_goc.txt#L209-L212",
                    },
                )
            if visibility_status != "active":
                raise PermissionDeniedError(
                    f"Sim-chat cannot directly assign system memory visibility_status "
                    f"'{visibility_status}'; only Out-chat T4 detach or rollback may set it.",
                    details={"visibility_status": visibility_status},
                )
            if paradox_list:
                raise PermissionDeniedError(
                    "Sim-chat cannot directly assign 'paradox_visible_to'; "
                    "only Out-chat rollback_to_revision may grant paradox memory visibility.",
                    details={"paradox_visible_to": paradox_list},
                )
            if any(_is_reserved_sim_memory_tag(t) for t in tags):
                raise PermissionDeniedError(
                    "Sim-chat cannot directly attach internal/reserved system erasure or T4 sentinel tags "
                    "when creating a new memory (use memory_updates with erased=true on existing memories).",
                    details={
                        "tags": tags,
                        "rulebook_ref": "luat_nen_goc.txt#L268-L294",
                    },
                )
            if _is_t3_implanted_memory(tags, source_basis) or _is_meta_memory(tags, source_basis):
                raise PermissionDeniedError(
                    "Sim-chat cannot forge Out-chat-reserved memory tags or source_basis "
                    "('t3_implanted', 'meta', 'outchat_meta', 'system_meta', etc.); only Out-chat may create meta/T3 records (§5/§7.3/§22).",
                    details={
                        "tags": tags,
                        "source_basis": source_basis,
                        "rulebook_ref": "luat_nen_goc.txt#L178-L212,L575-L595",
                    },
                )
            _validate_sim_memory_epistemics(
                source_basis=source_basis,
                epistemic_status=epistemic_status,
                context=context,
                require_source=True,
            )

        conn.execute(
            """
            INSERT INTO memories_and_knowledge (
                memory_id, world_id, owner_entity_id, record_type, content,
                epistemic_status, source_basis, tags_json, created_at_revision,
                visibility_status, paradox_visible_to_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                memory_id,
                world_id,
                owner_entity_id,
                record_type,
                str(content),
                epistemic_status,
                source_basis,
                _dumps(tags),
                revision_id,
                visibility_status,
                _dumps(paradox_list),
                now,
                now,
            ),
        )
        if visibility_status == "active":
            self._index_memory_fts(
                conn,
                memory_id=memory_id,
                owner_entity_id=owner_entity_id,
                record_type=record_type,
                content=str(content),
                source_basis=source_basis,
                tags=tags,
            )
        return memory_id

    def _edit_memory(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        data: dict[str, Any],
        now: str,
        context: str = "memory_updates",
        allow_system_visibility: bool = True,
        turn_permission_id: str | None = None,
        turn_actor_entity_id: str | None = None,
        warnings_out: list[dict[str, Any]] | None = None,
    ) -> str:
        _validate_dict_keys(data, MEMORY_UPDATE_KEYS, context=context)
        memory_id = data.get("memory_id")
        if not memory_id or not isinstance(memory_id, str):
            raise ValidationError(f"{context} requires existing 'memory_id'.")
        row = conn.execute(
            "SELECT * FROM memories_and_knowledge WHERE world_id = ? AND memory_id = ?",
            (world_id, memory_id),
        ).fetchone()
        if row is None:
            raise NotFoundError(
                f"Memory '{memory_id}' does not exist.",
                details={"memory_id": memory_id},
            )
        cur = dict(row)
        has_effective = any(
            k not in ("memory_id", "alteration_reason", "permission_id", "actor_entity_id")
            and v is not None
            for k, v in data.items()
        )
        if not has_effective:
            raise ValidationError(
                f"Memory update for '{memory_id}' provides no fields to update.",
                details={"memory_id": memory_id},
            )

        cur_tags = _loads(cur["tags_json"], [])
        if not isinstance(cur_tags, list):
            cur_tags = []
        if data.get("erased") is not None and not isinstance(data["erased"], bool):
            raise ValidationError(f"{context} 'erased' must be a boolean.")
        alteration_reason = _opt_str(data, "alteration_reason", "").strip()

        if data.get("owner_entity_id") is not None and data["owner_entity_id"] != cur["owner_entity_id"]:
            self._require_active_entity_exists(
                conn,
                world_id=world_id,
                entity_id=str(data["owner_entity_id"]),
                role="owner_entity_id",
            )
            owner_entity_id = str(data["owner_entity_id"])
        else:
            owner_entity_id = cur["owner_entity_id"]
        record_type = _opt_str(data, "record_type", cur["record_type"])
        if record_type not in VALID_RECORD_TYPES:
            raise ValidationError(f"Invalid record_type '{record_type}'.")
        epistemic_status = _opt_str(data, "epistemic_status", cur["epistemic_status"])
        if epistemic_status not in VALID_EPISTEMIC_STATUSES:
            raise ValidationError(f"Invalid epistemic_status '{epistemic_status}'.")
        content = _opt_str(data, "content", cur["content"])
        if not content:
            raise ValidationError("Memory 'content' cannot be empty.")
        source_basis = (
            _opt_str(data, "source_basis", "")
            if "source_basis" in data and data["source_basis"] is not None
            else cur["source_basis"]
        )
        if data.get("tags") is not None:
            if not isinstance(data["tags"], list):
                raise ValidationError("Memory 'tags' must be a list of strings.")
            tags = [str(t) for t in data["tags"]]
            if not allow_system_visibility and any(
                _is_reserved_sim_memory_tag(t) for t in tags
            ):
                raise PermissionDeniedError(
                    "Sim-chat cannot directly manipulate internal/reserved system erasure or T4 sentinel tags "
                    "in 'tags' (use the boolean 'erased' field instead).",
                    details={
                        "memory_id": memory_id,
                        "rulebook_ref": "luat_nen_goc.txt#L268-L294",
                    },
                )
            # Preserve internal erased origin tags unless explicitly toggled via `erased`
            if _is_erased_memory(cur_tags) and data.get("erased") is not False:
                for etag in cur_tags:
                    if str(etag) in _INTERNAL_ERASED_TAGS and str(etag) not in tags:
                        tags.append(str(etag))
        else:
            tags = list(cur_tags)
        if data.get("erased") is True:
            if ERASED_MEMORY_TAG not in tags:
                tags.append(ERASED_MEMORY_TAG)
            if allow_system_visibility:
                tags = [t for t in tags if str(t) != ERASED_SIM_TAG]
                if ERASED_OUTCHAT_TAG not in tags:
                    tags.append(ERASED_OUTCHAT_TAG)
            else:
                if ERASED_OUTCHAT_TAG not in tags and ERASED_SIM_TAG not in tags:
                    tags.append(ERASED_SIM_TAG)
        elif data.get("erased") is False:
            tags = [t for t in tags if str(t) not in _INTERNAL_ERASED_TAGS]

        visibility_status = _opt_str(data, "visibility_status", cur["visibility_status"])
        if visibility_status not in VALID_MEMORY_VISIBILITIES:
            raise ValidationError(f"Invalid visibility_status '{visibility_status}'.")
        if data.get("paradox_visible_to") is not None:
            if not isinstance(data["paradox_visible_to"], list):
                raise ValidationError("'paradox_visible_to' must be a list of entity IDs.")
            paradox_list = data["paradox_visible_to"]
        else:
            paradox_list = _loads(cur["paradox_visible_to_json"], [])

        if not allow_system_visibility:
            if "source_basis" in data and data["source_basis"] is not None and not source_basis.strip():
                raise ValidationError(
                    f"Sim-chat ({context}) cannot clear 'source_basis' on existing memory '{memory_id}' to empty.",
                    details={
                        "memory_id": memory_id,
                        "rulebook_ref": "luat_nen_goc.txt#L268-L294",
                    },
                )
            if "source_basis" in data or "epistemic_status" in data:
                _validate_sim_memory_epistemics(
                    source_basis=source_basis,
                    epistemic_status=epistemic_status,
                    context=context,
                    require_source=False,
                )
            if owner_entity_id != cur["owner_entity_id"]:
                raise PermissionDeniedError(
                    f"Sim-chat cannot directly reassign owner_entity_id of existing memory '{memory_id}' "
                    f"from '{cur['owner_entity_id']}' to '{owner_entity_id}'. Per §10 knowledge isolation, "
                    "to share, read, or steal knowledge in Sim-chat, create a new memory on the recipient "
                    "with an appropriate 'source_basis' (and if memory was stolen/wiped from the original "
                    "holder, mark the original record with erased=true + alteration_reason).",
                    details={
                        "memory_id": memory_id,
                        "current_owner_entity_id": cur["owner_entity_id"],
                        "requested_owner_entity_id": owner_entity_id,
                        "rulebook_ref": "luat_nen_goc.txt#L268-L294",
                    },
                )
            if cur["visibility_status"] != "active":
                raise PermissionDeniedError(
                    f"Sim-chat cannot edit memory '{memory_id}' with system visibility_status "
                    f"'{cur['visibility_status']}'.",
                    details={
                        "memory_id": memory_id,
                        "visibility_status": cur["visibility_status"],
                        "rulebook_ref": "luat_nen_goc.txt#L268-L294",
                    },
                )
            cur_owner_row = conn.execute(
                "SELECT status FROM entities WHERE world_id = ? AND entity_id = ?",
                (world_id, cur["owner_entity_id"]),
            ).fetchone()
            if cur_owner_row is not None and cur_owner_row["status"] in (
                "deleted",
                "pruned_by_rollback",
            ):
                raise NotFoundError(
                    f"Cannot edit memory '{memory_id}' in Sim-chat because owner entity "
                    f"'{cur['owner_entity_id']}' has system status '{cur_owner_row['status']}'.",
                    details={
                        "memory_id": memory_id,
                        "owner_entity_id": cur["owner_entity_id"],
                        "owner_status": cur_owner_row["status"],
                        "rulebook_ref": "luat_nen_goc.txt#L268-L294",
                    },
                )
            if _is_erased_memory(cur_tags):
                is_sim_only_erased = _is_sim_only_erased_memory(
                    cur_tags
                ) and not _is_t3_implanted_memory(cur_tags, cur.get("source_basis"))
                if is_sim_only_erased:
                    if not alteration_reason:
                        raise PermissionDeniedError(
                            f"Rejected: Memory '{memory_id}' was erased in Sim-chat. "
                            "Restoring or editing it requires passing 'alteration_reason' explaining "
                            "the in-world mechanism/capability (e.g. restoration spell/artifact); "
                            "self-check whether the character's actual capabilities permit restoring it.",
                            details={
                                "memory_id": memory_id,
                                "owner_entity_id": cur["owner_entity_id"],
                                "erased": True,
                                "erased_layer": "sim",
                                "rulebook_ref": "luat_nen_goc.txt#L268-L294",
                            },
                        )
                else:
                    erased_perm_id = data.get("permission_id") or turn_permission_id
                    if not erased_perm_id:
                        raise PermissionDeniedError(
                            f"Rejected: Memory '{memory_id}' was erased at the Out-chat layer and cannot be "
                            "edited or restored in Sim-chat without an active Out-chat-granted "
                            "'sim_reality_edit_granted' permission covering memory/mind/reality "
                            "(plus 'alteration_reason'), or a direct Out-chat command.",
                            details={
                                "memory_id": memory_id,
                                "owner_entity_id": cur["owner_entity_id"],
                                "erased": True,
                                "erased_layer": "outchat",
                                "rulebook_ref": "luat_nen_goc.txt#L268-L294",
                            },
                        )
                    self._validate_sim_rule_permission(
                        conn,
                        world_id=world_id,
                        rule_update=data,
                        turn_permission_id=turn_permission_id,
                        turn_actor_entity_id=turn_actor_entity_id,
                        for_memory=True,
                    )
                    if not alteration_reason:
                        raise PermissionDeniedError(
                            f"Rejected: Restoring or editing Out-chat-erased memory '{memory_id}' in Sim-chat "
                            "requires passing 'alteration_reason' explaining how the Out-chat-granted power restores it.",
                            details={
                                "memory_id": memory_id,
                                "owner_entity_id": cur["owner_entity_id"],
                                "erased": True,
                                "erased_layer": "outchat",
                                "rulebook_ref": "luat_nen_goc.txt#L268-L294",
                            },
                        )
            if visibility_status != cur["visibility_status"]:
                raise PermissionDeniedError(
                    f"Sim-chat cannot change memory visibility_status to '{visibility_status}'."
                )
            if data.get("paradox_visible_to") is not None:
                raise PermissionDeniedError(
                    "Sim-chat cannot alter 'paradox_visible_to'."
                )
            # Check T3 memory integrity in Sim-chat:
            # 1) HARD BLOCK unmasking a post-cutoff meta blind-spot memory of a T3 host.
            # 2) ALWAYS protect t3_implanted memories even if a legacy/manual T3 host lacks a cutoff.
            session = self._get_session_row(conn, world_id)
            t3_cutoff_map = self._get_t3_cutoff_map(conn, world_id, session)
            owner_cutoff = t3_cutoff_map.get(str(cur["owner_entity_id"]))
            if owner_cutoff is not None:
                mem_rev = conn.execute(
                    "SELECT seq_no FROM revisions WHERE revision_id = ?",
                    (cur["created_at_revision"],),
                ).fetchone()
                mem_seq = int(mem_rev["seq_no"]) if mem_rev is not None else None
                was_meta = _is_meta_memory(cur_tags, cur.get("source_basis"))
                now_meta = _is_meta_memory(tags, source_basis)
                if was_meta and mem_seq is not None and mem_seq > owner_cutoff:
                    raise T3GuardrailError(
                        f"Rejected: Sim-chat cannot unmask, erase, refute, or modify post-cutoff meta memory '{memory_id}' "
                        "of a T3 host (strict blind-spot isolation per §7.3 [T3]).",
                        details={"memory_id": memory_id, "owner_entity_id": cur["owner_entity_id"]},
                    )
            if _is_t3_implanted_memory(cur_tags, cur.get("source_basis")):
                # T3 implanted memory is an Out-chat-level construct (§7.3 [T3]):
                # natural Sim-chat powers CANNOT alter/erase it — requires an Out-chat-granted
                # `sim_reality_edit_granted` permission covering memory/mind/reality AND `alteration_reason`.
                mem_perm_id = data.get("permission_id") or turn_permission_id
                if not mem_perm_id:
                    raise T3GuardrailError(
                        f"Rejected: Memory '{memory_id}' is an Out-chat T3 implanted memory (§7.3 [T3]). "
                        "Natural Sim-chat powers cannot alter or erase it; requires an active Out-chat-granted "
                        "'sim_reality_edit_granted' permission covering memory/mind (plus 'alteration_reason'), "
                        "or a direct Out-chat command.",
                        details={"memory_id": memory_id, "owner_entity_id": cur["owner_entity_id"]},
                    )
                try:
                    self._validate_sim_rule_permission(
                        conn,
                        world_id=world_id,
                        rule_update=data,
                        turn_permission_id=turn_permission_id,
                        turn_actor_entity_id=turn_actor_entity_id,
                        for_memory=True,
                    )
                except PermissionDeniedError as perm_exc:
                    raise T3GuardrailError(
                        f"Rejected T3 memory alteration for '{memory_id}': {perm_exc}",
                        details={
                            "memory_id": memory_id,
                            "owner_entity_id": cur["owner_entity_id"],
                            **(perm_exc.details or {}),
                        },
                    ) from perm_exc
                if not alteration_reason:
                    raise T3GuardrailError(
                        f"Rejected: Memory '{memory_id}' is a T3 implanted meta-memory. Per §7.3 [T3], "
                        "do NOT auto-erase or soften it to smooth the story. Pass 'alteration_reason' "
                        "explaining how the Out-chat-granted power alters/erases this memory.",
                        details={"memory_id": memory_id, "owner_entity_id": cur["owner_entity_id"]},
                    )
            else:
                # 3) Prevent Sim-chat from promoting a normal memory into Out-chat-reserved t3_implanted / meta tier!
                was_meta_any = _is_meta_memory(cur_tags, cur.get("source_basis"))
                now_meta_any = _is_meta_memory(tags, source_basis)
                if _is_t3_implanted_memory(tags, source_basis) or (not was_meta_any and now_meta_any):
                    raise PermissionDeniedError(
                        f"Sim-chat cannot promote normal memory '{memory_id}' into Out-chat-reserved "
                        "'t3_implanted' or 'meta' memory tier (§5/§7.3/§22).",
                        details={
                            "memory_id": memory_id,
                            "tags": tags,
                            "source_basis": source_basis,
                            "rulebook_ref": "luat_nen_goc.txt#L178-L212,L575-L595",
                        },
                    )
                # 4) Protect Out-chat meta memories (especially on T1/T3 hosts!) from casual unmasking/tampering in Sim-chat!
                if was_meta_any:
                    meta_perm_id = data.get("permission_id") or turn_permission_id
                    if not meta_perm_id:
                        raise PermissionDeniedError(
                            f"Rejected: Memory '{memory_id}' is an Out-chat 'meta' memory and cannot be "
                            "unmasked, edited, or erased in Sim-chat (prevents leaking meta knowledge to T1/T3 hosts per §7.3) "
                            "without an active Out-chat-granted 'sim_reality_edit_granted' permission + 'alteration_reason'.",
                            details={
                                "memory_id": memory_id,
                                "owner_entity_id": cur["owner_entity_id"],
                                "rulebook_ref": "luat_nen_goc.txt#L178-L212",
                            },
                        )
                    self._validate_sim_rule_permission(
                        conn,
                        world_id=world_id,
                        rule_update=data,
                        turn_permission_id=turn_permission_id,
                        turn_actor_entity_id=turn_actor_entity_id,
                        for_memory=True,
                    )
                    if not alteration_reason:
                        raise PermissionDeniedError(
                            f"Rejected: Modifying Out-chat 'meta' memory '{memory_id}' in Sim-chat requires "
                            "'alteration_reason' explaining the authorized power.",
                            details={
                                "memory_id": memory_id,
                                "owner_entity_id": cur["owner_entity_id"],
                                "rulebook_ref": "luat_nen_goc.txt#L178-L212",
                            },
                        )
                elif not _is_erased_memory(cur_tags):
                    # 5) §10 (L291) confirmed/active memory integrity in Sim-chat:
                    #    Confirmed knowledge cannot silently vanish or be downgraded without
                    #    an explicit forgetting, contradiction, or memory-alteration mechanism.
                    if data.get("erased") is True and not alteration_reason:
                        raise ValidationError(
                            f"Rejected: Erasing active memory '{memory_id}' in Sim-chat requires passing "
                            "'alteration_reason' explaining the in-world forgetting, memory-wipe, or "
                            "cognitive-alteration mechanism (§10). Do NOT silently drop active memories.",
                            details={
                                "memory_id": memory_id,
                                "owner_entity_id": cur["owner_entity_id"],
                                "reason": "erase_memory_without_alteration_reason",
                                "rulebook_ref": "luat_nen_goc.txt#L268-L294",
                            },
                        )
                    if (
                        cur["epistemic_status"] == "confirmed"
                        and epistemic_status != "confirmed"
                        and not alteration_reason
                    ):
                        raise ValidationError(
                            f"Rejected: Downgrading confirmed memory '{memory_id}' to '{epistemic_status}' "
                            "in Sim-chat requires passing 'alteration_reason' explaining the contradicting "
                            "evidence, illusion reveal, or memory-alteration mechanism (§10).",
                            details={
                                "memory_id": memory_id,
                                "owner_entity_id": cur["owner_entity_id"],
                                "previous_epistemic_status": cur["epistemic_status"],
                                "requested_epistemic_status": epistemic_status,
                                "reason": "downgrade_confirmed_memory_without_alteration_reason",
                                "rulebook_ref": "luat_nen_goc.txt#L268-L294",
                            },
                        )
                    if (
                        warnings_out is not None
                        and cur["epistemic_status"] == "confirmed"
                        and "content" in data
                        and content.strip() != str(cur["content"] or "").strip()
                        and not alteration_reason
                        and data.get("erased") is not True
                    ):
                        warnings_out.append(
                            {
                                "code": "CONFIRMED_MEMORY_CONTENT_MODIFIED_WITHOUT_REASON",
                                "memory_id": memory_id,
                                "owner_entity_id": cur["owner_entity_id"],
                                "message": (
                                    f"Confirmed memory '{memory_id}' content was updated in Sim-chat without "
                                    "'alteration_reason'. Per §10 (L291), clarifying/appending detail is fine, "
                                    "but if this alters or contradicts established knowledge, pass "
                                    "'alteration_reason' explaining the in-world mechanism."
                                ),
                                "rulebook_ref": "luat_nen_goc.txt#L268-L294",
                            }
                        )

        conn.execute(
            """
            UPDATE memories_and_knowledge
            SET owner_entity_id = ?, record_type = ?, content = ?,
                epistemic_status = ?, source_basis = ?, tags_json = ?,
                visibility_status = ?, paradox_visible_to_json = ?, updated_at = ?
            WHERE world_id = ? AND memory_id = ?
            """,
            (
                owner_entity_id,
                record_type,
                content,
                epistemic_status,
                source_basis,
                _dumps(tags),
                visibility_status,
                _dumps(paradox_list),
                now,
                world_id,
                memory_id,
            ),
        )
        self._remove_memory_fts(conn, memory_id)
        rev_row = conn.execute(
            "SELECT status, seq_no FROM revisions WHERE revision_id = ?",
            (cur["created_at_revision"],),
        ).fetchone()
        owner_row = conn.execute(
            "SELECT status FROM entities WHERE world_id = ? AND entity_id = ?",
            (world_id, owner_entity_id),
        ).fetchone()
        w_row = conn.execute(
            "SELECT metadata_json FROM worlds WHERE world_id = ?",
            (world_id,),
        ).fetchone()
        floor_seq = _get_reset_floor_seq(dict(w_row)) if w_row is not None else 0
        if (
            rev_row is not None
            and rev_row["status"] == "active"
            and int(rev_row["seq_no"]) >= floor_seq
            and visibility_status == "active"
            and not _is_erased_memory(tags)
            and owner_row is not None
            and owner_row["status"] not in ("pruned_by_rollback", "deleted")
        ):
            self._index_memory_fts(
                conn,
                memory_id=memory_id,
                owner_entity_id=owner_entity_id,
                record_type=record_type,
                content=content,
                source_basis=source_basis,
                tags=tags,
            )

        # Keep mirrored T2 cross-host observer log synchronized ONLY when:
        # (a) Out-chat directly edits/erases the record (allow_system_visibility=True), OR
        # (b) The memory belongs to the CURRENTLY active T2 host.
        # Wiping a FORMER host's mind in Sim-chat after T2 moved to another host MUST NOT
        # wipe the T2 Observer's continuous cross-host memory (§7.3 [T2]).
        sess_sync = self._get_session_row(conn, world_id)
        is_current_t2_host = (
            sess_sync["mode"] == "possessing"
            and sess_sync["possession_mode"] == "T2"
            and str(sess_sync.get("host_entity_id") or "") == str(cur["owner_entity_id"])
        )
        if allow_system_visibility or is_current_t2_host:
            smeta_sync = _loads(sess_sync["session_meta_json"], {})
            if isinstance(smeta_sync, dict) and isinstance(smeta_sync.get("t2_observer_memories"), list):
                t2_list = smeta_sync["t2_observer_memories"]
                t2_changed = False
                new_t2_list: list[Any] = []
                erased_now = _is_erased_memory(tags)
                for item in t2_list:
                    if isinstance(item, dict) and item.get("memory_id") == memory_id:
                        t2_changed = True
                        if erased_now:
                            continue
                        updated_item = dict(item)
                        updated_item["content"] = content
                        updated_item["epistemic_status"] = epistemic_status
                        new_t2_list.append(updated_item)
                    else:
                        new_t2_list.append(item)
                if t2_changed:
                    smeta_sync["t2_observer_memories"] = new_t2_list
                    conn.execute(
                        "UPDATE user_session_state SET session_meta_json = ?, updated_at = ? WHERE world_id = ?",
                        (_dumps(smeta_sync), now, world_id),
                    )
        return memory_id

    def _upsert_relationship(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        revision_id: str,
        data: dict[str, Any],
        now: str,
        context: str = "relationships",
        from_sim: bool = False,
    ) -> str:
        _validate_dict_keys(data, RELATIONSHIP_KEYS, context=context)
        if data.get("details") is not None and not isinstance(data["details"], dict):
            raise ValidationError(
                f"{context} 'details' must be a JSON object (dict).",
                details={"context": context},
            )
        if from_sim:
            if data.get("details") is not None:
                _reject_internal_underscore_keys(data["details"], context=f"{context}.details")
            if data.get("details_json") is not None:
                _reject_internal_underscore_keys(
                    _loads(data.get("details_json"), {}), context=f"{context}.details_json"
                )
        rel_id = data.get("relationship_id") or _new_id("rel")
        from_id = data.get("from_entity_id")
        to_id = data.get("to_entity_id")
        rel_type = data.get("relation_type")
        if from_id:
            self._require_active_entity_exists(
                conn, world_id=world_id, entity_id=str(from_id), role="from_entity_id"
            )
        if to_id:
            self._require_active_entity_exists(
                conn, world_id=world_id, entity_id=str(to_id), role="to_entity_id"
            )
        existing = conn.execute(
            "SELECT * FROM relationships WHERE world_id = ? AND relationship_id = ?",
            (world_id, rel_id),
        ).fetchone()
        if existing is None and not data.get("relationship_id") and from_id and to_id and rel_type:
            # Avoid duplicate active relationship rows when caller updates (from, to, relation_type)
            # without repeating relationship_id.
            rel_type_norm = unicodedata.normalize("NFC", str(rel_type).strip()).casefold()
            cand_rels = conn.execute(
                """
                SELECT * FROM relationships
                WHERE world_id = ? AND from_entity_id = ? AND to_entity_id = ? AND status = 'active'
                ORDER BY updated_at DESC, rowid DESC
                """,
                (world_id, str(from_id), str(to_id)),
            ).fetchall()
            for cr in cand_rels:
                if (
                    unicodedata.normalize("NFC", str(cr["relation_type"] or "").strip()).casefold()
                    == rel_type_norm
                ):
                    existing = cr
                    rel_id = str(cr["relationship_id"])
                    break
        if existing is None:
            if not from_id or not to_id or not rel_type:
                raise ValidationError(
                    "Relationship requires 'from_entity_id', 'to_entity_id', and 'relation_type'."
                )
            details = (
                data["details"]
                if data.get("details") is not None
                else _loads(data.get("details_json"), {})
            )
            strength_val = (
                _opt_float(data, "strength", 0.0, context=context)
                if data.get("strength") is not None
                else None
            )
            conn.execute(
                """
                INSERT INTO relationships (
                    relationship_id, world_id, from_entity_id, to_entity_id,
                    relation_type, strength, details_json, status,
                    created_at_revision, updated_at_revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rel_id,
                    world_id,
                    from_id,
                    to_id,
                    str(rel_type),
                    strength_val,
                    _dumps(details),
                    _opt_str(data, "status", "active"),
                    revision_id,
                    revision_id,
                    now,
                    now,
                ),
            )
            return rel_id

        has_effective_fields = any(
            k != "relationship_id" and (v is not None or k == "strength")
            for k, v in data.items()
        )
        if not has_effective_fields:
            raise ValidationError(
                f"Relationship update for '{rel_id}' provides no fields to update. "
                f"Allowed keys: {sorted(RELATIONSHIP_KEYS)}.",
                details={"relationship_id": rel_id, "allowed_keys": sorted(RELATIONSHIP_KEYS)},
            )
        cur = dict(existing)
        details = (
            data["details"]
            if data.get("details") is not None
            else _loads(data.get("details_json"), _loads(cur["details_json"], {}))
        )
        if "strength" in data:
            strength_val = (
                _opt_float(data, "strength", 0.0, context=context)
                if data["strength"] is not None
                else None
            )
        else:
            strength_val = cur["strength"]
        conn.execute(
            """
            UPDATE relationships
            SET from_entity_id = ?, to_entity_id = ?, relation_type = ?,
                strength = ?, details_json = ?, status = ?,
                updated_at_revision = ?, updated_at = ?
            WHERE world_id = ? AND relationship_id = ?
            """,
            (
                from_id or cur["from_entity_id"],
                to_id or cur["to_entity_id"],
                str(rel_type or cur["relation_type"]),
                strength_val,
                _dumps(details),
                _opt_str(data, "status", cur["status"]),
                revision_id,
                now,
                world_id,
                rel_id,
            ),
        )
        return rel_id

    def _insert_event(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        revision_id: str,
        data: dict[str, Any],
        now: str,
        context: str = "events",
        from_sim: bool = False,
        before_entity_locs: dict[str, str] | None = None,
    ) -> str:
        _validate_dict_keys(data, EVENT_KEYS, context=context)
        if data.get("details") is not None and not isinstance(data["details"], dict):
            raise ValidationError(
                f"{context} 'details' must be a JSON object (dict).",
                details={"context": context},
            )
        event_id = data.get("event_id") or _new_id("evt")
        if data.get("event_id"):
            dup_ev = conn.execute(
                "SELECT 1 FROM sim_events WHERE event_id = ?",
                (str(event_id),),
            ).fetchone()
            if dup_ev is not None:
                raise ValidationError(
                    f"Event ID '{event_id}' already exists; omit 'event_id' to auto-generate a unique ID.",
                    details={"event_id": str(event_id)},
                )
        summary = data.get("summary")
        if not summary:
            raise ValidationError("Event requires non-empty 'summary'.")
        cause_source = _opt_str(data, "cause_source", "sim_action")
        if cause_source not in VALID_CAUSE_SOURCES:
            raise ValidationError(
                f"Invalid cause_source '{cause_source}'. Must be one of {sorted(VALID_CAUSE_SOURCES)}."
            )
        raw_details = (
            dict(data["details"])
            if data.get("details") is not None
            else _loads(data.get("details_json"), {})
        )
        details = dict(raw_details) if isinstance(raw_details, dict) else {}
        if from_sim:
            _reject_internal_underscore_keys(details, context=f"{context}.details")
            if "is_host_blind_spot" in details:
                raise PermissionDeniedError(
                    "Sim-chat cannot set Out-chat-reserved 'details.is_host_blind_spot' on events "
                    "(only Out-chat/system may mark T3 host blind spots per §7.3 [T3]/§22).",
                    details={
                        "key": "is_host_blind_spot",
                        "rulebook_ref": "luat_nen_goc.txt#L201-L207,L575-L595",
                    },
                )
        raw_actors = data.get("actor_entity_ids")
        actors = [] if raw_actors is None else raw_actors
        if not isinstance(actors, list):
            raise ValidationError("Event 'actor_entity_ids' must be a list.")
        location_ref = _opt_str(data, "location_ref", "")

        raw_vis = data.get("visibility_scope")
        vis_scope: str | None = None
        if raw_vis is not None and str(raw_vis).strip():
            vis_scope = str(raw_vis).strip().lower()
            if vis_scope not in VALID_EVENT_VISIBILITY_SCOPES:
                raise ValidationError(
                    f"Invalid visibility_scope '{raw_vis}' in {context}. "
                    f"Must be one of {sorted(VALID_EVENT_VISIBILITY_SCOPES)}.",
                    details={
                        "visibility_scope": raw_vis,
                        "valid_visibility_scopes": sorted(VALID_EVENT_VISIBILITY_SCOPES),
                    },
                )
            if from_sim and vis_scope == "outchat_only":
                raise PermissionDeniedError(
                    "Sim-chat cannot create events with visibility_scope='outchat_only'.",
                    details={"visibility_scope": vis_scope},
                )
        elif from_sim or cause_source != "outchat":
            vis_scope = "colocated"

        raw_witnesses = data.get("witness_entity_ids")
        if raw_witnesses is not None:
            if not isinstance(raw_witnesses, list) or not all(
                isinstance(w, str) and w.strip() for w in raw_witnesses
            ):
                raise ValidationError(
                    f"{context} 'witness_entity_ids' must be a list of non-empty entity_id strings."
                )
            explicit_witnesses = [w.strip() for w in raw_witnesses]
            if from_sim and explicit_witnesses:
                for w_eid in explicit_witnesses:
                    if w_eid.lower() in OBSERVER_HOLDER_IDS:
                        continue
                    w_row = conn.execute(
                        "SELECT status FROM entities WHERE world_id = ? AND entity_id = ?",
                        (world_id, w_eid),
                    ).fetchone()
                    if w_row is not None and str(w_row["status"] or "") in ("deleted", "pruned_by_rollback"):
                        raise NotFoundError(
                            f"Event witness_entity_ids cannot reference {w_row['status']} entity '{w_eid}' in Sim-chat.",
                            details={"entity_id": w_eid, "status": w_row["status"]},
                        )
        else:
            explicit_witnesses = []

        # Build clean FTS details BEFORE attaching internal visibility metadata
        fts_details = {
            k: v for k, v in details.items() if not str(k).startswith("_")
        }

        if vis_scope is not None:
            details[INTERNAL_EVENT_VISIBILITY_KEY] = vis_scope
            loc_clean = location_ref.strip()
            actor_strs = [str(a).strip() for a in actors if str(a).strip()]
            if vis_scope == "colocated":
                # Default (§10): entities present at location_ref at START of turn (before_state)
                # ∪ actor_entity_ids ∪ explicit witness_entity_ids (e.g. eavesdropping / telepathy).
                colocated_before = []
                loc_clean_norm = _norm_loc(loc_clean)
                if not loc_clean_norm and actor_strs:
                    # Fallback when AI omits location_ref on a colocated event: infer from actors' shared room
                    non_obs_actors = [a for a in actor_strs if a.lower() not in OBSERVER_HOLDER_IDS]
                    inferred_locs: set[str] = set()
                    if before_entity_locs is not None:
                        for aid in non_obs_actors:
                            al = _norm_loc(before_entity_locs.get(aid, ""))
                            if al:
                                inferred_locs.add(al)
                    if not inferred_locs and non_obs_actors:
                        ph_a = ",".join("?" for _ in non_obs_actors)
                        a_rows = conn.execute(
                            f"SELECT location_ref FROM entities WHERE world_id = ? AND entity_id IN ({ph_a})",
                            (world_id, *non_obs_actors),
                        ).fetchall()
                        for ar in a_rows:
                            al = _norm_loc(ar["location_ref"])
                            if al:
                                inferred_locs.add(al)
                    if len(inferred_locs) == 1:
                        loc_clean_norm = next(iter(inferred_locs))
                if loc_clean_norm and before_entity_locs is not None:
                    colocated_before = [
                        eid for eid, eloc in before_entity_locs.items() if _norm_loc(eloc) == loc_clean_norm
                    ]
                elif loc_clean_norm:
                    col_rows = conn.execute(
                        "SELECT entity_id, location_ref FROM entities WHERE world_id = ? AND status NOT IN ('pruned_by_rollback', 'deleted')",
                        (world_id,),
                    ).fetchall()
                    colocated_before = [
                        str(r["entity_id"]) for r in col_rows if _norm_loc(r["location_ref"]) == loc_clean_norm
                    ]
                witnesses_final = sorted(set(colocated_before) | set(actor_strs) | set(explicit_witnesses))
            elif vis_scope == "witnesses_only":
                # Strictly actor_entity_ids ∪ explicit witness_entity_ids (excludes sleeping/unaware bystanders)
                witnesses_final = sorted(set(actor_strs) | set(explicit_witnesses))
            else:
                witnesses_final = sorted(set(actor_strs) | set(explicit_witnesses))
            details[INTERNAL_EVENT_WITNESSES_KEY] = witnesses_final

        conn.execute(
            """
            INSERT INTO sim_events (
                event_id, world_id, revision_id, event_type, summary,
                details_json, actor_entity_ids_json, location_ref, cause_source, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                world_id,
                revision_id,
                _opt_str(data, "event_type", "action"),
                str(summary),
                _dumps(details),
                _dumps(actors),
                location_ref,
                cause_source,
                now,
            ),
        )
        self._index_event_fts(
            conn,
            event_id=event_id,
            revision_id=revision_id,
            cause_source=cause_source,
            summary=str(summary),
            details=fts_details,
            location_ref=location_ref,
        )
        return event_id

    def _upsert_thread(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        revision_id: str,
        data: dict[str, Any],
        now: str,
        allowed_keys: frozenset[str] = THREAD_KEYS,
        context: str = "thread_updates",
    ) -> str:
        _validate_dict_keys(data, allowed_keys, context=context)
        thread_id = data.get("thread_id") or _new_id("thr")
        existing = conn.execute(
            "SELECT * FROM active_threads WHERE world_id = ? AND thread_id = ?",
            (world_id, thread_id),
        ).fetchone()
        if existing is None:
            thread_kind = _opt_str(data, "thread_kind", "pending_consequence")
            if thread_kind not in VALID_THREAD_KINDS:
                raise ValidationError(
                    f"Invalid thread_kind '{thread_kind}'. Must be one of {sorted(VALID_THREAD_KINDS)}."
                )
            title = data.get("title")
            if not title:
                raise ValidationError(f"Thread '{thread_id}' requires 'title'.")
            status = _opt_str(data, "status", "active")
            if status not in VALID_THREAD_STATUSES:
                raise ValidationError(f"Invalid thread status '{status}'.")
            raw_related = data.get("related_entity_ids")
            related = [] if raw_related is None else raw_related
            if not isinstance(related, list):
                raise ValidationError("Thread 'related_entity_ids' must be a list.")
            conn.execute(
                """
                INSERT INTO active_threads (
                    thread_id, world_id, thread_kind, title, description,
                    related_entity_ids_json, priority, due_trigger, status,
                    created_at_revision, updated_at_revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    thread_id,
                    world_id,
                    thread_kind,
                    str(title),
                    _opt_str(data, "description", ""),
                    _dumps(related),
                    _opt_int(data, "priority", 50, context=context),
                    _opt_str(data, "due_trigger", ""),
                    status,
                    revision_id,
                    revision_id,
                    now,
                    now,
                ),
            )
            return thread_id

        has_effective_fields = any(
            k not in ("thread_id", "premise_override_basis", "permission_id", "actor_entity_id")
            and v is not None
            for k, v in data.items()
        )
        if not has_effective_fields:
            raise ValidationError(
                f"Thread update for '{thread_id}' provides no fields to update. "
                f"Allowed keys: {sorted(THREAD_KEYS)}.",
                details={"thread_id": thread_id, "allowed_keys": sorted(THREAD_KEYS)},
            )
        cur = dict(existing)
        thread_kind = _opt_str(data, "thread_kind", cur["thread_kind"])
        if thread_kind not in VALID_THREAD_KINDS:
            raise ValidationError(f"Invalid thread_kind '{thread_kind}'.")
        status = _opt_str(data, "status", cur["status"])
        if status not in VALID_THREAD_STATUSES:
            raise ValidationError(f"Invalid thread status '{status}'.")
        if data.get("related_entity_ids") is not None:
            related = data["related_entity_ids"]
            if not isinstance(related, list):
                raise ValidationError("Thread 'related_entity_ids' must be a list.")
        else:
            related = _loads(cur["related_entity_ids_json"], [])
        conn.execute(
            """
            UPDATE active_threads
            SET thread_kind = ?, title = ?, description = ?,
                related_entity_ids_json = ?, priority = ?, due_trigger = ?,
                status = ?, updated_at_revision = ?, updated_at = ?
            WHERE world_id = ? AND thread_id = ?
            """,
            (
                thread_kind,
                _opt_str(data, "title", cur["title"]),
                _opt_str(data, "description", cur["description"]),
                _dumps(related),
                _opt_int(data, "priority", int(cur["priority"]), context=context),
                _opt_str(data, "due_trigger", cur["due_trigger"]),
                status,
                revision_id,
                now,
                world_id,
                thread_id,
            ),
        )
        return thread_id

    def _append_audit_log(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        command_type: str,
        revision_id: str | None,
        target_revision_id: str | None,
        payload: dict[str, Any],
        result_summary: str,
        now: str,
    ) -> str:
        audit_id = _new_id("aud")
        conn.execute(
            """
            INSERT INTO outchat_audit_log (
                audit_id, world_id, command_type, revision_id, target_revision_id,
                command_payload_json, result_summary, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                audit_id,
                world_id,
                command_type,
                revision_id,
                target_revision_id,
                _dumps(payload),
                result_summary,
                now,
            ),
        )
        return audit_id

    # ------------------------------------------------------------------
    # Guardrail Verification Helpers
    # ------------------------------------------------------------------

    def _validate_sim_t3_guardrail(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        session: dict[str, Any],
        actor_entity_id: str | None,
        executes_outchat_command: bool,
        outchat_commands: list[dict[str, Any]] | None,
        events: list[dict[str, Any]] | None,
        memories: list[dict[str, Any]] | None,
        rule_updates: list[dict[str, Any]] | None,
    ) -> None:
        t3_session_active = (
            session["mode"] == "possessing" and session["possession_mode"] == "T3"
        )
        t3_host_id = session["host_entity_id"] if t3_session_active else None
        t3_cutoff_ref = (
            session.get("implanted_meta_cutoff_revision") if t3_session_active else None
        )

        # Also inspect explicitly named actor(s) for T3 markers (including detached T3 hosts)
        candidate_actors: set[str] = set()
        if actor_entity_id:
            candidate_actors.add(actor_entity_id)
        for ev in events or []:
            ev_actors = ev.get("actor_entity_ids")
            if isinstance(ev_actors, list):
                for aid in ev_actors:
                    candidate_actors.add(str(aid))

        actor_is_t3 = bool(t3_host_id and (not candidate_actors or t3_host_id in candidate_actors))
        if not actor_is_t3 and candidate_actors:
            placeholders = ",".join("?" for _ in candidate_actors)
            rows = conn.execute(
                f"SELECT entity_id, state_json FROM entities WHERE world_id = ? AND entity_id IN ({placeholders})",
                (world_id, *sorted(candidate_actors)),
            ).fetchall()
            for r in rows:
                st = _loads(r["state_json"], {})
                if isinstance(st, dict) and (
                    st.get("possession_mode") == "T3" or st.get("t3_implanted") is True
                ):
                    actor_is_t3 = True
                    t3_host_id = t3_host_id or r["entity_id"]
                    t3_cutoff_ref = (
                        t3_cutoff_ref
                        or st.get("t3_implanted_meta_cutoff_revision")
                        or st.get("implanted_meta_cutoff_revision")
                    )
                    break

        t3_context = t3_session_active or actor_is_t3

        if executes_outchat_command or (outchat_commands and len(outchat_commands) > 0):
            if t3_context:
                raise T3GuardrailError(
                    "Rejected: T3 host cannot execute or record Out-chat commands in Sim-chat.",
                    details={
                        "host_entity_id": t3_host_id,
                        "implanted_meta_cutoff_revision": t3_cutoff_ref,
                    },
                )
            raise PermissionDeniedError(
                "Rejected: Out-chat commands cannot be executed through commit_sim_turn; "
                "use apply_outchat_command instead."
            )

        # Universal Sim-chat stratification guardrails (T3 raises T3GuardrailError;
        # all other Sim-chat turns raise PermissionDeniedError)
        for ev in events or []:
            ev_details: dict[str, Any] = {}
            if isinstance(ev.get("details"), dict):
                ev_details = ev["details"]
            elif ev.get("details_json") is not None:
                try:
                    parsed_det = _loads(ev.get("details_json"), {})
                    if isinstance(parsed_det, dict):
                        ev_details = parsed_det
                except Exception:
                    ev_details = {}
            ev_cause = _opt_str(ev, "cause_source", "").strip().lower()
            ev_type = _opt_str(ev, "event_type", "").strip().lower()
            if (
                ev_cause == "outchat"
                or ev_type in ("outchat", "outchat_command")
                or ev_details.get("executes_outchat_command") is True
            ):
                if t3_context:
                    raise T3GuardrailError(
                        "Rejected: T3 host cannot record Out-chat command execution events in Sim-chat.",
                        details={
                            "host_entity_id": t3_host_id,
                            "implanted_meta_cutoff_revision": t3_cutoff_ref,
                            "event_summary": ev.get("summary", ""),
                            "cause_source": ev.get("cause_source"),
                        },
                    )
                raise PermissionDeniedError(
                    "Rejected: Sim-chat cannot record Out-chat events (cause_source='outchat' "
                    "or Out-chat execution markers); use apply_outchat_command instead.",
                    details={
                        "event_summary": ev.get("summary", ""),
                        "cause_source": ev.get("cause_source"),
                        "event_type": ev.get("event_type"),
                    },
                )
        for mem in memories or []:
            tags = mem.get("tags") if isinstance(mem.get("tags"), list) else []
            tags_lower = {str(t).strip().lower() for t in tags}
            source_basis = _opt_str(mem, "source_basis", "").strip().lower()
            if (
                source_basis in ("outchat_command_execution", "outchat_execution")
                or "outchat_command" in tags_lower
                or mem.get("executes_outchat_command") is True
            ):
                if t3_context:
                    raise T3GuardrailError(
                        "Rejected: T3 host cannot record execution of Out-chat commands in memory.",
                        details={
                            "host_entity_id": t3_host_id,
                            "implanted_meta_cutoff_revision": t3_cutoff_ref,
                        },
                    )
                raise PermissionDeniedError(
                    "Rejected: Sim-chat cannot record Out-chat command execution in memory; "
                    "use apply_outchat_command instead."
                )
        if t3_context:
            for ru in rule_updates or []:
                if ru.get("rule_kind") == "outchat_premise":
                    raise T3GuardrailError(
                        "Rejected: T3 host cannot create or alter Out-chat premises in Sim-chat.",
                        details={
                            "host_entity_id": t3_host_id,
                            "implanted_meta_cutoff_revision": t3_cutoff_ref,
                        },
                    )

    def _lookup_existing_target_rule(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        rule_update: dict[str, Any],
    ) -> dict[str, Any] | None:
        action = _opt_str(rule_update, "action", "upsert").lower()
        by_sup: dict[str, Any] | None = None
        by_key: dict[str, Any] | None = None
        by_id: dict[str, Any] | None = None

        if rule_update.get("supersedes_rule_id"):
            r = conn.execute(
                "SELECT * FROM world_rules WHERE world_id = ? AND rule_id = ?",
                (world_id, str(rule_update["supersedes_rule_id"])),
            ).fetchone()
            if r is not None:
                by_sup = dict(r)
        if rule_update.get("rule_key"):
            r = conn.execute(
                """
                SELECT * FROM world_rules
                WHERE world_id = ? AND rule_key = ? AND status = 'active'
                ORDER BY rule_version DESC LIMIT 1
                """,
                (world_id, str(rule_update["rule_key"])),
            ).fetchone()
            if r is not None:
                by_key = dict(r)
        if rule_update.get("rule_id"):
            r = conn.execute(
                "SELECT * FROM world_rules WHERE world_id = ? AND rule_id = ?",
                (world_id, str(rule_update["rule_id"])),
            ).fetchone()
            if r is not None:
                by_id = dict(r)

        # Reject conflicting rule identifiers targeting different rules (prevents passing an open
        # rule_id alongside a locked rule's supersedes_rule_id / rule_key to bypass Guardrail 2!).
        if by_id is not None and by_sup is not None:
            if by_id["rule_id"] != by_sup["rule_id"] and by_id["rule_key"] != by_sup["rule_key"]:
                raise PermissionDeniedError(
                    f"Conflicting rule identifiers in rule_updates: 'rule_id' ('{by_id['rule_id']}', "
                    f"rule_key='{by_id['rule_key']}') refers to a different rule than 'supersedes_rule_id' "
                    f"('{by_sup['rule_id']}', rule_key='{by_sup['rule_key']}'). Pass a single consistent target.",
                    details={
                        "rule_id": by_id["rule_id"],
                        "supersedes_rule_id": by_sup["rule_id"],
                        "rulebook_ref": "luat_nen_goc.txt#L111-L128,L575-L595",
                    },
                )
        if by_id is not None and by_key is not None:
            if by_id["rule_key"] != by_key["rule_key"]:
                raise PermissionDeniedError(
                    f"Conflicting rule identifiers in rule_updates: 'rule_id' ('{by_id['rule_id']}', "
                    f"rule_key='{by_id['rule_key']}') refers to a different rule than 'rule_key' "
                    f"('{by_key['rule_key']}', rule_id='{by_key['rule_id']}'). Pass a single consistent target.",
                    details={
                        "rule_id": by_id["rule_id"],
                        "rule_key": by_key["rule_key"],
                        "rulebook_ref": "luat_nen_goc.txt#L111-L128,L575-L595",
                    },
                )
        if by_sup is not None and by_key is not None:
            if by_sup["rule_key"] != by_key["rule_key"]:
                raise PermissionDeniedError(
                    f"Conflicting rule identifiers in rule_updates: 'supersedes_rule_id' ('{by_sup['rule_id']}', "
                    f"rule_key='{by_sup['rule_key']}') refers to a different rule than 'rule_key' "
                    f"('{by_key['rule_key']}', rule_id='{by_key['rule_id']}'). Pass a single consistent target.",
                    details={
                        "supersedes_rule_id": by_sup["rule_id"],
                        "rule_key": by_key["rule_key"],
                        "rulebook_ref": "luat_nen_goc.txt#L111-L128,L575-L595",
                    },
                )

        # Match _upsert_rule's exact target resolution precedence:
        # - action='revoke': rule_id -> rule_key
        # - action='upsert': supersedes_rule_id -> rule_key -> rule_id
        if action == "revoke":
            return by_id or by_key
        return by_sup or by_key or by_id

    def _lookup_permission_record(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        permission_id: str,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Look up a permission in `permissions` table OR `session_meta_json['observer_permissions']`."""
        sess = self._get_session_row(conn, world_id)
        smeta = _loads(sess["session_meta_json"], {})
        raw_unlock = (
            smeta.get("_unlock_capable_permission_ids")
            if isinstance(smeta, dict)
            else None
        )
        unlock_set = (
            {str(x) for x in raw_unlock if isinstance(x, str)}
            if isinstance(raw_unlock, list)
            else set()
        )
        row = conn.execute(
            "SELECT * FROM permissions WHERE world_id = ? AND permission_id = ?",
            (world_id, permission_id),
        ).fetchone()
        if row is not None:
            rec = dict(row)
            rec["can_unlock_outchat_locks"] = permission_id in unlock_set
            return rec, False
        if isinstance(smeta, dict) and isinstance(smeta.get("observer_permissions"), list):
            for op in smeta["observer_permissions"]:
                if isinstance(op, dict) and op.get("permission_id") == permission_id:
                    rec = dict(op)
                    rec["can_unlock_outchat_locks"] = permission_id in unlock_set
                    return rec, True
        return None, False

    def _validate_sim_rule_permission(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        rule_update: dict[str, Any],
        turn_permission_id: str | None,
        turn_actor_entity_id: str | None,
        for_ontology: bool = False,
        for_thread: bool = False,
        for_memory: bool = False,
    ) -> dict[str, Any]:
        if (
            not for_ontology
            and not for_thread
            and not for_memory
            and rule_update.get("rule_kind") == "outchat_premise"
        ):
            raise PermissionDeniedError(
                "Sim-chat cannot create new 'outchat_premise' rules; use apply_outchat_command "
                "(or use rule_kind='amendment' with a valid sim_reality_edit_granted permission and premise_override_basis)."
            )
        existing_target = (
            None
            if (for_ontology or for_thread or for_memory)
            else self._lookup_existing_target_rule(
                conn, world_id=world_id, rule_update=rule_update
            )
        )

        perm_id = rule_update.get("permission_id") or turn_permission_id
        if not perm_id:
            if existing_target is not None and existing_target.get("rule_kind") == "outchat_premise":
                raise PermissionDeniedError(
                    f"Sim-chat cannot revoke or supersede existing 'outchat_premise' rule "
                    f"'{existing_target.get('rule_key') or existing_target.get('rule_id')}' "
                    "without an active 'sim_reality_edit_granted' permission and 'premise_override_basis'.",
                    details={
                        "rule_id": existing_target.get("rule_id"),
                        "rule_key": existing_target.get("rule_key"),
                        "rule_kind": "outchat_premise",
                    },
                )
            raise PermissionDeniedError(
                "Sim-chat cannot modify world_rules or ontology without a valid 'permission_id' "
                "at effective_layer 'sim_reality_edit_granted'.",
                details={"rule_key": rule_update.get("rule_key")},
            )
        perm, is_observer_perm = self._lookup_permission_record(
            conn, world_id=world_id, permission_id=str(perm_id)
        )
        if perm is None:
            raise PermissionDeniedError(
                f"Permission '{perm_id}' does not exist.",
                details={"permission_id": perm_id},
            )
        if perm.get("status") != "active":
            raise PermissionDeniedError(
                f"Permission '{perm_id}' is not active (status='{perm.get('status')}').",
                details={"permission_id": perm_id, "status": perm.get("status")},
            )
        if perm.get("effective_layer") != "sim_reality_edit_granted":
            raise PermissionDeniedError(
                f"Permission '{perm_id}' has effective_layer='{perm.get('effective_layer')}', "
                "which is not allowed for Sim-chat world_rules/ontology edits "
                "(requires 'sim_reality_edit_granted').",
                details={
                    "permission_id": perm_id,
                    "effective_layer": perm.get("effective_layer"),
                },
            )

        actor_id = rule_update.get("actor_entity_id") or turn_actor_entity_id
        if is_observer_perm:
            sess = self._get_session_row(conn, world_id)
            if sess["mode"] == "possessing":
                pmode_obs = str(sess.get("possession_mode") or "T1")
                err_cls = T3GuardrailError if pmode_obs == "T3" else PermissionDeniedError
                raise err_cls(
                    f"Observer permission '{perm_id}' cannot be invoked while actively possessing host "
                    f"'{sess.get('host_entity_id')}' in mode '{pmode_obs}' (§7.3). "
                    "Detach to Observer mode first or grant a permission directly to the host entity.",
                    details={
                        "permission_id": perm_id,
                        "session_mode": sess["mode"],
                        "possession_mode": pmode_obs,
                        "host_entity_id": sess.get("host_entity_id"),
                        "rulebook_ref": "luat_nen_goc.txt#L178-L212",
                    },
                )
            actor_norm = str(actor_id or "").strip().lower()
            if actor_norm:
                if actor_norm not in OBSERVER_HOLDER_IDS:
                    raise PermissionDeniedError(
                        f"Observer permission '{perm_id}' belongs to '__observer__', "
                        f"not actor '{actor_id}'.",
                        details={"permission_id": perm_id, "actor_entity_id": actor_id},
                    )
            elif sess["mode"] != "observer":
                raise PermissionDeniedError(
                    f"Observer permission '{perm_id}' requires session mode='observer' "
                    "or actor_entity_id='observer'/'__observer__'.",
                    details={"permission_id": perm_id, "session_mode": sess["mode"]},
                )
        else:
            # Verify holder entity is still active and explicitly matches acting entity
            self._require_active_entity_exists(
                conn,
                world_id=world_id,
                entity_id=str(perm["holder_entity_id"]),
                role="permission.holder_entity_id",
            )
            if not actor_id:
                raise PermissionDeniedError(
                    f"Sim-chat rule/ontology edit with permission '{perm_id}' requires "
                    "'actor_entity_id' matching permission holder.",
                    details={
                        "permission_id": perm_id,
                        "holder_entity_id": perm["holder_entity_id"],
                    },
                )
            if perm["holder_entity_id"] != actor_id:
                raise PermissionDeniedError(
                    f"Permission '{perm_id}' belongs to '{perm['holder_entity_id']}', "
                    f"not actor '{actor_id}'.",
                    details={
                        "permission_id": perm_id,
                        "holder_entity_id": perm["holder_entity_id"],
                        "actor_entity_id": actor_id,
                    },
                )

        # Target scope check
        target_scope = str(perm.get("target_scope") or "").strip()
        if for_ontology:
            wildcard_ont = {"*", "all", "global", "ontology", "world_ontology"}
            if target_scope.lower() not in wildcard_ont:
                allowed_targets = {t.strip().lower() for t in target_scope.split(",") if t.strip()}
                if not (allowed_targets & {"ontology", "world_ontology", "*"}):
                    raise PermissionDeniedError(
                        f"Permission '{perm_id}' target_scope='{target_scope}' does not cover world ontology.",
                        details={"permission_id": perm_id, "target_scope": target_scope},
                    )
        elif for_memory:
            wildcard_mem = {
                "*",
                "all",
                "global",
                "memories",
                "memory",
                "t3",
                "t3_implanted",
                "mind",
            }
            if target_scope.lower() not in wildcard_mem:
                allowed_targets = {t.strip().lower() for t in target_scope.split(",") if t.strip()}
                mid = str(rule_update.get("memory_id") or "").lower()
                candidates = {
                    x for x in (mid, f"memory:{mid}", "memories", "memory", "t3", "t3_implanted", "*") if x
                }
                if not (allowed_targets & candidates):
                    raise PermissionDeniedError(
                        f"Permission '{perm_id}' target_scope='{target_scope}' does not cover "
                        f"protected memory '{mid}'.",
                        details={"permission_id": perm_id, "target_scope": target_scope, "memory_id": mid},
                    )
        elif for_thread:
            wildcard_thr = {"*", "all", "global", "threads", "active_threads", "outchat_premise", "premises", "world_rules", "rules"}
            if target_scope.lower() not in wildcard_thr:
                allowed_targets = {t.strip().lower() for t in target_scope.split(",") if t.strip()}
                tid = str(rule_update.get("thread_id") or "").lower()
                candidates = {x for x in (tid, f"thread:{tid}", "outchat_premise", "threads", "*") if x}
                if not (allowed_targets & candidates):
                    raise PermissionDeniedError(
                        f"Permission '{perm_id}' target_scope='{target_scope}' does not cover "
                        f"premise thread '{tid}'.",
                        details={"permission_id": perm_id, "target_scope": target_scope, "thread_id": tid},
                    )
        else:
            wildcard_targets = {"*", "all", "global", "world_rules", "rules"}
            if target_scope.lower() not in wildcard_targets:
                allowed_targets = {t.strip().lower() for t in target_scope.split(",") if t.strip()}
                # Check incoming target (include resolved existing_target key/id on direct edits so
                # passing only rule_id matches target_scope='rule:<rule_key>' and vice versa,
                # while keeping supersedes_rule_id privilege-escalation check strict!)
                in_rk = str(rule_update.get("rule_key") or "")
                in_rid = str(rule_update.get("rule_id") or "")
                if existing_target is not None and not rule_update.get("supersedes_rule_id"):
                    in_rk = in_rk or str(existing_target.get("rule_key") or "")
                    in_rid = in_rid or str(existing_target.get("rule_id") or "")
                in_candidates = {
                    x.lower()
                    for x in (in_rk, f"rule:{in_rk}", in_rid, f"rule:{in_rid}")
                    if x
                }
                if in_candidates and not (allowed_targets & in_candidates):
                    raise PermissionDeniedError(
                        f"Permission '{perm_id}' target_scope='{target_scope}' does not cover "
                        f"rule '{in_rk or in_rid}'.",
                        details={
                            "permission_id": perm_id,
                            "target_scope": target_scope,
                            "rule_key": in_rk,
                            "rule_id": in_rid,
                        },
                    )
                # ALSO check existing_target (prevents supersedes_rule_id privilege escalation!)
                if existing_target is not None:
                    ex_rk = str(existing_target.get("rule_key") or "")
                    ex_rid = str(existing_target.get("rule_id") or "")
                    ex_candidates = {
                        x.lower()
                        for x in (ex_rk, f"rule:{ex_rk}", ex_rid, f"rule:{ex_rid}")
                        if x
                    }
                    if ex_candidates and not (allowed_targets & ex_candidates):
                        raise PermissionDeniedError(
                            f"Permission '{perm_id}' target_scope='{target_scope}' does not cover "
                            f"existing target rule '{ex_rk or ex_rid}' being superseded/revoked.",
                            details={
                                "permission_id": perm_id,
                                "target_scope": target_scope,
                                "existing_rule_key": ex_rk,
                                "existing_rule_id": ex_rid,
                            },
                        )

        # Unconditional ontology authority-lock protection (applies EVEN to wildcard domain_scope="*"):
        # Sim-chat NEVER adds new locks; removing/unlocking Out-chat locked axes requires
        # Out-chat explicitly setting `can_unlock_outchat_locks=True` on this permission,
        # and still respects `domain_scope` for restricted permissions.
        domain_scope = str(perm.get("domain_scope") or "").strip()
        is_wildcard_domain = domain_scope.lower() in {"", "*", "all", "global", "tất cả", "toàn bộ"}
        can_unlock_locks = bool(perm.get("can_unlock_outchat_locks", False))
        if for_ontology:
            ont_keys_all = [k for k in rule_update.keys() if k not in _ONTOLOGY_CONTROL_KEYS]
            if not ont_keys_all:
                raise PermissionDeniedError(
                    f"Permission '{perm_id}' cannot apply an empty ontology_patch.",
                    details={"permission_id": perm_id},
                )
            touches_lock_meta = any(k in ("locked_axes", "inferred_defaults") for k in ont_keys_all)
            if touches_lock_meta:
                if not can_unlock_locks:
                    raise PermissionDeniedError(
                        f"Permission '{perm_id}' cannot modify 'locked_axes' or 'inferred_defaults' in Sim-chat "
                        "(even with broad scope) unless Out-chat explicitly enabled 'can_unlock_outchat_locks=true' "
                        "when granting this permission. Amend ontology axis values directly while keeping Out-chat locks intact.",
                        details={
                            "permission_id": perm_id,
                            "ontology_keys": ont_keys_all,
                            "can_unlock_outchat_locks": False,
                            "rulebook_ref": "luat_nen_goc.txt#L46-L58,L575-L595",
                        },
                    )
                w_ont_row = conn.execute(
                    "SELECT ontology_schema_json FROM worlds WHERE world_id = ?",
                    (world_id,),
                ).fetchone()
                cur_ont_v = _canonicalize_ontology_schema(
                    _loads(w_ont_row["ontology_schema_json"], {}) if w_ont_row else {}
                )
                prev_locked_norm = {
                    _normalize_ontology_axis(x)
                    for x in (cur_ont_v.get("locked_axes") or [])
                    if isinstance(x, str) and x.strip()
                }
                prev_inf_norm = {
                    _normalize_ontology_axis(x)
                    for x in (cur_ont_v.get("inferred_defaults") or [])
                    if isinstance(x, str) and x.strip()
                }
                if "locked_axes" in rule_update:
                    req_lck = rule_update["locked_axes"]
                    if not isinstance(req_lck, list) or not all(isinstance(x, str) for x in req_lck):
                        raise ValidationError(
                            "Sim-chat ontology_patch 'locked_axes' must be a list of axis name strings."
                        )
                    req_locked_norm = {
                        _normalize_ontology_axis(x) for x in req_lck if x.strip()
                    }
                    added_locks = sorted(req_locked_norm - prev_locked_norm)
                    if added_locks:
                        raise PermissionDeniedError(
                            f"Sim-chat cannot add new Out-chat locks {added_locks} to 'locked_axes' "
                            "(can_unlock_outchat_locks only permits unlocking, never locking).",
                            details={
                                "permission_id": perm_id,
                                "added_locked_axes": added_locks,
                                "rulebook_ref": "luat_nen_goc.txt#L46-L58,L575-L595",
                            },
                        )
                    removed_locks = sorted(prev_locked_norm - req_locked_norm)
                    if not is_wildcard_domain and removed_locks:
                        out_of_scope_rm = [
                            ax
                            for ax in removed_locks
                            if not (
                                _domains_match(ax.replace("_model", ""), domain_scope)
                                or _domains_match("reality", domain_scope)
                            )
                        ]
                        if out_of_scope_rm:
                            raise PermissionDeniedError(
                                f"Permission '{perm_id}' domain_scope='{domain_scope}' cannot unlock "
                                f"out-of-scope locked axis(es) {out_of_scope_rm}.",
                                details={
                                    "permission_id": perm_id,
                                    "domain_scope": domain_scope,
                                    "out_of_scope_axes": out_of_scope_rm,
                                },
                            )
                if "inferred_defaults" in rule_update:
                    req_inf = rule_update["inferred_defaults"]
                    if not isinstance(req_inf, list) or not all(isinstance(x, str) for x in req_inf):
                        raise ValidationError(
                            "Sim-chat ontology_patch 'inferred_defaults' must be a list of axis name strings."
                        )
                    if len(req_inf) == 0 and prev_inf_norm:
                        raise PermissionDeniedError(
                            "Sim-chat cannot clear 'inferred_defaults' to lock open axes.",
                            details={
                                "permission_id": perm_id,
                                "rulebook_ref": "luat_nen_goc.txt#L46-L58,L575-L595",
                            },
                        )
                    req_inf_norm = {
                        _normalize_ontology_axis(x) for x in req_inf if x.strip()
                    }
                    newly_unlocked = sorted(req_inf_norm - prev_inf_norm)
                    if not is_wildcard_domain and newly_unlocked:
                        out_of_scope_ul = [
                            ax
                            for ax in newly_unlocked
                            if not (
                                _domains_match(ax.replace("_model", ""), domain_scope)
                                or _domains_match("reality", domain_scope)
                            )
                        ]
                        if out_of_scope_ul:
                            raise PermissionDeniedError(
                                f"Permission '{perm_id}' domain_scope='{domain_scope}' cannot unlock "
                                f"out-of-scope axis(es) {out_of_scope_ul} via 'inferred_defaults'.",
                                details={
                                    "permission_id": perm_id,
                                    "domain_scope": domain_scope,
                                    "out_of_scope_axes": out_of_scope_ul,
                                },
                            )

        # Domain scope check (strict when restricted, with Vietnamese/English synonym support)
        if not is_wildcard_domain:
            scope_obj = rule_update.get("scope") if isinstance(rule_update.get("scope"), dict) else {}
            existing_scope = (
                _loads(existing_target.get("scope_json"), {})
                if existing_target is not None
                else {}
            )
            rule_domain = (
                rule_update.get("domain")
                or scope_obj.get("domain")
                or (existing_scope.get("domain") if isinstance(existing_scope, dict) else None)
            )
            if for_ontology:
                # ALWAYS verify EVERY non-control axis key in ontology_patch against domain_scope!
                if rule_domain and not (
                    _domains_match(str(rule_domain), domain_scope)
                    or _domains_match("reality", domain_scope)
                ):
                    raise PermissionDeniedError(
                        f"Permission '{perm_id}' domain_scope='{domain_scope}' does not cover "
                        f"ontology domain '{rule_domain}'.",
                        details={
                            "permission_id": perm_id,
                            "domain_scope": domain_scope,
                            "domain": rule_domain,
                        },
                    )
                ont_keys = [
                    k for k in rule_update.keys() if k not in _ONTOLOGY_CONTROL_KEYS
                ]
                axis_keys = [k for k in ont_keys if k not in _ONTOLOGY_META_KEYS]
                if not axis_keys and not touches_lock_meta:
                    raise PermissionDeniedError(
                        f"Permission '{perm_id}' domain_scope='{domain_scope}' cannot apply an empty/meta-only ontology_patch.",
                        details={"permission_id": perm_id, "domain_scope": domain_scope},
                    )
                if axis_keys and not all(
                    all(
                        (
                            _domains_match("reality", domain_scope)
                            if mapped_ax == "__nonlinear__"
                            else (
                                _domains_match(mapped_ax.replace("_model", ""), domain_scope)
                                or _domains_match("reality", domain_scope)
                            )
                        )
                        for mapped_ax in _map_ontology_key_to_affected_axes(k)
                    )
                    for k in axis_keys
                ):
                    raise PermissionDeniedError(
                        f"Permission '{perm_id}' domain_scope='{domain_scope}' does not cover "
                        f"all ontology_patch keys {ont_keys}.",
                        details={
                            "permission_id": perm_id,
                            "domain_scope": domain_scope,
                            "ontology_keys": ont_keys,
                        },
                    )
            elif for_memory:
                if not (
                    _domains_match("memory", domain_scope)
                    or _domains_match("reality", domain_scope)
                ):
                    raise PermissionDeniedError(
                        f"Permission '{perm_id}' domain_scope='{domain_scope}' does not cover "
                        "memory/mind/reality alteration for protected memories.",
                        details={"permission_id": perm_id, "domain_scope": domain_scope},
                    )
            elif for_thread:
                th_id_chk = str(rule_update.get("thread_id") or "")
                linked_domain: str | None = None
                if th_id_chk:
                    prem_rows = conn.execute(
                        "SELECT scope_json FROM world_rules WHERE world_id = ? AND rule_kind = 'outchat_premise' AND status = 'active'",
                        (world_id,),
                    ).fetchall()
                    for pr in prem_rows:
                        ps = _loads(pr["scope_json"], {})
                        if isinstance(ps, dict) and str(ps.get("_linked_thread_id") or "") == th_id_chk:
                            if ps.get("domain"):
                                linked_domain = str(ps["domain"])
                            break
                req_domains = [linked_domain] if linked_domain else ["reality", "causality"]
                if not any(
                    _domains_match(d, domain_scope) for d in req_domains if d
                ) and not _domains_match("reality", domain_scope):
                    raise PermissionDeniedError(
                        f"Permission '{perm_id}' domain_scope='{domain_scope}' does not cover "
                        f"overriding Out-chat premise thread '{th_id_chk}' "
                        f"(requires domain matching {req_domains} or reality-level scope).",
                        details={
                            "permission_id": perm_id,
                            "domain_scope": domain_scope,
                            "thread_id": th_id_chk,
                            "required_domains": req_domains,
                        },
                    )
            else:
                if not rule_domain:
                    raise PermissionDeniedError(
                        f"Permission '{perm_id}' is restricted to domain_scope='{domain_scope}'; "
                        "specify matching 'domain' or scope.domain on the rule update.",
                        details={
                            "permission_id": perm_id,
                            "domain_scope": domain_scope,
                        },
                    )
                if not _domains_match(str(rule_domain), domain_scope):
                    raise PermissionDeniedError(
                        f"Permission '{perm_id}' domain_scope='{domain_scope}' does not cover "
                        f"domain '{rule_domain}'.",
                        details={
                            "permission_id": perm_id,
                            "domain_scope": domain_scope,
                            "domain": rule_domain,
                        },
                    )
                # Also verify existing_target's own domain (prevents superseding out-of-domain rule)
                ex_domain = existing_scope.get("domain") if isinstance(existing_scope, dict) else None
                if ex_domain and not _domains_match(str(ex_domain), domain_scope):
                    raise PermissionDeniedError(
                        f"Permission '{perm_id}' domain_scope='{domain_scope}' does not cover "
                        f"existing target rule's domain '{ex_domain}'.",
                        details={
                            "permission_id": perm_id,
                            "domain_scope": domain_scope,
                            "existing_domain": ex_domain,
                        },
                    )
                # Mirror for_thread protection: untagged outchat_premise rules require reality/causality scope
                if (
                    existing_target is not None
                    and existing_target.get("rule_kind") == "outchat_premise"
                    and not ex_domain
                    and not (
                        _domains_match("reality", domain_scope)
                        or _domains_match("causality", domain_scope)
                    )
                ):
                    raise PermissionDeniedError(
                        f"Permission '{perm_id}' domain_scope='{domain_scope}' cannot revoke or override "
                        f"untagged Out-chat premise '{existing_target.get('rule_key') or existing_target.get('rule_id')}' "
                        "(requires reality/causality-level or wildcard domain_scope).",
                        details={
                            "permission_id": perm_id,
                            "domain_scope": domain_scope,
                            "rule_key": existing_target.get("rule_key"),
                            "rule_kind": "outchat_premise",
                        },
                    )
                # Prevent narrow domain_scope + generic target_scope (e.g. target_scope='world_rules',
                # domain_scope='physics') from spoofing `domain='physics'` onto an untagged locked_outchat rule
                ex_origin_chk = (
                    existing_scope.get("origin") if isinstance(existing_scope, dict) else None
                )
                is_explicitly_named_rule_target = target_scope.lower() not in {
                    "*",
                    "all",
                    "global",
                    "world_rules",
                    "rules",
                }
                if (
                    existing_target is not None
                    and existing_target.get("rule_kind") != "outchat_premise"
                    and ex_origin_chk != "inferred_default"
                    and not ex_domain
                    and not is_explicitly_named_rule_target
                    and not _domains_match("reality", domain_scope)
                ):
                    raise PermissionDeniedError(
                        f"Permission '{perm_id}' with narrow domain_scope='{domain_scope}' and generic "
                        f"target_scope='{target_scope}' cannot override untagged locked_outchat rule "
                        f"'{existing_target.get('rule_key') or existing_target.get('rule_id')}' by attaching "
                        f"domain='{rule_domain}'. Specify the rule explicitly in target_scope, tag the rule's "
                        "scope.domain at Out-chat, or grant reality-level/wildcard domain_scope.",
                        details={
                            "permission_id": perm_id,
                            "target_scope": target_scope,
                            "domain_scope": domain_scope,
                            "rule_key": existing_target.get("rule_key"),
                            "rule_id": existing_target.get("rule_id"),
                            "rulebook_ref": "luat_nen_goc.txt#L228-L265",
                        },
                    )

        # Flexible §5 outchat_premise protection:
        # Prevents accidental Sim-chat override of top-tier Out-chat premises, while ALLOWING
        # an Out-chat-granted reality/fate-bending permission to override when AI explicitly
        # verifies conditions/limits and supplies `premise_override_basis`.
        premise_override_basis = _opt_str(rule_update, "premise_override_basis", "").strip()
        if existing_target is not None and existing_target.get("rule_kind") == "outchat_premise":
            if not premise_override_basis:
                raise PermissionDeniedError(
                    f"Target rule '{existing_target.get('rule_key') or existing_target.get('rule_id')}' "
                    "is an authoritative 'outchat_premise'. Sim-chat cannot casually revoke or supersede it. "
                    "If this entity's Out-chat-granted permission lawfully authorizes overriding the premise "
                    "per §5 (check conditions, limits, and grant order), pass 'premise_override_basis'.",
                    details={
                        "rule_id": existing_target.get("rule_id"),
                        "rule_key": existing_target.get("rule_key"),
                        "rule_kind": "outchat_premise",
                        "permission_id": perm_id,
                    },
                )
        if (
            not for_ontology
            and not for_thread
            and not for_memory
            and rule_update.get("priority_tier") is not None
        ):
            req_prio = _opt_int(rule_update, "priority_tier", 50, context="rule_updates")
            if req_prio <= 10 and not premise_override_basis:
                raise PermissionDeniedError(
                    f"Sim-chat cannot assign priority_tier={req_prio} (<= 10, outranking outchat_premise) "
                    "without passing 'premise_override_basis' confirming an Out-chat-granted permission authorizes it.",
                    details={"priority_tier": req_prio, "permission_id": perm_id},
                )
        return perm

    # ------------------------------------------------------------------
    # Public Core Operations (7 MCP Tool Backends)
    # ------------------------------------------------------------------

    def init_sim_session(
        self,
        *,
        conversation_id: str,
        world_name: str = "Untitled World",
        description: str = "",
        ontology_schema: dict[str, Any] | None = None,
        initial_mode: str = "admin",
        snapshot_interval: int = 5,
        metadata: dict[str, Any] | None = None,
        initial_rules: list[dict[str, Any]] | None = None,
        initial_entities: list[dict[str, Any]] | None = None,
        initial_items: list[dict[str, Any]] | None = None,
        initial_threads: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        world_name = "Untitled World" if world_name is None else str(world_name)
        description = "" if description is None else str(description)
        if initial_mode not in VALID_INIT_SESSION_MODES:
            raise ValidationError(
                f"Invalid initial_mode '{initial_mode}'. Must be one of {sorted(VALID_INIT_SESSION_MODES)} "
                "(to enter possession mode, call apply_outchat_command with command_type='start_possession' after init).",
                details={
                    "initial_mode": initial_mode,
                    "valid_initial_modes": sorted(VALID_INIT_SESSION_MODES),
                },
            )
        if snapshot_interval < 1:
            raise ValidationError("snapshot_interval must be >= 1.")
        if ontology_schema is not None and not isinstance(ontology_schema, dict):
            raise ValidationError("ontology_schema must be a JSON object (dict).")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValidationError("metadata must be a JSON object (dict).")
        ent_list = _validate_list_of_dicts(initial_entities, context="initial_entities")
        rule_list = _validate_list_of_dicts(initial_rules, context="initial_rules")
        item_list = _validate_list_of_dicts(initial_items, context="initial_items")
        thread_list = _validate_list_of_dicts(initial_threads, context="initial_threads")

        db_path = self.get_db_path(conversation_id)
        with self._open_db(conversation_id, must_exist=False) as conn:
            self._ensure_schema(conn)
            existing = conn.execute(
                "SELECT * FROM worlds WHERE conversation_id = ?", (conversation_id,)
            ).fetchone()
            if existing is not None:
                world = dict(existing)
                session = self._get_session_row(conn, world["world_id"])
                return {
                    "created": False,
                    "db_path": str(db_path),
                    "conversation_id": conversation_id,
                    "world_id": world["world_id"],
                    "active_head_revision_id": world["active_head_revision_id"],
                    "active_branch_id": world["active_branch_id"],
                    "world": self._format_world(world),
                    "user_session_state": self._format_session(session),
                }

            now = _utc_now()
            world_id = _new_id("world")
            with self._transaction(conn):
                norm_init_ont = _canonicalize_ontology_schema(ontology_schema or {})
                conn.execute(
                    """
                    INSERT INTO worlds (
                        world_id, conversation_id, name, description,
                        ontology_schema_json, active_head_revision_id,
                        active_branch_id, snapshot_interval, metadata_json,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, NULL, 'main', ?, ?, ?, ?)
                    """,
                    (
                        world_id,
                        conversation_id,
                        str(world_name),
                        str(description),
                        _dumps(norm_init_ont),
                        int(snapshot_interval),
                        _dumps(metadata or {}),
                        now,
                        now,
                    ),
                )
                root_rev_id, root_seq = self._insert_revision(
                    conn,
                    world_id=world_id,
                    parent_revision_id=None,
                    branch_id="main",
                    turn_kind="outchat",
                    summary=f"Initialize world '{world_name}'",
                    payload={"command_type": "init_sim_session"},
                    now=now,
                )
                conn.execute(
                    """
                    INSERT INTO user_session_state (
                        session_id, world_id, mode, host_entity_id, possession_mode,
                        linked_at_revision, implanted_meta_cutoff_revision, detached_at_revision,
                        session_meta_json, updated_at_revision, updated_at
                    ) VALUES (?, ?, ?, NULL, NULL, NULL, NULL, NULL, '{}', ?, ?)
                    """,
                    (world_id, world_id, initial_mode, root_rev_id, now),
                )

                created_entities = [
                    self._upsert_entity(
                        conn,
                        world_id=world_id,
                        revision_id=root_rev_id,
                        data=e,
                        now=now,
                        context="initial_entities",
                    )
                    for e in ent_list
                ]
                created_rules = [
                    self._upsert_rule(
                        conn,
                        world_id=world_id,
                        revision_id=root_rev_id,
                        data=r,
                        now=now,
                        context="initial_rules",
                    )
                    for r in rule_list
                ]
                created_items = [
                    self._upsert_item(
                        conn,
                        world_id=world_id,
                        revision_id=root_rev_id,
                        data=it,
                        now=now,
                        context="initial_items",
                    )
                    for it in item_list
                ]
                created_threads = [
                    self._upsert_thread(
                        conn,
                        world_id=world_id,
                        revision_id=root_rev_id,
                        data=th,
                        now=now,
                        context="initial_threads",
                    )
                    for th in thread_list
                ]

                conn.execute(
                    "UPDATE worlds SET active_head_revision_id = ?, updated_at = ? WHERE world_id = ?",
                    (root_rev_id, now, world_id),
                )
                self._finalize_revision_snapshot_or_delta(
                    conn,
                    world_id=world_id,
                    revision_id=root_rev_id,
                    seq_no=root_seq,
                    snapshot_interval=snapshot_interval,
                    before_state=None,
                    payload_meta={
                        "command_type": "init_sim_session",
                        "created_entities": created_entities,
                        "created_rules": created_rules,
                        "created_items": created_items,
                        "created_threads": created_threads,
                    },
                    force_snapshot=True,
                )
                audit_id = self._append_audit_log(
                    conn,
                    world_id=world_id,
                    command_type="init_sim_session",
                    revision_id=root_rev_id,
                    target_revision_id=None,
                    payload={
                        "world_name": world_name,
                        "ontology_schema": norm_init_ont,
                        "initial_mode": initial_mode,
                    },
                    result_summary=f"Initialized world '{world_name}' at revision '{root_rev_id}'.",
                    now=now,
                )

            world = self._get_world_row(conn, conversation_id)
            session = self._get_session_row(conn, world_id)
            return {
                "created": True,
                "db_path": str(db_path),
                "conversation_id": conversation_id,
                "world_id": world_id,
                "active_head_revision_id": root_rev_id,
                "active_branch_id": "main",
                "audit_id": audit_id,
                "world": self._format_world(world),
                "user_session_state": self._format_session(session),
            }

    def commit_sim_turn(
        self,
        *,
        conversation_id: str,
        expected_parent_revision: str,
        summary: str = "",
        actor_entity_id: str | None = None,
        permission_id: str | None = None,
        world_mechanism_basis: str | None = None,
        executes_outchat_command: bool = False,
        outchat_commands: list[dict[str, Any]] | None = None,
        world_time: Any = None,
        world_metadata_patch: dict[str, Any] | None = None,
        ontology_patch: dict[str, Any] | None = None,
        entity_updates: list[dict[str, Any]] | None = None,
        item_updates: list[dict[str, Any]] | None = None,
        item_usages: list[dict[str, Any]] | None = None,
        item_consumptions: list[dict[str, Any]] | None = None,
        memories: list[dict[str, Any]] | None = None,
        memory_updates: list[dict[str, Any]] | None = None,
        relationships: list[dict[str, Any]] | None = None,
        events: list[dict[str, Any]] | None = None,
        thread_updates: list[dict[str, Any]] | None = None,
        rule_updates: list[dict[str, Any]] | None = None,
        permission_updates: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        outchat_cmd_list = _validate_list_of_dicts(
            outchat_commands, context="outchat_commands"
        )
        if world_metadata_patch is not None and not isinstance(world_metadata_patch, dict):
            raise ValidationError("world_metadata_patch must be a JSON object (dict).")
        if ontology_patch is not None and not isinstance(ontology_patch, dict):
            raise ValidationError("ontology_patch must be a JSON object (dict).")
        entity_list = _validate_list_of_dicts(entity_updates, context="entity_updates")
        item_list = _validate_list_of_dicts(item_updates, context="item_updates")
        usage_list = _validate_list_of_dicts(item_usages, context="item_usages")
        consumption_list = _validate_list_of_dicts(
            item_consumptions, context="item_consumptions"
        )
        memory_list = _validate_list_of_dicts(memories, context="memories")
        memory_edit_list = _validate_list_of_dicts(
            memory_updates, context="memory_updates"
        )
        rel_list = _validate_list_of_dicts(relationships, context="relationships")
        event_list = _validate_list_of_dicts(events, context="events")
        thread_list = _validate_list_of_dicts(thread_updates, context="thread_updates")
        rule_list = _validate_list_of_dicts(rule_updates, context="rule_updates")
        perm_list = _validate_list_of_dicts(
            permission_updates, context="permission_updates"
        )

        with self._open_db(conversation_id, must_exist=True) as conn:
            with self._transaction(conn):
                world = self._get_world_row(conn, conversation_id)
                world_id = world["world_id"]
                current_head = world["active_head_revision_id"]
                if expected_parent_revision != current_head:
                    raise RevisionConflictError(
                        f"Expected parent revision '{expected_parent_revision}' does not match "
                        f"current active_head '{current_head}'.",
                        details={
                            "expected_parent_revision": expected_parent_revision,
                            "active_head_revision_id": current_head,
                        },
                    )

                session = self._get_session_row(conn, world_id)

                # Guardrail 0:
                # - Deleted or pruned_by_rollback entities cannot act as actor_entity_id in Sim-chat.
                # - Collapsed empty vessel (status='inanimate' after T4 detach) cannot initiate autonomous
                #   actions in Sim-chat per §7.3B, while an active living actor OR Observer ('observer'/'__observer__')
                #   interacting with/moving the empty vessel is allowed.
                # - While physically possessing a host (mode='possessing'), spoofed 'observer' labels in
                #   Guardrail 0 anchor to the host and cannot bypass inanimate empty-vessel protections.
                is_possessing_now = (
                    session["mode"] == "possessing" and bool(session.get("host_entity_id"))
                )
                creating_entity_ids_now = {
                    str(ent.get("entity_id")).strip()
                    for ent in entity_list
                    if isinstance(ent, dict) and ent.get("entity_id") and str(ent.get("entity_id")).strip()
                }
                actor_is_active_controller = False
                guard_actor_id = actor_entity_id
                if (
                    is_possessing_now
                    and guard_actor_id
                    and str(guard_actor_id).strip().lower() in OBSERVER_HOLDER_IDS
                ):
                    guard_actor_id = str(session["host_entity_id"])
                if guard_actor_id:
                    actor_id_norm = str(guard_actor_id).strip().lower()
                    if actor_id_norm in OBSERVER_HOLDER_IDS:
                        actor_is_active_controller = True
                    else:
                        act_row = conn.execute(
                            "SELECT status, state_json FROM entities WHERE world_id = ? AND entity_id = ?",
                            (world_id, str(guard_actor_id)),
                        ).fetchone()
                        if act_row is None:
                            creating_actor_now = str(guard_actor_id).strip() in creating_entity_ids_now
                            if not creating_actor_now:
                                raise NotFoundError(
                                    f"actor_entity_id '{guard_actor_id}' does not exist in active world. "
                                    "Pass an existing entity_id, create it in entity_updates in the same turn, "
                                    "or omit actor_entity_id / use 'observer' when in Observer mode.",
                                    details={
                                        "actor_entity_id": guard_actor_id,
                                        "rulebook_ref": "luat_nen_goc.txt#L297-L346,L349-L375",
                                    },
                                )
                        if act_row is not None and act_row["status"] in (
                            "deleted",
                            "pruned_by_rollback",
                        ):
                            raise NotFoundError(
                                f"Entity '{guard_actor_id}' has system status '{act_row['status']}' "
                                "and cannot act as actor_entity_id in Sim-chat.",
                                details={
                                    "actor_entity_id": guard_actor_id,
                                    "status": act_row["status"],
                                    "rulebook_ref": "luat_nen_goc.txt#L46-L58,L575-L595",
                                },
                            )
                        if act_row is not None and act_row["status"] == "inanimate":
                            raise PermissionDeniedError(
                                f"Entity '{guard_actor_id}' is currently 'inanimate' (collapsed empty vessel "
                                "after T4 detach) and cannot initiate autonomous actions in Sim-chat per §7.3B. "
                                "Re-possess it via Out-chat or have an active actor animate/control it first.",
                                details={
                                    "actor_entity_id": guard_actor_id,
                                    "status": "inanimate",
                                    "rulebook_ref": "luat_nen_goc.txt#L209-L212",
                                },
                            )
                        if act_row is not None and act_row["status"] not in (
                            "inanimate",
                            "dead",
                            "deleted",
                            "pruned_by_rollback",
                        ):
                            actor_is_active_controller = True

                # Validate events[].actor_entity_ids:
                # 1) Reject non-existent phantom entity IDs (unless created in entity_updates this turn).
                # 2) Reject deleted / pruned_by_rollback entities in ANY Sim-chat event.
                # 3) Reject events whose sole listed actors are collapsed 'inanimate' empty vessels
                #    when no active controller (living actor or real Observer) leads the turn (§7.3B).
                if event_list:
                    for ev in event_list:
                        ev_actors = ev.get("actor_entity_ids")
                        if isinstance(ev_actors, list) and ev_actors:
                            has_observer_actor = (not is_possessing_now) and any(
                                aid and str(aid).strip().lower() in OBSERVER_HOLDER_IDS
                                for aid in ev_actors
                            )
                            non_obs_ids = [
                                str(aid).strip()
                                for aid in ev_actors
                                if aid and str(aid).strip() and str(aid).strip().lower() not in OBSERVER_HOLDER_IDS
                            ]
                            if not non_obs_ids:
                                continue
                            ph = ",".join("?" for _ in non_obs_ids)
                            st_rows = conn.execute(
                                f"SELECT entity_id, status FROM entities WHERE world_id = ? AND entity_id IN ({ph})",
                                (world_id, *non_obs_ids),
                            ).fetchall()
                            st_map = {str(r["entity_id"]): str(r["status"]) for r in st_rows}
                            for aid in non_obs_ids:
                                if aid not in st_map and aid not in creating_entity_ids_now:
                                    raise NotFoundError(
                                        f"Event '{ev.get('summary', '')}' lists non-existent entity '{aid}' in "
                                        "actor_entity_ids. Pass an existing entity_id, create it in entity_updates "
                                        "in the same turn, or omit it / use 'observer' when in Observer mode.",
                                        details={
                                            "actor_entity_id": aid,
                                            "event_summary": str(ev.get("summary") or ""),
                                            "rulebook_ref": "luat_nen_goc.txt#L297-L346,L349-L375",
                                        },
                                    )
                                if st_map.get(aid) in ("deleted", "pruned_by_rollback"):
                                    raise NotFoundError(
                                        f"Event '{ev.get('summary', '')}' lists entity '{aid}' with system status "
                                        f"'{st_map[aid]}' in actor_entity_ids; deleted/pruned entities cannot act in Sim-chat.",
                                        details={
                                            "actor_entity_id": aid,
                                            "status": st_map[aid],
                                            "rulebook_ref": "luat_nen_goc.txt#L46-L58,L575-L595",
                                        },
                                    )
                            if (
                                not actor_is_active_controller
                                and not has_observer_actor
                                and st_map
                                and all(st_map.get(aid) == "inanimate" for aid in non_obs_ids)
                            ):
                                raise PermissionDeniedError(
                                    f"Event '{ev.get('summary', '')}' lists only 'inanimate' empty vessel(s) "
                                    f"{non_obs_ids} as actors with no active living actor_entity_id (§7.3B). "
                                    "Collapsed empty vessels cannot initiate autonomous actions.",
                                    details={
                                        "actor_entity_ids": non_obs_ids,
                                        "status": "inanimate",
                                        "rulebook_ref": "luat_nen_goc.txt#L209-L212",
                                    },
                                )

                # Guardrail 1: Strict T3 prohibition on recording/executing Out-chat commands
                self._validate_sim_t3_guardrail(
                    conn,
                    world_id=world_id,
                    session=session,
                    actor_entity_id=actor_entity_id,
                    executes_outchat_command=executes_outchat_command,
                    outchat_commands=outchat_cmd_list,
                    events=event_list,
                    memories=memory_list,
                    rule_updates=rule_list,
                )

                # Guardrail 2: Strict permission check for locked Out-chat rules/ontology in Sim-chat;
                # AI-inferred minimal defaults (`inferred_defaults` / `origin='inferred_default'`) may
                # evolve naturally via established in-world mechanisms (`world_mechanism_basis`, §11-§12)
                # even when a narrow top-level `permission_id` is passed for another locked edit in the same turn.
                validated_rule_perms: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
                turn_mech_basis = str(world_mechanism_basis or "").strip()
                for ru in rule_list:
                    explicit_ru_perm_id = ru.get("permission_id")
                    ru_perm_id = explicit_ru_perm_id or permission_id
                    ru_mech_basis = _opt_str(ru, "world_mechanism_basis", "").strip() or turn_mech_basis
                    existing_r = self._lookup_existing_target_rule(
                        conn, world_id=world_id, rule_update=ru
                    )
                    ex_scope = (
                        _loads(existing_r.get("scope_json"), {})
                        if existing_r is not None
                        else {}
                    )
                    req_prio = (
                        _opt_int(ru, "priority_tier", 50, context="rule_updates")
                        if ru.get("priority_tier") is not None
                        else 50
                    )
                    is_open_inferred_rule = (
                        existing_r is not None
                        and existing_r.get("rule_kind") != "outchat_premise"
                        and isinstance(ex_scope, dict)
                        and ex_scope.get("origin") == "inferred_default"
                        and ru.get("rule_kind") != "outchat_premise"
                        and req_prio > 10
                    )
                    if not ru_perm_id:
                        if is_open_inferred_rule:
                            if not ru_mech_basis:
                                raise PermissionDeniedError(
                                    "Modifying an inferred-default rule in Sim-chat requires "
                                    "'world_mechanism_basis' (or an active 'sim_reality_edit_granted' "
                                    "permission_id). Self-check: infer from the character's actual "
                                    "capabilities, realm/tier, and world laws whether they can genuinely "
                                    "alter this open rule (do NOT indulge the user).",
                                    details={
                                        "rule_id": existing_r.get("rule_id"),
                                        "rulebook_ref": "luat_nen_goc.txt#L297-L346",
                                    },
                                )
                            ru_copy = dict(ru)
                            ru_copy["world_mechanism_basis"] = ru_mech_basis
                            validated_rule_perms.append((ru_copy, None))
                            continue
                    try:
                        perm = self._validate_sim_rule_permission(
                            conn,
                            world_id=world_id,
                            rule_update=ru,
                            turn_permission_id=permission_id,
                            turn_actor_entity_id=actor_entity_id,
                        )
                        validated_rule_perms.append((ru, perm))
                    except PermissionDeniedError as ru_exc:
                        # Combo-turn anti-false-block (§9/§11): if a valid active narrow top-level
                        # permission simply does not cover an open inferred_default rule AND the caller
                        # provided `world_mechanism_basis`, fall back cleanly to the mechanism path.
                        if (
                            not explicit_ru_perm_id
                            and is_open_inferred_rule
                            and ru_mech_basis
                            and "does not cover" in str(ru_exc).lower()
                        ):
                            ru_copy = dict(ru)
                            ru_copy["world_mechanism_basis"] = ru_mech_basis
                            validated_rule_perms.append((ru_copy, None))
                        else:
                            raise

                clean_ont_patch: dict[str, Any] | None = None
                ont_used_mechanism = False
                ont_open_mech_keys: set[str] = set()
                ont_mech_basis_used = ""
                ont_can_unlock = False
                if ontology_patch:
                    _reject_internal_underscore_keys(
                        {k: v for k, v in ontology_patch.items() if k not in _ONTOLOGY_CONTROL_KEYS},
                        context="ontology_patch",
                    )
                    explicit_ont_perm_id = ontology_patch.get("permission_id")
                    ont_perm_id = explicit_ont_perm_id or permission_id
                    ont_mech_basis = (
                        _opt_str(ontology_patch, "world_mechanism_basis", "").strip()
                        or turn_mech_basis
                    )
                    clean_ont_patch = {
                        k: v for k, v in ontology_patch.items() if k not in _ONTOLOGY_CONTROL_KEYS
                    }
                    if not clean_ont_patch:
                        raise ValidationError(
                            "ontology_patch must contain at least one ontology axis key."
                        )
                    cur_ont_check = _canonicalize_ontology_schema(
                        _loads(world["ontology_schema_json"], {})
                    )
                    # Filter out unchanged re-sent axis values (prevents false-blocking when AI
                    # repeats an unchanged locked axis alongside an open axis edit, and prevents
                    # unchanged locked axes from ever being appended to inferred_defaults!).
                    cur_canon_vals: dict[str, Any] = {}
                    for ck, cv in cur_ont_check.items():
                        if ck not in _ONTOLOGY_META_KEYS and ck not in _ONTOLOGY_CONTROL_KEYS:
                            cur_canon_vals[_normalize_ontology_axis(ck)] = cv
                        else:
                            cur_canon_vals[ck] = cv
                    effective_ont_patch: dict[str, Any] = {}
                    for pk, pv in clean_ont_patch.items():
                        if pk in ("locked_axes", "inferred_defaults"):
                            effective_ont_patch[pk] = pv
                            continue
                        lookup_k = pk if pk in _ONTOLOGY_META_KEYS else _normalize_ontology_axis(pk)
                        if lookup_k in cur_canon_vals and _ontology_values_equal(
                            cur_canon_vals[lookup_k], pv
                        ):
                            continue
                        effective_ont_patch[pk] = pv
                    if not effective_ont_patch:
                        clean_ont_patch = None
                    else:
                        clean_ont_patch = effective_ont_patch
                        axis_auth = _get_ontology_axis_authority(cur_ont_check)
                        core_axes = (
                            "time_model",
                            "space_model",
                            "causality_model",
                            "identity_model",
                            "memory_model",
                        )
                        locked_core = [
                            ax for ax in core_axes if axis_auth.get(ax) == "locked_outchat"
                        ]
                        open_axis_changes = [
                            k
                            for k in clean_ont_patch
                            if k not in _ONTOLOGY_META_KEYS
                            and "__nonlinear__" not in _map_ontology_key_to_affected_axes(k)
                            and all(
                                axis_auth.get(ax, "inferred_default") != "locked_outchat"
                                for ax in _map_ontology_key_to_affected_axes(k)
                            )
                        ]
                        locked_hits: list[str] = []
                        for k, v in clean_ont_patch.items():
                            if k in _ONTOLOGY_META_KEYS:
                                continue
                            mapped_axes = _map_ontology_key_to_affected_axes(k)
                            if "__nonlinear__" in mapped_axes:
                                all_primary_locked = all(
                                    axis_auth.get(ax) == "locked_outchat"
                                    for ax in ("time_model", "space_model", "causality_model")
                                )
                                if (
                                    v is True
                                    and locked_core
                                    and (not open_axis_changes or all_primary_locked)
                                ) or axis_auth.get(_normalize_ontology_axis(k)) == "locked_outchat":
                                    locked_hits.append(k)
                            elif any(
                                axis_auth.get(ax, "inferred_default") == "locked_outchat"
                                for ax in mapped_axes
                            ):
                                locked_hits.append(k)
                        lock_meta_hits = [
                            k for k in clean_ont_patch if k in ("locked_axes", "inferred_defaults")
                        ]
                        perm_required_ont_keys = set(lock_meta_hits) | set(locked_hits)
                        open_inferred_ont_keys = {
                            k for k in clean_ont_patch if k not in perm_required_ont_keys
                        }

                        if not ont_perm_id:
                            if lock_meta_hits:
                                raise PermissionDeniedError(
                                    "Sim-chat cannot modify 'locked_axes' or 'inferred_defaults' without "
                                    "an active 'sim_reality_edit_granted' permission."
                                )
                            if locked_hits:
                                raise PermissionDeniedError(
                                    f"Ontology axis(es) {locked_hits} are explicitly locked by Out-chat and "
                                    "cannot be modified by natural Sim-chat powers without an active "
                                    "Out-chat-granted 'sim_reality_edit_granted' permission.",
                                    details={"locked_axes": locked_hits},
                                )
                            if not ont_mech_basis:
                                raise PermissionDeniedError(
                                    "Modifying inferred-default ontology axis(es) in Sim-chat requires "
                                    "'world_mechanism_basis' explaining the established in-world mechanism "
                                    "(§11-§12), or an active 'sim_reality_edit_granted' permission_id. "
                                    "Self-check: infer from the character's actual capabilities, realm/tier, "
                                    "and world laws whether they can genuinely alter these open axes "
                                    "(do NOT indulge the user).",
                                    details={
                                        "ontology_keys": sorted(clean_ont_patch.keys()),
                                        "rulebook_ref": "luat_nen_goc.txt#L297-L346",
                                    },
                                )
                            ont_used_mechanism = True
                            ont_open_mech_keys = set(open_inferred_ont_keys)
                            ont_mech_basis_used = ont_mech_basis
                        else:
                            ont_ctrl_subset = {
                                ck: ontology_patch[ck]
                                for ck in _ONTOLOGY_CONTROL_KEYS
                                if ck in ontology_patch
                            }
                            perm_ont_payload = {
                                **ont_ctrl_subset,
                                **effective_ont_patch,
                            }
                            try:
                                ont_perm = self._validate_sim_rule_permission(
                                    conn,
                                    world_id=world_id,
                                    rule_update=perm_ont_payload,
                                    turn_permission_id=permission_id,
                                    turn_actor_entity_id=actor_entity_id,
                                    for_ontology=True,
                                )
                                ont_can_unlock = bool(ont_perm.get("can_unlock_outchat_locks", False))
                            except PermissionDeniedError as ont_exc:
                                # Combo-turn anti-false-block (§9/§11): when a valid narrow permission
                                # does not cover open inferred_default axis(es) alongside world_mechanism_basis:
                                # - If ALL edited keys are open inferred_default (and permission_id came from top-level),
                                #   authorize them cleanly via world_mechanism_basis.
                                # - If the patch mixes locked + open axes, require the permission to cover ALL
                                #   locked/meta keys strictly, and authorize only the open inferred_default keys
                                #   via world_mechanism_basis.
                                if (
                                    "does not cover" in str(ont_exc).lower()
                                    and open_inferred_ont_keys
                                    and ont_mech_basis
                                ):
                                    if not perm_required_ont_keys:
                                        if explicit_ont_perm_id:
                                            raise
                                        ont_used_mechanism = True
                                        ont_open_mech_keys = set(open_inferred_ont_keys)
                                        ont_mech_basis_used = ont_mech_basis
                                    else:
                                        locked_only_payload = {
                                            **ont_ctrl_subset,
                                            **{
                                                k: effective_ont_patch[k]
                                                for k in perm_required_ont_keys
                                            },
                                        }
                                        ont_perm = self._validate_sim_rule_permission(
                                            conn,
                                            world_id=world_id,
                                            rule_update=locked_only_payload,
                                            turn_permission_id=permission_id,
                                            turn_actor_entity_id=actor_entity_id,
                                            for_ontology=True,
                                        )
                                        ont_can_unlock = bool(
                                            ont_perm.get("can_unlock_outchat_locks", False)
                                        )
                                        ont_used_mechanism = True
                                        ont_open_mech_keys = set(open_inferred_ont_keys)
                                        ont_mech_basis_used = ont_mech_basis
                                else:
                                    raise

                # Guardrail 2b: Protect outchat_premise threads from creation in Sim-chat;
                # pruning/overriding an outchat_premise thread requires active sim_reality_edit_granted
                # permission + explicit premise_override_basis (progress & resolved remain freely allowed).
                for th in thread_list:
                    th_id = th.get("thread_id")
                    th_kind = th.get("thread_kind")
                    th_status = str(th.get("status") or "").lower()
                    existing_th = None
                    if th_id:
                        existing_th = conn.execute(
                            "SELECT thread_kind, status, title FROM active_threads WHERE world_id = ? AND thread_id = ?",
                            (world_id, str(th_id)),
                        ).fetchone()
                    if existing_th is None:
                        if th_kind == "outchat_premise":
                            raise PermissionDeniedError(
                                "Sim-chat cannot create new 'outchat_premise' threads; use apply_outchat_command."
                            )
                    else:
                        if existing_th["thread_kind"] == "outchat_premise":
                            title_tampered = (
                                th.get("title") is not None
                                and str(th["title"]).strip() != str(existing_th["title"]).strip()
                            )
                            is_resurrecting = (
                                str(existing_th["status"] or "").lower() in ("pruned", "resolved")
                                and th_status == "active"
                            )
                            if th_status == "pruned" or title_tampered or is_resurrecting:
                                basis = _opt_str(th, "premise_override_basis", "").strip()
                                if not basis:
                                    action_lbl = (
                                        "prune"
                                        if th_status == "pruned"
                                        else ("reactivate" if is_resurrecting else "rename/alter the title of")
                                    )
                                    raise PermissionDeniedError(
                                        f"Sim-chat cannot casually {action_lbl} Out-chat premise thread '{th_id}'; "
                                        "only progress notes (description/related_entity_ids/due_trigger) or "
                                        "status='resolved' (with non-empty 'description' explaining fulfillment) are allowed "
                                        "unless an Out-chat-granted 'sim_reality_edit_granted' permission authorizes overriding "
                                        "this premise with 'premise_override_basis'."
                                    )
                                self._validate_sim_rule_permission(
                                    conn,
                                    world_id=world_id,
                                    rule_update=th,
                                    turn_permission_id=permission_id,
                                    turn_actor_entity_id=actor_entity_id,
                                    for_thread=True,
                                )
                            elif th_status == "resolved":
                                has_fulfill_desc = bool(_opt_str(th, "description", "").strip())
                                has_override_basis = bool(_opt_str(th, "premise_override_basis", "").strip())
                                if not has_fulfill_desc and not has_override_basis:
                                    raise PermissionDeniedError(
                                        f"Resolving Out-chat premise thread '{th_id}' in Sim-chat requires a non-empty "
                                        "'description' explaining how the Out-chat premise was fulfilled in-world "
                                        "(or an Out-chat-granted 'sim_reality_edit_granted' permission with 'premise_override_basis').",
                                        details={
                                            "thread_id": th_id,
                                            "rulebook_ref": "luat_nen_goc.txt#L88-L109,L111-L128",
                                        },
                                    )
                                if has_override_basis and not has_fulfill_desc:
                                    self._validate_sim_rule_permission(
                                        conn,
                                        world_id=world_id,
                                        rule_update=th,
                                        turn_permission_id=permission_id,
                                        turn_actor_entity_id=actor_entity_id,
                                        for_thread=True,
                                    )
                            if th_kind is not None and th_kind != "outchat_premise":
                                raise PermissionDeniedError(
                                    f"Sim-chat cannot change thread_kind of Out-chat premise thread '{th_id}'."
                                )
                        elif th_kind == "outchat_premise":
                            raise PermissionDeniedError(
                                f"Sim-chat cannot promote existing thread '{th_id}' "
                                f"(thread_kind='{existing_th['thread_kind']}') into an 'outchat_premise' thread; "
                                "use apply_outchat_command.",
                                details={
                                    "thread_id": th_id,
                                    "current_thread_kind": existing_th["thread_kind"],
                                    "requested_thread_kind": "outchat_premise",
                                    "rulebook_ref": "luat_nen_goc.txt#L88-L109,L575-L595",
                                },
                            )

                # Check whether caller holds an active sim_reality_edit_granted permission AND
                # strictly validate target_scope + domain_scope per entity (§5/§9) so narrow
                # unrelated permissions (e.g. weather/rule:rain_law) can NEVER revive deleted/pruned
                # entities or strip T4 empty-vessel protections!
                active_turn_reality_perm: dict[str, Any] | None = None
                if permission_id:
                    t_perm, t_is_obs = self._lookup_permission_record(
                        conn, world_id=world_id, permission_id=str(permission_id)
                    )
                    if (
                        t_perm is not None
                        and t_perm.get("status") == "active"
                        and t_perm.get("effective_layer") == "sim_reality_edit_granted"
                    ):
                        if t_is_obs:
                            a_norm = str(actor_entity_id or "").strip().lower()
                            if session["mode"] != "possessing" and (
                                (a_norm in OBSERVER_HOLDER_IDS)
                                or (not a_norm and session["mode"] == "observer")
                            ):
                                active_turn_reality_perm = t_perm
                        elif actor_entity_id and t_perm.get("holder_entity_id") == actor_entity_id:
                            active_turn_reality_perm = t_perm

                def _perm_covers_entity_reality(perm_obj: dict[str, Any] | None, target_eid: str) -> bool:
                    if perm_obj is None:
                        return False
                    ts_raw = str(perm_obj.get("target_scope") or "").strip().lower()
                    ts_tokens = {t.strip() for t in ts_raw.split(",") if t.strip()}
                    eid_l = str(target_eid or "").strip().lower()
                    allowed_t = {
                        "*", "all", "global", "world", "reality",
                        "entities", "entity", "characters", "character", "beings",
                        "vessels", "vessel",
                        "thực thể", "nhân vật", "thực tại", "vật chứa", "tất cả", "mọi thứ",
                    }
                    if eid_l:
                        allowed_t.add(eid_l)
                        allowed_t.add(f"entity:{eid_l}")
                    if not (ts_raw in allowed_t or (ts_tokens & allowed_t)):
                        return False
                    ds_raw = str(perm_obj.get("domain_scope") or "").strip().lower()
                    broad_d = {
                        "", "*", "all", "global", "world", "reality", "omnipotent", "any",
                        "tất cả", "mọi thứ", "toàn năng", "thực tại",
                    }
                    ds_parts = [p.strip() for p in re.split(r"[,;|]+", ds_raw) if p.strip()]
                    if ds_raw in broad_d or any(p in broad_d for p in ds_parts):
                        return True
                    ds_word_tokens = {w for w in re.split(r"[\s_,;/|:-]+", ds_raw) if w}
                    entity_domain_words = {
                        "*", "reality", "existence", "entity", "entities",
                        "character", "characters", "life", "death", "soul", "souls",
                        "resurrection", "revival", "creation", "destruction",
                        "vessel", "vessels", "body", "fate", "causality",
                        "timeline", "time", "omnipotent",
                    }
                    if ds_word_tokens & entity_domain_words:
                        return True
                    vi_entity_phrases = (
                        "thực tại", "tồn tại", "thực thể", "nhân vật", "sự sống", "sinh tử",
                        "linh hồn", "hồi sinh", "tái sinh", "sáng tạo", "hủy diệt", "vật chứa",
                        "vỏ rỗng", "nhân quả", "định mệnh", "thời gian", "dòng thời gian",
                        "toàn năng",
                    )
                    return any(ph in ds_raw for ph in vi_entity_phrases)

                # Capture pre-commit state for deterministic delta tracking
                before_state = self._capture_world_state(conn, world_id)
                now = _utc_now()
                new_rev_id, new_seq = self._insert_revision(
                    conn,
                    world_id=world_id,
                    parent_revision_id=current_head,
                    branch_id=world["active_branch_id"],
                    turn_kind="sim",
                    summary=summary or "Sim-chat turn commit",
                    now=now,
                )

                # Natural Sim-chat world metadata / clock update (and gated ontology_patch)
                world_meta_updated = False
                turn_warnings: list[dict[str, Any]] = []
                if world_time is not None or world_metadata_patch or ontology_patch:
                    if world_metadata_patch:
                        _reject_internal_underscore_keys(
                            world_metadata_patch, context="world_metadata_patch"
                        )
                    cur_meta = _loads(world["metadata_json"], {})
                    if not isinstance(cur_meta, dict):
                        cur_meta = {}
                    new_meta = dict(cur_meta)
                    if world_metadata_patch:
                        new_meta.update(world_metadata_patch)
                    if world_time is not None:
                        new_meta["world_time"] = world_time
                    cur_ont = _canonicalize_ontology_schema(
                        _loads(world["ontology_schema_json"], {})
                    )
                    if clean_ont_patch:
                        prev_locked_for_sim = [
                            x for x in (cur_ont.get("locked_axes") or []) if isinstance(x, str) and x.strip()
                        ]
                        prev_locked_norm_sim = {
                            _normalize_ontology_axis(x) for x in prev_locked_for_sim
                        }
                        new_ont = _merge_ontology_preserving_canonical(cur_ont, clean_ont_patch)
                        if ont_used_mechanism:
                            # Keep axes modified via natural world mechanism marked as inferred_defaults
                            # (never silently escalate an unlocked axis into an Out-chat lock).
                            inf_list = list(new_ont.get("inferred_defaults") or [])
                            inf_norm = {_normalize_ontology_axis(x) for x in inf_list if isinstance(x, str)}
                            for k in (ont_open_mech_keys or clean_ont_patch):
                                if k in _ONTOLOGY_META_KEYS or "__nonlinear__" in _map_ontology_key_to_affected_axes(k):
                                    continue
                                ax = _normalize_ontology_axis(k)
                                if ax not in inf_norm and ax not in prev_locked_norm_sim:
                                    inf_list.append(ax)
                                    inf_norm.add(ax)
                            new_ont["inferred_defaults"] = inf_list
                        if ont_can_unlock:
                            unlocked_set: set[str] = set()
                            if "locked_axes" in clean_ont_patch and isinstance(clean_ont_patch["locked_axes"], list):
                                req_lck_norm = {
                                    _normalize_ontology_axis(x)
                                    for x in clean_ont_patch["locked_axes"]
                                    if isinstance(x, str) and x.strip()
                                }
                                unlocked_set |= (prev_locked_norm_sim - req_lck_norm)
                                new_ont["locked_axes"] = [
                                    x for x in prev_locked_for_sim
                                    if _normalize_ontology_axis(x) in req_lck_norm
                                ]
                            if "inferred_defaults" in clean_ont_patch and isinstance(clean_ont_patch["inferred_defaults"], list):
                                req_inf_norm = {
                                    _normalize_ontology_axis(x)
                                    for x in clean_ont_patch["inferred_defaults"]
                                    if isinstance(x, str) and x.strip()
                                }
                                unlocked_set |= req_inf_norm
                            if unlocked_set:
                                if isinstance(new_ont.get("locked_axes"), list):
                                    new_ont["locked_axes"] = [
                                        x
                                        for x in new_ont["locked_axes"]
                                        if not (isinstance(x, str) and _normalize_ontology_axis(x) in unlocked_set)
                                    ]
                                inf_list = list(new_ont.get("inferred_defaults") or [])
                                inf_norm = {
                                    _normalize_ontology_axis(x) for x in inf_list if isinstance(x, str)
                                }
                                for ax in sorted(unlocked_set):
                                    if ax not in inf_norm:
                                        inf_list.append(ax)
                                        inf_norm.add(ax)
                                new_ont["inferred_defaults"] = inf_list
                    else:
                        new_ont = cur_ont
                    prev_wt_chk = self._extract_world_time(cur_meta)
                    new_wt_chk = self._extract_world_time(new_meta)
                    if (
                        self._is_linear_time_ontology(new_ont)
                        and prev_wt_chk is not None
                        and new_wt_chk is not None
                    ):
                        back_delta = self._compute_linear_time_delta(new_wt_chk, prev_wt_chk)
                        if back_delta is not None:
                            turn_warnings.append(
                                {
                                    "code": "LINEAR_TIME_MOVED_BACKWARD",
                                    "severity": "medium",
                                    "message": (
                                        f"world_time moved backward from {prev_wt_chk!r} to {new_wt_chk!r} "
                                        f"(by {back_delta['value']} {back_delta['unit']}) on a linear-time world. "
                                        "Double-check if this was a clock typo (use rollback_to_revision for Out-chat undo, "
                                        "or ignore if intentionally narrating a flashback)."
                                    ),
                                    "previous_world_time": prev_wt_chk,
                                    "new_world_time": new_wt_chk,
                                    "rulebook_ref": "luat_nen_goc.txt#L297-L321",
                                }
                            )
                    conn.execute(
                        """
                        UPDATE worlds
                        SET metadata_json = ?, ontology_schema_json = ?, updated_at = ?
                        WHERE world_id = ?
                        """,
                        (_dumps(new_meta), _dumps(new_ont), now, world_id),
                    )
                    world_meta_updated = True

                # Pre-commit location maps (start-of-turn positions BEFORE entity_updates)
                # Used for accurate default witness capture and preventing false blocks on
                # same-turn "hand over / use item then leave room" turns.
                before_entity_locs: dict[str, str] = {
                    str(eid): str(ent_row.get("location_ref") or "").strip()
                    for eid, ent_row in before_state["entities"].items()
                    if ent_row.get("status") not in ("pruned_by_rollback", "deleted")
                }
                before_item_states: dict[str, tuple[Any, str]] = {
                    str(iid): (
                        it_row.get("owner_or_holder"),
                        str(it_row.get("location_ref") or "").strip(),
                    )
                    for iid, it_row in before_state["items_and_resources"].items()
                }

                has_turn_world_mech = bool(
                    isinstance(world_mechanism_basis, str) and world_mechanism_basis.strip()
                )
                applied_entities = [
                    self._upsert_entity(
                        conn,
                        world_id=world_id,
                        revision_id=new_rev_id,
                        data=e,
                        now=now,
                        context="entity_updates",
                        from_sim=True,
                        has_reality_edit_perm=_perm_covers_entity_reality(
                            active_turn_reality_perm, str(e.get("entity_id") or "")
                        ),
                        has_world_mechanism_basis=has_turn_world_mech,
                    )
                    for e in entity_list
                ]

                # Infer effective turn actor cleanly when top-level actor_entity_id is omitted
                # (prevents bypassing remote-item checks simply by omitting actor_entity_id!).
                event_actor_ids_set: set[str] = set()
                env_event_locs_set: set[str] = set()
                has_public_env_event = False
                for ev in event_list:
                    raw_ev_a = ev.get("actor_entity_ids")
                    if isinstance(raw_ev_a, list):
                        for a_id in raw_ev_a:
                            if isinstance(a_id, str) and a_id.strip():
                                a_clean = a_id.strip()
                                # When physically possessing a host (T1-T4), do NOT let a spoofed
                                # 'observer' tag in events bypass physical item distance guards (§7.3/§13).
                                if is_possessing_now and a_clean.lower() in OBSERVER_HOLDER_IDS:
                                    continue
                                event_actor_ids_set.add(a_clean)
                    ev_cause_n = str(ev.get("cause_source") or "").strip().lower()
                    if ev_cause_n in ("logical_consequence", "world_law"):
                        ev_loc_n = _norm_loc(ev.get("location_ref"))
                        if ev_loc_n:
                            env_event_locs_set.add(ev_loc_n)
                        if str(ev.get("visibility_scope") or "").strip().lower() == "public":
                            has_public_env_event = True
                effective_turn_actor: str | None = actor_entity_id
                if (
                    is_possessing_now
                    and effective_turn_actor
                    and str(effective_turn_actor).strip().lower() in OBSERVER_HOLDER_IDS
                ):
                    # While bound to a possessed host, passing actor_entity_id='observer' cannot
                    # bypass physical host location constraints for items/usages (§7.3/§13).
                    effective_turn_actor = str(session["host_entity_id"])
                if effective_turn_actor:
                    event_actor_ids_set.add(str(effective_turn_actor).strip())
                else:
                    non_obs_ev_actors = [
                        a for a in sorted(event_actor_ids_set) if a.lower() not in OBSERVER_HOLDER_IDS
                    ]
                    if len(non_obs_ev_actors) == 1:
                        effective_turn_actor = non_obs_ev_actors[0]
                    elif not non_obs_ev_actors:
                        if session["mode"] == "possessing" and session.get("host_entity_id"):
                            effective_turn_actor = str(session["host_entity_id"])
                    else:
                        # Multiple living event actors: infer only if all actors share one location
                        # (so parallel multi-location scenes are never false-blocked, while same-room
                        # bystander padding cannot bypass remote-item guards!).
                        ph = ",".join("?" for _ in non_obs_ev_actors)
                        loc_rows = conn.execute(
                            f"SELECT entity_id, location_ref FROM entities WHERE world_id = ? AND entity_id IN ({ph})",
                            (world_id, *non_obs_ev_actors),
                        ).fetchall()
                        distinct_now = {
                            _norm_loc(r["location_ref"])
                            for r in loc_rows
                            if _norm_loc(r["location_ref"])
                        }
                        distinct_before = {
                            _norm_loc(before_entity_locs.get(a, ""))
                            for a in non_obs_ev_actors
                            if _norm_loc(before_entity_locs.get(a, ""))
                        }
                        if len(loc_rows) == len(non_obs_ev_actors) and len(distinct_now) == 1 and len(distinct_before) <= 1:
                            host_id_s = str(session.get("host_entity_id") or "")
                            effective_turn_actor = (
                                host_id_s
                                if session["mode"] == "possessing" and host_id_s in non_obs_ev_actors
                                else non_obs_ev_actors[0]
                            )

                # Guardrail 3: 3-phase natural item ordering so single-turn everyday actions NEVER
                # false-block (e.g. craft+consume, repair+swing, refill+use, receive+drink AND
                # swing+break, drink+drop, use+handover) while preserving 100% of item guardrails:
                #   Phase 1 (pre-use setup): brand-new items, state restoration, quantity refills,
                #                            or transfers into effective_turn_actor's hands.
                #   Phase 2 (usages):        item_usages, item_consumptions, and item_updates with use/consume.
                #   Phase 3 (post-use):      remaining item_updates (break/damage/drop/handover/props).
                pre_use_upserts: list[dict[str, Any]] = []
                in_update_usages: list[dict[str, Any]] = []
                post_use_upserts: list[dict[str, Any]] = []
                eff_act_str = str(effective_turn_actor or "").strip()
                for it in item_list:
                    raw_op = it.get("operation")
                    op = str(raw_op).lower() if raw_op is not None else ""
                    if raw_op is not None and op not in VALID_ITEM_OPERATIONS:
                        raise ValidationError(
                            f"Invalid item_updates 'operation' '{raw_op}'. "
                            f"Must be one of {sorted(VALID_ITEM_OPERATIONS)}.",
                            details={
                                "operation": raw_op,
                                "valid_operations": sorted(VALID_ITEM_OPERATIONS),
                            },
                        )
                    if op == "upsert" and it.get("consume_quantity") is not None:
                        raise ValidationError(
                            "Conflicting item_updates fields: 'operation'='upsert' cannot be "
                            "combined with 'consume_quantity'. Use operation='consume' or 'use' "
                            "(or pass to 'item_usages').",
                            details={"operation": op},
                        )
                    if op in ("use", "consume") or it.get("consume_quantity") is not None:
                        in_update_usages.append(it)
                        continue
                    it_id_chk = it.get("item_id")
                    ex_it_row = (
                        conn.execute(
                            "SELECT operational_state, quantity, owner_or_holder FROM items_and_resources WHERE world_id = ? AND item_id = ?",
                            (world_id, str(it_id_chk)),
                        ).fetchone()
                        if it_id_chk
                        else None
                    )
                    if ex_it_row is None:
                        pre_use_upserts.append(it)
                        continue
                    cur_op_st = str(ex_it_row["operational_state"] or "")
                    req_op_st_norm: str | None = None
                    if "operational_state" in it and it.get("operational_state") is not None:
                        try:
                            req_op_st_norm = _normalize_operational_state(
                                it.get("operational_state"),
                                default=cur_op_st,
                                context="item_updates",
                            )
                        except ValidationError:
                            req_op_st_norm = None
                    is_restoring = (
                        req_op_st_norm is not None
                        and (
                            (
                                cur_op_st in ("broken", "depleted", "disabled", "sealed")
                                and req_op_st_norm in ("operational", "damaged")
                            )
                            or (cur_op_st == "damaged" and req_op_st_norm == "operational")
                        )
                    )
                    is_degrading = (
                        req_op_st_norm is not None
                        and req_op_st_norm in ("broken", "depleted", "disabled", "sealed")
                    )
                    is_refilling = False
                    if "quantity" in it and it.get("quantity") is not None:
                        try:
                            q_f = float(it["quantity"])
                            if math.isfinite(q_f) and q_f > float(ex_it_row["quantity"]) + 1e-9:
                                is_refilling = True
                        except (TypeError, ValueError):
                            pass
                    is_acquiring_for_actor = bool(
                        eff_act_str
                        and "owner_or_holder" in it
                        and it.get("owner_or_holder") is not None
                        and str(it["owner_or_holder"]).strip() == eff_act_str
                        and str(ex_it_row["owner_or_holder"] or "").strip() != eff_act_str
                        and not is_degrading
                    )
                    if is_restoring or is_refilling or is_acquiring_for_actor:
                        pre_use_upserts.append(it)
                    else:
                        post_use_upserts.append(it)

                applied_items: list[str] = []
                for it in pre_use_upserts:
                    applied_items.append(
                        self._upsert_item(
                            conn,
                            world_id=world_id,
                            revision_id=new_rev_id,
                            data=it,
                            now=now,
                            allowed_keys=ITEM_KEYS | {"operation"},
                            context="item_updates",
                            from_sim=True,
                            actor_entity_id=effective_turn_actor,
                            event_actor_ids=event_actor_ids_set,
                            env_event_locs=env_event_locs_set,
                            has_public_env_event=has_public_env_event,
                            before_entity_locs=before_entity_locs,
                            before_item_states=before_item_states,
                        )
                    )

                applied_item_usages: list[dict[str, Any]] = []
                for usage in usage_list:
                    applied_item_usages.append(
                        self._consume_or_use_item(
                            conn,
                            world_id=world_id,
                            revision_id=new_rev_id,
                            usage=usage,
                            now=now,
                            allowed_keys=ITEM_USAGE_KEYS,
                            context="item_usages",
                            actor_entity_id=effective_turn_actor,
                            event_actor_ids=event_actor_ids_set,
                            before_entity_locs=before_entity_locs,
                            before_item_states=before_item_states,
                        )
                    )
                for usage in consumption_list:
                    applied_item_usages.append(
                        self._consume_or_use_item(
                            conn,
                            world_id=world_id,
                            revision_id=new_rev_id,
                            usage=usage,
                            now=now,
                            allowed_keys=ITEM_USAGE_KEYS,
                            context="item_consumptions",
                            actor_entity_id=effective_turn_actor,
                            event_actor_ids=event_actor_ids_set,
                            before_entity_locs=before_entity_locs,
                            before_item_states=before_item_states,
                        )
                    )
                for it in in_update_usages:
                    res = self._consume_or_use_item(
                        conn,
                        world_id=world_id,
                        revision_id=new_rev_id,
                        usage=it,
                        now=now,
                        allowed_keys=ITEM_USAGE_KEYS | {"operation"},
                        context="item_updates",
                        actor_entity_id=effective_turn_actor,
                        event_actor_ids=event_actor_ids_set,
                        before_entity_locs=before_entity_locs,
                        before_item_states=before_item_states,
                    )
                    applied_item_usages.append(res)
                    applied_items.append(res["item_id"])

                for it in post_use_upserts:
                    applied_items.append(
                        self._upsert_item(
                            conn,
                            world_id=world_id,
                            revision_id=new_rev_id,
                            data=it,
                            now=now,
                            allowed_keys=ITEM_KEYS | {"operation"},
                            context="item_updates",
                            from_sim=True,
                            actor_entity_id=effective_turn_actor,
                            event_actor_ids=event_actor_ids_set,
                            env_event_locs=env_event_locs_set,
                            has_public_env_event=has_public_env_event,
                            before_entity_locs=before_entity_locs,
                            before_item_states=before_item_states,
                        )
                    )

                applied_rules = [
                    self._upsert_rule(
                        conn,
                        world_id=world_id,
                        revision_id=new_rev_id,
                        data=ru,
                        now=now,
                        granted_by_permission_id=(perm["permission_id"] if perm is not None else None),
                        allowed_keys=SIM_RULE_UPDATE_KEYS,
                        context="rule_updates",
                        from_sim=True,
                        allow_unlock_outchat_locks=bool(
                            perm is not None and perm.get("can_unlock_outchat_locks", False)
                        ),
                    )
                    for ru, perm in validated_rule_perms
                ]

                applied_permissions = [
                    self._upsert_permission(
                        conn,
                        world_id=world_id,
                        revision_id=new_rev_id,
                        data=pr,
                        now=now,
                        context="permission_updates",
                        from_sim=True,
                    )
                    for pr in perm_list
                ]

                applied_relationships = [
                    self._upsert_relationship(
                        conn,
                        world_id=world_id,
                        revision_id=new_rev_id,
                        data=r,
                        now=now,
                        context="relationships",
                        from_sim=True,
                    )
                    for r in rel_list
                ]
                applied_memories = [
                    self._insert_memory(
                        conn,
                        world_id=world_id,
                        revision_id=new_rev_id,
                        data=m,
                        now=now,
                        context="memories",
                        allow_system_visibility=False,
                    )
                    for m in memory_list
                ]
                applied_memory_updates = [
                    self._edit_memory(
                        conn,
                        world_id=world_id,
                        data=mu,
                        now=now,
                        context="memory_updates",
                        allow_system_visibility=False,
                        turn_permission_id=permission_id,
                        turn_actor_entity_id=actor_entity_id,
                        warnings_out=turn_warnings,
                    )
                    for mu in memory_edit_list
                ]

                # Mirror T2 host memories into persistent cross-host observer log in session_meta_json
                if (
                    session["mode"] == "possessing"
                    and session["possession_mode"] == "T2"
                    and session["host_entity_id"]
                    and memory_list
                ):
                    t2_host = str(session["host_entity_id"])
                    t2_new = [
                        {
                            "memory_id": applied_memories[idx],
                            "host_entity_id": t2_host,
                            "revision_id": new_rev_id,
                            "content": str(m.get("content") or ""),
                            "epistemic_status": _opt_str(m, "epistemic_status", "confirmed"),
                        }
                        for idx, m in enumerate(memory_list)
                        if str(m.get("owner_entity_id") or "") == t2_host
                    ]
                    if t2_new:
                        fresh_sess = self._get_session_row(conn, world_id)
                        smeta = _loads(fresh_sess["session_meta_json"], {})
                        if not isinstance(smeta, dict):
                            smeta = {}
                        t2_log = smeta.get("t2_observer_memories")
                        if not isinstance(t2_log, list):
                            t2_log = []
                        t2_log.extend(t2_new)
                        smeta["t2_observer_memories"] = t2_log[-60:]
                        conn.execute(
                            """
                            UPDATE user_session_state
                            SET session_meta_json = ?, updated_at_revision = ?, updated_at = ?
                            WHERE world_id = ?
                            """,
                            (_dumps(smeta), new_rev_id, now, world_id),
                        )

                # Resolve effective in-world clock so events automatically carry world_time
                # for neutral scene_continuity delta calculations on linear-time worlds.
                cur_w_meta_for_ev = _loads(world["metadata_json"], {})
                if not isinstance(cur_w_meta_for_ev, dict):
                    cur_w_meta_for_ev = {}
                if world_metadata_patch:
                    cur_w_meta_for_ev = {**cur_w_meta_for_ev, **world_metadata_patch}
                if world_time is not None:
                    cur_w_meta_for_ev["world_time"] = world_time
                effective_turn_wt = self._extract_world_time(cur_w_meta_for_ev)

                applied_events = []
                for ev in event_list:
                    ev_to_save = ev
                    if effective_turn_wt is not None:
                        existing_det = (
                            dict(ev["details"])
                            if isinstance(ev.get("details"), dict)
                            else (
                                _loads(ev.get("details_json"), {})
                                if ev.get("details_json") is not None
                                else {}
                            )
                        )
                        if (
                            isinstance(existing_det, dict)
                            and self._extract_world_time(existing_det) is None
                        ):
                            existing_det["world_time"] = effective_turn_wt
                            ev_to_save = dict(ev)
                            ev_to_save["details"] = existing_det
                            ev_to_save.pop("details_json", None)
                    applied_events.append(
                        self._insert_event(
                            conn,
                            world_id=world_id,
                            revision_id=new_rev_id,
                            data=ev_to_save,
                            now=now,
                            context="events",
                            from_sim=True,
                            before_entity_locs=before_entity_locs,
                        )
                    )
                applied_threads = [
                    self._upsert_thread(
                        conn,
                        world_id=world_id,
                        revision_id=new_rev_id,
                        data=th,
                        now=now,
                        allowed_keys=SIM_THREAD_UPDATE_KEYS,
                        context="thread_updates",
                    )
                    for th in thread_list
                ]

                conn.execute(
                    "UPDATE worlds SET active_head_revision_id = ?, updated_at = ? WHERE world_id = ?",
                    (new_rev_id, now, world_id),
                )
                took_snapshot = self._finalize_revision_snapshot_or_delta(
                    conn,
                    world_id=world_id,
                    revision_id=new_rev_id,
                    seq_no=new_seq,
                    snapshot_interval=int(world["snapshot_interval"]),
                    before_state=before_state,
                    payload_meta={
                        "actor_entity_id": actor_entity_id,
                        "world_meta_updated": world_meta_updated,
                        "entity_ids": applied_entities,
                        "item_ids": applied_items,
                        "item_usages": applied_item_usages,
                        "rule_ids": applied_rules,
                        "permission_ids": applied_permissions,
                        "relationship_ids": applied_relationships,
                        "memory_ids": applied_memories,
                        "memory_update_ids": applied_memory_updates,
                        "event_ids": applied_events,
                        "thread_ids": applied_threads,
                    },
                )

            commit_resp: dict[str, Any] = {
                "revision_id": new_rev_id,
                "parent_revision_id": current_head,
                "branch_id": world["active_branch_id"],
                "seq_no": new_seq,
                "snapshot_taken": took_snapshot,
                "applied": {
                    "world_meta_updated": world_meta_updated,
                    "entities": applied_entities,
                    "items": applied_items,
                    "item_usages": applied_item_usages,
                    "rules": applied_rules,
                    "permissions": applied_permissions,
                    "relationships": applied_relationships,
                    "memories": applied_memories,
                    "memory_updates": applied_memory_updates,
                    "events": applied_events,
                    "threads": applied_threads,
                },
            }
            if turn_warnings:
                commit_resp["warnings"] = turn_warnings
            return commit_resp

    @staticmethod
    def _extract_outchat_records(
        payload: dict[str, Any],
        *,
        command_type: str,
        singular_key: str,
        plural_key: str,
        flat_allowed_keys: frozenset[str],
        extra_wrapper_keys: frozenset[str] = frozenset(),
    ) -> list[dict[str, Any]]:
        ctx = f"apply_outchat_command('{command_type}').payload"
        if not payload:
            raise ValidationError(
                f"Out-chat command '{command_type}' requires a non-empty payload. "
                f"Allowed flat keys: {sorted(flat_allowed_keys)} "
                f"(or wrap under '{singular_key}' / '{plural_key}').",
                details={
                    "command_type": command_type,
                    "allowed_keys": sorted(flat_allowed_keys),
                    "wrapper_keys": [singular_key, plural_key],
                },
            )
        if singular_key in payload or plural_key in payload:
            wrapper_allowed = frozenset({singular_key, plural_key}) | extra_wrapper_keys
            _validate_dict_keys(payload, wrapper_allowed, context=ctx)
            records: list[dict[str, Any]] = []
            if plural_key in payload:
                records.extend(
                    _validate_list_of_dicts(
                        payload[plural_key], context=f"{ctx}.{plural_key}"
                    )
                )
            if singular_key in payload:
                single = payload[singular_key]
                if not isinstance(single, dict):
                    raise ValidationError(
                        f"{ctx}.{singular_key} must be a JSON object (dict), got {type(single).__name__}.",
                        details={"command_type": command_type},
                    )
                records.append(dict(single))
            if not records:
                raise ValidationError(
                    f"Out-chat command '{command_type}' received zero records in '{plural_key}'.",
                    details={"command_type": command_type},
                )
            return records

        _validate_dict_keys(payload, flat_allowed_keys | extra_wrapper_keys, context=ctx)
        record = {k: v for k, v in payload.items() if k not in extra_wrapper_keys}
        if not record:
            raise ValidationError(
                f"Out-chat command '{command_type}' payload is missing record fields. "
                f"Allowed keys: {sorted(flat_allowed_keys)}.",
                details={
                    "command_type": command_type,
                    "allowed_keys": sorted(flat_allowed_keys),
                },
            )
        return [record]

    def apply_outchat_command(
        self,
        *,
        conversation_id: str,
        command_type: str,
        payload: dict[str, Any] | None = None,
        expected_parent_revision: str | None = None,
        summary: str = "",
    ) -> dict[str, Any]:
        if not isinstance(command_type, str) or not command_type.strip():
            raise ValidationError(
                "Out-chat command requires non-empty 'command_type'. "
                f"Valid command_type values: {sorted(VALID_OUTCHAT_COMMANDS)}.",
                details={"valid_command_types": sorted(VALID_OUTCHAT_COMMANDS)},
            )
        if command_type not in VALID_OUTCHAT_COMMANDS:
            raise ValidationError(
                f"Invalid command_type '{command_type}'. "
                f"Valid command_type values: {sorted(VALID_OUTCHAT_COMMANDS)}.",
                details={
                    "command_type": command_type,
                    "valid_command_types": sorted(VALID_OUTCHAT_COMMANDS),
                },
            )
        if payload is not None and not isinstance(payload, dict):
            raise ValidationError(
                f"Out-chat command '{command_type}' payload must be a JSON object (dict), "
                f"got {type(payload).__name__}.",
                details={"command_type": command_type},
            )
        payload = copy.deepcopy(payload or {})

        # Pre-parse and strictly validate payload structure per command_type (fail-fast)
        world_update_payload: dict[str, Any] | None = None
        entity_list: list[dict[str, Any]] = []
        rule_list: list[dict[str, Any]] = []
        perm_list: list[dict[str, Any]] = []
        item_list: list[dict[str, Any]] = []
        rel_list: list[dict[str, Any]] = []
        mem_list: list[dict[str, Any]] = []
        mem_edit_list: list[dict[str, Any]] = []
        delete_entity_ids: list[str] = []
        delete_item_ids: list[str] = []
        reset_world_payload: dict[str, Any] | None = None
        preserve_vessel_state = False
        evt_list: list[dict[str, Any]] = []
        thr_list: list[dict[str, Any]] = []
        session_cfg: dict[str, Any] | None = None
        ctx = f"apply_outchat_command('{command_type}').payload"

        if command_type in ("update_world", "set_world_ontology"):
            _validate_dict_keys(payload, WORLD_UPDATE_KEYS, context=ctx)
            if not payload:
                raise ValidationError(
                    f"Out-chat command '{command_type}' requires at least one key from "
                    f"{sorted(WORLD_UPDATE_KEYS)}.",
                    details={
                        "command_type": command_type,
                        "allowed_keys": sorted(WORLD_UPDATE_KEYS),
                    },
                )
            if (
                command_type == "set_world_ontology"
                and payload.get("ontology_schema") is None
                and payload.get("ontology_patch") is None
            ):
                raise ValidationError(
                    "Out-chat command 'set_world_ontology' requires 'ontology_schema' (or 'ontology_patch') in payload. "
                    f"Allowed keys: {sorted(WORLD_UPDATE_KEYS)}.",
                    details={
                        "command_type": command_type,
                        "required_keys": ["ontology_schema"],
                        "allowed_keys": sorted(WORLD_UPDATE_KEYS),
                    },
                )
            for dict_key in ("ontology_schema", "ontology_patch", "metadata", "metadata_patch"):
                if payload.get(dict_key) is not None and not isinstance(payload[dict_key], dict):
                    raise ValidationError(f"{ctx}.{dict_key} must be a JSON object (dict).")
            world_update_payload = payload

        elif command_type == "reset_world":
            _validate_dict_keys(payload, RESET_WORLD_KEYS, context=ctx)
            if not payload:
                raise ValidationError(
                    "Out-chat command 'reset_world' requires a non-empty payload (e.g. {'confirm': true, 'world_name': '...'})."
                )
            if payload.get("confirm") is False:
                raise ValidationError("Out-chat command 'reset_world' requires confirm != false.")
            for dict_key in ("ontology_schema", "metadata"):
                if payload.get(dict_key) is not None and not isinstance(payload[dict_key], dict):
                    raise ValidationError(f"{ctx}.{dict_key} must be a JSON object (dict).")
            reset_world_payload = payload

        elif command_type in ("create_entity", "upsert_entity", "edit_entity"):
            entity_list = self._extract_outchat_records(
                payload,
                command_type=command_type,
                singular_key="entity",
                plural_key="entity_updates",
                flat_allowed_keys=ENTITY_KEYS,
            )

        elif command_type == "delete_entity":
            raw_del_ents = self._extract_outchat_records(
                payload,
                command_type=command_type,
                singular_key="entity",
                plural_key="entity_updates",
                flat_allowed_keys=DELETE_ENTITY_KEYS,
            )
            for de in raw_del_ents:
                _validate_dict_keys(de, DELETE_ENTITY_KEYS, context=ctx)
                eid = de.get("entity_id")
                if not eid or not isinstance(eid, str):
                    raise ValidationError("Out-chat command 'delete_entity' requires 'entity_id'.")
                delete_entity_ids.append(eid)

        elif command_type in ("upsert_rule", "set_rule", "amend_rule"):
            rule_list = self._extract_outchat_records(
                payload,
                command_type=command_type,
                singular_key="rule",
                plural_key="rule_updates",
                flat_allowed_keys=RULE_KEYS,
            )

        elif command_type == "revoke_rule":
            raw_rules = self._extract_outchat_records(
                payload,
                command_type=command_type,
                singular_key="rule",
                plural_key="rule_updates",
                flat_allowed_keys=REVOKE_RULE_KEYS,
            )
            for ru in raw_rules:
                _validate_dict_keys(ru, REVOKE_RULE_KEYS, context=ctx)
                if "action" in ru and str(ru["action"]).lower() != "revoke":
                    raise ValidationError(
                        "Out-chat command 'revoke_rule' only accepts action='revoke'."
                    )
                ru_copy = dict(ru)
                ru_copy["action"] = "revoke"
                rule_list.append(ru_copy)

        elif command_type == "set_outchat_premise":
            raw_rules = self._extract_outchat_records(
                payload,
                command_type=command_type,
                singular_key="rule",
                plural_key="rule_updates",
                flat_allowed_keys=RULE_KEYS,
                extra_wrapper_keys=PREMISE_EXTRA_KEYS,
            )
            for ru in raw_rules:
                if ru.get("rule_kind") is not None and str(ru["rule_kind"]) != "outchat_premise":
                    raise ValidationError(
                        "Out-chat command 'set_outchat_premise' requires rule_kind='outchat_premise' "
                        "(or omit 'rule_kind')."
                    )
                ru_copy = dict(ru)
                ru_copy["rule_kind"] = "outchat_premise"
                rule_list.append(ru_copy)
            if payload.get("create_thread"):
                thread_priority = _opt_int(payload, "priority", 10, context=ctx)
                for primary in rule_list:
                    linked_thr_id = _new_id("thr")
                    pr_scope = (
                        dict(primary["scope"])
                        if isinstance(primary.get("scope"), dict)
                        else (
                            _loads(primary.get("scope_json"), {})
                            if primary.get("scope_json") is not None
                            else {}
                        )
                    )
                    if not isinstance(pr_scope, dict):
                        pr_scope = {}
                    pr_scope["_linked_thread_id"] = linked_thr_id
                    primary["scope"] = pr_scope
                    primary.pop("scope_json", None)
                    thr_list.append(
                        {
                            "thread_id": linked_thr_id,
                            "thread_kind": "outchat_premise",
                            "title": _opt_str(primary, "title", "Out-chat Premise"),
                            "description": _opt_str(primary, "content", ""),
                            "priority": thread_priority,
                        }
                    )

        elif command_type == "grant_permission":
            perm_list = self._extract_outchat_records(
                payload,
                command_type=command_type,
                singular_key="permission",
                plural_key="permissions",
                flat_allowed_keys=PERMISSION_KEYS,
            )

        elif command_type == "revoke_permission":
            raw_perms = self._extract_outchat_records(
                payload,
                command_type=command_type,
                singular_key="permission",
                plural_key="permissions",
                flat_allowed_keys=REVOKE_PERMISSION_KEYS,
            )
            for pr in raw_perms:
                _validate_dict_keys(pr, REVOKE_PERMISSION_KEYS, context=ctx)
                if "action" in pr and str(pr["action"]).lower() != "revoke":
                    raise ValidationError(
                        "Out-chat command 'revoke_permission' only accepts action='revoke'."
                    )
                pr_copy = dict(pr)
                pr_copy["action"] = "revoke"
                perm_list.append(pr_copy)

        elif command_type in ("create_item", "upsert_item", "edit_item"):
            item_list = self._extract_outchat_records(
                payload,
                command_type=command_type,
                singular_key="item",
                plural_key="item_updates",
                flat_allowed_keys=ITEM_KEYS,
            )

        elif command_type == "delete_item":
            raw_del_items = self._extract_outchat_records(
                payload,
                command_type=command_type,
                singular_key="item",
                plural_key="item_updates",
                flat_allowed_keys=DELETE_ITEM_KEYS,
            )
            for di in raw_del_items:
                _validate_dict_keys(di, DELETE_ITEM_KEYS, context=ctx)
                iid = di.get("item_id")
                if not iid or not isinstance(iid, str):
                    raise ValidationError("Out-chat command 'delete_item' requires 'item_id'.")
                delete_item_ids.append(iid)

        elif command_type in ("upsert_relationship", "edit_relationship"):
            rel_list = self._extract_outchat_records(
                payload,
                command_type=command_type,
                singular_key="relationship",
                plural_key="relationships",
                flat_allowed_keys=RELATIONSHIP_KEYS,
            )

        elif command_type == "add_memory":
            mem_list = self._extract_outchat_records(
                payload,
                command_type=command_type,
                singular_key="memory",
                plural_key="memories",
                flat_allowed_keys=MEMORY_KEYS,
            )

        elif command_type in ("edit_memory", "refute_memory", "delete_memory"):
            raw_edits = self._extract_outchat_records(
                payload,
                command_type=command_type,
                singular_key="memory",
                plural_key="memories",
                flat_allowed_keys=MEMORY_UPDATE_KEYS,
            )
            for me in raw_edits:
                me_copy = dict(me)
                if command_type == "refute_memory":
                    me_copy["epistemic_status"] = "refuted"
                elif command_type == "delete_memory":
                    me_copy["erased"] = True
                mem_edit_list.append(me_copy)

        elif command_type == "record_event":
            raw_events = self._extract_outchat_records(
                payload,
                command_type=command_type,
                singular_key="event",
                plural_key="events",
                flat_allowed_keys=EVENT_KEYS,
            )
            for ev in raw_events:
                ev_copy = dict(ev)
                ev_copy.setdefault("cause_source", "outchat")
                evt_list.append(ev_copy)

        elif command_type in ("upsert_thread", "add_thread"):
            thr_list = self._extract_outchat_records(
                payload,
                command_type=command_type,
                singular_key="thread",
                plural_key="thread_updates",
                flat_allowed_keys=THREAD_KEYS,
            )

        elif command_type == "start_possession":
            _validate_dict_keys(payload, START_POSSESSION_KEYS, context=ctx)
            host_id = payload.get("host_entity_id")
            if not host_id or not isinstance(host_id, str):
                raise ValidationError(
                    "Out-chat command 'start_possession' requires non-empty 'host_entity_id'. "
                    f"Allowed keys: {sorted(START_POSSESSION_KEYS)}.",
                    details={
                        "command_type": command_type,
                        "required_keys": ["host_entity_id"],
                        "allowed_keys": sorted(START_POSSESSION_KEYS),
                    },
                )
            # Per canonical rule §7.3B: default to T1 when possession_mode is omitted
            pmode = (
                "T1"
                if payload.get("possession_mode") is None
                else payload.get("possession_mode")
            )
            if pmode not in VALID_POSSESSION_MODES:
                raise ValidationError(
                    f"Out-chat command 'start_possession' requires valid 'possession_mode' in "
                    f"{sorted(VALID_POSSESSION_MODES)}, got {pmode!r}.",
                    details={
                        "command_type": command_type,
                        "possession_mode": pmode,
                        "valid_possession_modes": sorted(VALID_POSSESSION_MODES),
                    },
                )
            if (
                "session_meta" in payload
                and payload["session_meta"] is not None
                and not isinstance(payload["session_meta"], dict)
            ):
                raise ValidationError(f"{ctx}.session_meta must be a JSON object (dict).")
            if payload.get("implanted_memories") is not None:
                implanted = _validate_list_of_dicts(
                    payload.get("implanted_memories"),
                    context=f"{ctx}.implanted_memories",
                )
                for im in implanted:
                    im_copy = dict(im)
                    im_copy.setdefault("owner_entity_id", host_id)
                    if pmode == "T3":
                        im_copy.setdefault("source_basis", "t3_implanted_meta")
                        existing_tags = list(im_copy.get("tags") or [])
                        for req_tag in ("t3_implanted", "meta"):
                            if req_tag not in existing_tags:
                                existing_tags.append(req_tag)
                        im_copy["tags"] = existing_tags
                    mem_list.append(im_copy)
            session_cfg = {
                "mode": "possessing",
                "host_entity_id": host_id,
                "possession_mode": pmode,
                "session_meta": payload.get("session_meta"),
            }

        elif command_type == "detach_possession":
            _validate_dict_keys(payload, DETACH_POSSESSION_KEYS, context=ctx)
            if (
                payload.get("return_mode") is not None
                and payload.get("mode") is not None
                and payload["return_mode"] != payload["mode"]
            ):
                raise ValidationError(
                    "Conflicting 'return_mode' and 'mode' in 'detach_possession' payload."
                )
            ret_mode = (
                payload["return_mode"]
                if payload.get("return_mode") is not None
                else (payload["mode"] if payload.get("mode") is not None else "observer")
            )
            if ret_mode not in VALID_DETACH_RETURN_MODES:
                raise ValidationError(
                    f"Invalid return_mode '{ret_mode}' for 'detach_possession'. "
                    f"Must be one of {sorted(VALID_DETACH_RETURN_MODES)}.",
                    details={
                        "return_mode": ret_mode,
                        "valid_return_modes": sorted(VALID_DETACH_RETURN_MODES),
                    },
                )
            if (
                "session_meta" in payload
                and payload["session_meta"] is not None
                and not isinstance(payload["session_meta"], dict)
            ):
                raise ValidationError(f"{ctx}.session_meta must be a JSON object (dict).")
            preserve_vessel_state = bool(payload.get("preserve_vessel_state", False))
            session_cfg = {
                "mode": ret_mode,
                "host_entity_id": None,
                "possession_mode": None,
                "session_meta": payload.get("session_meta"),
            }

        elif command_type == "set_session_state":
            if "session_state" in payload:
                _validate_dict_keys(payload, frozenset({"session_state"}), context=ctx)
                session_cfg = _validate_dict_keys(
                    payload["session_state"],
                    SESSION_STATE_KEYS,
                    context=f"{ctx}.session_state",
                )
            else:
                session_cfg = _validate_dict_keys(
                    payload, SESSION_STATE_KEYS, context=ctx
                )
            if not session_cfg:
                raise ValidationError(
                    "Out-chat command 'set_session_state' requires at least one key from "
                    f"{sorted(SESSION_STATE_KEYS)}.",
                    details={
                        "command_type": command_type,
                        "allowed_keys": sorted(SESSION_STATE_KEYS),
                    },
                )
            if (
                "session_meta" in session_cfg
                and session_cfg["session_meta"] is not None
                and not isinstance(session_cfg["session_meta"], dict)
            ):
                raise ValidationError(f"{ctx}.session_meta must be a JSON object (dict).")

        elif command_type == "batch_update":
            _validate_dict_keys(payload, BATCH_UPDATE_KEYS, context=ctx)
            if not payload:
                raise ValidationError(
                    "Out-chat command 'batch_update' requires a non-empty payload with one or more keys "
                    f"from {sorted(BATCH_UPDATE_KEYS)}.",
                    details={
                        "command_type": command_type,
                        "allowed_keys": sorted(BATCH_UPDATE_KEYS),
                    },
                )
            if any(k in payload for k in WORLD_UPDATE_KEYS):
                for dict_key in ("ontology_schema", "ontology_patch", "metadata", "metadata_patch"):
                    if payload.get(dict_key) is not None and not isinstance(
                        payload[dict_key], dict
                    ):
                        raise ValidationError(f"{ctx}.{dict_key} must be a JSON object (dict).")
                world_update_payload = payload
            entity_list = _validate_list_of_dicts(
                payload.get("entity_updates"), context=f"{ctx}.entity_updates"
            )
            rule_list = _validate_list_of_dicts(
                payload.get("rule_updates"), context=f"{ctx}.rule_updates"
            )
            perm_list = _validate_list_of_dicts(
                payload.get("permissions"), context=f"{ctx}.permissions"
            )
            item_list = _validate_list_of_dicts(
                payload.get("item_updates"), context=f"{ctx}.item_updates"
            )
            rel_list = _validate_list_of_dicts(
                payload.get("relationships"), context=f"{ctx}.relationships"
            )
            mem_list = _validate_list_of_dicts(
                payload.get("memories"), context=f"{ctx}.memories"
            )
            evt_list = [
                {
                    **ev,
                    "cause_source": (
                        ev["cause_source"]
                        if ev.get("cause_source") is not None
                        else "outchat"
                    ),
                }
                for ev in _validate_list_of_dicts(
                    payload.get("events"), context=f"{ctx}.events"
                )
            ]
            thr_list = _validate_list_of_dicts(
                payload.get("thread_updates"), context=f"{ctx}.thread_updates"
            )
            if payload.get("session_state") is not None:
                session_cfg = _validate_dict_keys(
                    payload["session_state"],
                    SESSION_STATE_KEYS,
                    context=f"{ctx}.session_state",
                )
                if not session_cfg:
                    raise ValidationError(
                        f"{ctx}.session_state requires at least one key from "
                        f"{sorted(SESSION_STATE_KEYS)}."
                    )
                if (
                    "session_meta" in session_cfg
                    and session_cfg["session_meta"] is not None
                    and not isinstance(session_cfg["session_meta"], dict)
                ):
                    raise ValidationError(
                        f"{ctx}.session_state.session_meta must be a JSON object (dict)."
                    )

        with self._open_db(conversation_id, must_exist=True) as conn:
            with self._transaction(conn):
                world = self._get_world_row(conn, conversation_id)
                world_id = world["world_id"]
                current_head = world["active_head_revision_id"]
                if (
                    expected_parent_revision is not None
                    and expected_parent_revision != current_head
                ):
                    raise RevisionConflictError(
                        f"Expected parent revision '{expected_parent_revision}' does not match "
                        f"current active_head '{current_head}'.",
                        details={
                            "expected_parent_revision": expected_parent_revision,
                            "active_head_revision_id": current_head,
                        },
                    )

                before_state = self._capture_world_state(conn, world_id)
                prev_session = self._get_session_row(conn, world_id)

                if command_type == "detach_possession" and prev_session["mode"] != "possessing":
                    raise ValidationError(
                        f"Cannot execute 'detach_possession': current session mode is "
                        f"'{prev_session['mode']}' (not 'possessing'). Use command_type='set_session_state' "
                        "to switch between 'admin' and 'observer'.",
                        details={
                            "command_type": command_type,
                            "current_mode": prev_session["mode"],
                        },
                    )
                if (
                    command_type == "start_possession"
                    and session_cfg is not None
                    and session_cfg.get("possession_mode") == "T3"
                    and mem_list
                    and prev_session["mode"] == "possessing"
                    and prev_session["possession_mode"] == "T3"
                    and prev_session["host_entity_id"] == session_cfg.get("host_entity_id")
                ):
                    raise ValidationError(
                        f"Host '{prev_session['host_entity_id']}' is already in active T3 possession with a "
                        "frozen implanted_meta_cutoff_revision (§7.3 [T3] forbids updating new meta memories "
                        "onto an active T3 host). Detach and re-possess in T3 for a fresh meta snapshot, "
                        "or use 'add_memory' without meta tags for non-meta in-world memories.",
                        details={
                            "command_type": command_type,
                            "host_entity_id": prev_session["host_entity_id"],
                            "implanted_meta_cutoff_revision": prev_session["implanted_meta_cutoff_revision"],
                            "rulebook_ref": "luat_nen_goc.txt#L201-L207",
                        },
                    )

                # Verify edit_* commands target existing records
                if command_type == "edit_entity":
                    for ent in entity_list:
                        eid = ent.get("entity_id")
                        if not eid:
                            raise ValidationError(
                                "Out-chat command 'edit_entity' requires 'entity_id'."
                            )
                        self._require_active_entity_exists(
                            conn, world_id=world_id, entity_id=str(eid), role="edit_entity"
                        )
                elif command_type == "edit_item":
                    for it in item_list:
                        iid = it.get("item_id")
                        if not iid:
                            raise ValidationError(
                                "Out-chat command 'edit_item' requires 'item_id'."
                            )
                        found = conn.execute(
                            "SELECT item_id FROM items_and_resources WHERE world_id = ? AND item_id = ?",
                            (world_id, iid),
                        ).fetchone()
                        if found is None:
                            raise NotFoundError(
                                f"Cannot edit item '{iid}': item does not exist.",
                                details={"item_id": iid},
                            )
                elif command_type == "edit_relationship":
                    for rel in rel_list:
                        rid = rel.get("relationship_id")
                        if not rid:
                            raise ValidationError(
                                "Out-chat command 'edit_relationship' requires 'relationship_id'."
                            )
                        found = conn.execute(
                            "SELECT relationship_id FROM relationships WHERE world_id = ? AND relationship_id = ?",
                            (world_id, rid),
                        ).fetchone()
                        if found is None:
                            raise NotFoundError(
                                f"Cannot edit relationship '{rid}': relationship does not exist.",
                                details={"relationship_id": rid},
                            )

                now = _utc_now()
                new_rev_id, new_seq = self._insert_revision(
                    conn,
                    world_id=world_id,
                    parent_revision_id=current_head,
                    branch_id=world["active_branch_id"],
                    turn_kind="outchat",
                    summary=summary or f"Out-chat command: {command_type}",
                    now=now,
                )

                applied: dict[str, Any] = {
                    "entities": [],
                    "deleted_entities": [],
                    "rules": [],
                    "permissions": [],
                    "items": [],
                    "deleted_items": [],
                    "relationships": [],
                    "memories": [],
                    "memory_updates": [],
                    "events": [],
                    "threads": [],
                    "t4_erased_memory_ids": [],
                    "t4_collapsed_empty_vessel": None,
                    "t3_cutoff_frozen_revision": None,
                    "world_reset": False,
                    "world_updated": False,
                    "session_updated": False,
                }

                # 0. Full world reset (reversible via rollback + automatic pre-reset physical backup!)
                if reset_world_payload is not None:
                    pre_reset_backup: str | None = None
                    try:
                        db_path_cur = self.get_db_path(conversation_id)
                        if db_path_cur.is_file():
                            auto_b_dir = self.worlds_dir.parent / "backups"
                            ts_b = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                            b_dest = (
                                auto_b_dir
                                / f"{conversation_id}.pre-reset-{ts_b}-{uuid.uuid4().hex[:6]}.db"
                            ).resolve()
                            self._online_backup_file(db_path_cur, b_dest)
                            pre_reset_backup = str(b_dest)
                    except Exception:
                        pre_reset_backup = None
                    applied["pre_reset_backup_path"] = pre_reset_backup
                    new_name = _opt_str(reset_world_payload, "world_name", "Untitled World")
                    new_desc = _opt_str(reset_world_payload, "description", "")
                    new_ont = _canonicalize_ontology_schema(
                        reset_world_payload.get("ontology_schema") or {}
                    )
                    new_meta = dict(reset_world_payload.get("metadata") or {})
                    new_meta[INTERNAL_RESET_FLOOR_KEY] = int(new_seq)
                    conn.execute(
                        "UPDATE user_session_state SET mode = 'admin', host_entity_id = NULL, possession_mode = NULL, linked_at_revision = NULL, implanted_meta_cutoff_revision = NULL, detached_at_revision = NULL, session_meta_json = '{}', updated_at_revision = ?, updated_at = ? WHERE world_id = ?",
                        (new_rev_id, now, world_id),
                    )
                    conn.execute(
                        "UPDATE entities SET status = 'deleted', updated_at_revision = ?, updated_at = ? WHERE world_id = ? AND status NOT IN ('pruned_by_rollback', 'deleted')",
                        (new_rev_id, now, world_id),
                    )
                    conn.execute(
                        "UPDATE world_rules SET status = 'revoked', updated_at_revision = ?, updated_at = ? WHERE world_id = ? AND status = 'active'",
                        (new_rev_id, now, world_id),
                    )
                    conn.execute(
                        "UPDATE permissions SET status = 'revoked', updated_at_revision = ?, updated_at = ? WHERE world_id = ? AND status = 'active'",
                        (new_rev_id, now, world_id),
                    )
                    conn.execute(
                        "UPDATE items_and_resources SET operational_state = 'deleted', updated_at_revision = ?, updated_at = ? WHERE world_id = ? AND operational_state != 'deleted'",
                        (new_rev_id, now, world_id),
                    )
                    conn.execute(
                        "UPDATE relationships SET status = 'inactive', updated_at_revision = ?, updated_at = ? WHERE world_id = ? AND status = 'active'",
                        (new_rev_id, now, world_id),
                    )
                    conn.execute(
                        "UPDATE active_threads SET status = 'pruned', updated_at_revision = ?, updated_at = ? WHERE world_id = ? AND status = 'active'",
                        (new_rev_id, now, world_id),
                    )
                    conn.execute(
                        "UPDATE memories_and_knowledge SET paradox_visible_to_json = '[]', updated_at = ? WHERE world_id = ? AND paradox_visible_to_json != '[]'",
                        (now, world_id),
                    )
                    conn.execute(
                        "UPDATE worlds SET name = ?, description = ?, ontology_schema_json = ?, metadata_json = ?, updated_at = ? WHERE world_id = ?",
                        (new_name, new_desc, _dumps(new_ont), _dumps(new_meta), now, world_id),
                    )
                    self._rebuild_active_fts(conn, world_id)
                    applied["world_reset"] = True

                # 1. World metadata / ontology updates (shallow-merge by default to prevent losing sibling keys)
                if world_update_payload is not None:
                    new_name = _opt_str(world_update_payload, "world_name", world["name"])
                    new_desc = _opt_str(
                        world_update_payload, "description", world["description"]
                    )
                    cur_ont = _canonicalize_ontology_schema(
                        _loads(world["ontology_schema_json"], {})
                    )
                    in_ont_schema = (
                        _canonicalize_ontology_schema(world_update_payload["ontology_schema"])
                        if world_update_payload.get("ontology_schema") is not None
                        else None
                    )
                    in_ont_patch = (
                        _canonicalize_ontology_schema(world_update_payload["ontology_patch"])
                        if world_update_payload.get("ontology_patch") is not None
                        else None
                    )
                    if in_ont_schema is not None:
                        if world_update_payload.get("replace_ontology") is True:
                            new_ont = dict(in_ont_schema)
                        else:
                            new_ont = _merge_ontology_preserving_canonical(
                                cur_ont, in_ont_schema
                            )
                    else:
                        new_ont = dict(cur_ont)
                    if in_ont_patch is not None:
                        new_ont = _merge_ontology_preserving_canonical(
                            new_ont, in_ont_patch
                        )
                    # Out-chat precedence (§5/§11):
                    # 1) Explicitly placing axes in inferred_defaults unlocks them from locked_axes
                    #    (unless re-locked in the same call); explicitly locking removes from inferred_defaults.
                    # 2) Setting a concrete axis value (without placing it in inferred_defaults in this call)
                    #    promotes it out of inferred_defaults.
                    explicit_ont_sources: dict[str, Any] = {}
                    if isinstance(in_ont_schema, dict):
                        explicit_ont_sources.update(in_ont_schema)
                    if isinstance(in_ont_patch, dict):
                        explicit_ont_sources.update(in_ont_patch)
                    if explicit_ont_sources:
                        explicit_inf = {
                            _normalize_ontology_axis(x)
                            for x in (
                                explicit_ont_sources.get("inferred_defaults")
                                if isinstance(explicit_ont_sources.get("inferred_defaults"), list)
                                else []
                            )
                            if isinstance(x, str)
                        }
                        explicit_locked = {
                            _normalize_ontology_axis(x)
                            for x in (
                                explicit_ont_sources.get("locked_axes")
                                if isinstance(explicit_ont_sources.get("locked_axes"), list)
                                else []
                            )
                            if isinstance(x, str)
                        }
                        unlock_axes = explicit_inf - explicit_locked
                        if unlock_axes and isinstance(new_ont.get("locked_axes"), list):
                            new_ont["locked_axes"] = [
                                x
                                for x in new_ont["locked_axes"]
                                if not (isinstance(x, str) and _normalize_ontology_axis(x) in unlock_axes)
                            ]
                        relock_axes = explicit_locked - explicit_inf
                        if relock_axes and isinstance(new_ont.get("inferred_defaults"), list):
                            new_ont["inferred_defaults"] = [
                                x
                                for x in new_ont["inferred_defaults"]
                                if not (isinstance(x, str) and _normalize_ontology_axis(x) in relock_axes)
                            ]
                        if isinstance(new_ont.get("inferred_defaults"), list):
                            promoted_axes = {
                                _normalize_ontology_axis(k)
                                for k, v in explicit_ont_sources.items()
                                if k not in _ONTOLOGY_META_KEYS
                                and k not in _ONTOLOGY_CONTROL_KEYS
                                and not (isinstance(v, str) and v.strip().lower() in ("", "minimal_default"))
                                and _normalize_ontology_axis(k) not in explicit_inf
                            }
                            if promoted_axes:
                                new_ont["inferred_defaults"] = [
                                    x
                                    for x in new_ont["inferred_defaults"]
                                    if not (isinstance(x, str) and _normalize_ontology_axis(x) in promoted_axes)
                                ]

                    cur_meta = _loads(world["metadata_json"], {})
                    if not isinstance(cur_meta, dict):
                        cur_meta = {}
                    preserved_floor = cur_meta.get(INTERNAL_RESET_FLOOR_KEY)
                    if world_update_payload.get("metadata") is not None:
                        if world_update_payload.get("replace_metadata") is True:
                            new_meta = dict(world_update_payload["metadata"])
                        else:
                            new_meta = {**cur_meta, **world_update_payload["metadata"]}
                    else:
                        new_meta = dict(cur_meta)
                    if world_update_payload.get("metadata_patch") is not None:
                        new_meta = {**new_meta, **world_update_payload["metadata_patch"]}
                    if preserved_floor is not None and INTERNAL_RESET_FLOOR_KEY not in new_meta:
                        new_meta[INTERNAL_RESET_FLOOR_KEY] = preserved_floor

                    conn.execute(
                        """
                        UPDATE worlds
                        SET name = ?, description = ?, ontology_schema_json = ?,
                            metadata_json = ?, updated_at = ?
                        WHERE world_id = ?
                        """,
                        (
                            new_name,
                            new_desc,
                            _dumps(new_ont),
                            _dumps(new_meta),
                            now,
                            world_id,
                        ),
                    )

                # 2. Entities (before permissions/session/memories so FK targets exist)
                for ent in entity_list:
                    applied["entities"].append(
                        self._upsert_entity(
                            conn,
                            world_id=world_id,
                            revision_id=new_rev_id,
                            data=ent,
                            now=now,
                            context=ctx,
                        )
                    )
                for del_eid in delete_entity_ids:
                    self._require_active_entity_exists(
                        conn, world_id=world_id, entity_id=del_eid, role="delete_entity"
                    )
                    conn.execute(
                        "UPDATE entities SET status = 'deleted', updated_at_revision = ?, updated_at = ? WHERE world_id = ? AND entity_id = ?",
                        (new_rev_id, now, world_id, del_eid),
                    )
                    erased_on_del = self._finalize_entity_deletion(
                        conn,
                        world_id=world_id,
                        entity_id=del_eid,
                        revision_id=new_rev_id,
                        now=now,
                    )
                    if erased_on_del:
                        applied["t4_erased_memory_ids"].extend(erased_on_del)
                    applied["deleted_entities"].append(del_eid)

                # 3. Rules & Out-chat premises
                for ru in rule_list:
                    applied["rules"].append(
                        self._upsert_rule(
                            conn,
                            world_id=world_id,
                            revision_id=new_rev_id,
                            data=ru,
                            now=now,
                            context=ctx,
                        )
                    )

                # 4. Permissions
                for pr in perm_list:
                    applied["permissions"].append(
                        self._upsert_permission(
                            conn,
                            world_id=world_id,
                            revision_id=new_rev_id,
                            data=pr,
                            now=now,
                            context=ctx,
                        )
                    )

                # 5. Items & Resources
                for it in item_list:
                    applied["items"].append(
                        self._upsert_item(
                            conn,
                            world_id=world_id,
                            revision_id=new_rev_id,
                            data=it,
                            now=now,
                            context=ctx,
                        )
                    )
                for del_iid in delete_item_ids:
                    found_item = conn.execute(
                        "SELECT item_id, operational_state FROM items_and_resources WHERE world_id = ? AND item_id = ?",
                        (world_id, del_iid),
                    ).fetchone()
                    if found_item is None or found_item["operational_state"] == "deleted":
                        raise NotFoundError(
                            f"Cannot delete item '{del_iid}': item does not exist.",
                            details={"item_id": del_iid},
                        )
                    conn.execute(
                        "UPDATE items_and_resources SET operational_state = 'deleted', updated_at_revision = ?, updated_at = ? WHERE world_id = ? AND item_id = ?",
                        (new_rev_id, now, world_id, del_iid),
                    )
                    applied["deleted_items"].append(del_iid)

                # 6. Relationships
                for rel in rel_list:
                    applied["relationships"].append(
                        self._upsert_relationship(
                            conn,
                            world_id=world_id,
                            revision_id=new_rev_id,
                            data=rel,
                            now=now,
                            context=ctx,
                        )
                    )

                # 7. Memories (insert new + edit/refute existing)
                for mem in mem_list:
                    applied["memories"].append(
                        self._insert_memory(
                            conn,
                            world_id=world_id,
                            revision_id=new_rev_id,
                            data=mem,
                            now=now,
                            context=ctx,
                        )
                    )
                for med in mem_edit_list:
                    applied["memory_updates"].append(
                        self._edit_memory(
                            conn,
                            world_id=world_id,
                            data=med,
                            now=now,
                            context=ctx,
                            allow_system_visibility=True,
                        )
                    )

                # 8. Events (auto-stamp active world_time when event details omit it)
                effective_oc_wt = None
                if evt_list:
                    w_meta_row = conn.execute(
                        "SELECT metadata_json FROM worlds WHERE world_id = ?",
                        (world_id,),
                    ).fetchone()
                    if w_meta_row is not None:
                        effective_oc_wt = self._extract_world_time(
                            _loads(w_meta_row["metadata_json"], {})
                        )
                for ev in evt_list:
                    ev_copy = dict(ev)
                    if ev_copy.get("cause_source") is None:
                        ev_copy["cause_source"] = "outchat"
                    if effective_oc_wt is not None:
                        existing_det = (
                            dict(ev_copy["details"])
                            if isinstance(ev_copy.get("details"), dict)
                            else (
                                _loads(ev_copy.get("details_json"), {})
                                if ev_copy.get("details_json") is not None
                                else {}
                            )
                        )
                        if (
                            isinstance(existing_det, dict)
                            and self._extract_world_time(existing_det) is None
                        ):
                            existing_det["world_time"] = effective_oc_wt
                            ev_copy["details"] = existing_det
                            ev_copy.pop("details_json", None)
                    applied["events"].append(
                        self._insert_event(
                            conn,
                            world_id=world_id,
                            revision_id=new_rev_id,
                            data=ev_copy,
                            now=now,
                            context=ctx,
                        )
                    )

                # 9. Active threads
                for th in thr_list:
                    applied["threads"].append(
                        self._upsert_thread(
                            conn,
                            world_id=world_id,
                            revision_id=new_rev_id,
                            data=th,
                            now=now,
                            context=ctx,
                        )
                    )

                # 10. Session state / Possession transitions (T1/T2/T3/T4)
                if session_cfg is not None:
                    new_mode = _opt_str(session_cfg, "mode", prev_session["mode"])
                    if new_mode not in VALID_SESSION_MODES:
                        raise ValidationError(
                            f"Invalid session mode '{new_mode}'. Must be one of {sorted(VALID_SESSION_MODES)}."
                        )
                    if new_mode != "possessing" and (
                        session_cfg.get("host_entity_id") is not None
                        or session_cfg.get("possession_mode") is not None
                    ):
                        raise ValidationError(
                            "Setting 'host_entity_id' or 'possession_mode' requires mode='possessing' "
                            "(or use command_type='start_possession').",
                            details={
                                "mode": new_mode,
                                "host_entity_id": session_cfg.get("host_entity_id"),
                                "possession_mode": session_cfg.get("possession_mode"),
                            },
                        )
                    if new_mode == "possessing":
                        new_host = session_cfg.get("host_entity_id")
                        new_pmode = session_cfg.get("possession_mode")
                        if not new_host:
                            raise ValidationError(
                                "Possessing mode requires 'host_entity_id'."
                            )
                        self._require_active_entity_exists(
                            conn,
                            world_id=world_id,
                            entity_id=str(new_host),
                            role="host_entity_id",
                        )
                        if new_pmode not in VALID_POSSESSION_MODES:
                            raise ValidationError(
                                f"Possessing mode requires valid 'possession_mode' in {sorted(VALID_POSSESSION_MODES)}."
                            )
                    else:
                        new_host = None
                        new_pmode = None

                    # Check T4 detach: was previously possessing in T4 and now detaching or switching
                    was_t4 = (
                        prev_session["mode"] == "possessing"
                        and prev_session["possession_mode"] == "T4"
                        and prev_session["host_entity_id"] is not None
                    )
                    leaving_t4 = was_t4 and (
                        new_mode != "possessing"
                        or new_pmode != "T4"
                        or new_host != prev_session["host_entity_id"]
                    )
                    detached_at_rev = prev_session["detached_at_revision"]
                    if leaving_t4:
                        detached_at_rev = new_rev_id
                        erased_ids = self._apply_t4_detach_memory_erasure(
                            conn,
                            world_id=world_id,
                            host_entity_id=prev_session["host_entity_id"],
                            linked_at_revision=prev_session["linked_at_revision"],
                            detached_at_revision=new_rev_id,
                            now=now,
                        )
                        applied["t4_erased_memory_ids"] = erased_ids
                        # Per §7.3 [T4]: an empty vessel collapses into an inanimate object on detach
                        # unless Out-chat overrides (preserve_vessel_state or autonomous core).
                        if not preserve_vessel_state:
                            host_row = conn.execute(
                                "SELECT state_json, status FROM entities WHERE world_id = ? AND entity_id = ?",
                                (world_id, prev_session["host_entity_id"]),
                            ).fetchone()
                            if host_row is not None:
                                h_state = _loads(host_row["state_json"], {})
                                if (
                                    isinstance(h_state, dict)
                                    and h_state.get("is_empty_vessel") is True
                                    and h_state.get("has_autonomous_core") is not True
                                    and host_row["status"] != "inanimate"
                                ):
                                    conn.execute(
                                        "UPDATE entities SET status = 'inanimate', updated_at_revision = ?, updated_at = ? WHERE world_id = ? AND entity_id = ?",
                                        (new_rev_id, now, world_id, prev_session["host_entity_id"]),
                                    )
                                    applied["t4_collapsed_empty_vessel"] = prev_session["host_entity_id"]

                    # Check T2 detach/switch for host awareness tracking (§7.3 [T2])
                    was_t2 = (
                        prev_session["mode"] == "possessing"
                        and prev_session["possession_mode"] == "T2"
                        and prev_session["host_entity_id"] is not None
                    )
                    leaving_t2 = was_t2 and (
                        new_mode != "possessing"
                        or new_pmode != "T2"
                        or new_host != prev_session["host_entity_id"]
                    )

                    # Check T3 detach/switch so legacy DBs mid-T3 also persist the host T3 stamp
                    was_t3 = (
                        prev_session["mode"] == "possessing"
                        and prev_session["possession_mode"] == "T3"
                        and prev_session["host_entity_id"] is not None
                    )
                    leaving_t3 = was_t3 and (
                        new_mode != "possessing"
                        or new_pmode != "T3"
                        or new_host != prev_session["host_entity_id"]
                    )
                    if leaving_t3 and prev_session["implanted_meta_cutoff_revision"]:
                        self._stamp_entity_t3_implant(
                            conn,
                            world_id=world_id,
                            entity_id=str(prev_session["host_entity_id"]),
                            cutoff_revision_id=str(
                                prev_session["implanted_meta_cutoff_revision"]
                            ),
                            revision_id=new_rev_id,
                            now=now,
                        )

                    # Determine linked_at_revision & T3 frozen implanted_meta_cutoff_revision
                    same_possession = (
                        prev_session["mode"] == "possessing"
                        and new_mode == "possessing"
                        and prev_session["host_entity_id"] == new_host
                        and prev_session["possession_mode"] == new_pmode
                    )
                    if new_mode == "possessing":
                        # Reactivate a collapsed empty vessel (status='inanimate' after T4 detach)
                        # when the user re-possesses it.
                        repossess_row = conn.execute(
                            "SELECT status, state_json FROM entities WHERE world_id = ? AND entity_id = ?",
                            (world_id, str(new_host)),
                        ).fetchone()
                        if repossess_row is not None and repossess_row["status"] == "inanimate":
                            rp_state = _loads(repossess_row["state_json"], {})
                            if isinstance(rp_state, dict) and rp_state.get("is_empty_vessel") is True:
                                conn.execute(
                                    "UPDATE entities SET status = 'active', updated_at_revision = ?, updated_at = ? WHERE world_id = ? AND entity_id = ?",
                                    (new_rev_id, now, world_id, str(new_host)),
                                )
                                applied["reactivated_empty_vessel"] = str(new_host)
                        linked_at_rev = (
                            prev_session["linked_at_revision"]
                            if same_possession
                            else new_rev_id
                        )
                        if new_pmode == "T3":
                            # Automatically freeze implanted_meta_cutoff_revision on T3 start;
                            # never advance it while T3 stays linked to the same host.
                            if same_possession and prev_session["implanted_meta_cutoff_revision"]:
                                cutoff_rev = prev_session["implanted_meta_cutoff_revision"]
                            else:
                                cutoff_rev = new_rev_id
                            applied["t3_cutoff_frozen_revision"] = cutoff_rev
                            # Persist T3 implant marker + frozen cutoff onto the host entity itself
                            # so T3 guardrails & meta-cutoff isolation survive detach_possession.
                            self._stamp_entity_t3_implant(
                                conn,
                                world_id=world_id,
                                entity_id=str(new_host),
                                cutoff_revision_id=str(cutoff_rev),
                                revision_id=new_rev_id,
                                now=now,
                            )
                        else:
                            cutoff_rev = None
                        if not same_possession:
                            detached_at_rev = None
                    else:
                        linked_at_rev = None
                        cutoff_rev = None
                        if prev_session["mode"] == "possessing" and not leaving_t4:
                            detached_at_rev = new_rev_id

                    latest_sess = self._get_session_row(conn, world_id)
                    cur_meta = _loads(latest_sess["session_meta_json"], {})
                    if not isinstance(cur_meta, dict):
                        cur_meta = {}
                    if isinstance(session_cfg.get("session_meta"), dict):
                        new_smeta = {**cur_meta, **session_cfg["session_meta"]}
                    else:
                        new_smeta = cur_meta
                    if leaving_t4:
                        new_smeta["last_t4_detached_host_entity_id"] = prev_session["host_entity_id"]
                        new_smeta["last_t4_detached_at_revision"] = new_rev_id
                        new_smeta["last_t4_erased_memory_count"] = len(
                            applied["t4_erased_memory_ids"]
                        )
                    if leaving_t2:
                        t2_prev_host = str(prev_session["host_entity_id"])
                        new_smeta["last_t2_detached_host_entity_id"] = t2_prev_host
                        new_smeta["last_t2_detached_at_revision"] = new_rev_id
                        detached_list = list(new_smeta.get("t2_detached_host_entity_ids") or [])
                        if t2_prev_host not in detached_list:
                            detached_list.append(t2_prev_host)
                        new_smeta["t2_detached_host_entity_ids"] = detached_list
                        # Per §7.3 [T2]: persist a neutral confirmed core memory on the host so
                        # long-term recall, FTS5 search, and World Atlas reflect post-detach awareness.
                        t2_host_row = conn.execute(
                            "SELECT status FROM entities WHERE world_id = ? AND entity_id = ?",
                            (world_id, t2_prev_host),
                        ).fetchone()
                        if t2_host_row is not None and t2_host_row["status"] not in (
                            "deleted",
                            "pruned_by_rollback",
                        ):
                            t2_aw_mem_id = self._insert_memory(
                                conn,
                                world_id=world_id,
                                revision_id=new_rev_id,
                                data={
                                    "owner_entity_id": t2_prev_host,
                                    "record_type": "memory",
                                    "content": (
                                        "Nhận thức rõ bản thân vừa bị một thực thể Quan sát viên "
                                        "khác chiếm quyền kiểm soát cơ thể."
                                    ),
                                    "epistemic_status": "confirmed",
                                    "source_basis": "t2_detach_awareness",
                                    "tags": ["core", "t2_detached"],
                                },
                                now=now,
                                context="detach_possession",
                                allow_system_visibility=True,
                            )
                            applied["memories"].append(t2_aw_mem_id)

                    conn.execute(
                        """
                        UPDATE user_session_state
                        SET mode = ?,
                            host_entity_id = ?,
                            possession_mode = ?,
                            linked_at_revision = ?,
                            implanted_meta_cutoff_revision = ?,
                            detached_at_revision = ?,
                            session_meta_json = ?,
                            updated_at_revision = ?,
                            updated_at = ?
                        WHERE world_id = ?
                        """,
                        (
                            new_mode,
                            new_host,
                            new_pmode,
                            linked_at_rev,
                            cutoff_rev,
                            detached_at_rev,
                            _dumps(new_smeta),
                            new_rev_id,
                            now,
                            world_id,
                        ),
                    )

                # Anti silent no-op guardrail: NEVER create an empty Out-chat revision
                after_state = self._capture_world_state(conn, world_id)
                world_changed = before_state["world"] != after_state["world"]
                session_changed = _strip_volatile_row(
                    before_state["user_session_state"]
                ) != _strip_volatile_row(after_state["user_session_state"])
                applied["world_updated"] = world_changed
                applied["session_updated"] = session_changed

                has_meaningful_change = (
                    _has_meaningful_state_change(before_state, after_state)
                    or bool(applied["memories"])
                    or bool(applied["memory_updates"])
                    or bool(applied["events"])
                    or bool(applied["world_reset"])
                )
                if not has_meaningful_change:
                    raise ValidationError(
                        f"Out-chat command '{command_type}' produced no actual state change "
                        "(empty or identical payload). Refusing to create an empty revision.",
                        details={
                            "command_type": command_type,
                            "payload_keys": sorted(payload.keys()),
                        },
                    )

                conn.execute(
                    "UPDATE worlds SET active_head_revision_id = ?, updated_at = ? WHERE world_id = ?",
                    (new_rev_id, now, world_id),
                )
                took_snapshot = self._finalize_revision_snapshot_or_delta(
                    conn,
                    world_id=world_id,
                    revision_id=new_rev_id,
                    seq_no=new_seq,
                    snapshot_interval=int(world["snapshot_interval"]),
                    before_state=before_state,
                    payload_meta={
                        "command_type": command_type,
                        "applied": applied,
                    },
                    force_snapshot=bool(applied["world_reset"]),
                )
                result_summary = summary or f"Applied Out-chat command '{command_type}' at revision '{new_rev_id}'."
                audit_id = self._append_audit_log(
                    conn,
                    world_id=world_id,
                    command_type=command_type,
                    revision_id=new_rev_id,
                    target_revision_id=None,
                    payload={"input": payload, "applied": applied},
                    result_summary=result_summary,
                    now=now,
                )
                updated_session = self._get_session_row(conn, world_id)
                sensitive_scope_warnings: list[dict[str, Any]] = []
                if applied["permissions"]:
                    sensitive_scope_warnings = self._collect_sensitive_scope_warnings(
                        conn,
                        world_id=world_id,
                        granted_permission_ids=applied["permissions"],
                    )

            out_result: dict[str, Any] = {
                "revision_id": new_rev_id,
                "parent_revision_id": current_head,
                "branch_id": world["active_branch_id"],
                "seq_no": new_seq,
                "snapshot_taken": took_snapshot,
                "audit_id": audit_id,
                "applied": applied,
                "user_session_state": self._format_session(updated_session),
            }
            if sensitive_scope_warnings:
                out_result["sensitive_scope_warnings"] = sensitive_scope_warnings
            return out_result

    def _collect_sensitive_scope_warnings(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        granted_permission_ids: list[str],
    ) -> list[dict[str, Any]]:
        """Surface existing sensitive Out-chat protections when granting a broad reality-edit permission.

        Non-blocking reminder so AI can alert the user about older premises, core laws, or T3 hosts
        they may have forgotten, letting the user make the final decision on exclusions (`limits`).
        """
        broad_targets = {
            "*",
            "all",
            "global",
            "world_rules",
            "rules",
            "outchat_premise",
            "premises",
            "ontology",
            "memories",
            "memory",
            "t3",
        }
        broad_domains = {"", "*", "all", "global", "tất cả", "toàn bộ"}
        sensitive_domains = ("reality", "causality", "memory", "identity", "time")

        flagged_perms: list[dict[str, Any]] = []
        for pid in granted_permission_ids:
            perm, _ = self._lookup_permission_record(conn, world_id=world_id, permission_id=pid)
            if perm is None:
                continue
            if (
                perm.get("status") != "active"
                or perm.get("effective_layer") != "sim_reality_edit_granted"
            ):
                continue
            t_scope = str(perm.get("target_scope") or "").strip().lower()
            d_scope = str(perm.get("domain_scope") or "").strip().lower()
            can_unlock = bool(perm.get("can_unlock_outchat_locks", False))
            is_broad = (
                can_unlock
                or t_scope in broad_targets
                or d_scope in broad_domains
                or any(_domains_match(sd, d_scope) for sd in sensitive_domains)
            )
            if is_broad:
                flagged_perms.append(
                    {
                        "permission_id": perm["permission_id"],
                        "holder_entity_id": perm["holder_entity_id"],
                        "target_scope": perm.get("target_scope", "*"),
                        "domain_scope": perm.get("domain_scope", "*"),
                        "conditions": perm.get("conditions", ""),
                        "limits": perm.get("limits", ""),
                        "can_unlock_outchat_locks": can_unlock,
                    }
                )
        if not flagged_perms:
            return []

        w_row = conn.execute(
            "SELECT metadata_json FROM worlds WHERE world_id = ?", (world_id,)
        ).fetchone()
        floor_seq = _get_reset_floor_seq(dict(w_row)) if w_row is not None else 0

        premise_rules = [
            {
                "rule_id": r["rule_id"],
                "rule_key": r["rule_key"],
                "title": r["title"],
                "content": str(r["content"])[:120],
                "created_at_seq": int(r["seq_no"]) if r["seq_no"] is not None else None,
            }
            for r in conn.execute(
                """
                SELECT wr.rule_id, wr.rule_key, wr.title, wr.content, rv.seq_no
                FROM world_rules wr
                LEFT JOIN revisions rv ON rv.revision_id = wr.created_at_revision
                WHERE wr.world_id = ? AND wr.status = 'active' AND wr.rule_kind = 'outchat_premise'
                  AND COALESCE(rv.seq_no, 0) >= ?
                ORDER BY wr.priority_tier ASC, wr.created_at ASC
                """,
                (world_id, floor_seq),
            ).fetchall()
        ]
        premise_threads = [
            {
                "thread_id": t["thread_id"],
                "title": t["title"],
                "created_at_seq": int(t["seq_no"]) if t["seq_no"] is not None else None,
            }
            for t in conn.execute(
                """
                SELECT th.thread_id, th.title, rv.seq_no
                FROM active_threads th
                LEFT JOIN revisions rv ON rv.revision_id = th.created_at_revision
                WHERE th.world_id = ? AND th.status = 'active' AND th.thread_kind = 'outchat_premise'
                  AND COALESCE(rv.seq_no, 0) >= ?
                ORDER BY th.priority ASC, th.created_at ASC
                """,
                (world_id, floor_seq),
            ).fetchall()
        ]
        core_world_laws = [
            {
                "rule_id": r["rule_id"],
                "rule_key": r["rule_key"],
                "title": r["title"],
                "created_at_seq": int(r["seq_no"]) if r["seq_no"] is not None else None,
            }
            for r in conn.execute(
                """
                SELECT wr.rule_id, wr.rule_key, wr.title, rv.seq_no
                FROM world_rules wr
                LEFT JOIN revisions rv ON rv.revision_id = wr.created_at_revision
                WHERE wr.world_id = ? AND wr.status = 'active' AND wr.rule_kind = 'world_law'
                  AND COALESCE(rv.seq_no, 0) >= ?
                ORDER BY wr.priority_tier ASC, wr.created_at ASC
                """,
                (world_id, floor_seq),
            ).fetchall()
        ]
        t3_entities: list[dict[str, Any]] = []
        for er in conn.execute(
            """
            SELECT entity_id, name, state_json
            FROM entities
            WHERE world_id = ? AND status NOT IN ('pruned_by_rollback', 'deleted')
            """,
            (world_id,),
        ).fetchall():
            st = _loads(er["state_json"], {})
            if isinstance(st, dict) and (
                st.get("t3_implanted") is True or st.get("possession_mode") == "T3"
            ):
                t3_entities.append(
                    {
                        "entity_id": er["entity_id"],
                        "name": er["name"],
                        "cutoff_revision": st.get("t3_implanted_meta_cutoff_revision")
                        or st.get("implanted_meta_cutoff_revision"),
                    }
                )

        if not (premise_rules or premise_threads or core_world_laws or t3_entities):
            return []

        return [
            {
                "code": "BROAD_REALITY_PERMISSION_SENSITIVE_ITEMS",
                "message": (
                    "Broad 'sim_reality_edit_granted' permission granted while sensitive Out-chat "
                    "protections already exist in this world. If the user has not explicitly stated "
                    "whether this permission may override or must exempt these items, briefly list "
                    "them so the user makes the final decision and record any exemptions in 'limits'."
                ),
                "rulebook_ref": "luat_nen_goc.txt#L46-L58,L111-L128,L228-L265",
                "granted_permissions": flagged_perms,
                "existing_sensitive_items": {
                    "outchat_premise_rules": premise_rules,
                    "outchat_premise_threads": premise_threads,
                    "core_world_laws": core_world_laws,
                    "t3_implanted_entities": t3_entities,
                },
            }
        ]

    def _stamp_entity_t3_implant(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        entity_id: str,
        cutoff_revision_id: str,
        revision_id: str,
        now: str,
    ) -> bool:
        """Persist T3 implant marker and frozen meta cutoff revision onto the host entity."""
        row = conn.execute(
            "SELECT state_json FROM entities WHERE world_id = ? AND entity_id = ?",
            (world_id, entity_id),
        ).fetchone()
        if row is None:
            return False
        cur_state = _loads(row["state_json"], {})
        if not isinstance(cur_state, dict):
            cur_state = {}
        if (
            cur_state.get("t3_implanted") is True
            and cur_state.get("t3_implanted_meta_cutoff_revision") == cutoff_revision_id
        ):
            return False
        new_state = {
            **cur_state,
            "t3_implanted": True,
            "t3_implanted_meta_cutoff_revision": cutoff_revision_id,
        }
        conn.execute(
            """
            UPDATE entities
            SET state_json = ?,
                updated_at_revision = ?,
                updated_at = ?
            WHERE world_id = ? AND entity_id = ?
            """,
            (_dumps(new_state), revision_id, now, world_id, entity_id),
        )
        return True

    def _apply_t4_detach_memory_erasure(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        host_entity_id: str,
        linked_at_revision: str | None,
        detached_at_revision: str,
        now: str,
    ) -> list[str]:
        """Mark all host memories created strictly after linked_at_revision..detached_at_revision as erased_by_T4_detach.

        Excludes pre-existing setup memories created in the exact same `linked_at_revision`
        (e.g., creating a host with childhood backstory + entering T4 in one `batch_update`).
        """
        chain = self._get_ancestor_chain(conn, detached_at_revision)
        in_window: list[str] = []
        collecting = linked_at_revision is None
        for rev in chain:
            if rev["revision_id"] == linked_at_revision:
                collecting = True
                continue
            if collecting:
                in_window.append(rev["revision_id"])

        if not in_window:
            return []

        placeholders = ",".join("?" for _ in in_window)
        rows = conn.execute(
            f"""
            SELECT memory_id
            FROM memories_and_knowledge
            WHERE world_id = ?
              AND owner_entity_id = ?
              AND visibility_status = 'active'
              AND created_at_revision IN ({placeholders})
            """,
            (world_id, host_entity_id, *in_window),
        ).fetchall()
        erased_ids = [str(r["memory_id"]) for r in rows]
        for mem_id in erased_ids:
            conn.execute(
                """
                UPDATE memories_and_knowledge
                SET visibility_status = 'erased_by_T4_detach', updated_at = ?
                WHERE memory_id = ?
                """,
                (now, mem_id),
            )
            self._remove_memory_fts(conn, mem_id)
        return erased_ids

    def rollback_to_revision(
        self,
        *,
        conversation_id: str,
        target_revision_id: str,
        reason: str = "",
        paradox_grants: list[str | dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(target_revision_id, str) or not target_revision_id.strip():
            raise ValidationError("rollback_to_revision requires non-empty 'target_revision_id'.")
        if paradox_grants is not None and not isinstance(paradox_grants, list):
            raise ValidationError(
                f"paradox_grants must be a list, got {type(paradox_grants).__name__}."
            )
        with self._open_db(conversation_id, must_exist=True) as conn:
            with self._transaction(conn):
                world = self._get_world_row(conn, conversation_id)
                world_id = world["world_id"]
                previous_head = world["active_head_revision_id"]

                # Verify target revision belongs to this world
                target_row = conn.execute(
                    "SELECT * FROM revisions WHERE world_id = ? AND revision_id = ?",
                    (world_id, target_revision_id),
                ).fetchone()
                if target_row is None:
                    raise NotFoundError(
                        f"Target revision '{target_revision_id}' not found in world '{world_id}'.",
                        details={"target_revision_id": target_revision_id},
                    )

                target_chain = self._get_ancestor_chain(conn, target_revision_id)
                target_ancestor_ids = {r["revision_id"] for r in target_chain}

                # Find all currently active revisions that are NOT in target_ancestor_ids
                active_rows = conn.execute(
                    "SELECT revision_id FROM revisions WHERE world_id = ? AND status = 'active' ORDER BY seq_no ASC",
                    (world_id,),
                ).fetchall()
                pruned_revision_ids = [
                    str(r["revision_id"])
                    for r in active_rows
                    if r["revision_id"] not in target_ancestor_ids
                ]

                # Reconstruct exact state at target_revision_id BEFORE altering revision statuses
                target_state = self._reconstruct_state_at_revision(
                    conn, target_revision_id
                )

                now = _utc_now()

                # Update revision statuses
                for rev_id in pruned_revision_ids:
                    conn.execute(
                        "UPDATE revisions SET status = 'pruned_branch' WHERE revision_id = ?",
                        (rev_id,),
                    )
                for rev_id in target_ancestor_ids:
                    conn.execute(
                        "UPDATE revisions SET status = 'active' WHERE revision_id = ?",
                        (rev_id,),
                    )

                # Mint a fresh branch_id for future commits diverging from target_revision_id
                branch_count = conn.execute(
                    "SELECT COUNT(DISTINCT branch_id) AS cnt FROM revisions WHERE world_id = ?",
                    (world_id,),
                ).fetchone()["cnt"]
                new_branch_id = f"branch_{int(branch_count) + 1}_{uuid.uuid4().hex[:6]}"

                # Restore mutable world tables safely under PRAGMA foreign_keys=ON
                self._restore_world_state(
                    conn,
                    world_id=world_id,
                    target_revision_id=target_revision_id,
                    new_branch_id=new_branch_id,
                    target_state=target_state,
                    pruned_revision_ids=pruned_revision_ids,
                    now=now,
                )

                # Apply paradox grants ONLY to newly pruned memories (or explicitly referenced pruned memories)
                granted_map = self._apply_paradox_grants(
                    conn,
                    world_id=world_id,
                    pruned_revision_ids=pruned_revision_ids,
                    paradox_grants=paradox_grants or [],
                    now=now,
                )

                # Rebuild FTS5 tables strictly from active branch & active visibility rows
                self._rebuild_active_fts(conn, world_id)

                # Record immutable rollback audit entry (NEVER pruned or deleted)
                audit_id = self._append_audit_log(
                    conn,
                    world_id=world_id,
                    command_type="rollback",
                    revision_id=previous_head,
                    target_revision_id=target_revision_id,
                    payload={
                        "previous_head_revision_id": previous_head,
                        "target_revision_id": target_revision_id,
                        "new_branch_id": new_branch_id,
                        "pruned_revision_ids": pruned_revision_ids,
                        "paradox_grants": paradox_grants or [],
                        "paradox_granted_memories": granted_map,
                        "reason": reason,
                    },
                    result_summary=(
                        f"Rolled back active_head from '{previous_head}' to '{target_revision_id}'; "
                        f"pruned {len(pruned_revision_ids)} revision(s)."
                    ),
                    now=now,
                )

            return {
                "previous_head_revision_id": previous_head,
                "active_head_revision_id": target_revision_id,
                "active_branch_id": new_branch_id,
                "pruned_revision_ids": pruned_revision_ids,
                "paradox_granted_memories": granted_map,
                "audit_id": audit_id,
            }

    def _restore_world_state(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        target_revision_id: str,
        new_branch_id: str,
        target_state: dict[str, Any],
        pruned_revision_ids: list[str],
        now: str,
    ) -> None:
        # 1. Worlds header
        w_fields = target_state["world"]
        conn.execute(
            """
            UPDATE worlds
            SET name = ?, description = ?, ontology_schema_json = ?, metadata_json = ?,
                active_head_revision_id = ?, active_branch_id = ?, updated_at = ?
            WHERE world_id = ?
            """,
            (
                w_fields["name"],
                w_fields["description"],
                w_fields["ontology_schema_json"],
                w_fields["metadata_json"],
                target_revision_id,
                new_branch_id,
                now,
                world_id,
            ),
        )

        # 2. Clear dependent FK references to entities before restoring entities
        conn.execute(
            "UPDATE user_session_state SET host_entity_id = NULL WHERE world_id = ?",
            (world_id,),
        )
        conn.execute("DELETE FROM relationships WHERE world_id = ?", (world_id,))
        conn.execute("DELETE FROM permissions WHERE world_id = ?", (world_id,))
        conn.execute("DELETE FROM items_and_resources WHERE world_id = ?", (world_id,))
        conn.execute(
            "UPDATE world_rules SET supersedes_rule_id = NULL WHERE world_id = ?",
            (world_id,),
        )
        conn.execute("DELETE FROM world_rules WHERE world_id = ?", (world_id,))

        # 3. Restore entities (keep FK-referenced pruned-only entities as status='pruned_by_rollback')
        target_entities: dict[str, dict[str, Any]] = target_state["entities"]
        referenced_entities = {
            str(r["owner_entity_id"])
            for r in conn.execute(
                "SELECT DISTINCT owner_entity_id FROM memories_and_knowledge WHERE world_id = ?",
                (world_id,),
            ).fetchall()
        }
        existing_entity_ids = [
            str(r["entity_id"])
            for r in conn.execute(
                "SELECT entity_id FROM entities WHERE world_id = ?", (world_id,)
            ).fetchall()
        ]
        # Clear self-FK parent_identity_id before deleting/updating
        conn.execute(
            "UPDATE entities SET parent_identity_id = NULL WHERE world_id = ?",
            (world_id,),
        )
        for eid in existing_entity_ids:
            if eid not in target_entities:
                if eid in referenced_entities:
                    conn.execute(
                        "UPDATE entities SET status = 'pruned_by_rollback', updated_at = ? WHERE world_id = ? AND entity_id = ?",
                        (now, world_id, eid),
                    )
                else:
                    conn.execute(
                        "DELETE FROM entities WHERE world_id = ? AND entity_id = ?",
                        (world_id, eid),
                    )
        # Pass 1: upsert entity rows without parent_identity_id
        for eid, row in target_entities.items():
            conn.execute(
                """
                INSERT INTO entities (
                    entity_id, world_id, name, entity_kind, parent_identity_id,
                    status, location_ref, state_json,
                    created_at_revision, updated_at_revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(entity_id) DO UPDATE SET
                    name = excluded.name,
                    entity_kind = excluded.entity_kind,
                    parent_identity_id = NULL,
                    status = excluded.status,
                    location_ref = excluded.location_ref,
                    state_json = excluded.state_json,
                    created_at_revision = excluded.created_at_revision,
                    updated_at_revision = excluded.updated_at_revision,
                    created_at = excluded.created_at,
                    updated_at = excluded.updated_at
                """,
                (
                    row["entity_id"],
                    row["world_id"],
                    row["name"],
                    row["entity_kind"],
                    row["status"],
                    row["location_ref"],
                    row["state_json"],
                    row["created_at_revision"],
                    row["updated_at_revision"],
                    row["created_at"],
                    row["updated_at"],
                ),
            )
        # Pass 2: restore parent_identity_id
        for eid, row in target_entities.items():
            if row.get("parent_identity_id") is not None:
                conn.execute(
                    "UPDATE entities SET parent_identity_id = ? WHERE world_id = ? AND entity_id = ?",
                    (row["parent_identity_id"], world_id, eid),
                )

        # 4. Restore world_rules (2-pass for supersedes_rule_id self-FK)
        target_rules: dict[str, dict[str, Any]] = target_state["world_rules"]
        for row in target_rules.values():
            conn.execute(
                """
                INSERT INTO world_rules (
                    rule_id, world_id, rule_key, rule_version, priority_tier,
                    rule_kind, title, content, scope_json, status,
                    supersedes_rule_id, granted_by_permission_id,
                    created_at_revision, updated_at_revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?)
                """,
                (
                    row["rule_id"],
                    row["world_id"],
                    row["rule_key"],
                    row["rule_version"],
                    row["priority_tier"],
                    row["rule_kind"],
                    row["title"],
                    row["content"],
                    row["scope_json"],
                    row["status"],
                    row["granted_by_permission_id"],
                    row["created_at_revision"],
                    row["updated_at_revision"],
                    row["created_at"],
                    row["updated_at"],
                ),
            )
        for row in target_rules.values():
            if row.get("supersedes_rule_id") is not None:
                conn.execute(
                    "UPDATE world_rules SET supersedes_rule_id = ? WHERE world_id = ? AND rule_id = ?",
                    (row["supersedes_rule_id"], world_id, row["rule_id"]),
                )

        # 5. Restore permissions, items, relationships
        for row in target_state["permissions"].values():
            conn.execute(
                """
                INSERT INTO permissions (
                    permission_id, world_id, holder_entity_id, target_scope, domain_scope,
                    conditions, limits, effective_layer, status,
                    granted_at_revision, updated_at_revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["permission_id"],
                    row["world_id"],
                    row["holder_entity_id"],
                    row["target_scope"],
                    row["domain_scope"],
                    row["conditions"],
                    row["limits"],
                    row["effective_layer"],
                    row["status"],
                    row["granted_at_revision"],
                    row["updated_at_revision"],
                    row["created_at"],
                    row["updated_at"],
                ),
            )
        for row in target_state["items_and_resources"].values():
            conn.execute(
                """
                INSERT INTO items_and_resources (
                    item_id, world_id, name, item_kind, owner_or_holder,
                    location_ref, operational_state, quantity,
                    access_conditions, cost_or_depletion, properties_json,
                    created_at_revision, updated_at_revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["item_id"],
                    row["world_id"],
                    row["name"],
                    row["item_kind"],
                    row["owner_or_holder"],
                    row["location_ref"],
                    row["operational_state"],
                    row["quantity"],
                    row["access_conditions"],
                    row["cost_or_depletion"],
                    row["properties_json"],
                    row["created_at_revision"],
                    row["updated_at_revision"],
                    row["created_at"],
                    row["updated_at"],
                ),
            )
        for row in target_state["relationships"].values():
            conn.execute(
                """
                INSERT INTO relationships (
                    relationship_id, world_id, from_entity_id, to_entity_id,
                    relation_type, strength, details_json, status,
                    created_at_revision, updated_at_revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["relationship_id"],
                    row["world_id"],
                    row["from_entity_id"],
                    row["to_entity_id"],
                    row["relation_type"],
                    row["strength"],
                    row["details_json"],
                    row["status"],
                    row["created_at_revision"],
                    row["updated_at_revision"],
                    row["created_at"],
                    row["updated_at"],
                ),
            )

        # 6. Restore user_session_state
        sess = target_state["user_session_state"]
        conn.execute(
            """
            UPDATE user_session_state
            SET mode = ?, host_entity_id = ?, possession_mode = ?,
                linked_at_revision = ?, implanted_meta_cutoff_revision = ?,
                detached_at_revision = ?, session_meta_json = ?,
                updated_at_revision = ?, updated_at = ?
            WHERE world_id = ?
            """,
            (
                sess["mode"],
                sess["host_entity_id"],
                sess["possession_mode"],
                sess["linked_at_revision"],
                sess["implanted_meta_cutoff_revision"],
                sess["detached_at_revision"],
                sess["session_meta_json"],
                sess["updated_at_revision"],
                sess["updated_at"],
                world_id,
            ),
        )

        # 7. Restore active_threads (threads created in pruned revisions become status='pruned')
        target_threads: dict[str, dict[str, Any]] = target_state["active_threads"]
        existing_thread_ids = [
            str(r["thread_id"])
            for r in conn.execute(
                "SELECT thread_id FROM active_threads WHERE world_id = ?", (world_id,)
            ).fetchall()
        ]
        for tid in existing_thread_ids:
            if tid not in target_threads:
                conn.execute(
                    "UPDATE active_threads SET status = 'pruned', updated_at = ? WHERE world_id = ? AND thread_id = ?",
                    (now, world_id, tid),
                )
        for row in target_threads.values():
            conn.execute(
                """
                INSERT INTO active_threads (
                    thread_id, world_id, thread_kind, title, description,
                    related_entity_ids_json, priority, due_trigger, status,
                    created_at_revision, updated_at_revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(thread_id) DO UPDATE SET
                    thread_kind = excluded.thread_kind,
                    title = excluded.title,
                    description = excluded.description,
                    related_entity_ids_json = excluded.related_entity_ids_json,
                    priority = excluded.priority,
                    due_trigger = excluded.due_trigger,
                    status = excluded.status,
                    created_at_revision = excluded.created_at_revision,
                    updated_at_revision = excluded.updated_at_revision,
                    created_at = excluded.created_at,
                    updated_at = excluded.updated_at
                """,
                (
                    row["thread_id"],
                    row["world_id"],
                    row["thread_kind"],
                    row["title"],
                    row["description"],
                    row["related_entity_ids_json"],
                    row["priority"],
                    row["due_trigger"],
                    row["status"],
                    row["created_at_revision"],
                    row["updated_at_revision"],
                    row["created_at"],
                    row["updated_at"],
                ),
            )

        # 8. Restore memory visibilities (and edited content/epistemic fields) on active ancestor branch
        for mem_id, vis_info in target_state["memories_visibility"].items():
            if "content" in vis_info and "epistemic_status" in vis_info:
                conn.execute(
                    """
                    UPDATE memories_and_knowledge
                    SET visibility_status = ?, paradox_visible_to_json = ?,
                        record_type = ?, content = ?, epistemic_status = ?,
                        source_basis = ?, tags_json = ?, updated_at = ?
                    WHERE world_id = ? AND memory_id = ?
                    """,
                    (
                        vis_info["visibility_status"],
                        vis_info["paradox_visible_to_json"],
                        vis_info["record_type"],
                        vis_info["content"],
                        vis_info["epistemic_status"],
                        vis_info["source_basis"],
                        vis_info["tags_json"],
                        now,
                        world_id,
                        mem_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE memories_and_knowledge
                    SET visibility_status = ?, paradox_visible_to_json = ?, updated_at = ?
                    WHERE world_id = ? AND memory_id = ?
                    """,
                    (
                        vis_info["visibility_status"],
                        vis_info["paradox_visible_to_json"],
                        now,
                        world_id,
                        mem_id,
                    ),
                )

        if pruned_revision_ids:
            placeholders = ",".join("?" for _ in pruned_revision_ids)
            # Preserve 'erased_by_T4_detach' on pruned branches so rollback paradox_grants
            # never resurrect T4 missing-time memories that the host had already lost!
            conn.execute(
                f"""
                UPDATE memories_and_knowledge
                SET visibility_status = CASE
                        WHEN visibility_status = 'erased_by_T4_detach' THEN 'erased_by_T4_detach'
                        ELSE 'pruned_by_rollback'
                    END,
                    paradox_visible_to_json = '[]',
                    updated_at = ?
                WHERE world_id = ?
                  AND created_at_revision IN ({placeholders})
                """,
                (now, world_id, *pruned_revision_ids),
            )

        # Restore previously granted paradox visibility from target snapshot (supports chained rollbacks)
        target_paradox = target_state.get("paradox_memories_visibility")
        if isinstance(target_paradox, dict):
            pruned_existing = conn.execute(
                "SELECT memory_id FROM memories_and_knowledge WHERE world_id = ? AND visibility_status = 'pruned_by_rollback'",
                (world_id,),
            ).fetchall()
            for r in pruned_existing:
                mid = str(r["memory_id"])
                if mid in target_paradox:
                    conn.execute(
                        "UPDATE memories_and_knowledge SET paradox_visible_to_json = ?, updated_at = ? WHERE world_id = ? AND memory_id = ?",
                        (target_paradox[mid]["paradox_visible_to_json"], now, world_id, mid),
                    )
                else:
                    conn.execute(
                        "UPDATE memories_and_knowledge SET paradox_visible_to_json = '[]', updated_at = ? WHERE world_id = ? AND memory_id = ?",
                        (now, world_id, mid),
                    )

    def _apply_paradox_grants(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        pruned_revision_ids: list[str],
        paradox_grants: list[str | dict[str, Any]],
        now: str,
    ) -> dict[str, list[str]]:
        """Grant selective paradox read access to pruned memories for designated entities only."""
        if not paradox_grants:
            return {}

        session = self._get_session_row(conn, world_id)
        t3_cutoff_by_entity = self._get_t3_cutoff_map(conn, world_id, session)
        active_t1_host_id = (
            str(session["host_entity_id"])
            if session["mode"] == "possessing"
            and session["possession_mode"] == "T1"
            and session.get("host_entity_id")
            else None
        )

        granted_by_entity: dict[str, list[str]] = {}
        for idx, grant in enumerate(paradox_grants):
            grant_ctx = f"paradox_grants[{idx}]"
            if isinstance(grant, str):
                entity_id = grant.strip()
                if not entity_id:
                    raise ValidationError(
                        f"{grant_ctx} string entry must be a non-empty entity_id."
                    )
                scope = "own_memories"
                memory_ids_filter: list[str] | None = None
                rev_ids_filter: list[str] | None = None
            elif isinstance(grant, dict):
                _validate_dict_keys(grant, PARADOX_GRANT_KEYS, context=grant_ctx)
                entity_id = grant.get("entity_id")
                if not isinstance(entity_id, str) or not entity_id.strip():
                    raise ValidationError(
                        f"{grant_ctx} requires non-empty string 'entity_id'. "
                        f"Allowed keys: {sorted(PARADOX_GRANT_KEYS)}."
                    )
                scope = _opt_str(grant, "scope", "own_memories")
                if scope not in VALID_PARADOX_SCOPES:
                    raise ValidationError(
                        f"Invalid scope '{scope}' in {grant_ctx}. "
                        "Allowed scopes: ['own_memories', 'all_pruned'].",
                        details={
                            "scope": scope,
                            "allowed_scopes": ["own_memories", "all_pruned"],
                        },
                    )
                memory_ids_filter = grant.get("memory_ids")
                if memory_ids_filter is not None:
                    if not isinstance(memory_ids_filter, list) or not all(
                        isinstance(m, str) and m.strip() for m in memory_ids_filter
                    ):
                        raise ValidationError(
                            f"{grant_ctx}.memory_ids must be a list of non-empty memory_id strings."
                        )
                rev_ids_filter = grant.get("revision_ids")
                if rev_ids_filter is not None:
                    if not isinstance(rev_ids_filter, list) or not all(
                        isinstance(r, str) and r.strip() for r in rev_ids_filter
                    ):
                        raise ValidationError(
                            f"{grant_ctx}.revision_ids must be a list of non-empty revision_id strings."
                        )
            else:
                raise ValidationError(
                    f"{grant_ctx} must be an entity_id string or a JSON object with keys "
                    f"{sorted(PARADOX_GRANT_KEYS)}."
                )

            # Verify entity exists in active world
            ent = conn.execute(
                "SELECT entity_id, status FROM entities WHERE world_id = ? AND entity_id = ?",
                (world_id, entity_id),
            ).fetchone()
            if ent is None or ent["status"] in ("pruned_by_rollback", "deleted"):
                raise NotFoundError(
                    f"Paradox grant target entity '{entity_id}' does not exist in active world.",
                    details={"entity_id": entity_id},
                )

            target_revs = rev_ids_filter if rev_ids_filter is not None else pruned_revision_ids
            if memory_ids_filter is not None:
                if not memory_ids_filter:
                    continue
                ph = ",".join("?" for _ in memory_ids_filter)
                rows = conn.execute(
                    f"""
                    SELECT memory_id, paradox_visible_to_json
                    FROM memories_and_knowledge
                    WHERE world_id = ?
                      AND visibility_status = 'pruned_by_rollback'
                      AND memory_id IN ({ph})
                    """,
                    (world_id, *memory_ids_filter),
                ).fetchall()
            else:
                if not target_revs:
                    continue
                ph = ",".join("?" for _ in target_revs)
                if scope in ("all_pruned", "all_pruned_memories", "branch"):
                    rows = conn.execute(
                        f"""
                        SELECT m.memory_id, m.owner_entity_id, m.source_basis,
                               m.tags_json, m.paradox_visible_to_json,
                               r.seq_no AS revision_seq_no
                        FROM memories_and_knowledge m
                        JOIN revisions r ON r.revision_id = m.created_at_revision
                        WHERE m.world_id = ?
                          AND m.visibility_status = 'pruned_by_rollback'
                          AND m.created_at_revision IN ({ph})
                        """,
                        (world_id, *target_revs),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        f"""
                        SELECT m.memory_id, m.owner_entity_id, m.source_basis,
                               m.tags_json, m.paradox_visible_to_json,
                               r.seq_no AS revision_seq_no
                        FROM memories_and_knowledge m
                        JOIN revisions r ON r.revision_id = m.created_at_revision
                        WHERE m.world_id = ?
                          AND m.visibility_status = 'pruned_by_rollback'
                          AND m.owner_entity_id = ?
                          AND m.created_at_revision IN ({ph})
                        """,
                        (world_id, entity_id, *target_revs),
                    ).fetchall()

            granted_ids = granted_by_entity.setdefault(entity_id, [])
            for row in rows:
                # For bulk grants (own_memories/all_pruned), never auto-leak erased or T1/T3 meta memories
                if memory_ids_filter is None and (
                    _is_erased_memory(row["tags_json"])
                    or self._is_paradox_memory_hidden_for_viewer(
                        dict(row),
                        viewer_entity_id=entity_id,
                        t3_cutoff_by_entity=t3_cutoff_by_entity,
                        active_t1_host_id=active_t1_host_id,
                    )
                ):
                    continue
                mem_id = str(row["memory_id"])
                vis_list = _loads(row["paradox_visible_to_json"], [])
                if entity_id not in vis_list:
                    vis_list.append(entity_id)
                    conn.execute(
                        """
                        UPDATE memories_and_knowledge
                        SET paradox_visible_to_json = ?, updated_at = ?
                        WHERE memory_id = ?
                        """,
                        (_dumps(vis_list), now, mem_id),
                    )
                if mem_id not in granted_ids:
                    granted_ids.append(mem_id)
        return granted_by_entity

    @staticmethod
    def _is_paradox_memory_hidden_for_viewer(
        mem_row: dict[str, Any],
        *,
        viewer_entity_id: str,
        t3_cutoff_by_entity: dict[str, int],
        active_t1_host_id: str | None,
    ) -> bool:
        """Enforce T1 meta-lock and T3 post-cutoff meta freeze on paradox memories for a viewer (§7.3)."""
        m_tags = _loads(mem_row.get("tags_json"), [])
        src = mem_row.get("source_basis")
        if not _is_meta_memory(m_tags, src):
            return False
        m_seq = mem_row.get("revision_seq_no")
        viewer_t3_cut = t3_cutoff_by_entity.get(viewer_entity_id)
        if active_t1_host_id and viewer_entity_id == active_t1_host_id:
            is_own_t3_implant = (
                viewer_t3_cut is not None
                and str(mem_row.get("owner_entity_id") or "") == viewer_entity_id
                and _is_t3_implanted_memory(m_tags, src)
                and m_seq is not None
                and int(m_seq) <= viewer_t3_cut
            )
            if not is_own_t3_implant:
                return True
        if viewer_t3_cut is not None and m_seq is not None and int(m_seq) > viewer_t3_cut:
            return True
        return False

    def _get_t3_cutoff_map(
        self, conn: sqlite3.Connection, world_id: str, session: dict[str, Any]
    ) -> dict[str, int]:
        """Return `{entity_id: cutoff_seq_no}` for active and detached T3-implanted entities."""
        rev_by_entity: dict[str, str] = {}
        ent_rows = conn.execute(
            """
            SELECT entity_id, state_json
            FROM entities
            WHERE world_id = ? AND status NOT IN ('pruned_by_rollback', 'deleted')
            """,
            (world_id,),
        ).fetchall()
        for row in ent_rows:
            st = _loads(row["state_json"], {})
            if isinstance(st, dict) and (
                st.get("t3_implanted") is True or st.get("possession_mode") == "T3"
            ):
                cutoff_rev = st.get("t3_implanted_meta_cutoff_revision") or st.get(
                    "implanted_meta_cutoff_revision"
                )
                if isinstance(cutoff_rev, str) and cutoff_rev.strip():
                    rev_by_entity[str(row["entity_id"])] = cutoff_rev.strip()

        if (
            session["mode"] == "possessing"
            and session["possession_mode"] == "T3"
            and session["host_entity_id"]
            and session["implanted_meta_cutoff_revision"]
        ):
            rev_by_entity[str(session["host_entity_id"])] = str(
                session["implanted_meta_cutoff_revision"]
            )

        if not rev_by_entity:
            return {}

        unique_revs = sorted(set(rev_by_entity.values()))
        ph = ",".join("?" for _ in unique_revs)
        seq_rows = conn.execute(
            f"SELECT revision_id, seq_no FROM revisions WHERE world_id = ? AND revision_id IN ({ph})",
            (world_id, *unique_revs),
        ).fetchall()
        seq_by_rev = {str(r["revision_id"]): int(r["seq_no"]) for r in seq_rows}

        cutoff_map: dict[str, int] = {}
        for eid, rev_id in rev_by_entity.items():
            if rev_id in seq_by_rev:
                cutoff_map[eid] = seq_by_rev[rev_id]
        return cutoff_map

    @staticmethod
    def _is_t3_hidden_meta_memory(
        row: dict[str, Any],
        *,
        t3_cutoff_by_entity: dict[str, int] | None = None,
        t3_host_id: str | None = None,
        t3_cutoff_seq: int | None = None,
    ) -> bool:
        owner_id = str(row["owner_entity_id"])
        cutoff_seq: int | None = None
        if t3_cutoff_by_entity is not None:
            cutoff_seq = t3_cutoff_by_entity.get(owner_id)
        elif t3_host_id is not None and t3_cutoff_seq is not None and owner_id == t3_host_id:
            cutoff_seq = t3_cutoff_seq
        if cutoff_seq is None:
            return False
        tags = _loads(row["tags_json"], [])
        if not _is_meta_memory(tags, row.get("source_basis")):
            return False
        rev_seq = row.get("revision_seq_no")
        return rev_seq is not None and int(rev_seq) > cutoff_seq

    @staticmethod
    def _is_core_memory(mem: dict[str, Any]) -> bool:
        if mem.get("epistemic_status") == "refuted":
            return False
        tags = mem.get("tags") or []
        if isinstance(tags, list):
            for tag in tags:
                if str(tag).strip().lower() in CORE_MEMORY_TAGS:
                    return True
        src = str(mem.get("source_basis") or "").strip().lower()
        return bool(src and src.startswith(CORE_MEMORY_SOURCE_PREFIXES))

    @classmethod
    def _select_entity_memories_window(
        cls,
        memories: list[dict[str, Any]],
        limit: int | None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Select up to `limit` memories preserving foundational/core, newest, and confirmed records."""
        total = len(memories)
        if limit is None or total <= limit:
            return memories, 0
        if limit <= 0:
            return [], total
        if limit == 1:
            return [memories[-1]], total - 1

        selected: set[int] = set()

        # 1. Pin core/foundational memories (confirmed prioritized, earliest origin first)
        core_indices = [i for i, m in enumerate(memories) if cls._is_core_memory(m)]
        core_indices.sort(
            key=lambda i: (memories[i].get("epistemic_status") != "confirmed", i)
        )
        core_cap = max(1, limit // 2)
        for idx in core_indices[:core_cap]:
            selected.add(idx)

        remaining_slots = limit - len(selected)
        if remaining_slots > 0:
            pool = [i for i in range(total) if i not in selected]
            # 2. Guarantee recency window so immediate preceding turns are always visible
            recent_cap = min(len(pool), (remaining_slots + 1) // 2)
            for idx in pool[-recent_cap:]:
                selected.add(idx)

            # 3. Fill remaining slots prioritizing confirmed > inferred > unverified > unknown > refuted (newest first)
            slots_left = limit - len(selected)
            if slots_left > 0:
                pool2 = [i for i in pool if i not in selected]
                pool2.sort(
                    key=lambda i: (
                        EPISTEMIC_RETENTION_RANK.get(
                            str(memories[i].get("epistemic_status") or ""), 1
                        ),
                        i,
                    ),
                    reverse=True,
                )
                for idx in pool2[:slots_left]:
                    selected.add(idx)

        ordered = [memories[i] for i in sorted(selected)]
        return ordered, total - len(ordered)

    @staticmethod
    def _is_linear_time_ontology(ontology: Any) -> bool:
        """Return True only when the world ontology uses standard linear time."""
        if not isinstance(ontology, dict) or not ontology:
            return True
        ontology = _canonicalize_ontology_schema(ontology)
        if ontology.get("nonlinear") is True or ontology.get("non_linear") is True:
            return False
        tm = ontology.get("time_model")
        if tm is None:
            tm = ontology.get("time")
        if isinstance(tm, str) and not _is_standard_ontology_axis_value(
            "time", tm, _STANDARD_TIME_VALUES
        ):
            return False
        if isinstance(tm, (dict, list)) and tm:
            return False
        val_texts, true_flags = _collect_ontology_value_texts_and_true_flags(ontology)
        time_nl_kws = (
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
        )
        for kw in time_nl_kws:
            if any(_contains_unnegated_marker(t, kw) for t in val_texts) or any(
                kw in fk for fk in true_flags
            ):
                return False
        return True

    @staticmethod
    def _extract_world_time(obj: Any, *, allow_last_seen: bool = False) -> Any:
        if not isinstance(obj, dict):
            return None
        keys = (
            ("world_time", "in_world_time", "last_seen_world_time", "current_time")
            if allow_last_seen
            else ("world_time", "in_world_time", "current_time")
        )
        for key in keys:
            val = obj.get(key)
            if val is not None and val != "":
                return val
        return None

    @staticmethod
    def _format_num(val: float) -> int | float:
        return int(val) if float(val).is_integer() else round(float(val), 4)

    @classmethod
    def _compute_linear_time_delta(
        cls, prev_time: Any, cur_time: Any
    ) -> dict[str, Any] | None:
        """Compute strict positive delta only when both linear time markers are explicit and compatible."""
        if prev_time is None or cur_time is None:
            return None
        if isinstance(prev_time, bool) or isinstance(cur_time, bool):
            return None

        # 1. Structured numeric clock: {"value": <num>, "unit": "<str>"}
        if isinstance(prev_time, dict) and isinstance(cur_time, dict):
            p_val = prev_time.get("value")
            c_val = cur_time.get("value")
            p_unit = prev_time.get("unit")
            c_unit = cur_time.get("unit")
            if (
                isinstance(p_val, (int, float))
                and not isinstance(p_val, bool)
                and isinstance(c_val, (int, float))
                and not isinstance(c_val, bool)
                and isinstance(p_unit, str)
                and isinstance(c_unit, str)
                and p_unit.strip()
                and p_unit.strip().lower() == c_unit.strip().lower()
                and float(c_val) > float(p_val)
            ):
                return {
                    "value": cls._format_num(float(c_val) - float(p_val)),
                    "unit": c_unit.strip(),
                }
            # Single-key numeric clock shorthand: {"day": 1} -> {"day": 5}
            if len(prev_time) == 1 and len(cur_time) == 1:
                ((pk, pv),) = prev_time.items()
                ((ck, cv),) = cur_time.items()
                if (
                    isinstance(pk, str)
                    and isinstance(ck, str)
                    and pk.strip()
                    and pk.strip().lower() == ck.strip().lower()
                    and isinstance(pv, (int, float))
                    and not isinstance(pv, bool)
                    and isinstance(cv, (int, float))
                    and not isinstance(cv, bool)
                    and float(cv) > float(pv)
                ):
                    return {
                        "value": cls._format_num(float(cv) - float(pv)),
                        "unit": ck.strip(),
                    }
            return None

        # 2. Pure numeric ticks/units
        if isinstance(prev_time, (int, float)) and isinstance(cur_time, (int, float)):
            if float(cur_time) > float(prev_time):
                return {
                    "value": cls._format_num(float(cur_time) - float(prev_time)),
                    "unit": "units",
                }
            return None

        # 3. String markers: ISO date, ISO datetime, or prefixed numeric ("Ngày 1" -> "Ngày 4", "Day 2" -> "Day 5")
        if isinstance(prev_time, str) and isinstance(cur_time, str):
            p_str = prev_time.strip()
            c_str = cur_time.strip()
            if not p_str or not c_str or p_str == c_str:
                return None

            if _ISO_DATE_ONLY_RE.match(p_str) and _ISO_DATE_ONLY_RE.match(c_str):
                try:
                    d_prev = date.fromisoformat(p_str)
                    d_cur = date.fromisoformat(c_str)
                    diff_days = (d_cur - d_prev).days
                    if diff_days > 0:
                        return {"value": diff_days, "unit": "days"}
                    return None
                except ValueError:
                    return None

            if ("-" in p_str and "-" in c_str) and (
                "T" in p_str or ":" in p_str or "T" in c_str or ":" in c_str
            ):
                try:
                    dt_prev = datetime.fromisoformat(p_str.replace("Z", "+00:00"))
                    dt_cur = datetime.fromisoformat(c_str.replace("Z", "+00:00"))
                    if (dt_prev.tzinfo is None) != (dt_cur.tzinfo is None):
                        return None
                    total_sec = (dt_cur - dt_prev).total_seconds()
                    if total_sec <= 0:
                        return None
                    if total_sec >= 86400 and total_sec % 86400 == 0:
                        return {"value": int(total_sec // 86400), "unit": "days"}
                    if total_sec >= 3600:
                        return {
                            "value": cls._format_num(round(total_sec / 3600.0, 2)),
                            "unit": "hours",
                        }
                    if total_sec >= 60:
                        return {
                            "value": cls._format_num(round(total_sec / 60.0, 2)),
                            "unit": "minutes",
                        }
                    return {"value": cls._format_num(total_sec), "unit": "seconds"}
                except ValueError:
                    pass

            m_prev = _PREFIXED_NUM_TIME_RE.match(p_str) or _COMPOUND_PREFIXED_NUM_TIME_RE.match(p_str)
            m_cur = _PREFIXED_NUM_TIME_RE.match(c_str) or _COMPOUND_PREFIXED_NUM_TIME_RE.match(c_str)
            if m_prev and m_cur:
                p_label, p_num = m_prev.group(1).strip(), float(m_prev.group(2))
                c_label, c_num = m_cur.group(1).strip(), float(m_cur.group(2))
                if p_label.lower() == c_label.lower():
                    if c_num > p_num:
                        return {
                            "value": cls._format_num(c_num - p_num),
                            "unit": c_label,
                        }
                    if c_num == p_num:
                        mp_clk = _CLOCK_HHMM_RE.search(p_str[m_prev.end(2) :])
                        mc_clk = _CLOCK_HHMM_RE.search(c_str[m_cur.end(2) :])
                        if mp_clk and mc_clk:
                            ph_c, pm_c, ps_c = (
                                int(mp_clk.group(1)),
                                int(mp_clk.group(2)),
                                int(mp_clk.group(3) or 0),
                            )
                            ch_c, cm_c, cs_c = (
                                int(mc_clk.group(1)),
                                int(mc_clk.group(2)),
                                int(mc_clk.group(3) or 0),
                            )
                            if (
                                0 <= ph_c <= 23
                                and 0 <= pm_c <= 59
                                and 0 <= ps_c <= 59
                                and 0 <= ch_c <= 23
                                and 0 <= cm_c <= 59
                                and 0 <= cs_c <= 59
                            ):
                                diff_sec = (ch_c * 3600 + cm_c * 60 + cs_c) - (
                                    ph_c * 3600 + pm_c * 60 + ps_c
                                )
                                if diff_sec > 0:
                                    if diff_sec >= 3600:
                                        return {
                                            "value": cls._format_num(round(diff_sec / 3600.0, 2)),
                                            "unit": "hours",
                                        }
                                    if diff_sec >= 60:
                                        return {
                                            "value": cls._format_num(round(diff_sec / 60.0, 2)),
                                            "unit": "minutes",
                                        }
                                    return {"value": diff_sec, "unit": "seconds"}

        return None

    @staticmethod
    def _is_event_visible_to_entities(
        row_or_dict: dict[str, Any],
        selected_entity_set: set[str] | None,
    ) -> bool:
        """Determine whether an event is visible to `selected_entity_set` (§10 knowledge isolation).

        - When `selected_entity_set` is None (Observer / Out-chat full view): always visible.
        - `outchat_only`: hidden from filtered in-world scenes.
        - `public`: visible to all scenes.
        - `colocated` / `witnesses_only`: visible only if any selected entity is in actors ∪ witnesses.
        - `cause_source == 'outchat'` (without `outchat_only`/`witnesses_only`): kept so T1/T3
          `is_host_blind_spot` remains surfaced to the referee AI.
        - Legacy `.db` events lacking `_visibility_scope`: visible only if a selected entity is in
          `actor_entity_ids` (never leaked merely by matching `location_ref`).
        """
        if selected_entity_set is None:
            return True
        if "details_json" in row_or_dict:
            details = _loads(row_or_dict["details_json"], {})
        else:
            details = row_or_dict.get("details")
        if not isinstance(details, dict):
            details = {}
        vis_scope = details.get(INTERNAL_EVENT_VISIBILITY_KEY)
        if isinstance(vis_scope, str):
            vis_scope = vis_scope.strip().lower()
        else:
            vis_scope = None

        raw_w = details.get(INTERNAL_EVENT_WITNESSES_KEY)
        witnesses = {str(x) for x in raw_w if isinstance(x, str)} if isinstance(raw_w, list) else set()
        if "actor_entity_ids_json" in row_or_dict:
            raw_a = _loads(row_or_dict["actor_entity_ids_json"], [])
        else:
            raw_a = row_or_dict.get("actor_entity_ids")
        actors = {str(x) for x in raw_a if isinstance(x, str)} if isinstance(raw_a, list) else set()
        cause_source = str(row_or_dict.get("cause_source") or "")

        if vis_scope == "outchat_only":
            return False
        if vis_scope == "public":
            return True
        if cause_source == "outchat":
            if vis_scope in ("colocated", "witnesses_only"):
                return bool((actors | witnesses) & selected_entity_set)
            return True
        if vis_scope in ("colocated", "witnesses_only"):
            return bool((actors | witnesses) & selected_entity_set)
        # Legacy DB event without explicit visibility metadata: actor-only when scene-filtered
        return bool(actors & selected_entity_set)

    def _build_scene_continuity(
        self,
        conn: sqlite3.Connection,
        *,
        world: dict[str, Any],
        entities: list[dict[str, Any]],
        active_threads: list[dict[str, Any]],
        filter_by_selected: bool = False,
    ) -> dict[str, Any]:
        """Build concise, strictly neutral continuity data for active entities and locations."""
        world_id = world["world_id"]
        ontology = _loads(world["ontology_schema_json"], {})
        world_meta = _loads(world["metadata_json"], {})
        time_model_linear = self._is_linear_time_ontology(ontology)
        current_world_time = self._extract_world_time(world_meta)

        head_rev = world["active_head_revision_id"]
        head_seq = 0
        if head_rev:
            h_row = conn.execute(
                "SELECT seq_no FROM revisions WHERE world_id = ? AND revision_id = ?",
                (world_id, head_rev),
            ).fetchone()
            if h_row is not None:
                head_seq = int(h_row["seq_no"])

        selected_ids = [e["entity_id"] for e in entities]
        selected_set = set(selected_ids)
        active_locations = sorted(
            {e["location_ref"] for e in entities if e.get("location_ref")}
        )
        location_norm_to_display: dict[str, list[str]] = {}
        for loc_d in active_locations:
            ln = _norm_loc(loc_d)
            if ln:
                location_norm_to_display.setdefault(ln, []).append(loc_d)
        location_norm_set = set(location_norm_to_display.keys())

        # Latest active-branch event per selected entity & per active location
        floor_seq = _get_reset_floor_seq(world)
        last_evt_by_entity: dict[str, dict[str, Any]] = {}
        last_evt_by_loc: dict[str, dict[str, Any]] = {}
        if selected_set or location_norm_set:
            ev_rows = conn.execute(
                """
                SELECT e.summary, e.details_json, e.actor_entity_ids_json, e.location_ref,
                       e.cause_source, r.seq_no AS revision_seq_no
                FROM sim_events e
                JOIN revisions r ON r.revision_id = e.revision_id
                WHERE e.world_id = ? AND r.status = 'active' AND r.seq_no >= ?
                ORDER BY r.seq_no DESC, e.created_at DESC
                """,
                (world_id, floor_seq),
            ).fetchall()
            vis_filter_set = selected_set if filter_by_selected else None
            for row in ev_rows:
                if len(last_evt_by_entity) == len(selected_set) and len(
                    last_evt_by_loc
                ) == len(active_locations):
                    break
                rd_ev = dict(row)
                if vis_filter_set is not None and not self._is_event_visible_to_entities(
                    rd_ev, vis_filter_set
                ):
                    continue
                seq = int(rd_ev["revision_seq_no"])
                details = _loads(rd_ev["details_json"], {})
                ev_wt = self._extract_world_time(details)
                summary = str(rd_ev["summary"] or "").strip()
                if len(summary) > 120:
                    summary = summary[:117] + "..."
                info = {"seq_no": seq, "summary": summary, "world_time": ev_wt}

                actors = _loads(rd_ev["actor_entity_ids_json"], [])
                if isinstance(actors, list):
                    for aid in actors:
                        aid_s = str(aid)
                        if aid_s in selected_set and aid_s not in last_evt_by_entity:
                            last_evt_by_entity[aid_s] = info

                loc_norm = _norm_loc(rd_ev["location_ref"])
                if loc_norm in location_norm_set:
                    for disp_loc in location_norm_to_display[loc_norm]:
                        if disp_loc not in last_evt_by_loc:
                            last_evt_by_loc[disp_loc] = info

        # Active revision seq_no for entities.updated_at_revision
        ent_updated_seq: dict[str, int] = {}
        upd_revs = sorted(
            {
                str(e["updated_at_revision"])
                for e in entities
                if e.get("updated_at_revision")
            }
        )
        if upd_revs:
            ph = ",".join("?" for _ in upd_revs)
            rev_rows = conn.execute(
                f"""
                SELECT revision_id, seq_no
                FROM revisions
                WHERE world_id = ? AND status = 'active' AND revision_id IN ({ph})
                """,
                (world_id, *upd_revs),
            ).fetchall()
            seq_by_rev = {str(r["revision_id"]): int(r["seq_no"]) for r in rev_rows}
            for e in entities:
                rev_id = str(e.get("updated_at_revision") or "")
                if rev_id in seq_by_rev:
                    ent_updated_seq[e["entity_id"]] = seq_by_rev[rev_id]

        # Active threads linked to each selected entity
        threads_by_entity: dict[str, list[str]] = {}
        for th in active_threads:
            rel_ids = th.get("related_entity_ids") or []
            if isinstance(rel_ids, list):
                for eid in rel_ids:
                    eid_s = str(eid)
                    if eid_s in selected_set:
                        threads_by_entity.setdefault(eid_s, []).append(th["thread_id"])

        # Fallback baseline world_time from the root/post-reset snapshot (for Out-chat time skips before any events)
        root_world_time: Any = None
        if time_model_linear and current_world_time is not None:
            root_snap_row = conn.execute(
                """
                SELECT snapshot_json FROM revisions
                WHERE world_id = ? AND status = 'active' AND seq_no >= ? AND snapshot_json IS NOT NULL
                ORDER BY seq_no ASC LIMIT 1
                """,
                (world_id, floor_seq),
            ).fetchone()
            if root_snap_row is not None:
                snap_obj = _loads(root_snap_row["snapshot_json"], {})
                snap_w = snap_obj.get("world") if isinstance(snap_obj, dict) else None
                if isinstance(snap_w, dict):
                    snap_meta = _loads(snap_w.get("metadata_json"), {})
                    root_world_time = self._extract_world_time(snap_meta)

        entities_out: dict[str, dict[str, Any]] = {}
        for e in entities:
            eid = e["entity_id"]
            ev_info = last_evt_by_entity.get(eid)
            upd_seq = ent_updated_seq.get(eid)
            if ev_info is not None and upd_seq is not None:
                last_seq = max(ev_info["seq_no"], upd_seq)
            elif ev_info is not None:
                last_seq = ev_info["seq_no"]
            else:
                last_seq = upd_seq

            revs_elapsed = (
                max(0, head_seq - last_seq) if last_seq is not None and head_seq > 0 else 0
            )
            last_wt = (
                ev_info["world_time"]
                if ev_info is not None and ev_info.get("world_time") is not None
                else self._extract_world_time(e.get("state"), allow_last_seen=True)
            )
            if last_wt is None and ev_info is None and root_world_time is not None:
                last_wt = root_world_time
            elapsed_wt = (
                self._compute_linear_time_delta(last_wt, current_world_time)
                if time_model_linear
                else None
            )
            rel_threads = threads_by_entity.get(eid, [])

            # Keep payload compact: emit only when there is a genuine gap, time delta, or active thread
            if revs_elapsed < 2 and elapsed_wt is None and not rel_threads:
                continue

            entry: dict[str, Any] = {
                "last_seen_seq": last_seq,
                "revisions_elapsed": revs_elapsed,
            }
            if last_wt is not None:
                entry["last_seen_world_time"] = last_wt
            if elapsed_wt is not None:
                entry["elapsed_world_time"] = elapsed_wt
            if ev_info is not None and ev_info.get("summary"):
                entry["last_event_summary"] = ev_info["summary"]
            if rel_threads:
                entry["related_thread_ids"] = rel_threads
            entities_out[eid] = entry

        locations_out: dict[str, dict[str, Any]] = {}
        for loc in active_locations:
            ev_info = last_evt_by_loc.get(loc)
            if ev_info is None:
                continue
            last_seq = ev_info["seq_no"]
            revs_elapsed = max(0, head_seq - last_seq) if head_seq > 0 else 0
            last_wt = ev_info.get("world_time")
            elapsed_wt = (
                self._compute_linear_time_delta(last_wt, current_world_time)
                if time_model_linear
                else None
            )
            if revs_elapsed < 2 and elapsed_wt is None:
                continue
            loc_entry: dict[str, Any] = {
                "last_seen_seq": last_seq,
                "revisions_elapsed": revs_elapsed,
            }
            if last_wt is not None:
                loc_entry["last_seen_world_time"] = last_wt
            if elapsed_wt is not None:
                loc_entry["elapsed_world_time"] = elapsed_wt
            if ev_info.get("summary"):
                loc_entry["last_event_summary"] = ev_info["summary"]
            locations_out[loc] = loc_entry

        continuity: dict[str, Any] = {
            "head_seq_no": head_seq,
            "time_model_linear": time_model_linear,
            "entities": entities_out,
            "locations": locations_out,
        }
        if current_world_time is not None:
            continuity["current_world_time"] = current_world_time
        # Also detect whether the most recent active revision itself jumped world_time forward
        # (so TIME_JUMP_DUE_THREADS fires even when the actor already logged an event at the new time!).
        if time_model_linear and current_world_time is not None and head_seq > floor_seq:
            prev_ev_row = conn.execute(
                """
                SELECT e.details_json
                FROM sim_events e
                JOIN revisions r ON r.revision_id = e.revision_id
                WHERE e.world_id = ? AND r.status = 'active' AND r.seq_no >= ? AND r.seq_no < ?
                ORDER BY r.seq_no DESC, e.created_at DESC
                LIMIT 1
                """,
                (world_id, floor_seq, head_seq),
            ).fetchone()
            prev_turn_wt = (
                self._extract_world_time(_loads(prev_ev_row["details_json"], {}))
                if prev_ev_row is not None
                else root_world_time
            )
            if prev_turn_wt is not None:
                recent_jump = self._compute_linear_time_delta(prev_turn_wt, current_world_time)
                if recent_jump is not None:
                    continuity["recent_world_time_jump"] = {
                        "from": prev_turn_wt,
                        "to": current_world_time,
                        "elapsed": recent_jump,
                    }
        return continuity

    def load_turn_context(
        self,
        *,
        conversation_id: str,
        active_entity_ids: list[str] | None = None,
        recent_events_limit: int = 20,
        include_inactive_rules: bool = False,
        memories_per_entity_limit: int | None = DEFAULT_MEMORIES_PER_ENTITY_LIMIT,
    ) -> dict[str, Any]:
        if active_entity_ids is not None:
            if not isinstance(active_entity_ids, list) or not all(
                isinstance(e, str) for e in active_entity_ids
            ):
                raise ValidationError(
                    "active_entity_ids must be a list of entity_id strings."
                )
        if memories_per_entity_limit is not None:
            if isinstance(memories_per_entity_limit, bool) or not isinstance(
                memories_per_entity_limit, int
            ):
                raise ValidationError(
                    "memories_per_entity_limit must be an integer >= 0."
                )
            if memories_per_entity_limit < 0:
                raise ValidationError(
                    "memories_per_entity_limit must be >= 0."
                )
        with self._open_db(conversation_id, must_exist=True) as conn:
            world = self._get_world_row(conn, conversation_id)
            world_id = world["world_id"]
            session = self._get_session_row(conn, world_id)

            # Determine active entities strictly from non-pruned, non-deleted entities
            if active_entity_ids is not None:
                if active_entity_ids:
                    ph = ",".join("?" for _ in active_entity_ids)
                    ent_rows = conn.execute(
                        f"""
                        SELECT * FROM entities
                        WHERE world_id = ?
                          AND status NOT IN ('pruned_by_rollback', 'deleted')
                          AND entity_id IN ({ph})
                        ORDER BY entity_id
                        """,
                        (world_id, *active_entity_ids),
                    ).fetchall()
                else:
                    ent_rows = []
            else:
                ent_rows = conn.execute(
                    """
                    SELECT * FROM entities
                    WHERE world_id = ? AND status NOT IN ('pruned_by_rollback', 'deleted')
                    ORDER BY entity_id
                    """,
                    (world_id,),
                ).fetchall()

            entities = [self._format_entity(dict(r)) for r in ent_rows]
            selected_entity_ids = [e["entity_id"] for e in entities]

            # Compact presence list of other active entities sharing the same location_ref
            # (prevents room-blindness when active_entity_ids is filtered, without leaking their memories)
            colocated_entities: list[dict[str, Any]] = []
            if active_entity_ids is not None and entities:
                active_locs_norm = {_norm_loc(e["location_ref"]) for e in entities if _norm_loc(e.get("location_ref"))}
                if active_locs_norm:
                    selected_set = set(selected_entity_ids)
                    co_rows = conn.execute(
                        """
                        SELECT entity_id, name, entity_kind, status, location_ref
                        FROM entities
                        WHERE world_id = ?
                          AND status NOT IN ('pruned_by_rollback', 'deleted')
                        ORDER BY location_ref, entity_id
                        """,
                        (world_id,),
                    ).fetchall()
                    for cr in co_rows:
                        if str(cr["entity_id"]) not in selected_set and _norm_loc(cr["location_ref"]) in active_locs_norm:
                            colocated_entities.append(
                                {
                                    "entity_id": cr["entity_id"],
                                    "name": cr["name"],
                                    "entity_kind": cr["entity_kind"],
                                    "status": cr["status"],
                                    "location_ref": cr["location_ref"],
                                }
                            )

            # Cutoff seq_no map for active AND detached T3 hosts
            t3_cutoff_by_entity = self._get_t3_cutoff_map(conn, world_id, session)
            active_t1_host_id = (
                str(session["host_entity_id"])
                if session["mode"] == "possessing"
                and session["possession_mode"] == "T1"
                and session.get("host_entity_id")
                else None
            )

            # Strict per-owner memory loading on active branch ONLY
            memories_by_entity: dict[str, list[dict[str, Any]]] = {}
            memories_truncated_counts: dict[str, int] = {}
            paradox_memories_by_entity: dict[str, list[dict[str, Any]]] = {}
            t4_erased_counts: dict[str, int] = {}

            # Fetch all pruned_by_rollback memories once to check paradox_visible_to_json accurately
            floor_seq = _get_reset_floor_seq(world)
            pruned_mem_rows = conn.execute(
                """
                SELECT m.*, r.seq_no AS revision_seq_no
                FROM memories_and_knowledge m
                JOIN revisions r ON r.revision_id = m.created_at_revision
                WHERE m.world_id = ? AND m.visibility_status = 'pruned_by_rollback'
                  AND r.seq_no >= ?
                ORDER BY m.created_at ASC
                """,
                (world_id, floor_seq),
            ).fetchall()

            for eid in selected_entity_ids:
                # 1. Active memories strictly belonging to owner_entity_id == eid on active revisions
                m_rows = conn.execute(
                    """
                    SELECT m.*, r.seq_no AS revision_seq_no
                    FROM memories_and_knowledge m
                    JOIN revisions r ON r.revision_id = m.created_at_revision
                    WHERE m.world_id = ?
                      AND m.owner_entity_id = ?
                      AND m.visibility_status = 'active'
                      AND r.status = 'active'
                      AND r.seq_no >= ?
                    ORDER BY r.seq_no ASC, m.created_at ASC
                    """,
                    (world_id, eid, floor_seq),
                ).fetchall()

                filtered_mems: list[dict[str, Any]] = []
                for mr in m_rows:
                    md = dict(mr)
                    m_tags = _loads(md["tags_json"], [])
                    if _is_erased_memory(m_tags):
                        continue
                    # Enforce T1 meta lock during active T1 possession, while preserving
                    # pre-cutoff t3_implanted memories that already belong to a former T3 host's mind.
                    if active_t1_host_id and eid == active_t1_host_id:
                        if _is_meta_memory(m_tags, md.get("source_basis")):
                            owner_t3_cut = t3_cutoff_by_entity.get(eid)
                            m_seq = md.get("revision_seq_no")
                            is_own_t3_implant = (
                                owner_t3_cut is not None
                                and _is_t3_implanted_memory(m_tags, md.get("source_basis"))
                                and m_seq is not None
                                and int(m_seq) <= owner_t3_cut
                            )
                            if not is_own_t3_implant:
                                continue
                    # Enforce T3 meta-memory freeze beyond implanted_meta_cutoff_revision
                    if self._is_t3_hidden_meta_memory(
                        md, t3_cutoff_by_entity=t3_cutoff_by_entity
                    ):
                        continue
                    filtered_mems.append(self._format_memory(md))
                windowed_mems, omitted_count = self._select_entity_memories_window(
                    filtered_mems, memories_per_entity_limit
                )
                memories_by_entity[eid] = windowed_mems
                if omitted_count > 0:
                    memories_truncated_counts[eid] = omitted_count

                # 2. Paradox memories ONLY if eid is explicitly present in paradox_visible_to_json
                #    and not blocked by T1 meta lock or T3 post-cutoff meta freeze (§7.3)
                p_list: list[dict[str, Any]] = []
                for pm in pruned_mem_rows:
                    if _is_erased_memory(pm["tags_json"]):
                        continue
                    vis_to = _loads(pm["paradox_visible_to_json"], [])
                    if eid in vis_to:
                        pm_d = dict(pm)
                        if self._is_paradox_memory_hidden_for_viewer(
                            pm_d,
                            viewer_entity_id=eid,
                            t3_cutoff_by_entity=t3_cutoff_by_entity,
                            active_t1_host_id=active_t1_host_id,
                        ):
                            continue
                        formatted_pm = self._format_memory(pm_d)
                        formatted_pm["is_paradox_memory"] = True
                        p_list.append(formatted_pm)
                paradox_memories_by_entity[eid] = p_list

                # 3. Check if entity has erased_by_T4_detach memories on ACTIVE branch (for rule alerts only)
                cnt = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM memories_and_knowledge m
                    JOIN revisions r ON r.revision_id = m.created_at_revision
                    WHERE m.world_id = ? AND m.owner_entity_id = ?
                      AND m.visibility_status = 'erased_by_T4_detach'
                      AND r.status = 'active'
                      AND r.seq_no >= ?
                    """,
                    (world_id, eid, floor_seq),
                ).fetchone()["cnt"]
                if int(cnt) > 0:
                    t4_erased_counts[eid] = int(cnt)

            # Items relevant to selected entities or their locations (excluding soft-deleted items)
            if active_entity_ids is not None:
                if selected_entity_ids:
                    locations_norm = {
                        _norm_loc(e["location_ref"]) for e in entities if _norm_loc(e.get("location_ref"))
                    }
                    selected_ent_set = set(selected_entity_ids)
                    all_item_rows = conn.execute(
                        """
                        SELECT * FROM items_and_resources
                        WHERE world_id = ?
                          AND operational_state != 'deleted'
                        ORDER BY item_id
                        """,
                        (world_id,),
                    ).fetchall()
                    item_rows = [
                        r
                        for r in all_item_rows
                        if (r["owner_or_holder"] in selected_ent_set)
                        or (locations_norm and _norm_loc(r["location_ref"]) in locations_norm)
                    ]
                else:
                    item_rows = []
            else:
                item_rows = conn.execute(
                    "SELECT * FROM items_and_resources WHERE world_id = ? AND operational_state != 'deleted' ORDER BY item_id",
                    (world_id,),
                ).fetchall()
            items = [self._format_item(dict(r)) for r in item_rows]

            # Relationships involving selected entities
            if active_entity_ids is not None:
                if selected_entity_ids:
                    ph = ",".join("?" for _ in selected_entity_ids)
                    rel_rows = conn.execute(
                        f"""
                        SELECT * FROM relationships
                        WHERE world_id = ? AND status = 'active'
                          AND (from_entity_id IN ({ph}) OR to_entity_id IN ({ph}))
                        ORDER BY relationship_id
                        """,
                        (world_id, *selected_entity_ids, *selected_entity_ids),
                    ).fetchall()
                else:
                    rel_rows = []
            else:
                rel_rows = conn.execute(
                    "SELECT * FROM relationships WHERE world_id = ? AND status = 'active' ORDER BY relationship_id",
                    (world_id,),
                ).fetchall()
            relationships = [self._format_relationship(dict(r)) for r in rel_rows]

            # Active permissions for selected entities (excluding deleted holders) + observer permissions
            if active_entity_ids is not None:
                if selected_entity_ids:
                    ph = ",".join("?" for _ in selected_entity_ids)
                    perm_rows = conn.execute(
                        f"""
                        SELECT p.* FROM permissions p
                        JOIN entities e ON e.entity_id = p.holder_entity_id AND e.world_id = p.world_id
                        WHERE p.world_id = ? AND p.status = 'active'
                          AND e.status NOT IN ('pruned_by_rollback', 'deleted')
                          AND p.holder_entity_id IN ({ph})
                        ORDER BY p.permission_id
                        """,
                        (world_id, *selected_entity_ids),
                    ).fetchall()
                else:
                    perm_rows = []
            else:
                perm_rows = conn.execute(
                    """
                    SELECT p.* FROM permissions p
                    JOIN entities e ON e.entity_id = p.holder_entity_id AND e.world_id = p.world_id
                    WHERE p.world_id = ? AND p.status = 'active'
                      AND e.status NOT IN ('pruned_by_rollback', 'deleted')
                    ORDER BY p.permission_id
                    """,
                    (world_id,),
                ).fetchall()
            sess_meta = _loads(session["session_meta_json"], {})
            raw_unlock_ids = (
                sess_meta.get("_unlock_capable_permission_ids")
                if isinstance(sess_meta, dict)
                else None
            )
            unlock_perm_set = (
                {str(x) for x in raw_unlock_ids if isinstance(x, str)}
                if isinstance(raw_unlock_ids, list)
                else set()
            )
            permissions = []
            for r in perm_rows:
                pd = dict(r)
                pd["can_unlock_outchat_locks"] = pd["permission_id"] in unlock_perm_set
                permissions.append(pd)
            if isinstance(sess_meta, dict):
                obs_perms = sess_meta.get("observer_permissions")
                if isinstance(obs_perms, list):
                    for op in obs_perms:
                        if isinstance(op, dict) and op.get("status", "active") == "active":
                            op_d = dict(op)
                            op_d["can_unlock_outchat_locks"] = (
                                str(op_d.get("permission_id") or "") in unlock_perm_set
                            )
                            permissions.append(op_d)

            # World rules ordered strictly per §5 (priority_tier ASC, rule_version DESC, newest first)
            if include_inactive_rules:
                rule_rows = conn.execute(
                    "SELECT * FROM world_rules WHERE world_id = ? ORDER BY priority_tier ASC, rule_version DESC, updated_at DESC",
                    (world_id,),
                ).fetchall()
            else:
                rule_rows = conn.execute(
                    "SELECT * FROM world_rules WHERE world_id = ? AND status = 'active' ORDER BY priority_tier ASC, rule_version DESC, updated_at DESC",
                    (world_id,),
                ).fetchall()
            rules = [self._format_rule(dict(r)) for r in rule_rows]

            # Active threads (always preserve outchat_premise & global threads; filter entity-specific
            # normal threads when active_entity_ids is specified to prevent off-scene plot leakage)
            thread_rows = conn.execute(
                """
                SELECT * FROM active_threads
                WHERE world_id = ? AND status = 'active'
                ORDER BY priority ASC, created_at ASC
                """,
                (world_id,),
            ).fetchall()
            all_active_threads = [self._format_thread(dict(r)) for r in thread_rows]
            if active_entity_ids is not None:
                sel_thr_set = set(selected_entity_ids)
                active_threads = [
                    th
                    for th in all_active_threads
                    if th.get("thread_kind") == "outchat_premise"
                    or not th.get("related_entity_ids")
                    or bool(set(th.get("related_entity_ids") or []) & sel_thr_set)
                ]
            else:
                active_threads = all_active_threads

            # Recent active-branch events ONLY (post-reset; visibility-filtered when active_entity_ids
            # is specified; flag Out-chat blind spots during T3/T1)
            ev_limit = max(0, int(recent_events_limit))
            if active_entity_ids is not None:
                ev_filter_set: set[str] | None = set(selected_entity_ids)
                raw_event_rows = conn.execute(
                    """
                    SELECT e.*, r.seq_no AS revision_seq_no
                    FROM sim_events e
                    JOIN revisions r ON r.revision_id = e.revision_id
                    WHERE e.world_id = ? AND r.status = 'active' AND r.seq_no >= ?
                    ORDER BY r.seq_no DESC, e.created_at DESC
                    """,
                    (world_id, floor_seq),
                ).fetchall()
                event_rows = []
                if ev_limit > 0:
                    for er in raw_event_rows:
                        if self._is_event_visible_to_entities(dict(er), ev_filter_set):
                            event_rows.append(er)
                            if len(event_rows) >= ev_limit:
                                break
            else:
                event_rows = conn.execute(
                    """
                    SELECT e.*, r.seq_no AS revision_seq_no
                    FROM sim_events e
                    JOIN revisions r ON r.revision_id = e.revision_id
                    WHERE e.world_id = ? AND r.status = 'active' AND r.seq_no >= ?
                    ORDER BY r.seq_no DESC, e.created_at DESC
                    LIMIT ?
                    """,
                    (world_id, floor_seq, ev_limit),
                ).fetchall()
            active_host_cutoff = (
                t3_cutoff_by_entity.get(str(session.get("host_entity_id") or ""))
                if session["mode"] == "possessing" and session["possession_mode"] == "T3"
                else None
            )
            recent_events: list[dict[str, Any]] = []
            scene_t3_cutoffs = {
                eid: t3_cutoff_by_entity[eid]
                for eid in selected_entity_ids
                if eid in t3_cutoff_by_entity
            }
            for r in reversed(event_rows):
                rd = dict(r)
                ev_obj = self._format_event(rd)
                if ev_obj.get("cause_source") == "outchat":
                    ev_seq = rd.get("revision_seq_no")
                    blind_t3_eids = (
                        sorted(eid for eid, c_seq in scene_t3_cutoffs.items() if int(ev_seq) > c_seq)
                        if ev_seq is not None
                        else []
                    )
                    if (
                        (
                            active_host_cutoff is not None
                            and ev_seq is not None
                            and int(ev_seq) > active_host_cutoff
                        )
                        or bool(blind_t3_eids)
                        or active_t1_host_id is not None
                    ):
                        ev_obj["is_host_blind_spot"] = True
                        if blind_t3_eids:
                            ev_obj["blind_spot_for_entity_ids"] = blind_t3_eids
                recent_events.append(ev_obj)

            # Build compact, strictly neutral scene continuity hints (respecting event visibility!)
            scene_continuity = self._build_scene_continuity(
                conn,
                world=world,
                entities=entities,
                active_threads=active_threads,
                filter_by_selected=(active_entity_ids is not None),
            )

            # Resolve revision seq_no map for chronological §5 comparison (permissions vs premises)
            chronology_rev_ids: set[str] = set()
            for r in rules:
                if r.get("status") == "active" and r.get("rule_kind") == "outchat_premise":
                    if r.get("created_at_revision"):
                        chronology_rev_ids.add(str(r["created_at_revision"]))
            for th in active_threads:
                if th.get("status") == "active" and th.get("thread_kind") == "outchat_premise":
                    if th.get("created_at_revision"):
                        chronology_rev_ids.add(str(th["created_at_revision"]))
            for p in permissions:
                if p.get("effective_layer") == "sim_reality_edit_granted":
                    if p.get("granted_at_revision"):
                        chronology_rev_ids.add(str(p["granted_at_revision"]))
            rev_seq_map: dict[str, int] = {}
            if chronology_rev_ids:
                c_revs = sorted(chronology_rev_ids)
                c_ph = ",".join("?" for _ in c_revs)
                for rr in conn.execute(
                    f"SELECT revision_id, seq_no FROM revisions WHERE world_id = ? AND revision_id IN ({c_ph})",
                    (world_id, *c_revs),
                ).fetchall():
                    rev_seq_map[str(rr["revision_id"])] = int(rr["seq_no"])

            # Build automatic active_rule_alerts
            active_rule_alerts = self._build_active_rule_alerts(
                world=world,
                session=session,
                entities=entities,
                rules=rules,
                active_threads=active_threads,
                permissions=permissions,
                paradox_memories_by_entity=paradox_memories_by_entity,
                t4_erased_counts=t4_erased_counts,
                memories_truncated_counts=memories_truncated_counts,
                memories_per_entity_limit=memories_per_entity_limit,
                rev_seq_map=rev_seq_map,
                scene_continuity=scene_continuity,
            )

            t2_observer_memories: list[dict[str, Any]] = []
            if (
                session["mode"] == "possessing"
                and session["possession_mode"] == "T2"
                and isinstance(sess_meta, dict)
                and isinstance(sess_meta.get("t2_observer_memories"), list)
            ):
                t2_observer_memories = list(sess_meta["t2_observer_memories"])

            world_formatted = self._format_world(world)
            formatted_session = self._format_session(session)
            # Enforce §7.3 T1/T3 meta isolation: never leak previous T2 cross-host memories
            # inside user_session_state.session_meta while actively possessing under T1 or T3.
            if (
                session["mode"] == "possessing"
                and session["possession_mode"] in ("T1", "T3")
                and isinstance(formatted_session.get("session_meta"), dict)
            ):
                smeta_filtered = dict(formatted_session["session_meta"])
                smeta_filtered.pop("t2_observer_memories", None)
                formatted_session["session_meta"] = smeta_filtered
            ont_axis_authority = _get_ontology_axis_authority(
                world_formatted.get("ontology_schema")
            )
            result_ctx: dict[str, Any] = {
                "conversation_id": conversation_id,
                "world": world_formatted,
                "active_head_revision_id": world["active_head_revision_id"],
                "active_branch_id": world["active_branch_id"],
                "user_session_state": formatted_session,
                "world_rules": rules,
                "entities": entities,
                "colocated_entities": colocated_entities,
                "memories_by_entity": memories_by_entity,
                "memories_truncated_counts": memories_truncated_counts,
                "paradox_memories_by_entity": paradox_memories_by_entity,
                "items_and_resources": items,
                "relationships": relationships,
                "permissions": permissions,
                "recent_events": recent_events,
                "active_threads": active_threads,
                "scene_continuity": scene_continuity,
                "active_rule_alerts": active_rule_alerts,
            }
            if ont_axis_authority:
                result_ctx["ontology_axis_authority"] = ont_axis_authority
            if t2_observer_memories:
                result_ctx["t2_observer_memories"] = t2_observer_memories
            return result_ctx

    def _build_active_rule_alerts(
        self,
        *,
        world: dict[str, Any],
        session: dict[str, Any],
        entities: list[dict[str, Any]],
        rules: list[dict[str, Any]],
        active_threads: list[dict[str, Any]],
        permissions: list[dict[str, Any]],
        paradox_memories_by_entity: dict[str, list[dict[str, Any]]],
        t4_erased_counts: dict[str, int],
        memories_truncated_counts: dict[str, int] | None = None,
        memories_per_entity_limit: int | None = None,
        rev_seq_map: dict[str, int] | None = None,
        scene_continuity: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        alerts: list[dict[str, Any]] = []
        seq_lookup = rev_seq_map or {}
        sess_meta = _loads(session.get("session_meta_json"), {})
        if not isinstance(sess_meta, dict):
            sess_meta = {}

        # 0. T1 & T2 active/detached possession alerts (§7.3)
        if session["mode"] == "possessing" and session["possession_mode"] == "T1":
            alerts.append(
                {
                    "code": "T1_META_LOCKED",
                    "severity": "medium",
                    "message": (
                        "T1 possession active: User meta-knowledge is locked; host acts strictly "
                        "from its own memories/knowledge and believes all actions are its own."
                    ),
                    "rulebook_ref": "luat_nen_goc.txt#L193-L195",
                    "refs": {"host_entity_id": session.get("host_entity_id")},
                }
            )
        if session["mode"] == "possessing" and session["possession_mode"] == "T2":
            alerts.append(
                {
                    "code": "T2_OBSERVER_ACTIVE",
                    "severity": "medium",
                    "message": (
                        "T2 transcendent observer active: carries continuous memories across hosts "
                        "(see t2_observer_memories); upon detach, host clearly recognizes it was possessed."
                    ),
                    "rulebook_ref": "luat_nen_goc.txt#L197-L199",
                    "refs": {"host_entity_id": session.get("host_entity_id")},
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
                session["mode"] == "possessing"
                and session["possession_mode"] == "T2"
                and session.get("host_entity_id") == str(eid)
            )
        ]
        if active_t2_detached:
            alerts.append(
                {
                    "code": "T2_HOST_DETACHED_AWARENESS",
                    "severity": "medium",
                    "message": (
                        "Former T2 host(s) clearly remember being possessed by an alien transcendent entity "
                        "and may react with panic, hostility, or worship."
                    ),
                    "rulebook_ref": "luat_nen_goc.txt#L197-L199",
                    "refs": {
                        "host_entity_id": active_t2_detached[-1],
                        "host_entity_ids": active_t2_detached,
                        "detached_at_revision": sess_meta.get("last_t2_detached_at_revision"),
                    },
                }
            )

        # 1. T3 alert (both active T3 possession and detached T3-implanted entities)
        t3_entities: list[str] = []
        t3_cutoffs_by_entity: dict[str, str] = {}
        for e in entities:
            st = e.get("state")
            if isinstance(st, dict) and (
                st.get("possession_mode") == "T3" or st.get("t3_implanted") is True
            ):
                eid = e["entity_id"]
                t3_entities.append(eid)
                c_rev = st.get("t3_implanted_meta_cutoff_revision") or st.get(
                    "implanted_meta_cutoff_revision"
                )
                if isinstance(c_rev, str) and c_rev.strip():
                    t3_cutoffs_by_entity[eid] = c_rev.strip()
        if (
            session["mode"] == "possessing"
            and session["possession_mode"] == "T3"
            and session.get("host_entity_id")
            and session.get("implanted_meta_cutoff_revision")
        ):
            t3_cutoffs_by_entity[str(session["host_entity_id"])] = str(
                session["implanted_meta_cutoff_revision"]
            )
        if (
            session["mode"] == "possessing" and session["possession_mode"] == "T3"
        ) or t3_entities:
            primary_cutoff = session.get("implanted_meta_cutoff_revision") or (
                next(iter(t3_cutoffs_by_entity.values()), None)
            )
            alerts.append(
                {
                    "code": "T3_HOST_ACTIVE",
                    "severity": "critical",
                    "message": (
                        "T3 possession/entity detected: meta-memory is frozen at "
                        "implanted_meta_cutoff_revision, Out-chat events flagged is_host_blind_spot "
                        "are invisible to the host, and host is strictly forbidden from executing "
                        "or recording Out-chat commands."
                    ),
                    "rulebook_ref": "luat_nen_goc.txt#L201-L207",
                    "refs": {
                        "host_entity_id": session.get("host_entity_id"),
                        "implanted_meta_cutoff_revision": primary_cutoff,
                        "implanted_meta_cutoff_by_entity": t3_cutoffs_by_entity,
                        "flagged_entity_ids": t3_entities,
                    },
                }
            )

        # 2. T4 alert (active possession or memory gap from previous T4 detach)
        t4_entities = [
            e["entity_id"]
            for e in entities
            if isinstance(e.get("state"), dict)
            and e["state"].get("possession_mode") == "T4"
        ]
        if (
            session["mode"] == "possessing" and session["possession_mode"] == "T4"
        ) or t4_entities:
            alerts.append(
                {
                    "code": "T4_POSSESSION_ACTIVE",
                    "severity": "high",
                    "message": (
                        "T4 possession active: detaching will erase all host memories created "
                        "during possession while preserving physical items and consequences."
                    ),
                    "rulebook_ref": "luat_nen_goc.txt#L209-L212",
                    "refs": {
                        "host_entity_id": session.get("host_entity_id"),
                        "linked_at_revision": session.get("linked_at_revision"),
                        "flagged_entity_ids": t4_entities,
                    },
                }
            )
        if t4_erased_counts:
            alerts.append(
                {
                    "code": "T4_DETACH_MEMORY_GAP",
                    "severity": "high",
                    "message": (
                        "One or more active entities have memories marked 'erased_by_T4_detach'. "
                        "They do not remember actions from the erased T4 possession window, "
                        "even though physical consequences and items persist."
                    ),
                    "rulebook_ref": "luat_nen_goc.txt#L209-L212",
                    "refs": {"erased_memory_counts_by_entity": t4_erased_counts},
                }
            )

        # 3. Out-chat premise alert (with created_at_seq for §5 chronological precedence)
        premise_rules = [
            {
                "rule_id": r["rule_id"],
                "rule_key": r["rule_key"],
                "title": r["title"],
                "created_at_seq": seq_lookup.get(str(r.get("created_at_revision") or "")),
            }
            for r in rules
            if r["status"] == "active" and r["rule_kind"] == "outchat_premise"
        ]
        premise_threads = [
            {
                "thread_id": t["thread_id"],
                "title": t["title"],
                "created_at_seq": seq_lookup.get(str(t.get("created_at_revision") or "")),
            }
            for t in active_threads
            if t["status"] == "active" and t["thread_kind"] == "outchat_premise"
        ]
        if premise_rules or premise_threads:
            alerts.append(
                {
                    "code": "OUTCHAT_PREMISE_ACTIVE",
                    "severity": "high",
                    "message": (
                        "Active Out-chat premise(s) present: treat them as authoritative "
                        "top-tier world premises unless revoked via Out-chat."
                    ),
                    "rulebook_ref": "luat_nen_goc.txt#L88-L109",
                    "refs": {
                        "premise_rules": premise_rules,
                        "premise_threads": premise_threads,
                    },
                }
            )

        # 4. Non-linear / non-standard ontology alert
        ontology = _loads(world["ontology_schema_json"], {})
        nonstandard_reasons = self._detect_nonstandard_ontology(ontology)
        if nonstandard_reasons:
            alerts.append(
                {
                    "code": "NONLINEAR_WORLD_ONTOLOGY",
                    "severity": "medium",
                    "message": (
                        "Non-linear or non-standard world ontology detected: respect custom "
                        "space/time/causality/identity schema rules."
                    ),
                    "rulebook_ref": "luat_nen_goc.txt#L297-L321",
                    "refs": {
                        "triggers": nonstandard_reasons,
                        "ontology_schema": ontology,
                    },
                }
            )

        # 5. Paradox memory holder alert
        paradox_holders = {
            eid: [m["memory_id"] for m in mems]
            for eid, mems in paradox_memories_by_entity.items()
            if mems
        }
        if paradox_holders:
            alerts.append(
                {
                    "code": "PARADOX_MEMORY_ACTIVE",
                    "severity": "medium",
                    "message": (
                        "Authorized paradox memories from a pruned rollback branch are visible "
                        "ONLY to the designated entity/entities."
                    ),
                    "rulebook_ref": "luat_nen_goc.txt#L556-L572",
                    "refs": {"paradox_memories_by_entity": paradox_holders},
                }
            )

        # 6. Sim reality-edit permission alert (always surface conditions, limits & granted_at_seq per §5/§9!)
        reality_perms = [
            {
                "permission_id": p["permission_id"],
                "holder_entity_id": p["holder_entity_id"],
                "target_scope": p["target_scope"],
                "domain_scope": p["domain_scope"],
                "conditions": p.get("conditions", ""),
                "limits": p.get("limits", ""),
                "can_unlock_outchat_locks": bool(p.get("can_unlock_outchat_locks", False)),
                "granted_at_revision": p.get("granted_at_revision", ""),
                "granted_at_seq": seq_lookup.get(str(p.get("granted_at_revision") or "")),
            }
            for p in permissions
            if p.get("effective_layer") == "sim_reality_edit_granted"
        ]
        if reality_perms:
            alert_refs: dict[str, Any] = {"permissions": reality_perms}
            if premise_rules or premise_threads:
                alert_refs["chronology_hint"] = (
                    "Compare permission granted_at_seq vs premise created_at_seq per §5; "
                    "if user has not explicitly clarified whether this permission may override "
                    "sensitive premises in conditions/limits, warn the user before overriding."
                )
            alerts.append(
                {
                    "code": "SIM_REALITY_EDIT_PERMISSION_ACTIVE",
                    "severity": "info",
                    "message": (
                        "Active entity holds 'sim_reality_edit_granted' permission to modify "
                        "scoped world_rules/ontology during Sim-chat — always check conditions, "
                        "limits, and §5 grant chronology."
                    ),
                    "rulebook_ref": "luat_nen_goc.txt#L46-L58,L111-L128,L228-L265",
                    "refs": alert_refs,
                }
            )

        # 7. Memory window truncation notice (only when older non-core records were omitted)
        if memories_truncated_counts:
            alerts.append(
                {
                    "code": "MEMORIES_WINDOWED",
                    "severity": "info",
                    "message": (
                        "Older non-core memories were omitted by memories_per_entity_limit "
                        "(core/foundational and newest memories are retained); call "
                        "search_world_records(owner_entity_id=... or owner_entity_ids=[...]) if deeper recall is needed."
                    ),
                    "rulebook_ref": "luat_nen_goc.txt#L268-L294",
                    "refs": {
                        "omitted_counts_by_entity": memories_truncated_counts,
                        "memories_per_entity_limit": memories_per_entity_limit,
                    },
                }
            )

        # 8. Conditional linear time-jump reminder when active threads have explicit due_trigger (§19-§20)
        #    Strictly disabled on non-linear / timeless / time-loop worlds (§11) and silent when no time jump occurred.
        if (
            isinstance(scene_continuity, dict)
            and scene_continuity.get("time_model_linear") is True
        ):
            cur_wt_al = scene_continuity.get("current_world_time")
            has_time_jump = (
                any(
                    isinstance(v, dict) and v.get("elapsed_world_time") is not None
                    for v in (scene_continuity.get("entities") or {}).values()
                )
                or any(
                    isinstance(v, dict) and v.get("elapsed_world_time") is not None
                    for v in (scene_continuity.get("locations") or {}).values()
                )
                or bool(scene_continuity.get("recent_world_time_jump"))
            )
            matured_due = False
            if not has_time_jump and cur_wt_al is not None:
                cur_wt_norm = (
                    unicodedata.normalize("NFC", str(cur_wt_al).strip()).casefold()
                    if isinstance(cur_wt_al, str)
                    else None
                )
                for th in active_threads:
                    dt_str = str(th.get("due_trigger") or "").strip()
                    if not dt_str:
                        continue
                    if (
                        cur_wt_norm is not None
                        and unicodedata.normalize("NFC", dt_str).casefold() == cur_wt_norm
                    ) or (self._compute_linear_time_delta(dt_str, cur_wt_al) is not None):
                        matured_due = True
                        break
            if has_time_jump or matured_due:
                due_threads = [
                    {
                        "thread_id": th["thread_id"],
                        "thread_kind": th.get("thread_kind", ""),
                        "title": th.get("title", ""),
                        "due_trigger": str(th.get("due_trigger") or "").strip(),
                    }
                    for th in active_threads
                    if str(th.get("due_trigger") or "").strip()
                ]
                if due_threads:
                    alerts.append(
                        {
                            "code": "TIME_JUMP_DUE_THREADS",
                            "severity": "info",
                            "message": (
                                "Linear world_time advanced while active threads carry explicit due_trigger "
                                "conditions. Self-check which pending consequences, plans, or premises have "
                                "naturally matured during the elapsed time (§19-§20) — no rigid timer is forced."
                            ),
                            "rulebook_ref": "luat_nen_goc.txt#L493-L553",
                            "refs": {
                                "current_world_time": scene_continuity.get("current_world_time"),
                                "due_thread_ids": [d["thread_id"] for d in due_threads[:8]],
                                "due_threads": due_threads[:8],
                            },
                        }
                    )

        return alerts

    @staticmethod
    def _detect_nonstandard_ontology(ontology: Any) -> list[str]:
        if not isinstance(ontology, dict) or not ontology:
            return []
        ontology = _canonicalize_ontology_schema(ontology)
        triggers: list[str] = []
        if ontology.get("nonlinear") is True or ontology.get("non_linear") is True:
            triggers.append("nonlinear=true")
        standard_defaults = {
            "time": ("time", _STANDARD_TIME_VALUES),
            "time_model": ("time", _STANDARD_TIME_VALUES),
            "causality": ("causality", _STANDARD_CAUSALITY_VALUES),
            "causality_model": ("causality", _STANDARD_CAUSALITY_VALUES),
            "space": ("space", _STANDARD_SPACE_VALUES),
            "space_model": ("space", _STANDARD_SPACE_VALUES),
            "identity": ("identity", _STANDARD_IDENTITY_VALUES),
            "identity_model": ("identity", _STANDARD_IDENTITY_VALUES),
            "memory": ("memory", _STANDARD_MEMORY_VALUES),
            "memory_model": ("memory", _STANDARD_MEMORY_VALUES),
        }
        for key, (axis_group, std_vals) in standard_defaults.items():
            val = ontology.get(key)
            if isinstance(val, str) and not _is_standard_ontology_axis_value(
                axis_group, val, std_vals
            ):
                triggers.append(f"{key}={val}")
            elif isinstance(val, (dict, list)) and val:
                triggers.append(f"{key}=custom")
        val_texts, true_flags = _collect_ontology_value_texts_and_true_flags(ontology)
        for fk in true_flags:
            if any(kw in fk for kw in _NONSTANDARD_ONTOLOGY_KEYWORDS):
                if f"{fk}=true" not in triggers:
                    triggers.append(f"{fk}=true")
        for kw in _NONSTANDARD_ONTOLOGY_KEYWORDS:
            if (
                any(_contains_unnegated_marker(t, kw) for t in val_texts)
                and f"keyword:{kw}" not in triggers
            ):
                triggers.append(f"keyword:{kw}")
        return triggers

    def search_world_records(
        self,
        *,
        conversation_id: str,
        query: str,
        record_scope: str = "all",
        owner_entity_id: str | None = None,
        owner_entity_ids: list[str] | None = None,
        include_paradox: bool = False,
        limit: int = 20,
    ) -> dict[str, Any]:
        if not query or not str(query).strip():
            raise ValidationError("search_world_records requires a non-empty 'query'.")
        if record_scope not in ("all", "memories", "events"):
            raise ValidationError(
                "record_scope must be one of 'all', 'memories', or 'events'."
            )
        if owner_entity_id is not None and (
            not isinstance(owner_entity_id, str) or not owner_entity_id.strip()
        ):
            raise ValidationError("owner_entity_id must be a non-empty string if provided.")
        if owner_entity_ids is not None:
            if not isinstance(owner_entity_ids, list) or not all(
                isinstance(x, str) and x.strip() for x in owner_entity_ids
            ):
                raise ValidationError(
                    "owner_entity_ids must be a list of non-empty entity_id strings."
                )

        effective_owner_ids: list[str] | None = None
        if owner_entity_id is not None or owner_entity_ids is not None:
            seen_oid: set[str] = set()
            effective_owner_ids = []
            if owner_entity_id is not None:
                c_id = owner_entity_id.strip()
                seen_oid.add(c_id)
                effective_owner_ids.append(c_id)
            if owner_entity_ids is not None:
                for raw_oid in owner_entity_ids:
                    c_id = raw_oid.strip()
                    if c_id not in seen_oid:
                        seen_oid.add(c_id)
                        effective_owner_ids.append(c_id)

        if include_paradox and not effective_owner_ids:
            raise ValidationError(
                "search_world_records with include_paradox=True requires 'owner_entity_id' "
                "or non-empty 'owner_entity_ids' to enforce strict per-entity paradox isolation."
            )
        lim = max(1, min(200, int(limit)))

        with self._open_db(conversation_id, must_exist=True) as conn:
            world = self._get_world_row(conn, conversation_id)
            world_id = world["world_id"]
            session = self._get_session_row(conn, world_id)
            t3_cutoff_by_entity = self._get_t3_cutoff_map(conn, world_id, session)
            active_t1_host_id = (
                str(session["host_entity_id"])
                if session["mode"] == "possessing"
                and session["possession_mode"] == "T1"
                and session.get("host_entity_id")
                else None
            )

            memories_out: list[dict[str, Any]] = []
            events_out: list[dict[str, Any]] = []
            paradox_out: list[dict[str, Any]] = []

            floor_seq = _get_reset_floor_seq(world)
            empty_scene_filter = effective_owner_ids is not None and len(effective_owner_ids) == 0
            viewer_set = set(effective_owner_ids) if effective_owner_ids is not None else None

            if not empty_scene_filter and record_scope in ("all", "memories"):
                memories_out = self._fts_search_memories(
                    conn,
                    world_id=world_id,
                    query=query,
                    owner_entity_id=owner_entity_id.strip() if owner_entity_id else None,
                    owner_entity_ids=effective_owner_ids,
                    limit=lim,
                    t3_cutoff_by_entity=t3_cutoff_by_entity,
                    active_t1_host_id=active_t1_host_id,
                    floor_seq=floor_seq,
                )
                if include_paradox and viewer_set:
                    paradox_out = self._search_paradox_memories(
                        conn,
                        world_id=world_id,
                        query=query,
                        viewer_entity_ids=viewer_set,
                        limit=lim,
                        floor_seq=floor_seq,
                        t3_cutoff_by_entity=t3_cutoff_by_entity,
                        active_t1_host_id=active_t1_host_id,
                    )

            if not empty_scene_filter and record_scope in ("all", "events"):
                active_host_cutoff = (
                    t3_cutoff_by_entity.get(str(session.get("host_entity_id") or ""))
                    if session["mode"] == "possessing" and session["possession_mode"] == "T3"
                    else None
                )
                events_out = self._fts_search_events(
                    conn,
                    world_id=world_id,
                    query=query,
                    limit=lim,
                    floor_seq=floor_seq,
                    active_host_cutoff=active_host_cutoff,
                    t3_cutoff_by_entity=t3_cutoff_by_entity,
                    active_t1_host_id=active_t1_host_id,
                    viewer_entity_ids=viewer_set,
                )

            out_payload: dict[str, Any] = {
                "conversation_id": conversation_id,
                "query": query,
                "record_scope": record_scope,
                "owner_entity_id": owner_entity_id,
                "memories": memories_out,
                "events": events_out,
                "paradox_memories": paradox_out,
            }
            if owner_entity_ids is not None:
                out_payload["owner_entity_ids"] = effective_owner_ids
            if (effective_owner_ids is None or len(effective_owner_ids) > 1) and memories_out:
                grouped: dict[str, list[dict[str, Any]]] = {}
                for m in memories_out:
                    grouped.setdefault(str(m["owner_entity_id"]), []).append(m)
                out_payload["memories_by_owner"] = grouped
                scope_lbl = "Global" if effective_owner_ids is None else "Scene-group"
                out_payload["isolation_notice"] = (
                    f"{scope_lbl} memory search returned records grouped by owner_entity_id; "
                    "enforce §10 knowledge isolation (do not leak one entity's memories to another "
                    "unless world law grants shared cognition)."
                )
            return out_payload

    def _fts_search_memories(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        query: str,
        owner_entity_id: str | None = None,
        owner_entity_ids: list[str] | None = None,
        limit: int,
        t3_cutoff_by_entity: dict[str, int] | None = None,
        t3_host_id: str | None = None,
        t3_cutoff_seq: int | None = None,
        active_t1_host_id: str | None = None,
        floor_seq: int = 0,
    ) -> list[dict[str, Any]]:
        scoped_ids: list[str] | None = owner_entity_ids
        if scoped_ids is None and owner_entity_id is not None:
            scoped_ids = [owner_entity_id]

        def _run(fts_q: str) -> list[sqlite3.Row]:
            if scoped_ids is not None:
                if not scoped_ids:
                    return []
                ph = ",".join("?" for _ in scoped_ids)
                return conn.execute(
                    f"""
                    SELECT m.*, r.seq_no AS revision_seq_no, bm25(memories_fts) AS rank
                    FROM memories_fts
                    JOIN memories_and_knowledge m ON m.memory_id = memories_fts.memory_id
                    JOIN revisions r ON r.revision_id = m.created_at_revision
                    JOIN entities e ON e.entity_id = m.owner_entity_id AND e.world_id = m.world_id
                    WHERE memories_fts MATCH ?
                      AND m.world_id = ?
                      AND m.owner_entity_id IN ({ph})
                      AND m.visibility_status = 'active'
                      AND r.status = 'active'
                      AND r.seq_no >= ?
                      AND e.status NOT IN ('pruned_by_rollback', 'deleted')
                    ORDER BY rank ASC
                    """,
                    (fts_q, world_id, *scoped_ids, floor_seq),
                ).fetchall()
            return conn.execute(
                """
                SELECT m.*, r.seq_no AS revision_seq_no, bm25(memories_fts) AS rank
                FROM memories_fts
                JOIN memories_and_knowledge m ON m.memory_id = memories_fts.memory_id
                JOIN revisions r ON r.revision_id = m.created_at_revision
                JOIN entities e ON e.entity_id = m.owner_entity_id AND e.world_id = m.world_id
                WHERE memories_fts MATCH ?
                  AND m.world_id = ?
                  AND m.visibility_status = 'active'
                  AND r.status = 'active'
                  AND r.seq_no >= ?
                  AND e.status NOT IN ('pruned_by_rollback', 'deleted')
                ORDER BY rank ASC
                """,
                (fts_q, world_id, floor_seq),
            ).fetchall()

        try:
            rows = _run(query)
        except sqlite3.OperationalError:
            fallback = _escape_fts_fallback(query)
            if not fallback:
                return []
            rows = _run(fallback)

        results: list[dict[str, Any]] = []
        for r in rows:
            rd = dict(r)
            m_tags = _loads(rd["tags_json"], [])
            if _is_erased_memory(m_tags):
                continue
            if active_t1_host_id and str(rd["owner_entity_id"]) == active_t1_host_id:
                if _is_meta_memory(m_tags, rd.get("source_basis")):
                    owner_t3_cut = (t3_cutoff_by_entity or {}).get(active_t1_host_id)
                    m_seq = rd.get("revision_seq_no")
                    is_own_t3_implant = (
                        owner_t3_cut is not None
                        and _is_t3_implanted_memory(m_tags, rd.get("source_basis"))
                        and m_seq is not None
                        and int(m_seq) <= owner_t3_cut
                    )
                    if not is_own_t3_implant:
                        continue
            if self._is_t3_hidden_meta_memory(
                rd,
                t3_cutoff_by_entity=t3_cutoff_by_entity,
                t3_host_id=t3_host_id,
                t3_cutoff_seq=t3_cutoff_seq,
            ):
                continue
            results.append(self._format_memory(rd))
            if len(results) >= limit:
                break
        return results

    def _fts_search_events(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        query: str,
        limit: int,
        floor_seq: int = 0,
        active_host_cutoff: int | None = None,
        t3_cutoff_by_entity: dict[str, int] | None = None,
        active_t1_host_id: str | None = None,
        viewer_entity_id: str | None = None,
        viewer_entity_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        def _run(fts_q: str) -> list[sqlite3.Row]:
            return conn.execute(
                """
                SELECT e.*, r.seq_no AS revision_seq_no, bm25(events_fts) AS rank
                FROM events_fts
                JOIN sim_events e ON e.event_id = events_fts.event_id
                JOIN revisions r ON r.revision_id = e.revision_id
                WHERE events_fts MATCH ?
                  AND e.world_id = ?
                  AND r.status = 'active'
                  AND r.seq_no >= ?
                ORDER BY rank ASC
                """,
                (fts_q, world_id, floor_seq),
            ).fetchall()

        try:
            rows = _run(query)
        except sqlite3.OperationalError:
            fallback = _escape_fts_fallback(query)
            if not fallback:
                return []
            rows = _run(fallback)
        vis_set = viewer_entity_ids
        if vis_set is None and viewer_entity_id:
            vis_set = {viewer_entity_id}
        t3_map = t3_cutoff_by_entity or {}
        scoped_t3_cutoffs = (
            {eid: t3_map[eid] for eid in vis_set if eid in t3_map}
            if vis_set is not None
            else dict(t3_map)
        )
        out: list[dict[str, Any]] = []
        for r in rows:
            rd = dict(r)
            if vis_set is not None and not self._is_event_visible_to_entities(rd, vis_set):
                continue
            ev_obj = self._format_event(rd)
            if ev_obj.get("cause_source") == "outchat":
                ev_seq = rd.get("revision_seq_no")
                blind_t3_eids = (
                    sorted(eid for eid, c_seq in scoped_t3_cutoffs.items() if int(ev_seq) > c_seq)
                    if ev_seq is not None
                    else []
                )
                if (
                    (
                        active_host_cutoff is not None
                        and ev_seq is not None
                        and int(ev_seq) > active_host_cutoff
                    )
                    or bool(blind_t3_eids)
                    or active_t1_host_id is not None
                ):
                    ev_obj["is_host_blind_spot"] = True
                    if blind_t3_eids:
                        ev_obj["blind_spot_for_entity_ids"] = blind_t3_eids
            out.append(ev_obj)
            if len(out) >= limit:
                break
        return out

    def _search_paradox_memories(
        self,
        conn: sqlite3.Connection,
        *,
        world_id: str,
        query: str,
        viewer_entity_id: str | None = None,
        viewer_entity_ids: set[str] | None = None,
        limit: int,
        floor_seq: int = 0,
        t3_cutoff_by_entity: dict[str, int] | None = None,
        active_t1_host_id: str | None = None,
    ) -> list[dict[str, Any]]:
        tokens = [t.lower() for t in _TOKEN_RE.findall(query)]
        if not tokens:
            return []
        v_set = viewer_entity_ids
        if v_set is None and viewer_entity_id:
            v_set = {viewer_entity_id}
        if not v_set:
            return []
        rows = conn.execute(
            """
            SELECT m.*, r.seq_no AS revision_seq_no
            FROM memories_and_knowledge m
            JOIN revisions r ON r.revision_id = m.created_at_revision
            WHERE m.world_id = ? AND m.visibility_status = 'pruned_by_rollback'
              AND r.seq_no >= ?
            ORDER BY m.created_at DESC
            """,
            (world_id, floor_seq),
        ).fetchall()
        t3_map = t3_cutoff_by_entity or {}
        matched: list[dict[str, Any]] = []
        for row in rows:
            if _is_erased_memory(row["tags_json"]):
                continue
            vis_to = _loads(row["paradox_visible_to_json"], [])
            if not isinstance(vis_to, list):
                continue
            row_d = dict(row)
            allowed_viewers = [
                str(v)
                for v in vis_to
                if str(v) in v_set
                and not self._is_paradox_memory_hidden_for_viewer(
                    row_d,
                    viewer_entity_id=str(v),
                    t3_cutoff_by_entity=t3_map,
                    active_t1_host_id=active_t1_host_id,
                )
            ]
            if not allowed_viewers:
                continue
            haystack = (
                f"{row['content']} {row['source_basis']} {row['tags_json']}"
            ).lower()
            if all(tok in haystack for tok in tokens):
                item = self._format_memory(row_d)
                item["is_paradox_memory"] = True
                matched.append(item)
                if len(matched) >= limit:
                    break
        return matched

    def inspect_revision_history(
        self,
        *,
        conversation_id: str,
        include_pruned: bool = True,
        include_audit_log: bool = True,
        include_snapshots: bool = False,
        limit: int = 50,
    ) -> dict[str, Any]:
        lim = max(1, min(500, int(limit)))
        with self._open_db(conversation_id, must_exist=True) as conn:
            world = self._get_world_row(conn, conversation_id)
            world_id = world["world_id"]

            if include_pruned:
                total_revisions = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM revisions WHERE world_id = ?",
                        (world_id,),
                    ).fetchone()[0]
                )
                rev_rows = conn.execute(
                    """
                    SELECT * FROM revisions
                    WHERE world_id = ?
                    ORDER BY seq_no DESC
                    LIMIT ?
                    """,
                    (world_id, lim),
                ).fetchall()
            else:
                total_revisions = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM revisions WHERE world_id = ? AND status = 'active'",
                        (world_id,),
                    ).fetchone()[0]
                )
                rev_rows = conn.execute(
                    """
                    SELECT * FROM revisions
                    WHERE world_id = ? AND status = 'active'
                    ORDER BY seq_no DESC
                    LIMIT ?
                    """,
                    (world_id, lim),
                ).fetchall()

            revisions_out = []
            for r in reversed(rev_rows):
                rd = dict(r)
                item: dict[str, Any] = {
                    "revision_id": rd["revision_id"],
                    "seq_no": rd["seq_no"],
                    "parent_revision_id": rd["parent_revision_id"],
                    "branch_id": rd["branch_id"],
                    "status": rd["status"],
                    "turn_kind": rd["turn_kind"],
                    "summary": rd["summary"],
                    "has_snapshot": rd["snapshot_json"] is not None,
                    "created_at": rd["created_at"],
                }
                if include_snapshots and rd["snapshot_json"] is not None:
                    item["snapshot"] = json.loads(rd["snapshot_json"])
                revisions_out.append(item)

            audit_out: list[dict[str, Any]] = []
            if include_audit_log:
                a_rows = conn.execute(
                    """
                    SELECT * FROM outchat_audit_log
                    WHERE world_id = ?
                    ORDER BY created_at ASC, rowid ASC
                    """,
                    (world_id,),
                ).fetchall()
                for a in a_rows:
                    ad = dict(a)
                    audit_out.append(
                        {
                            "audit_id": ad["audit_id"],
                            "command_type": ad["command_type"],
                            "revision_id": ad["revision_id"],
                            "target_revision_id": ad["target_revision_id"],
                            "command_payload": _loads(ad["command_payload_json"], {}),
                            "result_summary": ad["result_summary"],
                            "created_at": ad["created_at"],
                        }
                    )

            return {
                "conversation_id": conversation_id,
                "world_id": world_id,
                "active_head_revision_id": world["active_head_revision_id"],
                "active_branch_id": world["active_branch_id"],
                "total_revisions": total_revisions,
                "has_more": total_revisions > len(revisions_out),
                "revisions": revisions_out,
                "outchat_audit_log": audit_out,
            }

    # ------------------------------------------------------------------
    # Formatting Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _format_world(row: dict[str, Any]) -> dict[str, Any]:
        raw_meta = _loads(row["metadata_json"], {})
        if isinstance(raw_meta, dict) and INTERNAL_RESET_FLOOR_KEY in raw_meta:
            raw_meta = {k: v for k, v in raw_meta.items() if k != INTERNAL_RESET_FLOOR_KEY}
        return {
            "world_id": row["world_id"],
            "conversation_id": row["conversation_id"],
            "name": row["name"],
            "description": row["description"],
            "ontology_schema": _canonicalize_ontology_schema(
                _loads(row["ontology_schema_json"], {})
            ),
            "active_head_revision_id": row["active_head_revision_id"],
            "active_branch_id": row["active_branch_id"],
            "snapshot_interval": row["snapshot_interval"],
            "metadata": raw_meta,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _format_session(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "mode": row["mode"],
            "host_entity_id": row["host_entity_id"],
            "possession_mode": row["possession_mode"],
            "linked_at_revision": row["linked_at_revision"],
            "implanted_meta_cutoff_revision": row["implanted_meta_cutoff_revision"],
            "detached_at_revision": row["detached_at_revision"],
            "session_meta": _loads(row["session_meta_json"], {}),
            "updated_at_revision": row["updated_at_revision"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _format_entity(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "entity_id": row["entity_id"],
            "name": row["name"],
            "entity_kind": row["entity_kind"],
            "parent_identity_id": row["parent_identity_id"],
            "status": row["status"],
            "location_ref": row["location_ref"],
            "state": _loads(row["state_json"], {}),
            "created_at_revision": row["created_at_revision"],
            "updated_at_revision": row["updated_at_revision"],
        }

    @staticmethod
    def _format_rule(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "rule_id": row["rule_id"],
            "rule_key": row["rule_key"],
            "rule_version": row["rule_version"],
            "priority_tier": row["priority_tier"],
            "rule_kind": row["rule_kind"],
            "title": row["title"],
            "content": row["content"],
            "scope": _loads(row["scope_json"], {}),
            "status": row["status"],
            "supersedes_rule_id": row["supersedes_rule_id"],
            "granted_by_permission_id": row["granted_by_permission_id"],
            "created_at_revision": row["created_at_revision"],
            "updated_at_revision": row["updated_at_revision"],
        }

    @staticmethod
    def _format_item(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "item_id": row["item_id"],
            "name": row["name"],
            "item_kind": row["item_kind"],
            "owner_or_holder": row["owner_or_holder"],
            "location_ref": row["location_ref"],
            "operational_state": row["operational_state"],
            "quantity": row["quantity"],
            "access_conditions": row["access_conditions"],
            "cost_or_depletion": row["cost_or_depletion"],
            "properties": _loads(row["properties_json"], {}),
            "created_at_revision": row["created_at_revision"],
            "updated_at_revision": row["updated_at_revision"],
        }

    @staticmethod
    def _format_memory(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "memory_id": row["memory_id"],
            "owner_entity_id": row["owner_entity_id"],
            "record_type": row["record_type"],
            "content": row["content"],
            "epistemic_status": row["epistemic_status"],
            "source_basis": row["source_basis"],
            "tags": _loads(row["tags_json"], []),
            "created_at_revision": row["created_at_revision"],
            "visibility_status": row["visibility_status"],
            "paradox_visible_to": _loads(row["paradox_visible_to_json"], []),
            "created_at": row["created_at"],
        }

    @staticmethod
    def _format_relationship(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "relationship_id": row["relationship_id"],
            "from_entity_id": row["from_entity_id"],
            "to_entity_id": row["to_entity_id"],
            "relation_type": row["relation_type"],
            "strength": row["strength"],
            "details": _loads(row["details_json"], {}),
            "status": row["status"],
        }

    @staticmethod
    def _format_event(row: dict[str, Any]) -> dict[str, Any]:
        raw_det = _loads(row["details_json"], {})
        det = dict(raw_det) if isinstance(raw_det, dict) else {}
        vis_scope = det.pop(INTERNAL_EVENT_VISIBILITY_KEY, None)
        witnesses = det.pop(INTERNAL_EVENT_WITNESSES_KEY, None)
        out: dict[str, Any] = {
            "event_id": row["event_id"],
            "revision_id": row["revision_id"],
            "event_type": row["event_type"],
            "summary": row["summary"],
            "details": det,
            "actor_entity_ids": _loads(row["actor_entity_ids_json"], []),
            "location_ref": row["location_ref"],
            "cause_source": row["cause_source"],
            "created_at": row["created_at"],
        }
        if vis_scope is not None:
            out["visibility_scope"] = vis_scope
        if witnesses is not None:
            out["witness_entity_ids"] = witnesses
        return out

    # ------------------------------------------------------------------
    # Wave-2 Data Safety Utilities (Read-only Health Check + WAL-safe Backup/Restore)
    # ------------------------------------------------------------------

    @staticmethod
    def _sha256_file(path: Path) -> str:
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()

    @staticmethod
    def _online_backup_file(src_db: Path, dest_db: Path) -> None:
        """WAL-safe online SQLite backup via sqlite3.Connection.backup + integrity check + atomic replace."""
        src_uri = f"{src_db.resolve().as_uri()}?mode=ro"
        dest_db.parent.mkdir(parents=True, exist_ok=True)
        tmp_dest = dest_db.with_suffix(f"{dest_db.suffix}.{os.getpid()}.tmp")
        src_conn = sqlite3.connect(src_uri, uri=True, timeout=5.0)
        dst_conn = sqlite3.connect(str(tmp_dest))
        try:
            src_conn.execute("PRAGMA query_only = ON")
            src_conn.backup(dst_conn)
            chk = dst_conn.execute("PRAGMA integrity_check").fetchone()
            if not chk or chk[0] != "ok":
                raise ValidationError(f"Backup integrity_check failed: {chk}")
        except Exception:
            dst_conn.close()
            src_conn.close()
            if tmp_dest.exists():
                try:
                    tmp_dest.unlink()
                except OSError:
                    pass
            raise
        else:
            dst_conn.close()
            src_conn.close()
            os.replace(tmp_dest, dest_db)

    def check_world_health(self, *, conversation_id: str) -> dict[str, Any]:
        """Strictly read-only health check: integrity_check, foreign_key_check, schema version & FTS5 parity."""
        db_path = self.get_db_path(conversation_id)
        if not db_path.is_file():
            raise NotFoundError(
                f"World DB for conversation '{conversation_id}' not found: {db_path}",
                details={"conversation_id": conversation_id},
            )
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only = ON;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            issues: list[str] = []

            ic_rows = [str(r[0]) for r in conn.execute("PRAGMA integrity_check").fetchall()]
            integrity_ok = ic_rows == ["ok"]
            if not integrity_ok:
                issues.append(f"PRAGMA integrity_check failed: {ic_rows}")

            fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
            fk_violations = len(fk_rows)
            if fk_violations > 0:
                issues.append(f"PRAGMA foreign_key_check found {fk_violations} violation(s).")

            ver_row = conn.execute("PRAGMA user_version").fetchone()
            schema_version = int(ver_row[0]) if ver_row else 0

            # Verify FTS5 index parity against active non-erased memories and post-reset active events
            world = conn.execute(
                "SELECT * FROM worlds WHERE conversation_id = ?", (conversation_id,)
            ).fetchone()
            fts_parity: dict[str, Any] = {}
            if world is not None:
                wid = world["world_id"]
                floor_seq = _get_reset_floor_seq(dict(world))
                active_mem_rows = conn.execute(
                    """
                    SELECT m.memory_id, m.tags_json
                    FROM memories_and_knowledge m
                    JOIN revisions r ON r.revision_id = m.created_at_revision
                    JOIN entities e ON e.entity_id = m.owner_entity_id AND e.world_id = m.world_id
                    WHERE m.world_id = ?
                      AND m.visibility_status = 'active'
                      AND r.status = 'active'
                      AND r.seq_no >= ?
                      AND e.status NOT IN ('pruned_by_rollback', 'deleted')
                    """,
                    (wid, floor_seq),
                ).fetchall()
                expected_mem_ids = {
                    str(r["memory_id"])
                    for r in active_mem_rows
                    if not _is_erased_memory(r["tags_json"])
                }
                # Scope FTS5 comparison strictly to this world_id (so multi-world DBs never false-fail)
                # while STILL catching orphan FTS rows pointing to deleted/nonexistent records!
                all_fts_mem_ids = {
                    str(r[0]) for r in conn.execute("SELECT memory_id FROM memories_fts").fetchall()
                }
                other_world_mem_ids = {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT memory_id FROM memories_and_knowledge WHERE world_id != ?",
                        (wid,),
                    ).fetchall()
                }
                fts_mem_ids = all_fts_mem_ids - other_world_mem_ids

                expected_evt_ids = {
                    str(r[0])
                    for r in conn.execute(
                        """
                        SELECT e.event_id
                        FROM sim_events e
                        JOIN revisions r ON r.revision_id = e.revision_id
                        WHERE e.world_id = ? AND r.status = 'active' AND r.seq_no >= ?
                        """,
                        (wid, floor_seq),
                    ).fetchall()
                }
                all_fts_evt_ids = {
                    str(r[0]) for r in conn.execute("SELECT event_id FROM events_fts").fetchall()
                }
                other_world_evt_ids = {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT event_id FROM sim_events WHERE world_id != ?",
                        (wid,),
                    ).fetchall()
                }
                fts_evt_ids = all_fts_evt_ids - other_world_evt_ids
                mem_missing = sorted(expected_mem_ids - fts_mem_ids)
                mem_extra = sorted(fts_mem_ids - expected_mem_ids)
                evt_missing = sorted(expected_evt_ids - fts_evt_ids)
                evt_extra = sorted(fts_evt_ids - expected_evt_ids)
                fts_ok = not (mem_missing or mem_extra or evt_missing or evt_extra)
                if not fts_ok:
                    issues.append(
                        f"FTS5 parity mismatch (mem_missing={len(mem_missing)}, mem_extra={len(mem_extra)}, "
                        f"evt_missing={len(evt_missing)}, evt_extra={len(evt_extra)})."
                    )
                fts_parity = {
                    "ok": fts_ok,
                    "active_memories": len(expected_mem_ids),
                    "memories_fts_rows": len(fts_mem_ids),
                    "active_events": len(expected_evt_ids),
                    "events_fts_rows": len(fts_evt_ids),
                }
            else:
                issues.append(f"No world row found for conversation_id='{conversation_id}'.")

            return {
                "conversation_id": conversation_id,
                "db_path": str(db_path),
                "healthy": len(issues) == 0,
                "schema_version": schema_version,
                "expected_schema_version": DB_SCHEMA_VERSION,
                "integrity_check": "ok" if integrity_ok else ic_rows,
                "foreign_key_violations": fk_violations,
                "fts_parity": fts_parity,
                "issues": issues,
            }
        finally:
            conn.close()

    def backup_world(
        self,
        *,
        conversation_id: str,
        output_path: str | Path | None = None,
        backups_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        """Create a WAL-safe online backup + SHA-256 manifest for a conversation world."""
        src_db = self.get_db_path(conversation_id)
        if not src_db.is_file():
            raise NotFoundError(
                f"World DB for conversation '{conversation_id}' not found: {src_db}",
                details={"conversation_id": conversation_id},
            )
        b_dir = Path(backups_dir) if backups_dir is not None else (self.worlds_dir.parent / "backups")
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dest_db = (
            Path(output_path).resolve()
            if output_path is not None
            else (b_dir / f"{conversation_id}-{ts}.db").resolve()
        )
        self._online_backup_file(src_db, dest_db)
        digest = self._sha256_file(dest_db)
        health = self.check_world_health(conversation_id=conversation_id)
        manifest = {
            "conversation_id": conversation_id,
            "backup_file": dest_db.name,
            "created_at": _utc_now(),
            "sha256": digest,
            "size_bytes": dest_db.stat().st_size,
            "schema_version": health.get("schema_version", 0),
        }
        manifest_path = Path(f"{dest_db}.manifest.json")
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return {
            "backup_path": str(dest_db),
            "manifest_path": str(manifest_path),
            **manifest,
        }

    def restore_world(
        self,
        *,
        input_path: str | Path,
        target_conversation_id: str,
        manifest_path: str | Path | None = None,
        no_safety_backup: bool = False,
        backups_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        """Restore a backup `.db` safely with SHA-256 verification, integrity check & safety backup."""
        src_db = Path(input_path).resolve()
        if not src_db.is_file():
            raise NotFoundError(f"Backup file not found: {src_db}")
        dest_db = self.get_db_path(target_conversation_id)

        m_path = Path(manifest_path).resolve() if manifest_path else Path(f"{src_db}.manifest.json")
        manifest_verified = False
        manifest_conv_id: str | None = None
        if m_path.is_file():
            try:
                manifest = json.loads(m_path.read_text(encoding="utf-8"))
            except Exception as exc:
                raise ValidationError(f"Cannot parse manifest '{m_path}': {exc}") from exc
            expected_sha = manifest.get("sha256")
            if not isinstance(expected_sha, str) or not expected_sha.strip():
                raise ValidationError(f"Manifest missing valid 'sha256': {m_path}")
            if self._sha256_file(src_db).lower() != expected_sha.strip().lower():
                raise ValidationError(
                    "Backup SHA-256 checksum mismatch — file may be corrupted or tampered."
                )
            if isinstance(manifest.get("conversation_id"), str):
                manifest_conv_id = manifest["conversation_id"].strip()
            manifest_verified = True
        elif manifest_path:
            raise NotFoundError(f"Specified manifest not found: {m_path}")

        required_tables = frozenset(
            {
                "worlds",
                "revisions",
                "world_rules",
                "outchat_audit_log",
                "entities",
                "user_session_state",
                "permissions",
                "items_and_resources",
                "memories_and_knowledge",
                "relationships",
                "sim_events",
                "active_threads",
            }
        )
        chk_uri = f"{src_db.as_uri()}?mode=ro"
        chk_conn: sqlite3.Connection | None = None
        try:
            chk_conn = sqlite3.connect(chk_uri, uri=True, timeout=5.0)
            chk_conn.execute("PRAGMA query_only = ON;")
            chk = chk_conn.execute("PRAGMA integrity_check").fetchone()
            if not chk or chk[0] != "ok":
                raise ValidationError(f"Backup SQLite integrity_check failed: {chk}")
            found_tables = {
                str(r[0])
                for r in chk_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            missing_tables = sorted(required_tables - found_tables)
            if missing_tables:
                raise ValidationError(
                    "Backup SQLite file is not a valid SimWorld DB "
                    f"(missing required table(s): {missing_tables}).",
                    details={"missing_tables": missing_tables},
                )
            # Verify expected SimWorld columns on `worlds` before touching the live DB!
            chk_conn.execute(
                "SELECT world_id, conversation_id, active_head_revision_id FROM worlds LIMIT 1"
            ).fetchall()
        except sqlite3.DatabaseError as exc:
            raise ValidationError(
                f"Backup file is not a valid SimWorld SQLite database: {exc}",
                details={"input_path": str(src_db)},
            ) from exc
        finally:
            if chk_conn is not None:
                chk_conn.close()

        safety_backup_path: str | None = None
        if dest_db.is_file() and not no_safety_backup:
            b_dir = Path(backups_dir) if backups_dir is not None else (self.worlds_dir.parent / "backups")
            ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            s_dest = (b_dir / f"{target_conversation_id}.pre-restore-{ts}.db").resolve()
            self._online_backup_file(dest_db, s_dest)
            safety_backup_path = str(s_dest)

        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{dest_db}{suffix}")
            if sidecar.exists():
                sidecar.unlink()

        self._online_backup_file(src_db, dest_db)
        rebound_from: str | None = None
        align_conn = sqlite3.connect(str(dest_db), timeout=5.0)
        try:
            existing_target = align_conn.execute(
                "SELECT world_id FROM worlds WHERE conversation_id = ?",
                (target_conversation_id,),
            ).fetchone()
            if existing_target is None:
                rows = align_conn.execute(
                    "SELECT world_id, conversation_id FROM worlds ORDER BY updated_at DESC, created_at DESC"
                ).fetchall()
                target_row = None
                if manifest_conv_id:
                    target_row = next((r for r in rows if r[1] == manifest_conv_id), None)
                if target_row is None and rows:
                    target_row = rows[0]
                if target_row is not None:
                    rebound_from = str(target_row[1])
                    with align_conn:
                        align_conn.execute(
                            "UPDATE worlds SET conversation_id = ? WHERE world_id = ?",
                            (target_conversation_id, target_row[0]),
                        )
        finally:
            align_conn.close()

        health = self.check_world_health(conversation_id=target_conversation_id)
        return {
            "conversation_id": target_conversation_id,
            "rebound_from_conversation_id": rebound_from,
            "restored_to": str(dest_db),
            "manifest_verified": manifest_verified,
            "safety_backup_path": safety_backup_path,
            "health": health,
        }

    @staticmethod
    def _format_thread(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "thread_id": row["thread_id"],
            "thread_kind": row["thread_kind"],
            "title": row["title"],
            "description": row["description"],
            "related_entity_ids": _loads(row["related_entity_ids_json"], []),
            "priority": row["priority"],
            "due_trigger": row["due_trigger"],
            "status": row["status"],
            "created_at_revision": row["created_at_revision"],
            "updated_at_revision": row["updated_at_revision"],
        }


def _cli_main(argv: list[str] | None = None) -> int:
    """Minimal stdlib maintenance CLI for PC & Mobile: health / backup / restore."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m sim_engine.db",
        description="SimWorld SQLite maintenance utilities (health / backup / restore).",
    )
    parser.add_argument("--worlds-dir", default=None, help="Directory holding *.db world files.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_h = sub.add_parser("health", help="Read-only DB health & FTS5 parity check.")
    p_h.add_argument("conversation_id", help="Conversation/world session ID.")

    p_b = sub.add_parser("backup", help="Create WAL-safe online backup + SHA-256 manifest.")
    p_b.add_argument("conversation_id", help="Conversation/world session ID.")
    p_b.add_argument("--output", default=None, help="Optional output .db path.")

    p_r = sub.add_parser("restore", help="Restore a verified backup .db into a session ID.")
    p_r.add_argument("input_path", help="Path to backup .db file.")
    p_r.add_argument("conversation_id", help="Target conversation/world session ID.")
    p_r.add_argument("--manifest", default=None, help="Optional manifest JSON path.")
    p_r.add_argument("--no-safety-backup", action="store_true")

    args = parser.parse_args(argv)
    db = SimEngineDB(worlds_dir=Path(args.worlds_dir) if args.worlds_dir else None)
    try:
        if args.cmd == "health":
            res = db.check_world_health(conversation_id=args.conversation_id)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("healthy") else 2
        if args.cmd == "backup":
            res = db.backup_world(
                conversation_id=args.conversation_id,
                output_path=args.output,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "restore":
            res = db.restore_world(
                input_path=args.input_path,
                target_conversation_id=args.conversation_id,
                manifest_path=args.manifest,
                no_safety_backup=bool(args.no_safety_backup),
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
    except SimEngineError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2))
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(_cli_main())
