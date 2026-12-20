"""Example RSS/Atom source template (disabled by default in settings.md).

Copy this file to add any RSS/Atom notice board (department news, scholarship portal, club blog).
"""

from datetime import datetime
from email.utils import parsedate_to_datetime
import hashlib
import xml.etree.ElementTree as ET

from .base import BaseNoticeSource, clean_html_text


def _iso_date(raw):
    text = (raw or "").strip()
    if not text:
        return datetime.now().date().isoformat()
    try:
        return parsedate_to_datetime(text).date().isoformat()
    except (TypeError, ValueError):
        pass
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    return datetime.now().date().isoformat()


def parse_rss_xml(raw):
    """Parse standard RSS 2.0 or Atom XML into Campus Brief notice rows."""
    if not raw or not raw.strip():
        return []
    try:
        root = ET.fromstring(raw.strip())
    except ET.ParseError:
        return []

    out = []
    # RSS 2.0 <item>
    for item in root.findall(".//item"):
        title = clean_html_text(item.findtext("title") or "")
        link = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or link or title).strip()
        if not title or not guid:
            continue
        uid = hashlib.sha1(guid.encode("utf-8")).hexdigest()[:16]
        out.append({
            "uid": uid,
            "title": title,
            "title_en": "",
            "date": _iso_date(item.findtext("pubDate")),
            "url": link,
        })
    if out:
        return out

    # Atom <entry>
    ns = {"a": "http://www.w3.org/2005/Atom"}
    for entry in root.findall("a:entry", ns) or root.findall("entry"):
        title = clean_html_text(entry.findtext("a:title", "", ns) or entry.findtext("title") or "")
        link_el = entry.find("a:link", ns)
        if link_el is None:
            link_el = entry.find("link")
        link = (link_el.attrib.get("href") if link_el is not None else "") or ""
        eid = (entry.findtext("a:id", "", ns) or entry.findtext("id") or link or title).strip()
        if not title or not eid:
            continue
        uid = hashlib.sha1(eid.encode("utf-8")).hexdigest()[:16]
        updated = entry.findtext("a:updated", "", ns) or entry.findtext("updated") or ""
        out.append({
            "uid": uid,
            "title": title,
            "title_en": "",
            "date": _iso_date(updated),
            "url": link,
        })
    return out


class ExampleRssSource(BaseNoticeSource):
    name = "example_rss"
    label = "RSS tuỳ chỉnh"
    head = "Tin RSS"
    icon = "📰"
    page_button = "Mở nguồn tin"
    list_url = ""

    def parse(self, raw):
        return parse_rss_xml(raw)
