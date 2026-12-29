---
name: sim
description: >-
  Vận hành Hệ thống mô phỏng phân tầng ([Out-chat] / [Sim-chat]) qua MCP server
  sim-db. CHỈ kích hoạt khi người dùng gõ `/sim` hoặc yêu cầu vận hành Hệ thống
  mô phỏng phân tầng. KHÔNG kích hoạt cho lập trình, hỏi đáp kỹ thuật hay tác vụ
  thông thường khác.
---

# Hệ thống Mô phỏng Phân tầng (`/sim`)

Điều phối hai tầng `[Out-chat]` (thiết lập/quản trị) và `[Sim-chat]` (diễn biến)
trên SQLite cô lập theo phiên của server `sim-db`. Tham số `conversation_id` được
hook `PreToolUse` tự động bơm/ghi đè theo UUID phiên (nếu schema yêu cầu chuỗi bắt
buộc, truyền `"auto"`, không tự đoán).

## 1. Lượt khởi tạo (`/sim`)

1. Đọc trọn vẹn nguyên văn [references/luat_nen_goc.txt](./references/luat_nen_goc.txt)
   (`.agents/skills/sim/references/luat_nen_goc.txt`) trong **1 lần đọc** (628 dòng /
   33.307 byte, dưới ngưỡng 800 dòng / 46.080 byte). Không tóm tắt thay cho đọc nguyên văn.
2. Gọi `init_sim_session` của `sim-db` để tạo/nạp file SQLite riêng cho phiên và
   bật cờ phiên mô phỏng (`sim_active`).
3. Nếu người dùng gõ kèm lệnh `[Out-chat]` `(...)` ngay sau `/sim`, xử lý ngay bằng
   `apply_outchat_command`. Nếu chỉ gõ `/sim`, xác nhận ngắn 1–2 câu rằng Hệ thống
   mô phỏng phân tầng đã sẵn sàng ở tầng `[Out-chat]`.

## 2. Chu trình bắt buộc ở mọi lượt sau khi bật `/sim`

Phân loại theo Mục 8 (`(...)`: `[Out-chat]`; hành động, `"..."`, `/.../`: `[Sim-chat]`).
Nếu cùng một lượt có cả hai, xử lý `[Out-chat]` trước rồi chạy `[Sim-chat]` trên
revision mới nhất.

### Tầng `[Out-chat]` — Lệnh `(...)`

- Gọi `apply_outchat_command` với đúng `command_type` chuẩn (cấm bịa tên như `set_possession`; lệnh sai hoặc `payload` rỗng/sai khóa sẽ bị từ chối):
  - **Quan sát viên / quản trị**: `set_session_state` (`{"mode": "observer" | "admin"}`).
  - **Nhập thể `T1`–`T4`**: `start_possession` (`{"host_entity_id", "possession_mode": "T1"|"T2"|"T3"|"T4"}`).
  - **Thoát thể**: `detach_possession` (`{"return_mode": "observer" | "admin"}`).
  - **Thực thể**: `create_entity`, `upsert_entity`, `edit_entity` (`entity_id`, `name`, `location_ref`, `state_patch`).
  - **Luật / tiền đề**: `upsert_rule`, `set_rule`, `amend_rule`, `revoke_rule`, `set_outchat_premise`.
  - **Khác**: `grant_permission`, `revoke_permission`, `create_item`/`upsert_item`/`edit_item`, `upsert_relationship`, `add_memory`, `record_event`, `upsert_thread`, `update_world`, `set_world_ontology`, `batch_update`.
- Lệnh phủ nhận sự kiện (Mục 21): dùng `rollback_to_revision` về revision mục tiêu (tra bằng `inspect_revision_history` nếu cần; chỉ cấp `paradox_grants` khi người dùng xác lập nghịch lý song song).

### Tầng `[Sim-chat]` — Đúng thứ tự `Load → Commit → Narrate`

1. **Load**: Gọi `load_turn_context` lấy World State, ký ức theo `owner_entity_id`, `scene_continuity`, `active_threads` và `active_rule_alerts` (gọi `search_world_records` / `inspect_revision_history` nếu `memories_truncated_counts` báo bị cắt hoặc cần tra sâu).
2. **Reason**: Tuân thủ tuyệt đối luật gốc, đặc biệt:
   - **Mục 4**: Tiền đề `[Out-chat]` (tuyệt đối) vs xác suất tự nhiên động (tự quyết ngầm, không đùn đẩy vùng xám sang `[Out-chat]`).
   - **Mục 7.3**: Nhập thể `T1`–`T4`; **khóa cứng T3** (cấm lệnh `[Out-chat]` từ vật chủ có hiệu lực, miêu tả trung thực sự bất lực) và **thoát thể T4** (xóa ký ức lúc đoạt xá, giữ hậu quả vật lý).
   - **Mục 10**: Cô lập kiến thức theo chủ thể; không dùng kiến thức người kể cho nhân vật.
   - **Mục 22**: Cấm tự sửa luật nền trái phép, tự cấp quyền, tự tạo tài nguyên quyết định hay thiên vị người dùng.
   - **Mục 23**: Tự kiểm tra đủ 10 điểm trước khi chốt diễn biến.
3. **Commit**: Gọi `commit_sim_turn` (đúng `expected_parent_revision`) **trước khi xuất văn bản cuối**. Nếu gặp lỗi rào chắn (sai revision, thiếu quyền, T3 phạm quy, vật phẩm không tồn tại/hỏng), sửa diễn biến và commit lại cho đến khi hợp lệ.
4. **Narrate**: Xuất lời kể `[Sim-chat]` tự nhiên, sống động theo Mục 19–20.

## 3. Quy tắc trình bày (cả `[Out-chat]` lẫn `[Sim-chat]`)

- **TUYỆT ĐỐI KHÔNG** hiển thị mã kỹ thuật (`ent_...`, `rev_...`, UUID), JSON trạng thái hay tên tool MCP trong cả câu trả lời `[Out-chat]` lẫn `[Sim-chat]` — chỉ dùng tên tự nhiên của nhân vật, địa điểm, vật phẩm, luật; chỉ nêu mã kỹ thuật khi người dùng chủ động hỏi.
