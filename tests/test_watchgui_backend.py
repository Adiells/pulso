"""Offline coverage for watchgui IPC and guarded DFU orchestration."""
import json
import os
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

from watchgui.client import WatchdClient
from watchgui.dfu_worker import DFUWorker
from watchface.packer import ALLOWED_IMAGE_ID
from watchface.uploader import DFU_STATUS_OP_FAILED
from tests.test_watchface import _make_synthetic_package, MockDFUTransport

class FakeWatchd:
    def __init__(self, path):
        self.path = path
        self.commands = []
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(path); self.sock.listen()
        self.thread = threading.Thread(target=self.run, daemon=True); self.thread.start()
    def run(self):
        while True:
            try: conn, _ = self.sock.accept()
            except OSError: return
            with conn:
                req = json.loads(conn.makefile('rb').readline())
                self.commands.append(req)
                conn.sendall(json.dumps({"ok": True, "result": {"cmd": req["cmd"], "args": req["args"]}}).encode()+b"\n")
    def close(self): self.sock.close(); self.thread.join(.2)

class WatchdClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.path = os.path.join(self.tmp.name, 'watchd.sock')
        self.server = FakeWatchd(self.path)
        self.client = WatchdClient(self.path, dispatcher=lambda fn, *a: fn(*a))
    def tearDown(self): self.client.shutdown(); self.server.close(); self.tmp.cleanup()
    def test_sync_and_async_commands(self):
        self.assertEqual(self.client.get_status_sync()['cmd'], 'status')
        done = threading.Event(); got=[]
        self.client.send_notify('t','m',on_done=lambda r,e:(got.append((r,e)),done.set()))
        self.assertTrue(done.wait(2)); self.assertIsNone(got[0][1]); self.assertEqual(got[0][0]['args']['app_type'],2)
        self.client.set_find_sync(False, use_alert=True); self.client.sync_time_sync(); self.client.pause_sync(); self.client.resume_sync()
        self.client.pomodoro_start_sync(); self.client.pomodoro_stop_sync(); self.client.pomodoro_status_sync()
        self.assertEqual({x['cmd'] for x in self.server.commands}, {'status','notify','find','sync_time','pause','resume','pomodoro_start','pomodoro_stop','pomodoro_status'})
    def test_errors(self):
        missing = WatchdClient(self.path + '.missing', dispatcher=lambda fn,*a: fn(*a))
        with self.assertRaises(FileNotFoundError): missing.get_status_sync()
        missing.shutdown()

class DFUWorkerTests(unittest.TestCase):
    def setUp(self): self.pkg = _make_synthetic_package()
    def test_dry_run_no_pause_or_writes(self):
        calls=[]; results=[]
        w=DFUWorker(client=lambda action:calls.append(action), dispatcher=lambda fn,*a:fn(*a), pause_settle_s=0)
        t=w.start_upload(self.pkg,on_complete=results.append); t.join(5)
        self.assertEqual(calls,[]); self.assertTrue(results[0].success); self.assertEqual(results[0].ble_writes,0)
    def test_reject_unsafe_image(self):
        bad=_make_synthetic_package(image_id=0x2793)
        results=[]; w=DFUWorker(dispatcher=lambda fn,*a:fn(*a))
        t=w.start_upload(bad,on_complete=results.append); t.join(3)
        self.assertFalse(results[0].success)
    def test_live_requires_confirmation_and_pause_cleanup(self):
        calls=[]; results=[]
        w=DFUWorker(client=lambda action:calls.append(action), transport_factory=lambda:MockDFUTransport(), dispatcher=lambda fn,*a:fn(*a), pause_settle_s=0,resume_delay_s=0)
        t=w.start_upload(self.pkg,dry_run=False,confirm_image_id=ALLOWED_IMAGE_ID,on_complete=results.append); t.join(10)
        self.assertEqual(calls,['pause','resume']); self.assertTrue(results[0].success); self.assertTrue(results[0].activated)
    def test_validation_failure_resumes_watchd(self):
        calls=[]; results=[]
        transport=MockDFUTransport(validate_status=DFU_STATUS_OP_FAILED)
        w=DFUWorker(client=lambda action:calls.append(action), transport_factory=lambda:transport, dispatcher=lambda fn,*a:fn(*a), pause_settle_s=0,resume_delay_s=0)
        t=w.start_upload(self.pkg,dry_run=False,confirm_image_id=ALLOWED_IMAGE_ID,on_complete=results.append); t.join(10)
        self.assertEqual(calls,['pause','resume']); self.assertFalse(results[0].success); self.assertFalse(results[0].activated)

    def test_progress_callbacks(self):
        events=[]; done=[]
        w=DFUWorker(dispatcher=lambda fn,*a:fn(*a))
        t=w.start_upload(self.pkg,on_progress=events.append,on_complete=done.append); t.join(5)
        self.assertTrue(events); self.assertTrue(done[0].success)

    def test_concurrent_guard(self):
        entered=threading.Event(); release=threading.Event()
        def dispatcher(fn,*a): entered.set(); release.wait(1); fn(*a)
        w=DFUWorker(dispatcher=dispatcher)
        thread=w.start_upload(self.pkg,on_progress=lambda event: None); entered.wait(3)
        with self.assertRaisesRegex(RuntimeError,'DFU upload already in progress'):
            w.start_upload(self.pkg)
        release.set(); thread.join(5)

if __name__ == '__main__': unittest.main()
