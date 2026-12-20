import unittest

from campus_brief.config import (
    DEFAULT_SECTIONS,
    parse_brief_times,
    parse_settings_md,
    parse_timezone,
    render_with_template,
)


SAMPLE_SETTINGS = """# Cấu hình Campus Brief

## Lịch và hiển thị

- `timezone`: `+07:00`
- `brief_times`: `07:30, 20:15`
- `brief_window_minutes`: `180`
- `check_interval_minutes`: `10`
- `output_md`: `out/brief.md`
- `template_md`: `custom.md`
- `doc_title`: `Tin học tập`
- `brief_title`: `📣 Tổng hợp`
- `send_empty_brief`: `true`

## Nguồn tin

| Nguồn | Bật | Chế độ | Chu kỳ (phút) | Ghi chú |
| --- | --- | --- | --- | --- |
| `canvas` | `on` | `instant` | `20` | Canvas |
| `oias` | `on` | `brief` | `45` | OIAS |
| `dorm` | `on` | `both` | `30` | Dorm |
| `example_rss` | `on` | `brief` | `60` | https://example.edu/rss.xml |

## Thứ tự mục hiển thị

- [x] `notices` - Tin trường
- [ ] `grades` - Ẩn điểm
- [x] `deadlines` - Hạn nộp
- [x] `exams` - Lịch thi

## Tên môn rút gọn

| Tên gốc trên Canvas | Tên hiển thị |
| --- | --- |
| `자료구조` | `Data Structures` |
| `운영체제` | `Operating Systems` |

## Bộ lọc OIAS

- `want`: `visa|scholarship`
- `drop`: `job`
- `exclude_graduate_only`: `false`
- `exclude_davinci_only`: `true`
"""


class TestConfigMd(unittest.TestCase):
    def test_parse_timezone(self):
        self.assertEqual(parse_timezone("+09:00").utcoffset(None).total_seconds(), 9 * 3600)
        self.assertEqual(parse_timezone("UTC+7").utcoffset(None).total_seconds(), 7 * 3600)
        self.assertEqual(parse_timezone("KST").utcoffset(None).total_seconds(), 9 * 3600)
        with self.assertRaises(ValueError):
            parse_timezone("invalid")

    def test_parse_brief_times(self):
        self.assertEqual(parse_brief_times("08:00"), ((8, 0),))
        self.assertEqual(parse_brief_times("20:15, 07:30, 07:30"), ((7, 30), (20, 15)))
        self.assertEqual(parse_brief_times("off"), ())
        with self.assertRaises(ValueError):
            parse_brief_times("25:00")

    def test_parse_settings_md_full(self):
        cfg = parse_settings_md(SAMPLE_SETTINGS)
        self.assertEqual(cfg.timezone_str, "+07:00")
        self.assertEqual(cfg.brief_times, ((7, 30), (20, 15)))
        self.assertEqual(cfg.brief_window_minutes, 180)
        self.assertEqual(cfg.check_interval_minutes, 10)
        self.assertEqual(cfg.output_md, "out/brief.md")
        self.assertEqual(cfg.doc_title, "Tin học tập")
        self.assertEqual(cfg.brief_title, "📣 Tổng hợp")
        self.assertTrue(cfg.send_empty_brief)

        self.assertEqual(cfg.sources["canvas"].mode, "instant")
        self.assertEqual(cfg.sources["canvas"].interval_minutes, 20)
        self.assertEqual(cfg.sources["oias"].mode, "brief")
        self.assertTrue(cfg.sources["dorm"].enabled)
        self.assertEqual(cfg.sources["example_rss"].options["url"], "https://example.edu/rss.xml")

        self.assertEqual(cfg.sections, ["notices", "deadlines", "exams"])
        self.assertEqual(cfg.course_names["자료구조"], "Data Structures")
        self.assertEqual(cfg.course_names["운영체제"], "Operating Systems")
        self.assertEqual(cfg.oias_filter["want"], "visa|scholarship")
        self.assertFalse(cfg.oias_filter["exclude_graduate_only"])
        self.assertTrue(cfg.oias_filter["exclude_davinci_only"])

    def test_render_with_template_order_and_custom_placeholders(self):
        sections_map = {
            "deadlines": "## Cần làm\n- Bài 1",
            "notices": "## Tin trường\n- OIAS",
            "exams": "## Lịch thi\n- Thi cuối kỳ",
        }
        md = render_with_template(
            "# {{title}}\n\n{{updated}}\n\n{{sections}}\n",
            title="Test Doc",
            updated="Updated now",
            sections_map=sections_map,
            section_order=["notices", "deadlines"],
        )
        self.assertIn("# Test Doc", md)
        self.assertLess(md.index("## Tin trường"), md.index("## Cần làm"))
        self.assertNotIn("## Lịch thi", md)

        custom = render_with_template(
            "Title: {{title}}\n{{exams}}\n---\n{{notices}}",
            title="Custom",
            updated="Now",
            sections_map=sections_map,
            section_order=list(DEFAULT_SECTIONS),
        )
        self.assertLess(custom.index("## Lịch thi"), custom.index("## Tin trường"))


if __name__ == "__main__":
    unittest.main()
