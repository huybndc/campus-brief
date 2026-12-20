"""Extensible base class for external notice sources (stdlib only).

To add a new source (department board, club site, RSS feed, JSON API):
1. Subclass `BaseNoticeSource` in `campus_brief/sources/<your_source>.py`.
2. Set `name`, `label`, `icon`, `list_url` and implement `parse(raw_text) -> list[dict]`.
   Each row dict needs: `uid`, `title`, `date` (`YYYY-MM-DD`), `url` (optional `title_en`, `tag`).
3. Register it in `campus_brief/sources/__init__.py` and enable it in `settings.md`.
"""

from datetime import date, datetime, timedelta
import html
import http.cookiejar
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request

from ..canvas_feed import KST, _cut, _parse_json, _short_day, _stamp, health_step

DEFAULT_INTERVAL = 1800
FRESH_DAYS = 3
RECENT_DAYS = 7
KEEP_SEEN = 300
KEEP_RECENT = 30

TITLE_SYSTEM = "Bạn dịch tiêu đề thông báo đại học (tiếng Hàn hoặc tiếng Anh) sang tiếng Việt. Chỉ trả về JSON."
TITLE_PROMPT = """Dịch mỗi tiêu đề sau sang tiếng Việt ngắn gọn, giữ ngày, giờ, số tòa nhà và số tiền.
Trả về đúng một object JSON có cùng các khoá, giá trị là tiêu đề tiếng Việt:
{items}"""


def clean_html_text(raw):
    """Strip HTML tags, unescape entities, and collapse whitespace."""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", raw or "")).split())


def fetch_html_with_cookies(url, timeout=20):
    """Fetch a webpage as UTF-8 text using a one-shot cookie jar (handles session redirect gates)."""
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    try:
        text = None
        for _ in range(2):
            req = urllib.request.Request(url, headers={"User-Agent": "campus-brief/0.1"})
            with opener.open(req, timeout=timeout) as resp:
                text = resp.read(2_000_000).decode("utf-8", "replace")
                if resp.geturl() == url:
                    return text
        return text
    except (OSError, urllib.error.URLError):
        return None


def translate_titles(ai, rows, *, system=TITLE_SYSTEM, label="Nguồn tin"):
    """Translate row titles via AI -> `{uid: title_vi}`; `{}` when AI is absent or fails."""
    if ai is None or not rows:
        return {}
    items = {r["uid"]: r.get("title_en") or r["title"] for r in rows}
    try:
        data = _parse_json(
            ai.ask(
                TITLE_PROMPT.format(items=json.dumps(items, ensure_ascii=False)),
                system=system,
                max_tokens=1024,
            )
        )
    except Exception as err:
        print(f"{label}: chưa dịch được tiêu đề ({type(err).__name__})", file=sys.stderr, flush=True)
        return {}
    return {
        k: str(v).strip()[:120]
        for k, v in (data or {}).items()
        if k in items and isinstance(v, str) and v.strip()
    }


def notice_push_payload(rows, names, *, icon="📢", head="Thông báo", page_button="Mở trang", list_url=""):
    lines = []
    for r in rows:
        title = names.get(r["uid"]) or r.get("title_en") or r["title"]
        try:
            day_str = _short_day(date.fromisoformat(r["date"]))
        except ValueError:
            day_str = r.get("date") or ""
        lines.append(f"▪ {title} ({day_str})" if day_str else f"▪ {title}")
    one = len(rows) == 1
    out = {
        "title": f"{icon} {head}: tin mới" if one else f"{icon} {head}: {len(rows)} tin mới",
        "message": _cut("\n".join(lines)),
        "priority": 3,
    }
    target_url = rows[0].get("url") if one else list_url
    if target_url:
        out["actions"] = [{"action": "view", "label": "Mở bài" if one else page_button, "url": target_url}]
    return out


class BaseNoticeSource:
    """Base polling source supporting instant ntfy push, briefing queue, and health alerts."""

    name = "base"
    label = "Thông báo"
    head = "Thông báo"
    icon = "📢"
    page_button = "Mở trang"
    list_url = ""
    title_system = TITLE_SYSTEM

    def __init__(
        self,
        state_path,
        push=None,
        *,
        ai=None,
        clock=lambda: datetime.now(KST),
        interval=DEFAULT_INTERVAL,
        fetch=None,
        alert=None,
        mode="both",
        options=None,
        tz=KST,
    ):
        self.state_path = Path(state_path)
        self.push = push
        self.ai = ai
        self.clock = clock
        self.fetch_fn = fetch
        self.alert = alert
        self.mode = mode if mode in ("instant", "brief", "both") else "both"
        self.options = dict(options or {})
        self.tz = tz
        self.interval = max(300, int(interval))
        self._next_run = None

    def fetch(self):
        if self.fetch_fn is not None:
            return self.fetch_fn()
        url = self.options.get("url") or self.list_url
        return fetch_html_with_cookies(url) if url else None

    def parse(self, raw):
        raise NotImplementedError("Nguồn con cần cài đặt hàm parse(raw).")

    def wanted(self, row):
        return True

    def _load(self):
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, *, seen=None, health=None, recent=None):
        state = self._load()
        if seen is not None:
            state["seen"] = seen[-KEEP_SEEN:]
        if health is not None:
            state["health"] = health
        if recent is not None:
            state["recent"] = recent[-KEEP_RECENT:]
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def health_payload(self, kind, health):
        if kind == "up":
            title = f"Campus Brief - {self.label} chạy lại"
            message = f"Đã đọc lại được trang {self.label} lúc {_stamp(self.clock().isoformat())}."
        else:
            title = f"Campus Brief - {self.label} đang lỗi"
            message = (
                f"Không đọc được trang {self.label} {health['fails']} lần liên tiếp. "
                "Trang có thể đã đổi bố cục HTML hoặc yêu cầu đăng nhập."
            )
        out = {"title": title, "message": message, "priority": 3}
        url = self.options.get("url") or self.list_url
        if url:
            out["actions"] = [{"action": "view", "label": "Mở trang", "url": url}]
        return out

    def _check_health(self, ok):
        if self.alert is None:
            return
        old = self._load().get("health")
        health, kind = health_step(old, ok, self.clock())
        if kind:
            sent = bool(self.alert(self.health_payload(kind, health)))
            health["alerted"] = sent if kind == "down" else not sent
        if health != old:
            self._save(health=health)

    def recent_items(self, *, days=RECENT_DAYS):
        """Return recent items cached by this source for Markdown/Docs and scheduled briefings."""
        cutoff = (self.clock().astimezone(self.tz).date() - timedelta(days=days)).isoformat()
        state = self._load()
        items = [r for r in (state.get("recent") or []) if (r.get("date") or "") >= cutoff]
        items.sort(key=lambda r: r.get("date") or "", reverse=True)
        return items

    def tick(self):
        """Run one poll pass. Returns True if the page was readable, False otherwise."""
        rows = self.parse(self.fetch())
        self._check_health(bool(rows))
        if not rows:
            print(f"{self.label}: không đọc được trang thông báo", file=sys.stderr, flush=True)
            return False

        state = self._load()
        if "seen" not in state:
            self._save(seen=[r["uid"] for r in rows])
            return True

        seen = list(state["seen"])
        unseen = [r for r in rows if r["uid"] not in seen]
        cutoff = (self.clock().astimezone(self.tz).date() - timedelta(days=FRESH_DAYS)).isoformat()
        new = [r for r in unseen if (r.get("date") or "") >= cutoff and self.wanted(r)]
        done = [r["uid"] for r in unseen if r not in new]

        recent = list(state.get("recent") or [])
        if new:
            names = translate_titles(self.ai, new, system=self.title_system, label=self.label)
            should_push = self.mode in ("instant", "both") and self.push is not None
            pushed_ok = True
            if should_push:
                pl = notice_push_payload(
                    new,
                    names,
                    icon=self.icon,
                    head=self.head,
                    page_button=self.page_button,
                    list_url=self.options.get("url") or self.list_url,
                )
                pushed_ok = bool(self.push(pl))
            if pushed_ok:
                done += [r["uid"] for r in new]
                existing_uids = {r.get("uid") for r in recent}
                for r in new:
                    if r["uid"] not in existing_uids:
                        recent.append({
                            "uid": r["uid"],
                            "source": self.name,
                            "source_label": self.label,
                            "date": r.get("date") or "",
                            "title": r.get("title") or "",
                            "title_vi": names.get(r["uid"]) or r.get("title_en") or r.get("title") or "",
                            "url": r.get("url") or "",
                        })
        if done or recent != (state.get("recent") or []):
            self._save(seen=seen + done, recent=recent)
        return True

    def step(self):
        now = self.clock()
        if self._next_run is None or now >= self._next_run:
            self._next_run = now + timedelta(seconds=self.interval)
            self.tick()
