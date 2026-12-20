"""Notice source registry. Add custom sources here to make them available in `settings.md`."""

from pathlib import Path

from .base import BaseNoticeSource
from .dorm import DormSource
from .example_rss import ExampleRssSource
from .oias import OiasSource

SOURCE_CLASSES = {
    "oias": OiasSource,
    "dorm": DormSource,
    "example_rss": ExampleRssSource,
}


def register_source(name, cls):
    """Register a custom `BaseNoticeSource` subclass under `name`."""
    if not issubclass(cls, BaseNoticeSource):
        raise TypeError("Nguồn tin phải kế thừa BaseNoticeSource.")
    SOURCE_CLASSES[name.strip().lower()] = cls


def available_sources():
    """Return sorted list of registered non-Canvas source names."""
    return sorted(SOURCE_CLASSES)


def build_sources(settings, state_dir, *, push=None, ai=None, alert=None, clock=None):
    """Instantiate all enabled non-Canvas sources declared in `settings.md`."""
    state_dir = Path(state_dir)
    built = []
    for name, scfg in settings.sources.items():
        if name == "canvas" or not scfg.enabled:
            continue
        cls = SOURCE_CLASSES.get(name)
        if cls is None:
            continue
        kwargs = {
            "ai": ai,
            "interval": scfg.interval_minutes * 60,
            "alert": alert,
            "mode": scfg.mode,
            "options": scfg.options,
            "tz": settings.tz,
        }
        if clock is not None:
            kwargs["clock"] = clock
        if name == "oias":
            kwargs["filter_cfg"] = settings.oias_filter
        built.append(cls(state_dir / f"{name}-feed.json", push=push, **kwargs))
    return built
