"""Thread-safe, guarded background runner for Realtek watchface DFU."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable

from watchface.packer import ALLOWED_IC_TYPE, ALLOWED_IMAGE_ID, validate_package
from watchface.uploader import RealtekDFUUploader, UploadProgress

__all__ = ["DFUProgressEvent", "DFUJobResult", "DFUWorker"]

@dataclass(frozen=True, slots=True)
class DFUProgressEvent:
    phase: str
    fraction: float
    message: str
    buffer_index: int | None
    total_buffers: int
    bytes_transferred: int
    total_bytes: int

@dataclass(frozen=True, slots=True)
class DFUJobResult:
    success: bool
    dry_run: bool
    activated: bool
    buffer_count: int
    packet_count: int
    ble_writes: int
    error: str | None = None


def _dispatch_default():
    try:
        from gi.repository import GLib
        return lambda fn, *a: GLib.idle_add(fn, *a)
    except (ImportError, ValueError):
        return lambda fn, *a: fn(*a)

class DFUWorker:
    def __init__(self, client=None, transport_factory=None, dispatcher=None, pause_settle_s=3.5, resume_delay_s=2.0):
        self.client = client
        self.transport_factory = transport_factory
        self.dispatcher = dispatcher if dispatcher is not None else _dispatch_default()
        self.pause_settle_s = pause_settle_s
        self.resume_delay_s = resume_delay_s
        self._lock = threading.Lock()
        self._running = False

    @property
    def is_running(self):
        with self._lock:
            return self._running

    def _client_action(self, action):
        if self.client is None:
            raise RuntimeError("watchd client is required when pause_watchd=True")
        method = getattr(self.client, f"{action}_sync", None) or getattr(self.client, action, None)
        if callable(method):
            return method()
        if callable(self.client):
            return self.client(action)
        raise TypeError("client must expose pause/resume methods or be callable")

    def start_upload(self, package: bytes, *, dry_run: bool = True, confirm_image_id: int | None = None, pause_watchd: bool = True, on_progress=None, on_complete=None) -> threading.Thread:
        with self._lock:
            if self._running:
                raise RuntimeError("DFU upload already in progress")
            self._running = True
        frozen_package = bytes(package)
        def run():
            result = None
            paused_attempted = False
            transport = None
            try:
                if not isinstance(dry_run, bool):
                    raise ValueError("dry_run must be a bool")
                if not dry_run and confirm_image_id != ALLOWED_IMAGE_ID:
                    raise ValueError(f"live upload requires confirm_image_id=0x{ALLOWED_IMAGE_ID:04x}")
                if not dry_run and not pause_watchd:
                    raise ValueError("live upload requires pausing watchd")
                if not dry_run and pause_watchd:
                    paused_attempted = True
                    self._client_action("pause")
                    time.sleep(max(0.0, self.pause_settle_s))
                audit = validate_package(frozen_package, raise_on_unsafe=True)
                if not audit.valid:
                    raise ValueError("package validation failed: " + "; ".join(audit.errors))
                # Independently assert header identity at this trust boundary.
                if audit.image_id != ALLOWED_IMAGE_ID or audit.ic_type != ALLOWED_IC_TYPE:
                    raise ValueError("package target is not the permitted c63C2 watchface slot")
                progress_error = None
                def progress(p: UploadProgress):
                    event = DFUProgressEvent(p.step, p.percent / 100.0, p.step.replace("_", " "), p.buffer_index, p.total_buffers, p.bytes_transferred, p.total_bytes)
                    if on_progress:
                        self.dispatcher(on_progress, event)
                if not dry_run:
                    if self.transport_factory is None:
                        # Keep GI/BlueZ imports out of headless package and dry-run paths.
                        from watchface.bluez_dfu import BlueZDFUTransport
                        transport = BlueZDFUTransport()
                    else:
                        transport = self.transport_factory()
                uploader = RealtekDFUUploader(transport=transport)
                uploaded = uploader.upload(frozen_package, dry_run=dry_run, confirm_image_id=confirm_image_id, on_progress=progress)
                result = DFUJobResult(True, dry_run, uploaded.activated, uploaded.buffer_count, uploaded.packet_count, uploaded.ble_writes_performed)
            except Exception as exc:
                result = DFUJobResult(False, dry_run, False, 0, 0, 0, str(exc))
            finally:
                if transport is not None:
                    try: transport.disconnect()
                    except Exception: pass
                if paused_attempted:
                    try:
                        if self.resume_delay_s > 0: time.sleep(self.resume_delay_s)
                        self._client_action("resume")
                    except Exception as exc:
                        if result is not None and result.error is None:
                            result = DFUJobResult(False, result.dry_run, result.activated, result.buffer_count, result.packet_count, result.ble_writes, f"resume failed: {exc}")
                with self._lock:
                    self._running = False
                if on_complete:
                    self.dispatcher(on_complete, result)
        thread = threading.Thread(target=run, name="watchface-dfu", daemon=True)
        thread.start()
        return thread
