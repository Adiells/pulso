"""Offline unit tests for the GNOME SNI tray indicator (``watchgui.tray``)."""
from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import MagicMock

from watchgui.tray import (
    MENU_ID_FIND_WATCH,
    MENU_ID_OPEN_STUDIO,
    MENU_ID_POMODORO,
    MENU_ID_QUIT,
    MENU_ID_SEPARATOR,
    MENU_ID_STATUS,
    MENU_ID_SYNC_TIME,
    WatchTrayIndicator,
    build_menu_items,
    dispatch_menu_action,
    format_tray_summary,
    main,
    render_sni_icon_pixmap,
)


class TestFormatTraySummary(unittest.TestCase):
    def test_none_status_is_offline(self) -> None:
        short, tip = format_tray_summary(None)
        self.assertEqual(short, "Offline")
        self.assertIn("offline", tip.lower())

    def test_connected_idle(self) -> None:
        status = {
            "connected": True,
            "paused": False,
            "battery_percent": 92,
            "battery_charging": False,
            "rssi": -66,
            "pomodoro": {"active": False, "phase": "idle", "remaining_seconds": 0},
        }
        short, tip = format_tray_summary(status)
        self.assertEqual(short, "92%")
        self.assertEqual(tip, "WatchCtl — Connected · 92% · Pomodoro idle")

    def test_connected_charging(self) -> None:
        status = {
            "connected": True,
            "paused": False,
            "battery_percent": 78,
            "battery_charging": True,
            "pomodoro": {"active": False, "phase": "idle", "remaining_seconds": 0},
        }
        short, tip = format_tray_summary(status)
        self.assertIn("78%", short)
        self.assertIn("⚡", short)
        self.assertIn("charging", tip.lower())

    def test_connected_active_pomodoro(self) -> None:
        status = {
            "connected": True,
            "paused": False,
            "battery_percent": 92,
            "battery_charging": False,
            "pomodoro": {"active": True, "phase": "work", "remaining_seconds": 1120},
        }
        short, tip = format_tray_summary(status)
        self.assertEqual(short, "92% · 18:40")
        self.assertIn("Pomodoro work 18:40", tip)

    def test_paused(self) -> None:
        status = {
            "connected": False,
            "paused": True,
            "battery_percent": 80,
            "pomodoro": {"active": False, "phase": "idle", "remaining_seconds": 0},
        }
        short, tip = format_tray_summary(status)
        self.assertEqual(short, "Paused")
        self.assertIn("Paused", tip)

    def test_disconnected(self) -> None:
        status = {
            "connected": False,
            "paused": False,
            "battery_percent": None,
            "pomodoro": {"active": False, "phase": "idle", "remaining_seconds": 0},
        }
        short, tip = format_tray_summary(status)
        self.assertEqual(short, "Offline")
        self.assertIn("Disconnected", tip)


class TestRenderSniIconPixmap(unittest.TestCase):
    def test_dimensions_and_argb_length_and_alpha(self) -> None:
        w, h, data = render_sni_icon_pixmap(True, 90)
        self.assertEqual((w, h), (22, 22))
        self.assertEqual(len(data), 22 * 22 * 4)
        # Network byte order ARGB32: every 4th byte starting at 0 is Alpha.
        alphas = data[0::4]
        self.assertTrue(any(a > 0 for a in alphas))
        self.assertTrue(any(a == 0 for a in alphas))

    def test_distinct_colors_for_states(self) -> None:
        _, _, px_connected = render_sni_icon_pixmap(True, 85, paused=False)
        _, _, px_paused = render_sni_icon_pixmap(True, 85, paused=True)
        _, _, px_disconnected = render_sni_icon_pixmap(False, 85, paused=False)
        _, _, px_low_bat = render_sni_icon_pixmap(True, 12, paused=False)
        _, _, px_pomo = render_sni_icon_pixmap(True, 85, paused=False, pomodoro_active=True)

        self.assertNotEqual(px_connected, px_paused)
        self.assertNotEqual(px_connected, px_disconnected)
        self.assertNotEqual(px_connected, px_low_bat)
        self.assertNotEqual(px_paused, px_disconnected)
        # Low battery and paused both use amber ring.
        self.assertEqual(px_paused, px_low_bat)
        # Pomodoro dot changes pixels.
        self.assertNotEqual(px_connected, px_pomo)

    def test_invalid_size_raises(self) -> None:
        with self.assertRaises(ValueError):
            render_sni_icon_pixmap(True, 50, size=0)


class TestBuildMenuItems(unittest.TestCase):
    def test_connected_idle_menu_structure(self) -> None:
        status = {
            "connected": True,
            "paused": False,
            "battery_percent": 92,
            "battery_charging": False,
            "rssi": -66,
            "pomodoro": {"active": False, "phase": "idle", "remaining_seconds": 0},
        }
        items = build_menu_items(status)
        self.assertEqual(len(items), 7)

        self.assertEqual(items[0]["id"], MENU_ID_STATUS)
        self.assertFalse(items[0]["enabled"])
        self.assertEqual(items[0]["label"], "Connected · Battery 92% · -66 dBm")

        self.assertEqual(items[1]["id"], MENU_ID_POMODORO)
        self.assertTrue(items[1]["enabled"])
        self.assertEqual(items[1]["label"], "Start Pomodoro (25/5)")
        self.assertEqual(items[1]["action"], "pomodoro_start")

        self.assertEqual(items[2]["id"], MENU_ID_SYNC_TIME)
        self.assertTrue(items[2]["enabled"])

        self.assertEqual(items[3]["id"], MENU_ID_FIND_WATCH)
        self.assertTrue(items[3]["enabled"])

        self.assertEqual(items[4]["id"], MENU_ID_SEPARATOR)
        self.assertEqual(items[4]["type"], "separator")

        self.assertEqual(items[5]["id"], MENU_ID_OPEN_STUDIO)
        self.assertEqual(items[5]["label"], "Open WatchCtl Studio")

        self.assertEqual(items[6]["id"], MENU_ID_QUIT)
        self.assertEqual(items[6]["label"], "Quit Indicator")

    def test_active_pomodoro_toggles_stop_label(self) -> None:
        status = {
            "connected": True,
            "paused": False,
            "battery_percent": 80,
            "pomodoro": {"active": True, "phase": "work", "remaining_seconds": 1120},
        }
        items = build_menu_items(status)
        self.assertEqual(items[1]["label"], "Stop Pomodoro (work · 18:40)")
        self.assertEqual(items[1]["action"], "pomodoro_stop")


class TestMenuActionDispatch(unittest.TestCase):
    def test_dispatch_all_actions(self) -> None:
        client = MagicMock()
        launch_cb = MagicMock()
        quit_cb = MagicMock()
        done_cb = MagicMock()

        idle_status = {
            "connected": True,
            "paused": False,
            "battery_percent": 90,
            "pomodoro": {"active": False, "phase": "idle", "remaining_seconds": 0},
        }
        active_status = {
            "connected": True,
            "paused": False,
            "battery_percent": 90,
            "pomodoro": {"active": True, "phase": "work", "remaining_seconds": 300},
        }

        self.assertEqual(
            dispatch_menu_action(MENU_ID_POMODORO, idle_status, client, on_done=done_cb),
            "pomodoro_start",
        )
        client.pomodoro_start.assert_called_once_with(on_done=done_cb)

        self.assertEqual(
            dispatch_menu_action(MENU_ID_POMODORO, active_status, client, on_done=done_cb),
            "pomodoro_stop",
        )
        client.pomodoro_stop.assert_called_once_with(on_done=done_cb)

        self.assertEqual(
            dispatch_menu_action(MENU_ID_SYNC_TIME, idle_status, client, on_done=done_cb),
            "sync_time",
        )
        client.sync_time.assert_called_once_with(on_done=done_cb)

        self.assertEqual(
            dispatch_menu_action(MENU_ID_FIND_WATCH, idle_status, client, on_done=done_cb),
            "find_watch",
        )
        client.set_find.assert_called_once_with(True, on_done=done_cb)

        self.assertEqual(
            dispatch_menu_action(
                MENU_ID_OPEN_STUDIO, idle_status, client, on_open_studio=launch_cb
            ),
            "open_studio",
        )
        launch_cb.assert_called_once_with()

        self.assertEqual(
            dispatch_menu_action(MENU_ID_QUIT, idle_status, client, on_quit=quit_cb),
            "quit",
        )
        quit_cb.assert_called_once_with()

        # Non-actionable items return None.
        self.assertIsNone(dispatch_menu_action(MENU_ID_STATUS, idle_status, client))
        self.assertIsNone(dispatch_menu_action(MENU_ID_SEPARATOR, idle_status, client))


class TestIndicatorStateAndCli(unittest.TestCase):
    def test_update_status_only_bumps_revision_on_change(self) -> None:
        client = MagicMock()
        ind = WatchTrayIndicator(client=client)
        s1 = {"connected": True, "paused": False, "battery_percent": 90, "rssi": -65}
        self.assertTrue(ind._update_status(s1))
        rev = ind._menu_revision
        # Identical snapshot should not bump revision.
        self.assertFalse(ind._update_status(dict(s1)))
        self.assertEqual(ind._menu_revision, rev)
        # Battery change should bump revision.
        s2 = dict(s1, battery_percent=89)
        self.assertTrue(ind._update_status(s2))
        self.assertEqual(ind._menu_revision, rev + 1)

    def test_cli_once_mode_offline(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["--once", "--socket", "/tmp/nonexistent-watchd-test.sock"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("Label:   Offline", out)
        self.assertIn("Open WatchCtl Studio", out)


if __name__ == "__main__":
    unittest.main()
