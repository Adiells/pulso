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

Wave 2 adds the declarative :class:`watchface.blueprint.WatchfaceBlueprint`
pipeline on top of the same model:

* :meth:`WatchfaceStudioModel.build_blueprint` — validates, compiles, audits and
  renders a blueprint (``dict`` or :class:`WatchfaceBlueprint`) with its own LRU
  cache keyed by canonical JSON + background-photo ``(mtime_ns, size)`` +
  sample values.
* :meth:`WatchfaceStudioModel.render_blueprint_preview_only` — re-composites a
  ``240x284`` PNG from an already-compiled package (blinking colon simulation).
* :meth:`WatchfaceStudioModel.render_thumbnail` — fast LANCZOS-downscaled PNG
  thumbnails for the gallery grid.

Safety notes (see ``AGENTS.md``):

* Only ``image_id = 0x2799`` watchface-resource packages are ever produced.
  Compilation goes exclusively through the already-verified
  :func:`watchface.packer.pack_watchface_image` allowlist (``watchface.digital``,
  ``watchface.dynamic`` and ``watchface.blueprint`` all funnel through it), and
  every build is re-audited with ``validate_package(pkg, raise_on_unsafe=True)``.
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

    # Wave 2 declarative blueprints (built-in gallery presets included):
    bp_result = model.build_blueprint(BUILTIN_PRESETS["arch_digital"])
    thumb = model.render_thumbnail(BUILTIN_PRESETS["arch_digital"], width=96, height=114)

Nothing in this module touches Bluetooth or talks to hardware.
"""

from __future__ import annotations

import calendar
import hashlib
import io
import json
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from PIL import Image

from watchface.blueprint import (
    BlueprintValidationError,
    WatchfaceBlueprint,
    compile_blueprint,
    validate_blueprint,
)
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
    ELEM_COLON_BLINK,
    ELEM_PREVIEW,
    ELEM_STATIC,
    PREVIEW_HEIGHT,
    PREVIEW_WIDTH,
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
    "DEFAULT_BLUEPRINT_SAMPLE_DT",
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

DEFAULT_BLUEPRINT_SAMPLE_DT = datetime(2026, 12, 15, 9, 5, 12)
"""Default simulation timestamp for blueprint builds/previews (matches
:func:`watchface.blueprint.compile_blueprint`)."""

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
_DEFAULT_BLUEPRINT_CACHE_SIZE = 8
_DEFAULT_THUMBNAIL_CACHE_SIZE = 32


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


def _blueprint_preview_image(package: bytes, composite: Any) -> Any:
    """Return the packed ``0x1B`` preview, falling back to a downscaled composite.

    Blueprint packages always carry an ``ELEM_PREVIEW`` sprite; the fallback only
    guards against a hand-crafted package that omits it.
    """
    try:
        return _extract_preview_image(package)
    except InvalidPackageError:
        return composite.convert("RGB").resize(
            (PREVIEW_WIDTH, PREVIEW_HEIGHT), Image.Resampling.LANCZOS
        )


def _coerce_blueprint(blueprint: WatchfaceBlueprint | dict[str, Any]) -> WatchfaceBlueprint:
    """Accept a :class:`WatchfaceBlueprint` or its ``dict`` form."""
    if isinstance(blueprint, WatchfaceBlueprint):
        return blueprint
    if isinstance(blueprint, dict):
        return WatchfaceBlueprint.from_dict(blueprint)
    raise TypeError(
        "blueprint must be a WatchfaceBlueprint or dict, "
        f"got {type(blueprint).__name__}"
    )


def _canonical_blueprint_json(blueprint: WatchfaceBlueprint) -> str:
    """Return the canonical (sorted-key) JSON used as the blueprint cache key."""
    return json.dumps(blueprint.to_dict(), sort_keys=True)


def _blueprint_image_stat(blueprint: WatchfaceBlueprint) -> tuple[int, int] | None:
    """Return ``(mtime_ns, size)`` of ``background.image_path`` when it exists.

    Editing/replacing the background photo on disk therefore invalidates the
    blueprint build and thumbnail caches; a missing/blank path yields ``None``.
    """
    raw_path = blueprint.background.image_path
    if not raw_path:
        return None
    try:
        stat = Path(raw_path).expanduser().stat()
    except OSError:
        return None
    return (int(stat.st_mtime_ns), int(stat.st_size))


def _blueprint_locale(blueprint: WatchfaceBlueprint) -> str:
    """Pick the locale of the first ``weekday`` widget (else the default)."""
    for widget in blueprint.widgets:
        if widget.role == "weekday":
            locale = str(widget.locale).strip().lower()
            if locale in AVAILABLE_LOCALES:
                return locale
    return DEFAULT_LOCALE


def _blueprint_summary_line(name: str, audit: PackageAuditReport) -> str:
    """Build the blueprint UI status line, prefixed with the blueprint name."""
    if not audit.valid:
        hash_status = "AUDIT FAILED"
    elif audit.auth_hash_present:
        hash_status = "SHA-256 OK"
    else:
        hash_status = "SHA-256 MISSING"
    size_kb = audit.total_size / 1024.0
    return (
        f"{name} · 0x{audit.image_id:04X} · {size_kb:.1f} KB · "
        f"{audit.buffer_count} buffers · {hash_status}"
    )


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
    """Immutable artifact returned by :meth:`WatchfaceStudioModel.build`.

    ``blueprint_name`` is only set by
    :meth:`WatchfaceStudioModel.build_blueprint`; every field after
    ``summary_line`` carries a default so existing positional construction keeps
    working unchanged.
    """

    config: StudioConfig
    package: bytes
    audit: PackageAuditReport
    composite_png: bytes
    preview_png: bytes
    element_count: int
    size_bytes: int
    buffer_count: int
    summary_line: str
    blueprint_name: str | None = None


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

    Wave 2 adds :meth:`build_blueprint` (cached by canonical blueprint JSON +
    background-photo stat + sample values), :meth:`render_blueprint_preview_only`
    (cached by package hash + samples) and :meth:`render_thumbnail` (cached by
    blueprint hash + photo stat + requested size).
    """

    def __init__(
        self,
        *,
        cache_size: int = _DEFAULT_IMAGE_CACHE_SIZE,
        preview_cache_size: int = _DEFAULT_PREVIEW_CACHE_SIZE,
        blueprint_cache_size: int = _DEFAULT_BLUEPRINT_CACHE_SIZE,
        thumbnail_cache_size: int = _DEFAULT_THUMBNAIL_CACHE_SIZE,
    ) -> None:
        self._cache_size = max(1, int(cache_size))
        self._preview_cache_size = max(1, int(preview_cache_size))
        self._blueprint_cache_size = max(1, int(blueprint_cache_size))
        self._thumbnail_cache_size = max(1, int(thumbnail_cache_size))
        self._cache: OrderedDict[StudioConfig, StudioBuildResult] = OrderedDict()
        self._preview_cache: OrderedDict[tuple[StudioConfig, bytes], bytes] = OrderedDict()
        # Blueprint builds are keyed by (canonical JSON, photo (mtime_ns, size),
        # sample datetime, battery, hr, steps) so a slider move never recompiles
        # the .bin while an edited blueprint or photo always does.
        self._blueprint_cache: OrderedDict[tuple[Any, ...], StudioBuildResult] = OrderedDict()
        # Blueprint previews are keyed by (sha256(package), dt, battery, hr, steps).
        self._blueprint_preview_cache: OrderedDict[tuple[Any, ...], bytes] = OrderedDict()
        self._thumbnail_cache: OrderedDict[tuple[Any, ...], bytes] = OrderedDict()
        self.cache_hits = 0
        self.cache_misses = 0
        self.preview_cache_hits = 0
        self.preview_cache_misses = 0
        self.blueprint_cache_hits = 0
        self.blueprint_cache_misses = 0
        self.blueprint_preview_cache_hits = 0
        self.blueprint_preview_cache_misses = 0
        self.thumbnail_cache_hits = 0
        self.thumbnail_cache_misses = 0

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

    # -- declarative blueprints (Wave 2) -----------------------------------

    def build_blueprint(
        self,
        blueprint: WatchfaceBlueprint | dict[str, Any],
        *,
        sample_dt: datetime | None = None,
        sample_battery: int = 85,
        sample_hr: int = 72,
        sample_steps: int = 6420,
    ) -> StudioBuildResult:
        """Validate, compile, audit and render a declarative blueprint.

        ``blueprint`` may be a :class:`watchface.blueprint.WatchfaceBlueprint`
        or its ``dict`` form (converted through ``from_dict``). Invalid
        blueprints raise
        :class:`watchface.blueprint.BlueprintValidationError` before anything is
        compiled, and every compiled package is re-audited with
        ``validate_package(..., raise_on_unsafe=True)``.

        Results are cached by canonical blueprint JSON **plus** the background
        photo's ``(mtime_ns, size)`` **plus** the sample values, so editing the
        design or the photo recompiles while a slider move only re-renders.
        """
        bp = _coerce_blueprint(blueprint)

        errors = validate_blueprint(bp)
        if errors:
            # ``BlueprintValidationError`` joins the entries it receives, so the
            # resulting ``str(exc)`` is exactly ``"; ".join(errors)``.
            raise BlueprintValidationError(errors)

        dt = sample_dt if sample_dt is not None else DEFAULT_BLUEPRINT_SAMPLE_DT
        if not isinstance(dt, datetime):
            raise TypeError(f"sample_dt must be a datetime, got {type(dt).__name__}")
        battery = _clamp_int("sample_battery", sample_battery, 0, 100)
        hr = _clamp_int("sample_hr", sample_hr, 0, 250)
        steps = _clamp_int("sample_steps", sample_steps, 0, 99999)

        key = (
            _canonical_blueprint_json(bp),
            _blueprint_image_stat(bp),
            dt,
            battery,
            hr,
            steps,
        )
        cached = self._blueprint_cache.get(key)
        if cached is not None:
            self.blueprint_cache_hits += 1
            self._blueprint_cache.move_to_end(key)
            return cached

        self.blueprint_cache_misses += 1
        result = self._compile_blueprint(bp, dt=dt, battery=battery, hr=hr, steps=steps)
        self._blueprint_cache[key] = result
        while len(self._blueprint_cache) > self._blueprint_cache_size:
            self._blueprint_cache.popitem(last=False)
        return result

    def _compile_blueprint(
        self,
        blueprint: WatchfaceBlueprint,
        *,
        dt: datetime,
        battery: int,
        hr: int,
        steps: int,
    ) -> StudioBuildResult:
        """Compile + audit + render one already-validated blueprint."""
        package = compile_blueprint(
            blueprint,
            sample_dt=dt,
            sample_battery=battery,
            sample_hr=hr,
            sample_steps=steps,
        )
        # Never bypass the anti-brick audit (strict 0x2799 / ic_type 0x09).
        audit = validate_package(package, raise_on_unsafe=True)

        composite = render_dynamic_composite(
            package,
            dt=dt,
            hr=hr,
            steps=steps,
            battery_percent=battery,
        )
        composite_png = _png_bytes(composite)
        preview_png = _png_bytes(_blueprint_preview_image(package, composite))

        config = StudioConfig(
            style=STYLE_DIGITAL,
            accent=DEFAULT_ACCENT,
            locale=_blueprint_locale(blueprint),
            tag=sanitize_tag(blueprint.name),
            sample_hour=dt.hour,
            sample_minute=dt.minute,
            sample_second=dt.second,
            sample_day=dt.day,
            sample_month=dt.month,
            sample_weekday_year=dt.year,
            sample_battery=battery,
            sample_hr=hr,
            sample_steps=steps,
        )

        return StudioBuildResult(
            config=config,
            package=package,
            audit=audit,
            composite_png=composite_png,
            preview_png=preview_png,
            element_count=int(audit.element_count or 0),
            size_bytes=len(package),
            buffer_count=audit.buffer_count,
            summary_line=_blueprint_summary_line(blueprint.name, audit),
            blueprint_name=blueprint.name,
        )

    def render_blueprint_preview_only(
        self,
        package: bytes,
        *,
        dt: datetime | None = None,
        battery: int = 85,
        hr: int = 72,
        steps: int = 6420,
        show_colon: bool | None = None,
    ) -> bytes:
        """Re-composite the ``240x284`` PNG from a compiled blueprint package.

        The ``.bin`` is never recompiled: the package bytes are decoded and
        re-rendered for the requested simulation values. ``show_colon`` nudges
        the timestamp by one second when needed so ``dt.second`` parity matches
        the ``ELEM_COLON_BLINK`` frame the UI wants (``0`` = lit, ``1`` =
        blank). Results are cached by
        ``(sha256(package), dt, battery, hr, steps)``.
        """
        pkg = bytes(package)
        if not pkg:
            raise ValueError("package must not be empty")

        stamp = dt if dt is not None else DEFAULT_BLUEPRINT_SAMPLE_DT
        if not isinstance(stamp, datetime):
            raise TypeError(f"dt must be a datetime, got {type(stamp).__name__}")
        if show_colon is not None:
            wanted = 0 if show_colon else 1
            if stamp.second % 2 != wanted:
                # +1s always flips the parity (and rolls minutes/hours cleanly).
                stamp = stamp + timedelta(seconds=1)

        battery_value = _clamp_int("battery", battery, 0, 100)
        hr_value = _clamp_int("hr", hr, 0, 250)
        steps_value = _clamp_int("steps", steps, 0, 99999)

        key = (
            hashlib.sha256(pkg).digest(),
            stamp,
            battery_value,
            hr_value,
            steps_value,
        )
        cached = self._blueprint_preview_cache.get(key)
        if cached is not None:
            self.blueprint_preview_cache_hits += 1
            self._blueprint_preview_cache.move_to_end(key)
            return cached

        self.blueprint_preview_cache_misses += 1
        composite = render_dynamic_composite(
            pkg,
            dt=stamp,
            hr=hr_value,
            steps=steps_value,
            battery_percent=battery_value,
        )
        if show_colon is False:
            # The verified hardware colon sprite is always frame 0 in the
            # offline compositor. Simulate its blank frame by restoring the
            # corresponding pixels from the static background element.
            payload = pkg if pkg[:4] == WATCHFACE_MAGIC else pkg[REALTEK_HEADER_SIZE:]
            parsed = unpack_watchface_payload(payload)
            background = next(
                (
                    rgb565_be_to_image(element.width, element.height, element.rgb565_be)
                    for element in parsed.elements
                    if element.element_type == ELEM_STATIC
                    and (element.width, element.height) == composite.size
                ),
                None,
            )
            if background is not None:
                for element in parsed.elements:
                    if element.element_type == ELEM_COLON_BLINK:
                        box = (
                            element.x,
                            element.y,
                            element.x + element.width,
                            element.y + element.height,
                        )
                        composite.paste(background.crop(box), (element.x, element.y))
        png = _png_bytes(composite)
        self._blueprint_preview_cache[key] = png
        while len(self._blueprint_preview_cache) > self._preview_cache_size:
            self._blueprint_preview_cache.popitem(last=False)
        return png

    def render_thumbnail(
        self,
        blueprint: WatchfaceBlueprint | dict[str, Any],
        *,
        width: int = 96,
        height: int = 114,
    ) -> bytes:
        """Return a LANCZOS-downscaled PNG thumbnail of a blueprint composite.

        Compilation reuses the blueprint build cache, and the downscaled PNG is
        cached by ``(canonical blueprint hash, photo stat, width, height)`` so a
        gallery grid can paint dozens of tiles without recompiling.
        """
        bp = _coerce_blueprint(blueprint)
        target_w = max(1, int(width))
        target_h = max(1, int(height))

        canonical = _canonical_blueprint_json(bp)
        key = (
            hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
            _blueprint_image_stat(bp),
            target_w,
            target_h,
        )
        cached = self._thumbnail_cache.get(key)
        if cached is not None:
            self.thumbnail_cache_hits += 1
            self._thumbnail_cache.move_to_end(key)
            return cached

        self.thumbnail_cache_misses += 1
        composite_png = self.build_blueprint(bp).composite_png
        with Image.open(io.BytesIO(composite_png)) as image:
            thumb = image.convert("RGB").resize(
                (target_w, target_h), Image.Resampling.LANCZOS
            )
            png = _png_bytes(thumb)

        self._thumbnail_cache[key] = png
        while len(self._thumbnail_cache) > self._thumbnail_cache_size:
            self._thumbnail_cache.popitem(last=False)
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
        """Drop every cached build, preview and thumbnail (counters are preserved)."""
        self._cache.clear()
        self._preview_cache.clear()
        self._blueprint_cache.clear()
        self._blueprint_preview_cache.clear()
        self._thumbnail_cache.clear()

    def cache_info(self) -> dict[str, int]:
        """Expose cache counters for diagnostics and UI status lines."""
        return {
            "cache_size": len(self._cache),
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "preview_cache_size": len(self._preview_cache),
            "preview_cache_hits": self.preview_cache_hits,
            "preview_cache_misses": self.preview_cache_misses,
            "blueprint_cache_size": len(self._blueprint_cache),
            "blueprint_cache_hits": self.blueprint_cache_hits,
            "blueprint_cache_misses": self.blueprint_cache_misses,
            "blueprint_preview_cache_size": len(self._blueprint_preview_cache),
            "blueprint_preview_cache_hits": self.blueprint_preview_cache_hits,
            "blueprint_preview_cache_misses": self.blueprint_preview_cache_misses,
            "thumbnail_cache_size": len(self._thumbnail_cache),
            "thumbnail_cache_hits": self.thumbnail_cache_hits,
            "thumbnail_cache_misses": self.thumbnail_cache_misses,
        }
