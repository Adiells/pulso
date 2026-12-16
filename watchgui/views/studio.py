"""Pulso Watchface Studio: AMOLED bezel preview, gallery strip and 3 design modes.

The Studio edits a declarative ``WatchfaceBlueprint`` (as a plain ``dict``) and
compiles it into a ``0x2799`` Realtek package off the UI thread:

* **Gallery & Presets** - the 5 built-in presets and user-saved designs
  (:class:`watchgui.design_gallery.DesignGallery`), save / duplicate / delete /
  import / export.
* **Visual Editor & Photo** - background, photo, colours, accent palettes and a
  per-widget inspector with live ``validate_blueprint`` feedback.
* **Gemini AI Studio** - in-app Gemini generation (API key in Preferences) and a
  key-free English Web Prompt Builder (copy prompt / paste JSON back).

Safety (see ``AGENTS.md``): only ``image_id = 0x2799`` packages are ever built,
every package is re-audited with ``validate_package(..., raise_on_unsafe=True)``,
live DFU keeps the explicit confirmation dialog, ``confirm_image_id=0x2799`` and
the mandatory ``watchd`` pause. Network, compilation and DFU work always run in
background daemon threads; widgets are only touched from the GTK main thread.
"""

from __future__ import annotations

import colorsys
import copy
import io
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from watchface.blueprint import (
    ROLES,
    WatchfaceBlueprint,
    compile_blueprint,
    compute_widget_boxes,
)
from watchface.blueprint import validate_blueprint as _validate_blueprint_obj
from watchface.packer import (
    ALLOWED_IC_TYPE,
    ALLOWED_IMAGE_ID,
    validate_package,
)
from watchgui.ai_designer import (
    AIDesignerError,
    DEFAULT_BLUEPRINT_MODEL,
    DEFAULT_IMAGE_MODEL,
    GeminiWatchfaceDesigner,
    build_web_blueprint_prompt,
    build_web_image_prompt,
    extract_json_object,
)
from watchgui.client import WatchdClient
from watchgui.design_gallery import (
    BUILTIN_PRESET_ORDER,
    DesignGallery,
    default_widget,
    get_builtin_preset,
    slugify,
)
from watchgui.dfu_worker import DFUJobResult, DFUProgressEvent, DFUWorker
from watchgui.secrets_store import SecretStore
from watchgui.studio_model import WatchfaceStudioModel
from watchgui.views.preferences import present_preferences, redact_secret

__all__ = [
    "ACCENT_PALETTES",
    "AI_INSPIRATION_CHIPS",
    "BlueprintBuild",
    "StudioView",
    "apply_accent",
    "normalize_blueprint",
    "render_colon_frames",
    "validate_blueprint_dict",
]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

BACKGROUND_MODES: tuple[str, ...] = ("solid", "gradient", "grid", "image")
FONT_WEIGHTS: tuple[str, ...] = ("light", "regular", "medium", "bold")
COLON_STYLES: tuple[str, ...] = ("square", "round")
LOCALES: tuple[str, ...] = ("pt", "en")
MAX_DARKEN = 0.85

#: Accent name -> (bright, dark) hex colours.
ACCENT_PALETTES: dict[str, tuple[str, str]] = {
    "cyan": ("#00E5FF", "#0096A8"),
    "manjaro": ("#35BF5C", "#1A7638"),
    "amber": ("#FFB300", "#A87000"),
    "mono": ("#F4F8FF", "#8B95A5"),
}

AI_INSPIRATION_CHIPS: tuple[str, ...] = (
    "Cyberpunk neon rain",
    "Minimal Swiss mono",
    "Manjaro terminal",
    "Retro Casio amber",
)

_AI_LOCALE_LABELS: tuple[str, ...] = (
    "Português (SEG..DOM)",
    "English (MON..SUN)",
)

ROLE_LABELS: dict[str, str] = {
    "hour_tens": "Hour · tens",
    "hour_units": "Hour · units",
    "minute_tens": "Minute · tens",
    "minute_units": "Minute · units",
    "colon_blink": "Colon ( : )",
    "second_tens": "Second · tens",
    "second_units": "Second · units",
    "battery": "Battery %",
    "weekday": "Weekday",
    "day": "Day of month",
    "month": "Month",
    "heart_rate": "Heart rate (BPM)",
    "steps": "Steps",
}

#: ``role -> (w, h, font_size)`` used when (re-)adding an optional widget.
_ROLE_DEFAULTS: dict[str, tuple[int, int, int]] = {
    "hour_tens": (38, 58, 58),
    "hour_units": (38, 58, 58),
    "minute_tens": (38, 58, 58),
    "minute_units": (38, 58, 58),
    "colon_blink": (18, 58, 58),
    "second_tens": (10, 14, 13),
    "second_units": (10, 14, 13),
    "battery": (9, 14, 13),
    "weekday": (28, 14, 12),
    "day": (9, 14, 13),
    "month": (9, 14, 13),
    "heart_rate": (9, 14, 13),
    "steps": (8, 14, 13),
}

_SIM_DATE = (2026, 12, 15)
_SIM_SECOND = 12

#: Real schema hint. ``ai_designer`` ships an older ``type``-based schema in its
#: base prompt; this block supersedes it so the model emits compilable roles.
_SCHEMA_HINT = (
    "\n\nIMPORTANT - the widget schema above is outdated. Ignore it and return EXACTLY one raw JSON "
    "object with this schema (no Markdown, no commentary):\n"
    '{"schema_version":1,"name":"Short design name","description":"One sentence",'
    '"background":{"type":"solid|gradient|grid","color_top":"#RRGGBB","color_bottom":"#RRGGBB",'
    '"grid_color":"#RRGGBB","grid_step":16,"image_path":null,"image_darken":0.45,'
    '"brackets_color":"#RRGGBB"},'
    '"shapes":[{"kind":"line|rect|rounded_rect|circle|text","x0":0,"y0":0,"x1":0,"y1":0,'
    '"color":"#RRGGBB","fill":null,"border":null,"width":1,"radius":6,"chamfer":8,"text":"",'
    '"font_size":10,"font_weight":"regular","icon_name":"","segments":10,"lit_segments":0}],'
    '"widgets":[{"role":"hour_tens|hour_units|colon_blink|minute_tens|minute_units|second_tens|'
    'second_units|battery|weekday|day|month|heart_rate|steps","x":0,"y":0,"w":38,"h":58,'
    '"font_size":58,"font_weight":"light|regular|medium|bold","color":"#RRGGBB",'
    '"outline_color":null,"fill_color":null,"colon_style":"square|round","locale":"pt"}]}\n'
    "Rules: use each widget role at most once; hour_tens, hour_units, colon_blink, minute_tens and "
    "minute_units form the clock. w and h are the size of ONE digit cell in pixels. A widget's "
    "effective bounding-box width is w x multiplier (2 for day and month, 3 for battery and "
    "heart_rate, 5 for steps, 1 otherwise). All boxes must lie inside 240x284, must not overlap "
    "(touching edges are fine) and at most 14 widgets are allowed. Use background type solid, "
    "gradient or grid only (never image). Every colour is #RRGGBB."
)

# ---------------------------------------------------------------------------
# Pure helpers (no GTK widgets)
# ---------------------------------------------------------------------------


def normalize_blueprint(bp: dict[str, Any]) -> dict[str, Any]:
    """Return ``bp`` completed with schema defaults (deep copy, never mutates).

    Raises :class:`ValueError` when the structure cannot be mapped onto
    :class:`WatchfaceBlueprint` (unknown keys, wrong container types...).
    """
    if not isinstance(bp, dict):
        raise ValueError("blueprint must be a JSON object")
    try:
        return WatchfaceBlueprint.from_dict(copy.deepcopy(bp)).to_dict()
    except (TypeError, KeyError, AttributeError, ValueError) as exc:
        raise ValueError(f"invalid blueprint structure: {exc}") from None


def validate_blueprint_dict(bp: dict[str, Any]) -> list[str]:
    """Validate a blueprint ``dict`` with the compiler's own rules.

    Signature matches ``GeminiWatchfaceDesigner``'s ``validator`` callback
    (``dict -> list[str]``). Never raises.
    """
    try:
        normalized = normalize_blueprint(bp)
        obj = WatchfaceBlueprint.from_dict(normalized)
    except Exception as exc:  # noqa: BLE001 - surfaced as a validation error
        return [str(exc)]
    errors = list(_validate_blueprint_obj(obj))
    background = obj.background
    if background.type == "image":
        if not background.image_path:
            errors.append("background type 'image' needs a photo - use Choose Photo")
        elif not Path(background.image_path).expanduser().is_file():
            errors.append(f"background photo not found: {background.image_path}")
    return errors


def _hex_to_rgb(value: str) -> tuple[int, int, int]:
    return (int(value[1:3], 16), int(value[3:5], 16), int(value[5:7], 16))


def _is_hex(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 7 or value[0] != "#":
        return False
    try:
        int(value[1:], 16)
    except ValueError:
        return False
    return True


def _retint(value: Any, bright: str, dark: str) -> Any:
    """Map a *chromatic* colour onto the accent palette; neutrals are kept."""
    if not _is_hex(value):
        return value
    r, g, b = _hex_to_rgb(value)
    _h, sat, val = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
    if sat < 0.35 or val < 0.25:
        return value
    return bright if val >= 0.65 else dark


def apply_accent(bp: dict[str, Any], accent: str) -> dict[str, Any]:
    """Return a copy of ``bp`` with its chromatic colours swapped to ``accent``."""
    if accent not in ACCENT_PALETTES:
        raise ValueError(f"unknown accent {accent!r}")
    bright, dark = ACCENT_PALETTES[accent]
    out = copy.deepcopy(bp)
    background = out.get("background", {})
    background["brackets_color"] = dark
    for shape in out.get("shapes", []):
        for key in ("color", "fill", "border"):
            if shape.get(key) is not None:
                shape[key] = _retint(shape[key], bright, dark)
    for widget in out.get("widgets", []):
        for key in ("color", "outline_color", "fill_color"):
            if widget.get(key) is not None:
                widget[key] = _retint(widget[key], bright, dark)
    return out


def _png_bytes(image: Any) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


@dataclass(frozen=True)
class _Sim:
    """Simulation values for the live preview."""

    hour: int = 9
    minute: int = 5
    battery: int = 85
    hr: int = 72
    steps: int = 6420

    def dt(self) -> datetime:
        return datetime(*_SIM_DATE, self.hour, self.minute, _SIM_SECOND)


@dataclass(frozen=True)
class BlueprintBuild:
    """Compiled + audited blueprint artifact consumed by the Studio view."""

    package: bytes
    audit: Any
    summary_line: str
    size_bytes: int
    buffer_count: int
    name: str


def _summary(audit: Any) -> str:
    verdict = "VALID" if audit.valid and not audit.warnings else "CHECK"
    return (
        f"0x{audit.image_id:04X} · {audit.total_size / 1024.0:.1f} KB · "
        f"{audit.buffer_count} buffers · {verdict}"
    )


def build_blueprint_package(
    model: WatchfaceStudioModel | None, bp: dict[str, Any], sim: _Sim
) -> BlueprintBuild:
    """Compile ``bp`` using ``model.build_blueprint`` when present, else directly.

    Either way the resulting package is re-audited with
    ``validate_package(..., raise_on_unsafe=True)``.
    """
    package: bytes | None = None
    builder = getattr(model, "build_blueprint", None)
    if callable(builder):
        try:
            result = builder(
                bp,
                sample_dt=sim.dt(),
                sample_battery=sim.battery,
                sample_hr=sim.hr,
                sample_steps=sim.steps,
            )
            package = bytes(result.package)
        except Exception:  # noqa: BLE001 - fall back to the direct compiler
            package = None
    if package is None:
        obj = WatchfaceBlueprint.from_dict(copy.deepcopy(bp))
        package = compile_blueprint(
            obj,
            sample_dt=sim.dt(),
            sample_battery=sim.battery,
            sample_hr=sim.hr,
            sample_steps=sim.steps,
        )
    audit = validate_package(package, raise_on_unsafe=True)
    return BlueprintBuild(
        package=package,
        audit=audit,
        summary_line=_summary(audit),
        size_bytes=len(package),
        buffer_count=int(audit.buffer_count),
        name=str(bp.get("name", "Design")),
    )


def render_colon_frames(
    package: bytes,
    sim: _Sim,
    model: WatchfaceStudioModel | None = None,
) -> tuple[bytes, bytes]:
    """Render ``(colon_lit_png, colon_blank_png)`` for ``package`` at ``sim``.

    The ``.bin`` is never recompiled: the package is decoded and composited.
    ``WatchfaceStudioModel`` owns both renders and restores the static pixels
    for the simulated blank colon frame.
    """
    pkg = bytes(package)
    # A fallback model keeps this pure helper compatible for callers without
    # a view-owned model while preserving one preview implementation.
    renderer = model if model is not None else WatchfaceStudioModel()
    common = {
        "dt": sim.dt(),
        "battery": sim.battery,
        "hr": sim.hr,
        "steps": sim.steps,
    }
    return (
        renderer.render_blueprint_preview_only(pkg, **common, show_colon=True),
        renderer.render_blueprint_preview_only(pkg, **common, show_colon=False),
    )


def render_thumbnail_png(
    model: WatchfaceStudioModel | None, bp: dict[str, Any], width: int, height: int
) -> bytes:
    """Thumbnail PNG via ``model.render_thumbnail`` or a direct compile fallback."""
    renderer = getattr(model, "render_thumbnail", None)
    if callable(renderer):
        try:
            return bytes(renderer(bp, width=width, height=height))
        except Exception:  # noqa: BLE001 - fall back
            pass
    from PIL import Image  # noqa: PLC0415

    build = build_blueprint_package(None, bp, _Sim())
    lit, _blank = render_colon_frames(build.package, _Sim())
    image = Image.open(io.BytesIO(lit)).convert("RGB")
    return _png_bytes(image.resize((width, height), Image.Resampling.LANCZOS))


def _run_in_thread(
    work: Callable[[], Any],
    done: Callable[[Any, Exception | None], None],
    alive: Callable[[], bool],
    name: str = "pulso-studio",
) -> None:
    """Run ``work`` in a daemon thread and deliver ``done`` on the GTK thread."""

    def _target() -> None:
        try:
            result, error = work(), None
        except Exception as exc:  # noqa: BLE001
            result, error = None, exc

        def _deliver() -> bool:
            if alive():
                done(result, error)
            return False

        GLib.idle_add(_deliver)

    threading.Thread(target=_target, name=name, daemon=True).start()


def _rgba_from_hex(value: str) -> Gdk.RGBA:
    rgba = Gdk.RGBA()
    if not rgba.parse(value):
        rgba.parse("#000000")
    return rgba


def _hex_from_rgba(rgba: Gdk.RGBA) -> str:
    return "#{:02X}{:02X}{:02X}".format(
        round(max(0.0, min(1.0, rgba.red)) * 255),
        round(max(0.0, min(1.0, rgba.green)) * 255),
        round(max(0.0, min(1.0, rgba.blue)) * 255),
    )


def _find_free_spot(bp: dict[str, Any], role: str, w: int, h: int) -> tuple[int, int]:
    """Find a non-overlapping top-left corner for a new ``role`` widget."""
    mult = ROLES.get(role, (0, 1, 0))[1]
    total_w = w * mult
    boxes = []
    for widget in bp.get("widgets", []):
        m = ROLES.get(widget.get("role"), (0, 1, 0))[1]
        boxes.append(
            (widget["x"], widget["y"], widget["x"] + widget["w"] * m, widget["y"] + widget["h"])
        )
    for y in range(0, 284 - h + 1, 4):
        for x in range(0, 240 - total_w + 1, 4):
            if all(
                not (x < bx1 and bx0 < x + total_w and y < by1 and by0 < y + h)
                for bx0, by0, bx1, by1 in boxes
            ):
                return x, y
    return 0, 0


# ---------------------------------------------------------------------------
# View
# ---------------------------------------------------------------------------


class StudioView(Gtk.ScrolledWindow):
    """Pulso Watchface Studio with a gallery strip and three design modes."""

    def __init__(
        self,
        model: WatchfaceStudioModel,
        dfu_worker: DFUWorker,
        client: WatchdClient,
        *,
        on_toast: Callable[[str], None] | None = None,
        secret_store: SecretStore | None = None,
        gallery: DesignGallery | None = None,
    ) -> None:
        super().__init__()
        self._model = model
        self._dfu_worker = dfu_worker
        self._client = client
        self._on_toast = on_toast
        self._store = secret_store if secret_store is not None else SecretStore()
        self._gallery = gallery if gallery is not None else DesignGallery()

        # Single worker serializes WatchfaceStudioModel cache mutations off the UI thread.
        self._render_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="watchface-studio"
        )
        self._destroyed = False
        self._syncing = 0

        # Current design state
        self._bp: dict[str, Any] = {}
        self._origin = "builtin"  # builtin | saved | ai | imported | pasted
        self._slug: str | None = None
        self._hidden: dict[str, dict[str, Any]] = {}
        self._insp_role = "hour_tens"
        self._sim = _Sim()

        # Build / preview pipeline state
        self._build_generation = 0
        self._frames_generation = 0
        self._build_debounce_id: int | None = None
        self._frames_debounce_id: int | None = None
        self._current_build: BlueprintBuild | None = None
        self._frame_textures: dict[bool, Gdk.Texture] = {}
        self._frame_png_lit: bytes | None = None
        self._colon_lit = True
        self._colon_timer_id: int | None = None
        self._validation_errors: list[str] = []

        # Gallery state
        self._card_buttons: dict[tuple[str, str], Gtk.Button] = {}
        self._thumb_textures: dict[str, Gdk.Texture] = {}
        self._saved_designs: list[tuple[str, dict[str, Any]]] = []

        # AI state
        self._ai_busy = False
        self._has_api_key = False

        self.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.set_vexpand(True)
        self.set_hexpand(True)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(1180)
        clamp.set_tightening_threshold(860)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        root.set_margin_top(16)
        root.set_margin_bottom(24)
        root.set_margin_start(18)
        root.set_margin_end(18)

        root.append(self._build_gallery_strip())

        columns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=24)
        columns.append(self._build_stage_column())
        columns.append(self._build_modes_column())
        root.append(columns)

        clamp.set_child(root)
        self.set_child(clamp)

        # Initial design: first built-in preset, compiled immediately.
        self._load_blueprint(
            get_builtin_preset(BUILTIN_PRESET_ORDER[0]),
            origin="builtin",
            slug=BUILTIN_PRESET_ORDER[0],
            build_now=True,
        )
        self._rebuild_gallery_strip()
        self.refresh_ai_state()
        self._colon_timer_id = GLib.timeout_add(1000, self._on_colon_tick)

    # ======================================================================
    # Small helpers
    # ======================================================================

    def _toast(self, message: str) -> None:
        if self._on_toast is not None and not self._destroyed:
            self._on_toast(message)

    def _alive(self) -> bool:
        return not self._destroyed

    def _parent_window(self) -> Gtk.Window | None:
        root = self.get_root()
        return root if isinstance(root, Gtk.Window) else None

    def open_preferences(self) -> None:
        """Present the Pulso preferences dialog (API key / models)."""
        present_preferences(self, self._store, on_changed=self.refresh_ai_state)

    @staticmethod
    def _combo_row(title: str, labels: list[str], handler: Callable[..., None]) -> Adw.ComboRow:
        row = Adw.ComboRow()
        row.set_title(title)
        row.set_model(Gtk.StringList.new(labels))
        row.connect("notify::selected", handler)
        return row

    @staticmethod
    def _spin_row(
        title: str, lo: int, hi: int, handler: Callable[..., None]
    ) -> Adw.SpinRow:
        row = Adw.SpinRow.new_with_range(lo, hi, 1)
        row.set_title(title)
        row.connect("notify::value", handler)
        return row

    @staticmethod
    def _scale_row(
        title: str,
        lo: float,
        hi: float,
        step: float,
        value: float,
        handler: Callable[..., None],
        digits: int = 0,
        scale_width: int = 135,
    ) -> tuple[Adw.ActionRow, Gtk.Scale]:
        scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, lo, hi, step)
        scale.set_draw_value(True)
        scale.set_value_pos(Gtk.PositionType.RIGHT)
        scale.set_digits(digits)
        scale.set_value(value)
        scale.set_hexpand(False)
        scale.set_size_request(scale_width, -1)
        scale.set_valign(Gtk.Align.CENTER)
        scale.connect("value-changed", handler)
        row = Adw.ActionRow()
        row.set_title(title)
        row.add_suffix(scale)
        return row, scale

    def _color_row(
        self, title: str, handler: Callable[[str], None]
    ) -> tuple[Adw.ActionRow, Callable[[str], None]]:
        """Row with a :class:`Gtk.ColorDialogButton` and a hex readout."""
        dialog = Gtk.ColorDialog()
        dialog.set_with_alpha(False)
        dialog.set_title(title)
        button = Gtk.ColorDialogButton.new(dialog)
        button.set_valign(Gtk.Align.CENTER)
        hex_label = Gtk.Label(label="#000000")
        hex_label.add_css_class("mono-value")
        hex_label.add_css_class("dim-label")
        hex_label.set_valign(Gtk.Align.CENTER)

        def _on_rgba(*_args: Any) -> None:
            if self._syncing:
                return
            value = _hex_from_rgba(button.get_rgba())
            hex_label.set_label(value)
            handler(value)

        button.connect("notify::rgba", _on_rgba)

        def _set(value: str) -> None:
            self._syncing += 1
            try:
                button.set_rgba(_rgba_from_hex(value))
                hex_label.set_label(value.upper())
            finally:
                self._syncing -= 1

        row = Adw.ActionRow()
        row.set_title(title)
        row.add_suffix(hex_label)
        row.add_suffix(button)
        return row, _set

    def _present_alert(
        self,
        heading: str,
        body: str,
        responses: list[tuple[str, str, Any]],
        default: str,
        close: str,
        on_response: Callable[[str], None],
        extra_child: Gtk.Widget | None = None,
    ) -> None:
        parent = self._parent_window()
        if hasattr(Adw, "AlertDialog"):
            dialog = Adw.AlertDialog(heading=heading, body=body)
            for rid, label, appearance in responses:
                dialog.add_response(rid, label)
                if appearance is not None:
                    dialog.set_response_appearance(rid, appearance)
            dialog.set_default_response(default)
            dialog.set_close_response(close)
            if extra_child is not None:
                dialog.set_extra_child(extra_child)

            def _chosen(dlg: Adw.AlertDialog, result: Gio.AsyncResult) -> None:
                try:
                    choice = dlg.choose_finish(result)
                except GLib.Error:
                    return
                on_response(choice)

            dialog.choose(parent, None, _chosen)
            return

        dialog = Adw.MessageDialog(transient_for=parent, heading=heading, body=body)  # pragma: no cover
        for rid, label, appearance in responses:  # pragma: no cover
            dialog.add_response(rid, label)
            if appearance is not None:
                dialog.set_response_appearance(rid, appearance)
        dialog.set_default_response(default)  # pragma: no cover
        dialog.set_close_response(close)  # pragma: no cover
        if extra_child is not None:  # pragma: no cover
            dialog.set_extra_child(extra_child)
        dialog.connect("response", lambda _d, rid: on_response(rid))  # pragma: no cover
        dialog.present()  # pragma: no cover

    # ======================================================================
    # Gallery strip
    # ======================================================================

    def _build_gallery_strip(self) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title = Gtk.Label(label="Designs")
        title.add_css_class("heading")
        title.set_halign(Gtk.Align.START)
        header.append(title)
        hint = Gtk.Label(label="5 built-in presets + your saved designs")
        hint.add_css_class("dim-label")
        hint.add_css_class("caption")
        hint.set_ellipsize(Pango.EllipsizeMode.END)
        hint.set_hexpand(True)
        hint.set_xalign(0.0)
        header.append(hint)
        box.append(header)

        self._strip_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._strip_box.set_margin_bottom(6)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        scroller.set_propagate_natural_height(True)
        scroller.set_child(self._strip_box)
        box.append(scroller)
        return box

    def _make_card(self, key: tuple[str, str], bp: dict[str, Any], tag: str) -> Gtk.Button:
        button = Gtk.Button()
        button.add_css_class("gallery-card")
        button.set_tooltip_text(str(bp.get("description") or bp.get("name") or key[1]))

        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        picture = Gtk.Picture()
        picture.add_css_class("gallery-thumb")
        picture.set_overflow(Gtk.Overflow.HIDDEN)
        picture.set_size_request(96, 114)
        picture.set_halign(Gtk.Align.CENTER)
        picture.set_can_shrink(False)
        picture.set_content_fit(Gtk.ContentFit.FILL)
        inner.append(picture)

        name = Gtk.Label(label=str(bp.get("name", key[1])))
        name.set_ellipsize(Pango.EllipsizeMode.END)
        name.set_max_width_chars(12)
        name.set_width_chars(10)
        name.set_justify(Gtk.Justification.CENTER)
        name.add_css_class("caption-heading")
        inner.append(name)

        badge = Gtk.Label(label=tag)
        badge.set_ellipsize(Pango.EllipsizeMode.END)
        badge.set_max_width_chars(12)
        badge.add_css_class("caption")
        badge.add_css_class("dim-label")
        inner.append(badge)

        button.set_child(inner)
        button.connect("clicked", self._on_card_clicked, key)

        cache_key = json.dumps(bp, sort_keys=True)
        texture = self._thumb_textures.get(cache_key)
        if texture is not None:
            picture.set_paintable(texture)
        else:
            self._submit_thumbnail(picture, cache_key, copy.deepcopy(bp))
        return button

    def _submit_thumbnail(self, picture: Gtk.Picture, cache_key: str, bp: dict[str, Any]) -> None:
        model = self._model

        def _worker() -> None:
            try:
                png = render_thumbnail_png(model, bp, 96, 114)
                error: Exception | None = None
            except Exception as exc:  # noqa: BLE001
                png, error = None, exc
            GLib.idle_add(self._on_thumbnail_ready, picture, cache_key, png, error)

        try:
            self._render_executor.submit(_worker)
        except RuntimeError:  # executor already shut down
            pass

    def _on_thumbnail_ready(
        self, picture: Gtk.Picture, cache_key: str, png: bytes | None, error: Exception | None
    ) -> bool:
        if self._destroyed or error is not None or png is None:
            return False
        texture = Gdk.Texture.new_from_bytes(GLib.Bytes.new(png))
        self._thumb_textures[cache_key] = texture
        picture.set_paintable(texture)
        return False

    def _rebuild_gallery_strip(self) -> None:
        """Re-populate the strip (built-ins immediately, saved designs off-thread)."""
        gallery = self._gallery

        def _done(saved: list[tuple[str, dict[str, Any]]] | None, error: Exception | None) -> None:
            self._saved_designs = list(saved or []) if error is None else []
            self._populate_strip()

        _run_in_thread(gallery.list_saved, _done, self._alive)

    def _populate_strip(self) -> None:
        child = self._strip_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._strip_box.remove(child)
            child = nxt
        self._card_buttons.clear()

        for slug in BUILTIN_PRESET_ORDER:
            bp = get_builtin_preset(slug)
            key = ("builtin", slug)
            card = self._make_card(key, bp, "Preset")
            self._card_buttons[key] = card
            self._strip_box.append(card)
        for slug, bp in self._saved_designs:
            key = ("saved", slug)
            card = self._make_card(key, bp, "Saved")
            self._card_buttons[key] = card
            self._strip_box.append(card)
        self._update_card_selection()

    def _update_card_selection(self) -> None:
        current = (self._origin_kind(), self._slug or "")
        for key, button in self._card_buttons.items():
            if key == current:
                button.add_css_class("selected")
            else:
                button.remove_css_class("selected")

    def _origin_kind(self) -> str:
        return self._origin if self._origin in ("builtin", "saved") else ""

    def _on_card_clicked(self, _btn: Gtk.Button, key: tuple[str, str]) -> None:
        kind, slug = key
        try:
            if kind == "builtin":
                bp = get_builtin_preset(slug)
            else:
                bp = self._gallery.load(slug)
        except (KeyError, FileNotFoundError, ValueError, OSError) as exc:
            self._toast(f"Could not load design: {exc}")
            return
        self._load_blueprint(bp, origin=kind, slug=slug, build_now=True)

    # ======================================================================
    # Preview stage (left column)
    # ======================================================================

    def _build_stage_column(self) -> Gtk.Box:
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        col.set_valign(Gtk.Align.START)
        col.set_hexpand(False)
        col.set_size_request(330, -1)

        # Bezel + crown
        watch = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        watch.set_halign(Gtk.Align.CENTER)

        bezel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        bezel.add_css_class("watch-bezel")
        screen = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        screen.add_css_class("watch-screen")
        screen.set_overflow(Gtk.Overflow.HIDDEN)  # clip the picture to the rounded corners
        self._picture = Gtk.Picture()
        self._picture.set_size_request(240, 284)
        self._picture.set_can_shrink(False)
        self._picture.set_content_fit(Gtk.ContentFit.FILL)
        screen.append(self._picture)
        bezel.append(screen)
        watch.append(bezel)

        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=22)
        side.set_valign(Gtk.Align.CENTER)
        crown = Gtk.Box()
        crown.add_css_class("watch-crown")
        crown.set_size_request(8, 40)
        button = Gtk.Box()
        button.add_css_class("watch-side-button")
        button.set_size_request(6, 26)
        side.append(crown)
        side.append(button)
        watch.append(side)
        col.append(watch)

        self._audit_badge_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self._audit_badge_box.set_halign(Gtk.Align.CENTER)
        self._audit_badge_box.set_valign(Gtk.Align.CENTER)
        self._audit_badge_box.add_css_class("audit-badge-ok")
        self._audit_badge = Gtk.Label(label="Compiling 0x2799…")
        self._audit_badge.set_halign(Gtk.Align.CENTER)
        self._audit_badge.set_valign(Gtk.Align.CENTER)
        self._audit_badge.set_wrap(True)
        self._audit_badge.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self._audit_badge.set_justify(Gtk.Justification.CENTER)
        self._audit_badge.set_max_width_chars(38)
        self._audit_badge_box.append(self._audit_badge)
        col.append(self._audit_badge_box)

        self._stage_validation_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._stage_validation_box.add_css_class("validation-warning")
        self._stage_validation_box.set_visible(False)
        self._stage_validation = Gtk.Label(label="")
        self._stage_validation.set_wrap(True)
        self._stage_validation.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self._stage_validation.set_max_width_chars(34)
        self._stage_validation.set_xalign(0.0)
        self._stage_validation_box.append(self._stage_validation)
        col.append(self._stage_validation_box)

        caption = Gtk.Label(label="240×284 AMOLED · Slot 0x2799 · RTL8762D")
        caption.set_halign(Gtk.Align.CENTER)
        caption.set_wrap(True)
        caption.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        caption.set_justify(Gtk.Justification.CENTER)
        caption.set_max_width_chars(38)
        caption.add_css_class("dim-label")
        caption.add_css_class("caption")
        col.append(caption)

        col.append(self._build_simulator_group())
        col.append(self._build_actions_group())
        return col

    def _build_simulator_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()

        expander = Adw.ExpanderRow()
        expander.set_title("Preview Simulator")
        expander.set_subtitle("Live time / battery / BPM / steps without recompiling the .bin")

        self._blink_row = Adw.SwitchRow()
        self._blink_row.set_title("Blink ':' simulation")
        self._blink_row.set_subtitle("Toggles the colon every second, like the watch")
        self._blink_row.set_active(True)
        self._blink_row.connect("notify::active", self._on_blink_toggled)
        expander.add_row(self._blink_row)

        row, self._sim_hour = self._scale_row("Hour", 0, 23, 1, self._sim.hour, self._on_sim_changed)
        expander.add_row(row)
        row, self._sim_minute = self._scale_row(
            "Minute", 0, 59, 1, self._sim.minute, self._on_sim_changed
        )
        expander.add_row(row)
        row, self._sim_battery = self._scale_row(
            "Battery (%)", 0, 100, 1, self._sim.battery, self._on_sim_changed
        )
        expander.add_row(row)
        row, self._sim_bpm = self._scale_row(
            "Heart rate (BPM)", 40, 180, 1, self._sim.hr, self._on_sim_changed
        )
        expander.add_row(row)
        row, self._sim_steps = self._scale_row(
            "Steps", 0, 30000, 100, self._sim.steps, self._on_sim_changed
        )
        expander.add_row(row)

        group.add(expander)
        return group

    def _build_actions_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        group.set_title("Export &amp; Safe DFU Upload")
        group.set_description("Anti-brick allowlist: ic_type=0x09 (RTL8762D), image_id=0x2799 only")

        export_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        export_box.set_homogeneous(True)
        export_box.set_margin_top(4)

        self._export_bin_btn = Gtk.Button(label="Export .bin")
        self._export_bin_btn.set_tooltip_text("Save compiled 0x2799 Realtek package")
        self._export_bin_btn.connect("clicked", self._on_export_bin_clicked)
        export_box.append(self._export_bin_btn)

        self._export_png_btn = Gtk.Button(label="Export .png")
        self._export_png_btn.set_tooltip_text("Save rendered 240×284 preview PNG")
        self._export_png_btn.connect("clicked", self._on_export_png_clicked)
        export_box.append(self._export_png_btn)
        group.add(export_box)

        dfu_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        dfu_box.set_margin_top(10)

        self._dry_run_btn = Gtk.Button(label="Dry-Run (Verify)")
        self._dry_run_btn.set_hexpand(True)
        self._dry_run_btn.set_tooltip_text(
            "Run full offline DFU chunking, AES encryption & checksum verification (0 BLE writes)"
        )
        self._dry_run_btn.connect("clicked", self._on_dry_run_clicked)
        dfu_box.append(self._dry_run_btn)

        self._flash_btn = Gtk.Button(label="Flash to Watch (0x2799)")
        self._flash_btn.add_css_class("suggested-action")
        self._flash_btn.set_hexpand(True)
        self._flash_btn.set_tooltip_text("Upload watchface to slot 0x2799 with anti-brick confirmation")
        self._flash_btn.connect("clicked", self._on_flash_clicked)
        dfu_box.append(self._flash_btn)
        group.add(dfu_box)

        prog_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        prog_box.set_margin_top(12)
        self._dfu_progress = Gtk.ProgressBar()
        self._dfu_progress.set_fraction(0.0)
        self._dfu_progress.set_show_text(True)
        self._dfu_progress.set_ellipsize(Pango.EllipsizeMode.END)
        self._dfu_progress.set_text("Idle")
        prog_box.append(self._dfu_progress)

        self._dfu_status_label = Gtk.Label(label="Ready for offline verification or DFU")
        self._dfu_status_label.set_halign(Gtk.Align.START)
        self._dfu_status_label.set_xalign(0.0)
        self._dfu_status_label.set_wrap(True)
        self._dfu_status_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self._dfu_status_label.set_max_width_chars(34)
        self._dfu_status_label.add_css_class("dim-label")
        self._dfu_status_label.add_css_class("mono-value")
        prog_box.append(self._dfu_status_label)
        group.add(prog_box)

        self._update_action_sensitivity()
        return group

    # ======================================================================
    # Mode tabs (right column)
    # ======================================================================

    def _build_modes_column(self) -> Gtk.Box:
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        col.set_hexpand(True)
        col.set_valign(Gtk.Align.START)

        self._mode_stack = Gtk.Stack()
        self._mode_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._mode_stack.set_hhomogeneous(False)
        self._mode_stack.set_vhomogeneous(False)
        self._mode_stack.add_titled(self._build_gallery_page(), "gallery", "Gallery")
        self._mode_stack.add_titled(self._build_editor_page(), "editor", "Editor")
        self._mode_stack.add_titled(self._build_ai_page(), "ai", "AI Studio")

        switcher = Gtk.StackSwitcher()
        switcher.set_stack(self._mode_stack)
        switcher.set_halign(Gtk.Align.CENTER)
        switcher.add_css_class("pulso-mode-switcher")
        col.append(switcher)
        col.append(self._mode_stack)
        return col

    # ----------------------------------------------------------------------
    # Mode 1: Gallery & Presets
    # ----------------------------------------------------------------------

    def _build_gallery_page(self) -> Gtk.Box:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

        group = Adw.PreferencesGroup()
        group.set_title("Current Design")
        group.set_description("Pick any card above, then save, duplicate or share it here")

        self._name_row = Adw.EntryRow()
        self._name_row.set_title("Design name")
        self._name_row.connect("changed", self._on_name_changed)
        group.add(self._name_row)

        self._origin_row = Adw.ActionRow()
        self._origin_row.set_use_markup(False)
        self._origin_row.set_title("Source")
        self._origin_row.set_subtitle("Built-in preset")
        self._origin_row.set_subtitle_lines(2)
        group.add(self._origin_row)
        page.append(group)

        actions = Adw.PreferencesGroup()
        actions.set_title("Library")

        grid = Gtk.FlowBox()
        grid.set_selection_mode(Gtk.SelectionMode.NONE)
        grid.set_min_children_per_line(2)
        grid.set_max_children_per_line(3)
        grid.set_homogeneous(True)
        grid.set_column_spacing(8)
        grid.set_row_spacing(8)
        grid.set_activate_on_single_click(False)

        def _btn(label: str, tooltip: str, handler: Callable[..., None]) -> Gtk.Button:
            button = Gtk.Button(label=label)
            button.set_tooltip_text(tooltip)
            button.connect("clicked", handler)
            grid.append(button)
            return button

        self._save_btn = _btn("Save As…", "Save under the name above", self._on_save_as_clicked)
        self._duplicate_btn = _btn("Duplicate", "Save a copy of this design", self._on_duplicate_clicked)
        self._delete_btn = _btn("Delete", "Delete this saved design", self._on_delete_clicked)
        self._delete_btn.add_css_class("destructive-action")
        self._import_btn = _btn("Import JSON…", "Load a blueprint .json file", self._on_import_clicked)
        self._export_json_btn = _btn("Export JSON…", "Write this blueprint to a .json file", self._on_export_json_clicked)
        child = grid.get_first_child()
        while child is not None:
            child.set_focusable(False)
            child = child.get_next_sibling()
        actions.add(grid)
        page.append(actions)
        return page

    def _on_name_changed(self, row: Adw.EntryRow) -> None:
        if self._syncing:
            return
        text = row.get_text().strip()
        if text:
            self._bp["name"] = text

    def _refresh_origin_labels(self) -> None:
        labels = {
            "builtin": "Built-in preset (read-only: Save As… to keep your edits)",
            "saved": f"Saved design · {self._slug}.json",
            "ai": "Generated by Gemini (unsaved)",
            "imported": "Imported JSON (unsaved)",
            "pasted": "Pasted from web assistant (unsaved)",
            "edited": "Edited (unsaved)",
        }
        self._origin_row.set_subtitle(labels.get(self._origin, self._origin))
        self._delete_btn.set_sensitive(self._origin == "saved" and bool(self._slug))
        self._update_card_selection()

    def _on_save_as_clicked(self, _btn: Gtk.Button) -> None:
        name = self._name_row.get_text().strip()
        if not name:
            self._toast("Enter a design name first")
            return
        slug = slugify(name)
        if not slug:
            self._toast("Design name needs letters or digits")
            return
        existing = {s for s, _bp in self._saved_designs}
        if slug in existing and not (self._origin == "saved" and self._slug == slug):
            self._present_alert(
                "Replace saved design?",
                f"A saved design named “{name}” already exists.",
                [
                    ("cancel", "Cancel", None),
                    ("replace", "Replace", Adw.ResponseAppearance.DESTRUCTIVE),
                ],
                "cancel",
                "cancel",
                lambda choice: self._save_design(name) if choice == "replace" else None,
            )
            return
        self._save_design(name)

    def _save_design(self, name: str) -> None:
        bp = copy.deepcopy(self._bp)
        gallery = self._gallery

        def _done(result: tuple[str, Path] | None, error: Exception | None) -> None:
            if error is not None or result is None:
                self._toast(f"Could not save: {error}")
                return
            slug, _path = result
            self._bp["name"] = name
            self._origin, self._slug = "saved", slug
            self._refresh_origin_labels()
            self._toast(f"Saved design “{name}”")
            self._rebuild_gallery_strip()

        _run_in_thread(lambda: gallery.save(name, bp), _done, self._alive)

    def _on_duplicate_clicked(self, _btn: Gtk.Button) -> None:
        base = self._name_row.get_text().strip() or str(self._bp.get("name", "Design"))
        new_name = base if slugify(base) != (self._slug or "") else f"{base} copy"
        if self._origin == "builtin" or self._origin != "saved":
            new_name = f"{base} copy" if slugify(base) in {s for s, _ in self._saved_designs} else base
        gallery, slug, origin = self._gallery, self._slug, self._origin
        bp = copy.deepcopy(self._bp)

        def _work() -> tuple[str, Path]:
            if origin == "saved" and slug:
                return gallery.duplicate(slug, new_name)
            return gallery.save(new_name, bp)

        def _done(result: tuple[str, Path] | None, error: Exception | None) -> None:
            if error is not None or result is None:
                self._toast(f"Could not duplicate: {error}")
                return
            new_slug, _path = result
            self._bp["name"] = new_name
            self._origin, self._slug = "saved", new_slug
            self._syncing += 1
            try:
                self._name_row.set_text(new_name)
            finally:
                self._syncing -= 1
            self._refresh_origin_labels()
            self._toast(f"Duplicated as “{new_name}”")
            self._rebuild_gallery_strip()

        _run_in_thread(_work, _done, self._alive)

    def _on_delete_clicked(self, _btn: Gtk.Button) -> None:
        if self._origin != "saved" or not self._slug:
            return
        slug, name = self._slug, str(self._bp.get("name", self._slug))

        def _on_response(choice: str) -> None:
            if choice != "delete":
                return

            def _done(_res: Any, error: Exception | None) -> None:
                if error is not None:
                    self._toast(f"Could not delete: {error}")
                    return
                self._toast(f"Deleted “{name}”")
                self._load_blueprint(
                    get_builtin_preset(BUILTIN_PRESET_ORDER[0]),
                    origin="builtin",
                    slug=BUILTIN_PRESET_ORDER[0],
                    build_now=True,
                )
                self._rebuild_gallery_strip()

            _run_in_thread(lambda: self._gallery.delete(slug), _done, self._alive)

        self._present_alert(
            "Delete saved design?",
            f"“{name}” will be permanently removed from your gallery.",
            [("cancel", "Cancel", None), ("delete", "Delete", Adw.ResponseAppearance.DESTRUCTIVE)],
            "cancel",
            "cancel",
            _on_response,
        )

    def _file_dialog(self, title: str, pattern: str, label: str, initial_name: str | None = None) -> Gtk.FileDialog:
        dialog = Gtk.FileDialog()
        dialog.set_title(title)
        if initial_name:
            dialog.set_initial_name(initial_name)
        flt = Gtk.FileFilter()
        flt.set_name(label)
        for pat in pattern.split(";"):
            flt.add_pattern(pat)
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(flt)
        dialog.set_filters(filters)
        dialog.set_default_filter(flt)
        return dialog

    def _on_import_clicked(self, _btn: Gtk.Button) -> None:
        dialog = self._file_dialog("Import Blueprint JSON", "*.json", "Blueprint JSON (*.json)")
        dialog.open(self._parent_window(), None, self._on_import_chosen)

    def _on_import_chosen(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        try:
            gfile = dialog.open_finish(result)
        except GLib.Error as exc:
            if not exc.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                self._toast(f"Import failed: {exc.message}")
            return
        path = gfile.get_path() if gfile is not None else None
        if not path:
            return
        gallery = self._gallery

        def _done(bp: dict[str, Any] | None, error: Exception | None) -> None:
            if error is not None or bp is None:
                self._toast(f"Import failed: {error}")
                return
            self._load_blueprint(bp, origin="imported", slug=None, build_now=True)
            self._toast(f"Imported {Path(path).name}")

        _run_in_thread(lambda: gallery.import_json(path), _done, self._alive)

    def _on_export_json_clicked(self, _btn: Gtk.Button) -> None:
        name = slugify(str(self._bp.get("name", "design"))) or "design"
        dialog = self._file_dialog(
            "Export Blueprint JSON", "*.json", "Blueprint JSON (*.json)", f"{name}.json"
        )
        dialog.save(self._parent_window(), None, self._on_export_json_chosen)

    def _on_export_json_chosen(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        try:
            gfile = dialog.save_finish(result)
        except GLib.Error as exc:
            if not exc.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                self._toast(f"Export failed: {exc.message}")
            return
        path = gfile.get_path() if gfile is not None else None
        if not path:
            return
        bp = copy.deepcopy(self._bp)
        gallery = self._gallery

        def _done(_res: Any, error: Exception | None) -> None:
            self._toast(f"Export failed: {error}" if error else f"Exported {Path(path).name}")

        _run_in_thread(lambda: gallery.export_json(bp, path), _done, self._alive)

    # ----------------------------------------------------------------------
    # Mode 2: Visual Editor & Photo
    # ----------------------------------------------------------------------

    def _build_editor_page(self) -> Gtk.Box:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

        # Validation
        self._validation_group = Adw.PreferencesGroup()
        self._validation_group.set_title("Validation")
        self._validation_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._validation_box.add_css_class("validation-warning")
        self._validation_label = Gtk.Label(label="")
        self._validation_label.set_wrap(True)
        self._validation_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self._validation_label.set_max_width_chars(52)
        self._validation_label.set_xalign(0.0)
        self._validation_box.append(self._validation_label)
        self._validation_group.add(self._validation_box)
        self._validation_group.set_visible(False)
        page.append(self._validation_group)

        page.append(self._build_background_group())
        page.append(self._build_accent_group())
        page.append(self._build_inspector_group())
        return page

    def _build_background_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        group.set_title("Background &amp; Photo")

        self._bg_type_row = self._combo_row(
            "Background mode",
            [m.capitalize() for m in BACKGROUND_MODES],
            self._on_bg_type_changed,
        )
        group.add(self._bg_type_row)

        self._photo_row = Adw.ActionRow()
        self._photo_row.set_use_markup(False)
        self._photo_row.set_title("Photo")
        self._photo_row.set_subtitle("No photo selected")
        self._photo_row.set_subtitle_lines(2)
        choose = Gtk.Button(label="Choose Photo…")
        choose.set_valign(Gtk.Align.CENTER)
        choose.set_tooltip_text("Pick a PNG or JPG; it is cropped to 240×284")
        choose.connect("clicked", self._on_choose_photo_clicked)
        self._photo_row.add_suffix(choose)
        group.add(self._photo_row)

        self._darken_row, self._darken_scale = self._scale_row(
            "Darken overlay", 0.0, MAX_DARKEN, 0.01, 0.45, self._on_darken_changed, digits=2
        )
        group.add(self._darken_row)

        self._color_top_row, self._set_color_top = self._color_row(
            "Top / solid colour", lambda v: self._edit_background("color_top", v)
        )
        group.add(self._color_top_row)
        self._color_bottom_row, self._set_color_bottom = self._color_row(
            "Bottom colour (gradient)", lambda v: self._edit_background("color_bottom", v)
        )
        group.add(self._color_bottom_row)
        self._grid_color_row, self._set_grid_color = self._color_row(
            "Grid colour", lambda v: self._edit_background("grid_color", v)
        )
        group.add(self._grid_color_row)
        self._brackets_row, self._set_brackets = self._color_row(
            "Corner brackets colour", lambda v: self._edit_background("brackets_color", v)
        )
        group.add(self._brackets_row)
        return group

    def _build_accent_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        group.set_title("Accent Palette")
        group.set_description("Swaps every coloured element (digits, shapes, brackets) to a palette")

        row = Gtk.FlowBox()
        row.set_selection_mode(Gtk.SelectionMode.NONE)
        row.set_min_children_per_line(2)
        row.set_max_children_per_line(4)
        row.set_homogeneous(True)
        row.set_column_spacing(8)
        row.set_row_spacing(8)
        row.set_activate_on_single_click(False)
        for name in ACCENT_PALETTES:
            button = Gtk.Button(label=name.capitalize())
            button.add_css_class("chip")
            button.add_css_class(f"accent-{name}")
            button.connect("clicked", self._on_accent_clicked, name)
            row.append(button)
        child = row.get_first_child()
        while child is not None:
            child.set_focusable(False)
            child = child.get_next_sibling()
        group.add(row)
        return group

    def _build_inspector_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        group.set_title("Widget Inspector")
        group.set_description("Pick a widget, then adjust geometry, font and colour")

        self._role_row = Adw.ComboRow()
        self._role_row.set_title("Widget")
        self._role_row.connect("notify::selected", self._on_role_selected)
        group.add(self._role_row)

        self._visible_row = Adw.SwitchRow()
        self._visible_row.set_title("Visible on watch face")
        self._visible_row.set_subtitle("Off removes the widget from the compiled face")
        self._visible_row.connect("notify::active", self._on_visible_toggled)
        group.add(self._visible_row)

        self._x_row = self._spin_row("X", 0, 239, lambda *_a: self._edit_widget("x", int(self._x_row.get_value())))
        self._y_row = self._spin_row("Y", 0, 283, lambda *_a: self._edit_widget("y", int(self._y_row.get_value())))
        self._w_row = self._spin_row("Cell width", 1, 120, lambda *_a: self._edit_widget("w", int(self._w_row.get_value())))
        self._h_row = self._spin_row("Cell height", 1, 284, lambda *_a: self._edit_widget("h", int(self._h_row.get_value())))
        self._font_row = self._spin_row(
            "Font size", 6, 140, lambda *_a: self._edit_widget("font_size", int(self._font_row.get_value()))
        )
        for row in (self._x_row, self._y_row, self._w_row, self._h_row, self._font_row):
            group.add(row)

        self._weight_row = self._combo_row(
            "Font weight",
            [w.capitalize() for w in FONT_WEIGHTS],
            lambda *_a: self._edit_widget(
                "font_weight", FONT_WEIGHTS[min(int(self._weight_row.get_selected()), len(FONT_WEIGHTS) - 1)]
            ),
        )
        group.add(self._weight_row)

        self._widget_color_row, self._set_widget_color = self._color_row(
            "Colour", lambda v: self._edit_widget("color", v)
        )
        group.add(self._widget_color_row)

        self._colon_style_row = self._combo_row(
            "Colon style",
            [s.capitalize() for s in COLON_STYLES],
            lambda *_a: self._edit_widget(
                "colon_style", COLON_STYLES[min(int(self._colon_style_row.get_selected()), len(COLON_STYLES) - 1)]
            ),
        )
        group.add(self._colon_style_row)

        self._locale_row = self._combo_row(
            "Weekday language",
            ["Português (SEG..DOM)", "English (MON..SUN)"],
            lambda *_a: self._edit_widget(
                "locale", LOCALES[min(int(self._locale_row.get_selected()), len(LOCALES) - 1)]
            ),
        )
        group.add(self._locale_row)
        return group

    # -- editor: model helpers ----------------------------------------------

    def _widget_dict(self, role: str) -> dict[str, Any] | None:
        for widget in self._bp.get("widgets", []):
            if widget.get("role") == role:
                return widget
        return self._hidden.get(role)

    def _is_visible_role(self, role: str) -> bool:
        return any(w.get("role") == role for w in self._bp.get("widgets", []))

    def _role_labels(self) -> list[str]:
        return [
            ROLE_LABELS.get(role, role) + ("" if self._is_visible_role(role) else " (hidden)")
            for role in ROLES
        ]

    def _refresh_role_model(self) -> None:
        roles = list(ROLES)
        idx = roles.index(self._insp_role) if self._insp_role in roles else 0
        self._syncing += 1
        try:
            self._role_row.set_model(Gtk.StringList.new(self._role_labels()))
            self._role_row.set_selected(idx)
        finally:
            self._syncing -= 1

    def _sync_inspector(self) -> None:
        """Push the selected widget's values into the inspector rows."""
        role = self._insp_role
        widget = self._widget_dict(role)
        self._syncing += 1
        try:
            visible = self._is_visible_role(role)
            self._visible_row.set_active(visible)
            enabled = widget is not None
            for row in (
                self._x_row, self._y_row, self._w_row, self._h_row, self._font_row,
                self._weight_row, self._widget_color_row, self._colon_style_row, self._locale_row,
            ):
                row.set_sensitive(enabled and visible)
            if widget is not None:
                self._x_row.set_value(int(widget["x"]))
                self._y_row.set_value(int(widget["y"]))
                self._w_row.set_value(int(widget["w"]))
                self._h_row.set_value(int(widget["h"]))
                self._font_row.set_value(int(widget["font_size"]))
                weight = widget.get("font_weight", "bold")
                self._weight_row.set_selected(FONT_WEIGHTS.index(weight) if weight in FONT_WEIGHTS else 3)
                self._set_widget_color(str(widget.get("color", "#FFFFFF")))
                style = widget.get("colon_style", "square")
                self._colon_style_row.set_selected(COLON_STYLES.index(style) if style in COLON_STYLES else 0)
                locale = widget.get("locale", "pt")
                self._locale_row.set_selected(LOCALES.index(locale) if locale in LOCALES else 0)
            self._colon_style_row.set_visible(role == "colon_blink")
            self._locale_row.set_visible(role == "weekday")
        finally:
            self._syncing -= 1

    def _sync_background_controls(self) -> None:
        background = self._bp.get("background", {})
        self._syncing += 1
        try:
            bg_type = background.get("type", "solid")
            self._bg_type_row.set_selected(
                BACKGROUND_MODES.index(bg_type) if bg_type in BACKGROUND_MODES else 0
            )
            image_path = background.get("image_path")
            if image_path:
                self._photo_row.set_subtitle(Path(str(image_path)).name)
                self._photo_row.set_tooltip_text(str(image_path))
            else:
                self._photo_row.set_subtitle("No photo selected")
                self._photo_row.set_tooltip_text(None)
            self._darken_scale.set_value(min(MAX_DARKEN, float(background.get("image_darken", 0.45))))
            self._set_color_top(str(background.get("color_top", "#000000")))
            self._set_color_bottom(str(background.get("color_bottom", "#000000")))
            self._set_grid_color(str(background.get("grid_color", "#0D1A22")))
            self._set_brackets(str(background.get("brackets_color") or "#0096A8"))
        finally:
            self._syncing -= 1
        self._update_background_sensitivity()

    def _update_background_sensitivity(self) -> None:
        bg_type = self._bp.get("background", {}).get("type", "solid")
        self._photo_row.set_sensitive(True)
        self._darken_row.set_sensitive(bg_type == "image")
        self._color_top_row.set_sensitive(bg_type in ("solid", "gradient", "grid"))
        self._color_bottom_row.set_sensitive(bg_type == "gradient")
        self._grid_color_row.set_sensitive(bg_type == "grid")

    # -- editor: handlers ----------------------------------------------------

    def _after_edit(self) -> None:
        # Never let a stale package be exported/flashed while edits are pending.
        self._current_build = None
        if self._origin == "builtin":
            self._origin, self._slug = "edited", None
            self._refresh_origin_labels()
        self._refresh_validation()
        self._schedule_build()

    def _edit_background(self, key: str, value: Any) -> None:
        if self._syncing:
            return
        self._bp.setdefault("background", {})[key] = value
        self._after_edit()

    def _on_bg_type_changed(self, *_args: Any) -> None:
        if self._syncing:
            return
        idx = min(int(self._bg_type_row.get_selected()), len(BACKGROUND_MODES) - 1)
        self._bp["background"]["type"] = BACKGROUND_MODES[idx]
        self._update_background_sensitivity()
        self._after_edit()

    def _on_darken_changed(self, scale: Gtk.Scale) -> None:
        if self._syncing:
            return
        self._bp["background"]["image_darken"] = round(float(scale.get_value()), 2)
        self._after_edit()

    def _on_choose_photo_clicked(self, _btn: Gtk.Button) -> None:
        dialog = self._file_dialog(
            "Choose Background Photo", "*.png;*.jpg;*.jpeg;*.PNG;*.JPG;*.JPEG", "Images (PNG / JPG)"
        )
        dialog.open(self._parent_window(), None, self._on_photo_chosen)

    def _on_photo_chosen(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        try:
            gfile = dialog.open_finish(result)
        except GLib.Error as exc:
            if not exc.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                self._toast(f"Photo selection failed: {exc.message}")
            return
        path = gfile.get_path() if gfile is not None else None
        if path:
            self._use_background_image(path)

    def _use_background_image(self, path: str) -> None:
        background = self._bp.setdefault("background", {})
        background["type"] = "image"
        background["image_path"] = str(path)
        self._sync_background_controls()
        self._after_edit()

    def _on_accent_clicked(self, _btn: Gtk.Button, accent: str) -> None:
        self._bp = apply_accent(self._bp, accent)
        self._hidden = {
            role: apply_accent({"widgets": [w], "shapes": [], "background": {}}, accent)["widgets"][0]
            for role, w in self._hidden.items()
        }
        self._sync_background_controls()
        self._sync_inspector()
        self._after_edit()
        self._toast(f"Accent: {accent.capitalize()}")

    def _on_role_selected(self, *_args: Any) -> None:
        if self._syncing:
            return
        idx = int(self._role_row.get_selected())
        roles = list(ROLES)
        if 0 <= idx < len(roles):
            self._insp_role = roles[idx]
            self._sync_inspector()

    def _edit_widget(self, key: str, value: Any) -> None:
        if self._syncing:
            return
        widget = self._widget_dict(self._insp_role)
        if widget is None:
            return
        widget[key] = value
        self._after_edit()

    def _on_visible_toggled(self, *_args: Any) -> None:
        if self._syncing:
            return
        role = self._insp_role
        want = bool(self._visible_row.get_active())
        widgets: list[dict[str, Any]] = self._bp.setdefault("widgets", [])
        if want and not self._is_visible_role(role):
            stash = self._hidden.pop(role, None)
            if stash is None:
                w, h, font = _ROLE_DEFAULTS.get(role, (10, 16, 14))
                stash = default_widget(role, w=w, h=h, font_size=font)
                x, y = _find_free_spot(self._bp, role, w, h)
                stash["x"], stash["y"] = x, y
            widgets.append(stash)
        elif not want and self._is_visible_role(role):
            for i, widget in enumerate(widgets):
                if widget.get("role") == role:
                    self._hidden[role] = widgets.pop(i)
                    break
        self._refresh_role_model()
        self._sync_inspector()
        self._after_edit()

    # ----------------------------------------------------------------------
    # Mode 3: Gemini AI Studio
    # ----------------------------------------------------------------------

    def _build_ai_page(self) -> Gtk.Box:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)

        self._key_banner = Adw.Banner.new(
            "Add a Gemini API key to generate directly, or use the free web prompt below."
        )
        self._key_banner.set_button_label("Add API Key")
        self._key_banner.connect("button-clicked", lambda *_a: self.open_preferences())
        self._key_banner.set_revealed(False)
        page.append(self._key_banner)

        # Step 1: Describe your watchface
        idea_group = Adw.PreferencesGroup()
        idea_group.set_title("Describe Your Watchface")
        idea_group.set_description("Describe colors, style, and what data you want on screen")

        self._idea_view = Gtk.TextView()
        self._idea_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self._idea_view.set_top_margin(8)
        self._idea_view.set_bottom_margin(8)
        self._idea_view.set_left_margin(10)
        self._idea_view.set_right_margin(10)
        self._idea_view.add_css_class("pulso-textview")
        scroller = Gtk.ScrolledWindow()
        scroller.set_min_content_height(84)
        scroller.set_max_content_height(140)
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.add_css_class("card")
        scroller.set_child(self._idea_view)
        idea_group.add(scroller)

        chips = Gtk.FlowBox()
        chips.set_selection_mode(Gtk.SelectionMode.NONE)
        chips.set_min_children_per_line(1)
        chips.set_max_children_per_line(4)
        chips.set_homogeneous(False)
        chips.set_column_spacing(6)
        chips.set_row_spacing(6)
        chips.set_margin_top(8)
        chips.set_activate_on_single_click(False)
        for text in AI_INSPIRATION_CHIPS:
            chip = Gtk.Button(label=text)
            chip.set_halign(Gtk.Align.START)
            chip.add_css_class("chip")
            chip.add_css_class("chip-compact")
            chip.add_css_class("pill")
            chip.connect("clicked", self._on_idea_chip_clicked, text)
            chips.append(chip)
        child = chips.get_first_child()
        while child is not None:
            child.set_focusable(False)
            child = child.get_next_sibling()
        idea_group.add(chips)
        page.append(idea_group)

        # Step 2: Generate (clear visual hierarchy)
        self._ai_group = Adw.PreferencesGroup()

        actions_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        self._gen_btn = Gtk.Button(label="Create Watchface")
        self._gen_btn.add_css_class("suggested-action")
        self._gen_btn.add_css_class("pill")
        self._gen_btn.add_css_class("ai-primary-btn")
        self._gen_btn.set_hexpand(True)
        self._gen_btn.connect("clicked", self._on_generate_clicked)
        actions_box.append(self._gen_btn)

        secondary_box = Gtk.FlowBox()
        secondary_box.set_selection_mode(Gtk.SelectionMode.NONE)
        secondary_box.set_min_children_per_line(1)
        secondary_box.set_max_children_per_line(2)
        secondary_box.set_homogeneous(True)
        secondary_box.set_column_spacing(8)
        secondary_box.set_row_spacing(8)
        secondary_box.set_activate_on_single_click(False)

        self._refine_btn = Gtk.Button(label="Tweak Current")
        self._refine_btn.connect("clicked", self._on_refine_clicked)
        self._wall_btn = Gtk.Button(label="AI Background")
        self._wall_btn.connect("clicked", self._on_wallpaper_clicked)
        secondary_box.append(self._refine_btn)
        secondary_box.append(self._wall_btn)
        child = secondary_box.get_first_child()
        while child is not None:
            child.set_focusable(False)
            child = child.get_next_sibling()
        actions_box.append(secondary_box)

        self._craft_prompt_btn = Gtk.Button(label="Craft Watchface Prompt")
        self._craft_prompt_btn.set_hexpand(True)
        self._craft_prompt_btn.set_tooltip_text("Use Gemini (API key) to write a tailored English prompt for external AIs (Claude/ChatGPT/Gemini Web) to output a complete WatchfaceBlueprint .json")
        self._craft_prompt_btn.connect("clicked", self._on_craft_prompt_clicked)
        actions_box.append(self._craft_prompt_btn)

        self._crafted_prompt_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._crafted_prompt_box.add_css_class("card")
        self._crafted_prompt_box.set_margin_top(4)
        self._crafted_prompt_box.set_margin_bottom(4)
        self._crafted_prompt_box.set_margin_start(4)
        self._crafted_prompt_box.set_margin_end(4)
        self._crafted_prompt_box.set_visible(False)
        self._crafted_prompt_view = Gtk.TextView()
        self._crafted_prompt_view.set_editable(False)
        self._crafted_prompt_view.set_cursor_visible(False)
        self._crafted_prompt_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self._crafted_prompt_view.set_top_margin(10)
        self._crafted_prompt_view.set_bottom_margin(10)
        self._crafted_prompt_view.set_left_margin(10)
        self._crafted_prompt_view.set_right_margin(10)
        prompt_scroll = Gtk.ScrolledWindow()
        prompt_scroll.set_min_content_height(110)
        prompt_scroll.set_max_content_height(180)
        prompt_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        prompt_scroll.set_child(self._crafted_prompt_view)
        self._crafted_prompt_box.append(prompt_scroll)
        prompt_actions = Gtk.FlowBox()
        prompt_actions.set_selection_mode(Gtk.SelectionMode.NONE)
        prompt_actions.set_min_children_per_line(1)
        prompt_actions.set_max_children_per_line(2)
        prompt_actions.set_homogeneous(False)
        prompt_actions.set_column_spacing(8)
        prompt_actions.set_row_spacing(8)
        prompt_actions.set_margin_start(8)
        prompt_actions.set_margin_end(8)
        prompt_actions.set_margin_bottom(8)
        prompt_actions.set_activate_on_single_click(False)
        self._copy_crafted_prompt_btn = Gtk.Button(label="Copy Prompt")
        self._copy_crafted_prompt_btn.set_hexpand(True)
        self._copy_crafted_prompt_btn.connect("clicked", self._on_copy_crafted_prompt_clicked)
        self._paste_crafted_json_btn = Gtk.Button(label="Paste JSON")
        self._paste_crafted_json_btn.set_hexpand(True)
        self._paste_crafted_json_btn.connect("clicked", self._on_paste_json_clicked)
        self._import_crafted_json_btn = Gtk.Button(label="Import .json…")
        self._import_crafted_json_btn.set_hexpand(True)
        self._import_crafted_json_btn.connect("clicked", self._on_import_clicked)
        prompt_actions.append(self._copy_crafted_prompt_btn)
        prompt_actions.append(self._paste_crafted_json_btn)
        prompt_actions.append(self._import_crafted_json_btn)
        child = prompt_actions.get_first_child()
        while child is not None:
            child.set_focusable(False)
            child = child.get_next_sibling()
        self._crafted_prompt_box.append(prompt_actions)
        actions_box.append(self._crafted_prompt_box)

        self._ai_status_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._ai_status_row.set_margin_top(4)
        self._ai_status_row.set_visible(False)
        self._ai_spinner = Gtk.Spinner()
        self._ai_spinner.set_visible(False)
        self._ai_status_row.append(self._ai_spinner)
        self._ai_status = Gtk.Label(label="")
        self._ai_status.set_halign(Gtk.Align.START)
        self._ai_status.set_hexpand(True)
        self._ai_status.set_wrap(True)
        self._ai_status.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self._ai_status.set_max_width_chars(52)
        self._ai_status.set_xalign(0.0)
        self._ai_status.add_css_class("dim-label")
        self._ai_status_row.append(self._ai_status)
        actions_box.append(self._ai_status_row)

        self._ai_group.add(actions_box)
        page.append(self._ai_group)

        # Compact collapsible Options (keeps prompt -> generate flow uncluttered)
        options_group = Adw.PreferencesGroup()
        self._ai_options_expander = Adw.ExpanderRow()
        self._ai_options_expander.set_title("Options")
        self._ai_options_expander.set_subtitle(_AI_LOCALE_LABELS[0])
        self._ai_options_expander.set_expanded(False)

        self._ai_locale_row = self._combo_row(
            "Weekday language", list(_AI_LOCALE_LABELS), self._on_ai_locale_changed
        )
        self._ai_options_expander.add_row(self._ai_locale_row)
        options_group.add(self._ai_options_expander)
        page.append(options_group)

        # Collapsible Web Prompt Builder (collapsed when an API key is configured)
        self._web_group = Adw.PreferencesGroup()
        self._web_expander = Adw.ExpanderRow()
        self._web_expander.set_title("Use without API key (Gemini / ChatGPT / Claude web)")
        self._web_expander.set_subtitle("Copy a ready-made prompt and paste the JSON back")
        self._web_expander.set_expanded(False)

        copy_row = Adw.PreferencesRow()
        copy_row.set_activatable(False)
        copy_row.set_selectable(False)
        copy_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        copy_box.set_margin_top(10)
        copy_box.set_margin_bottom(10)
        copy_box.set_margin_start(12)
        copy_box.set_margin_end(12)

        copy_heading = Gtk.Label(label="1. Copy prompt")
        copy_heading.set_halign(Gtk.Align.START)
        copy_heading.add_css_class("caption-heading")
        copy_box.append(copy_heading)

        copy_buttons = Gtk.FlowBox()
        copy_buttons.set_selection_mode(Gtk.SelectionMode.NONE)
        copy_buttons.set_min_children_per_line(1)
        copy_buttons.set_max_children_per_line(2)
        copy_buttons.set_homogeneous(True)
        copy_buttons.set_column_spacing(8)
        copy_buttons.set_row_spacing(8)
        copy_buttons.set_activate_on_single_click(False)
        copy_bp = Gtk.Button(label="Copy Layout Prompt")
        copy_bp.set_tooltip_text("Copy a ready-made watchface layout prompt for any web AI")
        copy_bp.connect("clicked", self._on_copy_blueprint_prompt)
        copy_img = Gtk.Button(label="Copy Background Prompt")
        copy_img.set_tooltip_text(
            "Copy a 240×284 wallpaper prompt; save the image and load it in Editor → Choose Photo"
        )
        copy_img.connect("clicked", self._on_copy_wallpaper_prompt)
        copy_buttons.append(copy_bp)
        copy_buttons.append(copy_img)
        child = copy_buttons.get_first_child()
        while child is not None:
            child.set_focusable(False)
            child = child.get_next_sibling()
        copy_box.append(copy_buttons)
        copy_row.set_child(copy_box)
        self._web_expander.add_row(copy_row)

        self._include_current_row = Adw.SwitchRow()
        self._include_current_row.set_title("Refine current layout")
        self._include_current_row.set_subtitle("Adjust the watchface on screen instead of starting fresh")
        self._web_expander.add_row(self._include_current_row)

        paste_row = Adw.ActionRow()
        paste_row.set_title("2. Paste JSON result")
        paste_row.set_subtitle("Reads the assistant's JSON reply from clipboard")
        paste_btn = Gtk.Button(label="Paste JSON")
        paste_btn.set_tooltip_text("Reads the assistant's JSON reply from clipboard")
        paste_btn.add_css_class("suggested-action")
        paste_btn.set_valign(Gtk.Align.CENTER)
        paste_btn.connect("clicked", self._on_paste_json_clicked)
        paste_row.add_suffix(paste_btn)
        paste_row.set_activatable_widget(paste_btn)
        self._web_expander.add_row(paste_row)

        self._web_group.add(self._web_expander)
        page.append(self._web_group)
        return page

    # -- AI helpers ----------------------------------------------------------

    def _idea_text(self) -> str:
        buffer = self._idea_view.get_buffer()
        start, end = buffer.get_bounds()
        return buffer.get_text(start, end, False).strip()

    def _on_idea_chip_clicked(self, _btn: Gtk.Button, text: str) -> None:
        self._idea_view.get_buffer().set_text(text)

    def _on_ai_locale_changed(self, *_args: Any) -> None:
        idx = min(int(self._ai_locale_row.get_selected()), len(_AI_LOCALE_LABELS) - 1)
        self._ai_options_expander.set_subtitle(_AI_LOCALE_LABELS[idx])

    def _ai_locale(self) -> str:
        return LOCALES[min(int(self._ai_locale_row.get_selected()), len(LOCALES) - 1)]

    def refresh_ai_state(self) -> None:
        """Re-check (off-thread) whether a Gemini key is stored; update the banner."""
        store = self._store

        def _done(has_key: bool | None, error: Exception | None) -> None:
            self._has_api_key = bool(has_key) and error is None
            self._key_banner.set_revealed(not self._has_api_key)
            self._web_expander.set_expanded(not self._has_api_key)
            if self._has_api_key:
                self._web_group.remove_css_class("web-builder-highlight")
                if not self._ai_busy and self._ai_status.get_label() == "No API key configured":
                    self._set_ai_busy(False)
            else:
                self._web_group.add_css_class("web-builder-highlight")
            tooltips = {
                self._gen_btn: "Generate a complete new watchface layout from your prompt",
                self._refine_btn: "Adjust the watchface currently on screen using your prompt",
                self._wall_btn: "Generate a 240×284 AI wallpaper behind the current digits",
                self._craft_prompt_btn: "Use Gemini (API key) to write a tailored English prompt for external AIs to output a complete WatchfaceBlueprint .json",
            }
            for button, tip in tooltips.items():
                button.set_tooltip_text(
                    tip if self._has_api_key else "Add your Gemini API key in Preferences first"
                )

        _run_in_thread(store.has_gemini_api_key, _done, self._alive)

    def _set_ai_busy(self, busy: bool, message: str = "", *, is_error: bool = False) -> None:
        self._ai_busy = busy
        for button in (self._gen_btn, self._refine_btn, self._wall_btn, self._craft_prompt_btn):
            button.set_sensitive(not busy)
        if busy:
            self._ai_spinner.set_visible(True)
            self._ai_spinner.start()
        else:
            self._ai_spinner.stop()
            self._ai_spinner.set_visible(False)
        text = message.strip()
        if is_error:
            self._ai_status.remove_css_class("dim-label")
            self._ai_status.add_css_class("error")
        else:
            self._ai_status.remove_css_class("error")
            self._ai_status.add_css_class("dim-label")
        self._ai_status.set_label(text)
        self._ai_status_row.set_visible(busy or bool(text))

    def _run_ai_job(
        self,
        label: str,
        work: Callable[[str, dict[str, Any]], Any],
        on_success: Callable[[Any], None],
    ) -> None:
        """Run a Gemini job off-thread. The key is read in the worker and never leaves it."""
        if self._ai_busy:
            return
        store = self._store
        self._set_ai_busy(True, f"{label}…")

        def _worker() -> Any:
            key = store.get_gemini_api_key()
            if not key:
                raise _MissingKeyError()
            try:
                prefs = store.get_preferences()
            except RuntimeError:
                prefs = {}
            try:
                return work(key, prefs)
            except Exception as exc:  # noqa: BLE001 - never leak the key
                raise AIDesignerError(redact_secret(str(exc), key)) from None

        def _done(result: Any, error: Exception | None) -> None:
            if isinstance(error, _MissingKeyError):
                self._set_ai_busy(False, "No API key configured", is_error=True)
                self._toast("Add your Gemini API key in Preferences first")
                self.refresh_ai_state()
                self.open_preferences()
                return
            if error is not None:
                self._set_ai_busy(False, f"{label} failed: {error}", is_error=True)
                self._toast(f"{label} failed: {error}")
                return
            self._set_ai_busy(False, f"{label} done")
            on_success(result)

        _run_in_thread(_worker, _done, self._alive, name="pulso-gemini")

    def _require_idea(self) -> str | None:
        idea = self._idea_text()
        if not idea:
            self._toast("Describe your idea or pick an inspiration chip first")
            return None
        return idea

    def _on_generate_clicked(self, _btn: Gtk.Button) -> None:
        idea = self._require_idea()
        if idea is None:
            return
        locale = self._ai_locale()

        def _work(key: str, prefs: dict[str, Any]) -> dict[str, Any]:
            return GeminiWatchfaceDesigner().generate_blueprint(
                idea + _SCHEMA_HINT,
                key,
                model=prefs.get("blueprint_model", DEFAULT_BLUEPRINT_MODEL),
                validator=validate_blueprint_dict,
                locale=locale,
            )

        self._run_ai_job("Generate layout", _work, lambda bp: self._load_external(bp, "ai", "Gemini layout"))

    def _on_refine_clicked(self, _btn: Gtk.Button) -> None:
        instruction = self._require_idea()
        if instruction is None:
            return
        current = copy.deepcopy(self._bp)

        def _work(key: str, prefs: dict[str, Any]) -> dict[str, Any]:
            return GeminiWatchfaceDesigner().refine_blueprint(
                current,
                instruction + _SCHEMA_HINT,
                key,
                model=prefs.get("blueprint_model", DEFAULT_BLUEPRINT_MODEL),
                validator=validate_blueprint_dict,
            )

        self._run_ai_job("Refine layout", _work, lambda bp: self._load_external(bp, "ai", "Refined layout"))

    def _on_wallpaper_clicked(self, _btn: Gtk.Button) -> None:
        idea = self._require_idea()
        if idea is None:
            return
        try:
            boxes = compute_widget_boxes(WatchfaceBlueprint.from_dict(copy.deepcopy(self._bp)))
        except Exception:  # noqa: BLE001
            boxes = []
        wallpaper_dir = Path(self._store.config_dir) / "wallpapers"

        def _work(key: str, prefs: dict[str, Any]) -> str:
            data, mime = GeminiWatchfaceDesigner().generate_background_image(
                idea,
                key,
                widget_boxes=boxes,
                model=prefs.get("image_model", DEFAULT_IMAGE_MODEL),
            )
            from PIL import Image  # noqa: PLC0415

            try:
                Image.open(io.BytesIO(data)).verify()
            except Exception:  # noqa: BLE001
                raise AIDesignerError("Gemini returned an unreadable image") from None
            ext = "jpg" if "jpeg" in str(mime).lower() or "jpg" in str(mime).lower() else "png"
            wallpaper_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = wallpaper_dir / f"pulso-{datetime.now():%Y%m%d-%H%M%S}.{ext}"
            path.write_bytes(data)
            return str(path)

        def _success(path: str) -> None:
            self._use_background_image(path)
            self._toast("Wallpaper generated and applied")

        self._run_ai_job("Generate wallpaper", _work, _success)

    def _on_craft_prompt_clicked(self, _btn: Gtk.Button) -> None:
        idea = self._require_idea()
        if idea is None:
            return
        try:
            boxes = compute_widget_boxes(WatchfaceBlueprint.from_dict(copy.deepcopy(self._bp)))
        except Exception:  # noqa: BLE001
            boxes = []

        def _work(key: str, prefs: dict[str, Any]) -> str:
            return GeminiWatchfaceDesigner().craft_external_watchface_prompt(
                idea,
                key,
                current_blueprint=copy.deepcopy(self._bp) if self._include_current_row.get_active() else None,
                locale=self._ai_locale(),
                model=prefs.get("blueprint_model", DEFAULT_BLUEPRINT_MODEL),
            )

        def _success(prompt: str) -> None:
            self._crafted_prompt_view.get_buffer().set_text(prompt)
            self._crafted_prompt_box.set_visible(True)
            self._copy_to_clipboard(prompt, "AI prompt ready & copied to clipboard!")

        self._run_ai_job("Craft watchface prompt", _work, _success)

    def _on_copy_crafted_prompt_clicked(self, _btn: Gtk.Button) -> None:
        buffer = self._crafted_prompt_view.get_buffer()
        start, end = buffer.get_bounds()
        self._copy_to_clipboard(buffer.get_text(start, end, False), "Copied AI image prompt!")

    def _on_import_crafted_image_clicked(self, _btn: Gtk.Button) -> None:
        self._on_choose_photo_clicked(_btn)

    # -- Web prompt builder --------------------------------------------------

    def _clipboard(self) -> Gdk.Clipboard | None:
        display = Gdk.Display.get_default()
        return display.get_clipboard() if display is not None else None

    def _copy_to_clipboard(self, text: str, toast: str) -> None:
        clipboard = self._clipboard()
        if clipboard is None:
            self._toast("No clipboard available")
            return
        clipboard.set_text(text)
        self._toast(toast)

    def _on_copy_blueprint_prompt(self, _btn: Gtk.Button) -> None:
        idea = self._require_idea()
        if idea is None:
            return
        current = copy.deepcopy(self._bp) if self._include_current_row.get_active() else None
        prompt = build_web_blueprint_prompt(idea + _SCHEMA_HINT, current_blueprint=current, locale=self._ai_locale())
        self._copy_to_clipboard(
            prompt, "Copied English Blueprint prompt — paste into Gemini/Claude/ChatGPT web!"
        )

    def _on_copy_wallpaper_prompt(self, _btn: Gtk.Button) -> None:
        idea = self._require_idea()
        if idea is None:
            return
        try:
            boxes = compute_widget_boxes(WatchfaceBlueprint.from_dict(copy.deepcopy(self._bp)))
        except Exception:  # noqa: BLE001
            boxes = []
        prompt = build_web_image_prompt(idea, widget_boxes=boxes)
        self._copy_to_clipboard(
            prompt, "Copied English Wallpaper prompt — paste into an image generator!"
        )

    def _on_paste_json_clicked(self, _btn: Gtk.Button) -> None:
        clipboard = self._clipboard()
        if clipboard is None:
            self._open_paste_dialog("")
            return

        def _on_text(source: Gdk.Clipboard, result: Gio.AsyncResult) -> None:
            try:
                text = source.read_text_finish(result) or ""
            except GLib.Error:
                text = ""
            self._handle_pasted_text(text, from_dialog=False)

        clipboard.read_text_async(None, _on_text)

    def _handle_pasted_text(self, text: str, *, from_dialog: bool) -> None:
        if self._destroyed:
            return
        if not text.strip():
            self._open_paste_dialog("")
            return
        try:
            data = extract_json_object(text)
            self._load_external(data, "pasted", "Pasted blueprint")
        except (AIDesignerError, ValueError) as exc:
            self._toast(f"Could not read JSON: {exc}")
            if not from_dialog:
                self._open_paste_dialog(text)

    def _open_paste_dialog(self, prefill: str) -> None:
        view = Gtk.TextView()
        view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        view.set_monospace(True)
        view.set_top_margin(8)
        view.set_bottom_margin(8)
        view.set_left_margin(8)
        view.set_right_margin(8)
        view.get_buffer().set_text(prefill)
        scroller = Gtk.ScrolledWindow()
        scroller.set_min_content_height(220)
        scroller.set_min_content_width(420)
        scroller.add_css_class("card")
        scroller.set_child(view)

        def _on_response(choice: str) -> None:
            if choice != "load":
                return
            buffer = view.get_buffer()
            start, end = buffer.get_bounds()
            self._handle_pasted_text(buffer.get_text(start, end, False), from_dialog=True)

        self._present_alert(
            "Paste JSON Blueprint",
            "Paste the raw JSON object returned by the web assistant.",
            [("cancel", "Cancel", None), ("load", "Load", Adw.ResponseAppearance.SUGGESTED)],
            "load",
            "cancel",
            _on_response,
            extra_child=scroller,
        )

    def _load_external(self, data: dict[str, Any], origin: str, label: str) -> None:
        """Normalise + load a blueprint dict coming from AI / clipboard."""
        bp = normalize_blueprint(data)
        errors = validate_blueprint_dict(bp)
        self._load_blueprint(bp, origin=origin, slug=None, build_now=True)
        if errors:
            self._toast(f"{label} loaded with {len(errors)} validation issue(s) — fix them in Visual Editor")
            self._mode_stack.set_visible_child_name("editor")
        else:
            self._toast(f"{label} loaded")

    # ======================================================================
    # Blueprint lifecycle & build pipeline
    # ======================================================================

    def current_blueprint(self) -> dict[str, Any]:
        """Return a deep copy of the blueprint currently being edited."""
        return copy.deepcopy(self._bp)

    def load_blueprint(self, bp: dict[str, Any]) -> None:
        """Public entry point: load ``bp`` as an unsaved design."""
        self._load_blueprint(normalize_blueprint(bp), origin="imported", slug=None, build_now=True)

    def _load_blueprint(
        self,
        bp: dict[str, Any],
        *,
        origin: str,
        slug: str | None,
        build_now: bool = False,
    ) -> None:
        self._bp = normalize_blueprint(bp)
        self._origin = origin
        self._slug = slug
        self._hidden = {}
        self._current_build = None

        self._syncing += 1
        try:
            self._name_row.set_text(str(self._bp.get("name", "")))
        finally:
            self._syncing -= 1
        self._sync_background_controls()
        self._refresh_role_model()
        self._sync_inspector()
        self._refresh_origin_labels()
        self._refresh_validation()
        self._schedule_build(immediate=build_now)

    def _refresh_validation(self) -> None:
        errors = validate_blueprint_dict(self._bp)
        self._validation_errors = errors
        if errors:
            shown = errors[:6]
            text = "\n".join(f"• {e}" for e in shown)
            if len(errors) > len(shown):
                text += f"\n… and {len(errors) - len(shown)} more"
            self._validation_label.set_label(text)
            self._validation_group.set_visible(True)
            self._stage_validation.set_label("\n".join(f"• {e}" for e in errors[:3]))
            self._stage_validation_box.set_visible(True)
        else:
            self._validation_label.set_label("")
            self._validation_group.set_visible(False)
            self._stage_validation.set_label("")
            self._stage_validation_box.set_visible(False)
        self._update_action_sensitivity()

    def _set_badge(self, text: str, css: str) -> None:
        self._audit_badge.set_label(text)
        for cls in ("audit-badge-ok", "audit-badge-bad", "audit-badge-busy"):
            self._audit_badge_box.remove_css_class(cls)
        self._audit_badge_box.add_css_class(css)

    def _schedule_build(self, *, immediate: bool = False) -> None:
        if self._destroyed:
            return
        if self._build_debounce_id is not None:
            GLib.source_remove(self._build_debounce_id)
            self._build_debounce_id = None
        if immediate:
            self._start_build()
        else:
            self._build_debounce_id = GLib.timeout_add(200, self._on_build_debounce)

    def _on_build_debounce(self) -> bool:
        self._build_debounce_id = None
        self._start_build()
        return False

    def _start_build(self) -> None:
        if self._destroyed:
            return
        self._current_build = None
        self._update_action_sensitivity()
        if self._validation_errors:
            self._build_generation += 1
            self._set_badge(f"INVALID · {len(self._validation_errors)} issue(s)", "audit-badge-bad")
            return
        self._build_generation += 1
        gen = self._build_generation
        bp = copy.deepcopy(self._bp)
        sim = self._sim
        model = self._model
        self._set_badge("Compiling 0x2799…", "audit-badge-busy")

        def _worker() -> None:
            try:
                build = build_blueprint_package(model, bp, sim)
                error: Exception | None = None
            except Exception as exc:  # noqa: BLE001
                build, error = None, exc
            GLib.idle_add(self._on_build_ready, gen, build, error)

        try:
            self._render_executor.submit(_worker)
        except RuntimeError:
            pass

    def _on_build_ready(
        self, generation: int, build: BlueprintBuild | None, error: Exception | None
    ) -> bool:
        if self._destroyed or generation != self._build_generation:
            return False
        if error is not None or build is None:
            self._set_badge("Build failed", "audit-badge-bad")
            self._toast(f"Watchface build error: {error}")
            return False
        self._current_build = build
        audit = build.audit
        ok = bool(audit.valid) and not audit.warnings
        self._set_badge(build.summary_line, "audit-badge-ok" if ok else "audit-badge-bad")
        self._audit_badge_box.set_tooltip_text(
            f"ic_type=0x{audit.ic_type:02X} · image_id=0x{audit.image_id:04X} · "
            f"elements={audit.element_count} · auth_hash={audit.auth_hash_hex[:16]}…"
        )
        self._update_action_sensitivity()
        self._schedule_frames(immediate=True)
        return False

    # -- live frames ---------------------------------------------------------

    def _schedule_frames(self, *, immediate: bool = False) -> None:
        if self._destroyed or self._current_build is None:
            return
        if self._frames_debounce_id is not None:
            GLib.source_remove(self._frames_debounce_id)
            self._frames_debounce_id = None
        if immediate:
            self._start_frames()
        else:
            self._frames_debounce_id = GLib.timeout_add(60, self._on_frames_debounce)

    def _on_frames_debounce(self) -> bool:
        self._frames_debounce_id = None
        self._start_frames()
        return False

    def _start_frames(self) -> None:
        build = self._current_build
        if self._destroyed or build is None:
            return
        self._frames_generation += 1
        gen = self._frames_generation
        package, sim = build.package, self._sim

        def _worker() -> None:
            try:
                frames = render_colon_frames(package, sim, self._model)
                error: Exception | None = None
            except Exception as exc:  # noqa: BLE001
                frames, error = None, exc
            GLib.idle_add(self._on_frames_ready, gen, frames, error)

        try:
            self._render_executor.submit(_worker)
        except RuntimeError:
            pass

    def _on_frames_ready(
        self, generation: int, frames: tuple[bytes, bytes] | None, error: Exception | None
    ) -> bool:
        if self._destroyed or generation != self._frames_generation:
            return False
        if error is not None or frames is None:
            self._toast(f"Preview render error: {error}")
            return False
        lit_png, blank_png = frames
        self._frame_png_lit = lit_png
        self._frame_textures = {
            True: Gdk.Texture.new_from_bytes(GLib.Bytes.new(lit_png)),
            False: Gdk.Texture.new_from_bytes(GLib.Bytes.new(blank_png)),
        }
        self._show_frame()
        return False

    def _show_frame(self) -> None:
        if not self._frame_textures:
            return
        lit = True if not self._blink_row.get_active() else self._colon_lit
        self._picture.set_paintable(self._frame_textures[lit])

    def _on_colon_tick(self) -> bool:
        if self._destroyed:
            self._colon_timer_id = None
            return False
        if self._blink_row.get_active() and self.get_mapped():
            self._colon_lit = not self._colon_lit
            self._show_frame()
        return True

    def _on_blink_toggled(self, *_args: Any) -> None:
        self._colon_lit = True
        self._show_frame()

    def _on_sim_changed(self, *_args: Any) -> None:
        self._sim = _Sim(
            hour=int(self._sim_hour.get_value()),
            minute=int(self._sim_minute.get_value()),
            battery=int(self._sim_battery.get_value()),
            hr=int(self._sim_bpm.get_value()),
            steps=int(round(self._sim_steps.get_value() / 100.0)) * 100,
        )
        self._schedule_frames()

    # -- action availability -------------------------------------------------

    def _update_action_sensitivity(self) -> None:
        if not hasattr(self, "_flash_btn"):
            return
        ready = self._current_build is not None and not self._validation_errors
        busy = self._dfu_worker.is_running
        self._export_bin_btn.set_sensitive(ready)
        self._export_png_btn.set_sensitive(self._frame_png_lit is not None)
        self._dry_run_btn.set_sensitive(ready and not busy)
        self._flash_btn.set_sensitive(ready and not busy)

    # ======================================================================
    # Exports
    # ======================================================================

    def _design_filename(self, suffix: str) -> str:
        return f"{slugify(str(self._bp.get('name', 'design'))) or 'design'}{suffix}"

    def _on_export_bin_clicked(self, _btn: Gtk.Button) -> None:
        build = self._current_build
        if build is None:
            self._toast("Wait for a valid watchface build first")
            return
        dialog = self._file_dialog(
            "Export Watchface Package (.bin)",
            "*.bin",
            "Realtek Watchface Binary (*.bin)",
            self._design_filename("_0x2799.bin"),
        )
        dialog.save(self._parent_window(), None, self._on_export_bin_chosen, build)

    def _on_export_bin_chosen(
        self, dialog: Gtk.FileDialog, result: Gio.AsyncResult, build: BlueprintBuild
    ) -> None:
        try:
            gfile = dialog.save_finish(result)
        except GLib.Error as exc:
            if not exc.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                self._toast(f"Export .bin failed: {exc.message}")
            return
        path = gfile.get_path() if gfile is not None else None
        if not path:
            return
        try:
            saved = WatchfaceStudioModel.export_binary(build, path)  # duck-typed: uses .package
            self._toast(f"Saved binary: {saved.name}")
        except OSError as exc:
            self._toast(f"Failed to write binary: {exc}")

    def _on_export_png_clicked(self, _btn: Gtk.Button) -> None:
        png = self._frame_png_lit
        if png is None:
            self._toast("Wait for the watchface preview to finish first")
            return
        dialog = self._file_dialog(
            "Export Watchface Preview (.png)",
            "*.png",
            "PNG Image (*.png)",
            self._design_filename("_240x284.png"),
        )
        dialog.save(self._parent_window(), None, self._on_export_png_chosen, png)

    def _on_export_png_chosen(
        self, dialog: Gtk.FileDialog, result: Gio.AsyncResult, png: bytes
    ) -> None:
        try:
            gfile = dialog.save_finish(result)
        except GLib.Error as exc:
            if not exc.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                self._toast(f"Export .png failed: {exc.message}")
            return
        path = gfile.get_path() if gfile is not None else None
        if not path:
            return
        try:
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(png)
            self._toast(f"Saved preview PNG: {target.name}")
        except OSError as exc:
            self._toast(f"Failed to write PNG: {exc}")

    # ======================================================================
    # Guarded DFU upload (anti-brick rules unchanged)
    # ======================================================================

    def _set_upload_controls_busy(self, busy: bool) -> None:
        self._dry_run_btn.set_sensitive(not busy and self._current_build is not None)
        self._flash_btn.set_sensitive(not busy and self._current_build is not None)

    def _on_dry_run_clicked(self, _btn: Gtk.Button) -> None:
        build = self._current_build
        if build is None:
            self._toast("Wait for a valid watchface build first")
            return
        if self._dfu_worker.is_running:
            self._toast("DFU job is already running")
            return

        self._set_upload_controls_busy(True)
        self._dfu_progress.set_fraction(0.0)
        self._dfu_progress.set_text("Dry-Run: Starting…")
        self._dfu_status_label.set_label("Verifying package, AES framing, and CRCs (0 BLE writes)…")
        try:
            self._dfu_worker.start_upload(
                build.package,
                dry_run=True,
                on_progress=self._on_dfu_progress,
                on_complete=self._on_dfu_complete,
            )
        except Exception as exc:  # noqa: BLE001
            self._set_upload_controls_busy(False)
            self._dfu_status_label.set_label(f"Dry-run error: {exc}")
            self._toast(f"Dry-run failed to start: {exc}")

    def _on_flash_clicked(self, _btn: Gtk.Button) -> None:
        build = self._current_build
        if build is None:
            self._toast("Wait for a valid watchface build first")
            return
        if self._dfu_worker.is_running:
            self._toast("DFU job is already running")
            return

        audit = build.audit
        if (
            not audit.valid
            or audit.image_id != ALLOWED_IMAGE_ID
            or audit.ic_type != ALLOWED_IC_TYPE
        ):
            self._toast("Refusing live flash: package failed anti-brick audit")
            return
        self._show_flash_confirmation(build)

    def _show_flash_confirmation(self, build: BlueprintBuild) -> None:
        audit = build.audit
        heading = f"Flash Watchface (0x{ALLOWED_IMAGE_ID:04X})?"
        body = (
            f"Design: {build.name}\n"
            f"Target slot: image_id = 0x{audit.image_id:04X} (Custom Watchface ONLY)\n"
            f"Target SoC: ic_type = 0x{audit.ic_type:02X} (Realtek RTL8762D)\n"
            f"Package size: {build.size_bytes:,} bytes ({build.size_bytes / 1024.0:.1f} KB, "
            f"{build.buffer_count} buffers)\n"
            f"Auth hash (SHA-256): {audit.auth_hash_hex[:16]}…\n\n"
            "Safety invariants strictly enforced:\n"
            "• watchd will pause automatically before OTA and resume afterward.\n"
            "• Live watch battery >= 30% is verified before entering OTA mode.\n"
            "• Mandatory cmd 0x03 bootloader validation must return 0x01 before cmd 0x04 activation."
        )

        def _on_response(choice: str) -> None:
            if choice == "flash":
                self._start_live_dfu(build)

        self._present_alert(
            heading,
            body,
            [
                ("cancel", "Cancel", None),
                ("flash", "Flash 0x2799", Adw.ResponseAppearance.DESTRUCTIVE),
            ],
            "cancel",
            "cancel",
            _on_response,
        )

    def _start_live_dfu(self, build: BlueprintBuild) -> None:
        if self._dfu_worker.is_running:
            self._toast("DFU job is already running")
            return

        self._set_upload_controls_busy(True)
        self._dfu_progress.set_fraction(0.0)
        self._dfu_progress.set_text("Live DFU: Pausing watchd…")
        self._dfu_status_label.set_label("Pausing watchd and preparing guarded 0x2799 upload…")
        try:
            self._dfu_worker.start_upload(
                build.package,
                dry_run=False,
                confirm_image_id=ALLOWED_IMAGE_ID,
                pause_watchd=True,
                on_progress=self._on_dfu_progress,
                on_complete=self._on_dfu_complete,
            )
        except Exception as exc:  # noqa: BLE001
            self._set_upload_controls_busy(False)
            self._dfu_status_label.set_label(f"Live DFU error: {exc}")
            self._toast(f"Live DFU failed to start: {exc}")

    def _on_dfu_progress(self, event: DFUProgressEvent) -> bool:
        if self._destroyed:
            return False
        fraction = max(0.0, min(1.0, float(event.fraction)))
        pct = int(round(fraction * 100))
        self._dfu_progress.set_fraction(fraction)
        self._dfu_progress.set_text(f"{pct}%")

        buf_text = (
            f" · buf {event.buffer_index + 1}/{event.total_buffers}"
            if event.buffer_index is not None and event.total_buffers > 0
            else ""
        )
        self._dfu_status_label.set_label(
            f"{event.message.title()}{buf_text} "
            f"({event.bytes_transferred:,}/{event.total_bytes:,} B)"
        )
        return False

    def _on_dfu_complete(self, job: DFUJobResult) -> bool:
        if self._destroyed:
            return False
        self._set_upload_controls_busy(False)
        self._update_action_sensitivity()

        if job.success:
            self._dfu_progress.set_fraction(1.0)
            if job.dry_run:
                self._dfu_progress.set_text("Dry-Run OK")
                msg = (
                    f"Dry-run verified: {job.buffer_count} buffers, "
                    f"{job.packet_count} packets, {job.ble_writes} BLE writes"
                )
            else:
                self._dfu_progress.set_text("Flashed & Activated")
                msg = (
                    f"Watchface 0x2799 flashed ({job.buffer_count} buffers, "
                    f"{job.ble_writes} BLE writes, activated={job.activated})"
                )
            self._dfu_status_label.set_label(msg)
            self._toast(msg)
        else:
            self._dfu_progress.set_text("Failed")
            err = job.error or "Unknown DFU error"
            self._dfu_status_label.set_label(f"DFU failed: {err}")
            self._toast(f"DFU failed: {err}")
        return False

    # ======================================================================
    # Cleanup
    # ======================================================================

    def shutdown(self) -> None:
        """Stop pending timers and background render threads cleanly."""
        self._destroyed = True
        for attr in ("_build_debounce_id", "_frames_debounce_id", "_colon_timer_id"):
            source_id = getattr(self, attr)
            if source_id is not None:
                GLib.source_remove(source_id)
                setattr(self, attr, None)
        self._render_executor.shutdown(wait=False, cancel_futures=True)


class _MissingKeyError(RuntimeError):
    """Raised inside AI workers when no Gemini key is stored."""
