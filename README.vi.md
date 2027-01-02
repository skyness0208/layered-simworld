# Layered SimWorld — Hệ thống Mô phỏng Phân tầng cho Antigravity & MCP

[English](./README.md) | **Tiếng Việt**

**Layered SimWorld** là bộ công cụ vận hành **Hệ thống mô phỏng phân tầng (`[Out-chat]` / `[Sim-chat]`)** chạy hoàn toàn bằng **thư viện chuẩn Python** (`0 pip install`), lưu trữ mỗi cuộc trò chuyện vào 1 tệp SQLite cô lập (`WAL + FTS5`) và đi kèm giao diện web **Sổ tay Thế giới** tuyệt đối chỉ đọc.

- **Cơ sở dữ liệu cô lập & rào chắn chặt trong khuôn khổ `[Out-chat]`**: mỗi cuộc trò chuyện `/sim` có tệp SQLite riêng trong `data/worlds/`, hỗ trợ:
  - **Cây phiên bản kiểu Git, Đa thế giới & An toàn dữ liệu**: Rollback đa tầng (kể cả tua ngược xuyên qua `reset_world` hay `delete_entity` với cách ly FTS5 chặt cho nhiều thế giới chung 1 tệp `.db`) + ký ức nghịch lý có chọn lọc + trigger khóa bất biến `outchat_audit_log`; tự tạo bản sao lưu vật lý vào `data/backups/` trước mỗi lần `reset_world`, hỗ trợ kiểm tra sức khỏe chỉ đọc & sao lưu/khôi phục WAL kèm SHA-256 (`python -m sim_engine.db health|backup|restore`, kiểm tra đủ 12 bảng lõi SimWorld trước khi chạm DB sống để tránh hỏng dữ liệu), cùng GitHub Actions CI chạy tự động trên Linux/Windows/macOS (Python 3.10–3.13).
  - **Phân tách trục khóa cứng vs. mặc định suy luận mở (§5, §9, §11–§12)**: trục bản thể trong `locked_axes`, luật nền, tiền đề `outchat_premise` (tự đồng bộ, khóa tiêu đề & tự đóng mạch nhắc việc đi kèm) và ký ức cấy `T3` bị khóa trước sức mạnh tự nhiên — chỉ vượt qua khi `[Out-chat]` cấp `sim_reality_edit_granted` (khớp miền theo ranh giới từ, kèm cảnh báo `sensitive_scope_warnings` khi cấp quyền rộng; gỡ khóa cứng từ `[Sim-chat]` chỉ được phép khi `[Out-chat]` bật rõ `can_unlock_outchat_locks=true`). Các trục/luật mặc định suy luận (`inferred_defaults`) được quyền năng tự nhiên thay đổi mượt bằng `world_mechanism_basis` — kể cả trong lượt combo đi cùng quyền hẹp hoặc `ontology_patch` trộn trục khóa + trục mở. `[Sim-chat]` bị chặn thao túng tem `scope.origin`, chặn tráo định danh luật (`rule_id` vs `supersedes_rule_id`/`rule_key`), chặn tự chèn khóa nội bộ `_`, chặn giả mạo `observer` khi đang nhập thể và không thể hồi sinh hay mượn danh thực thể `deleted` / `pruned_by_rollback` / thực thể "ma" không tồn tại.
  - **Chống bịa vật phẩm, thứ tự tự nhiên 3 pha & truy cập đồ xuyên phòng (§13, §15 & §17)**: cấm dùng đồ không tồn tại/hỏng/cạn/phong ấn (cấm lách sửa qua `item_usages`), chặn dùng/chuyển giao/cất đồ xuyên phòng khi thiếu `access_basis` — trong khi thứ tự xử lý 3 pha & hỗ trợ đa cảnh cho phép tự nhiên *tạo/nạp rồi dùng ngay*, *dùng/trao đồ rồi rời phòng cùng 1 lượt* và các cảnh song song. Tự đồng bộ vị trí đồ mang theo khi nhân vật di chuyển (*"Theo người giữ"* trên Sổ tay), chặn số lượng âm/`NaN`/`Infinity`, chặn thực thể ma trong `events[].actor_entity_ids`, chặn tự gắn `deleted` hoặc gán chủ đồ cho thực thể `deleted`/`pruned_by_rollback`, đồng thời bắt buộc khai **cả `acquisition_basis` (4 nguồn chuẩn) VÀ `acquisition_reason`** (kèm câu nhắc tự suy luận năng lực thực tế & `rulebook_ref`) khi `[Sim-chat]` tạo đồ mới, sửa chữa/phục hồi/giải phong ấn đồ hư hại/hỏng/cạn/phong ấn hoặc tăng số lượng (`quantity`).
  - **Cô lập ký ức, tầm nhìn sự kiện/cảnh & 4 tầng nhập thể (`T1`–`T4`) + Quan sát viên (Quản trị `(...)` luôn song hành)**: tách biệt sự thật thế giới và kiến thức từng nhân vật (`owner_entity_id`); mọi ký ức mới trong `[Sim-chat]` **bắt buộc** khai `source_basis`, chặn gắn `confirmed` cho nguồn tin đồn/nghe lỏm/suy đoán (phân tách rõ `epistemic_status` = độ xác thực nguồn khách quan vs. độ tin chủ quan theo tính cách ghi trong `content`/tags), và bắt buộc `alteration_reason` khi tẩy xóa hoặc hạ cấp ký ức `confirmed`. Sự kiện hỗ trợ `visibility_scope` (`colocated` mặc định | `witnesses_only` | `public` | `outchat_only`) + `witness_entity_ids` (chỉ nhân chứng thấy/nghe trọn vẹn; nghe lõm bõm/nhầm ghi ở `memories` riêng) giúp `load_turn_context(active_entity_ids=...)`, `scene_continuity`, mạch thường và tìm kiếm theo nhóm cảnh `search_world_records(owner_entity_ids=[...])` không rò rỉ bí mật khác cảnh. Chặn đổi trực tiếp chủ ký ức và gắn nhãn hệ thống trong `[Sim-chat]`, cho phép phép thuật tự nhiên khôi phục ký ức thường bị tẩy trong `[Sim-chat]` (với `alteration_reason`) trong khi khóa cứng ký ức bị xóa ở `[Out-chat]` và ký ức cấy `T3`; ghi cứng ký ức nhận thức `t2_detach_awareness` & bảo toàn nhật ký xuyên xác `T2`; khóa cứng `T3` bền vững qua thoát thể (chặn cấy thêm `meta` khi đang nhập `T3`); xóa ký ức thoát thể `T4` (tự chuyển vỏ rỗng gắn `is_empty_vessel: true` về `inanimate` và bảo vệ khỏi tự hành động/sửa lõi tự chủ).
  - **Sẵn sàng chơi dài & sau `/compact`**: cửa sổ ký ức `memories_per_entity_limit` + FTS5 tiếng Việt, báo cáo gọn **`context_report`** (nhân vật trong cảnh, số ký ức/sự kiện đã nạp vs. bị cắt & ước lượng dung lượng), tự đóng dấu `world_time` lên sự kiện cho tính bù thời gian tuyến tính `scene_continuity` & cảnh báo **`TIME_JUMP_DUE_THREADS`** cho mạch sắp đến hạn (tự tắt trên thế giới phi tuyến), cùng chỉ mục dòng `rulebook_ref` giúp AI sau `/compact` chỉ mở đọc lại đúng đoạn luật cần đối chiếu.
- **Tích hợp đầy đủ cho Antigravity** (skill `/sim` < 5 KB + bộ hooks tự động Auto-GC / bơm UUID phiên / giữ kỷ luật commit) **và tương thích chuẩn MCP stdio** với Claude Desktop, Claude Code, Cursor.
- **Sổ tay Thế giới (World Atlas)**: giao diện web tiếng Việt chỉ đọc tuyệt đối (`mode=ro`, chặn mọi phương thức ghi HTTP) hiển thị **Góc nhìn trong thế giới (`Quản trị (...) song hành`)**, huy hiệu **Khóa Quản trị / Mặc định suy luận**, **Sơ đồ kết nối địa điểm & quan hệ**, bộ lọc **mạch sắp đến hạn**, huy hiệu **`Chỉ nhân chứng`** & **`Ngoài cửa sổ (FTS5)`**, quyền Quan sát viên, nhật ký xuyên xác `T2`, dòng thời gian sạch sau `reset_world` — dùng mượt trên cả máy tính lẫn điện thoại qua LAN / Tailscale.

### Yêu cầu môi trường

- **Python >= 3.10** có hỗ trợ **SQLite FTS5** (mặc định có sẵn trên bộ cài Python chính thức cho Windows, macOS và Linux).
- **Git** và ứng dụng **Antigravity** (hoặc bất kỳ MCP stdio client nào như Claude Desktop / Claude Code / Cursor).

---

## Giao diện Sổ tay Thế giới (Dữ liệu mẫu giả lập)

| Giao diện Máy tính (`127.0.0.1:8765`) | Giao diện Điện thoại (LAN / Tailscale) |
| :---: | :---: |
| <img src="./docs/atlas-desktop.png" alt="Sổ tay Thế giới — Bản Máy tính" width="560" /> | <img src="./docs/atlas-mobile.png" alt="Sổ tay Thế giới — Bản Điện thoại" width="240" /> |

---

## Luồng vận hành phân tầng (`[Out-chat]` / `[Sim-chat]`)

```mermaid
flowchart TD
    User["Đầu vào người dùng"] --> Classify{"Phân loại tầng (Mục 8)"}
    Classify -- "( ... ) Tầng Quản trị [Out-chat]" --> Outchat["apply_outchat_command / rollback_to_revision"]
    Classify -- "Hành động / Lời nói / Suy nghĩ [Sim-chat]" --> Load["1. load_turn_context (ký ức cô lập, luật, scene_continuity)"]
    Load --> Reason["2. Suy luận theo 24 mục Luật nền gốc"]
    Reason --> Commit["3. commit_sim_turn (khóa revision + rào chắn T3 / luật / vật phẩm)"]
    Commit --> Narrate["4. Xuất lời kể [Sim-chat] tự nhiên"]

    Outchat --> DB[("SQLite cô lập mỗi phiên (WAL + FTS5 + trigger khóa audit)")]
    Load --> DB
    Commit --> DB
    DB -. "Tuyệt đối chỉ đọc (mode=ro)" .-> Atlas["Sổ tay Thế giới (PC / Điện thoại qua LAN & Tailscale)"]
```

---

## Hướng dẫn cài đặt tự động cho Antigravity

> **Dành cho Antigravity trên máy mới**: Khi người dùng dán link repository này và yêu cầu *"tải về cài cho tôi"* (hoặc tương tự), hãy thực hiện tuần tự đúng 4 bước dưới đây:

1. **Clone repository về máy**:
   ```bash
   git clone https://github.com/skyness0208/layered-simworld.git SimWorld
   cd SimWorld
   ```
   *(Nếu người dùng chỉ định thư mục khác, clone vào đúng thư mục đó.)*

2. **Chạy script cài đặt tự động `setup.py`**:
   - Trên Windows:
     ```powershell
     python setup.py
     ```
   - Trên macOS / Linux:
     ```bash
     python3 setup.py
     ```
   Script sẽ tự động:
   - Kiểm tra phiên bản Python >= 3.10 và khả năng chạy SQLite FTS5.
   - Tạo sẵn 2 thư mục dữ liệu `data/worlds/` và `data/runtime/`.
   - Tự sinh `.agents/mcp_config.json` và `.agents/hooks.json` theo đúng đường dẫn `sys.executable` đang chạy và vị trí thư mục thực tế của máy mới.
   - Tự động chạy toàn bộ bộ kiểm thử `unittest`.

3. **Chạy lại lệnh kiểm thử đầy đủ để xác nhận 100% PASS**:
   - Trên Windows:
     ```powershell
     python -W default -m unittest discover -s tests -v
     ```
   - Trên macOS / Linux:
     ```bash
     python3 -W default -m unittest discover -s tests -v
     ```
   Đảm bảo toàn bộ **67 bài test** trả về `OK` (0 warning, 0 error; bộ test hoàn toàn hermetic nên chạy xanh ngay cả trước khi chạy `setup.py`. Khi muốn đo sức bền 1.000 lượt tùy chọn mà không làm chậm `setup.py`, chạy riêng `python tests/stress_soak.py --turns 1000`).

### Tiện ích kiểm tra sức khỏe & sao lưu / khôi phục DB

```bash
python -m sim_engine.db health <conversation_id>
python -m sim_engine.db backup <conversation_id>
python -m sim_engine.db restore data/backups/<ten_file_sao_luu>.db <conversation_id_dich>
```
`health` chạy chỉ đọc tuyệt đối (`integrity_check`, `foreign_key_check`, `user_version` và đối khớp FTS5); `backup`/`restore` dùng API sao lưu trực tuyến an toàn WAL kèm SHA-256 manifest, kiểm tra trước đủ 12 bảng lõi SimWorld (không bao giờ ghi đè tệp lỗi lên DB sống) và tự sao lưu dự phòng trước khi ghi đè (`reset_world` cũng tự tạo bản sao lưu vật lý vào `data/backups/`).

4. **Nhắc người dùng hoàn tất bước kích hoạt trên giao diện Antigravity**:
   - Mở thư mục `SimWorld` vừa cài làm **Project** (Workspace) trong Antigravity.
   - Bật layout **`Software Engineering`** (nếu chưa bật) để Antigravity nạp đầy đủ MCP server và lifecycle hooks của dự án.
   - **Khởi động lại Antigravity 1 lần** để hệ thống nhận cấu hình mới trong `.agents/mcp_config.json` và `.agents/hooks.json`.
   - Mở một cuộc trò chuyện mới trong Project và gõ `/sim` để bắt đầu mô phỏng.

---

## Dùng với Claude Desktop, Claude Code hoặc Cursor (MCP stdio chuẩn)

Lõi `sim_engine/mcp_server.py` chạy theo giao thức **MCP chuẩn (JSON-RPC 2.0 over stdio)** và **Sổ tay Thế giới** chạy độc lập, nên bạn có thể gắn vào Claude Desktop, Claude Code hoặc Cursor qua cấu hình MCP:

```json
{
  "mcpServers": {
    "sim-db": {
      "command": "python3",
      "args": ["/duong-dan-toi/layered-simworld/sim_engine/mcp_server.py"],
      "env": {
        "PYTHONUTF8": "1",
        "SIMWORLD_DATA_DIR": "/duong-dan-toi/layered-simworld/data/worlds"
      }
    }
  }
}
```

- **Trên Antigravity**: tự động hoàn toàn (skill `/sim`, tự bơm UUID `conversation_id`, hook `Stop` giữ kỷ luật commit, Auto-GC dọn `.db` mồ côi).
- **Trên Claude Desktop / Claude Code / Cursor**: toàn bộ 7 tool MCP, khóa cứng SQLite (T1–T4, cô lập ký ức, Rollback) và Sổ tay Thế giới hoạt động y hệt; bạn chỉ cần dán quy trình từ `.agents/skills/sim/SKILL.md` + `mô phỏng phân tầng_bản chính.txt` vào Project Instructions / `CLAUDE.md` / `.cursor/rules` và chọn một tên `conversation_id` cố định cho mỗi thế giới (ví dụ `"the_gioi_01"`).

---

## Sử dụng nhanh trong Antigravity

- Gõ **`/sim`** trong một cuộc trò chuyện mới để khởi tạo phiên mô phỏng phân tầng và tạo tệp SQLite riêng cho phiên đó.
- **`[Out-chat]`** — dùng ngoặc tròn `(...)` để thiết lập thế giới, nhân vật, luật, tiền đề, vào/rời góc nhìn Quan sát viên (tầng Quản trị `(...)` luôn hoạt động song hành), nhập thể (`T1`–`T4`), thoát thể, hoặc phủ nhận sự kiện (rollback).
- **`[Sim-chat]`** — nhập hành động tự nhiên, lời thoại `"..."`, suy nghĩ nội tâm `/.../` để diễn biến thế giới vận hành theo chu trình chuẩn `Load → Commit → Narrate`.
- Khi phiên chat dài (30–60 lượt), bạn có thể gõ **`/compact`** để nén gọn khung chat mà **không ảnh hưởng dữ liệu trong SQLite** — lượt sau AI vẫn nạp lại đầy đủ World State chuẩn từ DB, và khi gặp cảnh báo/lỗi đặc thù sẽ dựa vào chỉ mục `rulebook_ref` để mở đối chiếu đúng đoạn dòng trong `luat_nen_goc.txt` (không cần đọc lại cả 628 dòng).

---

## Mở Sổ tay Thế giới (World Atlas — Chỉ đọc)

Sổ tay Thế giới mở tệp SQLite ở chế độ **chỉ đọc tuyệt đối** (`mode=ro`, `query_only=ON`) và chặn toàn bộ phương thức ghi HTTP (`POST`, `PUT`, `DELETE`, `PATCH`), đảm bảo không bao giờ làm hỏng hay khóa file thế giới đang chơi.

### 1. Xem trên máy tính (PC)

- **Windows**: nhấp đúp tệp **`Mo_Bang_Theo_Doi.bat`** ở thư mục gốc (`http://127.0.0.1:8765`, tự động thử cổng kế tiếp nếu bận và tự mở trình duyệt).
- **macOS / Linux**:
  ```bash
  python3 viewer/server.py --open-browser
  ```

### 2. Xem trên điện thoại (Tailscale hoặc Wi-Fi LAN tin cậy)

- **Chỉ mở riêng qua Tailscale (khuyên dùng khi ở Wi-Fi công cộng / quán cà phê)**:
  ```bash
  python viewer/server.py --tailscale-only --port 8765
  ```
  *(macOS/Linux dùng `python3` — máy chủ chỉ bind đúng IP Tailscale `100.64.0.0/10` và tự từ chối nếu chưa bật Tailscale, tránh lộ quyền đọc ra mạng Wi-Fi công cộng.)*
- **Windows (Wi-Fi nhà tin cậy + Tailscale)**: nhấp đúp tệp **`Mo_Bang_Theo_Doi_Dien_Thoai.bat`** ở thư mục gốc (`0.0.0.0:8765`, tự in sẵn link **Tailscale** `http://100.x.y.z:8765` và link **Wi-Fi LAN**; tránh dùng chế độ `0.0.0.0` ở Wi-Fi công cộng).
- **macOS / Linux (Wi-Fi nhà tin cậy + Tailscale)**:
  ```bash
  python3 viewer/server.py --host 0.0.0.0 --port 8765
  ```

### 3. Kết nối điện thoại đầy đủ (Remote Control + Tailscale)

1. **Cài Tailscale** trên cả máy tính và điện thoại, đăng nhập cùng một tài khoản Tailscale (mạng riêng mã hóa, không cần mở port router).
2. **Chơi trực tiếp qua Remote Control**: dùng **Remote Control** trên điện thoại để gửi lệnh `/sim`, `[Out-chat]` và `[Sim-chat]` vào phiên Antigravity trên máy tính.
3. **Xem Sổ tay Thế giới song song**: chạy `Mo_Bang_Theo_Doi_Dien_Thoai.bat` trên PC, rồi mở trình duyệt điện thoại vào đúng địa chỉ **Tailscale** (`http://100.x.y.z:8765`) hiển thị trên cửa sổ dòng lệnh (bật nút **Tự làm mới** nếu muốn).
4. *(Nếu lần đầu điện thoại không vào được cổng `8765` trên Windows)*: cho phép `python` đi qua **Windows Defender Firewall** cho mạng Private / Tailscale.

---

## Cấu trúc thư mục, Bảo mật Git & Giấy phép

```text
layered-simworld/
├── setup.py                              # Script cài đặt tự động đa nền tảng
├── README.md                             # Tài liệu tiếng Anh (trang chủ GitHub)
├── README.vi.md                          # Tài liệu tiếng Việt đầy đủ (tệp này)
├── LICENSE                               # Giấy phép MIT
├── Mo_Bang_Theo_Doi.bat                  # Mở Sổ tay Thế giới cục bộ (Windows)
├── Mo_Bang_Theo_Doi_Dien_Thoai.bat       # Mở Sổ tay Thế giới cho LAN / Tailscale (Windows)
├── mô phỏng phân tầng_bản chính.txt      # Bản văn luật nền gốc (nguyên văn)
├── docs/                                 # Ảnh minh họa từ dữ liệu giả lập
├── .agents/
│   ├── mcp_config.example.json           # Mẫu cấu hình MCP (không chứa đường dẫn máy)
│   ├── hooks.example.json                # Mẫu cấu hình hooks (không chứa đường dẫn máy)
│   ├── sim_hooks.py                      # Bộ xử lý lifecycle hooks cho /sim
│   └── skills/sim/                       # Skill /sim và bản sao nguyên văn luật nền
├── sim_engine/                           # Lõi SQLite (WAL + FTS5), MCP server & Auto-GC
├── viewer/                               # Máy chủ & giao diện web Sổ tay Thế giới (chỉ đọc)
├── tests/                                # 67 bài kiểm thử tự động (unittest)
├── .github/workflows/ci.yml              # CI tự động (Linux/Windows/macOS × Python 3.10-3.13)
└── data/
    ├── worlds/.gitkeep                   # Chứa tệp SQLite thế giới (được .gitignore bỏ qua)
    └── runtime/.gitkeep                  # Chứa trạng thái phiên tạm (được .gitignore bỏ qua)
```

- **Bảo mật dữ liệu cá nhân**: `.gitignore` chặn tuyệt đối `data/worlds/*.db*`, `data/backups/`, `data/runtime/*.state.json`, `__pycache__/`, `*.pyc`, `*.bak`, và cấu hình mang đường dẫn cục bộ `.agents/mcp_config.json`, `.agents/hooks.json`.
- **Giấy phép**: Mã nguồn phát hành theo **[MIT License](./LICENSE)**. Văn bản luật nền gốc (`mô phỏng phân tầng_bản chính.txt` và `.agents/skills/sim/references/luat_nen_goc.txt`) thuộc quyền tác giả `skyness0208`.
