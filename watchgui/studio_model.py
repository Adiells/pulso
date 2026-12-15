"""Headless Watchface Studio model & preview engine.

This module is the pure-Python controller behind the Watchface Studio UI. It
owns *all* watchface compilation and preview rendering so the GUI layer never
touches ``watchface.packer``, ``watchface.digital`` or ``watchface.dynamic``
directly:

* :class:`StudioConfig` — frozen, validated UI settings (style, accent, locale,
  badge tag and simulation sample values for time/battery/HR/steps).
* :class:`StudioBuildResult` — an immutable build artifact holding the compiled
  ``0x2799`` binary, its :class:`~watchface.packer.PackageAuditReport`, the
  ``240x284`` composite PNG and the packed ``168x200`` selector preview PNG.
* :class:`WatchfaceStudioModel` — compiles with a small LRU cache, re-composites
  the preview for simulation sliders without recompiling the ``.bin``, and
  exports either artifact to disk.

Safety notes (see ``AGENTS.md``):

* Only ``image_id = 0x2799`` watchface-resource packages are ever produced.
  Compilation goes exclusively through the already-verified
  :func:`watchface.packer.pack_watchface_image` allowlist, and every build is
  re-audited with ``validate_package(pkg, raise_on_unsafe=True)``.
* 100% headless: no ``gi``/``Gtk``, no BlueZ, no Bluetooth, no hardware access.

Typical UI usage::

    model = WatchfaceStudioModel()
    result = model.build(StudioConfig(accent="manjaro", locale="pt", tag="24H"))
    model.export_binary(result, "out/face.bin")
    model.export_preview_png(result, "out/preview.png")

    # Simulation sliders only re-composite the 240x284 PNG, never the .bin:
    png = model.render_preview_only(
        StudioConfig(accent="manjaro", locale="pt", sample_hour=21),
        result.package,
    )

Nothing in this module touches Bluetooth or talks to hardware.
"""

from __future__ import annotations

import calendar
import hashlib
import io
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from watchface.digital import (
    ACCENT_PALETTES,
    DigitalDashboardConfig,
    build_digital_tech_dashboard,
)
from watchface.dynamic import (
    DynamicDashboardConfig,
    build_dynamic_tech_dashboard,
    render_dynamic_composite,
)
from watchface.packer import (
    ELEM_PREVIEW,
    REALTEK_HEADER_SIZE,
    WATCHFACE_MAGIC,
    InvalidPackageError,
    PackageAuditReport,
    rgb565_be_to_image,
    unpack_watchface_payload,
    validate_package,
)

__all__ = [
    "AVAILABLE_ACCENTS",
    "AVAILABLE_LOCALES",
    "AVAILABLE_STYLES",
    "DEFAULT_ACCENT",
    "DEFAULT_LOCALE",
    "DEFAULT_STYLE",
    "DEFAULT_TAG",
    "MAX_TAG_LENGTH",
    "PNG_SIGNATURE",
    "STYLE_DIGITAL",
    "STYLE_DYNAMIC_ANALOG",
    "StudioBuildResult",
    "StudioConfig",
    "WatchfaceStudioModel",
    "sanitize_tag",
]

# ---------------------------------------------------------------------------
# Public constants
# ---------------------------------------------------------------------------

STYLE_DIGITAL = "digital"
"""Option A pure-digital ``240x284`` Tech Dashboard (:mod:`watchface.digital`)."""

STYLE_DYNAMIC_ANALOG = "dynamic_analog"
"""Analog+tech ``240x284`` dashboard with rotating hands (:mod:`watchface.dynamic`)."""

AVAILABLE_STYLES: tuple[str, ...] = (STYLE_DIGITAL, STYLE_DYNAMIC_ANALOG)
AVAILABLE_ACCENTS: tuple[str, ...] = tuple(sorted(ACCENT_PALETTES))
AVAILABLE_LOCALES: tuple[str, ...] = ("pt", "en")

DEFAULT_STYLE = STYLE_DIGITAL
DEFAULT_ACCENT = "cyan"
DEFAULT_LOCALE = "pt"
DEFAULT_TAG = "24H"
MAX_TAG_LENGTH = 6

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

_LOCALE_ALIASES: dict[str, str] = {
    "pt": "pt",
    "pt-br": "pt",
    "pt_br": "pt",
    "ptbr": "pt",
    "en": "en",
    "en-us": "en",
    "en_us": "en",
    "enus": "en",
}

_DEFAULT_IMAGE_CACHE_SIZE = 8
_DEFAULT_PREVIEW_CACHE_SIZE = 32


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def sanitize_tag(tag: object, *, max_length: int = MAX_TAG_LENGTH) -> str:
    """Return a safe badge tag: stripped, upper-cased ASCII alnum, max ``max_length``.

    Falls back to :data:`DEFAULT_TAG` when nothing usable remains, so the badge
    box drawn by both styles can never end up blank.
    """
    text = str(tag if tag is not None else "").strip().upper()
    cleaned = "".join(ch for ch in text if ch.isascii() and ch.isalnum())
    cleaned = cleaned[: max(1, int(max_length))]
    return cleaned or DEFAULT_TAG


def _clamp_int(name: str, value: object, low: int, high: int) -> int:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer, got {value!r}") from exc
    return max(low, min(high, number))


def _png_bytes(image: Any) -> bytes:
    """Serialize a PIL image to PNG bytes without touching disk."""
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def _summary_line(audit: PackageAuditReport) -> str:
    """Build the one-line UI status string, e.g. ``0x2799 · 66.2 KB · 34 buffers · SHA-256 OK``."""
    if not audit.valid:
        hash_status = "AUDIT FAILED"
    elif audit.auth_hash_present:
        hash_status = "SHA-256 OK"
    else:
        hash_status = "SHA-256 MISSING"
    size_kb = audit.total_size / 1024.0
    return (
        f"0x{audit.image_id:04X} · {size_kb:.1f} KB · "
        f"{audit.buffer_count} buffers · {hash_status}"
    )


def _extract_preview_image(package: bytes) -> Any:
    """Decode the packed ``0x1B`` preview thumbnail (``168x200``) from a package."""
    raw = bytes(package)
    if len(raw) >= REALTEK_HEADER_SIZE + 4 and raw[:4] != WATCHFACE_MAGIC:
        payload = raw[REALTEK_HEADER_SIZE:]
    else:
        payload = raw

    parsed = unpack_watchface_payload(payload)
    for element in parsed.elements:
        if element.element_type == ELEM_PREVIEW:
            return rgb565_be_to_image(element.width, element.height, element.rgb565_be)
    raise InvalidPackageError("package has no 0x1B preview thumbnail element")


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StudioConfig:
    """Immutable, self-validating Watchface Studio settings.

    Construction sanitizes every field so the UI can bind sliders and text
    entries directly: unknown ``style``/``accent``/``locale`` values raise
    :class:`ValueError`, while numeric sample values are clamped to their legal
    ranges and ``tag`` is normalized by :func:`sanitize_tag`.
    """

    style: str = STYLE_DIGITAL
    accent: str = DEFAULT_ACCENT
    locale: str = DEFAULT_LOCALE
    tag: str = DEFAULT_TAG
    include_seconds: bool = True

    sample_hour: int = 9
    sample_minute: int = 5
    sample_second: int = 12
    sample_day: int = 15
    sample_month: int = 12
    sample_weekday_year: int = 2026
    sample_battery: int = 85
    sample_hr: int = 72
    sample_steps: int = 6420

    def __post_init__(self) -> None:
        style = str(self.style).strip().lower()
        if style not in AVAILABLE_STYLES:
            raise ValueError(
                f"unknown style {self.style!r}; choose from {list(AVAILABLE_STYLES)}"
            )

        accent = str(self.accent).strip().lower()
        if accent not in ACCENT_PALETTES:
            raise ValueError(
                f"unknown accent {self.accent!r}; choose from {list(AVAILABLE_ACCENTS)}"
            )

        locale_raw = str(self.locale).strip().lower()
        if locale_raw not in _LOCALE_ALIASES:
            raise ValueError(
                f"unknown locale {self.locale!r}; choose from {list(AVAILABLE_LOCALES)}"
            )

        object.__setattr__(self, "style", style)
        object.__setattr__(self, "accent", accent)
        object.__setattr__(self, "locale", _LOCALE_ALIASES[locale_raw])
        object.__setattr__(self, "tag", sanitize_tag(self.tag))
        object.__setattr__(self, "include_seconds", bool(self.include_seconds))
        object.__setattr__(self, "sample_hour", _clamp_int("sample_hour", self.sample_hour, 0, 23))
        object.__setattr__(
            self, "sample_minute", _clamp_int("sample_minute", self.sample_minute, 0, 59)
        )
        object.__setattr__(
            self, "sample_second", _clamp_int("sample_second", self.sample_second, 0, 59)
        )
        object.__setattr__(self, "sample_day", _clamp_int("sample_day", self.sample_day, 1, 31))
        object.__setattr__(
            self, "sample_month", _clamp_int("sample_month", self.sample_month, 1, 12)
        )
        object.__setattr__(
            self,
            "sample_weekday_year",
            _clamp_int("sample_weekday_year", self.sample_weekday_year, 1, 9999),
        )
        object.__setattr__(
            self, "sample_battery", _clamp_int("sample_battery", self.sample_battery, 0, 100)
        )
        object.__setattr__(self, "sample_hr", _clamp_int("sample_hr", self.sample_hr, 0, 250))
        object.__setattr__(
            self, "sample_steps", _clamp_int("sample_steps", self.sample_steps, 0, 99999)
        )

    def sample_datetime(self) -> datetime:
        """Return the simulation timestamp, clamping the day to a valid month day.

        ``sample_day = 31`` with ``sample_month = 2`` therefore yields
        ``February 28`` (or ``29`` in leap years) instead of raising.
        """
        year = self.sample_weekday_year
        month = self.sample_month
        last_day = calendar.monthrange(year, month)[1]
        day = max(1, min(self.sample_day, last_day))
        return datetime(
            year,
            month,
            day,
            self.sample_hour,
            self.sample_minute,
            self.sample_second,
        )


@dataclass(frozen=True, slots=True)
class StudioBuildResult:
    """Immutable artifact returned by :meth:`WatchfaceStudioModel.build`."""

    config: StudioConfig
    package: bytes
    audit: PackageAuditReport
    composite_png: bytes
    preview_png: bytes
    element_count: int
    size_bytes: int
    buffer_count: int
    summary_line: str


# ---------------------------------------------------------------------------
# Studio model
# ---------------------------------------------------------------------------


class WatchfaceStudioModel:
    """Headless controller that compiles watchfaces and renders previews.

    ``build()`` is cached by full :class:`StudioConfig` identity, so a UI that
    re-renders identical settings does zero work. :meth:`render_preview_only`
    separately re-composites the ``240x284`` PNG from an existing package so the
    simulation sliders (hour/minute/battery/HR/steps) never trigger a ``.bin``
    recompile.
    """

    def __init__(
        self,
        *,
        cache_size: int = _DEFAULT_IMAGE_CACHE_SIZE,
        preview_cache_size: int = _DEFAULT_PREVIEW_CACHE_SIZE,
    ) -> None:
        self._cache_size = max(1, int(cache_size))
        self._preview_cache_size = max(1, int(preview_cache_size))
        self._cache: OrderedDict[StudioConfig, StudioBuildResult] = OrderedDict()
        self._preview_cache: OrderedDict[tuple[StudioConfig, bytes], bytes] = OrderedDict()
        self.cache_hits = 0
        self.cache_misses = 0
        self.preview_cache_hits = 0
        self.preview_cache_misses = 0

    # -- compilation -------------------------------------------------------

    def build(self, config: StudioConfig | None = None) -> StudioBuildResult:
        """Compile ``config`` into a cached :class:`StudioBuildResult`."""
        cfg = config if config is not None else StudioConfig()

        cached = self._cache.get(cfg)
        if cached is not None:
            self.cache_hits += 1
            self._cache.move_to_end(cfg)
            return cached

        self.cache_misses += 1
        result = self._compile(cfg)
        self._cache[cfg] = result
        while len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)
        return result

    def _compile(self, config: StudioConfig) -> StudioBuildResult:
        package = self._build_package(config)
        audit = validate_package(package, raise_on_unsafe=True)

        composite = render_dynamic_composite(
            package,
            dt=config.sample_datetime(),
            hr=config.sample_hr,
            steps=config.sample_steps,
            battery_percent=config.sample_battery,
        )
        composite_png = _png_bytes(composite)
        preview_png = _png_bytes(_extract_preview_image(package))

        return StudioBuildResult(
            config=config,
            package=package,
            audit=audit,
            composite_png=composite_png,
            preview_png=preview_png,
            element_count=int(audit.element_count or 0),
            size_bytes=len(package),
            buffer_count=audit.buffer_count,
            summary_line=_summary_line(audit),
        )

    @staticmethod
    def _build_package(config: StudioConfig) -> bytes:
        """Compile only the ``0x2799`` binary for ``config`` (no rendering)."""
        dt = config.sample_datetime()

        if config.style == STYLE_DIGITAL:
            return build_digital_tech_dashboard(
                DigitalDashboardConfig(
                    accent=config.accent,
                    weekday_locale=config.locale,
                    tag=config.tag,
                    include_seconds=config.include_seconds,
                    sample_dt=dt,
                    sample_hr=config.sample_hr,
                    sample_steps=config.sample_steps,
                    sample_battery=config.sample_battery,
                )
            )

        if config.style == STYLE_DYNAMIC_ANALOG:
            # The dynamic analog dashboard uses its fixed cyan/amber hardware
            # palette; only locale/tag/sample values are style-independent knobs.
            return build_dynamic_tech_dashboard(
                DynamicDashboardConfig(
                    weekday_locale=config.locale,
                    tag=config.tag,
                    include_analog_hands=True,
                    sample_dt=dt,
                    sample_hr=config.sample_hr,
                    sample_steps=config.sample_steps,
                    sample_battery=config.sample_battery,
                )
            )

        # StudioConfig.__post_init__ already guarantees this is unreachable.
        raise ValueError(f"unknown style {config.style!r}; choose from {list(AVAILABLE_STYLES)}")

    # -- simulation preview ------------------------------------------------

    def render_preview_only(
        self,
        config: StudioConfig | None,
        package: bytes,
    ) -> bytes:
        """Re-composite the ``240x284`` PNG from ``package`` for ``config`` samples.

        Use this when only simulation sliders changed (hour, minute, second,
        day, month, battery, HR, steps): it decodes the already-compiled
        package and re-renders the composite, never recompiling the ``.bin``.
        """
        cfg = config if config is not None else StudioConfig()
        pkg = bytes(package)
        if not pkg:
            raise ValueError("package must not be empty")

        key = (cfg, hashlib.blake2b(pkg, digest_size=16).digest())
        cached = self._preview_cache.get(key)
        if cached is not None:
            self.preview_cache_hits += 1
            self._preview_cache.move_to_end(key)
            return cached

        self.preview_cache_misses += 1
        composite = render_dynamic_composite(
            pkg,
            dt=cfg.sample_datetime(),
            hr=cfg.sample_hr,
            steps=cfg.sample_steps,
            battery_percent=cfg.sample_battery,
        )
        png = _png_bytes(composite)
        self._preview_cache[key] = png
        while len(self._preview_cache) > self._preview_cache_size:
            self._preview_cache.popitem(last=False)
        return png

    # -- exports -----------------------------------------------------------

    @staticmethod
    def export_binary(result: StudioBuildResult, path: Path | str) -> Path:
        """Write the compiled ``0x2799`` binary to ``path`` and return it."""
        target = Path(path).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(result.package)
        return target

    @staticmethod
    def export_preview_png(result: StudioBuildResult, path: Path | str) -> Path:
        """Write the packed ``168x200`` preview PNG to ``path`` and return it."""
        target = Path(path).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(result.preview_png)
        return target

    # -- cache utilities ---------------------------------------------------

    def clear_cache(self) -> None:
        """Drop every cached build and preview (counters are preserved)."""
        self._cache.clear()
        self._preview_cache.clear()

    def cache_info(self) -> dict[str, int]:
        """Expose cache counters for diagnostics and UI status lines."""
        return {
            "cache_size": len(self._cache),
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "preview_cache_size": len(self._preview_cache),
            "preview_cache_hits": self.preview_cache_hits,
            "preview_cache_misses": self.preview_cache_misses,
        }
