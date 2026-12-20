"""Read-only Canvas LMS adapter (stdlib only, 5-minute RAM cache, never logs tokens)."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .config import load_env_file

DEFAULT_ENV_PATH = Path(".env")
CACHE_TTL = 300  # 5 minutes
KST = timezone(timedelta(hours=9))



def _short_course(name):
    raw = (name or "").strip()
    if not raw:
        return ""
    for prefix in ("2026학년도 2학기 ", "2026학년도 1학기 ", "2026-2 ", "2026-1 "):
        if raw.startswith(prefix):
            raw = raw[len(prefix):].strip()
    import re as _re
    raw = _re.sub(r"\s*\d+분반\b", "", raw).strip()
    return raw[:22]


def _short_title(title):
    raw = " ".join((title or "").split())
    if len(raw) <= 26:
        return raw
    return raw[:24].rstrip(" ,;:-") + "…"


def _parse_iso_local(value):
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            dt = datetime.fromisoformat(raw[:-1]).replace(tzinfo=timezone.utc)
        else:
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone()
    except ValueError:
        return None


def _http_get_json(url, token, timeout=8):
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json", "User-Agent": "campus-brief/0.1"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


class CanvasClient:
    """Fetches student todos, upcoming events, courses, and announcements from Canvas LMS."""

    def __init__(self, env_path=DEFAULT_ENV_PATH, base_url="", token="", get_json=_http_get_json, clock=time.time):
        self.env_path = Path(env_path) if env_path else DEFAULT_ENV_PATH
        self._explicit_base = (base_url or "").rstrip("/")
        self._explicit_token = token or ""
        self.get_json = get_json
        self.clock = clock
        self._cache = {}

    def _creds(self):
        if self._explicit_base and self._explicit_token:
            return self._explicit_base, self._explicit_token
        cfg = load_env_file(self.env_path, ("CANVAS_BASE_URL", "CANVAS_API_TOKEN"))
        base = (cfg.get("CANVAS_BASE_URL") or "").rstrip("/")
        tok = cfg.get("CANVAS_API_TOKEN") or ""
        return base, tok

    @property
    def enabled(self):
        base, tok = self._creds()
        return base.startswith("https://") and len(tok) >= 10

    def _fetch(self, path):
        base, tok = self._creds()
        if not (base.startswith("https://") and len(tok) >= 10):
            return None
        now = self.clock()
        cached = self._cache.get(path)
        if cached and now - cached[0] < CACHE_TTL:
            return cached[1]
        try:
            data = self.get_json(base + path, tok)
        except (OSError, ValueError, urllib.error.URLError):
            return None
        self._cache[path] = (now, data)
        return data

    def todo_items(self):
        data = self._fetch("/api/v1/users/self/todo?per_page=15")
        if not isinstance(data, list):
            return None
        course_map = {c["id"]: c["name"] for c in (self.active_courses() or [])}
        out = []
        for item in data:
            if not isinstance(item, dict):
                continue
            asgn = item.get("assignment") if isinstance(item.get("assignment"), dict) else {}
            title = str(asgn.get("name") or item.get("title") or "").strip()[:100]
            course = str(item.get("context_name") or course_map.get(item.get("course_id"), "") or "").strip()[:60]
            due = _parse_iso_local(asgn.get("due_at") or item.get("due_at"))
            if title:
                out.append({"title": title, "course": course, "due": due})
        out.sort(key=lambda x: x["due"].timestamp() if x["due"] else float("inf"))
        return out

    def upcoming_items(self):
        data = self._fetch("/api/v1/users/self/upcoming_events?per_page=15")
        if not isinstance(data, list):
            return None
        out = []
        for item in data:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()[:100]
            course = str(item.get("context_name") or "").strip()[:60]
            when = _parse_iso_local(item.get("start_at") or item.get("end_at"))
            if title:
                out.append({"title": title, "course": course, "due": when})
        out.sort(key=lambda x: x["due"].timestamp() if x["due"] else float("inf"))
        return out

    def active_courses(self):
        data = self._fetch("/api/v1/courses?enrollment_state=active&per_page=25")
        if not isinstance(data, list):
            return None
        return [
            {"id": c["id"], "name": str(c.get("name") or "").strip()[:80]}
            for c in data
            if isinstance(c, dict) and c.get("id") and c.get("name")
        ]

    def announcements(self, days=7):
        courses = self.active_courses()
        if not courses:
            return [] if courses is not None else None
        params = [("context_codes[]", f"course_{c['id']}") for c in courses[:15]]
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
        params.extend([("start_date", since), ("per_page", "10")])
        qs = urllib.parse.urlencode(params)
        data = self._fetch(f"/api/v1/announcements?{qs}")
        if not isinstance(data, list):
            return None
        out = []
        for a in data:
            if not isinstance(a, dict):
                continue
            title = str(a.get("title") or "").strip()[:100]
            posted = _parse_iso_local(a.get("posted_at"))
            if title:
                out.append({"title": title, "posted": posted})
        return out

    def todo_summary(self, course_filter=""):
        items = self.todo_items()
        if items is None:
            return None
        needle = (course_filter or "").strip().lower()
        if needle:
            items = [it for it in items if needle in (it.get("course", "") + " " + it.get("title", "")).lower()]
        if not items:
            if needle:
                return (f"Trên Canvas không có bài tập chưa nộp nào khớp '{course_filter}'.", f"No pending Canvas assignments matching '{course_filter}'.")
            return ("Trên Canvas hiện không có bài tập nào chưa nộp.", "You have no pending assignments on Canvas.")
        vi_list, en_list = [], []
        for it in items[:5]:
            due_vi = f" ({it['due']:%d/%m})" if it["due"] else ""
            due_en = f" ({it['due']:%b %d})" if it["due"] else ""
            cname = _short_course(it.get("course", ""))
            tshort = _short_title(it["title"])
            label = f"{cname}: {tshort}" if cname else tshort
            vi_list.append(f"{label}{due_vi}")
            en_list.append(f"{label}{due_en}")
        return (
            f"Canvas còn {len(items)} bài: " + "; ".join(vi_list) + ".",
            f"Canvas has {len(items)} to-do(s): " + "; ".join(en_list) + ".",
        )

    def upcoming_summary(self, course_filter=""):
        items = self.upcoming_items()
        if items is None:
            return None
        needle = (course_filter or "").strip().lower()
        if needle:
            items = [it for it in items if needle in (it.get("course", "") + " " + it.get("title", "")).lower()]
        if not items:
            if needle:
                return (f"Canvas không có lịch sắp tới nào khớp '{course_filter}'.", f"No upcoming Canvas events matching '{course_filter}'.")
            return ("Canvas chưa có sự kiện hay hạn nộp nào sắp tới.", "No upcoming events on Canvas.")
        vi_list, en_list = [], []
        for it in items[:5]:
            due_vi = f" ({it['due']:%d/%m})" if it["due"] else ""
            due_en = f" ({it['due']:%b %d})" if it["due"] else ""
            cname = _short_course(it.get("course", ""))
            tshort = _short_title(it["title"])
            label = f"{cname}: {tshort}" if cname else tshort
            vi_list.append(f"{label}{due_vi}")
            en_list.append(f"{label}{due_en}")
        return (
            f"Canvas có {len(items)} lịch sắp tới: " + "; ".join(vi_list) + ".",
            f"Canvas has {len(items)} upcoming event(s): " + "; ".join(en_list) + ".",
        )

    def announcements_summary(self):
        items = self.announcements(days=7)
        if items is None:
            return None
        if not items:
            return ("Tuần qua chưa có thông báo mới nào trên Canvas.", "No new Canvas announcements in the past week.")
        titles = "; ".join(a["title"] for a in items[:4])
        return (
            f"Thông báo mới trên Canvas ({len(items)} mục): {titles}.",
            f"Recent Canvas announcements ({len(items)}): {titles}.",
        )

    def day_summary(self, today=None):
        """New notices and work for one day (today's date in Korea), or for the last week when today is None."""
        notices, todo = self.announcements(days=2 if today else 7), self.todo_items()
        if notices is None and todo is None:
            return None
        vi, en = [], []
        if notices is None:
            vi.append("Tôi chưa đọc được phần thông báo trên Canvas.")
            en.append("I couldn't read the Canvas announcements.")
        else:
            if today:
                notices = [n for n in notices if n["posted"] and n["posted"].astimezone(KST).date() == today]
            when, when_en = ("Hôm nay", "today") if today else ("Tuần qua", "this past week")
            titles = "; ".join(n["title"] for n in notices[:3])
            vi.append(f"{when} Canvas có {len(notices)} thông báo mới: {titles}." if notices else f"{when} Canvas không có thông báo mới.")
            en.append(f"Canvas has {len(notices)} new announcement(s) {when_en}: {titles}." if notices else f"No new Canvas announcements {when_en}.")
        if todo is None:
            vi.append("Tôi chưa đọc được phần bài tập.")
            en.append("I couldn't read the assignments.")
        elif not todo:
            vi.append("Không có bài nào chưa nộp.")
            en.append("Nothing is waiting to be handed in.")
        else:
            first, due = todo[0], todo[0]["due"] and todo[0]["due"].astimezone(KST)
            vi.append(f"Còn {len(todo)} bài chưa nộp, gần nhất là {_short_title(first['title'])}" + (f", hạn {due:%H:%M %d/%m}." if due else "."))
            en.append(f"{len(todo)} assignment(s) to hand in, next is {_short_title(first['title'])}" + (f", due {due:%b %d %H:%M}." if due else "."))
        return " ".join(vi), " ".join(en)

    def briefing_snippet(self):
        if not self.enabled:
            return "", ""
        items = self.todo_items()
        if not items:
            return "", ""
        first = items[0]
        due_vi = f" hạn {first['due']:%d/%m %H:%M}" if first["due"] else ""
        due_en = f" due {first['due']:%b %d %H:%M}" if first["due"] else ""
        return (
            f"Canvas còn {len(items)} bài cần làm, gần nhất là {first['title']}{due_vi}.",
            f"Canvas has {len(items)} to-do item(s), next is {first['title']}{due_en}.",
        )

