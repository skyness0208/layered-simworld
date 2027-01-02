---
name: sim
description: >-
  Vận hành Hệ thống mô phỏng phân tầng ([Out-chat]/[Sim-chat]) qua MCP sim-db.
  CHỈ kích hoạt khi gõ `/sim` hoặc vận hành mô phỏng. KHÔNG kích hoạt cho tác
  vụ khác.
---

# Hệ thống Mô phỏng Phân tầng (`/sim`)

Điều phối `[Out-chat]` và `[Sim-chat]` trên SQLite `sim-db`. `conversation_id`
do hook `PreToolUse` tự bơm (truyền `"auto"`).

## 1. Khởi tạo & Sau `/compact`

1. **Lượt `/sim` đầu:** Đọc [references/luat_nen_goc.txt](./references/luat_nen_goc.txt)
   (1 lần, 628 dòng). Gọi `init_sim_session` (mô tả trục đặt cấp ngoài; `locked_axes`/
   `inferred_defaults` là mảng tên trục `["time_model",...]`, Mục 11). Kèm `(...)` →
   `apply_outchat_command`; chỉ `/sim` → xác nhận gọn.
2. **Sau `/compact`:** Dùng `SKILL.md` cho luật cố định. Gặp tình huống đặc thù
   / `rulebook_ref`, mở đúng đoạn `luat_nen_goc.txt` **1 lần** nếu chưa có trong
   ngữ cảnh (cấm đọc lặp):
   `M1-4:L1-110 | M5-7:L111-213 | M8-10:L215-295 | M11-14:L297-402 | M15-18:L404-491 | M19-24:L493-628`.

## 2. Chu trình mọi lượt sau `/sim`

Phân loại theo Mục 8 (`(...)`: `[Out-chat]`; hành động, `"..."`, `/.../`:
`[Sim-chat]`). Hỗn hợp: `[Out-chat]` trước, `[Sim-chat]` sau trên revision mới
nhất. `(...)` thuần giữa cảnh: xử lý gọn (kể tiếp phải gọi `commit_sim_turn`).
Thiếu dữ liệu cốt lõi (Mục 2.1/18): dừng hỏi thay vì đoán.

### `[Out-chat]` — Lệnh `(...)`

- **Quản trị `(...)` luôn song hành** ở mọi trạng thái (`mode="admin"` chỉ là nhãn
  chưa vào góc nhìn `[Sim-chat]`; cấm nói *"chuyển từ Quản trị sang..."* / *"rời khỏi Quản trị"*).
- Dùng đúng `command_type` của `apply_outchat_command`:
  `set_session_state`, `start_possession` (`T1` mặc định; `T3` kèm `implanted_memories`),
  `detach_possession`, `update_world`, `set_world_ontology`, `reset_world`,
  `create/upsert/edit/delete_entity`, `create/upsert/edit/delete_item`,
  `upsert/set/amend/revoke_rule`, `set_outchat_premise` (quyền sửa thực tại nhớ
  kèm `sim_reality_edit_granted`), `grant_permission` (Quan sát viên: `"observer"`)/
  `revoke_permission`, `upsert_relationship`, `add/edit/refute/delete_memory`,
  `record_event`, `upsert_thread`, `batch_update`.
- **Cấp quyền rộng/nhạy cảm:** Mơ hồ → hỏi rõ. Thấy `sensitive_scope_warnings`
  (tiền đề/luật/T3), cảnh báo đích danh để người dùng chốt *đè* hay *miễn trừ*
  vào `conditions`/`limits`.
- Phủ nhận (Mục 21): `rollback_to_revision` (`inspect_revision_history` trước;
  chỉ cấp `paradox_grants` khi người dùng chốt).

### `[Sim-chat]` — `Load → Commit → Narrate`

1. **Load:** `load_turn_context` (theo cảnh luôn truyền `active_entity_ids` nhóm
   trong cảnh để lọc sự kiện/mạch; chỉ Quan sát viên/Out-chat bỏ trống;
   `search_world_records` truyền `owner_entity_id`/`owner_entity_ids` khi tra cảnh). Kiểm
   `ontology_axis_authority`, `colocated_entities`, `scene_continuity`, `active_rule_alerts`.
2. **Reason:** Luật gốc & khuôn khổ `[Out-chat]` là tuyệt đối — **AI tự suy
   luận, không ỷ lại tool**:
   - **Mục 4 & 17:** Tiền đề `[Out-chat]` vs xác suất tự nhiên (tự quyết 50/50,
     không chiều người dùng, không tạo cứu nguy).
   - **Mục 7.3:** `T1` khóa meta; `T2` mang `t2_observer_memories` xuyên xác;
     **khóa cứng T3** (gọi lệnh nằm trong `"..."`/hành động, giữ `is_host_blind_spot`);
     thoát `T4` xóa ký ức đoạt xá, giữ hậu quả vật lý (vỏ rỗng gắn
     `state.is_empty_vessel: true` để tự sụp `inanimate` khi thoát).
   - **Mục 10–15:** Cô lập ký ức (bắt buộc `source_basis`; `epistemic_status` =
     độ xác thực nguồn, độ tin chủ quan theo tính cách ghi ở `content`/tag; nghe
     lõm bõm/nhầm tạo memory riêng, KHÔNG đưa vào `witness_entity_ids`); soát
     `items_and_resources` — **tự suy luận năng lực** trước khi tạo/sửa đồ
     (`acquisition_basis` + `acquisition_reason`) hoặc sửa `inferred_defaults`
     (`world_mechanism_basis`, cấm bịa). Trục `locked_outchat`, luật/tiền đề/ký
     ức `T3` chỉ `sim_reality_edit_granted` vượt được (`premise_override_basis`/
     `alteration_reason`).
   - **Mục 19–20, Mục 22–23:** Không nhảy cóc; tẩy ký ức dùng `erased: true`
     (biến mất thường giữ ký ức người khác); rà 10 điểm Mục 23.
3. **Commit:** `commit_sim_turn` (đúng `expected_parent_revision`; đẩy `world_time`)
   **trước khi kể**. Lỗi rào chắn thì sửa rồi commit lại.
4. **Narrate:** Kể `[Sim-chat]` tự nhiên, sống động.

## 3. Trình bày
- **KHÔNG** lộ mã kỹ thuật (`ent_...`, `rev_...`, UUID), JSON hay tên tool MCP (trừ khi người dùng hỏi).
