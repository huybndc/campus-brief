from datetime import datetime
from pathlib import Path
import tempfile
import unittest

from campus_brief.canvas_doc import build_doc_payload
from campus_brief.canvas_feed import KST, brief_slot_due, morning_payload, render_note
from campus_brief.runner import CampusBriefRunner


class TestRunnerAndSchedule(unittest.TestCase):
    def test_brief_slot_due_multiple_slots(self):
        times = ((8, 0), (20, 0))
        # 07:52 -> prep for 08:00
        phase, slot = brief_slot_due(datetime(2026, 12, 20, 7, 52, tzinfo=KST), times, [])
        self.assertEqual((phase, slot), ("prep", "2026-12-20@08:00"))

        # 08:05 -> send 08:00
        phase, slot = brief_slot_due(datetime(2026, 12, 20, 8, 5, tzinfo=KST), times, [])
        self.assertEqual((phase, slot), ("send", "2026-12-20@08:00"))

        # After 08:00 done, 20:05 -> send 20:00
        phase, slot = brief_slot_due(
            datetime(2026, 12, 20, 20, 5, tzinfo=KST), times, ["2026-12-20@08:00"]
        )
        self.assertEqual((phase, slot), ("send", "2026-12-20@20:00"))

    def test_morning_payload_and_doc_include_extra_notices(self):
        now = datetime(2026, 12, 20, 8, 0, tzinfo=KST)
        notices = [
            {
                "source": "oias",
                "source_label": "Phòng Quốc tế",
                "date": "2026-12-20",
                "title": "Visa notice",
                "title_vi": "Gia hạn thẻ cư trú",
                "url": "http://oias.cau.ac.kr/1",
            }
        ]
        pl = morning_payload([], [], now, "test-topic", extra_notices=notices, brief_title="☀️ Bản tin sáng")
        self.assertIsNotNone(pl)
        self.assertIn("1 tin mới", pl["title"])
        self.assertIn("[Phòng Quốc tế] Gia hạn thẻ cư trú", pl["message"])

        md = render_note(
            [],
            now,
            section_order=["notices", "fresh"],
            doc_title="My Campus",
            extra_notices=notices,
        )
        self.assertIn("# My Campus", md)
        self.assertLess(md.index("## Thông báo ngoài Canvas"), md.index("## Mới nhận"))
        self.assertIn("Gia hạn thẻ cư trú", md)

        doc = build_doc_payload(
            [],
            now,
            section_order=["notices", "deadlines"],
            doc_title="My Campus",
            extra_notices=notices,
        )
        self.assertEqual(doc["sections"], ["notices", "deadlines"])
        self.assertEqual(len(doc["notices"]), 1)
        self.assertEqual(doc["notices"][0]["title"], "Gia hạn thẻ cư trú")

    def test_runner_canvas_disabled_writes_md_and_brief(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "settings.md").write_text(
                "## Lịch và hiển thị\n- `timezone`: `+09:00`\n- `brief_times`: `08:00`\n- `send_empty_brief`: `true`\n"
                "## Nguồn tin\n| Nguồn | Bật | Chế độ | Chu kỳ |\n| --- | --- | --- | --- |\n"
                "| `canvas` | `off` | `both` | `15` |\n",
                encoding="utf-8",
            )
            pushed = []
            now = datetime(2026, 12, 20, 8, 5, tzinfo=KST)
            runner = CampusBriefRunner(
                root=root,
                clock=lambda: now,
                push=lambda p: pushed.append(p) or True,
            )
            res = runner.run_once()
            self.assertIn("output_md", res)
            self.assertTrue((root / "data" / "campus-brief.md").exists())
            self.assertTrue(runner.send_brief_now())
            self.assertEqual(len(pushed), 1)


if __name__ == "__main__":
    unittest.main()
