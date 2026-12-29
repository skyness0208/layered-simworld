# SimWorld — Hệ thống Mô phỏng Phân tầng cho Antigravity

**SimWorld** là bộ công cụ vận hành **Hệ thống mô phỏng phân tầng (`[Out-chat]` / `[Sim-chat]`)** trên Antigravity, chạy hoàn toàn bằng **thư viện chuẩn Python** (không cần `pip install`):

- **Cơ sở dữ liệu cô lập theo phiên**: mỗi cuộc trò chuyện `/sim` có một tệp SQLite riêng (`WAL + FTS5`) trong `data/worlds/`, quản lý cây phiên bản kiểu Git (rollback, nhánh song song, cô lập ký ức theo thực thể, khóa cứng `T3`, xóa ký ức thoát thể `T4`).
- **Tích hợp sẵn cho Antigravity**: MCP server `sim-db`, skill `/sim` kèm trọn vẹn văn bản luật nền gốc, và bộ lifecycle hooks tự động (`SessionStart` Auto-GC, `PreToolUse` bơm `conversation_id`, `PostToolUse` & `Stop` giữ kỷ luật commit).
- **Sổ tay Thế giới (World Atlas)**: giao diện web **tuyệt đối chỉ đọc** để tra cứu nhân vật, địa điểm, vật phẩm, luật thế giới, ký ức, dòng thời gian trên cả PC lẫn điện thoại.

### Yêu cầu môi trường

- **Python >= 3.10** có hỗ trợ **SQLite FTS5** (mặc định có sẵn trên bộ cài Python chính thức cho Windows, macOS và Linux).
- **Git** và ứng dụng **Antigravity**.

---

## Hướng dẫn cài đặt tự động cho Antigravity

> **Dành cho Antigravity trên máy mới**: Khi người dùng dán link repository này và yêu cầu *"tải về cài cho tôi"* (hoặc tương tự), hãy thực hiện tuần tự đúng 4 bước dưới đây:

1. **Clone repository về máy**:
   ```bash
   git clone <LINK_REPO> SimWorld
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
   Đảm bảo toàn bộ test trả về `OK` (không có lỗi hay thất bại).

4. **Nhắc người dùng hoàn tất bước kích hoạt trên giao diện Antigravity**:
   - Mở thư mục `SimWorld` vừa cài làm **Project** (Workspace) trong Antigravity.
   - Bật layout **`Software Engineering`** (nếu chưa bật) để Antigravity nạp đầy đủ MCP server và lifecycle hooks của dự án.
   - **Khởi động lại Antigravity 1 lần** để hệ thống nhận cấu hình mới trong `.agents/mcp_config.json` và `.agents/hooks.json`.
   - Mở một cuộc trò chuyện mới trong Project và gõ `/sim` để bắt đầu mô phỏng.

---

## Sử dụng nhanh trong Antigravity

- Gõ **`/sim`** trong một cuộc trò chuyện mới để khởi tạo phiên mô phỏng phân tầng và tạo tệp SQLite riêng cho phiên đó.
- **`[Out-chat]`** — dùng ngoặc tròn `(...)` để thiết lập thế giới, nhân vật, luật, tiền đề, chuyển chế độ quan sát viên / quản trị, nhập thể (`T1`–`T4`), thoát thể, hoặc phủ nhận sự kiện (rollback).
- **`[Sim-chat]`** — nhập hành động tự nhiên, lời thoại `"..."`, suy nghĩ nội tâm `/.../` để diễn biến thế giới vận hành theo chu trình chuẩn `Load → Commit → Narrate`.
- Các cuộc trò chuyện thông thường không gõ `/sim` sẽ không bị ảnh hưởng bởi skill hay hook của SimWorld.

---

## Mở Sổ tay Thế giới (World Atlas — Chỉ đọc)

Sổ tay Thế giới mở tệp SQLite ở chế độ **chỉ đọc tuyệt đối** (`mode=ro`, `query_only=ON`) và chặn toàn bộ phương thức ghi HTTP (`POST`, `PUT`, `DELETE`, `PATCH`), đảm bảo không bao giờ làm hỏng hay khóa file thế giới đang chơi.

### 1. Xem trên máy tính (PC)

- **Windows**: nhấp đúp tệp **`Mo_Bang_Theo_Doi.bat`** ở thư mục gốc.
  - Máy chủ lắng nghe cục bộ tại `http://127.0.0.1:8765` (tự động đổi sang cổng kế tiếp nếu 8765 đang bận) và tự mở trình duyệt.
- **macOS / Linux**:
  ```bash
  python3 viewer/server.py --open-browser
  ```

### 2. Xem trên điện thoại (Wi-Fi LAN hoặc Tailscale)

- **Windows**: nhấp đúp tệp **`Mo_Bang_Theo_Doi_Dien_Thoai.bat`** ở thư mục gốc.
  - Máy chủ lắng nghe `0.0.0.0:8765` (chỉ đọc) và tự động in ra sẵn đường dẫn **Tailscale** (`http://100.x.y.z:8765`) cùng đường dẫn **Wi-Fi LAN** (`http://192.168.x.x:8765`) ngay trên màn hình cửa sổ dòng lệnh.
- **macOS / Linux**:
  ```bash
  python3 viewer/server.py --host 0.0.0.0 --port 8765
  ```

### 3. Kết nối điện thoại đầy đủ (Remote Control + Tailscale)

Để vừa chơi `/sim` vừa mở Sổ tay Thế giới trực tiếp trên điện thoại dù không ngồi trước máy tính:

1. **Cài Tailscale** trên cả máy tính và điện thoại, đăng nhập cùng một tài khoản Tailscale (tạo mạng riêng mã hóa, không cần mở port router).
2. **Chơi trực tiếp qua Remote Control**: dùng tính năng **Remote Control** trên điện thoại để gửi tin nhắn `/sim`, lệnh `[Out-chat]` và diễn biến `[Sim-chat]` vào phiên Antigravity đang chạy trên máy tính.
3. **Xem Sổ tay Thế giới song song**: chạy `Mo_Bang_Theo_Doi_Dien_Thoai.bat` trên máy tính, rồi mở trình duyệt điện thoại vào đúng địa chỉ **Tailscale** (`http://100.x.y.z:8765`) hiển thị trong cửa sổ terminal (có thể bật nút **Tự làm mới** trên giao diện web).
4. *(Nếu lần đầu điện thoại không truy cập được cổng `8765` trên Windows)*: cho phép ứng dụng `python` đi qua **Windows Defender Firewall** cho mạng Private / Tailscale.

---

## Cấu trúc thư mục & Bảo mật dữ liệu cá nhân

```text
SimWorld/
├── setup.py                              # Script cài đặt tự động đa nền tảng
├── README.md                             # Tài liệu hướng dẫn này
├── Mo_Bang_Theo_Doi.bat                  # Mở Sổ tay Thế giới cục bộ (Windows)
├── Mo_Bang_Theo_Doi_Dien_Thoai.bat       # Mở Sổ tay Thế giới cho LAN / Tailscale (Windows)
├── mô phỏng phân tầng_bản chính.txt      # Bản văn luật nền gốc (nguyên văn)
├── .agents/
│   ├── mcp_config.example.json           # Mẫu cấu hình MCP (không chứa đường dẫn máy)
│   ├── hooks.example.json                # Mẫu cấu hình hooks (không chứa đường dẫn máy)
│   ├── sim_hooks.py                      # Bộ xử lý lifecycle hooks cho /sim
│   └── skills/sim/                       # Skill /sim và bản sao nguyên văn luật nền
├── sim_engine/                           # Lõi SQLite (WAL + FTS5), MCP server & Auto-GC
├── viewer/                               # Máy chủ & giao diện web Sổ tay Thế giới (chỉ đọc)
├── tests/                                # Bộ kiểm thử tự động (unittest)
└── data/
    ├── worlds/.gitkeep                   # Chứa các tệp SQLite thế giới (được .gitignore bỏ qua)
    └── runtime/.gitkeep                  # Chứa trạng thái phiên tạm (được .gitignore bỏ qua)
```

### Chính sách bảo mật Git (`.gitignore`)

- **Không bao giờ đưa dữ liệu chơi cá nhân lên Git**: toàn bộ `data/worlds/*.db`, `*.db-wal`, `*.db-shm`, `data/runtime/*.state.json`, `__pycache__/`, `*.pyc`, `*.bak` và tệp tạm đều bị loại trừ bởi `.gitignore`.
- **Không bao giờ đưa đường dẫn riêng của máy lên Git**: `.agents/mcp_config.json` và `.agents/hooks.json` được tạo cục bộ bởi `python setup.py` và nằm trong `.gitignore`; trên repo chỉ lưu 2 mẫu sạch `.agents/mcp_config.example.json` và `.agents/hooks.example.json`.
