"""CLI entrypoint for Campus Brief (`python3 -m campus_brief`)."""

import argparse
import json
import sys

from .config import load_settings
from .runner import CampusBriefRunner
from .sources import available_sources


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python3 -m campus_brief",
        description="Gom thông báo Canvas, OIAS, Ký túc xá và nguồn mở rộng thành bản tin sáng + file Markdown/Google Docs.",
    )
    parser.add_argument("--root", default=".", help="Thư mục gốc chứa .env và settings.md (mặc định thư mục hiện tại).")
    parser.add_argument("--once", action="store_true", help="Chạy đúng 1 lượt lấy tin rồi thoát.")
    parser.add_argument("--brief-now", action="store_true", help="Gửi ngay bản tin tổng hợp bằng dữ liệu hiện có.")
    parser.add_argument("--check-config", action="store_true", help="Kiểm tra file settings.md và in tóm tắt cấu hình.")
    parser.add_argument("--list-sources", action="store_true", help="Liệt kê các nguồn tin đã đăng ký.")
    args = parser.parse_args(argv)

    if args.list_sources:
        print("Các nguồn hỗ trợ: canvas, " + ", ".join(available_sources()))
        return 0

    if args.check_config:
        try:
            cfg = load_settings(f"{args.root}/settings.md")
        except ValueError as err:
            print(f"Lỗi cấu hình settings.md: {err}", file=sys.stderr)
            return 1
        summary = {
            "timezone": cfg.timezone_str,
            "brief_times": [f"{h:02d}:{m:02d}" for h, m in cfg.brief_times],
            "output_md": cfg.output_md,
            "sections": cfg.sections,
            "enabled_sources": [k for k, v in cfg.sources.items() if v.enabled],
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    runner = CampusBriefRunner(root=args.root)
    if args.brief_now:
        ok = runner.send_brief_now()
        print(json.dumps({"brief_sent": ok}, ensure_ascii=False))
        return 0
    if args.once:
        res = runner.run_once()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    runner.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
