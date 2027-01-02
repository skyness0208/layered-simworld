# Layered SimWorld

> **Zero-dependency, SQLite-backed MCP engine for strict two-layer AI world simulation (`[Out-chat]` / `[Sim-chat]`) — built for Antigravity and compatible with any MCP stdio client (Claude Desktop, Claude Code, Cursor).**

**English** | [Tiếng Việt](./README.vi.md)

![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Zero Dependencies](https://img.shields.io/badge/Dependencies-0%20(Stdlib%20Only)-2ea44f)
![SQLite WAL + FTS5](https://img.shields.io/badge/Storage-SQLite%20WAL%20%2B%20FTS5-003B57?logo=sqlite&logoColor=white)
![MCP stdio](https://img.shields.io/badge/Protocol-MCP%20(JSON--RPC%202.0%20stdio)-6f42c1)
![Tests](https://img.shields.io/badge/Tests-67%20Unit%20%26%20E2E%20Passing-brightgreen)
![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)

---

## Why Layered SimWorld?

Long-running LLM roleplay and world simulations inevitably break down when state lives only in chat history: characters forget facts, leak each other's secrets, conjure items out of thin air, bypass world rules, or lose consistency after retcons.

**Layered SimWorld** moves the **Single Source of Truth** out of the chat window into an **isolated per-conversation SQLite database (`WAL + FTS5`)** enforced by hard ACID guardrails — with **zero external packages (`0 pip install`)**:

- **Strict Layer Separation & Co-Existing Out-chat Authority (`[Out-chat]` vs `[Sim-chat]`)**: Out-chat admin control `(...)` always co-exists alongside every in-world viewpoint (`admin` = not attached to an in-world viewpoint, `observer`, or `possessing` `T1`–`T4`), cleanly separated from in-world simulation turns (`Load → Reason → Commit → Narrate`).
  - **Locked Out-chat Axes vs. Open World Mechanisms (§5, §9, §11–§12)**: Explicitly locked ontology axes (`locked_axes`), world laws, `outchat_premise` rules (auto-synced with their companion threads and title-locked), and Out-chat `T3` implanted memories can ONLY be overridden in `[Sim-chat]` via an active Out-chat-granted `sim_reality_edit_granted` permission (with word-boundary domain matching, explicit `premise_override_basis` / `alteration_reason`, automatic **`sensitive_scope_warnings`** when granting broad powers, and explicit `can_unlock_outchat_locks=true` required to permanently unlock Out-chat locks). Open AI-inferred minimal defaults (`inferred_defaults` / `scope.origin="inferred_default"`) evolve naturally via `world_mechanism_basis` — including seamlessly in combo turns alongside a narrow top-level `permission_id` or mixed locked/open `ontology_patch` — while `[Sim-chat]` can never forge/downgrade `scope.origin`, confuse rule identifiers (`rule_id` vs `supersedes_rule_id` / `rule_key`), inject `_`-prefixed internal keys, spoof `observer` permissions/actors while possessing, or revive/act as `deleted` / `pruned_by_rollback` / phantom entities.
  - **Anti-Conjuring, 3-Phase Natural Ordering & Remote-Access Item Guardrails (§13, §15 & §17)**: Blocks using nonexistent, broken, sealed, or depleted items (and blocks repairing/restoring `damaged`/`broken`/`depleted`/`disabled`/`sealed` items via `item_usages`), enforces cross-location item usage, transfer, stored-item, and remote-destination guards without `access_basis` — while 3-phase natural ordering & multi-scene support smoothly allow same-turn *"craft/refill + use"*, *"use/hand over then leave room"*, and parallel scenes. Auto-syncs carried item locations when holders move (*"Theo người giữ"* on Atlas), rejects negative/`NaN`/`Infinity` quantities, phantom event actors, Sim-chat `deleted` status, or `deleted`/`pruned_by_rollback` holders, and requires BOTH `acquisition_basis` (4 canonical origins) AND non-empty `acquisition_reason` (with a neutral capability self-check & `rulebook_ref`) whenever `[Sim-chat]` creates a new item, repairs/restores/unseals a `damaged`/`broken`/`depleted`/`disabled`/`sealed` item, or increases an item's `quantity`.
- **Per-Entity Knowledge & Event/Scene Visibility Isolation (§10)**: Separates **World Truth** (`entities`, `items_and_resources`, `sim_events`) from **Actor Knowledge** (`memories_and_knowledge` strictly isolated by `owner_entity_id` with 5 objective source-verification statuses: `confirmed`, `unverified`, `inferred`, `unknown`, `refuted` — while subjective character conviction is deduced from personality and expressed in `content`/tags). Every new `[Sim-chat]` memory requires non-empty `source_basis`, rumors/hearsay/partial overhearing/inferences are rejected if marked `confirmed`, and erasing or downgrading `confirmed` memories requires `alteration_reason`. Events support `visibility_scope` (`colocated` default | `witnesses_only` | `public` | `outchat_only`) + `witness_entity_ids` (for full witnesses only — partial overhearing is stored strictly in a separate memory) so scene-scoped `load_turn_context(active_entity_ids=...)`, `scene_continuity`, non-premise `active_threads`, and scene-group `search_world_records(owner_entity_ids=[...])` never leak off-scene secrets. Blocks raw `owner_entity_id` swaps and reserved system/T4 erasure tags in `[Sim-chat]`, lets natural in-world magic restore Sim-chat-erased memories with `alteration_reason`, and strictly locks Out-chat-erased and `T3` implanted memories behind `sim_reality_edit_granted`.
- **Four Possession Modes (`T1`–`T4`) & Observer Authority Enforced in Code**:
  - `T1`: Immersive roleplay (in-character knowledge only; meta memories — including pruned meta paradox records — stay hidden).
  - `T2`: Transcendent observer entity carrying synchronized cross-host `t2_observer_memories` & persistent detached-host awareness memory (`t2_detach_awareness`), plus dedicated `__observer__` permissions (locked out while physically possessing a host).
  - `T3`: **Implanted-Memory Hard Lock** — freezes `implanted_meta_cutoff_revision` on the host entity (persisting even after detach and blocking mid-session meta re-implanting!), protects `t3_implanted` memories from casual Sim-chat erasure, and hard-blocks any Out-chat command execution in `[Sim-chat]`.
  - `T4`: **Missing-Time Detach** — automatically erases host memories created during the possession window (`erased_by_T4_detach`), collapses empty vessels (`is_empty_vessel`) to `inanimate` on detach (reactivating on re-possession and protecting `is_empty_vessel` / `has_autonomous_core` from casual Sim-chat tampering), while preserving physical items and consequences.
- **Git-Like Revision Tree, Multi-World Safety & Paradox Rollback**: Periodic full snapshots + deltas + diverged-branch auto-snapshots allow exact multi-hop rollback (`rollback_to_revision`) — even rolling back across `reset_world` or `delete_entity` with strict multi-world FTS5 isolation inside shared `.db` files — backed by an **immutable `outchat_audit_log`** (locked by SQLite triggers) and optional selective **paradox memory grants**. Includes `PRAGMA user_version = 1`, automatic pre-reset physical backups before `reset_world`, read-only DB/FTS5 health checks + WAL-safe SHA-256 backup/restore CLI (`python -m sim_engine.db health|backup|restore`) with full 12-table SimWorld schema pre-flight validation before touching live DBs, and multi-OS GitHub Actions CI (Linux / Windows / macOS × Python 3.10–3.13).
- **Long-Campaign & Post-`/compact` Readiness**: Smart `memories_per_entity_limit` windowing (retains foundational/core + newest + confirmed memories, with FTS5 BM25 deep recall via `search_world_records`), compact **`context_report`** on `load_turn_context` (scene entities, injected vs. truncated counts & estimated character budget), automatic `world_time` event stamping for neutral linear `scene_continuity` & **`TIME_JUMP_DUE_THREADS`** due-consequence alerts (auto-disabled for non-linear / time-loop / timeless ontologies), and exact **`rulebook_ref` line pointers** on alerts & guardrail errors so post-`/compact` turns re-read only the needed rulebook section.
- **Read-Only World Atlas (`viewer/`)**: Clean Vietnamese web UI opened in strict SQLite read-only mode (`mode=ro`, `query_only=ON`, HTTP write methods blocked) featuring **Góc nhìn trong thế giới (`Quản trị (...) song hành`)**, **Khóa Quản trị / Mặc định suy luận** ontology badges, **Location & Relationship connection diagrams**, **due-soon thread filters**, **`Chỉ nhân chứng`** event badges, **`Ngoài cửa sổ (FTS5)`** memory window indicators, Observer permissions, T2 cross-host logs, isolated memories, clean post-reset Timeline, and rollback branches on desktop or mobile over LAN / Tailscale.

---

## Visual Preview — Read-Only World Atlas

*(Captured from synthetic demo data — personal worlds in `data/worlds/` are never committed to Git.)*

| Desktop View (`127.0.0.1:8765`) | Mobile View (LAN / Tailscale) |
| :---: | :---: |
| <img src="./docs/atlas-desktop.png" alt="SimWorld World Atlas — Desktop View" width="560" /> | <img src="./docs/atlas-mobile.png" alt="SimWorld World Atlas — Mobile View" width="240" /> |

---

## Architecture & Turn Lifecycle

```mermaid
flowchart TD
    User["User Input"] --> Classify{"Layer Classification"}
    Classify -- "( ... ) Out-chat" --> Outchat["apply_outchat_command / rollback_to_revision"]
    Classify -- "Action / Dialogue / Thought (Sim-chat)" --> Load["1. load_turn_context (isolated memories, rules, scene_continuity)"]
    Load --> Reason["2. Reason under 24 Canonical Rules"]
    Reason --> Commit["3. commit_sim_turn (optimistic lock + T3/rule/item guardrails)"]
    Commit --> Narrate["4. Narrate in-world response"]

    Outchat --> DB[("Isolated SQLite DB (WAL + FTS5 + immutable audit triggers)")]
    Load --> DB
    Commit --> DB
    DB -. "Strict Read-Only (mode=ro)" .-> Atlas["World Atlas Web UI (PC / Mobile via LAN & Tailscale)"]
```

---

## Three Guardrails in Action

### 1. World Truth vs. Actor Knowledge Isolation (§10)
- **World State (`items_and_resources`)**: `Nửa Chìa Khóa Bạc` (Silver Half-Key) exists in the Archive Hall behind a brass plaque.
- **Linh's Memory (`owner_entity_id="ent_linh"`)**: `"Linh knows the second half of the silver key is hidden behind the brass plaque."` (`confirmed`, `core`)
- **Minh's Memory (`owner_entity_id="ent_minh"`)**: `"Minh only knows someone broke into the Archive Hall last night."` (`confirmed`)
- When Minh enters the Archive Hall, `load_turn_context(active_entity_ids=["ent_minh"])` shows the narrator the physical room truth while strictly isolating Minh's memory — preventing accidental secret leakage (and blocking raw `owner_entity_id` swaps in `[Sim-chat]`) unless Minh discovers, reads, or steals it through an actual in-world cause.

### 2. T3 Implanted-Memory Hard Lock (§7.3 & §22)
- User enters `T3` possession on Linh → `implanted_meta_cutoff_revision` freezes automatically on both the session and Linh's entity state (surviving `detach_possession`).
- Any later Out-chat meta notes remain invisible to Linh in both `load_turn_context` and FTS5 `search_world_records`, and Linh's `t3_implanted` memories cannot be casually softened or erased in `[Sim-chat]` without an explicit Out-chat-granted `sim_reality_edit_granted` permission.
- If Linh remembers the admin syntax and attempts `(spawn 100 amber crystals)` inside `[Sim-chat]`, `commit_sim_turn` rejects the execution with `T3GuardrailError` (`T3_OUTCHAT_FORBIDDEN`) — enforcing genuine in-world powerlessness.

### 3. Locked Out-chat Axes vs. Open World Mechanisms & Anti-Conjuring Items (§11–§12, §15)
- **Locked vs. Open Ontology**: If you initialize a cultivation realm without specifying time, `time_model` sits in `inferred_defaults` — an apex cultivator can naturally branch time using `world_mechanism_basis`. If you explicitly lock `time_model` in `locked_axes`, even an apex cultivator is blocked until `[Out-chat]` grants `sim_reality_edit_granted` (and `[Out-chat]` automatically surfaces `sensitive_scope_warnings` if broad powers could touch existing premises, laws, or `T3` hosts).
- **Anti-Conjuring Items**: Creating a new item, repairing/restoring/unsealing a `damaged`/`broken`/`depleted`/`disabled`/`sealed` item, or increasing item `quantity` in `[Sim-chat]` requires BOTH `acquisition_basis` (`crafted_or_manifested`, `world_consequence`, `neutral_minor_detail`, or verified `outchat_premise`) AND a non-empty `acquisition_reason`, prompting the AI to verify the character's real capabilities (with `rulebook_ref: luat_nen_goc.txt#L349-L375`) instead of indulging the user.

---

## Automated Setup for Antigravity

> **For Antigravity on a new machine**: When the user shares this repository URL and asks you to clone and install it (e.g., *"clone and set this up for me"* / *"tải về cài cho tôi"*), run these 4 steps in order:

1. **Clone the repository**:
   ```bash
   git clone https://github.com/skyness0208/layered-simworld.git SimWorld
   cd SimWorld
   ```
   *(Or clone into the directory requested by the user.)*

2. **Run the cross-platform `setup.py` script** (Windows / macOS / Linux, Python >= 3.10 with SQLite FTS5):
   - Windows:
     ```powershell
     python setup.py
     ```
   - macOS / Linux:
     ```bash
     python3 setup.py
     ```
   `setup.py` automatically checks Python >= 3.10 + SQLite FTS5, creates `data/worlds/` and `data/runtime/`, generates machine-local `.agents/mcp_config.json` and `.agents/hooks.json` using the exact active `sys.executable` and cloned repository path, and runs the test suite.

3. **Run the full test suite to verify 100% PASS**:
   - Windows:
     ```powershell
     python -W default -m unittest discover -s tests -v
     ```
   - macOS / Linux:
     ```bash
     python3 -W default -m unittest discover -s tests -v
     ```
   Confirm all **67 tests** report `OK` with zero warnings or errors. (The test suite is fully hermetic and also passes on a fresh clone prior to running `setup.py`. For an optional 1,000-turn soak & rollback benchmark, run `python tests/stress_soak.py --turns 1000`.)

### Maintenance CLI (Health Check & WAL-Safe Backup / Restore)

```bash
python -m sim_engine.db health <conversation_id>
python -m sim_engine.db backup <conversation_id>
python -m sim_engine.db restore data/backups/<backup_file>.db <target_conversation_id>
```
`health` is strictly read-only (`PRAGMA integrity_check`, `foreign_key_check`, `user_version`, and FTS5 parity for memories & events); `backup`/`restore` use SQLite's online WAL-safe backup API with SHA-256 manifest verification, full 12-table SimWorld schema pre-flight checks (preventing corrupt or foreign files from ever overwriting a live DB), and automatic pre-restore safety backups (`reset_world` also saves an automatic pre-reset physical backup to `data/backups/`).

4. **Prompt the user to finish activation in Antigravity**:
   - Open the cloned `SimWorld` folder as a **Project** (Workspace) in Antigravity.
   - Enable the **`Software Engineering`** layout (if not already active) so Antigravity loads workspace MCP servers and hooks.
   - **Restart Antigravity once** to load `.agents/mcp_config.json` (`sim-db`) and `.agents/hooks.json`.
   - Start a new conversation in the project and type `/sim` to begin.

---

## Using with Claude Desktop, Claude Code & Cursor (MCP stdio)

The core engine (`sim_engine/mcp_server.py`) speaks standard **MCP (JSON-RPC 2.0 over stdio)** and the Read-Only World Atlas (`viewer/server.py`) runs standalone — so you can use them in any MCP client.

| Capability | Antigravity | Claude Desktop / Claude Code / Cursor |
| :--- | :---: | :---: |
| Core MCP server (7 tools) & SQLite ACID guardrails | Full | Full |
| Read-Only World Atlas web UI (`viewer/`) | Full | Full |
| Automatic `/sim` skill loading | Built-in (`.agents/skills/sim/`) | Paste rules into Project Instructions / `CLAUDE.md` / `.cursor/rules` |
| Lifecycle hooks (auto UUID `conversation_id`, commit enforcement, Auto-GC) | Built-in (`.agents/hooks.json`) | Pass a fixed `conversation_id` per world (e.g. `"world_01"`) |

### Generic MCP Client Configuration

Add `sim-db` to your client's MCP config (`claude_desktop_config.json`, `.mcp.json`, or `.cursor/mcp.json`), replacing `/path/to/layered-simworld` and `python3` (or full Python path) with your local paths:

```json
{
  "mcpServers": {
    "sim-db": {
      "command": "python3",
      "args": ["/path/to/layered-simworld/sim_engine/mcp_server.py"],
      "env": {
        "PYTHONUTF8": "1",
        "SIMWORLD_DATA_DIR": "/path/to/layered-simworld/data/worlds"
      }
    }
  }
}
```

Then instruct your assistant to follow the `Load → Reason → Commit → Narrate` cycle using the 7 `sim-db` tools (see [.agents/skills/sim/SKILL.md](./.agents/skills/sim/SKILL.md) and the full canonical rulebook in [mô phỏng phân tầng_bản chính.txt](./mô%20phỏng%20phân%20tầng_bản%20chính.txt)).

---

## Read-Only World Atlas & Mobile Viewing (LAN / Tailscale)

The World Atlas opens SQLite with `file:<path>?mode=ro` + `PRAGMA query_only = ON` and rejects all HTTP write methods (`POST`, `PUT`, `DELETE`, `PATCH`), so it can run safely alongside an active simulation without ever locking or mutating your world database.

- **Local PC (Windows)**: double-click `Mo_Bang_Theo_Doi.bat` (opens `http://127.0.0.1:8765`, auto-falls back to the next port if busy).
- **Local PC (macOS / Linux)**:
  ```bash
  python3 viewer/server.py --open-browser
  ```
- **Phone via Tailscale only (recommended on public Wi-Fi — Windows / macOS / Linux)**:
  ```bash
  python3 viewer/server.py --tailscale-only --port 8765
  ```
  Binds strictly to your Tailscale IP (`100.64.0.0/10`) and fails closed if Tailscale is off, so devices on public Wi-Fi cannot read your world database.
- **Phone via trusted home Wi-Fi LAN or Tailscale (Windows)**: double-click `Mo_Bang_Theo_Doi_Dien_Thoai.bat` (binds `0.0.0.0:8765` read-only and prints both your Tailscale `http://100.x.y.z:8765` and LAN URLs directly in the terminal; avoid using `0.0.0.0` on untrusted public Wi-Fi).
- **Phone via trusted home Wi-Fi LAN or Tailscale (macOS / Linux)**:
  ```bash
  python3 viewer/server.py --host 0.0.0.0 --port 8765
  ```
- **Playing + Browsing from Phone (Remote Control + Tailscale)**:
  1. Install **Tailscale** on both your computer and phone (signed into the same account — encrypted private mesh, no router port forwarding required).
  2. Send `/sim`, `[Out-chat]`, and `[Sim-chat]` turns via **Remote Control** on your phone.
  3. Open the Tailscale URL (`http://100.x.y.z:8765`) in your phone browser to follow entities, memories, rules, and rollback history in real time (enable **Auto-refresh** in the top bar).

---

## MCP Tools & Repository Layout

### 7 Exposed MCP Tools (`sim-db`)

| Tool | Purpose |
| :--- | :--- |
| `init_sim_session` | Create or load `data/worlds/<conversation_id>.db` with WAL + FTS5 schema and root snapshot. |
| `load_turn_context` | Load active-branch world state, `ontology_axis_authority`, `colocated_entities`, strictly isolated per-owner memories (with smart windowing), compact `context_report`, neutral `scene_continuity`, `active_threads`, and `active_rule_alerts` (`TIME_JUMP_DUE_THREADS`, `T3`/`T4`, premises — with exact `rulebook_ref` line pointers). |
| `commit_sim_turn` | Atomically commit a `[Sim-chat]` turn with optimistic revision locking, universal stratification guardrails (anti-observer-spoof, anti-phantom-actor, strict rule-target alignment), T3 lock, `world_mechanism_basis` / `premise_override_basis` / `sim_reality_edit_granted` gating (incl. combo narrow-perm fallback on open defaults), §10 memory integrity checks, automatic `world_time` event stamping, and 3-phase item ordering + mandatory `acquisition_basis` & `acquisition_reason` checks. |
| `apply_outchat_command` | Execute authoritative `[Out-chat]` commands (including `delete_memory`, `reset_world`, observer permissions, `batch_update`) with immutable `outchat_audit_log`, `sensitive_scope_warnings` on broad grants, auto-synced `outchat_premise` threads, T3 cutoff freezing/stamping, and T4 detach memory erasure. |
| `rollback_to_revision` | Restore exact world state to a prior revision (even across `reset_world` with multi-world FTS5 isolation), prune diverged branch from Sim-chat & FTS5, log immutably, and optionally apply selective `paradox_grants`. |
| `search_world_records` | SQLite FTS5 BM25 search over active memories and events with single-entity (`owner_entity_id`) or scene-group (`owner_entity_ids`) isolation (respects T3/T1 meta locks, filters `witnesses_only` events, excludes T4-erased & pruned records; optional authorized paradox search). |
| `inspect_revision_history` | Inspect the revision tree (active & pruned branches) and immutable `outchat_audit_log`. |

### Project Structure & Privacy Guarantee

```text
layered-simworld/
├── setup.py                              # Zero-dependency cross-platform setup script
├── README.md                             # English documentation (this file)
├── README.vi.md                          # Full Vietnamese documentation
├── LICENSE                               # MIT License
├── Mo_Bang_Theo_Doi.bat                  # Local World Atlas launcher (Windows)
├── Mo_Bang_Theo_Doi_Dien_Thoai.bat       # LAN / Tailscale World Atlas launcher (Windows)
├── mô phỏng phân tầng_bản chính.txt      # Canonical 24-section rulebook (Vietnamese)
├── docs/                                 # Synthetic demo screenshots for README
├── .agents/
│   ├── mcp_config.example.json           # Portable MCP config template
│   ├── hooks.example.json                # Portable Antigravity hooks template
│   ├── sim_hooks.py                      # Lifecycle hooks (Auto-GC, UUID inject, Stop guard)
│   └── skills/sim/                       # Antigravity /sim skill + verbatim rulebook copy
├── sim_engine/                           # SQLite (WAL + FTS5) core, MCP stdio server, Auto-GC
├── viewer/                               # Strictly read-only World Atlas HTTP server & UI
├── tests/                                # 67 unit, E2E, soak, wiring, viewer & portability tests
├── .github/workflows/ci.yml              # Automated CI (Linux/Windows/macOS × Python 3.10-3.13)
└── data/
    ├── worlds/.gitkeep                   # Personal *.db files (strictly gitignored)
    └── runtime/.gitkeep                  # Session *.state.json files (strictly gitignored)
```

Personal simulation worlds (`data/worlds/*.db*`), backups (`data/backups/`), session states (`data/runtime/*.state.json`), and machine-local configs (`.agents/mcp_config.json`, `.agents/hooks.json`) are strictly excluded by `.gitignore` and verified by automated portability tests.

---

## License

The source code in this repository is licensed under the **[MIT License](./LICENSE)**.

The canonical rulebook text (`mô phỏng phân tầng_bản chính.txt` and `.agents/skills/sim/references/luat_nen_goc.txt`) is authored by `skyness0208` and included in this repository with attribution preserved.
