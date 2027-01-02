"""Pure Python stdlib MCP Server over stdio (newline-delimited JSON-RPC 2.0).

Protocol guarantees:
- Communicates exclusively over UTF-8 stdin/stdout using newline-delimited JSON-RPC 2.0.
- All diagnostics and error logs go strictly to stderr; stdout NEVER receives non-JSON-RPC output.
- Supports: `initialize` (echoing client's `protocolVersion`), `notifications/initialized`,
  `ping`, `tools/list`, and `tools/call`.
- Exposes exactly 7 clean tools:
  1. `init_sim_session`
  2. `load_turn_context`
  3. `commit_sim_turn`
  4. `apply_outchat_command`
  5. `rollback_to_revision`
  6. `search_world_records`
  7. `inspect_revision_history`
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any, BinaryIO

# Support both `python -m sim_engine.mcp_server` and `python sim_engine/mcp_server.py`
if __package__ in (None, ""):
    _REPO_ROOT = str(Path(__file__).resolve().parent.parent)
    if _REPO_ROOT not in sys.path:
        sys.path.insert(0, _REPO_ROOT)

from sim_engine.db import (
    DEFAULT_MEMORIES_PER_ENTITY_LIMIT,
    DEFAULT_WORLDS_DIR,
    VALID_ACQUISITION_BASES,
    VALID_CAUSE_SOURCES,
    VALID_DETACH_RETURN_MODES,
    VALID_EPISTEMIC_STATUSES,
    VALID_EVENT_VISIBILITY_SCOPES,
    VALID_INIT_SESSION_MODES,
    VALID_ITEM_OPERATIONS,
    VALID_MEMORY_VISIBILITIES,
    VALID_OPERATIONAL_STATES,
    VALID_OUTCHAT_COMMANDS,
    VALID_PERMISSION_ACTIONS,
    VALID_PERMISSION_LAYERS,
    VALID_PERMISSION_STATUSES,
    VALID_POSSESSION_MODES,
    VALID_RECORD_TYPES,
    VALID_RULE_ACTIONS,
    VALID_RULE_KINDS,
    VALID_RULE_STATUSES,
    VALID_SESSION_MODES,
    VALID_THREAD_KINDS,
    VALID_THREAD_STATUSES,
    SimEngineDB,
    SimEngineError,
)

SERVER_NAME = "simworld-engine"
SERVER_VERSION = "0.1.0"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"


def _entity_schema(*, require_name: bool = False) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "entity_id": {
                "type": "string",
                "description": "Entity ID (optional on create; required when updating an existing entity).",
            },
            "name": {
                "type": "string",
                "description": "Display name of the entity (required when creating a new entity).",
            },
            "entity_kind": {
                "type": "string",
                "description": "Entity kind (default 'biological'; e.g. 'biological', 'machine', 'consciousness', 'concept', 'organization').",
            },
            "parent_identity_id": {
                "type": "string",
                "description": "Optional parent entity_id for split/nested identities.",
            },
            "status": {
                "type": "string",
                "description": "Entity status (default 'active').",
            },
            "location_ref": {
                "type": "string",
                "description": "Current location reference key (default '').",
            },
            "state": {
                "type": "object",
                "description": "Full state JSON object replacing the entity's current state (for an empty vessel intended for T4 possession, set {'is_empty_vessel': true} so detaching collapses it to status='inanimate').",
            },
            "state_patch": {
                "type": "object",
                "description": "Partial state JSON object shallow-merged into the entity's existing state.",
            },
            "state_json": {
                "type": "string",
                "description": "Optional JSON-serialized string alternative to 'state'.",
            },
        },
    }
    if require_name:
        schema["required"] = ["name"]
    return schema


def _rule_schema(*, for_sim: bool = False, for_init: bool = False) -> dict[str, Any]:
    allowed_kinds = (
        ["world_law", "amendment"] if for_sim else sorted(VALID_RULE_KINDS)
    )
    props: dict[str, Any] = {
        "rule_id": {
            "type": "string",
            "description": "Optional rule ID (auto-generated if omitted).",
        },
        "rule_key": {
            "type": "string",
            "description": "Stable logical key for rule versioning/superseding (e.g. 'law_gravity').",
        },
        "rule_version": {
            "type": "integer",
            "description": "Optional version number (auto-incremented when superseding an active rule with same rule_key).",
        },
        "priority_tier": {
            "type": "integer",
            "description": "Priority tier (lower number = higher priority; default 10 for outchat_premise, 100 otherwise).",
        },
        "rule_kind": {
            "type": "string",
            "enum": allowed_kinds,
            "description": (
                "Rule kind: 'world_law' or 'amendment' (Sim-chat cannot create 'outchat_premise')."
                if for_sim
                else "Rule kind: 'world_law' (default), 'amendment', or 'outchat_premise'."
            ),
        },
        "title": {
            "type": "string",
            "description": "Short human-readable rule title.",
        },
        "content": {
            "type": "string",
            "description": "Full rule text (required when creating a new rule).",
        },
        "scope": {
            "type": "object",
            "description": "Optional scope JSON object (e.g. {'domain': 'physics', 'location': 'tower'}).",
        },
        "scope_json": {
            "type": "string",
            "description": "Optional JSON-serialized string alternative to 'scope'.",
        },
        "status": {
            "type": "string",
            "enum": sorted(VALID_RULE_STATUSES),
            "description": "Rule status (default 'active').",
        },
        "supersedes_rule_id": {
            "type": "string",
            "description": "Optional existing rule_id explicitly superseded by this rule.",
        },
    }
    if not for_init:
        props["action"] = {
            "type": "string",
            "enum": sorted(VALID_RULE_ACTIONS),
            "description": "Action: 'upsert' (default) or 'revoke' (requires rule_id or rule_key).",
        }
    if for_sim:
        props["permission_id"] = {
            "type": "string",
            "description": "Optional per-rule permission_id (must have effective_layer='sim_reality_edit_granted'); overrides turn permission_id.",
        }
        props["actor_entity_id"] = {
            "type": "string",
            "description": "Optional actor entity_id exercising the permission; overrides turn actor_entity_id.",
        }
        props["domain"] = {
            "type": "string",
            "description": "Optional domain checked against permission.domain_scope.",
        }
        props["premise_override_basis"] = {
            "type": "string",
            "description": "Required ONLY when an Out-chat-granted sim_reality_edit_granted permission lawfully overrides an older outchat_premise (or sets priority_tier<=10) per §5; explain why the permission covers it.",
        }
        props["world_mechanism_basis"] = {
            "type": "string",
            "description": "Optional in-world mechanism justification (§11-§12) when updating a rule explicitly marked scope.origin='inferred_default' without needing sim_reality_edit_granted.",
        }
    schema: dict[str, Any] = {
        "type": "object",
        "properties": props,
    }
    if for_init:
        schema["required"] = ["content"]
    return schema


def _item_schema(
    *, require_name: bool = False, allow_operation: bool = False
) -> dict[str, Any]:
    props: dict[str, Any] = {
        "item_id": {
            "type": "string",
            "description": "Item ID (optional on create; required when updating or using an existing item).",
        },
        "name": {
            "type": "string",
            "description": "Item name (required when creating a new item).",
        },
        "item_kind": {
            "type": "string",
            "description": "Item category (default 'object'; e.g. 'object', 'key', 'weapon', 'resource').",
        },
        "owner_or_holder": {
            "type": "string",
            "description": "Entity ID or holder currently possessing the item.",
        },
        "location_ref": {
            "type": "string",
            "description": "Location reference key where the item resides.",
        },
        "operational_state": {
            "type": "string",
            "enum": sorted(VALID_OPERATIONAL_STATES),
            "description": "Canonical operational state ('operational', 'damaged', 'broken', 'depleted', 'sealed', 'disabled', 'deleted'; custom flavor goes in properties/access_conditions).",
        },
        "quantity": {
            "type": "number",
            "description": "Item quantity (default 1.0).",
        },
        "access_conditions": {
            "type": "string",
            "description": "Optional access conditions text.",
        },
        "cost_or_depletion": {
            "type": "string",
            "description": "Optional usage cost or depletion rule text.",
        },
        "properties": {
            "type": "object",
            "description": "Freeform JSON properties object for the item.",
        },
        "properties_json": {
            "type": "string",
            "description": "Optional JSON-serialized string alternative to 'properties'.",
        },
        "acquisition_basis": {
            "type": "string",
            "enum": sorted(VALID_ACQUISITION_BASES),
            "description": "REQUIRED when creating a new item, repairing/restoring/unsealing a damaged/broken/depleted/disabled/sealed item, or increasing item quantity in Sim-chat: 'crafted_or_manifested', 'world_consequence', 'neutral_minor_detail', or 'outchat_premise'. Before creating/repairing/restoring/increasing, self-check whether the character's actual capabilities/state/world laws genuinely allow it (never indulge or invent unowned items; see luat_nen_goc.txt#L349-L375).",
        },
        "acquisition_reason": {
            "type": "string",
            "description": "REQUIRED (non-empty) alongside acquisition_basis when creating/restoring an item in Sim-chat: concise justification grounded in the character's real capabilities, state, or prior events (if implausible, do not create the item — narrate failure/empty inventory instead).",
        },
        "access_basis": {
            "type": "string",
            "description": "REQUIRED when transferring/picking up or using an item across distinct known locations in Sim-chat (e.g. spatial ring, teleportation, summoned weapon; self-check character capabilities first).",
        },
    }
    if allow_operation:
        props["operation"] = {
            "type": "string",
            "enum": sorted(VALID_ITEM_OPERATIONS),
            "description": "Operation: 'upsert' (default), 'use', or 'consume'.",
        }
        props["consume_quantity"] = {
            "type": "number",
            "description": "Quantity to consume when operation is 'use'/'consume' (non-negative).",
        }
        props["new_operational_state"] = {
            "type": "string",
            "enum": sorted(VALID_OPERATIONAL_STATES),
            "description": "Optional new operational_state after using/consuming the item.",
        }
        props["override_reason"] = {
            "type": "string",
            "description": "Optional reason for non-consumptive physical reuse of a broken/depleted/sealed object (with consume_quantity=0).",
        }
    schema: dict[str, Any] = {
        "type": "object",
        "properties": props,
    }
    if require_name:
        schema["required"] = ["name"]
    return schema


def _item_usage_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "item_id": {
                "type": "string",
                "description": "Existing item_id to use or consume (required).",
            },
            "consume_quantity": {
                "type": "number",
                "description": "Amount to subtract from quantity (default 0; auto-sets operational_state='depleted' when reaching 0).",
            },
            "quantity": {
                "type": "number",
                "description": "Alias for consume_quantity.",
            },
            "new_operational_state": {
                "type": "string",
                "enum": sorted(VALID_OPERATIONAL_STATES),
                "description": "Optional explicit operational_state after use (e.g. 'damaged', 'broken', 'depleted').",
            },
            "override_reason": {
                "type": "string",
                "description": "Optional reason for non-consumptive physical reuse of a broken/depleted/sealed object (requires consume_quantity=0).",
            },
            "access_basis": {
                "type": "string",
                "description": "Optional in-world basis when accessing an item at a different location or holder (e.g. remote summoning).",
            },
        },
        "required": ["item_id"],
    }


def _sim_permission_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": sorted(VALID_PERMISSION_ACTIONS),
                "description": "Action: 'grant'/'upsert' (default), 'revoke', or 'expire'.",
            },
            "permission_id": {
                "type": "string",
                "description": "Optional permission ID (required when revoking/expiring).",
            },
            "holder_entity_id": {
                "type": "string",
                "description": "Active entity_id receiving the evolved in-world ability/permission.",
            },
            "target_scope": {"type": "string"},
            "domain_scope": {"type": "string"},
            "conditions": {"type": "string"},
            "limits": {"type": "string"},
            "effective_layer": {
                "type": "string",
                "enum": ["sim_only"],
                "description": "Restricted strictly to 'sim_only' in Sim-chat (higher layers require Out-chat).",
            },
            "status": {
                "type": "string",
                "enum": sorted(VALID_PERMISSION_STATUSES),
            },
        },
    }


def _memory_update_schema() -> dict[str, Any]:
    schema = _memory_schema()
    schema["required"] = ["memory_id"]
    schema["properties"]["memory_id"]["description"] = (
        "Existing memory_id to edit, mark refuted, or erase from mind/reality (required)."
    )
    schema["properties"]["erased"] = {
        "type": "boolean",
        "description": "Set true to erase/hide this memory cleanly from mind/reality (e.g. mind-wipe or ontological erasure; rollback-safe, does not trigger fake T4 alerts). Set false with 'alteration_reason' to restore a Sim-chat-erased normal memory (Out-chat-erased or T3 implanted memories require sim_reality_edit_granted).",
    }
    schema["properties"]["alteration_reason"] = {
        "type": "string",
        "description": "Required alongside an Out-chat-granted sim_reality_edit_granted permission when altering/erasing a T3 implanted memory in Sim-chat (natural Sim-chat powers cannot alter T3 implanted memories).",
    }
    schema["properties"]["permission_id"] = {
        "type": "string",
        "description": "Optional per-memory sim_reality_edit_granted permission_id when altering/erasing a T3 implanted memory in Sim-chat; overrides turn permission_id.",
    }
    schema["properties"]["actor_entity_id"] = {
        "type": "string",
        "description": "Optional actor entity_id exercising the permission on a T3 implanted memory; overrides turn actor_entity_id.",
    }
    return schema


def _memory_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "memory_id": {
                "type": "string",
                "description": "Optional memory ID (auto-generated if omitted).",
            },
            "owner_entity_id": {
                "type": "string",
                "description": "Active entity_id who holds this memory/knowledge (required; strictly isolated per owner).",
            },
            "record_type": {
                "type": "string",
                "enum": sorted(VALID_RECORD_TYPES),
                "description": "Record type: 'memory' (default) or 'knowledge'.",
            },
            "content": {
                "type": "string",
                "description": "Non-empty memory or knowledge content (required).",
            },
            "epistemic_status": {
                "type": "string",
                "enum": sorted(VALID_EPISTEMIC_STATUSES),
                "description": "Objective verification level of the source (§10): 'confirmed' (default), 'unverified', 'inferred', 'unknown', or 'refuted'. This is NOT the character's subjective conviction — deduce whether the character firmly believes or doubts an unverified/inferred memory from their personality and write that conviction in 'content' (and optional tags e.g. ['convinced'] or ['skeptical']).",
            },
            "source_basis": {
                "type": "string",
                "description": "REQUIRED (non-empty) for new memories in Sim-chat: how the entity actually acquired this record (e.g. 'direct_experience', 'told_by:<entity>', 'read_document', 'inferred_from_clues', 'rumor', 'partial_overhear', 'telepathy'). Rumors/hearsay/partial overhearing/inferences CANNOT use epistemic_status='confirmed' (use 'unverified'/'inferred' and express subjective conviction in 'content'/tags; §10, luat_nen_goc.txt#L268-L294).",
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional list of string tags (e.g. ['meta'], ['secret']).",
            },
            "visibility_status": {
                "type": "string",
                "enum": sorted(VALID_MEMORY_VISIBILITIES),
                "description": "Visibility status (default 'active'; non-active system states are reserved for Out-chat T4 detach/rollback).",
            },
            "paradox_visible_to": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional list of entity_ids with paradox read access (reserved for Out-chat rollback_to_revision).",
            },
        },
        "required": ["owner_entity_id", "content"],
    }


def _relationship_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "relationship_id": {
                "type": "string",
                "description": "Relationship ID (optional on create; required when editing an existing relationship).",
            },
            "from_entity_id": {
                "type": "string",
                "description": "Source active entity_id (required when creating).",
            },
            "to_entity_id": {
                "type": "string",
                "description": "Target active entity_id (required when creating).",
            },
            "relation_type": {
                "type": "string",
                "description": "Relationship type label (required when creating; e.g. 'ally', 'rival', 'mentor').",
            },
            "strength": {
                "type": "number",
                "description": "Optional numeric strength score.",
            },
            "details": {
                "type": "object",
                "description": "Optional freeform JSON object with relationship details.",
            },
            "details_json": {
                "type": "string",
                "description": "Optional JSON-serialized string alternative to 'details'.",
            },
            "status": {
                "type": "string",
                "description": "Relationship status (default 'active').",
            },
        },
    }


def _event_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "event_id": {
                "type": "string",
                "description": "Optional event ID (auto-generated if omitted).",
            },
            "event_type": {
                "type": "string",
                "description": "Event category (default 'action').",
            },
            "summary": {
                "type": "string",
                "description": "Non-empty summary of what happened (required).",
            },
            "details": {
                "type": "object",
                "description": "Optional structured JSON details of the event (e.g. optional 'world_time' for linear-time continuity).",
            },
            "details_json": {
                "type": "string",
                "description": "Optional JSON-serialized string alternative to 'details'.",
            },
            "actor_entity_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "List of entity_ids involved as actors in this event.",
            },
            "location_ref": {
                "type": "string",
                "description": "Location reference key where the event occurred.",
            },
            "cause_source": {
                "type": "string",
                "enum": sorted(VALID_CAUSE_SOURCES),
                "description": "Cause source: 'sim_action' (default in Sim-chat), 'world_law', 'logical_consequence', or 'outchat' (Out-chat only; rejected in commit_sim_turn).",
            },
            "visibility_scope": {
                "type": "string",
                "enum": sorted(VALID_EVENT_VISIBILITY_SCOPES),
                "description": "Event visibility scope (§10): 'colocated' (default: start-of-turn entities at location_ref ∪ actors ∪ witness_entity_ids), 'witnesses_only' (strictly actors ∪ witness_entity_ids, excluding unaware/sleeping bystanders), 'public' (visible to all), or 'outchat_only' (Out-chat only).",
            },
            "witness_entity_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional extra entity_ids who clearly witnessed/heard the FULL event (e.g. clearly heard everything, camera, telepathy), or sole witnesses when visibility_scope='witnesses_only'. IMPORTANT: If an entity only partially overheard or misheard (e.g. outside a closed door), do NOT put them here (it would expose the full event verbatim); record ONLY the fragment/misunderstanding they actually perceived in their own 'memories' entry instead.",
            },
        },
        "required": ["summary"],
    }


def _thread_schema(*, require_title: bool = False, for_sim: bool = False) -> dict[str, Any]:
    props: dict[str, Any] = {
        "thread_id": {
            "type": "string",
            "description": "Thread ID (optional on create; required when updating an existing thread).",
        },
        "thread_kind": {
            "type": "string",
            "enum": sorted(VALID_THREAD_KINDS),
            "description": "Thread kind: 'pending_consequence' (default), 'entity_plan', or 'outchat_premise'.",
        },
        "title": {
            "type": "string",
            "description": "Short thread title (required when creating a new thread).",
        },
        "description": {
            "type": "string",
            "description": "Detailed thread description.",
        },
        "related_entity_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Entity IDs linked to this thread.",
        },
        "priority": {
            "type": "integer",
            "description": "Thread priority (lower = higher priority; default 50).",
        },
        "due_trigger": {
            "type": "string",
            "description": "Condition or time trigger when this thread fires.",
        },
        "status": {
            "type": "string",
            "enum": sorted(VALID_THREAD_STATUSES),
            "description": "Thread status: 'active' (default), 'resolved', or 'pruned'.",
        },
    }
    if for_sim:
        props["premise_override_basis"] = {
            "type": "string",
            "description": "Required ONLY when pruning an outchat_premise thread in Sim-chat under an Out-chat-granted sim_reality_edit_granted permission.",
        }
        props["permission_id"] = {
            "type": "string",
            "description": "Optional per-thread sim_reality_edit_granted permission_id when overriding an outchat_premise thread.",
        }
        props["actor_entity_id"] = {
            "type": "string",
            "description": "Optional actor entity_id exercising the permission.",
        }
    schema: dict[str, Any] = {
        "type": "object",
        "properties": props,
    }
    if require_title:
        schema["required"] = ["title"]
    return schema


def _outchat_payload_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "description": (
            "Command payload (unknown keys & empty no-ops rejected). "
            "start_possession: {host_entity_id, possession_mode?: T1..T4 (default T1), implanted_memories?: [...], session_meta?}; "
            "detach_possession: {return_mode?: observer|admin ('admin' = no in-world presence; Out-chat (...) always stays active in parallel), preserve_vessel_state?, session_meta?}; "
            "set_session_state: {mode: admin|observer|possessing ('admin' = no in-world presence; Out-chat (...) always stays active in parallel across all modes), host_entity_id?, possession_mode?, session_meta?}; "
            "update_world: {world_name?, description?, ontology_schema?, ontology_patch?, metadata?, metadata_patch?, replace_ontology?, replace_metadata?}; "
            "set_world_ontology: {ontology_schema or ontology_patch, world_name?, description?, metadata?, replace_ontology?}; "
            "reset_world: {confirm: true, world_name?, description?, ontology_schema?, metadata?}; "
            "create_entity/upsert_entity/edit_entity: {entity_id?, name, entity_kind?, parent_identity_id?, status?, location_ref?, state? (use is_empty_vessel:true for T4 empty vessels), state_patch?}; "
            "delete_entity: {entity_id}; "
            "upsert_rule/set_rule/amend_rule: {rule_key?, rule_id?, rule_kind?, title?, content, priority_tier?, scope?, supersedes_rule_id?}; "
            "revoke_rule: {rule_id or rule_key}; "
            "set_outchat_premise: {rule_key?, title?, content, create_thread?, priority?}; "
            "grant_permission: {holder_entity_id (or 'observer'), permission_id?, target_scope?, domain_scope?, conditions?, limits?, effective_layer?, can_unlock_outchat_locks? (bool, default false; set true ONLY if this permission may permanently unlock Out-chat locked_axes/locked_outchat into inferred_defaults in Sim-chat)}; "
            "revoke_permission: {permission_id}; "
            "create_item/upsert_item/edit_item: {item_id?, name, item_kind?, owner_or_holder?, location_ref?, operational_state?, quantity?, access_conditions?, cost_or_depletion?, properties?}; "
            "delete_item: {item_id}; "
            "upsert_relationship/edit_relationship: {relationship_id?, from_entity_id, to_entity_id, relation_type, strength?, details?, status?}; "
            "add_memory: {owner_entity_id, content, record_type?, epistemic_status?, source_basis?, tags?, memory_id?}; "
            "edit_memory/refute_memory/delete_memory: {memory_id, content?, epistemic_status?, erased?, tags?, source_basis?}; "
            "record_event: {summary, event_type?, details?, actor_entity_ids?, location_ref?, cause_source?}; "
            "upsert_thread/add_thread: {title, thread_id?, thread_kind?, description?, related_entity_ids?, priority?, due_trigger?, status?}; "
            "batch_update: any mix of world keys, session_state, and *_updates/permissions/relationships/memories/events arrays."
        ),
        "properties": {
            # Session & possession
            "host_entity_id": {"type": "string"},
            "possession_mode": {"type": "string", "enum": sorted(VALID_POSSESSION_MODES)},
            "return_mode": {"type": "string", "enum": sorted(VALID_DETACH_RETURN_MODES)},
            "mode": {"type": "string", "enum": sorted(VALID_SESSION_MODES)},
            "session_meta": {"type": "object"},
            "implanted_memories": {"type": "array", "items": {"type": "object"}},
            "preserve_vessel_state": {"type": "boolean"},
            "session_state": {
                "type": "object",
                "description": "{mode, host_entity_id?, possession_mode?, session_meta?}.",
            },
            # World
            "world_name": {"type": "string"},
            "description": {"type": "string"},
            "ontology_schema": {"type": "object"},
            "ontology_patch": {"type": "object"},
            "metadata": {"type": "object"},
            "metadata_patch": {"type": "object"},
            "replace_ontology": {"type": "boolean"},
            "replace_metadata": {"type": "boolean"},
            "confirm": {"type": "boolean"},
            # Entity & Item
            "entity_id": {"type": "string"},
            "name": {"type": "string"},
            "entity_kind": {"type": "string"},
            "parent_identity_id": {"type": "string"},
            "location_ref": {"type": "string"},
            "state": {"type": "object"},
            "state_patch": {"type": "object"},
            "item_id": {"type": "string"},
            "item_kind": {"type": "string"},
            "owner_or_holder": {"type": "string"},
            "operational_state": {
                "type": "string",
                "enum": sorted(VALID_OPERATIONAL_STATES),
            },
            "quantity": {"type": "number"},
            "access_conditions": {"type": "string"},
            "cost_or_depletion": {"type": "string"},
            "properties": {"type": "object"},
            "acquisition_basis": {
                "type": "string",
                "enum": sorted(VALID_ACQUISITION_BASES),
            },
            "acquisition_reason": {"type": "string"},
            # Rule & Premise
            "rule_id": {"type": "string"},
            "rule_key": {"type": "string"},
            "rule_version": {"type": "integer"},
            "priority_tier": {"type": "integer"},
            "rule_kind": {"type": "string", "enum": sorted(VALID_RULE_KINDS)},
            "title": {"type": "string"},
            "content": {"type": "string"},
            "scope": {"type": "object"},
            "supersedes_rule_id": {"type": "string"},
            "create_thread": {"type": "boolean"},
            "priority": {"type": "integer"},
            # Permission
            "permission_id": {"type": "string"},
            "holder_entity_id": {"type": "string"},
            "target_scope": {"type": "string"},
            "domain_scope": {"type": "string"},
            "conditions": {"type": "string"},
            "limits": {"type": "string"},
            "effective_layer": {"type": "string", "enum": sorted(VALID_PERMISSION_LAYERS)},
            "can_unlock_outchat_locks": {
                "type": "boolean",
                "description": "Optional Out-chat-only flag (default false): set true ONLY when explicitly authorizing a sim_reality_edit_granted holder to unlock Out-chat locked_axes / downgrade locked_outchat rules to inferred_default in Sim-chat (within their domain_scope).",
            },
            # Relationship / Memory / Event / Thread
            "relationship_id": {"type": "string"},
            "from_entity_id": {"type": "string"},
            "to_entity_id": {"type": "string"},
            "relation_type": {"type": "string"},
            "strength": {"type": "number"},
            "details": {"type": "object"},
            "memory_id": {"type": "string"},
            "owner_entity_id": {"type": "string"},
            "record_type": {"type": "string", "enum": sorted(VALID_RECORD_TYPES)},
            "epistemic_status": {"type": "string", "enum": sorted(VALID_EPISTEMIC_STATUSES)},
            "source_basis": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "visibility_status": {"type": "string", "enum": sorted(VALID_MEMORY_VISIBILITIES)},
            "paradox_visible_to": {"type": "array", "items": {"type": "string"}},
            "erased": {"type": "boolean"},
            "alteration_reason": {"type": "string"},
            "event_id": {"type": "string"},
            "event_type": {"type": "string"},
            "summary": {"type": "string"},
            "visibility_scope": {
                "type": "string",
                "enum": sorted(VALID_EVENT_VISIBILITY_SCOPES),
            },
            "witness_entity_ids": {"type": "array", "items": {"type": "string"}},
            "actor_entity_ids": {"type": "array", "items": {"type": "string"}},
            "cause_source": {"type": "string", "enum": sorted(VALID_CAUSE_SOURCES)},
            "thread_id": {"type": "string"},
            "thread_kind": {"type": "string", "enum": sorted(VALID_THREAD_KINDS)},
            "related_entity_ids": {"type": "array", "items": {"type": "string"}},
            "due_trigger": {"type": "string"},
            "status": {"type": "string"},
            "action": {"type": "string"},
            # Batch arrays (for batch_update or multi-record commands)
            "entity_updates": {"type": "array", "items": {"type": "object"}},
            "rule_updates": {"type": "array", "items": {"type": "object"}},
            "permissions": {"type": "array", "items": {"type": "object"}},
            "item_updates": {"type": "array", "items": {"type": "object"}},
            "relationships": {"type": "array", "items": {"type": "object"}},
            "memories": {"type": "array", "items": {"type": "object"}},
            "events": {"type": "array", "items": {"type": "object"}},
            "thread_updates": {"type": "array", "items": {"type": "object"}},
        },
    }


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "init_sim_session",
        "description": (
            "Initialize or load the isolated SQLite world database (data/worlds/<conversation_id>.db) "
            "for a conversation with WAL + FTS5 schema, ontology schema, and root revision."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {
                    "type": "string",
                    "description": "Unique conversation identifier mapping 1-to-1 to a world .db file (pass 'auto' when PreToolUse hook injects the session UUID).",
                },
                "world_name": {
                    "type": "string",
                    "default": "Untitled World",
                    "description": "World name (default 'Untitled World').",
                },
                "description": {
                    "type": "string",
                    "default": "",
                    "description": "World summary/description (default '').",
                },
                "ontology_schema": {
                    "type": "object",
                    "description": "Optional ontology JSON object: put axis values at top level (space_model, time_model, causality_model, memory_model, identity_model, nonlinear) and list axis names as arrays in 'locked_axes' (user-locked) or 'inferred_defaults' (AI minimal defaults, §11) — e.g. {'time_model': 'linear', 'space_model': '3D', 'locked_axes': ['time_model'], 'inferred_defaults': ['space_model']}. Do NOT nest axis values inside locked_axes/inferred_defaults.",
                },
                "initial_mode": {
                    "type": "string",
                    "enum": sorted(VALID_INIT_SESSION_MODES),
                    "default": "admin",
                    "description": "Initial in-world presence: 'admin' (default: not yet attached to any in-world perspective; Out-chat (...) admin layer is ALWAYS active in parallel across every mode) or 'observer'. To enter possession, call apply_outchat_command(command_type='start_possession') after init.",
                },
                "snapshot_interval": {
                    "type": "integer",
                    "minimum": 1,
                    "default": 5,
                    "description": "Take a full world snapshot every N revisions (integer >= 1, default 5).",
                },
                "metadata": {
                    "type": "object",
                    "description": "Optional freeform world metadata (e.g. {'locations': {...}, 'world_time': 'Ngày 1'}).",
                },
                "initial_rules": {
                    "type": "array",
                    "items": _rule_schema(for_init=True),
                    "description": "Optional initial world_rules records (each requires 'content').",
                },
                "initial_entities": {
                    "type": "array",
                    "items": _entity_schema(require_name=True),
                    "description": "Optional initial entity records (each requires 'name').",
                },
                "initial_items": {
                    "type": "array",
                    "items": _item_schema(require_name=True),
                    "description": "Optional initial item and resource records (each requires 'name').",
                },
                "initial_threads": {
                    "type": "array",
                    "items": _thread_schema(require_title=True),
                    "description": "Optional initial active_threads records (each requires 'title').",
                },
            },
            "required": ["conversation_id"],
        },
    },
    {
        "name": "load_turn_context",
        "description": (
            "Load selective active-branch turn context for active_entity_ids with strict per-owner "
            "memory isolation, smart memory windowing (memories_per_entity_limit), neutral "
            "scene_continuity data, active_threads, and automatic active_rule_alerts (T3, T4, "
            "Out-chat premises, non-linear worlds, paradox memories)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {
                    "type": "string",
                    "description": "Conversation ID (pass 'auto' when PreToolUse hook injects the session UUID).",
                },
                "active_entity_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Entity IDs present in the current scene. In scene-scoped Sim-chat turns, ALWAYS pass the current scene's entity IDs so off-scene secret events, scene_continuity, and entity-specific threads are strictly filtered (preventing leakage). Omit ONLY for full-world Observer or Out-chat panoramic views.",
                },
                "recent_events_limit": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 20,
                    "description": "Maximum number of recent active-branch events to return (integer >= 0, default 20).",
                },
                "include_inactive_rules": {
                    "type": "boolean",
                    "default": False,
                    "description": "Whether to include superseded/revoked world_rules in addition to active rules (default false).",
                },
                "memories_per_entity_limit": {
                    "type": "integer",
                    "minimum": 0,
                    "default": DEFAULT_MEMORIES_PER_ENTITY_LIMIT,
                    "description": (
                        "Maximum active memories returned per entity (integer >= 0, default 40). "
                        "Retains pinned core/foundational memories, newest records, and confirmed facts; "
                        "omitted counts appear in memories_truncated_counts."
                    ),
                },
            },
            "required": ["conversation_id"],
        },
    },
    {
        "name": "commit_sim_turn",
        "description": (
            "Atomically commit a Sim-chat turn as a child of expected_parent_revision. Enforces "
            "optimistic revision locking, strict key validation (unknown keys are rejected), "
            "sim_reality_edit_granted permission gating for world_rules, T3 prohibition on "
            "Out-chat execution, and item existence/operational_state checks."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {
                    "type": "string",
                    "description": "Conversation ID (pass 'auto' when PreToolUse hook injects the session UUID).",
                },
                "expected_parent_revision": {
                    "type": "string",
                    "description": "Exact current active_head_revision_id from load_turn_context (optimistic lock; required).",
                },
                "summary": {
                    "type": "string",
                    "default": "",
                    "description": "Concise human-readable summary of this Sim-chat turn.",
                },
                "actor_entity_id": {
                    "type": "string",
                    "description": "Primary acting entity_id for this turn (used for T3 guardrail and permission holder checks).",
                },
                "permission_id": {
                    "type": "string",
                    "description": "Active permission_id with effective_layer='sim_reality_edit_granted' when modifying locked world_rules/ontology or T3 implanted memories.",
                },
                "world_mechanism_basis": {
                    "type": "string",
                    "description": "Optional in-world mechanism justification (§11-§12) allowing natural Sim-chat powers to evolve AI-inferred open ontology axes ('inferred_defaults'/'minimal_default') or 'inferred_default' rules without altering Out-chat locked axes/rules. Self-check from the character's real capabilities/realm and world laws whether they can genuinely alter this axis/rule (do NOT indulge the user; see luat_nen_goc.txt#L297-L346).",
                },
                "executes_outchat_command": {
                    "type": "boolean",
                    "default": False,
                    "description": "Guardrail flag only — ALWAYS leave false in Sim-chat (setting true is rejected; use apply_outchat_command for Out-chat).",
                },
                "outchat_commands": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Guardrail trap only — ALWAYS omit in Sim-chat (non-empty list is rejected; use apply_outchat_command for Out-chat).",
                },
                "world_time": {
                    "type": "string",
                    "description": "Optional updated in-world clock string (e.g. 'Ngày 2', '2026-05-03') merged naturally into world metadata without touching outchat_audit_log.",
                },
                "world_metadata_patch": {
                    "type": "object",
                    "description": "Optional shallow patch for natural in-world metadata updates (e.g. {'world_time': {'value': 3, 'unit': 'days'}, 'weather': 'rain'}).",
                },
                "ontology_patch": {
                    "type": "object",
                    "description": "Optional world ontology patch in Sim-chat (locked Out-chat axes strictly require active 'sim_reality_edit_granted' permission_id + matching actor_entity_id; inferred_defaults/minimal_default axes may evolve naturally with world_mechanism_basis per §11-§12).",
                },
                "entity_updates": {
                    "type": "array",
                    "items": _entity_schema(),
                    "description": "Entities to create (requires 'name') or update (requires 'entity_id' + at least one field such as location_ref, state_patch, state, status).",
                },
                "item_updates": {
                    "type": "array",
                    "items": _item_schema(allow_operation=True),
                    "description": "Items to create/update (operation='upsert'; creating a new item, restoring a broken/depleted/disabled item, or increasing quantity in Sim-chat REQUIRES both acquisition_basis + acquisition_reason after checking character capabilities per luat_nen_goc.txt#L349-L375) or use/consume.",
                },
                "item_usages": {
                    "type": "array",
                    "items": _item_usage_schema(),
                    "description": "Items used or consumed during this turn (verifies existence, operational_state, and quantity; supports override_reason for non-consumptive physical reuse).",
                },
                "item_consumptions": {
                    "type": "array",
                    "items": _item_usage_schema(),
                    "description": "Alias for item_usages; combined with item_usages for consumption checks.",
                },
                "memories": {
                    "type": "array",
                    "items": _memory_schema(),
                    "description": "New per-owner memories/knowledge gained this turn (each requires 'owner_entity_id' and 'content'). Record ONLY knowledge this entity plausibly gained via direct experience, hearing, inference, or real mind-reading/memory-stealing powers (§10, luat_nen_goc.txt#L268-L294 — never leak another entity's secret).",
                },
                "memory_updates": {
                    "type": "array",
                    "items": _memory_update_schema(),
                    "description": "Existing memories to edit, refute, or erase (erased=true + alteration_reason). Syncs FTS5 & T2 logs; Sim-chat cannot reassign owner_entity_id (create a new memory on the recipient instead), alter system visibility_status, or restore already-erased/T3-implanted memories without Out-chat-granted sim_reality_edit_granted permission.",
                },
                "relationships": {
                    "type": "array",
                    "items": _relationship_schema(),
                    "description": "Relationships to create (requires from_entity_id, to_entity_id, relation_type) or update (requires relationship_id + fields).",
                },
                "events": {
                    "type": "array",
                    "items": _event_schema(),
                    "description": "In-world events occurring this turn (each requires 'summary'; use actor_entity_ids, location_ref, cause_source).",
                },
                "thread_updates": {
                    "type": "array",
                    "items": _thread_schema(for_sim=True),
                    "description": "Active threads to create (requires 'title') or update/resolve (requires 'thread_id' + fields).",
                },
                "rule_updates": {
                    "type": "array",
                    "items": _rule_schema(for_sim=True),
                    "description": "World rule edits in Sim-chat (strictly requires active 'sim_reality_edit_granted' permission_id + matching actor_entity_id; overriding an outchat_premise also requires premise_override_basis).",
                },
                "permission_updates": {
                    "type": "array",
                    "items": _sim_permission_schema(),
                    "description": "Optional 'sim_only' permissions learned/evolved via established world mechanisms (§12); higher layers are rejected.",
                },
            },
            "required": ["conversation_id", "expected_parent_revision"],
        },
    },
    {
        "name": "apply_outchat_command",
        "description": (
            "Apply an authoritative Out-chat command with immutable outchat_audit_log recording, "
            "automatic T3 implanted_meta_cutoff_revision freezing, and automatic T4 detach memory "
            "erasure (erased_by_T4_detach) preserving physical items and consequences. Rejects "
            "invalid command_type, unknown payload keys, and silent no-op payloads without creating "
            "an empty revision."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {
                    "type": "string",
                    "description": "Conversation ID (pass 'auto' when PreToolUse hook injects the session UUID).",
                },
                "command_type": {
                    "type": "string",
                    "enum": sorted(VALID_OUTCHAT_COMMANDS),
                    "description": (
                        "Authoritative Out-chat command name. "
                        "Session/Possession: 'start_possession' (T1-T4; default T1; supports implanted_memories for T3), 'detach_possession', 'set_session_state'. "
                        "World: 'update_world', 'set_world_ontology', 'reset_world'. "
                        "Entities: 'create_entity', 'upsert_entity', 'edit_entity', 'delete_entity'. "
                        "Rules: 'upsert_rule', 'set_rule', 'amend_rule', 'revoke_rule', 'set_outchat_premise'. "
                        "Permissions: 'grant_permission' (holder_entity_id or 'observer'), 'revoke_permission'. "
                        "Items: 'create_item', 'upsert_item', 'edit_item', 'delete_item'. "
                        "Other: 'upsert_relationship', 'edit_relationship', 'add_memory', 'edit_memory', 'refute_memory', 'delete_memory', 'record_event', 'upsert_thread', 'add_thread', 'batch_update'."
                    ),
                },
                "payload": _outchat_payload_schema(),
                "expected_parent_revision": {
                    "type": "string",
                    "description": "Optional optimistic lock against current active_head_revision_id.",
                },
                "summary": {
                    "type": "string",
                    "default": "",
                    "description": "Human-readable summary recorded on the revision and outchat_audit_log.",
                },
            },
            "required": ["conversation_id", "command_type"],
        },
    },
    {
        "name": "rollback_to_revision",
        "description": (
            "Roll back active_head to target_revision_id, mark subsequent revisions as pruned_branch "
            "(hidden from Sim-chat and FTS5), log immutably in outchat_audit_log, and optionally "
            "grant selective pruned-memory visibility only to entities specified in paradox_grants."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {
                    "type": "string",
                    "description": "Conversation ID (pass 'auto' when PreToolUse hook injects the session UUID).",
                },
                "target_revision_id": {
                    "type": "string",
                    "description": "Target revision_id to restore as active_head_revision_id (use inspect_revision_history to find revision IDs).",
                },
                "reason": {
                    "type": "string",
                    "default": "",
                    "description": "Reason for rollback recorded in immutable outchat_audit_log.",
                },
                "paradox_grants": {
                    "type": "array",
                    "description": (
                        "Optional paradox memory grants allowing designated active entities to retain "
                        "visibility of pruned-branch memories after rollback. Unknown keys or invalid scope are rejected."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "entity_id": {
                                "type": "string",
                                "description": "Active target entity_id granted paradox visibility (required).",
                            },
                            "scope": {
                                "type": "string",
                                "enum": ["own_memories", "all_pruned"],
                                "description": "Grant scope: 'own_memories' (default) or 'all_pruned'.",
                            },
                            "memory_ids": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Optional list of specific pruned memory_ids to grant.",
                            },
                            "revision_ids": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Optional list of specific pruned revision_ids to include.",
                            },
                        },
                        "required": ["entity_id"],
                    },
                },
            },
            "required": ["conversation_id", "target_revision_id"],
        },
    },
    {
        "name": "search_world_records",
        "description": (
            "Full-text search (SQLite FTS5) over active-branch memories and events. Excludes "
            "pruned_branch and erased_by_T4_detach records; optionally searches authorized paradox "
            "memories for a specified owner_entity_id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {
                    "type": "string",
                    "description": "Conversation ID (pass 'auto' when PreToolUse hook injects the session UUID).",
                },
                "query": {
                    "type": "string",
                    "description": "Non-empty full-text search query.",
                },
                "record_scope": {
                    "type": "string",
                    "enum": ["all", "memories", "events"],
                    "default": "all",
                    "description": "Search scope: 'all' (default), 'memories', or 'events'.",
                },
                "owner_entity_id": {
                    "type": "string",
                    "description": "Single entity_id filter for BOTH memories AND event visibility (§10). In single-character scene lookups, pass the acting/inquiring entity_id; for multi-character scenes prefer owner_entity_ids (omit both ONLY for full-world Observer / Out-chat inspection; at least one owner is required when include_paradox=true).",
                },
                "owner_entity_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Scene-group list of entity_ids for multi-character Sim-chat lookups (§10): strictly restricts BOTH memories (grouped in memories_by_owner) AND event visibility to entities in this scene so off-scene secrets cannot leak.",
                },
                "include_paradox": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, also search paradox memories explicitly granted to owner_entity_id (requires owner_entity_id; default false).",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 20,
                    "description": "Maximum results per category (1-200, default 20).",
                },
            },
            "required": ["conversation_id", "query"],
        },
    },
    {
        "name": "inspect_revision_history",
        "description": (
            "Inspect the Git-like revision tree (active and pruned branches) and the immutable "
            "outchat_audit_log for a simulation world."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {
                    "type": "string",
                    "description": "Conversation ID (pass 'auto' when PreToolUse hook injects the session UUID).",
                },
                "include_pruned": {
                    "type": "boolean",
                    "default": True,
                    "description": "Include pruned_branch revisions in the returned tree (default true).",
                },
                "include_audit_log": {
                    "type": "boolean",
                    "default": True,
                    "description": "Include immutable outchat_audit_log entries (default true).",
                },
                "include_snapshots": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include full serialized snapshot objects on snapshot revisions (default false).",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 500,
                    "default": 50,
                    "description": "Maximum number of revisions to return (1-500, default 50).",
                },
            },
            "required": ["conversation_id"],
        },
    },
]

_TOOL_SCHEMAS = {t["name"]: t["inputSchema"] for t in TOOL_DEFINITIONS}
_TOOL_NAMES = frozenset(_TOOL_SCHEMAS.keys())


def _log_stderr(msg: str) -> None:
    sys.stderr.write(f"[simworld-mcp] {msg}\n")
    sys.stderr.flush()


class SimWorldMCPServer:
    """JSON-RPC 2.0 stdio server wrapping SimEngineDB."""

    def __init__(self, db: SimEngineDB | None = None) -> None:
        self.db = db or SimEngineDB()
        self.initialized = False

    def handle_message(self, raw_line: bytes) -> dict[str, Any] | None:
        text = raw_line.decode("utf-8", errors="replace").strip()
        if not text:
            return None
        try:
            request = json.loads(text)
        except json.JSONDecodeError as exc:
            return self._jsonrpc_error(None, -32700, f"Parse error: {exc}")

        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            req_id = request.get("id") if isinstance(request, dict) else None
            return self._jsonrpc_error(req_id, -32600, "Invalid JSON-RPC 2.0 Request.")

        method = request.get("method")
        if not isinstance(method, str) or not method:
            return self._jsonrpc_error(
                request.get("id"), -32600, "Request missing valid 'method'."
            )

        has_id = "id" in request
        req_id = request.get("id")
        params = request.get("params")
        if params is None:
            params = {}
        elif not isinstance(params, dict):
            if has_id:
                return self._jsonrpc_error(
                    req_id, -32602, "Request 'params' must be an object."
                )
            return None

        # Notifications (no id) never receive a JSON-RPC response
        if not has_id:
            if method == "notifications/initialized":
                self.initialized = True
            return None

        try:
            if method == "initialize":
                return self._handle_initialize(req_id, params)
            if method == "ping":
                return self._jsonrpc_result(req_id, {})
            if method == "tools/list":
                return self._jsonrpc_result(req_id, {"tools": TOOL_DEFINITIONS})
            if method == "tools/call":
                return self._handle_tools_call(req_id, params)
            return self._jsonrpc_error(req_id, -32601, f"Method not found: {method}")
        except Exception as exc:  # pragma: no cover - defensive catch
            _log_stderr(f"Unhandled error in method '{method}': {exc}\n{traceback.format_exc()}")
            return self._jsonrpc_error(req_id, -32603, f"Internal error: {exc}")

    def _handle_initialize(
        self, req_id: Any, params: dict[str, Any]
    ) -> dict[str, Any]:
        client_version = params.get("protocolVersion")
        negotiated_version = (
            client_version
            if isinstance(client_version, str) and client_version.strip()
            else DEFAULT_PROTOCOL_VERSION
        )
        return self._jsonrpc_result(
            req_id,
            {
                "protocolVersion": negotiated_version,
                "capabilities": {
                    "tools": {"listChanged": False},
                },
                "serverInfo": {
                    "name": SERVER_NAME,
                    "version": SERVER_VERSION,
                },
            },
        )

    def _handle_tools_call(
        self, req_id: Any, params: dict[str, Any]
    ) -> dict[str, Any]:
        tool_name = params.get("name")
        arguments = params.get("arguments")
        if not isinstance(tool_name, str) or tool_name not in _TOOL_NAMES:
            return self._jsonrpc_error(
                req_id, -32602, f"Unknown tool: {tool_name!r}"
            )
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return self._jsonrpc_error(
                req_id, -32602, "Tool 'arguments' must be a JSON object."
            )

        method = getattr(self.db, tool_name)
        try:
            result_data = method(**arguments)
        except SimEngineError as exc:
            err_payload = exc.to_dict()
            return self._jsonrpc_result(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(err_payload, ensure_ascii=False),
                        }
                    ],
                    "structuredContent": err_payload,
                    "isError": True,
                },
            )
        except ValueError as exc:
            err_payload = {
                "error_code": "VALIDATION_ERROR",
                "message": str(exc),
                "details": {},
            }
            return self._jsonrpc_result(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(err_payload, ensure_ascii=False),
                        }
                    ],
                    "structuredContent": err_payload,
                    "isError": True,
                },
            )
        except TypeError as exc:
            allowed_args = sorted(_TOOL_SCHEMAS[tool_name].get("properties", {}).keys())
            err_payload = {
                "error_code": "INVALID_ARGUMENTS",
                "message": (
                    f"Invalid arguments for tool '{tool_name}': {exc}. "
                    f"Allowed arguments: {allowed_args}."
                ),
                "details": {"allowed_arguments": allowed_args},
            }
            return self._jsonrpc_result(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(err_payload, ensure_ascii=False),
                        }
                    ],
                    "structuredContent": err_payload,
                    "isError": True,
                },
            )

        return self._jsonrpc_result(
            req_id,
            {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(result_data, ensure_ascii=False),
                    }
                ],
                "structuredContent": result_data,
                "isError": False,
            },
        )

    @staticmethod
    def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _jsonrpc_error(
        req_id: Any, code: int, message: str
    ) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }

    def serve_stdio(
        self,
        stdin_stream: BinaryIO | None = None,
        stdout_stream: BinaryIO | None = None,
    ) -> int:
        in_buf = stdin_stream or sys.stdin.buffer
        out_buf = stdout_stream or sys.stdout.buffer
        while True:
            line = in_buf.readline()
            if not line:
                break
            response = self.handle_message(line)
            if response is not None:
                encoded = (json.dumps(response, ensure_ascii=False) + "\n").encode(
                    "utf-8"
                )
                out_buf.write(encoded)
                out_buf.flush()
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="SimWorld pure-Python stdio MCP Server (JSON-RPC 2.0)."
    )
    parser.add_argument(
        "--worlds-dir",
        default=(
            os.environ.get("SIMWORLD_WORLDS_DIR")
            or os.environ.get("SIMWORLD_DATA_DIR")
            or str(DEFAULT_WORLDS_DIR)
        ),
        help="Directory where per-conversation SQLite .db files are stored.",
    )
    args = parser.parse_args(argv)
    db = SimEngineDB(worlds_dir=Path(args.worlds_dir))
    server = SimWorldMCPServer(db=db)
    return server.serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
