"""Canvas activity stream for Campus Brief (read-only): grades, undated work, materials, files, discussions, messages.

Everything here is pure data work shared by the
Markdown note (`canvas_feed.render_note`), Google Doc (`canvas_doc`) and the ntfy payloads.

What the stream carries and what is skipped, so no item is announced twice:
- `Announcement`: skipped, `canvas_feed.fetch_announcements` already has it (new, edited, translated).
- `Message` "Assignment Created" with a due date: skipped, the planner task covers it; without a due date it is
  an undated assignment. "Due Date Changed" is always the planner's job.
- `DiscussionTopic` with a due date (a planner `disc-` task): skipped.
- `Submission` graded: a grade; when the assignment has no due date it also marks that undated work as done.
- `Conversation` "'…'가 등록되었습니다": a material, or a file when the name ends with a file extension;
  any other conversation is a message from the lecturer (own messages are skipped).
"""
from datetime import datetime, timedelta
import re

from .canvas import _parse_iso_local
from .canvas_feed import (
    FRESH_HOURS,
    FRESH_URL,
    HANGUL_RE,
    KST,
    NOTE_URL,
    WINDOW_DAYS,
    _buttons,
    _cut,
    _kst,
    _received,
    course_label,
    html_to_text,
    safe_course,
)

STREAM_PATH = "/api/v1/users/self/activity_stream"
STREAM_PER_PAGE = 50
STREAM_PAGES = 3  # 150 newest items; Campus Brief only needs the last WINDOW_DAYS
GRADE_DAYS = 14
UNDATED_DONE_DAYS = 14
KEEP_STREAM_DAYS = 60
FILE_RE = re.compile(r"\.(pdf|docx?|pptx?|xlsx?|hwp|hwpx|txt|zip|7z|rar|c|h|cpp|py|java|ipynb|png|jpe?g|mp4|mp3|csv)$",
                     re.I)
REGISTERED_RE = re.compile(r"'(.+)'\s*(?:이/가|가|이|을|를)?\s*등록되었습니다")
MODULE_LINK_RE = re.compile(r"https?://\S+/modules/items/\d+\S*")
ASSIGNMENT_URL_RE = re.compile(r"/(assignments|quizzes|discussion_topics)/(\d+)")
UID_PREFIX = {"assignments": "asg", "quizzes": "quiz", "discussion_topics": "disc"}
CREATED_PREFIX = re.compile(r"^Assignment Created\s*-\s*")
TRAILING_COURSE_RE = re.compile(r",\s*[^,]+분반\s*$")

# kind -> (label text, tone). Tone is the suffix of `.bell-nhan-<tone>` in obsidian/canvas-bell.css.
LABELS = {
    "grade": ("Điểm", "diem"),
    "notice": ("Thông báo", "tb"),
    "notice_gap": ("Thông báo", "gap"),
    "edited": ("Đã sửa", "sua"),
    "task_new": ("Bài mới", "bai"),
    "task_moved": ("Đổi hạn", "bai"),
    "undated": ("Bài mới", "bai"),
    "material": ("Tài liệu", "tl"),
    "file": ("File", "tl"),
    "discussion": ("Thảo luận", "tt"),
    "message": ("Tin nhắn", "tn"),
}
SUMMARY_ORDER = ("điểm", "thông báo", "đã sửa", "bài mới", "đổi hạn", "tài liệu", "file", "thảo luận", "tin nhắn")

# type -> (emoji, title tail, ntfy priority, first button). Mockup table, column Bản 1.
# Priority 2 is passive on iPhone (no banner), so no Canvas push uses it: 3 normal, 4 urgent.
STREAM_PUSH = {
    "grade": ("🎯", "điểm mới", 3, "Xem điểm"),
    "undated": ("📌", "bài mới, không hạn", 3, "Mở bài"),
    "material": ("📚", "tài liệu mới", 3, "Mở tài liệu"),
    "file": ("📎", "file mới", 3, "Mở file"),
    "discussion": ("💬", "thảo luận mới", 3, "Mở thảo luận"),
    "message": ("✉️", "tin nhắn mới", 3, "Mở tin nhắn"),
}
STAND_IN_VI = "Xem nguyên văn trong ghi chú."
DETAIL_MAX = 1500  # the original text kept for the summary and the folded block
# Several new items in one pass: one total message. Order = importance, newest first inside a kind.
BATCH_ORDER = ("message", "notice", "grade", "undated", "discussion", "edited", "material", "file")
BATCH_EMOJI = {"message": "✉️", "notice": "📄", "grade": "🎯", "undated": "📌", "discussion": "💬",
               "edited": "✏️", "material": "📚", "file": "📎"}
BATCH_LINES = 5
BATCH_LINE_CHARS = 110


def label_span(kind):
    text, tone = LABELS[kind]
    return f'<span class="bell-nhan bell-nhan-{tone}">{text}</span>'


def stream_name(item):
    return item.get("title_vi") or item["title"]


def ntfy_name(item):
    """The name for a push: never Korean (a title Gemini could not translate says to read the note)."""
    name = stream_name(item)
    return STAND_IN_VI if HANGUL_RE.search(name) else name


ntfy_course = safe_course


def summary_line(item):
    """One Vietnamese sentence for a message or discussion; the stand-in while it could not be translated."""
    return item.get("summary_vi") or STAND_IN_VI


def fetch_stream(client):
    """Newest activity first, a few pages. None when the first page fails; later pages that fail are dropped."""
    out = []
    for page in range(1, STREAM_PAGES + 1):
        data = client._fetch(f"{STREAM_PATH}?per_page={STREAM_PER_PAGE}&page={page}")
        if not isinstance(data, list):
            return None if page == 1 else out
        out += [x for x in data if isinstance(x, dict)]
        if len(data) < STREAM_PER_PAGE:
            break
    return out


def _num(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return str(int(number)) if number == int(number) else f"{number:g}"


def grade_text(raw):
    """"10/10", "4/5", "hoàn thành"; a grade Canvas gives as a letter or percent stays as it is."""
    grade = str(raw.get("grade") if raw.get("grade") is not None else "").strip()
    asg = raw.get("assignment") if isinstance(raw.get("assignment"), dict) else {}
    if grade.lower() in ("complete", "pass"):
        return "hoàn thành"
    if grade.lower() in ("incomplete", "fail"):
        return "chưa đạt"
    score, possible = _num(raw.get("score")), _num(asg.get("points_possible"))
    if asg.get("grading_type") == "points" and score is not None and possible not in (None, "0"):
        return f"{score}/{possible}"
    return grade


def _kst_iso(value):
    dt = _parse_iso_local(value)
    return _kst(dt).isoformat(timespec="seconds") if dt else ""


def _course_name(raw, names):
    cid = str(raw.get("course_id") or "")
    if cid.isdigit() and int(cid) in names:
        return names[int(cid)]
    course = raw.get("course") if isinstance(raw.get("course"), dict) else {}
    return str(course.get("name") or "")


def _plain(text, limit=240):
    return " ".join(str(text or "").split())[:limit]


def _classify_message(raw, base):
    """A system message: only "Assignment Created" without a planner task is news (undated work)."""
    title = str(raw.get("title") or "")
    if not CREATED_PREFIX.match(title):
        return None
    m = ASSIGNMENT_URL_RE.search(str(raw.get("url") or raw.get("html_url") or ""))
    if not m:
        return None
    name = CREATED_PREFIX.sub("", title)
    course = str(base.get("course") or "")
    if course and name.endswith(", " + course):
        name = name[: -len(course) - 2]
    else:  # the message names the course in its own short form: "..., 창의와소통 48분반"
        name = TRAILING_COURSE_RE.sub("", name)
    return dict(base, sid=f"undated:{m.group(2)}", type="undated", title=_plain(name, 160), aid=m.group(2),
                status="todo", uid=f"{UID_PREFIX[m.group(1)]}-{m.group(2)}")


def _classify_conversation(raw, base, self_id):
    msgs = raw.get("latest_messages") if isinstance(raw.get("latest_messages"), list) else []
    first = msgs[0] if msgs and isinstance(msgs[0], dict) else {}
    title = str(raw.get("title") or "")
    m = REGISTERED_RE.search(title)
    if m:
        name = _plain(m.group(1), 160)
        link = MODULE_LINK_RE.search(str(first.get("message") or ""))
        url = link.group(0).replace("http://", "https://", 1) if link else base["url"]
        return dict(base, sid=f"conv:{raw.get('id')}", type="file" if FILE_RE.search(name) else "material",
                    title=name, url=url)
    if self_id and str(first.get("author_id")) == str(self_id):
        return None
    return dict(base, sid=f"conv:{raw.get('id')}", type="message", title=_plain(title, 160),
                detail=_plain(first.get("message"), DETAIL_MAX))


def classify_stream(raw_items, *, names, task_uids, now, self_id=None):
    """Raw activity stream → items (see module doc). `names` maps course id → name, `task_uids` the planner tasks."""
    self_id = self_id or next((r.get("user_id") for r in raw_items
                               if r.get("type") == "Submission" and r.get("user_id")), None)
    floor = _kst(now) - timedelta(days=WINDOW_DAYS)
    out = []
    for raw in raw_items:
        kind = raw.get("type")
        stamp = (raw.get("graded_at") or raw.get("posted_at") or raw.get("created_at")) if kind == "Submission" \
            else raw.get("created_at")
        when = _kst_iso(stamp)
        if not when or datetime.fromisoformat(when) < floor or not raw.get("id"):
            continue
        base = {"course": _course_name(raw, names), "url": str(raw.get("html_url") or raw.get("url") or ""),
                "at": when, "detail": ""}
        if kind == "Submission":
            if raw.get("workflow_state") != "graded" or raw.get("excused") or raw.get("grade") in (None, ""):
                continue
            asg = raw.get("assignment") if isinstance(raw.get("assignment"), dict) else {}
            aid = str(raw.get("assignment_id") or asg.get("id") or "")
            title = _plain(raw.get("title") or asg.get("name"), 160)
            out.append(dict(base, sid=f"grade:{raw['id']}", type="grade", title=title, aid=aid,
                            grade_text=grade_text(raw)))
            if aid and not asg.get("due_at"):
                out.append(dict(base, sid=f"undated:{aid}", type="undated", title=title, aid=aid, status="done",
                                done_at=when))
        elif kind == "Message":
            item = _classify_message(raw, base)
            if item and item.pop("uid") not in task_uids:
                out.append(item)
        elif kind == "Conversation":
            item = _classify_conversation(raw, base, self_id)
            if item:
                out.append(item)
        elif kind == "DiscussionTopic":
            if f"disc-{raw.get('discussion_topic_id')}" not in task_uids:
                out.append(dict(base, sid=f"disc:{raw['id']}", type="discussion", title=_plain(raw.get("title"), 160),
                                detail=_plain(html_to_text(raw.get("message") or ""), DETAIL_MAX)))
    return out


def merge_stream(stream, items, now, *, first):
    """Add what is new to `stream` (sid → item). Returns (stream, new items). On the first pass items keep their own
    time and nothing is "new"; later a new item is received now. Undated work later graded becomes done."""
    out = {k: dict(v) for k, v in (stream or {}).items()}
    now_iso = _kst(now).isoformat(timespec="seconds")
    added = []
    for item in items:
        old = out.get(item["sid"])
        if old:
            if item["type"] == "undated" and item.get("status") == "done" and old.get("status") != "done":
                old.update(status="done", done_at=item.get("done_at") or item["at"])
            if item["type"] == "grade" and item.get("grade_text") != old.get("grade_text"):
                old["grade_text"] = item["grade_text"]
            continue
        out[item["sid"]] = dict(item, received=item["at"] if first else now_iso)
        added.append(item["sid"])
    new = [out[sid] for sid in added if not (out[sid]["type"] == "undated" and out[sid].get("status") == "done")]
    return out, ([] if first else new)


def prune_stream(stream, now):
    cutoff = (_kst(now) - timedelta(days=KEEP_STREAM_DAYS)).isoformat()
    return {k: v for k, v in stream.items() if (v.get("at") or cutoff) >= cutoff}


def _when(item):
    return _kst(datetime.fromisoformat(item["at"]))


def undated_rows(stream, now):
    """Undated work for the "Cần làm" table: open ones for WINDOW_DAYS (newest first), then done ones for
    UNDATED_DONE_DAYS (newest first)."""
    now = _kst(now)
    todo, done = [], []
    for item in stream:
        if item["type"] != "undated":
            continue
        if item.get("status") == "done":
            when = datetime.fromisoformat(item.get("done_at") or item["at"])
            if now - when < timedelta(days=UNDATED_DONE_DAYS):
                done.append(item)
        elif now - _when(item) < timedelta(days=WINDOW_DAYS):
            todo.append(item)
    return sorted(todo, key=lambda i: i["at"], reverse=True) + sorted(
        done, key=lambda i: i.get("done_at") or i["at"], reverse=True)


def undated_when(item):
    if item.get("status") == "done":
        done = _kst(datetime.fromisoformat(item.get("done_at") or item["at"]))
        return f"không hạn, chấm {done:%d/%m}"
    return f"giao {_when(item):%d/%m}"


def group_grades(items):
    """Same course, same day → one row. Newest group first."""
    groups = {}
    for it in sorted(items, key=lambda i: i["at"]):
        groups.setdefault((it["course"], _when(it).date()), []).append(it)
    out = [{"course": c, "day": d, "items": g} for (c, d), g in groups.items()]
    return sorted(out, key=lambda g: g["items"][-1]["at"], reverse=True)


def grade_group_text(group):
    """(left cell, title, "chấm 16:01 đến 16:06 ngày 11/12") for one row."""
    items = group["items"]
    texts = {i["grade_text"] for i in items}
    times = sorted(_when(i) for i in items)
    first, last = f"{times[0]:%H:%M}", f"{times[-1]:%H:%M}"
    when = f"chấm {first if first == last else f'{first} đến {last}'} ngày {times[-1]:%d/%m}"
    if len(items) == 1:
        return items[0]["grade_text"], stream_name(items[0]), when
    names = ", ".join(stream_name(i) for i in items[:4]) + ("…" if len(items) > 4 else "")
    left = next(iter(texts)) if len(texts) == 1 else f"{len(items)} bài"
    same = f", mỗi bài {left}" if len(texts) == 1 else ""
    return left, f"{len(items)} bài: {names}{same}", when


def recent_grades(stream, now):
    floor = _kst(now) - timedelta(days=GRADE_DAYS)
    return [i for i in stream if i["type"] == "grade" and _when(i) >= floor]


def _notice_kind(entry):
    return "edited" if entry.get("edited") else "notice_gap" if (entry.get("vi") or {}).get("important") else "notice"


def fresh_timeline(entries, tasks, stream, now, *, is_fresh):
    """Everything received in the last 48 hours, newest first. Each row: when, kind (key of LABELS), src
    ("notice", "task", "stream", "grades"), obj, n (raw items). Grades of one course and day are one row."""
    rows = []
    for e in entries:
        when = _received(e)
        if is_fresh(when, now):
            rows.append({"when": when, "kind": _notice_kind(e), "src": "notice", "obj": e, "n": 1})
    for t in tasks:
        when = _received(t) if t.get("news") else None
        if is_fresh(when, now):
            moved = t.get("news") == "due_changed" and t.get("old_due")
            rows.append({"when": when, "kind": "task_moved" if moved else "task_new", "src": "task", "obj": t, "n": 1})
    fresh = [i for i in stream if is_fresh(_received(i), now)
             and not (i["type"] == "undated" and i.get("status") == "done")]
    for item in (i for i in fresh if i["type"] != "grade"):
        rows.append({"when": _received(item), "kind": item["type"], "src": "stream", "obj": item, "n": 1})
    for group in group_grades([i for i in fresh if i["type"] == "grade"]):
        rows.append({"when": max(_received(i) for i in group["items"]), "kind": "grade", "src": "grades",
                     "obj": group, "n": len(group["items"])})
    return sorted(rows, key=lambda r: r["when"], reverse=True)


def fresh_summary(rows):
    """"48 giờ, 8 tin: 5 điểm, 2 thông báo, 1 đã sửa; mới nhất trên cùng"."""
    counts = {}
    for r in rows:
        name = LABELS[r["kind"]][0].lower()
        counts[name] = counts.get(name, 0) + r["n"]
    parts = [f"{counts[n]} {n}" for n in SUMMARY_ORDER if n in counts]
    return f"{FRESH_HOURS} giờ, {sum(counts.values())} tin: " + ", ".join(parts) + "; mới nhất trên cùng"


def week_label(day):
    monday = day - timedelta(days=day.weekday())
    return f"Tuần {monday:%d/%m} - {monday + timedelta(days=6):%d/%m}"


def older_by_course(entries, stream, now, *, is_fresh):
    """Everything older than 48 hours, by course (newest course first), inside it by week (newest first).
    Each course: {"course", "count", "weeks": [{"week", "rows": [{"when", "src", "obj", "kind"}]}]}."""
    courses = {}
    for e in entries:
        when = _received(e)
        if not is_fresh(when, now):
            courses.setdefault(course_label(e["course"]), []).append(
                {"when": when, "src": "notice", "obj": e, "kind": _notice_kind(e)})
    for item in stream:
        if item["type"] == "undated":  # open or done, it lives in "Cần làm"
            continue
        when = _received(item)
        if not is_fresh(when, now):
            courses.setdefault(course_label(item["course"]), []).append(
                {"when": when, "src": "stream", "obj": item, "kind": item["type"]})
    out = []
    for name, rows in courses.items():
        rows.sort(key=lambda r: r["when"].isoformat() if r["when"] else "", reverse=True)
        weeks = []
        for r in rows:
            label = week_label(r["when"].date()) if r["when"] else "Không rõ ngày nhận"
            if not weeks or weeks[-1]["week"] != label:
                weeks.append({"week": label, "rows": []})
            weeks[-1]["rows"].append(r)
        out.append({"course": name, "count": len(rows), "weeks": weeks})
    return sorted(out, key=lambda c: c["weeks"][0]["rows"][0]["when"].isoformat()
                  if c["weeks"][0]["rows"][0]["when"] else "", reverse=True)


def stream_push_payload(item, topic, *, include_note=True, note_url=None, note_label="Mở ghi chú"):
    """One ntfy per item (mockup Bản 1). The first button is named after the kind of item."""
    emoji, tail, priority, button = STREAM_PUSH[item["type"]]
    title = f"{emoji} {ntfy_course(item['course'])}: {tail}"
    name = ntfy_name(item)
    if item["type"] == "grade":
        message = f"{name}: {item['grade_text']}"
    elif item["type"] in ("message", "discussion") and item.get("detail"):
        message = summary_line(item) if name == STAND_IN_VI else f"{name}\n{summary_line(item)}"
    else:
        message = name
    actions = _buttons(item.get("url"), FRESH_URL if include_note else note_url, note_label=note_label,
                       first_label=button)
    payload = {"topic": topic, "title": _cut(title, 200), "message": _cut(message), "priority": priority}
    if actions:
        payload["actions"] = actions
    return payload


def stream_digest_payload(items, now, topic, *, include_note=True, note_url=None, note_label="Mở ghi chú"):
    """The single message sent the first time the stream is read, instead of one push per old item."""
    names = {"grade": "điểm", "undated": "bài không hạn", "material": "tài liệu", "file": "file",
             "discussion": "thảo luận", "message": "tin nhắn"}
    counts = {}
    for i in items:
        counts[i["type"]] = counts.get(i["type"], 0) + 1
    parts = ", ".join(f"{counts[k]} {v}" for k, v in names.items() if k in counts)
    tail = "xếp theo môn trong Obsidian." if include_note else "xếp theo môn trong tài liệu Canvas."
    message = ("Campus Brief bắt đầu theo dõi thêm điểm, bài không hạn, tài liệu, file, thảo luận và tin nhắn trên eClass. "
               f"Đã gom {len(items)} tin trong {WINDOW_DAYS} ngày qua ({parts}), {tail} "
               "Từ giờ mỗi tin mới có một thông báo riêng.")
    actions = _buttons(note_url=NOTE_URL if include_note else note_url, note_label=note_label)
    payload = {"topic": topic, "title": "Campus Brief - Canvas có thêm loại tin mới", "message": _cut(message), "priority": 3}
    if actions:
        payload["actions"] = actions
    return payload


def _one_line(text, limit=BATCH_LINE_CHARS):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _grade_line(items):
    """One line for the grades of one course: "Bài tập #4: 10/10", or "4 bài, mỗi bài 10/10"."""
    if len(items) == 1:
        return f"{ntfy_name(items[0])}: {items[0]['grade_text']}"
    texts = [i["grade_text"] for i in items]
    if len(set(texts)) == 1:
        return f"{len(items)} bài, mỗi bài {texts[0]}"
    return f"{len(items)} bài: " + ", ".join(texts[:4]) + ("…" if len(texts) > 4 else "")


def _notice_line(entry, kind):
    vi = entry.get("vi") or {}
    if kind == "edited":
        return "đã sửa: " + str(vi.get("change_vi") or vi.get("title_vi") or STAND_IN_VI)
    return str(vi.get("title_vi") or STAND_IN_VI)


def batch_rows(notices, items):
    """(kind, when, course, text, n) per line, in the order of BATCH_ORDER, newest first inside a kind.
    `notices` is a list of (entry, kind) from the announcements, `items` the new stream items."""
    rows, grades = [], {}
    for entry, kind in notices:
        key = "edited" if kind == "edited" else "notice"
        rows.append((key, entry.get("received") or entry.get("posted") or "", ntfy_course(entry["course"]),
                     _notice_line(entry, kind), 1))
    for item in items:
        when = item.get("received") or item.get("at") or ""
        if item["type"] == "grade":
            grades.setdefault(item["course"], []).append(item)
        elif item["type"] in ("message", "discussion"):
            # The summary already says what the title says: the line is the summary alone.
            text = item.get("summary_vi") if item.get("detail") else ""
            rows.append((item["type"], when, ntfy_course(item["course"]), text or ntfy_name(item), 1))
        else:
            text = ntfy_name(item) + (" (không hạn)" if item["type"] == "undated" else "")
            rows.append((item["type"], when, ntfy_course(item["course"]), text, 1))
    for course, group in grades.items():
        when = max(i.get("received") or i.get("at") or "" for i in group)
        rows.append(("grade", when, ntfy_course(course), _grade_line(group), len(group)))
    rows.sort(key=lambda r: r[1], reverse=True)
    rows.sort(key=lambda r: BATCH_ORDER.index(r[0]))
    return rows


def batch_payload(notices, items, now, topic, *, include_note=True, note_url=None, note_label="Mở ghi chú"):
    """The one total message of a pass with two or more calm items: `📥 Canvas: N tin mới`, up to
    BATCH_LINES lines (the last one `và N tin khác` when there are more), one button to the note."""
    rows = batch_rows(notices, items)
    total = sum(r[4] for r in rows)
    if len(rows) > BATCH_LINES:
        shown, hidden = rows[: BATCH_LINES - 1], sum(r[4] for r in rows[BATCH_LINES - 1:])
    else:
        shown, hidden = rows, 0
    lines = [f"{BATCH_EMOJI[kind]} {course}: {_one_line(text)}" for kind, _, course, text, _ in shown]
    if hidden:
        lines.append(f"và {hidden} tin khác")
    actions = _buttons("", FRESH_URL if include_note else note_url, note_label=note_label)
    payload = {"topic": topic, "title": f"📥 Canvas: {total} tin mới", "message": _cut("\n".join(lines)),
               "priority": 3}
    if actions:
        payload["actions"] = actions
    return payload
