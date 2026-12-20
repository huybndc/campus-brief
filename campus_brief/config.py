"""Environment and Markdown settings (`settings.md`) loader (stdlib only)."""

from dataclasses import dataclass, field
from datetime import timedelta, timezone
from pathlib import Path
import re

DEFAULT_SECTIONS = ("deadlines", "exams", "notices", "grades", "fresh", "older")
VALID_MODES = ("instant", "brief", "both")

DEFAULT_OIAS_WANT = (
    r"비자|체류|외국인\s*등록|장학|등록금|수강|보험|임대차"
    r"|visa|scholarship|tuition|insurance|alien registration|residence card"
)
DEFAULT_OIAS_DROP = r"채용|조교|근로\s*장학|达芬奇|中国|【中"


def load_env_file(path, names=None):
    """Read NAME=value pairs from an env file. When `names` is given, keep only those keys."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return {}
    found = {}
    for line in text.splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        raw = raw.removeprefix("export ").strip()
        name, sep, value = raw.partition("=")
        key = name.strip()
        if sep and key and (names is None or key in names):
            found[key] = value.strip().strip("\"'")
    return found


def parse_timezone(spec):
    """Parse `+09:00`, `-05:00`, `UTC+7`, or `KST` into a `datetime.timezone`."""
    raw = (spec or "+09:00").strip().upper()
    aliases = {"KST": "+09:00", "ICT": "+07:00", "UTC": "+00:00", "GMT": "+00:00"}
    raw = aliases.get(raw, raw).removeprefix("UTC").removeprefix("GMT")
    m = re.fullmatch(r"([+-])(\d{1,2})(?::?(\d{2}))?", raw)
    if not m:
        raise ValueError(f"Múi giờ không hợp lệ: {spec!r} (ví dụ +09:00 hoặc +07:00)")
    sign = 1 if m.group(1) == "+" else -1
    hours = int(m.group(2))
    minutes = int(m.group(3) or "0")
    if hours > 14 or minutes >= 60:
        raise ValueError(f"Múi giờ ngoài phạm vi: {spec!r}")
    return timezone(timedelta(minutes=sign * (hours * 60 + minutes)))


def parse_brief_times(spec):
    """Parse comma-separated `HH:MM` list into sorted unique `(hour, minute)` tuples."""
    raw = (spec or "").strip()
    if not raw or raw.lower() in ("off", "none", "-"):
        return ()
    out = []
    for part in raw.split(","):
        tok = part.strip()
        if not tok:
            continue
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", tok)
        if not m:
            raise ValueError(f"Giờ gửi bản tin không hợp lệ: {tok!r} (dùng HH:MM, ví dụ 08:00)")
        hh, mm = int(m.group(1)), int(m.group(2))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError(f"Giờ gửi bản tin ngoài phạm vi: {tok!r}")
        if (hh, mm) not in out:
            out.append((hh, mm))
    return tuple(sorted(out))


def _parse_bool(val, default=False):
    raw = str(val or "").strip().lower()
    if raw in ("true", "yes", "on", "1"):
        return True
    if raw in ("false", "no", "off", "0"):
        return False
    return default


def _strip_code(val):
    return str(val or "").strip().strip("`").strip()


@dataclass
class SourceConfig:
    name: str
    enabled: bool = True
    mode: str = "both"  # instant | brief | both
    interval_minutes: int = 30
    options: dict = field(default_factory=dict)


@dataclass
class Settings:
    timezone_str: str = "+09:00"
    brief_times: tuple = ((8, 0),)
    brief_window_minutes: int = 360
    check_interval_minutes: int = 15
    output_md: str = "data/campus-brief.md"
    template_md: str = "template.md"
    doc_title: str = "Campus Brief - Thông báo"
    brief_title: str = "☀️ Bản tin sáng"
    send_empty_brief: bool = False
    sources: dict = field(default_factory=dict)
    sections: list = field(default_factory=lambda: list(DEFAULT_SECTIONS))
    course_names: dict = field(default_factory=dict)
    oias_filter: dict = field(default_factory=lambda: {
        "want": DEFAULT_OIAS_WANT,
        "drop": DEFAULT_OIAS_DROP,
        "exclude_graduate_only": True,
        "exclude_davinci_only": True,
    })

    @property
    def tz(self):
        return parse_timezone(self.timezone_str)

    def source(self, name, default_enabled=False, default_mode="both", default_interval=30):
        return self.sources.get(
            name,
            SourceConfig(name=name, enabled=default_enabled, mode=default_mode, interval_minutes=default_interval),
        )


def _split_md_sections(text):
    """Split Markdown by `## Heading` into `[(heading_lower, [lines])]`. Keeps order."""
    sections = []
    cur_name = ""
    cur_lines = []
    for line in (text or "").splitlines():
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m:
            sections.append((cur_name, cur_lines))
            cur_name = m.group(1).strip().lower()
            cur_lines = []
        else:
            cur_lines.append(line)
    sections.append((cur_name, cur_lines))
    return sections


def _parse_kv_lines(lines):
    out = {}
    for line in lines:
        m = re.match(r"^\s*[-*]\s*`?([A-Za-z0-9_.-]+)`?\s*:\s*(.+?)\s*$", line)
        if m:
            out[m.group(1).strip().lower()] = _strip_code(m.group(2))
    return out


def _parse_table_rows(lines):
    rows = []
    header_seen = False
    for line in lines:
        s = line.strip()
        if not s.startswith("|"):
            continue
        cells = [_strip_code(c) for c in s.strip("|").split("|")]
        if not header_seen:
            header_seen = True
            continue
        if all(re.fullmatch(r"[:\-\s]*", c) for c in cells):
            continue
        if any(cells):
            rows.append(cells)
    return rows


def parse_settings_md(text):
    """Parse `settings.md` into a `Settings` instance."""
    cfg = Settings()
    cfg.sources = {
        "canvas": SourceConfig("canvas", enabled=True, mode="both", interval_minutes=15),
        "oias": SourceConfig("oias", enabled=True, mode="both", interval_minutes=30),
        "dorm": SourceConfig("dorm", enabled=False, mode="both", interval_minutes=30),
    }

    for heading, lines in _split_md_sections(text):
        if any(k in heading for k in ("thứ tự", "bố cục", "section", "layout")):
            chosen = []
            seen_any_checkbox = False
            for line in lines:
                m = re.match(r"^\s*[-*]\s*\[([ xX])\]\s*`?([A-Za-z0-9_-]+)`?", line)
                if not m:
                    continue
                seen_any_checkbox = True
                sec = m.group(2).strip().lower()
                if m.group(1).lower() == "x" and sec in DEFAULT_SECTIONS and sec not in chosen:
                    chosen.append(sec)
            if seen_any_checkbox:
                cfg.sections = chosen

        elif any(k in heading for k in ("lịch", "schedule", "chung", "general")):
            kv = _parse_kv_lines(lines)
            if "timezone" in kv:
                parse_timezone(kv["timezone"])
                cfg.timezone_str = kv["timezone"]
            if "brief_times" in kv:
                cfg.brief_times = parse_brief_times(kv["brief_times"])
            if "brief_window_minutes" in kv:
                cfg.brief_window_minutes = max(15, int(kv["brief_window_minutes"]))
            if "check_interval_minutes" in kv:
                cfg.check_interval_minutes = max(5, int(kv["check_interval_minutes"]))
            if "output_md" in kv:
                cfg.output_md = kv["output_md"]
            if "template_md" in kv:
                cfg.template_md = kv["template_md"]
            if "doc_title" in kv:
                cfg.doc_title = kv["doc_title"]
            if "brief_title" in kv:
                cfg.brief_title = kv["brief_title"]
            if "send_empty_brief" in kv:
                cfg.send_empty_brief = _parse_bool(kv["send_empty_brief"], False)

        elif any(k in heading for k in ("nguồn", "source")):
            parsed_sources = {}
            for cells in _parse_table_rows(lines):
                if len(cells) < 2 or not cells[0]:
                    continue
                name = cells[0].lower()
                enabled = _parse_bool(cells[1], True)
                mode = cells[2].lower() if len(cells) >= 3 and cells[2].lower() in VALID_MODES else "both"
                try:
                    interval = max(5, int(cells[3])) if len(cells) >= 4 and cells[3] else 30
                except ValueError:
                    interval = 30
                extra = {}
                if len(cells) >= 5 and cells[4].startswith("http"):
                    extra["url"] = cells[4]
                parsed_sources[name] = SourceConfig(
                    name=name, enabled=enabled, mode=mode, interval_minutes=interval, options=extra
                )
            if parsed_sources:
                cfg.sources = parsed_sources

        elif any(k in heading for k in ("tên môn", "course")):
            for cells in _parse_table_rows(lines):
                if len(cells) >= 2 and cells[0] and cells[1]:
                    cfg.course_names[cells[0]] = cells[1]

        elif "oias" in heading:
            kv = _parse_kv_lines(lines)
            if "want" in kv:
                cfg.oias_filter["want"] = kv["want"]
            if "drop" in kv:
                cfg.oias_filter["drop"] = kv["drop"]
            if "exclude_graduate_only" in kv:
                cfg.oias_filter["exclude_graduate_only"] = _parse_bool(kv["exclude_graduate_only"], True)
            if "exclude_davinci_only" in kv:
                cfg.oias_filter["exclude_davinci_only"] = _parse_bool(kv["exclude_davinci_only"], True)

    return cfg


def load_settings(path):
    """Load `settings.md` if present, otherwise return default `Settings`."""
    p = Path(path)
    if not p.exists():
        return Settings()
    return parse_settings_md(p.read_text(encoding="utf-8"))


def render_with_template(template_text, *, title, updated, sections_map, section_order):
    """Render Markdown document using `template.md` placeholders.

    Supports `{{title}}`, `{{updated}}`, `{{sections}}` (ordered non-empty sections),
    and individual section tokens like `{{deadlines}}`, `{{exams}}`, `{{notices}}`.
    """
    ordered_blocks = [sections_map[k] for k in section_order if sections_map.get(k)]
    combined = "\n\n".join(ordered_blocks).strip()
    if not template_text or not template_text.strip():
        return f"# {title}\n\n{updated}\n\n{combined}\n"

    out = template_text
    out = out.replace("{{title}}", title)
    out = out.replace("{{updated}}", updated)
    out = out.replace("{{sections}}", combined)
    for key in DEFAULT_SECTIONS:
        out = out.replace(f"{{{{{key}}}}}", sections_map.get(key, ""))
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip() + "\n"
