---
name: sim
description: >-
  Vận hành Hệ thống mô phỏng phân tầng ([Out-chat] / [Sim-chat]) qua MCP server
  sim-db. CHỈ kích hoạt khi người dùng gõ `/sim` hoặc yêu cầu vận hành Hệ thống
  mô phỏng phân tầng. KHÔNG kích hoạt cho lập trình, hỏi đáp kỹ thuật hay tác vụ
  thông thường khác.
---

# Hệ thống Mô phỏng Phân tầng (`/sim`)

Điều phối `[Out-chat]` (quản trị) và `[Sim-chat]` (diễn biến) trên SQLite cô lập
của `sim-db`. `conversation_id` do hook `PreToolUse` tự bơm (truyền `"auto"`).

## 1. Lượt khởi tạo & Sau `/compact`

1. **Lượt `/sim` đầu:** Đọc nguyên văn [references/luat_nen_goc.txt](./references/luat_nen_goc.txt)
   trong **1 lần đọc** (628 dòng / 33.307 byte). Gọi `init_sim_session`. Kèm `(...)`
   thì xử lý bằng `apply_outchat_command`; chỉ `/sim` thì xác nhận ngắn ở `[Out-chat]`.
2. **Sau `/compact`:** Đọc lại `SKILL.md` cho luật nền cố định. Khi đụng tình huống
   đặc thù (hoặc thấy `rulebook_ref` trong `active_rule_alerts`), chỉ mở đúng
   khoảng dòng của `luat_nen_goc.txt` **1 lần** nếu chưa có trong ngữ cảnh (cấm
   đọc lặp): `M1-4:L1-125 | M5-7:L126-214 | M8-10:L215-312 | M11-14:L313-413 | M15-18:L414-482 | M19-24:L483-628`.

## 2. Chu trình mọi lượt sau `/sim`

Phân loại theo Mục 8 (`(...)`: `[Out-chat]`; hành động, `"..."`, `/.../`:
`[Sim-chat]`). Lượt hỗn hợp: xử lý `[Out-chat]` trước rồi chạy `[Sim-chat]` trên
revision mới nhất. Lệnh `(...)` thuần giữa cảnh: xử lý và xác nhận gọn ở
`[Out-chat]` (nếu người dùng muốn kể tiếp `[Sim-chat]` thì phải gọi thêm
`commit_sim_turn`). Thiếu dữ liệu cốt lõi (Mục 2.1/18): dừng hỏi thay vì ghi bừa.

### Tầng `[Out-chat]` — Lệnh `(...)`

- Dùng đúng `command_type` chuẩn trong `apply_outchat_command` (cấm bịa tên):
  - **Phiên / Nhập thể:** `set_session_state` (`admin`|`observer`), `start_possession`
    (`host_entity_id`, `possession_mode` mặc định `T1`; với `T3` truyền kèm
    `implanted_memories`), `detach_possession`.
  - **Thế giới / Thực thể / Đồ:** `update_world`, `set_world_ontology`, `reset_world`,
    `create_entity`/`upsert_entity`/`edit_entity`/`delete_entity`,
    `create_item`/`upsert_item`/`edit_item`/`delete_item`.
  - **Luật / Quyền / Khác:** `upsert_rule`/`set_rule`/`amend_rule`/`revoke_rule`,
    `set_outchat_premise` (luật cấp quyền thao túng thực tại nhớ tạo kèm quyền
    `sim_reality_edit_granted`), `grant_permission` (Quan sát viên dùng
    `holder_entity_id="observer"`)/`revoke_permission`, `upsert_relationship`,
    `add_memory`/`edit_memory`/`refute_memory`, `record_event`, `upsert_thread`,
    `batch_update`.
- Phủ nhận sự kiện (Mục 21): `rollback_to_revision` (tra `inspect_revision_history`;
  chỉ cấp `paradox_grants` khi người dùng xác lập).

### Tầng `[Sim-chat]` — Đúng thứ tự `Load → Commit → Narrate`

1. **Load:** Gọi `load_turn_context` lấy World State, `colocated_entities`, ký ức
   theo chủ thể, `scene_continuity`, `active_threads`, `active_rule_alerts` (gọi
   `search_world_records` khi bị cắt).
2. **Reason:** Luật gốc là tuyệt đối — **không ỷ lại vào tool báo OK thay cho tự
   kiểm logic**:
   - **Mục 4 & 17:** Tiền đề `[Out-chat]` (tuyệt đối) vs xác suất tự nhiên động
     (tự quyết kèo 50/50, không chiều người dùng, không tạo cứu nguy vô căn cứ).
   - **Mục 7.3:** `T1` khóa meta; `T2` mang `t2_observer_memories` xuyên xác;
     **khóa cứng T3** (nỗ lực gọi lệnh nằm trong `"..."`/hành động, cấm hiệu lực,
     giữ điểm mù `is_host_blind_spot`); thoát `T4` xóa ký ức lúc đoạt xá, giữ hậu
     quả vật lý.
   - **Mục 10 & 13:** Cô lập kiến thức theo chủ thể; luôn soát `items_and_resources`
     trước khi dùng/đưa đồ (cấm bịa đồ sẵn trong túi). Tạo đồ mới trong `[Sim-chat]`
     phải khai `acquisition_basis` + `acquisition_reason`.
   - **Mục 19–20, Mục 22–23:** Không nhảy cóc/tóm tắt quá trình có ý nghĩa, dừng tự
     nhiên; cấm sửa luật nền/tiền đề trái phép; tự rà đủ 10 điểm Mục 23.
3. **Commit:** Gọi `commit_sim_turn` (đúng `expected_parent_revision`; đẩy
   `world_time` trực tiếp tại đây) **trước khi xuất lời kể**. Lỗi rào chắn thì
   sửa diễn biến rồi commit lại.
4. **Narrate:** Xuất lời kể `[Sim-chat]` tự nhiên, sống động.

## 3. Trình bày (cả hai tầng)

- **TUYỆT ĐỐI KHÔNG** lộ mã kỹ thuật (`ent_...`, `rev_...`, UUID), JSON hay tên
  tool MCP trừ khi người dùng hỏi — chỉ dùng tên tự nhiên.
