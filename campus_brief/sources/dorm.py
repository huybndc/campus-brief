"""CAU Seoul dormitory public notice list source (stdlib only)."""

import re

from .base import BaseNoticeSource, clean_html_text

SITE = "https://dormitory.cau.ac.kr"
LIST_URL = SITE + "/community.php?mid=m05_01_01&cmid=m05_01"
TITLE_SYSTEM = "Bạn dịch tiêu đề thông báo ký túc xá đại học (tiếng Hàn hoặc tiếng Anh) sang tiếng Việt. Chỉ trả về JSON."


def parse_dorm_page(page):
    """Parse CAU dormitory notice table rows; [] if the page layout changed."""
    out, seen = [], set()
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page or "", re.S):
        links = re.findall(r'<a href="[^"]*act=view&(?:amp;)?uid=(\d+)[^"]*">(.*?)</a>', row, re.S)
        when = re.search(r'class="board_date">\s*(\d{4}-\d\d-\d\d)', row)
        if not links or not when or links[0][0] in seen or not clean_html_text(links[0][1]):
            continue
        uid = links[0][0]
        seen.add(uid)
        tag = re.search(r"<span[^>]*>\s*\[([^\]<]+)\]", row)
        out.append({
            "uid": uid,
            "tag": tag.group(1) if tag else "",
            "title": clean_html_text(links[0][1]),
            "title_en": clean_html_text(links[1][1]) if len(links) > 1 else "",
            "date": when.group(1),
            "url": f"{LIST_URL}&act=view&uid={uid}",
        })
    return out


class DormSource(BaseNoticeSource):
    name = "dorm"
    label = "Ký túc xá"
    head = "Ký túc xá"
    icon = "🏠"
    page_button = "Mở trang ký túc xá"
    list_url = LIST_URL
    title_system = TITLE_SYSTEM

    def parse(self, raw):
        return parse_dorm_page(raw)
