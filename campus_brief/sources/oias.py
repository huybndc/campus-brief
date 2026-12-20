"""CAU International Office (OIAS) public notice source with configurable keyword filters."""

import re

from ..config import DEFAULT_OIAS_DROP, DEFAULT_OIAS_WANT
from .base import BaseNoticeSource, clean_html_text, fetch_html_with_cookies

LIST_URL = "http://oias.cau.ac.kr/cauoie/life/notice.do"
TITLE_SYSTEM = "Bạn dịch tiêu đề thông báo phòng Quốc tế của đại học (tiếng Hàn hoặc tiếng Anh) sang tiếng Việt. Chỉ trả về JSON."


def parse_oias_page(page):
    """Parse OIAS notice table rows; [] if the page layout changed."""
    out, seen = [], set()
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page or "", re.S):
        no = re.search(r'data-article-no="(\d+)"', row)
        title = re.search(r'class="b-title">(.*?)</span>', row, re.S)
        when = re.search(r"(20\d\d)\.(\d\d)\.(\d\d)", row[title.end():] if title else "")
        if not no or not title or not when or no.group(1) in seen:
            continue
        text = clean_html_text(title.group(1))
        head = re.match(r"\[([^\]]+)\]\s*", text)
        text = text[head.end():] if head else text
        if not text:
            continue
        seen.add(no.group(1))
        out.append({
            "uid": no.group(1),
            "tag": head.group(1) if head else "",
            "title": text,
            "title_en": "",
            "date": "-".join(when.groups()),
            "url": f"{LIST_URL}?mode=view&articleNo={no.group(1)}",
        })
    return out


class OiasSource(BaseNoticeSource):
    name = "oias"
    label = "Phòng Quốc tế"
    head = "Phòng Quốc tế"
    icon = "🌏"
    page_button = "Mở trang phòng Quốc tế"
    list_url = LIST_URL
    title_system = TITLE_SYSTEM

    def __init__(self, *args, filter_cfg=None, **kwargs):
        super().__init__(*args, **kwargs)
        f = filter_cfg or {}
        want_pat = f.get("want") or DEFAULT_OIAS_WANT
        drop_pat = f.get("drop") or DEFAULT_OIAS_DROP
        self._want_re = re.compile(want_pat, re.I) if want_pat else None
        self._drop_re = re.compile(drop_pat, re.I) if drop_pat else None
        self._exclude_grad = bool(f.get("exclude_graduate_only", True))
        self._exclude_davinci = bool(f.get("exclude_davinci_only", True))

    def fetch(self):
        if self.fetch_fn is not None:
            return self.fetch_fn()
        return fetch_html_with_cookies(self.list_url + "?mode=list&articleLimit=10&article.offset=0")

    def parse(self, raw):
        return parse_oias_page(raw)

    def wanted(self, row):
        title = row.get("title") or ""
        if self._want_re and not self._want_re.search(title):
            return False
        if self._drop_re and self._drop_re.search(title):
            return False
        if self._exclude_grad and "대학원" in title and "학부" not in title:
            return False
        if self._exclude_davinci and "다빈치" in title and "서울" not in title:
            return False
        return bool(re.search(r"[가-힣]|[A-Za-z]{4}", title))
