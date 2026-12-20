"""Canvas announcements and deadlines pipeline: Vietnamese push via ntfy, Markdown note, Google Docs & Calendar.

Read-only on Canvas. Each notice is translated once (Gemini, with optional Groq fallback) and cached in state JSON.
Deadlines (assignments, quizzes, graded discussions) come from the Canvas planner's due dates, with submission state.
Stdlib only. Tokens and keys are never logged or printed.
"""
from datetime import date, datetime, timedelta, timezone
import hashlib
import html
import json
import os
from pathlib import Path
import re
import secrets as _secrets
import sys
import threading
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from .canvas import _parse_iso_local
from .config import DEFAULT_SECTIONS, load_env_file, render_with_template

KST = timezone(timedelta(hours=9))
WINDOW_DAYS = 30
KEEP_DAYS = 60
PUSH_MAX_BYTES = 3800  # ntfy keeps up to 4096 bytes; the title and buttons need the rest
NTFY_URL = "https://ntfy.sh"
NTFY_ENV = Path(".env")
GCAL_ENV = Path(".env")
NOTE_PATH = Path("data/campus-brief.md")
FRESH_HEADING = "Mới nhận"
FRESH_HOURS = 48
NOTE_URL = None
FRESH_URL = None
NEWS_KEYS = ("news", "received", "old_due")  # what state remembers about a new or moved deadline
ROOM_RE = re.compile(r"(\d{2,4})\s*(?:관|동)\s*(\d{2,4})\s*(?:강의실|호실|호)?")
WEEKDAYS = ("Thứ Hai", "Thứ Ba", "Thứ Tư", "Thứ Năm", "Thứ Sáu", "Thứ Bảy", "Chủ Nhật")
SHORT_WEEKDAYS = ("T2", "T3", "T4", "T5", "T6", "T7", "CN")
HANGUL_RE = re.compile(r"[가-힣]")
EXAM_RE = re.compile(r"\b(thi|kiểm tra|exam)\b|기말|중간", re.I)
# School-wide surveys and course evaluations are not deadlines: never list, push or brief them.
SURVEY_RE = re.compile(r"만족도|설문|강의\s*평가|survey|questionnaire", re.I)
# ...unless the title says it is homework, e.g. go survey or interview people and hand in a report.
HOMEWORK_RE = re.compile(r"과제|제출|보고서|발표|인터뷰|면담|homework|assignment|report|presentation|interview", re.I)


def is_survey(task):
    title = task.get("title") or ""
    return bool(SURVEY_RE.search(title)) and not HOMEWORK_RE.search(title)
# Display short course names from settings.md; unknown courses keep their original names.
COURSE_VI = {}


def set_course_names(mapping):
    """Replace the active course display-name map (populated from `settings.md`)."""
    COURSE_VI.clear()
    for k, v in (mapping or {}).items():
        if k and v:
            COURSE_VI[str(k).strip()] = str(v).strip()

SYSTEM = ("Bạn dịch thông báo lớp học (tiếng Hàn hoặc tiếng Anh) sang tiếng Việt cho một sinh viên Việt Nam ở Hàn. "
          "Dịch sát nghĩa, giữ số phòng, giờ, tên riêng. Không thêm thông tin không có trong thông báo. Chỉ trả về JSON.")
PROMPT = """Hôm nay: {today}. Thông báo đăng {posted}, giờ Hàn Quốc.
Môn: {course}
Tiêu đề: {title}
Nội dung:
{text}
{old}
Trả về đúng một object JSON:
{{"title_vi": "tiêu đề tiếng Việt, ngắn, dưới 60 ký tự",
 "summary_vi": "một câu: việc cần nhớ, kèm ngày giờ và phòng nếu có; nếu có nhiều phòng theo danh sách thì ghi các phòng và nhắc xem danh sách, không đoán phòng cá nhân",
 "body_vi": "bản dịch đầy đủ các ý chính, giữ xuống dòng; nếu có bảng/danh sách sinh viên thì bỏ danh sách và ghi xem danh sách phân phòng trên eClass",
 "important": true nếu có ngày thi, hạn nộp, đổi lịch, đổi phòng, nghỉ học; ngược lại false,
 "change_vi": {change},
 "events": [{{"title_vi": "tên ngắn, ví dụ Thi cuối kỳ", "date": "YYYY-MM-DD", "start": "HH:MM" hoặc null,
   "end": "HH:MM" hoặc null, "location": "phòng hoặc các phòng lựa chọn" hoặc null, "uncertain": true nếu không chắc ngày hoặc giờ}}]}}
"events" chỉ gồm ngày cụ thể mà sinh viên phải có mặt hoặc phải làm gì (thi, nộp bài, học bù, nghỉ học);
năm suy từ ngày đăng; không có thì để []."""

# Deadlines come only from Canvas due dates (planner), never from when a notice was posted.
TASK_TYPES = {"assignment": "asg", "quiz": "quiz", "discussion_topic": "disc"}
TASK_KIND_VI = {"assignment": "Bài tập", "quiz": "Quiz", "discussion_topic": "Thảo luận"}
TASK_AHEAD_DAYS = 60
TASK_PAST_DAYS = 7  # past deadlines stay in the note only while still not submitted
FAIL_LIMIT = 3  # Canvas passes failing in a row before one ntfy alert
MORNING_PREP, MORNING_AT, MORNING_LAST = (7, 50), (8, 0), (14, 0)  # KST: refresh, send, give up
EXAM_AHEAD_DAYS = 7
PUSH_EVENTS = 3  # upcoming events listed at the top of a notice push
UNTRANSLATED_VI = "Chưa dịch được, hệ thống sẽ thử lại ở lần lấy sau."
STEP_SECONDS = 30
MAX_DELIVERY_ATTEMPTS = 8
MAX_RETRY_AGE_HOURS = 24
KEEP_DELIVERIES = 200
RETRYABLE_HTTP_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
def _clean_summary(value):
    text = " ".join(str(value or "").split())
    if not text or HANGUL_RE.search(text):
        return ""
    return text if len(text) <= SUMMARY_MAX else text[: SUMMARY_MAX - 1].rstrip() + "…"


def summarize_items(ai, items, fallback=None):
    """One Vietnamese sentence (<= 140 characters) per item with a body, one call for all of them. Gemini first,
    then Groq for what is left; an item neither could do is simply missing (the caller retries next pass)."""
    todo = {i["sid"]: i for i in items if i.get("detail")}
    out = {}
    for name, ask in (("Gemini", ai and (lambda p: ai.ask(p, system=SUMMARY_SYSTEM, max_tokens=2048))),
                      ("Groq", fallback and (lambda p: fallback.chat(
                          [{"role": "system", "content": SUMMARY_SYSTEM}, {"role": "user", "content": p}])))):
        left = {sid: i for sid, i in todo.items() if sid not in out}
        if not left or ask is None:
            continue
        payload = {sid: {"tiêu đề": i["title"], "nội dung": i["detail"][:700]} for sid, i in left.items()}
        try:
            data = _parse_json(ask(SUMMARY_PROMPT.format(items=json.dumps(payload, ensure_ascii=False))))
        except Exception as err:
            print(f"Canvas feed: chưa tóm tắt được tin nhắn ({name}, {type(err).__name__})", file=sys.stderr,
                  flush=True)
            continue
        for sid, value in (data or {}).items() if isinstance(data, dict) else ():
            clean = _clean_summary(value)
            if sid in left and clean:
                out[sid] = clean
    return out


TITLE_SYSTEM = "Bạn dịch tên bài tập lớp học (tiếng Hàn hoặc tiếng Anh) sang tiếng Việt. Chỉ trả về JSON."
TITLE_PROMPT = """Dịch mỗi tên bài sau sang tiếng Việt ngắn gọn (dưới 60 ký tự), giữ số tuần, số bài, ngày, ký hiệu.
Trả về đúng một object JSON có cùng các khoá, giá trị là tên tiếng Việt:
{items}"""

SUMMARY_MAX = 140
SUMMARY_TRIES = 8  # failed summary passes before feed stops asking (about two hours of 15-minute passes)
SUMMARY_PER_PASS = 15
STAND_IN_VI = "Xem nguyên văn trong ghi chú."
SUMMARY_SYSTEM = "Bạn tóm tắt tin nhắn của giảng viên (tiếng Hàn hoặc tiếng Anh) sang tiếng Việt. Chỉ trả về JSON."
SUMMARY_PROMPT = """Tóm tắt mỗi tin sau thành đúng MỘT câu tiếng Việt, tối đa 140 ký tự, giữ nguyên ngày, giờ, phòng,
hạn nộp và việc sinh viên phải làm; không chép lại tiếng Hàn. Trả về đúng một object JSON có cùng các khoá,
giá trị là câu tiếng Việt:
{items}"""

_SECRET_PATTERNS = (
    (re.compile(r"https://ntfy\.sh/[^\s\"'<>]+", re.I), "https://ntfy.sh/[REDACTED]"),
    (re.compile(r"https://script\.google\.com/macros/s/[^\s\"'<>]+", re.I),
     "https://script.google.com/macros/s/[REDACTED]"),
    (re.compile(r"\bcampus-brief-[A-Za-z0-9_-]+"), "[REDACTED]"),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{10,}"), "[REDACTED]"),
    (re.compile(r"\btk_[A-Za-z0-9_-]{8,}"), "[REDACTED]"),
    (re.compile(r"(?i)\bBearer\s+\S+"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)\b(token|key|api_key|secret|password)\s*[:=]\s*[^\s&\"',;]+"), r"\1=[REDACTED]"),
)

_ROOM_MULTI_RE = re.compile(
    r"(\d{2,4})\s*(?:관|동)\s*(\d{2,4})\s*(?:강의실|호실|호)?\s*(?:or|/|및|,|또는|hoặc)\s*(\d{2,4})\s*(?:강의실|호실|호)?",
    re.I,
)
_ROOM_CODE_RE = re.compile(r"\b(\d{2,4})\s*-\s*(\d{2,4})\b")
_ROSTER_HEADER_RE = re.compile(
    r"(?:^|\|)\s*(?:STT|순번|No\.?)\s*\|.*(?:Tên|Họ\s*tên|MSSV|Mã\s*SV|Phòng|이름|학번|고사실|Name|Room)"
    r"|(?:^|\|)\s*(?:Tên|Họ\s*tên|이름|Name)\s*\|.*(?:Phòng|고사실|Room|MSSV|학번)",
    re.I,
)
_ROSTER_PIPE_ROW_RE = re.compile(r"^\s*\d{1,3}\s*\|.*\|")
_ROSTER_ID_RE = re.compile(r"\(\s*20\d{2}\d{1,2}[#*xX\d]{2,}\s*\)|\b20\d{2}\d{1,2}[#*xX]{1,4}\d*\b")
_ROSTER_VERT_HEADERS = frozenset({"순번", "이름", "학과", "고사실", "학번", "전공", "stt", "tên", "khoa", "phòng thi"})


class PushReceipt(dict):
    """Structured ntfy delivery result; truthy only when ntfy accepted the message (HTTP 200)."""

    def __bool__(self):
        return bool(self.get("ok"))


def scrub_secrets(text, extra_secrets=()):
    """Remove topics, tokens, keys, and Apps Script URLs from error strings before storing or logging."""
    clean = " ".join(str(text or "").split())
    if not clean:
        return ""
    for secret in extra_secrets:
        s = str(secret or "").strip()
        if len(s) >= 4:
            clean = clean.replace(s, "[REDACTED]")
    for pattern, repl in _SECRET_PATTERNS:
        clean = pattern.sub(repl, clean)
    return clean[:240]


def delivery_summary(state):
    """Read-only summary of tracked academic deliveries (never exposes secrets or pending payloads)."""
    deliveries = (state or {}).get("deliveries")
    if not isinstance(deliveries, dict):
        return {"counts": {"ntfy_accepted": 0, "retry_scheduled": 0, "failed_permanent": 0, "superseded": 0},
                "recent": []}
    counts = {"ntfy_accepted": 0, "retry_scheduled": 0, "failed_permanent": 0, "superseded": 0}
    items = []
    for rec in deliveries.values():
        if not isinstance(rec, dict):
            continue
        st = rec.get("status") or "pending"
        if st in counts:
            counts[st] += 1
        items.append({k: v for k, v in rec.items() if k != "payload"})
    items.sort(key=lambda r: r.get("last_attempt_at") or r.get("detected_at") or "", reverse=True)
    return {"counts": counts, "recent": items[:20]}


def html_to_text(raw):
    text = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h\d|tr)>", "\n", raw or "")
    text = html.unescape(re.sub(r"<[^>]+>", "", text)).replace("\xa0", " ")
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def fingerprint(title, text):
    raw = unicodedata.normalize("NFKC", f"{title}\n{text}").lower()
    return hashlib.sha1("".join(raw.split()).encode()).hexdigest()[:16]


def recurring_key(title):
    raw = unicodedata.normalize("NFKC", title or "").lower()
    raw = re.sub(r"\[[^\]]*\]|\([^)]*\)|\d+", "", raw)
    return re.sub(r"[\W_]+", "", raw)


def safe_course(name):
    """Course name for a push: a course the map has no short name for must not leak Korean into it."""
    label = course_label(name)
    return "Lớp khác" if HANGUL_RE.search(label) else label


def course_label(name):
    raw = re.sub(r"^\d{4}학년도\s*\d학기\s*", "", (name or "").strip())
    m = re.match(r"^(.*?)\s*(\d+)분반$", raw)
    base = m.group(1).strip() if m else raw
    return COURSE_VI.get(base, base)


def _kst(dt):
    return dt.astimezone(KST)


def fetch_announcements(client, now):
    courses = client.active_courses()
    if courses is None:
        return None
    if not courses:
        return []
    names = {c["id"]: c["name"] for c in courses}
    params = [("context_codes[]", f"course_{c['id']}") for c in courses]
    start = (_kst(now) - timedelta(days=WINDOW_DAYS)).date().isoformat()
    end = (_kst(now) + timedelta(days=1)).date().isoformat()  # Canvas stops 28 days after start_date by default
    params += [("start_date", start), ("end_date", end), ("per_page", "100")]
    data = client._fetch("/api/v1/announcements?" + urllib.parse.urlencode(params))
    if not isinstance(data, list):
        return None
    out = []
    for a in data:
        if not isinstance(a, dict) or not a.get("id"):
            continue
        course_id = str(a.get("context_code") or "").removeprefix("course_")
        posted = _parse_iso_local(a.get("posted_at") or a.get("delayed_post_at") or a.get("created_at"))
        out.append({
            "id": str(a["id"]),
            "course": names.get(int(course_id), "") if course_id.isdigit() else "",
            "title": " ".join(str(a.get("title") or "").split())[:200],
            "text": html_to_text(a.get("message"))[:6000],
            "url": str(a.get("html_url") or ""),
            "posted": _kst(posted).isoformat(timespec="seconds") if posted else "",
        })
    return out


def fetch_tasks(client, now):
    """Assignments, quizzes and graded discussions with a real due date (Canvas planner), any course, one call."""
    start = (_kst(now) - timedelta(days=WINDOW_DAYS)).date().isoformat()
    end = (_kst(now) + timedelta(days=TASK_AHEAD_DAYS)).date().isoformat()
    qs = urllib.parse.urlencode([("start_date", start), ("end_date", end), ("per_page", "100")])
    data = client._fetch("/api/v1/planner/items?" + qs)
    if not isinstance(data, list):
        return None
    base = client._creds()[0]
    out = []
    for it in data:
        if not isinstance(it, dict):
            continue
        prefix = TASK_TYPES.get(it.get("plannable_type"))
        plan = it.get("plannable") if isinstance(it.get("plannable"), dict) else {}
        due = _parse_iso_local(plan.get("due_at"))
        if not prefix or not due or not it.get("plannable_id"):
            continue
        sub = it.get("submissions") if isinstance(it.get("submissions"), dict) else {}
        status = "done" if sub.get("submitted") or sub.get("excused") else "missing" if sub.get("missing") else "todo"
        url = re.sub(r"/submissions/\d+$", "", str(it.get("html_url") or ""))
        out.append({"uid": f"{prefix}-{it['plannable_id']}", "kind": it["plannable_type"],
                    "title": " ".join(str(plan.get("title") or "").split())[:160],
                    "course": str(it.get("context_name") or ""), "due": _kst(due).isoformat(timespec="seconds"),
                    "status": status, "url": base + url if url.startswith("/") else url})
    return out


def translate_titles(ai, tasks):
    """One Gemini call for every new task name; failures keep the original name and retry next pass."""
    todo = {t["uid"]: t["title"] for t in tasks}
    if ai is None or not todo:
        return {}
    try:
        data = _parse_json(ai.ask(TITLE_PROMPT.format(items=json.dumps(todo, ensure_ascii=False)),
                                  system=TITLE_SYSTEM, max_tokens=2048))
    except Exception as err:
        print(f"Canvas feed: chưa dịch được tên bài ({type(err).__name__})", file=sys.stderr, flush=True)
        return {}
    return {uid: str(v).strip()[:80] for uid, v in (data or {}).items()
            if uid in todo and isinstance(v, str) and v.strip()}


def classify(item, state):
    seen = state.get("seen", {})
    h = fingerprint(item["title"], item["text"])
    rec = seen.get(str(item["id"]))
    if rec:
        return ("same", None) if rec.get("hash") == h else ("edited", str(item["id"]))
    for other_id, other in seen.items():
        if other.get("hash") == h and not other.get("dup_of"):
            return "duplicate", other_id
    return "new", None


def _parse_json(text):
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _parse_posted_date(posted):
    if not posted:
        return None
    if isinstance(posted, datetime):
        return _kst(posted).date() if posted.tzinfo else posted.date()
    if isinstance(posted, date):
        return posted
    text = str(posted).strip()
    if not text:
        return None
    try:
        if len(text) == 10:
            return date.fromisoformat(text)
        dt = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
        return _kst(dt).date() if dt.tzinfo else dt.date()
    except ValueError:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None


def _fix_event_year(day, posted_day):
    """If an event date is >60 days before the posted date, roll year forward while <=330 days after posted."""
    if not posted_day or (posted_day - day).days <= 60:
        return day
    cand, year = day, day.year
    while (posted_day - cand).days > 60:
        year += 1
        try:
            cand = day.replace(year=year)
        except ValueError:
            cand = date(year, 2, 28)
    return cand if (cand - posted_day).days <= 330 else day


def _clean_events(raw, posted=None):
    posted_day = _parse_posted_date(posted)
    out = []
    for ev in raw if isinstance(raw, list) else []:
        if not isinstance(ev, dict) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(ev.get("date") or "")):
            continue
        try:
            day = date.fromisoformat(ev["date"])
        except ValueError:
            continue
        day = _fix_event_year(day, posted_day)
        times = [str(ev.get(k) or "") for k in ("start", "end")]
        times = [t if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t) else None for t in times]
        out.append({"title_vi": str(ev.get("title_vi") or "")[:60], "date": day.isoformat(), "start": times[0],
                    "end": times[1] if times[0] else None, "location": (str(ev.get("location") or "")[:60] or None),
                    "uncertain": bool(ev.get("uncertain"))})
    return out[:4]


def _normalize_state_events(state):
    """Repair saved seen[*].vi.events dates in place from each notice's posted date (no AI call)."""
    seen = state.get("seen") if isinstance(state, dict) else None
    if not isinstance(seen, dict):
        return False
    fixed = False
    for entry in seen.values():
        if not isinstance(entry, dict):
            continue
        vi = entry.get("vi")
        if not isinstance(vi, dict) or not vi.get("events"):
            continue
        cleaned = _clean_events(vi.get("events"), posted=entry.get("posted"))
        if cleaned != vi.get("events"):
            vi["events"] = cleaned
            fixed = True
    return fixed


def translate(ai, item, now, old_text=None):
    if ai is None:
        return None
    old = f"\nBản cũ trước khi giáo viên sửa:\n{old_text}\n" if old_text else ""
    change = ('"nêu rõ thay đổi có ý nghĩa (ngày, giờ, phòng, hạn nộp), ghi cũ sang mới nếu biết; '
              'không chép danh sách sinh viên"') if old_text else "null"
    prompt = PROMPT.format(today=_kst(now).date().isoformat(), posted=item.get("posted") or "không rõ",
                           course=item["course"], title=item["title"], text=item["text"][:4000], old=old, change=change)
    try:
        data = _parse_json(ai.ask(prompt, system=SYSTEM, max_tokens=4096))
    except Exception as err:
        print(f"Canvas feed: chưa dịch được ({type(err).__name__})", file=sys.stderr, flush=True)
        return None
    if not data or not str(data.get("title_vi") or "").strip():
        print("Canvas feed: bản dịch không đọc được JSON", file=sys.stderr, flush=True)
        return None
    return {"title_vi": str(data["title_vi"]).strip()[:80],
            "summary_vi": str(data.get("summary_vi") or "").strip()[:400],
            "body_vi": str(data.get("body_vi") or "").strip()[:6000],
            "important": bool(data.get("important")),
            "change_vi": (str(data.get("change_vi")).strip()[:300] if data.get("change_vi") else None),
            "events": _clean_events(data.get("events"), posted=item.get("posted"))}


def _date_label(d):
    return f"{WEEKDAYS[d.weekday()]}, {d:%d/%m}"


def _entry_date(entry, today):
    dates = sorted({datetime.fromisoformat(ev["date"]).date() for ev in (entry.get("vi") or {}).get("events", [])})
    if not dates:
        return None
    upcoming = [d for d in dates if d >= today]
    return upcoming[0] if upcoming else dates[-1]


def _title(entry, course=True, edited=True):
    vi = entry.get("vi") or {}
    unsure = any(ev.get("uncertain") for ev in vi.get("events", []))
    text = (f"{course_label(entry['course']) + ' - ' if course else ''}{'❓ ' if unsure else ''}"
            f"{vi.get('title_vi') or entry['title']}")
    if entry.get("edited") and edited:  # a label "Đã sửa" in front already says it
        text += " (đã sửa)"
    if entry.get("repeat"):
        text += f" (lần {entry['repeat']})"
    if entry.get("also"):
        text += f", đăng ở {len(entry['also']) + 1} lớp"
    return text


def _callout_kind(entry):
    vi = entry.get("vi") or {}
    if entry.get("repeat"):
        return "quote"
    if any(ev.get("uncertain") for ev in vi.get("events", [])):
        return "info"
    return "warning" if vi.get("important") else "note"


def _received(item):
    """When the feed got a notice or a deadline change; state from before 4/12 has only the posting time."""
    try:
        return _kst(datetime.fromisoformat(item.get("received") or item.get("posted")))
    except (TypeError, ValueError):
        return None


def _is_fresh(when, now):
    return when is not None and now - when < timedelta(hours=FRESH_HOURS)


def _event_over(ev, now):
    clock = ev.get("end") or ev.get("start")
    if not clock:
        return ev["date"] < _kst(now).date().isoformat()
    at = datetime.fromisoformat(f"{ev['date']}T{clock}:00").replace(tzinfo=KST)
    return at + timedelta(hours=0 if ev.get("end") else 1) < now


def _passed(entry, now):
    events = (entry.get("vi") or {}).get("events") or []
    return bool(events) and all(_event_over(ev, now) for ev in events)


def _has_upcoming_event(entry, now):
    today = _kst(now).date()
    return any(
        datetime.fromisoformat(ev["date"]).date() >= today
        for ev in ((entry.get("vi") or {}).get("events") or [])
        if ev.get("date")
    )


def _full_text(entry):
    """Translation (when there is one) and the original, as plain lines."""
    vi = entry.get("vi")
    lines = []
    if vi:
        lines += [line for line in (vi.get("body_vi") or vi.get("summary_vi") or "").splitlines() if line.strip()]
        lines += ["", "**Nguyên văn**"]
    return lines + (entry.get("text") or entry["title"]).splitlines()


def _quote(lines, depth=1):
    mark = " ".join(">" * depth)
    return [f"{mark} {line}" if line else mark for line in lines]


def _callout(entry, now, label=None):
    """An older notice: folded, the event date in its title. With a `label` (key of canvas_stream.LABELS) it sits
    inside a course block: label in front, no course name."""
    vi = entry.get("vi")
    passed = _passed(entry, now)
    day = _entry_date(entry, _kst(now).date())
    suffix = f" ({'đã qua ' if passed else ''}{day:%d/%m})" if day else ""
    head = _title(entry) if label is None else f"{_label_span(label)} {_title(entry, course=False, edited=False)}"
    lines = [f"> [!{'quote' if passed else _callout_kind(entry)}]- {head}{suffix}"]
    if not vi:
        lines += ["> (Chưa dịch được, hệ thống sẽ thử lại ở lần lấy sau.)", ">", "> **Nguyên văn**"]
    elif entry.get("edited") and vi.get("change_vi"):
        lines.append(f"> **Đã sửa:** {vi['change_vi']}")
    posted = f", đăng {datetime.fromisoformat(entry['posted']):%d/%m %H:%M}" if entry.get("posted") else ""
    lines += _quote(_full_text(entry)) + [">", f"> [Mở trên eClass]({entry['url']}){posted}", ""]
    return "\n".join(lines)


def _received_line(when, url):
    link = f", [mở eClass]({url})" if url else ""
    return f"> Nhận {when:%H:%M} ngày {when:%d/%m}{link}"


def _label_span(label):
    from .canvas_stream import label_span
    return label_span(label)


def _fresh_callout(entry, when, now, label="notice"):
    """A new or edited notice: a label, then the summary; the full text folded inside."""
    vi = entry.get("vi")
    passed = _passed(entry, now)
    kind = "quote" if passed or entry.get("repeat") else "bell-tin"
    lines = [f"> [!{kind}]{'-' if kind == 'quote' else '+'} {_label_span(label)} {_title(entry, edited=False)}"
             f"{' (đã qua)' if passed else ''}"]
    if vi:
        if entry.get("edited") and vi.get("change_vi"):
            lines.append(f"> **Đã sửa:** {vi['change_vi']}")
        lines += _quote([line for line in (vi.get("summary_vi") or "").splitlines() if line.strip()])
    else:
        lines.append("> Chưa dịch được, hệ thống sẽ thử lại ở lần lấy sau.")
    lines += [">", _received_line(when, entry.get("url")), ">",
              f"> > [!note]- {'Bản dịch và nguyên văn' if vi else 'Nguyên văn'}"]
    return "\n".join(lines + _quote(_full_text(entry), 2) + [""])


def group_tasks(tasks):
    """Same task, same due date in several courses (school-wide surveys) → one item listing the courses."""
    groups = {}
    for t in sorted(tasks, key=lambda t: (t["due"], t["uid"])):
        key = (t["title"], t["due"], t.get("status") == "done")
        if key in groups:
            group = groups[key]
            group["also"].append(t["course"])
            if (t.get("received") or "") > (group.get("received") or ""):
                group.update({k: t.get(k) for k in NEWS_KEYS})
        else:
            groups[key] = dict(t, also=[])
    return list(groups.values())


def _task_name(task):
    return task.get("title_vi") or task["title"]


def _push_task_name(task):
    """The name for a push: a Korean name Gemini could not translate yet never reaches the phone."""
    name = _task_name(task)
    return "bài chưa dịch tên, xem ghi chú" if HANGUL_RE.search(name) else name


def _task_due(task):
    return datetime.fromisoformat(task["due"]).astimezone(KST)


def _task_title(task, now):
    status = task.get("status")
    if status == "done":
        tail = " - ✓ Đã nộp"
    elif _task_due(task) < now:
        tail = " - Quá hạn, chưa nộp"
    else:
        tail = ""
    if task.get("also"):
        tail += f" - ở {len(task['also']) + 1} lớp"
    return f"{course_label(task['course'])} - Hạn {_task_due(task):%H:%M} - {_task_name(task)}{tail}"


def _task_callout(task, now, prefix=""):
    due = _task_due(task)
    done = task.get("status") == "done"
    state = "Đã nộp" if done else ("Quá hạn, chưa nộp" if due < now else "Chưa nộp")
    lines = [f"> [!{'quote' if done else 'warning'}]- {prefix}{_task_title(task, now)}",
             f"> **{TASK_KIND_VI.get(task.get('kind'), 'Bài tập')}**, hạn nộp {_date_label(due.date())} {due:%H:%M}.",
             f"> Trạng thái trên Canvas: {state}."]
    if task.get("also"):
        lines.append("> Cùng bài ở: " + ", ".join(course_label(c) for c in [task["course"]] + task["also"]) + ".")
    lines += [">", "> **Nguyên văn**", f"> {task['title']}", ">"]
    if task.get("url"):
        lines.append(f"> [Mở trên eClass]({task['url']})")
    return "\n".join(lines + [""])


def _fresh_task(task, when, now, label="task_new"):
    """A new deadline or a moved one."""
    due = _task_due(task)
    done = task.get("status") == "done"
    over = done or due < now
    tail = " (đã nộp)" if done else (" (đã qua)" if over else "")
    moved = task.get("news") == "due_changed" and task.get("old_due")
    lines = [f"> [!{'quote' if over else 'bell-tin'}]{'-' if over else '+'} {_label_span(label)} "
             f"{course_label(task['course'])} - {_task_name(task)}{tail}"]
    day = f"{_date_label(due.date())} lúc {due:%H:%M}"
    if moved:
        before = datetime.fromisoformat(task["old_due"]).astimezone(KST)
        lines.append(f"> Hạn mới {day} (trước đó {before:%d/%m %H:%M}).")
    else:
        lines.append(f"> Hạn nộp {day}.")
    if task.get("also"):
        lines.append(f"> Cùng bài ở {len(task['also']) + 1} lớp.")
    return "\n".join(lines + [">", _received_line(when, task.get("url")), ""])


def visible_tasks(tasks, now):
    """Upcoming deadlines (any status) and recent ones still not submitted."""
    floor = _kst(now).date() - timedelta(days=TASK_PAST_DAYS)
    today = _kst(now).date()
    out = []
    for t in tasks:
        day = _task_due(t).date()
        if day >= today or (day >= floor and t.get("status") != "done"):
            out.append(t)
    return group_tasks(out)


def _md_cell(text):
    return " ".join(str(text or "").split()).replace("|", "\\|")


def _countdown(target_dt, now, *, done=False):
    if done:
        return "✓ Đã nộp"
    delta = target_dt - now
    if delta.total_seconds() < 0:
        return "🔴 Quá hạn"
    if delta <= timedelta(hours=24):
        hours = max(1, int(delta.total_seconds() // 3600))
        return f"🔴 {hours} giờ"
    days = max(1, (target_dt.date() - _kst(now).date()).days)
    if delta <= timedelta(days=3):
        return f"🟠 {days} ngày"
    return f"{days} ngày"


def _left_cell(target_dt, now, kind, *, done=False):
    """The countdown, marked for an optional CSS snippet. Without the snippet it
    reads as before with a bold number; with it the dot is hidden and the row takes its colour."""
    text = _countdown(target_dt, now, done=done)
    marks, dot = [f"bell-{kind}"], ""
    if done:
        marks.append("bell-xong")
        body = text
    else:
        for sign, name in (("🔴", "bell-do"), ("🟠", "bell-cam")):
            if text.startswith(sign):
                marks.append(name)
                dot = f'<span class="bell-cham">{sign} </span>'
                text = text[len(sign):].strip()
        if text == "Quá hạn":
            marks.append("bell-qua")
            body = f"<b>{text}</b>"
        else:
            number, unit = text.split(" ", 1)
            body = f"<b>{number}</b> {unit}"
    return f'<span class="{" ".join(marks)}">{dot}{body}</span>'


def _todo_row(left, when, course, work, *, done=False):
    if done:
        when, course, work = f"~~{when}~~", f"~~{course}~~", f"~~{work}~~"
    return f"| {left} | {when} | {course} | {work} |"


def _todo_table(tasks, now, undated=()):
    """"Cần làm": deadlines first, then undated work, then everything done (✓) at the bottom."""
    from .canvas_stream import stream_name, undated_when
    rows = []  # (sort key, line)
    for t in tasks:
        due = _task_due(t)
        done = t.get("status") == "done"
        name = _md_cell(_task_name(t))
        label = name.replace("[", "\\[").replace("]", "\\]")
        work = f"[{label}]({t['url']})" if t.get("url") else name
        if t.get("also"):
            work += f" - `{len(t['also']) + 1} lớp`"
        line = _todo_row(_left_cell(due, now, "han", done=done), f"{_short_day(due)}, {due:%H:%M}",
                         _md_cell(course_label(t["course"])), work, done=done)
        rows.append(((done, 0, t["due"], t["uid"]), line))
    for n, item in enumerate(undated):
        done = item.get("status") == "done"
        left = (_left_cell(now, now, "han", done=True) if done
                else '<span class="bell-han bell-khong">Không<br>hạn</span>')
        name = _md_cell(stream_name(item))
        label = name.replace("[", "\\[").replace("]", "\\]")
        work = f"[{label}]({item['url']})" if item.get("url") else name
        line = _todo_row(left, undated_when(item), _md_cell(course_label(item["course"])), work, done=done)
        rows.append(((done, 1, "", f"{n:04d}"), line))
    lines = ["## Cần làm", "", "Số ngày còn lại.", "", "| Còn lại | Hạn | Môn | Việc |", "|---|---|---|---|"]
    return lines + [line for _, line in sorted(rows, key=lambda r: r[0])] + [""]


def _grades_table(stream, now):
    """"Điểm mới": the last 14 days, one row for the grades of one course on one day."""
    from .canvas_stream import GRADE_DAYS, grade_group_text, group_grades, recent_grades
    items = recent_grades(stream, now)
    if not items:
        return []
    lines = ["## Điểm mới", "", f"{GRADE_DAYS} ngày, {len(items)} bài.", "",
             "| Điểm | Việc | Môn | Chấm |", "|---|---|---|---|"]
    for group in group_grades(items):
        left, title, when = grade_group_text(group)
        link = f"[{_md_cell(title)}]({group['items'][0]['url']})" if len(group["items"]) == 1 and group["items"][0]["url"] \
            else _md_cell(title)
        lines.append(f'| <span class="bell-diem">{_md_cell(left)}</span> | {link} | '
                     f'{_md_cell(course_label(group["course"]))} | {when} |')
    return lines + [""]


def room_vi(text):
    """"310관 728강의실" → "Tòa 310, phòng 728"; multi-room "310관 726호 or 613호" → "Tòa 310, phòng 726 hoặc phòng 613"."""
    raw = text or ""
    raw = _ROOM_MULTI_RE.sub(r"Tòa \1, phòng \2 hoặc phòng \3", raw)
    return ROOM_RE.sub(r"Tòa \1, phòng \2", raw)


def has_multiple_rooms(location):
    """True when a room string lists two or more distinct room choices (e.g. 310-726 or 310-613)."""
    text = room_vi(location or "")
    if not text:
        return False
    codes = {f"{a}-{b}" for a, b in _ROOM_CODE_RE.findall(text)}
    if len(codes) >= 2:
        return True
    if len(re.findall(r"(?:phòng|room)\s+\d+", text, re.I)) >= 2:
        return True
    if re.search(r"phòng\s+\d+\s*(?:hoặc|or|/|và|,)\s*(?:phòng\s+)?\d+", text, re.I):
        return True
    if re.search(r"\b\d{2,4}\s*(?:hoặc|or|/|또는)\s*\d{2,4}\b", text, re.I):
        return True
    return False


def _match_masked_student_id(pattern_text, student_id):
    """Strict match for an exact or masked student ID (e.g. '20250#12' matching '20250112')."""
    sid = re.sub(r"\D", "", str(student_id or ""))
    if len(sid) < 6:
        return False
    for token in re.findall(r"20\d{2}[\d#*xX]{3,8}", pattern_text or ""):
        if len(token) != len(sid):
            continue
        if all(c in "#*xX" or c == s for c, s in zip(token, sid)):
            # Require at least 5 visible digits so weak masks never false-match.
            if sum(c.isdigit() for c in token) >= 5:
                return True
    return False


def find_personal_room(raw_text, student_identity=None):
    """Return a student's room ONLY when a roster row matches their verified identity unambiguously."""
    if not raw_text or not isinstance(student_identity, dict):
        return None
    sid = str(student_identity.get("student_id") or "").strip()
    name = " ".join(str(student_identity.get("name") or "").split()).lower()
    if not sid:
        return None
    lines = [line.strip() for line in str(raw_text).splitlines() if line.strip()]
    rooms = set()
    for i, line in enumerate(lines):
        if not _match_masked_student_id(line, sid):
            continue
        window = " ".join(lines[max(0, i - 1):min(len(lines), i + 3)])
        if name and name not in window.lower():
            continue
        found = _ROOM_CODE_RE.findall(line) or _ROOM_CODE_RE.findall(window)
        for bld, rm in found:
            rooms.add(f"{bld}-{rm}")
    return next(iter(rooms)) if len(rooms) == 1 else None


def strip_student_roster(text, *, include_note=True):
    """Remove student roster tables/blocks from push text; return (clean_text, had_roster)."""
    lines = (text or "").strip().splitlines()
    out = []
    had_roster = False
    i = 0
    while i < len(lines):
        line = lines[i]
        low = line.strip().lower()
        # Case 1: pipe/markdown table header for student roster
        if _ROSTER_HEADER_RE.search(line):
            had_roster = True
            i += 1
            while i < len(lines):
                s = lines[i].strip()
                if not s:
                    i += 1
                    continue
                if "|" in s or _ROSTER_ID_RE.search(s) or re.fullmatch(r"[-|:\s]+", s):
                    i += 1
                    continue
                break
            continue
        # Case 2: vertical header block (e.g. 순번 / 학번 / 이름 / 학과 / 고사실)
        if low in _ROSTER_VERT_HEADERS:
            j = i
            hdr_hits = 0
            while j < min(len(lines), i + 6) and lines[j].strip().lower() in _ROSTER_VERT_HEADERS:
                hdr_hits += 1
                j += 1
            if hdr_hits >= 3:
                had_roster = True
                i = j
                lookahead = max(3, hdr_hits)
                while i < len(lines):
                    s = lines[i].strip()
                    if (not s or re.fullmatch(r"\d{1,3}", s) or _ROSTER_ID_RE.search(s)
                            or _ROOM_CODE_RE.search(s) or ROOM_RE.search(s)):
                        i += 1
                        continue
                    # Name/department cell inside vertical roster: check upcoming cells in the same row
                    nxt = lines[i + 1:min(len(lines), i + 1 + lookahead)]
                    if any(_ROSTER_ID_RE.search(x) or _ROOM_CODE_RE.search(x) or ROOM_RE.search(x) for x in nxt):
                        i += 1
                        continue
                    break
                continue
        # Case 3: run of >= 3 lines with student IDs or numbered pipe rows
        if _ROSTER_PIPE_ROW_RE.match(line) or _ROSTER_ID_RE.search(line):
            j = i
            hits = 0
            while j < len(lines):
                s = lines[j].strip()
                if _ROSTER_PIPE_ROW_RE.match(s) or _ROSTER_ID_RE.search(s):
                    hits += 1
                    j += 1
                elif hits >= 1 and (not s or re.fullmatch(r"\d{1,3}", s) or _ROOM_CODE_RE.fullmatch(s)):
                    j += 1
                else:
                    break
            if hits >= 3:
                had_roster = True
                i = j
                continue
        out.append(line)
        i += 1
    clean = "\n".join(out).rstrip()
    if had_roster:
        guide = ("(Đã ẩn danh sách sinh viên - xem phân phòng trên eClass hoặc ghi chú.)"
                 if include_note else "(Đã ẩn danh sách sinh viên - xem phân phòng trên eClass.)")
        clean = f"{clean}\n\n{guide}" if clean else guide
    return clean, had_roster


def _fmt_ev_time(ev):
    if not ev.get("start"):
        return "chưa rõ giờ"
    return f"{ev['start']}–{ev['end']}" if ev.get("end") else ev["start"]


def summarize_event_changes(old_entry, new_entry):
    """Build deterministic old -> new diff text for meaningful schedule changes (date/time/room)."""
    old_events = ((old_entry or {}).get("vi") or {}).get("events") or []
    new_events = ((new_entry or {}).get("vi") or {}).get("events") or []
    if not old_events and not new_events:
        return None
    parts = []
    paired = min(len(old_events), len(new_events))
    for i in range(paired):
        oe, ne = old_events[i], new_events[i]
        if oe.get("date") != ne.get("date") and oe.get("date") and ne.get("date"):
            od = _short_day(date.fromisoformat(oe["date"]))
            nd = _short_day(date.fromisoformat(ne["date"]))
            parts.append(f"Đổi ngày: {od} → {nd}")
        if (oe.get("start"), oe.get("end")) != (ne.get("start"), ne.get("end")):
            parts.append(f"Đổi giờ: {_fmt_ev_time(oe)} → {_fmt_ev_time(ne)}")
        oloc, nloc = room_vi(oe.get("location") or ""), room_vi(ne.get("location") or "")
        if oloc != nloc and (oloc or nloc):
            parts.append(f"Đổi phòng: {oloc or 'chưa rõ'} → {nloc or 'chưa rõ'}")
    if len(new_events) > paired:
        for ne in new_events[paired:]:
            nd = _short_day(date.fromisoformat(ne["date"]))
            t = f", {_fmt_ev_time(ne)}" if ne.get("start") else ""
            parts.append(f"Thêm lịch: {ne.get('title_vi') or 'Sự kiện'} ({nd}{t})")
    if len(old_events) > paired:
        for oe in old_events[paired:]:
            od = _short_day(date.fromisoformat(oe["date"]))
            parts.append(f"Bỏ lịch: {oe.get('title_vi') or 'Sự kiện'} ({od})")
    return ("; ".join(parts) + ".") if parts else None


def enrich_edit_change_vi(old_entry, new_entry):
    """Ensure edited notices carry concrete old -> new changes (date/time/room/deadline) without student rosters."""
    vi = new_entry.get("vi")
    if not isinstance(vi, dict):
        return
    struct = summarize_event_changes(old_entry, new_entry)
    raw_change = (vi.get("change_vi") or "").strip()
    if raw_change:
        raw_change, _ = strip_student_roster(raw_change, include_note=False)
    if struct:
        if not raw_change or ("→" not in raw_change and "->" not in raw_change and "sang" not in raw_change.lower()):
            vi["change_vi"] = f"{struct} {raw_change}".strip()[:300] if raw_change else struct[:300]
        else:
            vi["change_vi"] = raw_change[:300]
    elif raw_change:
        vi["change_vi"] = raw_change[:300]


def _upcoming_exams(entries, now):
    today = _kst(now).date()
    exams = []
    for e in entries:
        for ev in (e.get("vi") or {}).get("events", []):
            if not EXAM_RE.search(str(ev.get("title_vi") or "")):
                continue
            day = datetime.fromisoformat(ev["date"]).date()
            if day >= today:
                exams.append((ev["date"], ev.get("start") or "", course_label(e["course"]), ev))
    return sorted(exams, key=lambda x: (x[0], x[1], x[2]))


def _exam_callout(exams, now):
    lines = ["> [!important] 📝 Lịch thi",
             "> | Còn lại | Ngày & giờ | Môn | Phòng & ghi chú |",
             "> |---|---|---|---|"]
    for date_s, start, course, ev in exams:
        day = datetime.fromisoformat(date_s).date()
        end = ev.get("end")
        when = _short_day(day)
        if start and end:
            when += f", {start}–{end}"
        elif start:
            when += f", {start}"
        target = datetime.fromisoformat(f"{date_s}T{start or '09:00'}:00").replace(tzinfo=KST)
        left = _left_cell(target, now, "thi")
        notes = []
        if ev.get("uncertain"):
            notes.append("`❓ Dự kiến`")
        if ev.get("location"):
            notes.append(f"`{_md_cell(room_vi(ev['location']))}`")
        notes.append(_md_cell(ev.get("title_vi") or "Thi"))
        lines.append(f"> | {left} | {when} | {_md_cell(course)} | {' - '.join(notes)} |")
    return lines + [""]


def _strip_updated_stamp(text):
    if text is None:
        return None
    return re.sub(r"^Cập nhật \d{2}:\d{2} \d{2}/\d{2}", "Cập nhật --:-- --/--", text, count=1, flags=re.M)


def _stream_card(item, label, when, now):
    """One new item of the activity stream, as a card of "Mới nhận"."""
    from .canvas_stream import stream_name
    lines = [f"> [!bell-tin]+ {_label_span(label)} {course_label(item['course'])} - {stream_name(item)}"]
    folded = item["type"] in ("message", "discussion") and item.get("detail")
    if folded:
        lines.append(f"> {item.get('summary_vi') or 'Chưa dịch được, hệ thống sẽ thử lại ở lần lấy sau.'}")
    link = f", [mở eClass]({item['url']})" if item.get("url") else ""
    lines += [">", f"> Nhận {when:%H:%M} ngày {when:%d/%m}{link}"]
    if folded:
        lines += [">", "> > [!note]- Nguyên văn"] + _quote(item["detail"].splitlines(), 2)
    return "\n".join(lines + [""])


def _grades_card(group, when):
    from .canvas_stream import grade_group_text
    left, title, shown = grade_group_text(group)
    n = len(group["items"])
    link = f", [xem điểm]({group['items'][0]['url']})" if n == 1 and group["items"][0]["url"] else ""
    body = f"Điểm {left}." if n == 1 else f"{n} bài được chấm."
    return "\n".join([f"> [!bell-tin]+ {_label_span('grade')} {course_label(group['course'])} - {title}",
                      f"> {body}", ">", f"> {shown[0].upper() + shown[1:]}{link}", ""])


def _fresh_block(row, now):
    if row["src"] == "notice":
        return _fresh_callout(row["obj"], row["when"], now, row["kind"])
    if row["src"] == "task":
        return _fresh_task(row["obj"], row["when"], now, row["kind"])
    if row["src"] == "grades":
        return _grades_card(row["obj"], row["when"])
    return _stream_card(row["obj"], row["kind"], row["when"], now)


def _older_block(course):
    from .canvas_stream import label_span, stream_name
    lines = [f"> [!bell-mon]- {course['course']} ({course['count']} tin)"]
    for week in course["weeks"]:
        lines += [f"> **{week['week']}**", ">"]
        for r in week["rows"]:
            if r["src"] == "notice":
                lines += _quote(_callout(r["obj"], r["_now"], r["kind"]).splitlines())
            else:
                item = r["obj"]
                name = stream_name(item)
                text = f"[{name}]({item['url']})" if item.get("url") else name
                if item["type"] == "grade":
                    text += f" - {item['grade_text']}"
                lines.append(f"> - {label_span(r['kind'])} {text} {r['when']:%d/%m}")
        lines.append(">")
    return "\n".join(lines[:-1] + [""])


def _notices_section(extra_notices):
    """Render notices collected from non-Canvas sources (OIAS, dorm, custom plugins)."""
    rows = [r for r in (extra_notices or ()) if r and r.get("title")]
    if not rows:
        return ""
    lines = ["## Thông báo ngoài Canvas", "", "| Nguồn | Ngày | Tiêu đề |", "| --- | --- | --- |"]
    for r in rows:
        src = _md_cell(r.get("source_label") or r.get("source") or "Khác")
        when = _md_cell(r.get("date") or "")
        title = _md_cell(r.get("title_vi") or r.get("title") or "")
        url = r.get("url") or ""
        link = f"[{title}]({url})" if url else title
        lines.append(f"| {src} | {when} | {link} |")
    return "\n".join(lines)


def render_note(entries, now, updated=None, tasks=(), stream=(), *,
                section_order=None, template_text=None, doc_title="Campus Brief - Thông báo",
                extra_notices=(), tz=KST):
    """Render Markdown summary with configurable section order, optional template, and extra sources."""
    from .canvas_stream import fresh_summary, fresh_timeline, older_by_course, undated_rows
    stream = list(stream)
    timeline = fresh_timeline(entries, tasks, stream, now, is_fresh=_is_fresh)
    exams = _upcoming_exams(entries, now)
    undated = undated_rows(stream, now)
    total = sum(r["n"] for r in timeline)
    stamp = (updated or now).astimezone(tz)
    count = (f"có {total} tin nhận trong {FRESH_HOURS} giờ" if total
             else f"không có tin mới trong {FRESH_HOURS} giờ")
    updated_line = f"Cập nhật {stamp:%H:%M %d/%m}, {count}. File được tạo tự động bởi Campus Brief."

    sections_map = {}
    if tasks or undated:
        sections_map["deadlines"] = "\n".join(_todo_table(tasks, now, undated)).strip()
    if exams:
        sections_map["exams"] = "\n".join(_exam_callout(exams, now)).strip()
    notices_md = _notices_section(extra_notices)
    if notices_md:
        sections_map["notices"] = notices_md
    grades_lines = _grades_table(stream, now)
    if grades_lines:
        sections_map["grades"] = "\n".join(grades_lines).strip()
    fresh_lines = [f"## {FRESH_HEADING}", ""]
    if timeline:
        fresh_lines += [fresh_summary(timeline), ""] + [_fresh_block(r, now) for r in timeline]
    else:
        fresh_lines += [f"Không có gì mới trong {FRESH_HOURS} giờ qua."]
    sections_map["fresh"] = "\n".join(fresh_lines).strip()
    older = older_by_course(entries, stream, now, is_fresh=_is_fresh)
    if older:
        older_lines = ["## Cũ hơn, theo môn", "", "Môn có tin gần nhất lên đầu.", ""]
        for course in older:
            for week in course["weeks"]:
                for r in week["rows"]:
                    r["_now"] = now
            older_lines.append(_older_block(course))
        sections_map["older"] = "\n".join(older_lines).strip()

    order = list(section_order) if section_order is not None else list(DEFAULT_SECTIONS)
    return render_with_template(
        template_text,
        title=doc_title,
        updated=updated_line,
        sections_map=sections_map,
        section_order=order,
    )


def _cut(text, limit=PUSH_MAX_BYTES):
    raw = (text or "").encode()
    if len(raw) <= limit:
        return text or ""
    return raw[: limit - 3].decode("utf-8", "ignore").rstrip() + "…"


def _buttons(eclass_url="", note_url=NOTE_URL, note_label="Mở ghi chú", first_label="Mở eClass"):
    """No "click" on any push: tapping stays in ntfy so it can be skimmed. Links are buttons. The first
    button is named after the kind of item (Mở eClass, Mở bài, Xem điểm, ...)."""
    eclass = [{"action": "view", "label": first_label, "url": eclass_url}] if eclass_url else []
    note = [{"action": "view", "label": note_label, "url": note_url}] if note_url else []
    return eclass + note


def _with_actions(payload, actions):
    if actions:
        payload["actions"] = actions
    return payload


def _short_day(d):
    return f"{SHORT_WEEKDAYS[d.weekday()]} {d:%d/%m}"


def _left(day, now):
    days = (day - _kst(now).date()).days
    return "hôm nay" if days == 0 else (f"còn {days} ngày" if days > 0 else "đã qua")


def _push_event_lines(ev, now, *, personal_room=None, include_note=True):
    day = datetime.fromisoformat(ev["date"]).date()
    when = _short_day(day)
    if ev.get("start"):
        when += f", {ev['start']}" + (f"–{ev['end']}" if ev.get("end") else "")
    lines = [f"🗓 {'❓ ' if ev.get('uncertain') else ''}{when} ({_left(day, now)})"]
    if ev.get("location"):
        loc = room_vi(ev["location"])
        if has_multiple_rooms(loc):
            if personal_room:
                lines.append(f"📍 {loc} - phòng của bạn: {room_vi(personal_room)} (theo danh sách)")
            else:
                where = "eClass/ghi chú" if include_note else "eClass"
                lines.append(f"📍 {loc} (xem danh sách trên {where})")
        else:
            lines.append(f"📍 {loc}")
    return lines


def _push_body(text, *, include_note=True):
    """Translated notice up to its first "---" line (signatures, phone numbers), without student rosters."""
    lines = (text or "").strip().splitlines()
    clipped = False
    for i, line in enumerate(lines):
        if re.fullmatch(r"-{3,}", line.strip()):
            lines = lines[:i]
            clipped = True
            break
    body, _ = strip_student_roster("\n".join(lines), include_note=include_note)
    return (body.rstrip() + "\n…") if clipped else body


def push_payload(entry, kind, topic, now=None, *, include_note=True, note_url=None, note_label="Mở ghi chú",
                 student_identity=None):
    """Mockup "Canvas tin ntfy rõ hơn (4-12)": one glance gives the subject, the date and the room."""
    now = now or datetime.now(KST)
    vi = entry.get("vi") or {}
    course = safe_course(entry["course"])
    events = vi.get("events") or []
    upcoming = [ev for ev in events if not _event_over(ev, now)][:PUSH_EVENTS]
    personal_room = find_personal_room(entry.get("text") or "", student_identity=student_identity)
    when = [line for ev in upcoming
            for line in _push_event_lines(ev, now, personal_room=personal_room, include_note=include_note)]
    if not vi:
        title = f"📄 {course}: " + ("tin mới, chưa dịch" if HANGUL_RE.search(entry["title"]) else entry["title"])
        message = UNTRANSLATED_VI
    elif kind == "edited":
        title = f"✏️ {course}: đã sửa"
        change_text, _ = strip_student_roster(vi.get("change_vi") or vi.get("summary_vi") or "",
                                              include_note=include_note)
        message = "\n".join([change_text] + ([""] + when if when else []))
    else:
        first = (upcoming or events or [{}])[0]
        title = f"{'⚠️' if vi.get('important') else '📄'} {course}: {first.get('title_vi') or vi['title_vi']}"
        body = _push_body(vi.get("body_vi") or vi.get("summary_vi"), include_note=include_note)
        message = "\n".join(when + ([""] if when and body else []) + ([body] if body else []))
    actions = _buttons(entry.get("url"), FRESH_URL if include_note else note_url, note_label=note_label)
    priority = 4 if vi.get("important") and kind != "edited" else 3  # 2 is silent on iPhone: none
    return _with_actions({"topic": topic, "title": _cut(title, 200), "message": _cut(message.strip() or title),
                          "priority": priority}, actions)


def _event_line(ev, course):
    when = datetime.fromisoformat(ev["date"]).strftime("%d/%m") + (f" {ev['start']}" if ev.get("start") else "")
    return f"{when} - {ev.get('title_vi')} - {course}"


def _task_line(task):
    more = f" - ở {len(task['also']) + 1} lớp" if task.get("also") else ""
    return f"{_task_due(task):%d/%m %H:%M} - Hạn nộp: {_push_task_name(task)} - {safe_course(task['course'])}{more}"


def open_tasks(tasks, now):
    return group_tasks(t for t in tasks if t.get("status") != "done" and _task_due(t) >= now)


def task_push_payload(task, kind, topic, old_due=None, now=None, *, include_note=True, note_url=None,
                      note_label="Mở ghi chú"):
    due = _task_due(task)
    lines = [_push_task_name(task)]
    if kind == "due_changed":
        title = f"⏰ {safe_course(task['course'])}: đổi hạn"
        lines.append(f"Mới: {_short_day(due.date())}, {due:%H:%M}")
        if old_due:
            before = datetime.fromisoformat(old_due).astimezone(KST)
            lines.append(f"Cũ: {_short_day(before.date())}, {before:%H:%M}")
    else:
        title = f"📌 {safe_course(task['course'])}: bài mới"
        lines.append(f"⏰ Hạn {_short_day(due.date())}, {due:%H:%M} ({_left(due.date(), now or datetime.now(KST))})")
    if task.get("also"):
        lines.append(f"Cùng bài ở {len(task['also']) + 1} lớp.")
    actions = _buttons(task.get("url"), FRESH_URL if include_note else note_url, note_label=note_label,
                       first_label="Mở bài")
    return _with_actions({"topic": topic, "title": _cut(title, 200), "message": _cut("\n".join(lines)), "priority": 4},
                         actions)


def task_digest_payload(tasks, now, topic, *, include_note=True, note_url=None, note_label="Mở ghi chú"):
    pending = open_tasks(tasks, now)
    head = (f"Đã lưu hạn nộp vào ghi chú: {len(pending)} bài chưa nộp." if include_note
            else f"Đã lấy hạn nộp Canvas: {len(pending)} bài chưa nộp.")
    body = "\n".join(_task_line(t) for t in pending[:6])
    actions = _buttons(note_url=NOTE_URL if include_note else note_url, note_label=note_label)
    return _with_actions({"topic": topic, "title": "Campus Brief - Hạn nộp Canvas",
                          "message": _cut(head + ("\n" + body if body else "")), "priority": 3}, actions)


def digest_payload(entries, now, topic, tasks=(), *, include_note=True, note_url=None, note_label="Mở ghi chú"):
    today = _kst(now).date()
    lines = []
    for e in entries:
        for ev in (e.get("vi") or {}).get("events", []):
            if datetime.fromisoformat(ev["date"]).date() >= today:
                lines.append((ev["date"], ev.get("start") or "", _event_line(ev, safe_course(e["course"]))))
    pending = open_tasks(tasks, now)
    for t in pending:
        due = _task_due(t)
        lines.append((due.date().isoformat(), f"{due:%H:%M}", _task_line(t)))
    head = f"Đã lấy {len(entries)} thông báo trong {WINDOW_DAYS} ngày qua"
    tail = ", xếp theo ngày trong ghi chú." if include_note else "."
    head += f" và {len(pending)} bài chưa nộp{tail}" if pending else tail
    body = "\n".join(x[2] for x in sorted(lines)[:6])
    actions = _buttons(note_url=NOTE_URL if include_note else note_url, note_label=note_label)
    return _with_actions({"topic": topic, "title": "Campus Brief - Thông báo Canvas",
                          "message": _cut(head + ("\n" + body if body else "")), "priority": 3}, actions)


def _sig(ev):
    return hashlib.sha1(json.dumps(ev, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


def calendar_events(entries, tasks, now):
    today = _kst(now).date()
    out = []
    for e in entries:
        vi = e.get("vi")
        if not vi:
            continue
        course = course_label(e["course"])
        desc = (vi.get("summary_vi") or "") + "\n\nNguyên văn:\n" + (e.get("text") or "")[:1200] + f"\n\nLink gốc: {e['url']}"
        for i, ev in enumerate(vi.get("events", [])):
            day = datetime.fromisoformat(ev["date"]).date()
            if day < today:
                continue
            title = f"{'❓ ' if ev.get('uncertain') else ''}{ev.get('title_vi') or vi['title_vi']} - {course}"
            if ev.get("start"):
                start = datetime.fromisoformat(f"{ev['date']}T{ev['start']}:00").replace(tzinfo=KST)
                end = datetime.fromisoformat(f"{ev['date']}T{ev['end']}:00").replace(tzinfo=KST) if ev.get("end") else None
                if not end or end <= start:
                    end = start + timedelta(hours=1)
                item = {"uid": f"ann-{e['id']}-{i}", "title": title, "allDay": False,
                        "start": start.isoformat(), "end": end.isoformat()}
            else:  # noon keeps the same day whatever time zone the script runs in
                noon = f"{ev['date']}T12:00:00+09:00"
                item = {"uid": f"ann-{e['id']}-{i}", "title": title, "allDay": True, "start": noon, "end": noon}
            item.update(location=room_vi(ev.get("location") or ""), description=desc)
            if not item["allDay"] and EXAM_RE.search(ev.get("title_vi") or vi["title_vi"]):
                item["exam"] = True
            out.append(item)
    for t in open_tasks(tasks, now):
        due = _task_due(t)
        noon = f"{due.date().isoformat()}T12:00:00+09:00"
        out.append({"uid": t["uid"], "title": f"⏰ {due:%H:%M} {course_label(t['course'])} - {_task_name(t)}",
                    "allDay": True, "start": noon, "end": noon, "location": "",
                    "description": f"Tên gốc: {t['title']}\n\nLink gốc: {t['url']}"})
    for item in out:
        # Keep the content signature stable. Reminder migration must not rewrite event details.
        item["sig"] = _sig({k: v for k, v in item.items() if k != "exam"})
    return out


def _stamp(iso):
    return f"{datetime.fromisoformat(iso).astimezone(KST):%H:%M %d/%m}"


def health_step(health, ok, now):
    """One Canvas pass → (new health, "down" | "up" | None). Alert once after FAIL_LIMIT failures in a row."""
    h = dict(health or {})
    if ok:
        alert = "up" if h.get("alerted") else None
        return {"fails": 0, "alerted": False, "fresh_at": _kst(now).isoformat(timespec="seconds")}, alert
    h["fails"] = int(h.get("fails") or 0) + 1
    return h, ("down" if h["fails"] >= FAIL_LIMIT and not h.get("alerted") else None)


def health_payload(kind, health, now, topic):
    if kind == "up":
        title, message = "Campus Brief - Canvas chạy lại", f"Đã lấy lại được dữ liệu Canvas lúc {_stamp(now.isoformat())}."
    else:
        fresh = health.get("fresh_at")
        old = f"Dữ liệu đang dùng từ {_stamp(fresh)}." if fresh else "Chưa có dữ liệu nào."
        title = "Campus Brief - Canvas đang lỗi"
        message = f"Không lấy được thông báo hoặc hạn nộp từ Canvas {health['fails']} lần liên tiếp. {old}"
    return {"topic": topic, "title": title, "message": message, "priority": 3}


def brief_slot_due(now, brief_times, done_slots, *, window_minutes=360, prep_minutes=10, tz=KST):
    """Return `(phase, slot_key)` for the first pending scheduled brief slot, or `(None, None)`.

    - `phase == "prep"` during `[slot - prep_minutes, slot)`
    - `phase == "send"` during `[slot, slot + window_minutes)`
    `slot_key` is `YYYY-MM-DD@HH:MM` so multiple daily slots (e.g. `08:00, 20:00`) work independently.
    """
    if not brief_times:
        return None, None
    local = now.astimezone(tz)
    done = set(done_slots or ())
    day = local.date().isoformat()
    now_mins = local.hour * 60 + local.minute
    for hh, mm in sorted(brief_times):
        slot_key = f"{day}@{hh:02d}:{mm:02d}"
        if slot_key in done or day in done:
            continue
        slot_mins = hh * 60 + mm
        if slot_mins - prep_minutes <= now_mins < slot_mins:
            return "prep", slot_key
        if slot_mins <= now_mins < min(24 * 60, slot_mins + window_minutes):
            return "send", slot_key
    return None, None


def morning_phase(now, done_day):
    """"prep" (refresh Canvas), "send", or None. Late starts catch up until MORNING_LAST, then the day is skipped."""
    now = _kst(now)
    if done_day == now.date().isoformat():
        return None
    hm = (now.hour, now.minute)
    if MORNING_PREP <= hm < MORNING_AT:
        return "prep"
    if MORNING_AT <= hm < MORNING_LAST:
        return "send"
    return None


def morning_payload(tasks, entries, now, topic, stale_since=None, *, include_note=False, note_url=None,
                    note_label="Mở ghi chú", extra_notices=(), brief_title="☀️ Bản tin sáng",
                    send_empty=False, tz=KST):
    """Show near deadlines, exams, and queued notices from extra sources (OIAS, dorm, custom)."""
    local = now.astimezone(tz)
    today = local.date()
    days = {today: "Hôm nay", today + timedelta(days=1): "Mai"}
    pending = open_tasks(tasks, now)
    upcoming = _upcoming_exams(entries, now)
    notices = [n for n in (extra_notices or ()) if n and (n.get("title_vi") or n.get("title"))]
    if not pending and not upcoming and not notices and not send_empty:
        return None
    due = [t for t in pending if _task_due(t).astimezone(tz).date() in days]
    exams = [x for x in upcoming
             if datetime.fromisoformat(x[0]).date() <= today + timedelta(days=EXAM_AHEAD_DAYS)]
    lines = [f"Canvas đang lỗi, dữ liệu cũ từ {_stamp(stale_since)}."] if stale_since else []
    actions = _buttons(note_url=NOTE_URL if include_note else note_url, note_label=note_label)
    if not due and not exams and not notices:
        if pending:
            lines.append(_task_line(min(pending, key=_task_due)))
        if upcoming:
            _, _, course, ev = upcoming[0]
            if HANGUL_RE.search(ev["title_vi"]):
                ev = dict(ev, title_vi="Lịch thi")
            lines.append(_event_line(ev, safe_course(course)))
        if not lines:
            lines.append("Không có hạn nộp, lịch thi hay thông báo mới.")
        return _with_actions({"topic": topic, "title": f"{brief_title} - Lịch sắp tới",
                              "message": _cut("\n".join(lines)), "priority": 3}, actions)
    for t in due:
        d = _task_due(t).astimezone(tz)
        more = f", ở {len(t['also']) + 1} lớp" if t.get("also") else ""
        lines.append(f"▪ {days[d.date()]} {d:%H:%M}, {_push_task_name(t)}, {safe_course(t['course'])}{more}")
    for date_s, start, course, ev in exams:
        parts = [_short_day(datetime.fromisoformat(date_s).date()) + (f" {start}" if start else ""),
                 "Lớp khác" if HANGUL_RE.search(course) else course]
        if ev.get("location"):
            parts.append(room_vi(ev["location"]).replace("Tòa ", "tòa ").replace(", phòng ", " phòng "))
        if ev.get("uncertain"):
            parts.append("❓ dự kiến")
        lines.append("▪ " + ", ".join(parts))
    for n in notices[:8]:
        src = n.get("source_label") or n.get("source") or "Tin trường"
        title = n.get("title_vi") or n.get("title")
        lines.append(f"▪ [{src}] {title}")
    if not due and pending:
        lines += ["", "Hôm nay và mai không có hạn nộp."]
        nxt = min(pending, key=_task_due)
        nd = _task_due(nxt).astimezone(tz)
        more = f", ở {len(nxt['also']) + 1} lớp" if nxt.get("also") else ""
        lines.append(f"Hạn nộp gần nhất: {_short_day(nd.date())} {nd:%H:%M}, {_push_task_name(nxt)}, {safe_course(nxt['course'])}{more}")
    parts = (
        [f"{len(due)} hạn nộp"] * bool(due)
        + [f"{len(exams)} lịch thi trong {EXAM_AHEAD_DAYS} ngày"] * bool(exams)
        + [f"{len(notices)} tin mới"] * bool(notices)
    )
    soon = any(_task_due(t).astimezone(tz).date() == today for t in due)
    return _with_actions({"topic": topic, "title": f"{brief_title}: " + ", ".join(parts),
                          "message": _cut("\n".join(lines)), "priority": 4 if soon else 3}, actions)


class CanvasFeed:
    def __init__(self, client, ai, state_path, note_path=NOTE_PATH, push=None, calendar=None,
                 clock=lambda: datetime.now(KST), interval=1800, doc_sync=None, note_label="Mở ghi chú",
                 extras=(), student_identity=None, fallback_ai=None, *,
                 section_order=None, template_text=None, doc_title="Campus Brief - Thông báo",
                 extra_notices_fn=None, brief_times=((8, 0),), brief_window_minutes=360,
                 brief_title="☀️ Bản tin sáng", send_empty_brief=False, tz=KST,
                 instant_push=True):
        self.client, self.ai = client, ai
        self.fallback_ai = fallback_ai  # Groq: summaries when Gemini fails
        self.extras = list(extras)  # other notice sources stepped from the same loop
        self.state_path = Path(state_path)
        self.note_path = Path(note_path) if note_path else None
        self.include_note = self.note_path is not None and NOTE_URL is not None
        self.note_label = note_label
        self.section_order = list(section_order) if section_order is not None else list(DEFAULT_SECTIONS)
        self.template_text = template_text
        self.doc_title = doc_title
        self.extra_notices_fn = extra_notices_fn
        self.brief_times = tuple(brief_times) if brief_times is not None else ()
        self.brief_window_minutes = int(brief_window_minutes)
        self.brief_title = brief_title
        self.send_empty_brief = bool(send_empty_brief)
        self.tz = tz
        self.instant_push = bool(instant_push)
        self.student_identity = student_identity
        self.push, self.calendar, self.doc_sync, self.clock = push, calendar, doc_sync, clock
        self.interval = max(300, int(interval))
        self._stop = threading.Event()
        self._next_run = None
        self._fresh_day = None  # day whose morning refresh already ran

    def delivery_status(self):
        return delivery_summary(self._load_raw())

    @staticmethod
    def _normalize_push_result(raw, now):
        now_iso = _kst(now).isoformat(timespec="seconds")
        if isinstance(raw, dict):
            ok = bool(raw.get("ok"))
            msg_id = str(raw["message_id"]).strip()[:80] if raw.get("message_id") else None
            accepted_at = str(raw.get("accepted_at") or (now_iso if ok else "")) or None
            err = scrub_secrets(raw.get("error")) or None
            http_status = raw.get("http_status")
            retryable = bool(raw.get("retryable", not ok)) if not ok else False
            return {"ok": ok, "http_status": http_status, "message_id": msg_id, "accepted_at": accepted_at,
                    "error": err, "retryable": retryable, "iphone_display": "unconfirmed"}
        ok = bool(raw)
        return {"ok": ok, "http_status": 200 if ok else None, "message_id": None,
                "accepted_at": now_iso if ok else None, "error": None if ok else "send_failed",
                "retryable": not ok, "iphone_display": "unconfirmed"}

    def _deliver(self, state, key, kind, ref_id, payload, now, *, supersede_ref=False, queue_retry=True):
        """Send one push via self.push with dedupe, scrubbed error tracking, and retry persistence."""
        deliveries = state.setdefault("deliveries", {})
        existing = deliveries.get(key)
        if isinstance(existing, dict) and existing.get("status") in ("ntfy_accepted", "failed_permanent"):
            return False
        if supersede_ref and ref_id:
            for other_key, other in deliveries.items():
                if (other_key != key and isinstance(other, dict) and other.get("ref_id") == ref_id
                        and other.get("status") in ("pending", "retry_scheduled")):
                    other["status"] = "superseded"
                    other.pop("payload", None)
        now_iso = _kst(now).isoformat(timespec="seconds")
        rec = dict(existing) if isinstance(existing, dict) else {
            "key": key, "kind": kind, "ref_id": ref_id,
            "title": str(payload.get("title") or "")[:120],
            "detected_at": now_iso, "attempts": 0,
            "ntfy_accepted_at": None, "message_id": None,
            "iphone_display": "unconfirmed",
        }
        detected_iso = rec.get("detected_at") or now_iso
        if rec.get("attempts", 0) > 0:
            try:
                age = _kst(now) - datetime.fromisoformat(detected_iso).astimezone(KST)
            except ValueError:
                age = timedelta(0)
            if age > timedelta(hours=MAX_RETRY_AGE_HOURS):
                rec["status"] = "failed_permanent"
                rec["error"] = "retry_expired"
                rec["last_attempt_at"] = now_iso
                rec.pop("payload", None)
                deliveries[key] = rec
                return False
        try:
            raw_res = self.push(payload)
        except Exception as err:
            raw_res = PushReceipt(ok=False, http_status=None, message_id=None, accepted_at=None,
                                  error=scrub_secrets(f"{type(err).__name__}: {err}", (payload.get("topic"),)),
                                  retryable=True, iphone_display="unconfirmed")
        norm = self._normalize_push_result(raw_res, now)
        rec["title"] = str(payload.get("title") or rec.get("title") or "")[:120]
        rec["attempts"] = int(rec.get("attempts") or 0) + 1
        rec["last_attempt_at"] = now_iso
        rec["http_status"] = norm["http_status"]
        rec["message_id"] = norm["message_id"]
        rec["ntfy_accepted_at"] = norm["accepted_at"]
        rec["iphone_display"] = "unconfirmed"
        rec["error"] = norm["error"]
        if norm["ok"]:
            rec["status"] = "ntfy_accepted"
            rec.pop("payload", None)
        elif norm["retryable"] and rec["attempts"] < MAX_DELIVERY_ATTEMPTS:
            rec["status"] = "retry_scheduled"
            if queue_retry:
                rec["payload"] = {k: v for k, v in payload.items() if k != "topic"}
            else:
                rec.pop("payload", None)
        else:
            rec["status"] = "failed_permanent"
            rec.pop("payload", None)
        deliveries[key] = rec
        return norm["ok"]

    def _retry_deliveries(self, state, now, topic, *, skip_keys=()):
        """Retry previously failed temporary deliveries across cycles and restarts."""
        if not self.push:
            return 0, 0
        deliveries = state.get("deliveries")
        if not isinstance(deliveries, dict):
            return 0, 0
        due = [
            (k, rec) for k, rec in deliveries.items()
            if k not in skip_keys and isinstance(rec, dict)
            and rec.get("status") in ("pending", "retry_scheduled") and isinstance(rec.get("payload"), dict)
        ]
        due.sort(key=lambda pair: pair[1].get("detected_at") or "")
        retried_ok = 0
        for key, rec in due:
            payload = dict(rec["payload"], topic=topic)
            if self._deliver(state, key, rec.get("kind") or "retry", rec.get("ref_id"), payload, now):
                retried_ok += 1
        still_pending = sum(
            1 for rec in deliveries.values()
            if isinstance(rec, dict) and rec.get("status") in ("pending", "retry_scheduled") and rec.get("payload")
        )
        return retried_ok, still_pending

    @staticmethod
    def _prune_deliveries(state, now):
        deliveries = state.get("deliveries")
        if not isinstance(deliveries, dict):
            return
        cutoff = (_kst(now) - timedelta(days=KEEP_DAYS)).isoformat()
        completed = []
        for k, rec in list(deliveries.items()):
            if not isinstance(rec, dict):
                del deliveries[k]
                continue
            if rec.get("status") in ("pending", "retry_scheduled") and rec.get("payload"):
                continue
            stamp = rec.get("last_attempt_at") or rec.get("detected_at") or cutoff
            if stamp < cutoff:
                del deliveries[k]
            else:
                completed.append((stamp, k))
        if len(completed) > KEEP_DELIVERIES:
            completed.sort()
            for _, k in completed[:-KEEP_DELIVERIES]:
                deliveries.pop(k, None)

    def _load_raw(self):
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _load(self):
        data = self._load_raw()
        _normalize_state_events(data)
        return data

    def _save(self, state):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def _sync_tasks(self, state, now):
        """Refresh deadlines in state. Returns (pushes, first_time, ok); a Canvas error keeps the last known list."""
        fetched = fetch_tasks(self.client, now)
        if fetched is None:
            return [], False, False
        state["tasks_synced"] = _kst(now).isoformat(timespec="seconds")  # PUB: freshness of the deadline list
        first = "tasks" not in state
        old = state.get("tasks") or {}
        tasks, pushes = {}, []
        for t in (t for t in fetched if not is_survey(t)):
            prev = old.get(t["uid"]) or {}
            if prev.get("title") == t["title"] and prev.get("title_vi"):
                t["title_vi"] = prev["title_vi"]
            if prev.get("due") == t["due"]:  # news the feed already saw stays news until it ages out
                t.update({k: prev[k] for k in NEWS_KEYS if k in prev})
            tasks[t["uid"]] = t
            if first or t["status"] == "done" or _task_due(t) < now:
                continue
            kind = "new" if not prev else ("due_changed" if prev.get("due") != t["due"] else None)
            if kind:
                t.update(news=kind, received=_kst(now).isoformat(timespec="seconds"), old_due=prev.get("due"))
                pushes.append((t, kind, prev.get("due")))
        need = {}
        for t in visible_tasks(tasks.values(), now):
            if not t.get("title_vi"):
                need.setdefault(t["title"], t)
        names = translate_titles(self.ai, list(need.values())[:30])
        by_title = {need[title]["uid"]: title for title in need}
        for t in tasks.values():
            for uid, name in names.items():
                if by_title.get(uid) == t["title"]:
                    t["title_vi"] = name
        state["tasks"] = tasks
        grouped = {}
        for t, kind, old_due in pushes:
            key = (t["title"], t["due"], kind)
            if key in grouped:
                grouped[key][0]["also"].append(t["course"])
            else:
                grouped[key] = (dict(t, also=[]), kind, old_due)
        return list(grouped.values()), first, True

    def _sync_stream(self, state, now, tasks):
        """Read the activity stream (read-only) into state["stream"]. Returns (new items, first time).
        A Canvas error here keeps what the feed knows and never fails the pass (announcements and deadlines decide that)."""
        from . import canvas_stream as cs
        raw = cs.fetch_stream(self.client)
        if raw is None:
            return [], False
        first = "stream" not in state
        names = {c["id"]: c["name"] for c in (self.client.active_courses() or [])}
        items = cs.classify_stream(raw, names=names, task_uids={t["uid"] for t in tasks}, now=now)
        stream, new = cs.merge_stream(state.get("stream"), items, now, first=first)
        need = [{"uid": sid, "title": i["title"]} for sid, i in stream.items()
                if i["type"] != "file" and not i.get("title_vi") and HANGUL_RE.search(i["title"])]
        names_vi = translate_titles(self.ai, need[:30])
        for sid, name in names_vi.items():
            stream[sid]["title_vi"] = name
        self._summarize(stream)
        state["stream"] = cs.prune_stream(stream, now)
        return [state["stream"][i["sid"]] for i in new if i["sid"] in state["stream"]], first

    def _summarize(self, stream):
        """A one-sentence Vietnamese `summary_vi` for each message and discussion with a body; the ones that failed
        are asked again next pass (a few times), so a push may go out with the stand-in sentence first."""
        if self.ai is None and self.fallback_ai is None:
            return
        need = sorted((i for i in stream.values() if i["type"] in ("message", "discussion") and i.get("detail")
                       and not i.get("summary_vi") and i.get("summary_tries", 0) < SUMMARY_TRIES),
                      key=lambda i: i["at"], reverse=True)[:SUMMARY_PER_PASS]
        if not need:
            return
        done = summarize_items(self.ai, need, self.fallback_ai)
        for item in need:
            if item["sid"] in done:
                stream[item["sid"]]["summary_vi"] = done[item["sid"]]
            else:
                stream[item["sid"]]["summary_tries"] = item.get("summary_tries", 0) + 1

    @staticmethod
    def _shown_stream(state, now):
        floor = (_kst(now) - timedelta(days=WINDOW_DAYS)).isoformat()
        return [i for i in (state.get("stream") or {}).values() if i["at"] >= floor]

    def run_once(self):
        now = self.clock()
        items = fetch_announcements(self.client, now)
        if items is None:
            return {"ok": False, "error": "canvas"}
        state = self._load_raw()
        normalized = _normalize_state_events(state)
        first_run = not state.get("initialized")
        if first_run:  # notices older than this were in the digest (or the backlog): no push of their own
            state["since"] = (_kst(now) - timedelta(days=1)).isoformat(timespec="seconds")
        since = state.get("since") or ""
        seen = state.setdefault("seen", {})
        pushes, pending, changed = [], [], normalized
        old_tasks = json.dumps(state.get("tasks"), sort_keys=True, ensure_ascii=False)
        task_pushes, tasks_first, tasks_ok = self._sync_tasks(state, now)
        changed = changed or (old_tasks != json.dumps(state.get("tasks"), sort_keys=True, ensure_ascii=False))
        all_tasks = list((state.get("tasks") or {}).values())
        shown_tasks = visible_tasks(all_tasks, now)
        stream_new, stream_first = self._sync_stream(state, now, all_tasks)
        shown_stream = self._shown_stream(state, now)
        for item in sorted(items, key=lambda x: x.get("posted") or ""):
            kind, ref = classify(item, state)
            if kind == "same":
                seen[item["id"]].update(url=item["url"], course=item["course"], posted=item["posted"])
                continue
            if kind == "duplicate":
                primary = seen[ref]
                if item["course"] not in primary.setdefault("also", []) and item["course"] != primary["course"]:
                    primary["also"].append(item["course"])
                seen[item["id"]] = dict(item, hash=fingerprint(item["title"], item["text"]), dup_of=ref)
                changed = True
                continue
            old = seen.get(item["id"]) if kind == "edited" else None
            vi = translate(self.ai, item, now, old_text=old.get("text") if old else None)
            if vi is None:
                pending.append(dict(item, vi=None))
                continue
            entry = dict(item, hash=fingerprint(item["title"], item["text"]), vi=vi)
            if old:
                entry["edited"] = True
                entry["also"] = old.get("also", [])
                enrich_edit_change_vi(old, entry)
                old_ev_n = len(((old.get("vi") or {}).get("events") or []))
                new_ev_n = len(vi.get("events") or [])
                if old_ev_n > new_ev_n:
                    prune_list = state.setdefault("cal_prune_uids", [])
                    for idx in range(new_ev_n, old_ev_n):
                        uid = f"ann-{item['id']}-{idx}"
                        if uid not in prune_list:
                            prune_list.append(uid)
            elif not vi["events"]:
                key = recurring_key(item["title"])
                n = sum(1 for e in seen.values() if e.get("course") == item["course"] and not e.get("dup_of")
                        and recurring_key(e.get("title")) == key)
                if key and n:
                    entry["repeat"] = n + 1
            seen[item["id"]] = entry
            changed = True
            fresh = kind == "edited" or (item.get("posted") or "") >= since
            if fresh and not first_run:  # "Mới nhận" counts from now; anything else counts from its posting time
                entry["received"] = _kst(now).isoformat(timespec="seconds")
            if not first_run and fresh and not entry.get("repeat"):
                pushes.append((entry, kind))
        if _normalize_state_events(state):
            changed = True
        cutoff = (_kst(now) - timedelta(days=KEEP_DAYS)).isoformat()
        for key in [k for k, e in seen.items()
                    if (e.get("posted") or cutoff) < cutoff and not _has_upcoming_event(e, now)]:
            del seen[key]
        window = (_kst(now) - timedelta(days=WINDOW_DAYS)).isoformat()
        shown = [e for e in seen.values() if not e.get("dup_of") and (e.get("posted") or window) >= window] + pending
        cal_entries = [e for e in seen.values()
                       if not e.get("dup_of") and e.get("vi")
                       and ((e.get("posted") or window) >= window or _has_upcoming_event(e, now))]
        extra_notices = list(self.extra_notices_fn()) if self.extra_notices_fn else []
        if self.note_path is not None:
            stamp = datetime.fromisoformat(state["updated"]) if state.get("updated") else now
            note = render_note(shown, now, updated=stamp, tasks=shown_tasks, stream=shown_stream,
                               section_order=self.section_order, template_text=self.template_text,
                               doc_title=self.doc_title, extra_notices=extra_notices, tz=self.tz)
            try:
                current = self.note_path.read_text(encoding="utf-8")
            except OSError:
                current = None
            if not state.get("updated") or _strip_updated_stamp(note) != _strip_updated_stamp(current):
                state["updated"] = _kst(now).isoformat(timespec="seconds")
                note = render_note(shown, now, updated=now, tasks=shown_tasks, stream=shown_stream,
                                   section_order=self.section_order, template_text=self.template_text,
                                   doc_title=self.doc_title, extra_notices=extra_notices, tz=self.tz)
                self.note_path.parent.mkdir(parents=True, exist_ok=True)
                self.note_path.write_text(note, encoding="utf-8")
        elif changed or not state.get("updated"):
            state["updated"] = _kst(now).isoformat(timespec="seconds")
        cal = None
        pending_prunes = [str(u) for u in (state.get("cal_prune_uids") or []) if u]
        if self.doc_sync:
            from .canvas_doc import build_doc_payload
            events = calendar_events(cal_entries, all_tasks, now)
            cal_sig = hashlib.sha1(
                ("".join(e["sig"] for e in events) + "|" + ",".join(sorted(pending_prunes))).encode()
            ).hexdigest()[:16]
            doc = build_doc_payload(shown, now, updated=now, tasks=shown_tasks, stream=shown_stream,
                                    section_order=self.section_order, doc_title=self.doc_title,
                                    extra_notices=extra_notices, tz=self.tz)
            doc_sig = doc["sig"]
            ev_arg = events if cal_sig != state.get("cal_sig") else None
            doc_arg = doc if (doc_sig != state.get("doc_sig") or not state.get("doc_url")) else None
            if ev_arg is not None or doc_arg is not None:
                try:
                    if ev_arg is not None and pending_prunes and getattr(self.doc_sync, "_accepts_prune_uids", False):
                        cal = self.doc_sync(events=ev_arg, doc=doc_arg, prune_uids=pending_prunes)
                    else:
                        cal = self.doc_sync(events=ev_arg, doc=doc_arg)
                except Exception as err:
                    cal = {"ok": False, "error": scrub_secrets(type(err).__name__)}
                if isinstance(cal, dict) and cal.get("ok"):
                    if ev_arg is not None:
                        state["cal_sig"] = cal_sig
                        state.pop("cal_prune_uids", None)
                        pending_prunes = []
                    if doc_arg is not None:
                        state["doc_sig"] = doc_sig
                    if isinstance(cal.get("doc_url"), str) and cal["doc_url"].startswith("https://"):
                        state["doc_url"] = cal["doc_url"]
        topic = state.get("topic") or ""
        note_url = None if self.include_note else (state.get("doc_url") or None)
        sent, retried, pending_deliveries = 0, 0, 0
        if self.push and self.instant_push:
            attempted = set()
            day = _kst(now).date().isoformat()
            done = [e for e in shown if e.get("vi")]
            if first_run and done:
                k = f"digest:{day}"
                attempted.add(k)
                sent += bool(self._deliver(state, k, "digest", day,
                                           digest_payload(done, now, topic, tasks=all_tasks,
                                                          include_note=self.include_note, note_url=note_url,
                                                          note_label=self.note_label), now))
            elif tasks_first and open_tasks(all_tasks, now):  # deadlines added to a feed that already ran
                k = f"task_digest:{day}"
                attempted.add(k)
                sent += bool(self._deliver(state, k, "task_digest", day,
                                           task_digest_payload(all_tasks, now, topic,
                                                               include_note=self.include_note, note_url=note_url,
                                                               note_label=self.note_label), now))
            # Urgent (important notice) goes alone; every other new item of the pass is batched.
            urgent = [(e, k) for e, k in pushes if k != "edited" and (e.get("vi") or {}).get("important")]
            calm = [(e, k) for e, k in pushes if (e, k) not in urgent]
            calm_stream = list(stream_new)

            def send_notice(entry, kind):
                k = f"ann:{entry['id']}:{entry['hash']}"
                attempted.add(k)
                return bool(self._deliver(state, k, f"notice_{kind}", str(entry["id"]),
                                          push_payload(entry, kind, topic, now,
                                                       include_note=self.include_note, note_url=note_url,
                                                       note_label=self.note_label,
                                                       student_identity=self.student_identity),
                                          now, supersede_ref=True))

            for entry, kind in urgent:
                sent += send_notice(entry, kind)
            if not first_run:
                for task, kind, old_due in task_pushes:
                    k = f"task:{task['uid']}:{kind}:{task['due']}"
                    attempted.add(k)
                    sent += bool(self._deliver(state, k, f"task_{kind}", str(task["uid"]),
                                               task_push_payload(task, kind, topic, old_due, now,
                                                                 include_note=self.include_note, note_url=note_url,
                                                                 note_label=self.note_label),
                                               now, supersede_ref=True))
            from .canvas_stream import batch_payload, stream_digest_payload, stream_push_payload
            if stream_first and not first_run and shown_stream:  # one message, not one push per old item
                k = f"stream_digest:{day}"
                attempted.add(k)
                sent += bool(self._deliver(state, k, "stream_digest", day,
                                           stream_digest_payload(shown_stream, now, topic,
                                                                 include_note=self.include_note, note_url=note_url,
                                                                 note_label=self.note_label), now))
            if len(calm) + len(calm_stream) >= 2:
                ids = sorted([f"ann:{e['id']}:{e['hash']}" for e, _ in calm] + [i["sid"] for i in calm_stream])
                ref = hashlib.sha1("|".join(ids).encode()).hexdigest()[:12]
                k = f"batch:{ref}"
                attempted.add(k)
                sent += bool(self._deliver(state, k, "stream_batch", ref,
                                           batch_payload(calm, calm_stream, now, topic,
                                                         include_note=self.include_note, note_url=note_url,
                                                         note_label=self.note_label), now))
            else:
                for entry, kind in calm:
                    sent += send_notice(entry, kind)
                for item in calm_stream:
                    k = f"stream:{item['sid']}"
                    attempted.add(k)
                    sent += bool(self._deliver(state, k, f"stream_{item['type']}", item["sid"],
                                               stream_push_payload(item, topic, include_note=self.include_note,
                                                                   note_url=note_url, note_label=self.note_label),
                                               now))
            retried, pending_deliveries = self._retry_deliveries(state, now, topic, skip_keys=attempted)
            sent += retried
        if self.calendar:
            events = calendar_events(cal_entries, all_tasks, now)
            sig = hashlib.sha1(
                ("".join(e["sig"] for e in events) + "|" + ",".join(sorted(pending_prunes))).encode()
            ).hexdigest()[:16]
            if sig != state.get("cal_sig"):
                try:
                    if pending_prunes and getattr(self.calendar, "_accepts_prune_uids", False):
                        cal = self.calendar(events, prune_uids=pending_prunes)
                    else:
                        cal = self.calendar(events)
                except Exception as err:
                    cal = {"ok": False, "error": scrub_secrets(type(err).__name__)}
                if isinstance(cal, dict) and cal.get("ok"):
                    state["cal_sig"] = sig
                    state.pop("cal_prune_uids", None)
        # Nothing translated yet (Gemini down): stay in first-run mode so the backlog becomes one digest later.
        state["initialized"] = state.get("initialized") or not pending or any(e.get("vi") for e in shown)
        self._prune_deliveries(state, now)
        self._save(state)
        return {"ok": tasks_ok, "notices": len(shown), "tasks": len(shown_tasks), "pending": len(pending),
                "pushed": sent, "retried": retried, "pending_deliveries": pending_deliveries,
                "deliveries_retried": bool(self.push), "calendar": cal}

    def tick(self):
        """run_once that never raises, then track Canvas health in the state file (survives restarts)."""
        now = self.clock()
        try:
            result = self.run_once()
        except Exception as err:  # keep the server alive; the next pass retries
            print(f"Canvas feed lỗi: {type(err).__name__}", file=sys.stderr, flush=True)
            result = {"ok": False, "error": type(err).__name__}
        state = self._load()
        if not result.get("ok") and self.push and not result.get("deliveries_retried"):
            self._retry_deliveries(state, now, state.get("topic") or "")
        health, alert = health_step(state.get("health"), bool(result.get("ok")), now)
        if alert == "down" and not health.get("fresh_at") and state.get("updated"):
            health["fresh_at"] = state["updated"]  # state from before health tracking existed
        if alert and self.push:
            now_iso = _kst(now).isoformat(timespec="seconds")
            sent = bool(self._deliver(state, f"health:{alert}:{now_iso}", f"health_{alert}", alert,
                                      health_payload(alert, health, now, state.get("topic") or ""),
                                      now, queue_retry=False))
            if alert == "down":
                health["alerted"] = sent  # phone never got it: try again on the next failure
            elif not sent:
                health["alerted"] = True  # keep the "back" message pending
        state["health"] = health
        self._prune_deliveries(state, now)
        self._save(state)
        return result

    def _done_slots(self, state):
        slots = list(state.get("brief_slots") or [])
        if state.get("morning"):
            slots.append(state["morning"])
        return slots

    def step(self):
        """One wake-up of the loop: regular pass every `interval`, plus scheduled briefings."""
        for extra in self.extras:
            try:
                extra.step()
            except Exception as err:
                print(f"{type(extra).__name__} lỗi: {type(err).__name__}", file=sys.stderr, flush=True)
        now = self.clock()
        phase, slot_key = brief_slot_due(now, self.brief_times, self._done_slots(self._load()),
                                         window_minutes=self.brief_window_minutes, tz=self.tz)
        if (phase and self._fresh_day != slot_key) or self._next_run is None or now >= self._next_run:
            self.tick()
            self._next_run = now + timedelta(seconds=self.interval)
            if phase:
                self._fresh_day = slot_key
            now = self.clock()
            phase, slot_key = brief_slot_due(now, self.brief_times, self._done_slots(self._load()),
                                             window_minutes=self.brief_window_minutes, tz=self.tz)
        if phase == "send":
            self.send_morning(now, slot_key=slot_key)

    def send_morning(self, now, *, slot_key=None, extra_notices=None):
        state = self._load()
        health = state.get("health") or {}
        entries = [e for e in (state.get("seen") or {}).values() if e.get("vi") and not e.get("dup_of")]
        note_url = None if self.include_note else (state.get("doc_url") or None)
        if extra_notices is None and self.extra_notices_fn:
            extra_notices = list(self.extra_notices_fn())
        payload = morning_payload(list((state.get("tasks") or {}).values()), entries, now, state.get("topic") or "",
                                  stale_since=(health.get("fresh_at") or state.get("updated"))
                                  if health.get("fails") else None,
                                  include_note=self.include_note, note_url=note_url, note_label=self.note_label,
                                  extra_notices=extra_notices or (), brief_title=self.brief_title,
                                  send_empty=self.send_empty_brief, tz=self.tz)
        day = now.astimezone(self.tz).date().isoformat()
        key_id = slot_key or day
        if payload and self.push:
            ok = self._deliver(state, f"morning:{key_id}", "morning", key_id, payload, now, queue_retry=False)
            if not ok:
                rec = (state.get("deliveries") or {}).get(f"morning:{key_id}") or {}
                if rec.get("status") == "failed_permanent":
                    slots = list(state.get("brief_slots") or [])
                    if key_id not in slots:
                        slots.append(key_id)
                    state["brief_slots"] = slots[-30:]
                    state["morning"] = day
                self._prune_deliveries(state, now)
                self._save(state)
                return False
        slots = list(state.get("brief_slots") or [])
        if key_id not in slots:
            slots.append(key_id)
        state["brief_slots"] = slots[-30:]
        state["morning"] = day
        self._prune_deliveries(state, now)
        self._save(state)
        return bool(payload)

    def start(self, delay=90):
        def loop():
            if self._stop.wait(delay):
                return
            while not self._stop.is_set():
                try:
                    self.step()
                except Exception as err:
                    print(f"Canvas feed lỗi: {type(err).__name__}", file=sys.stderr, flush=True)
                self._stop.wait(STEP_SECONDS)

        threading.Thread(target=loop, daemon=True).start()

    def stop(self):
        self._stop.set()


def _post_json(url, payload, timeout=20):
    req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "campus-brief/0.1"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read()


def ntfy_sender(topic, *, ntfy_url=NTFY_URL, clock=lambda: datetime.now(KST)):
    def send(payload):
        body = dict(payload, topic=topic)
        try:
            status, raw = _post_json(ntfy_url or NTFY_URL, body)
            msg_id = None
            try:
                data = json.loads((raw or b"").decode("utf-8", "replace"))
                if isinstance(data, dict) and data.get("id"):
                    msg_id = str(data["id"]).strip()[:80]
            except ValueError:
                pass
            ok = status == 200
            return PushReceipt(
                ok=ok,
                http_status=status,
                message_id=msg_id if ok else None,
                accepted_at=_kst(clock()).isoformat(timespec="seconds") if ok else None,
                error=None if ok else scrub_secrets(f"HTTP {status}", (topic,)),
                retryable=(not ok) and (status in RETRYABLE_HTTP_STATUS),
                iphone_display="unconfirmed",
            )
        except urllib.error.HTTPError as err:
            try:
                detail = err.read(512).decode("utf-8", "replace")
            except Exception:
                detail = ""
            msg = f"HTTP {err.code}: {detail}" if detail else f"HTTP {err.code}"
            return PushReceipt(
                ok=False,
                http_status=err.code,
                message_id=None,
                accepted_at=None,
                error=scrub_secrets(msg, (topic,)),
                retryable=err.code in RETRYABLE_HTTP_STATUS,
                iphone_display="unconfirmed",
            )
        except (OSError, urllib.error.URLError) as err:
            return PushReceipt(
                ok=False,
                http_status=None,
                message_id=None,
                accepted_at=None,
                error=scrub_secrets(f"{type(err).__name__}: {err}", (topic,)),
                retryable=True,
                iphone_display="unconfirmed",
            )
    return send


def migrate_exam_reminders(entries, now, url, key, *, apply=False):
    """One-off update, independent of cal_sig. Never send a partial full-sync batch."""
    events = calendar_events([e for e in entries if not e.get("dup_of")], [], now)
    exams = [{"uid": e["uid"], "start": e["start"], "exam": True} for e in events
             if e.get("exam") and datetime.fromisoformat(e["start"]) > now]

    def request(items, write=False):
        _, raw = _post_json(url, {"key": key, "examReminders": items, "apply": write}, timeout=60)
        result = json.loads(raw)
        if not result.get("ok") or not isinstance(result.get("changes"), list):
            raise RuntimeError("Apps Script chưa hỗ trợ xem trước hoặc từ chối yêu cầu")
        return result

    preview = request(exams)
    if not apply or not preview["changes"]:
        return preview
    if preview["skipped"]:
        raise RuntimeError("Có lịch không khớp, chưa ghi thay đổi")
    changed = {c["uid"] for c in preview["changes"]}
    result = request([e for e in exams if e["uid"] in changed], write=True)
    check = request(exams)
    if check["changes"] or check["skipped"] or result["updated"] != len(changed):
        raise RuntimeError("Chưa xác nhận được toàn bộ lời nhắc sau khi ghi")
    return result


def gcal_sender(url, key):
    def send(events, prune_uids=None):
        body = {"key": key, "events": events}
        if prune_uids:
            body["prune_uids"] = list(prune_uids)
        try:
            _, raw = _post_json(url, body, timeout=60)  # 302 → GET of the result
            data = json.loads(raw.decode("utf-8", "replace"))
            return data if isinstance(data, dict) else {"ok": False}
        except (OSError, ValueError, urllib.error.URLError):
            return {"ok": False}
    send._accepts_prune_uids = True
    return send


def google_sync_sender(url, key):
    """Send calendar events and/or Google Doc payload to the user's Apps Script web app."""
    def send(events=None, doc=None, prune_uids=None):
        body = {"key": key}
        if events is not None:
            body["events"] = events
        if doc is not None:
            body["doc"] = doc
        if prune_uids:
            body["prune_uids"] = list(prune_uids)
        try:
            _, raw = _post_json(url, body, timeout=60)
            data = json.loads(raw.decode("utf-8", "replace"))
            return data if isinstance(data, dict) else {"ok": False}
        except (OSError, ValueError, urllib.error.URLError):
            return {"ok": False}
    send._accepts_prune_uids = True
    return send


def gcal_config(path=GCAL_ENV):
    cfg = load_env_file(path, ("GCAL_SCRIPT_URL", "GCAL_KEY"))
    url = cfg.get("GCAL_SCRIPT_URL") or ""
    if not url.startswith("https://script.google.com/"):
        return None, None
    key = cfg.get("GCAL_KEY") or ""
    if len(key) < 24:  # first use: generate a key; the script keeps the first key it receives
        key = _secrets.token_urlsafe(32)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"GCAL_KEY={key}\n")
        os.chmod(path, 0o600)
    return url, key
