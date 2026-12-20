# Cấu hình Campus Brief

Sửa trực tiếp file này để đổi giờ thông báo, bật/tắt nguồn tin, đổi thứ tự mục hiển thị hoặc chỉnh bộ lọc. Khởi động lại dịch vụ (hoặc chờ lượt quét tiếp theo) để áp dụng.

## Lịch và hiển thị

- `timezone`: `+09:00`
- `brief_times`: `08:00`
- `brief_window_minutes`: `360`
- `check_interval_minutes`: `15`
- `output_md`: `data/campus-brief.md`
- `template_md`: `template.md`
- `doc_title`: `Campus Brief - Thông báo`
- `brief_title`: `☀️ Bản tin sáng`
- `send_empty_brief`: `false`

> Có thể đặt nhiều khung giờ bản tin, cách nhau bằng dấu phẩy, ví dụ `08:00, 20:00`. Để `off` nếu chỉ muốn nhận thông báo tức thì.

## Nguồn tin

| Nguồn | Bật | Chế độ | Chu kỳ (phút) | Ghi chú |
| --- | --- | --- | --- | --- |
| `canvas` | `on` | `both` | `15` | Thông báo, hạn nộp, lịch thi, điểm từ Canvas LMS |
| `oias` | `on` | `both` | `30` | Thông báo Phòng Quốc tế CAU (OIAS) |
| `dorm` | `off` | `both` | `30` | Thông báo Ký túc xá CAU Seoul (đổi sang `on` nếu ở KTX) |
| `example_rss` | `off` | `brief` | `60` | Nguồn mẫu RSS/Atom để tự thêm trang trường/khoa |

> Chế độ gửi: `instant` (chỉ báo ngay khi có bài mới), `brief` (chỉ gom vào bản tin theo giờ), `both` (vừa báo ngay vừa đưa vào bản tin).

## Thứ tự mục hiển thị

Đánh dấu `[x]` để hiện, `[ ]` để ẩn. Đổi thứ tự dòng để đổi bố cục trên cả file `.md` và Google Docs.

- [x] `deadlines` - Cần làm (hạn nộp bài tập, quiz, bài không hạn)
- [x] `exams` - Lịch thi sắp tới
- [x] `notices` - Thông báo ngoài Canvas (OIAS, Ký túc xá, nguồn mở rộng)
- [x] `grades` - Điểm mới công bố
- [x] `fresh` - Mới nhận trong 48 giờ
- [x] `older` - Tin cũ hơn theo môn

## Tên môn rút gọn

Thêm các môn tiếng Hàn của bạn để tên hiển thị gọn hơn trên điện thoại và file tổng hợp.

| Tên gốc trên Canvas | Tên hiển thị |
| --- | --- |
| `프로그래밍` | `Programming` |

## Bộ lọc OIAS

- `want`: `비자|체류|외국인\s*등록|장학|등록금|수강|보험|임대차|visa|scholarship|tuition|insurance|alien registration|residence card`
- `drop`: `채용|조교|근로\s*장학|达芬奇|中国|【中`
- `exclude_graduate_only`: `true`
- `exclude_davinci_only`: `true`
