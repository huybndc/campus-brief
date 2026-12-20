"""Single-user runner combining Canvas, built-in/custom notice sources, Markdown/Docs output, and scheduled briefs."""

from datetime import datetime
import json
from pathlib import Path
import signal
import sys
import threading

from .ai import build_translator
from .canvas import CanvasClient
from .canvas_feed import (
    STEP_SECONDS,
    CanvasFeed,
    brief_slot_due,
    google_sync_sender,
    morning_payload,
    ntfy_sender,
    render_note,
    set_course_names,
)
from .config import load_env_file, load_settings
from .groq import Groq
from .sources import build_sources


def _make_ai(env, timeout=90):
    return build_translator(env, timeout=timeout)


def _make_groq(env):
    keys = [env.get("GROQ_API_KEY"), env.get("GROQ_API_KEY_2")]
    client = Groq([k for k in keys if k])
    return client if client.keys else None


def _read_template(root, settings):
    if not settings.template_md:
        return None
    p = Path(settings.template_md)
    if not p.is_absolute():
        p = Path(root) / p
    try:
        return p.read_text(encoding="utf-8")
    except OSError:
        return None


class CampusBriefRunner:
    """Runs Canvas + all enabled notice sources for one user."""

    def __init__(
        self,
        root=".",
        *,
        env_path=None,
        settings_path=None,
        state_dir=None,
        clock=None,
        canvas_client=None,
        ai=None,
        fallback_ai=None,
        push=None,
        doc_sync=None,
    ):
        self.root = Path(root).resolve()
        self.env_path = Path(env_path) if env_path else (self.root / ".env")
        self.settings_path = Path(settings_path) if settings_path else (self.root / "settings.md")
        self.state_dir = Path(state_dir) if state_dir else (self.root / "data")
        self.env = load_env_file(self.env_path)
        self.settings = load_settings(self.settings_path)
        set_course_names(self.settings.course_names)

        self.tz = self.settings.tz
        self.clock = clock or (lambda: datetime.now(self.tz))
        self.ai = ai if ai is not None else _make_ai(self.env)
        self.fallback_ai = fallback_ai if fallback_ai is not None else _make_groq(self.env)

        topic = self.env.get("NTFY_TOPIC") or ""
        ntfy_url = self.env.get("NTFY_URL") or "https://ntfy.sh"
        self.push = push if push is not None else (ntfy_sender(topic, ntfy_url=ntfy_url, clock=self.clock) if topic else None)

        g_url = self.env.get("GOOGLE_SCRIPT_URL") or ""
        g_key = self.env.get("GOOGLE_SCRIPT_KEY") or ""
        if doc_sync is not None:
            self.doc_sync = doc_sync
        elif g_url.startswith("https://script.google.com/") and len(g_key) >= 24:
            self.doc_sync = google_sync_sender(g_url, g_key)
        else:
            self.doc_sync = None

        self.sources = build_sources(
            self.settings,
            self.state_dir,
            push=self.push,
            ai=self.ai,
            alert=self.push,
            clock=self.clock,
        )

        self.output_md = None
        if self.settings.output_md:
            out_p = Path(self.settings.output_md)
            self.output_md = out_p if out_p.is_absolute() else (self.root / out_p)
        self.template_text = _read_template(self.root, self.settings)

        canvas_cfg = self.settings.source("canvas", default_enabled=True, default_mode="both", default_interval=15)
        self.canvas_enabled = canvas_cfg.enabled
        self.canvas_feed = None
        if self.canvas_enabled:
            client = canvas_client or CanvasClient(
                env_path=self.env_path,
                base_url=self.env.get("CANVAS_BASE_URL") or "",
                token=self.env.get("CANVAS_API_TOKEN") or "",
            )
            self.canvas_feed = CanvasFeed(
                client=client,
                ai=self.ai,
                state_path=self.state_dir / "canvas-feed.json",
                note_path=self.output_md,
                push=self.push,
                doc_sync=self.doc_sync,
                note_label="Mở ghi chú",
                clock=self.clock,
                interval=canvas_cfg.interval_minutes * 60,
                extras=self.sources,
                fallback_ai=self.fallback_ai,
                section_order=self.settings.sections,
                template_text=self.template_text,
                doc_title=self.settings.doc_title,
                extra_notices_fn=self.collect_brief_notices,
                brief_times=self.settings.brief_times,
                brief_window_minutes=self.settings.brief_window_minutes,
                brief_title=self.settings.brief_title,
                send_empty_brief=self.settings.send_empty_brief,
                tz=self.tz,
                instant_push=canvas_cfg.mode in ("instant", "both"),
            )

        self._stop = threading.Event()
        self._standalone_state = self.state_dir / "runner-state.json"

    def collect_brief_notices(self):
        """Gather recent items from all enabled sources configured for briefing/both."""
        items = []
        for src in self.sources:
            if src.mode in ("brief", "both"):
                items.extend(src.recent_items())
        items.sort(key=lambda r: r.get("date") or "", reverse=True)
        return items

    def run_once(self):
        """Run one full pass across all enabled sources and update Markdown/Docs."""
        report = {"sources": {}}
        for src in self.sources:
            try:
                report["sources"][src.name] = bool(src.tick())
            except Exception as err:
                print(f"{src.label}: lỗi {type(err).__name__}", file=sys.stderr, flush=True)
                report["sources"][src.name] = False

        if self.canvas_feed is not None:
            report["canvas"] = self.canvas_feed.tick()
        elif self.output_md is not None:
            now = self.clock()
            md = render_note(
                [],
                now,
                updated=now,
                section_order=self.settings.sections,
                template_text=self.template_text,
                doc_title=self.settings.doc_title,
                extra_notices=self.collect_brief_notices(),
                tz=self.tz,
            )
            self.output_md.parent.mkdir(parents=True, exist_ok=True)
            self.output_md.write_text(md, encoding="utf-8")
            report["output_md"] = str(self.output_md)
        return report

    def send_brief_now(self):
        """Send a scheduled briefing immediately with current deadlines, exams, and extra notices."""
        now = self.clock()
        if self.canvas_feed is not None:
            return self.canvas_feed.send_morning(now, extra_notices=self.collect_brief_notices())
        payload = morning_payload(
            [],
            [],
            now,
            self.env.get("NTFY_TOPIC") or "",
            extra_notices=self.collect_brief_notices(),
            brief_title=self.settings.brief_title,
            send_empty=self.settings.send_empty_brief,
            tz=self.tz,
        )
        return bool(payload and self.push and self.push(payload))

    def _load_standalone_slots(self):
        try:
            data = json.loads(self._standalone_state.read_text(encoding="utf-8"))
            return list(data.get("brief_slots") or []) if isinstance(data, dict) else []
        except (OSError, ValueError):
            return []

    def _save_standalone_slot(self, slot_key):
        slots = self._load_standalone_slots()
        if slot_key not in slots:
            slots.append(slot_key)
        self._standalone_state.parent.mkdir(parents=True, exist_ok=True)
        self._standalone_state.write_text(
            json.dumps({"brief_slots": slots[-30:]}, ensure_ascii=False), encoding="utf-8"
        )

    def step(self):
        if self.canvas_feed is not None:
            self.canvas_feed.step()
            return
        for src in self.sources:
            try:
                src.step()
            except Exception as err:
                print(f"{src.label}: lỗi {type(err).__name__}", file=sys.stderr, flush=True)
        now = self.clock()
        phase, slot_key = brief_slot_due(
            now,
            self.settings.brief_times,
            self._load_standalone_slots(),
            window_minutes=self.settings.brief_window_minutes,
            tz=self.tz,
        )
        if phase == "send":
            self.send_brief_now()
            self._save_standalone_slot(slot_key)

    def run_forever(self):
        def _handle(_sig, _frame):
            self.stop()

        signal.signal(signal.SIGTERM, _handle)
        signal.signal(signal.SIGINT, _handle)
        while not self._stop.is_set():
            try:
                self.step()
            except Exception as err:
                print(f"Campus Brief lỗi: {type(err).__name__}", file=sys.stderr, flush=True)
            self._stop.wait(STEP_SECONDS)

    def stop(self):
        self._stop.set()
