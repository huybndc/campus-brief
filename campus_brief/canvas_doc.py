"""Build structured Google Docs payload for Campus Brief notices & deadlines (stdlib only)."""
from datetime import datetime, timedelta
import hashlib
import json

from .canvas_feed import (
    FRESH_HOURS,
    KST,
    _countdown,
    _date_label,
    _entry_date,
    _is_fresh,
    _kst,
    _passed,
    _received,
    _short_day,
    _task_due,
    _task_name,
    _title,
    _upcoming_exams,
    course_label,
    room_vi,
)


def _tone_and_text(target_dt, now, *, done=False):
    """Map `_countdown` output to (clean_label, tone) matching obsidian/canvas-bell.css."""
    raw = _countdown(target_dt, now, done=done)
    if done:
        return raw, "done"
    if raw.startswith("🔴"):
        return raw[len("🔴"):].strip(), "red"
    if raw.startswith("🟠"):
        return raw[len("🟠"):].strip(), "orange"
    return raw, "normal"


def _doc_deadlines(tasks, now, undated=()):
    """Same order as the note: dated and open, undated and open, then everything done (tasks, then undated)."""
    from .canvas_stream import stream_name, undated_when
    rows = []
    for t in tasks:
        due = _task_due(t)
        done = t.get("status") == "done"
        left, tone = _tone_and_text(due, now, done=done)
        rows.append(((done, 0, t["due"], t["uid"]), {
            "left": left, "tone": tone, "due": f"{_short_day(due)}, {due:%H:%M}",
            "course": course_label(t["course"]), "work": _task_name(t), "also": len(t.get("also") or []),
            "url": t.get("url") or "", "done": done}))
    for n, item in enumerate(undated):
        done = item.get("status") == "done"
        rows.append(((done, 1, "", f"{n:04d}"), {
            "left": "✓ Đã nộp" if done else "Không hạn", "tone": "done" if done else "none",
            "due": undated_when(item), "course": course_label(item["course"]), "work": stream_name(item),
            "also": 0, "url": item.get("url") or "", "done": done}))
    return [row for _, row in sorted(rows, key=lambda r: r[0])]


def _doc_exams(entries, now):
    rows = []
    for date_s, start, course, ev in _upcoming_exams(entries, now):
        day = datetime.fromisoformat(date_s).date()
        end = ev.get("end")
        when = _short_day(day)
        if start and end:
            when += f", {start}–{end}"
        elif start:
            when += f", {start}"
        target = datetime.fromisoformat(f"{date_s}T{start or '09:00'}:00").replace(tzinfo=KST)
        left, tone = _tone_and_text(target, now)
        notes = []
        if ev.get("uncertain"):
            notes.append("❓ Dự kiến")
        if ev.get("location"):
            notes.append(room_vi(ev["location"]))
        notes.append(ev.get("title_vi") or "Thi")
        rows.append({
            "left": left,
            "tone": tone,
            "when": when,
            "course": course,
            "notes": " - ".join(notes),
        })
    return rows


def _label(kind):
    from .canvas_stream import LABELS
    text, tone = LABELS[kind]
    return {"label": text, "tone": tone, "kind": kind}


def _doc_fresh_notice(entry, when, now, kind="notice"):
    vi = entry.get("vi")
    passed = _passed(entry, now)
    return dict(_label(kind), **{
        "title": _title(entry, edited=False) + (" (đã qua)" if passed else ""),
        "change": (vi.get("change_vi") if (vi and entry.get("edited") and vi.get("change_vi")) else None),
        "summary": (vi.get("summary_vi") or "") if vi else "Chưa dịch được, Bell sẽ thử lại ở lần lấy sau.",
        "received": f"Nhận {when:%H:%M} ngày {when:%d/%m}",
        "url": entry.get("url") or "",
        "body_vi": (vi.get("body_vi") or "") if vi else "",
        "original": (entry.get("text") or entry["title"])[:2000],
    })


def _doc_fresh_task(task, when, now, kind="task_new"):
    due = _task_due(task)
    done = task.get("status") == "done"
    over = done or due < now
    moved = task.get("news") == "due_changed" and task.get("old_due")
    day = f"{_date_label(due.date())} lúc {due:%H:%M}"
    if moved:
        before = datetime.fromisoformat(task["old_due"]).astimezone(KST)
        summary = f"Hạn mới {day} (trước đó {before:%d/%m %H:%M})."
    else:
        summary = f"Hạn nộp {day}."
    if task.get("also"):
        summary += f" Cùng bài ở {len(task['also']) + 1} lớp."
    tail = " (đã nộp)" if done else (" (đã qua)" if over else "")
    return dict(_label(kind), **{
        "title": f"{course_label(task['course'])} - {_task_name(task)}{tail}",
        "change": None,
        "summary": summary,
        "received": f"Nhận {when:%H:%M} ngày {when:%d/%m}",
        "url": task.get("url") or "",
        "body_vi": "",
        "original": "",
    })


def _doc_fresh_stream(item, when):
    from .canvas_stream import stream_name
    return dict(_label(item["type"]), **{
        "title": f"{course_label(item['course'])} - {stream_name(item)}",
        "change": None,
        "summary": (item.get("summary_vi") or "(Chưa dịch được, Bell thử lại ở lần lấy sau.)")
        if item.get("detail") else "",
        "received": f"Nhận {when:%H:%M} ngày {when:%d/%m}",
        "url": item.get("url") or "",
        "body_vi": "",
        "original": item.get("detail") or "",
    })


def _doc_grades(stream, now):
    from .canvas_stream import grade_group_text, group_grades, recent_grades
    rows = []
    for group in group_grades(recent_grades(stream, now)):
        left, title, when = grade_group_text(group)
        rows.append({"left": left, "title": title, "course": course_label(group["course"]), "when": when,
                     "url": group["items"][0]["url"] if len(group["items"]) == 1 else ""})
    return rows


def _doc_fresh_grades(group, when):
    from .canvas_stream import grade_group_text
    left, title, shown = grade_group_text(group)
    n = len(group["items"])
    return dict(_label("grade"), **{
        "title": f"{course_label(group['course'])} - {title}",
        "change": None,
        "summary": f"Điểm {left}." if n == 1 else f"{n} bài được chấm.",
        "received": shown[0].upper() + shown[1:],
        "url": group["items"][0]["url"] if n == 1 else "",
        "body_vi": "",
        "original": "",
    })


def _first_line(text, limit=240):
    for line in (text or "").splitlines():
        clean = " ".join(line.split())
        if clean:
            return clean[:limit]
    return ""


def _doc_older_item(entry, now, kind="notice"):
    vi = entry.get("vi")
    passed = _passed(entry, now)
    day = _entry_date(entry, _kst(now).date())
    suffix = f" ({'đã qua ' if passed else ''}{day:%d/%m})" if day else ""
    posted = f"đăng {datetime.fromisoformat(entry['posted']):%d/%m %H:%M}" if entry.get("posted") else ""
    summary = ((vi.get("summary_vi") or _first_line(vi.get("body_vi")) or "") if vi
               else "(Chưa dịch được, Bell thử lại ở lần lấy sau.)")
    return dict(_label(kind), **{
        "title": _title(entry, course=False, edited=False) + suffix,
        "change": (vi.get("change_vi") if (vi and entry.get("edited") and vi.get("change_vi")) else None),
        "summary": summary,
        "posted": posted,
        "url": entry.get("url") or "",
        "body_vi": ((vi.get("body_vi") or vi.get("summary_vi") or "") if vi
                    else "(Chưa dịch được, Bell thử lại ở lần lấy sau.)"),
        "original": (entry.get("text") or entry["title"])[:1500],
    })


def _doc_older_stream(item, when):
    from .canvas_stream import stream_name
    title = stream_name(item) + (f" - {item['grade_text']}" if item["type"] == "grade" else "")
    return dict(_label(item["type"]), **{
        "title": title, "change": None, "summary": "", "posted": f"{when:%d/%m}",
        "url": item.get("url") or "", "body_vi": "", "original": "",
    })


def _doc_notices(extra_notices):
    out = []
    for r in extra_notices or ():
        if not r or not (r.get("title_vi") or r.get("title")):
            continue
        out.append({
            "source": r.get("source_label") or r.get("source") or "Khác",
            "date": r.get("date") or "",
            "title": r.get("title_vi") or r.get("title") or "",
            "url": r.get("url") or "",
        })
    return out


def build_doc_payload(entries, now, updated=None, tasks=(), stream=(), *,
                      section_order=None, doc_title="Campus Brief - Thông báo",
                      extra_notices=(), tz=KST):
    """Build structured JSON for the Google Docs updater (`docs/google-apps-script.gs`)."""
    from .canvas_stream import fresh_summary, fresh_timeline, older_by_course, undated_rows
    from .config import DEFAULT_SECTIONS
    stream = list(stream)
    timeline = fresh_timeline(entries, tasks, stream, now, is_fresh=_is_fresh)
    fresh = []
    for r in timeline:
        if r["src"] == "notice":
            fresh.append(_doc_fresh_notice(r["obj"], r["when"], now, r["kind"]))
        elif r["src"] == "task":
            fresh.append(_doc_fresh_task(r["obj"], r["when"], now, r["kind"]))
        elif r["src"] == "grades":
            fresh.append(_doc_fresh_grades(r["obj"], r["when"]))
        else:
            fresh.append(_doc_fresh_stream(r["obj"], r["when"]))
    courses = []
    for course in older_by_course(entries, stream, now, is_fresh=_is_fresh):
        weeks = []
        for week in course["weeks"]:
            items = [_doc_older_item(r["obj"], now, r["kind"]) if r["src"] == "notice"
                     else _doc_older_stream(r["obj"], r["when"]) for r in week["rows"]]
            weeks.append({"week": week["week"], "items": items})
        courses.append({"course": course["course"], "count": course["count"], "weeks": weeks})

    total = sum(r["n"] for r in timeline)
    stamp = (updated or now).astimezone(tz)
    count = f"có {total} tin nhận trong {FRESH_HOURS} giờ" if total else f"không có tin mới trong {FRESH_HOURS} giờ"
    sections = list(section_order) if section_order is not None else list(DEFAULT_SECTIONS)
    core = {
        "layout": 3,
        "title": doc_title,
        "sections": sections,
        "deadlines": _doc_deadlines(tasks, now, undated_rows(stream, now)),
        "exams": _doc_exams(entries, now),
        "notices": _doc_notices(extra_notices),
        "grades": _doc_grades(stream, now),
        "fresh_summary": fresh_summary(timeline) if timeline else "",
        "fresh": fresh,
        "courses": courses,
    }
    sig = hashlib.sha1(json.dumps(core, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]
    return dict(
        core,
        subtitle=f"Cập nhật {stamp:%H:%M %d/%m}, {count}. Tài liệu được cập nhật tự động bởi Campus Brief.",
        sig=sig,
    )
