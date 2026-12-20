![Campus Brief Cover](docs/images/cover.png)

# Campus Brief

Gom thông báo từ **Canvas (eClass)**, **Phòng Quốc tế (OIAS)**, **Ký túc xá** và các nguồn tự thêm, dịch sang tiếng Việt, rồi gửi **bản tin sáng** (hoặc theo giờ tuỳ chỉnh) về điện thoại qua **ntfy**, kèm file **Markdown** và **Google Docs - Google Calendar**.

Thuần Python 3.9+, không cần `pip install`, chạy gọn cho 1 người trên VPS Linux.

![Campus Brief Overview](docs/images/overview.png)

## Cài và chạy trong 3 bước

### Bước 1 - Điền `.env`

```bash
cp .env.example .env && chmod 600 .env
```

Mở `.env` và điền 3 thứ tối thiểu:
- `CANVAS_API_TOKEN`: vào eClass -> **Account -> Settings -> Approved Integrations -> + New Access Token**.
- `NTFY_TOPIC`: tự đặt chuỗi ngẫu nhiên (ví dụ `campus-brief-9x8k2m...`), cài app **ntfy** trên điện thoại rồi **Subscribe** đúng chuỗi đó.
- `GEMINI_API_KEY`[^ai]: khoá miễn phí từ [Google AI Studio](https://aistudio.google.com/apikey) để dịch tiếng Hàn/Anh sang tiếng Việt (bỏ trống vẫn chạy, giữ nguyên tiêu đề gốc).

### Bước 2 - Chỉnh `settings.md`

Sửa trực tiếp file `settings.md` (không cần đụng code):
- Đổi múi giờ (`timezone`) và giờ gửi bản tin (`brief_times`, ví dụ `08:00` hoặc `08:00, 20:00`).
- Bật/tắt từng nguồn (`on` / `off`) và chọn cách gửi (`instant` báo ngay - `brief` gom vào bản tin - `both` cả hai).
- Tick `[x]` / `[ ]` và đảo thứ tự dòng để đổi bố cục file `.md` và Google Docs.

Kiểm tra nhanh cấu hình:

```bash
python3 -m campus_brief --check-config
```

### Bước 3 - Chạy thử và bật chạy nền

```bash
# Chạy thử 1 lượt (tạo data/campus-brief.md)
python3 -m campus_brief --once

# Gửi thử bản tin sáng ngay
python3 -m campus_brief --brief-now
```

Chạy nền 24/7 trên VPS (sửa đường dẫn nếu không đặt ở `/opt/campus-brief`):

```bash
sudo cp deploy/campus-brief.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now campus-brief
```

## Tuỳ chọn - Bật Google Docs và Google Calendar

1. Mở [script.google.com](https://script.google.com) -> **New project**, xoá code mẫu rồi dán toàn bộ file `docs/google-apps-script.gs` vào và bấm **Save**.
2. Trên thanh công cụ, chọn hàm **`authorize`** -> bấm **Run** -> **Review permissions** -> chọn tài khoản Google -> bấm **Advanced -> Go to ... (unsafe) -> Allow** (script chỉ đụng đúng lịch `Campus Brief` và tài liệu `Campus Brief - Thông báo` do nó tự tạo).
3. Bấm **Deploy -> New deployment** -> chọn biểu tượng bánh răng -> **Web app** -> `Execute as: Me`, `Who has access: Anyone` -> **Deploy**, rồi copy **Web app URL**.
4. Tạo 1 khoá bí mật dài >= 24 ký tự bằng lệnh:
   ```bash
   openssl rand -base64 24
   ```
   Dán URL vào `GOOGLE_SCRIPT_URL` và khoá vừa tạo vào `GOOGLE_SCRIPT_KEY` trong `.env`. Lần chạy đầu, script sẽ khoá cứng theo key này.
   *(Nếu sau này cập nhật code script, chọn **Deploy -> Manage deployments -> Edit -> New version** để áp dụng.)*

## Thêm nguồn tin mới

1. Tạo file mới trong `campus_brief/sources/` kế thừa `BaseNoticeSource` (xem mẫu ngắn ở `campus_brief/sources/example_rss.py`).
2. Đăng ký tên nguồn vào `SOURCE_CLASSES` trong `campus_brief/sources/__init__.py`.
3. Thêm 1 dòng vào bảng **Nguồn tin** trong `settings.md`.

## Kiểm thử

```bash
python3 -m unittest discover -s tests -v
```

## Tác giả

Quang Huy Dao at Chung-Ang University - huybndc@gmail.com

## Giấy phép

[Apache License 2.0](LICENSE)

[^ai]: Không nhất thiết phải dùng Gemini. Bạn có thể thay bằng `GROQ_API_KEY` (miễn phí, nhanh), bất kỳ API chuẩn OpenAI nào như OpenRouter - OpenAI - DeepSeek - Ollama (`OPENAI_BASE_URL`, `OPENAI_API_KEY`, `OPENAI_MODEL`), hoặc gọi thẳng CLI agent đã đăng nhập sẵn trên VPS qua `AI_CLI_CMD` (ví dụ `claude -p`, `codex exec`, `gemini -p`). Hệ thống tự chọn theo thứ tự: Gemini -> Groq -> OpenAI-compatible -> CLI.
