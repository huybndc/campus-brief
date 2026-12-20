from datetime import datetime
from pathlib import Path
import tempfile
import unittest

from campus_brief.canvas_feed import KST
from campus_brief.config import parse_settings_md
from campus_brief.sources import SOURCE_CLASSES, available_sources, build_sources, register_source
from campus_brief.sources.base import BaseNoticeSource
from campus_brief.sources.dorm import DormSource, parse_dorm_page
from campus_brief.sources.example_rss import ExampleRssSource, parse_rss_xml
from campus_brief.sources.oias import OiasSource, parse_oias_page

DORM_HTML = """
<table>
<tr>
  <td><span>[공지]</span><a href="/community.php?act=view&amp;uid=101">기숙사 퇴사 안내</a>
      <a href="/community.php?act=view&amp;uid=101">Dormitory Move-out Notice</a></td>
  <td class="board_date">2026-12-20</td>
</tr>
</table>
"""

OIAS_HTML = """
<table>
<tr>
  <td><a data-article-no="501"><span class="b-title">[비자] 외국인 등록증 연장 안내</span></a></td>
  <td>2026.12.20</td>
</tr>
<tr>
  <td><a data-article-no="502"><span class="b-title">[채용] 조교 모집 안내</span></a></td>
  <td>2026.12.20</td>
</tr>
</table>
"""

RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <title>CS Dept</title>
  <item>
    <title>Scholarship Application Open</title>
    <link>https://cs.example.edu/1</link>
    <guid>cs-1</guid>
    <pubDate>Sun, 20 Dec 2026 09:00:00 +0900</pubDate>
  </item>
</channel></rss>
"""


class DummyCustomSource(BaseNoticeSource):
    name = "custom_club"
    label = "Câu lạc bộ"
    icon = "🎯"

    def parse(self, raw):
        return raw or []


class TestSources(unittest.TestCase):
    def test_parsers(self):
        dorm_rows = parse_dorm_page(DORM_HTML)
        self.assertEqual(len(dorm_rows), 1)
        self.assertEqual(dorm_rows[0]["uid"], "101")
        self.assertEqual(dorm_rows[0]["title_en"], "Dormitory Move-out Notice")

        oias_rows = parse_oias_page(OIAS_HTML)
        self.assertEqual(len(oias_rows), 2)
        self.assertEqual(oias_rows[0]["uid"], "501")
        self.assertEqual(oias_rows[0]["date"], "2026-12-20")

        rss_rows = parse_rss_xml(RSS_XML)
        self.assertEqual(len(rss_rows), 1)
        self.assertEqual(rss_rows[0]["title"], "Scholarship Application Open")
        self.assertEqual(rss_rows[0]["date"], "2026-12-20")

    def test_oias_filter_and_brief_mode(self):
        with tempfile.TemporaryDirectory() as td:
            now = datetime(2026, 12, 20, 10, 0, tzinfo=KST)
            pushed = []
            pages = [OIAS_HTML]
            src = OiasSource(
                Path(td) / "oias.json",
                push=lambda p: pushed.append(p) or True,
                clock=lambda: now,
                fetch=lambda: pages[0],
                mode="brief",
            )
            # First run records baseline silently
            self.assertTrue(src.tick())
            self.assertEqual(pushed, [])
            self.assertEqual(src.recent_items(), [])

            # Second run with a new visa notice -> mode="brief" queues without instant push
            pages[0] = OIAS_HTML + """
            <tr>
              <td><a data-article-no="503"><span class="b-title">[장학] 2027년 1학기 장학금 신청</span></a></td>
              <td>2026.12.20</td>
            </tr>
            """
            self.assertTrue(src.tick())
            self.assertEqual(pushed, [])
            recent = src.recent_items()
            self.assertEqual(len(recent), 1)
            self.assertEqual(recent[0]["uid"], "503")
            self.assertEqual(recent[0]["source"], "oias")

    def test_custom_source_registration_and_health_alert(self):
        orig = dict(SOURCE_CLASSES)
        try:
            register_source("custom_club", DummyCustomSource)
            self.assertIn("custom_club", available_sources())
            cfg = parse_settings_md(
                "## Nguồn tin\n| Nguồn | Bật | Chế độ | Chu kỳ |\n| --- | --- | --- | --- |\n| `custom_club` | `on` | `both` | `15` |\n"
            )
            with tempfile.TemporaryDirectory() as td:
                alerts = []
                now = datetime(2026, 12, 20, 10, 0, tzinfo=KST)
                built = build_sources(cfg, td, alert=lambda p: alerts.append(p) or True, clock=lambda: now)
                self.assertEqual(len(built), 1)
                self.assertIsInstance(built[0], DummyCustomSource)
                # 3 consecutive failures -> 1 alert
                for _ in range(3):
                    self.assertFalse(built[0].tick())
                self.assertEqual(len(alerts), 1)
                self.assertIn("đang lỗi", alerts[0]["title"])
        finally:
            SOURCE_CLASSES.clear()
            SOURCE_CLASSES.update(orig)


if __name__ == "__main__":
    unittest.main()
