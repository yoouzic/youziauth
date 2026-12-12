"""Exercise local monitors with fake link notifications and no network or user data."""

import queue
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import campus_auth as auth
import campus_auth_gui as gui
import campus_auth_web as web
import desktop_bridge as desktop
from network_probe import NetworkObservation


ONLINE = NetworkObservation(True, False, True)
OFFLINE = NetworkObservation(False, False, False)
PORTAL = NetworkObservation(False, True, False)


class LocalReconnectTests(unittest.TestCase):
    def setUp(self):
        self.config = auth.AuthConfig(username="test", check_interval_seconds=600)
        self.client = Mock(config=self.config)
        self.client.check_status.return_value = auth.AuthStatus.AUTHENTICATED
        self.client.login.return_value = auth.LoginResult(False, "账号或密码错误")
        self.logger = Mock()
        self.probe = Mock()
        self.stop, self.wake = threading.Event(), threading.Event()
        self.watching = False
        self.watcher = self.enterContext(patch("network_reconnect.watch_reconnect", side_effect=self.watch))
        self.enterContext(patch("network_probe.NetworkProbe", return_value=self.probe))
        self.enterContext(patch.object(auth, "CampusAuthClient", return_value=self.client))
        self.enterContext(patch.object(auth, "configure_logging", return_value=self.logger))

    @contextmanager
    def watch(self, wake):
        self.assertFalse(self.watching)
        self.watching = True
        self.current_wake = wake
        try:
            yield
        finally:
            self.watching = False

    def monitor(self, report):
        auth.run_local_monitor(self.client, self.logger, self.stop, self.wake, report=report)
        self.assertFalse(self.watching)

    def test_link_events_wake_one_existing_worker_and_skip_login_on_a_hotspot(self):
        self.probe.observe.return_value = ONLINE
        reports = []

        def report(ok, message):
            reports.append(ok)
            if len(reports) == 1:
                self.current_wake.set()
                self.current_wake.set()
            else:
                self.stop.set()

        self.monitor(report)
        self.assertEqual(reports, [True, True])
        self.client.check_status.assert_called_once_with()
        self.client.login.assert_not_called()
        self.probe.observe.assert_called_once()
        self.watcher.assert_called_once()

    def test_switch_during_probe_discards_obsolete_result_and_stopping_wins(self):
        def observe(config):
            if self.probe.observe.call_count == 2:
                self.stop.set()
            self.wake.set()
            return PORTAL

        self.probe.observe.side_effect = observe
        self.wake.set()
        self.monitor(Mock())
        self.assertEqual(self.probe.observe.call_count, 2)
        self.client.check_status.assert_not_called()
        self.client.login.assert_not_called()

    def test_change_during_portal_check_never_posts_to_the_old_network(self):
        def switching():
            self.wake.set()
            return auth.AuthStatus.UNAUTHENTICATED

        self.client.check_status.side_effect = switching
        self.probe.observe.return_value = ONLINE
        self.monitor(lambda ok, message: self.stop.set())
        self.probe.observe.assert_called_once()
        self.client.login.assert_not_called()

    def test_uncertain_session_and_unreachable_portal_do_not_trigger_login(self):
        for observation in (NetworkObservation(True, False, False), OFFLINE):
            with self.subTest(observation=observation):
                self.stop.clear()
                self.wake.set()
                self.probe.observe.return_value = observation
                self.client.check_status.return_value = auth.AuthStatus.UNKNOWN
                self.monitor(lambda ok, message: self.stop.set())
                self.client.login.assert_not_called()

    def test_wifi_before_dhcp_rechecks_connectivity_then_uses_the_normal_interval(self):
        self.wake.set()
        self.probe.observe.side_effect = [OFFLINE] * 5 + [ONLINE]
        waits = []
        reports = []

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 6:
                self.stop.set()

        with patch.object(self.wake, "wait", side_effect=wait):
            self.monitor(lambda ok, message: reports.append((ok, message)))
        self.assertEqual(waits, [2, 5, 10, 15, 600, 600])
        self.assertEqual(self.probe.observe.call_count, 6)
        self.client.check_status.assert_not_called()
        self.client.login.assert_not_called()
        self.assertIn("等待网络", reports[0][1])
        self.assertTrue(reports[-1][0])
        self.logger.info.assert_called_once_with("network connection changed; checking connectivity now")

    def test_dhcp_completes_then_a_temporary_login_error_keeps_the_regular_interval(self):
        self.wake.set()
        self.probe.observe.side_effect = [OFFLINE, PORTAL]
        self.client.check_status.return_value = auth.AuthStatus.UNAUTHENTICATED
        self.client.login.return_value = auth.LoginResult(False, "请稍后再试")
        waits = []

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                self.stop.set()

        with patch.object(self.wake, "wait", side_effect=wait):
            self.monitor(Mock())
        self.assertEqual(waits, [2, 600])
        self.client.login.assert_called_once_with()

    def test_stopping_during_dhcp_wait_cancels_all_future_checks(self):
        self.probe.observe.return_value = OFFLINE
        self.wake.set()

        def stop(seconds):
            self.stop.set()
            self.wake.set()

        with patch.object(self.wake, "wait", side_effect=stop) as wait:
            self.monitor(Mock())
        wait.assert_called_once_with(2)
        self.probe.observe.assert_called_once()
        self.client.login.assert_not_called()

    def test_a_confirmed_missing_session_can_log_in_but_refusal_halts_even_with_a_wake(self):
        self.wake.set()
        self.probe.observe.return_value = NetworkObservation(True, False, False)
        self.client.check_status.return_value = auth.AuthStatus.UNAUTHENTICATED
        self.client.login.side_effect = lambda: (self.wake.set(), self.client.login.return_value)[1]
        report = Mock()
        self.monitor(report)
        self.client.login.assert_called_once_with()
        report.assert_called_once()
        self.assertIn("密码", report.call_args.args[1])

    def test_cli_stops_on_permanent_refusal_and_single_checks_do_not_listen(self):
        self.client.check_status.return_value = auth.AuthStatus.UNAUTHENTICATED
        self.assertFalse(auth.run_once(self.client, self.logger))
        self.watcher.assert_not_called()
        auth.run_forever(self.client, self.logger)
        self.assertEqual(self.client.login.call_count, 2)
        self.watcher.assert_called_once()
        self.assertFalse(self.watching)

    def test_local_desktop_stops_promptly_and_agent_preview_and_single_checks_do_not_listen(self):
        with patch.object(gui, "ensure_user_config", side_effect=lambda p: p), \
                patch.object(gui, "is_startup_enabled", return_value=False), \
                patch.object(gui, "build_auth_config", return_value=self.config):
            bridge = desktop.DesktopBridge(Path("test.ini"), dorm=Mock(), lptiyu=Mock())
            self.addCleanup(bridge._close)
            desktop.PreviewBridge().dispatch("network_start")
            bridge._agent = True
            with patch.object(bridge, "_agent_command") as command:
                bridge.dispatch("network_start")
                command.assert_called_once_with("reload-config")
            bridge._agent = False
            self.assertTrue(bridge.dispatch("network_check")["ok"])
            bridge._worker.join(2)
            self.watcher.assert_not_called()
            started = threading.Event()
            self.client.check_status.side_effect = lambda: (started.set(), auth.AuthStatus.AUTHENTICATED)[1]
            self.assertTrue(bridge.dispatch("network_start")["ok"])
            self.assertTrue(started.wait(2))
            self.assertFalse(bridge.dispatch("network_check")["ok"])
            self.assertTrue(bridge.dispatch("network_stop")["ok"])
            bridge._worker.join(2)
            self.assertFalse(bridge._worker.is_alive())
            self.assertFalse(self.watching)
            self.assertFalse(bridge._network_gate.locked())

    def test_web_and_legacy_gui_keep_the_reason_after_stopping(self):
        self.client.check_status.return_value = auth.AuthStatus.UNAUTHENTICATED
        panel = web.WebAppState(config_path=Path("test.ini"))
        with patch.object(web, "build_auth_config", return_value=self.config), \
                patch.object(web, "load_gui_settings", return_value=gui.GuiSettings()):
            panel.start_monitor()
            panel.worker.join(2)
            self.assertFalse(panel.monitoring)
            self.assertIn("密码", panel.status)
        legacy = gui.CampusAuthGui.__new__(gui.CampusAuthGui)
        legacy.events = queue.Queue()
        legacy.startup_mode = False
        legacy.stop_event, legacy.network_wake = self.stop, self.wake
        legacy._monitor_worker(self.config)
        messages = [value[0] for kind, value in legacy.events.queue if kind == "status"]
        self.assertIn("密码", messages[-1])
        self.assertEqual(self.client.login.call_count, 2)

    def test_web_stop_then_start_cannot_reuse_a_busy_worker(self):
        entered, release = threading.Event(), threading.Event()

        def checking():
            entered.set()
            release.wait(3)
            return auth.AuthStatus.UNAUTHENTICATED

        self.client.check_status.side_effect = checking
        panel = web.WebAppState(config_path=Path("test.ini"))
        with patch.object(web, "build_auth_config", return_value=self.config), \
                patch.object(web, "load_gui_settings", return_value=gui.GuiSettings()):
            panel.start_monitor()
            worker = panel.worker
            try:
                self.assertTrue(entered.wait(2))
                panel.stop_monitor()
                panel.start_monitor()
                panel.run_once_async()
                self.assertIs(panel.worker, worker)
            finally:
                release.set()
                worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertFalse(panel.monitoring)
        self.client.login.assert_not_called()
        self.watcher.assert_called_once()
