"""Watchface Studio view: live 240x284 preview, simulator, export, and guarded DFU."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from watchface.packer import ALLOWED_IC_TYPE, ALLOWED_IMAGE_ID
from watchgui.client import WatchdClient
from watchgui.dfu_worker import DFUJobResult, DFUProgressEvent, DFUWorker
from watchgui.studio_model import (
    DEFAULT_ACCENT,
    DEFAULT_LOCALE,
    DEFAULT_STYLE,
    DEFAULT_TAG,
    MAX_TAG_LENGTH,
    STYLE_DIGITAL,
    STYLE_DYNAMIC_ANALOG,
    StudioBuildResult,
    StudioConfig,
    WatchfaceStudioModel,
    sanitize_tag,
)

__all__ = ["StudioView"]

_STYLE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Digital Tech Dashboard", STYLE_DIGITAL),
    ("Dynamic Analog+Tech", STYLE_DYNAMIC_ANALOG),
)

_ACCENT_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Cyan", "cyan"),
    ("Manjaro", "manjaro"),
    ("Amber", "amber"),
    ("Mono", "mono"),
)

_LOCALE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("PT-BR (SEG..DOM)", "pt"),
    ("EN (MON..SUN)", "en"),
)


def _index_for_value(options: tuple[tuple[str, str], ...], value: str) -> int:
    for idx, (_label, key) in enumerate(options):
        if key == value:
            return idx
    return 0


class StudioView(Gtk.ScrolledWindow):
    """Interactive Watchface Studio with offline compilation and guarded 0x2799 DFU."""

    def __init__(
        self,
        model: WatchfaceStudioModel,
        dfu_worker: DFUWorker,
        client: WatchdClient,
        *,
        on_toast: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        self._model = model
        self._dfu_worker = dfu_worker
        self._client = client
        self._on_toast = on_toast

        # Single-worker executor serializes WatchfaceStudioModel cache mutations off the UI thread.
        self._render_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="watchface-studio"
        )
        self._build_generation = 0
        self._preview_generation = 0
        self._tag_debounce_id: int | None = None
        self._current_result: StudioBuildResult | None = None
        self._current_composite_png: bytes | None = None
        self._initializing = True
        self._destroyed = False

        self.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.set_vexpand(True)
        self.set_hexpand(True)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(1060)
        clamp.set_tightening_threshold(780)

        split = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=24)
        split.set_margin_top(18)
        split.set_margin_bottom(24)
        split.set_margin_start(18)
        split.set_margin_end(18)

        split.append(self._build_preview_column())
        split.append(self._build_controls_column())

        clamp.set_child(split)
        self.set_child(clamp)

        self._initializing = False
        self._sync_style_dependent_controls()
        self._schedule_full_build()

    # -- Layout construction -------------------------------------------------

    def _build_preview_column(self) -> Gtk.Box:
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        col.set_valign(Gtk.Align.START)
        col.set_halign(Gtk.Align.CENTER)
        col.set_size_request(280, -1)

        frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        frame.add_css_class("watch-preview-frame")
        frame.set_halign(Gtk.Align.CENTER)

        self._picture = Gtk.Picture()
        self._picture.set_size_request(240, 284)
        self._picture.set_can_shrink(False)
        self._picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        frame.append(self._picture)
        col.append(frame)

        self._audit_badge = Gtk.Label(label="Building 0x2799…")
        self._audit_badge.set_halign(Gtk.Align.CENTER)
        self._audit_badge.set_wrap(True)
        self._audit_badge.set_max_width_chars(34)
        self._audit_badge.add_css_class("audit-badge-ok")
        col.append(self._audit_badge)

        caption = Gtk.Label(label="240×284 AMOLED · Slot 0x2799 · RTL8762D")
        caption.set_halign(Gtk.Align.CENTER)
        caption.add_css_class("dim-label")
        col.append(caption)

        return col

    def _build_controls_column(self) -> Gtk.Box:
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        col.set_hexpand(True)
        col.set_valign(Gtk.Align.START)

        col.append(self._build_design_group())
        col.append(self._build_simulator_group())
        col.append(self._build_actions_group())

        return col

    def _build_design_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        group.set_title("Design")
        group.set_description("Configure custom 0x2799 watchface layout and theme")

        # Style
        self._style_row = Adw.ComboRow()
        self._style_row.set_title("Style")
        self._style_row.set_model(
            Gtk.StringList.new([label for label, _ in _STYLE_OPTIONS])
        )
        self._style_row.set_selected(_index_for_value(_STYLE_OPTIONS, DEFAULT_STYLE))
        self._style_row.connect("notify::selected", self._on_design_changed)
        group.add(self._style_row)

        # Accent
        self._accent_row = Adw.ComboRow()
        self._accent_row.set_title("Accent Palette")
        self._accent_row.set_model(
            Gtk.StringList.new([label for label, _ in _ACCENT_OPTIONS])
        )
        self._accent_row.set_selected(_index_for_value(_ACCENT_OPTIONS, DEFAULT_ACCENT))
        self._accent_row.connect("notify::selected", self._on_design_changed)
        group.add(self._accent_row)

        # Locale
        self._locale_row = Adw.ComboRow()
        self._locale_row.set_title("Weekday Locale")
        self._locale_row.set_model(
            Gtk.StringList.new([label for label, _ in _LOCALE_OPTIONS])
        )
        self._locale_row.set_selected(_index_for_value(_LOCALE_OPTIONS, DEFAULT_LOCALE))
        self._locale_row.connect("notify::selected", self._on_design_changed)
        group.add(self._locale_row)

        # Top-Right Tag
        self._tag_row = Adw.EntryRow()
        self._tag_row.set_title(f"Top-Right Tag (max {MAX_TAG_LENGTH} chars)")
        self._tag_row.set_text(DEFAULT_TAG)
        self._tag_row.connect("changed", self._on_tag_changed)
        group.add(self._tag_row)

        # Show Seconds :SS
        self._seconds_row = Adw.SwitchRow()
        self._seconds_row.set_title("Show Seconds (:SS)")
        self._seconds_row.set_subtitle("Live seconds digits (Digital Tech Dashboard)")
        self._seconds_row.set_active(True)
        self._seconds_row.connect("notify::active", self._on_design_changed)
        group.add(self._seconds_row)

        return group

    def _build_simulator_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()

        expander = Adw.ExpanderRow()
        expander.set_title("Preview Simulator")
        expander.set_subtitle("Adjust live preview metrics without recompiling .bin")

        self._sim_hour_row = Adw.SpinRow.new_with_range(0, 23, 1)
        self._sim_hour_row.set_title("Hour")
        self._sim_hour_row.set_value(9)
        self._sim_hour_row.connect("notify::value", self._on_simulator_changed)
        expander.add_row(self._sim_hour_row)

        self._sim_minute_row = Adw.SpinRow.new_with_range(0, 59, 1)
        self._sim_minute_row.set_title("Minute")
        self._sim_minute_row.set_value(5)
        self._sim_minute_row.connect("notify::value", self._on_simulator_changed)
        expander.add_row(self._sim_minute_row)

        self._sim_battery_row = Adw.SpinRow.new_with_range(0, 100, 1)
        self._sim_battery_row.set_title("Battery (%)")
        self._sim_battery_row.set_value(85)
        self._sim_battery_row.connect("notify::value", self._on_simulator_changed)
        expander.add_row(self._sim_battery_row)

        self._sim_bpm_row = Adw.SpinRow.new_with_range(40, 180, 1)
        self._sim_bpm_row.set_title("Heart Rate (BPM)")
        self._sim_bpm_row.set_value(72)
        self._sim_bpm_row.connect("notify::value", self._on_simulator_changed)
        expander.add_row(self._sim_bpm_row)

        self._sim_steps_row = Adw.SpinRow.new_with_range(0, 30000, 100)
        self._sim_steps_row.set_title("Steps")
        self._sim_steps_row.set_value(6420)
        self._sim_steps_row.connect("notify::value", self._on_simulator_changed)
        expander.add_row(self._sim_steps_row)

        group.add(expander)
        return group

    def _build_actions_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        group.set_title("Export &amp; Safe DFU Upload")
        group.set_description(
            "Anti-brick allowlist: ic_type=0x09 (RTL8762D), image_id=0x2799 only"
        )

        # Export row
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

        # DFU row
        dfu_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        dfu_box.set_homogeneous(True)
        dfu_box.set_margin_top(10)

        self._dry_run_btn = Gtk.Button(label="Dry-Run (Verify)")
        self._dry_run_btn.set_tooltip_text(
            "Run full offline DFU chunking, AES encryption & checksum verification (0 BLE writes)"
        )
        self._dry_run_btn.connect("clicked", self._on_dry_run_clicked)
        dfu_box.append(self._dry_run_btn)

        self._flash_btn = Gtk.Button(label="Flash to Watch (0x2799)")
        self._flash_btn.add_css_class("suggested-action")
        self._flash_btn.set_tooltip_text(
            "Upload watchface to slot 0x2799 with anti-brick confirmation"
        )
        self._flash_btn.connect("clicked", self._on_flash_clicked)
        dfu_box.append(self._flash_btn)

        group.add(dfu_box)

        # Progress bar + status
        prog_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        prog_box.set_margin_top(12)

        self._dfu_progress = Gtk.ProgressBar()
        self._dfu_progress.set_fraction(0.0)
        self._dfu_progress.set_show_text(True)
        self._dfu_progress.set_text("Idle")
        prog_box.append(self._dfu_progress)

        self._dfu_status_label = Gtk.Label(label="Ready for offline verification or DFU")
        self._dfu_status_label.set_halign(Gtk.Align.START)
        self._dfu_status_label.set_wrap(True)
        self._dfu_status_label.add_css_class("dim-label")
        self._dfu_status_label.add_css_class("mono-value")
        prog_box.append(self._dfu_status_label)

        group.add(prog_box)
        return group

    # -- Configuration reading -----------------------------------------------

    def current_config(self) -> StudioConfig:
        """Build an immutable :class:`StudioConfig` from the current controls."""
        style_idx = int(self._style_row.get_selected())
        accent_idx = int(self._accent_row.get_selected())
        locale_idx = int(self._locale_row.get_selected())

        style = (
            _STYLE_OPTIONS[style_idx][1]
            if 0 <= style_idx < len(_STYLE_OPTIONS)
            else DEFAULT_STYLE
        )
        accent = (
            _ACCENT_OPTIONS[accent_idx][1]
            if 0 <= accent_idx < len(_ACCENT_OPTIONS)
            else DEFAULT_ACCENT
        )
        locale = (
            _LOCALE_OPTIONS[locale_idx][1]
            if 0 <= locale_idx < len(_LOCALE_OPTIONS)
            else DEFAULT_LOCALE
        )

        return StudioConfig(
            style=style,
            accent=accent,
            locale=locale,
            tag=sanitize_tag(self._tag_row.get_text()),
            include_seconds=bool(self._seconds_row.get_active()),
            sample_hour=int(self._sim_hour_row.get_value()),
            sample_minute=int(self._sim_minute_row.get_value()),
            sample_battery=int(self._sim_battery_row.get_value()),
            sample_hr=int(self._sim_bpm_row.get_value()),
            sample_steps=int(self._sim_steps_row.get_value()),
        )

    def _sync_style_dependent_controls(self) -> None:
        style_idx = int(self._style_row.get_selected())
        is_digital = (
            _STYLE_OPTIONS[style_idx][1] == STYLE_DIGITAL
            if 0 <= style_idx < len(_STYLE_OPTIONS)
            else True
        )
        self._accent_row.set_sensitive(is_digital)
        self._accent_row.set_subtitle(
            "" if is_digital else "Fixed cyan/amber palette for Analog style"
        )
        self._seconds_row.set_sensitive(is_digital)

    # -- Build & preview pipeline --------------------------------------------

    def _on_design_changed(self, *_args: Any) -> None:
        if self._initializing:
            return
        self._sync_style_dependent_controls()
        self._schedule_full_build()

    def _on_tag_changed(self, _entry: Adw.EntryRow) -> None:
        if self._initializing:
            return
        if self._tag_debounce_id is not None:
            GLib.source_remove(self._tag_debounce_id)
        self._tag_debounce_id = GLib.timeout_add(250, self._on_tag_debounce_fired)

    def _on_tag_debounce_fired(self) -> bool:
        self._tag_debounce_id = None
        if not self._destroyed:
            self._schedule_full_build()
        return False

    def _on_simulator_changed(self, *_args: Any) -> None:
        if self._initializing:
            return
        if self._current_result is None:
            self._schedule_full_build()
            return
        self._schedule_preview_only()

    def _schedule_full_build(self) -> None:
        if self._destroyed:
            return
        cfg = self.current_config()
        self._build_generation += 1
        gen = self._build_generation
        self._audit_badge.set_label("Compiling 0x2799…")

        def _worker() -> None:
            try:
                result = self._model.build(cfg)
                error: Exception | None = None
            except Exception as exc:
                result = None
                error = exc
            GLib.idle_add(self._on_build_ready, gen, result, error)

        self._render_executor.submit(_worker)

    def _on_build_ready(
        self,
        generation: int,
        result: StudioBuildResult | None,
        error: Exception | None,
    ) -> bool:
        if self._destroyed or generation != self._build_generation:
            return False
        if error is not None or result is None:
            self._audit_badge.set_label("Build failed")
            self._toast(f"Watchface build error: {error}")
            return False

        self._current_result = result
        self._current_composite_png = result.composite_png
        self._set_preview_png(result.composite_png)
        self._audit_badge.set_label(result.summary_line)
        self._audit_badge.set_tooltip_text(
            f"ic_type=0x{result.audit.ic_type:02X} · "
            f"image_id=0x{result.audit.image_id:04X} · "
            f"elements={result.element_count} · "
            f"auth_hash={result.audit.auth_hash_hex[:16]}…"
        )
        return False

    def _schedule_preview_only(self) -> None:
        if self._destroyed or self._current_result is None:
            return
        cfg = self.current_config()
        pkg = self._current_result.package
        self._preview_generation += 1
        gen = self._preview_generation

        def _worker() -> None:
            try:
                png = self._model.render_preview_only(cfg, pkg)
                error: Exception | None = None
            except Exception as exc:
                png = None
                error = exc
            GLib.idle_add(self._on_preview_only_ready, gen, png, error)

        self._render_executor.submit(_worker)

    def _on_preview_only_ready(
        self,
        generation: int,
        png_bytes: bytes | None,
        error: Exception | None,
    ) -> bool:
        if self._destroyed or generation != self._preview_generation:
            return False
        if error is not None or png_bytes is None:
            self._toast(f"Preview render error: {error}")
            return False
        self._current_composite_png = png_bytes
        self._set_preview_png(png_bytes)
        return False

    def _set_preview_png(self, png_bytes: bytes) -> None:
        texture = Gdk.Texture.new_from_bytes(GLib.Bytes.new(png_bytes))
        self._picture.set_paintable(texture)

    # -- Exports (Gtk.FileDialog) --------------------------------------------

    def _parent_window(self) -> Gtk.Window | None:
        root = self.get_root()
        return root if isinstance(root, Gtk.Window) else None

    def _make_file_dialog(
        self, title: str, initial_name: str, filter_label: str, pattern: str
    ) -> Gtk.FileDialog:
        dialog = Gtk.FileDialog()
        dialog.set_title(title)
        dialog.set_initial_name(initial_name)

        flt = Gtk.FileFilter()
        flt.set_name(filter_label)
        flt.add_pattern(pattern)
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(flt)
        dialog.set_filters(filters)
        dialog.set_default_filter(flt)
        return dialog

    def _on_export_bin_clicked(self, _btn: Gtk.Button) -> None:
        result = self._current_result
        if result is None:
            self._toast("Wait for the watchface build to finish first")
            return
        cfg = result.config
        filename = f"watchface_{cfg.style}_{cfg.accent}_{cfg.locale}_0x2799.bin"
        dialog = self._make_file_dialog(
            "Export Watchface Package (.bin)",
            filename,
            "Realtek Watchface Binary (*.bin)",
            "*.bin",
        )
        dialog.save(self._parent_window(), None, self._on_export_bin_chosen, result)

    def _on_export_bin_chosen(
        self,
        dialog: Gtk.FileDialog,
        async_result: Gio.AsyncResult,
        result: StudioBuildResult,
    ) -> None:
        try:
            gfile = dialog.save_finish(async_result)
        except GLib.Error as exc:
            if exc.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                return
            self._toast(f"Export .bin failed: {exc.message}")
            return
        if gfile is None or not gfile.get_path():
            return
        try:
            saved = WatchfaceStudioModel.export_binary(result, gfile.get_path())
            self._toast(f"Saved binary: {saved.name}")
        except OSError as exc:
            self._toast(f"Failed to write binary: {exc}")

    def _on_export_png_clicked(self, _btn: Gtk.Button) -> None:
        result = self._current_result
        png_bytes = self._current_composite_png
        if result is None or png_bytes is None:
            self._toast("Wait for the watchface preview to finish first")
            return
        cfg = result.config
        filename = f"watchface_{cfg.style}_{cfg.accent}_{cfg.locale}_240x284.png"
        dialog = self._make_file_dialog(
            "Export Watchface Preview (.png)",
            filename,
            "PNG Image (*.png)",
            "*.png",
        )
        dialog.save(self._parent_window(), None, self._on_export_png_chosen, png_bytes)

    def _on_export_png_chosen(
        self,
        dialog: Gtk.FileDialog,
        async_result: Gio.AsyncResult,
        png_bytes: bytes,
    ) -> None:
        try:
            gfile = dialog.save_finish(async_result)
        except GLib.Error as exc:
            if exc.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                return
            self._toast(f"Export .png failed: {exc.message}")
            return
        if gfile is None or not gfile.get_path():
            return
        try:
            target = Path(gfile.get_path())
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(png_bytes)
            self._toast(f"Saved preview PNG: {target.name}")
        except OSError as exc:
            self._toast(f"Failed to write PNG: {exc}")

    # -- Guarded DFU Upload --------------------------------------------------

    def _set_upload_controls_busy(self, busy: bool) -> None:
        self._dry_run_btn.set_sensitive(not busy)
        self._flash_btn.set_sensitive(not busy)

    def _on_dry_run_clicked(self, _btn: Gtk.Button) -> None:
        result = self._current_result
        if result is None:
            self._toast("Wait for the watchface build to finish first")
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
                result.package,
                dry_run=True,
                on_progress=self._on_dfu_progress,
                on_complete=self._on_dfu_complete,
            )
        except Exception as exc:
            self._set_upload_controls_busy(False)
            self._dfu_status_label.set_label(f"Dry-run error: {exc}")
            self._toast(f"Dry-run failed to start: {exc}")

    def _on_flash_clicked(self, _btn: Gtk.Button) -> None:
        result = self._current_result
        if result is None:
            self._toast("Wait for the watchface build to finish first")
            return
        if self._dfu_worker.is_running:
            self._toast("DFU job is already running")
            return

        audit = result.audit
        if (
            not audit.valid
            or audit.image_id != ALLOWED_IMAGE_ID
            or audit.ic_type != ALLOWED_IC_TYPE
        ):
            self._toast("Refusing live flash: package failed anti-brick audit")
            return

        self._show_flash_confirmation(result)

    def _show_flash_confirmation(self, result: StudioBuildResult) -> None:
        audit = result.audit
        heading = f"Flash Watchface (0x{ALLOWED_IMAGE_ID:04X})?"
        body = (
            f"Target slot: image_id = 0x{audit.image_id:04X} (Custom Watchface ONLY)\n"
            f"Target SoC: ic_type = 0x{audit.ic_type:02X} (Realtek RTL8762D)\n"
            f"Package size: {result.size_bytes:,} bytes ({result.size_bytes / 1024.0:.1f} KB, "
            f"{result.buffer_count} buffers)\n"
            f"Auth hash (SHA-256): {audit.auth_hash_hex[:16]}…\n\n"
            "Safety invariants strictly enforced:\n"
            "• watchd will pause automatically before OTA and resume afterward.\n"
            "• Live watch battery >= 30% is verified before entering OTA mode.\n"
            "• Mandatory cmd 0x03 bootloader validation must return 0x01 before cmd 0x04 activation."
        )

        parent = self._parent_window()
        if hasattr(Adw, "AlertDialog"):
            dialog = Adw.AlertDialog(heading=heading, body=body)
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("flash", "Flash 0x2799")
            dialog.set_response_appearance("flash", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_default_response("cancel")
            dialog.set_close_response("cancel")

            def _on_chosen(dlg: Adw.AlertDialog, async_result: Gio.AsyncResult) -> None:
                try:
                    choice = dlg.choose_finish(async_result)
                except GLib.Error:
                    return
                if choice == "flash":
                    self._start_live_dfu(result)

            dialog.choose(parent, None, _on_chosen)
        else:
            dialog = Adw.MessageDialog(
                transient_for=parent,
                heading=heading,
                body=body,
            )
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("flash", "Flash 0x2799")
            dialog.set_response_appearance("flash", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_default_response("cancel")
            dialog.set_close_response("cancel")

            def _on_response(_dlg: Adw.MessageDialog, response: str) -> None:
                if response == "flash":
                    self._start_live_dfu(result)

            dialog.connect("response", _on_response)
            dialog.present()

    def _start_live_dfu(self, result: StudioBuildResult) -> None:
        if self._dfu_worker.is_running:
            self._toast("DFU job is already running")
            return

        self._set_upload_controls_busy(True)
        self._dfu_progress.set_fraction(0.0)
        self._dfu_progress.set_text("Live DFU: Pausing watchd…")
        self._dfu_status_label.set_label("Pausing watchd and preparing guarded 0x2799 upload…")

        try:
            self._dfu_worker.start_upload(
                result.package,
                dry_run=False,
                confirm_image_id=ALLOWED_IMAGE_ID,
                pause_watchd=True,
                on_progress=self._on_dfu_progress,
                on_complete=self._on_dfu_complete,
            )
        except Exception as exc:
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

    # -- Cleanup -------------------------------------------------------------

    def shutdown(self) -> None:
        """Stop pending timers and background render threads cleanly."""
        self._destroyed = True
        if self._tag_debounce_id is not None:
            GLib.source_remove(self._tag_debounce_id)
            self._tag_debounce_id = None
        self._render_executor.shutdown(wait=False, cancel_futures=True)

    def _toast(self, message: str) -> None:
        if self._on_toast is not None:
            self._on_toast(message)
