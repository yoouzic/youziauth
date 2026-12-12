import logging
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import campus_auth
import campus_auth_agent as agent_module
import network_reconnect
import windows_network_events
from auth_runtime import AttemptKind, AuthAttempt
from network_probe import NetworkObservation


DOWN = NetworkObservation(False, False, False)
PORTAL = NetworkObservation(False, True, False)
ONLINE = NetworkObservation(True, False, True)
PARTIAL = NetworkObservation(True, False, False)
SUCCESS = AuthAttempt(AttemptKind.LOGIN_SUCCEEDED, '已认证')
TEMPORARY = AuthAttempt(AttemptKind.REJECTED, '暂时拒绝')


class ReconnectTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.probe = Mock()
        self.probe.observe.return_value = PORTAL
        self.auth = Mock(return_value=SUCCESS)
        self.verifier = Mock(return_value=campus_auth.AuthStatus.UNAUTHENTICATED)
        self.agent = agent_module.Agent(
            lambda: campus_auth.AuthConfig(username='test', password='fake', check_interval_seconds=60),
            self.probe, self.auth, Path(root) / 'runtime.json', logging.getLogger('test.reconnect'),
            session_verifier=self.verifier, boot_id='offline-test')

    def test_failed_password_is_still_blocked_after_switch_outage_and_recovery(self):
        self.auth.side_effect = [AuthAttempt(AttemptKind.REJECTED, '账号或密码错误'), SUCCESS]
        self.agent.run_cycle()
        for link in (DOWN, PORTAL, ONLINE, PARTIAL, PORTAL):
            self.agent._network_changed.set()
            self.probe.observe.return_value = link
            result = self.agent.run_cycle()
            self.assertTrue(self.agent.login_block_requires_action)
            self.assertEqual(self.auth.call_count, 1)
        self.assertEqual(result.snapshot.detail, '账号或密码错误')
        self.assertEqual(self.agent.retry_now().state, 'online_campus')
        self.assertTrue(self.auth.call_args.kwargs['force_login'])

    def test_confirmed_outage_releases_only_a_temporary_refusal(self):
        self.auth.side_effect = [TEMPORARY, SUCCESS]
        self.probe.observe.side_effect = [PORTAL, OSError('probe failed'), PORTAL, DOWN, PARTIAL, PORTAL]
        self.verifier.return_value = campus_auth.AuthStatus.UNKNOWN
        for _ in range(5):
            self.agent.run_cycle()
            self.assertTrue(self.agent.automatic_login_blocked)
        self.assertEqual(self.agent.run_cycle().snapshot.state, 'online_campus')
        self.assertEqual(self.auth.call_count, 2)
        self.assertFalse(self.auth.call_args.kwargs['force_login'])

    def test_switch_starts_fast_checks_if_dhcp_is_not_ready(self):
        self.agent.network_attempt_index = 9
        self.probe.observe.side_effect = [DOWN, DOWN, ONLINE]
        self.agent._network_changed.set()
        self.assertEqual([self.agent.run_cycle().next_delay for _ in range(3)], [2, 5, 60])
        self.auth.assert_not_called()

    def test_reconnect_can_interrupt_a_five_minute_wait_without_forcing_a_login(self):
        self.auth.side_effect = [AuthAttempt(AttemptKind.LOGIN_UNVERIFIED, '未确认')] * 3
        for _ in range(3):
            result = self.agent.run_cycle()
        self.assertEqual(result.next_delay, 300)
        self.probe.observe.return_value = ONLINE
        with patch.object(windows_network_events, 'watch_network_changes') as watch, \
                network_reconnect.watch_reconnect(self.agent._wake_event, changed=self.agent._network_changed):
            watch.call_args.args[0]()
            self.assertTrue(self.agent._wake_event.wait(3))
            self.assertFalse(self.agent._wait_for_next_cycle(threading.Event(), result.next_delay))
            self.assertEqual(self.agent.run_cycle().snapshot.state, 'online_external')
        self.assertFalse(self.agent._take_pending_force_login())
        self.assertEqual(self.auth.call_count, 3)
        self.assertEqual(self.agent.unverified_logins, 0)

    def test_switch_during_a_stuck_probe_ignores_its_result_and_preserves_manual_retry(self):
        started, release = threading.Event(), threading.Event()

        def old_network(config):
            started.set()
            release.wait(10)
            return PORTAL

        self.probe.observe.side_effect = old_network
        self.agent.request_retry()
        thread = threading.Thread(target=self.agent.run_cycle,
                                  args=(self.agent._take_pending_force_login(),), daemon=True)
        thread.start()
        try:
            self.assertTrue(started.wait(3))
            self.agent._network_changed.set()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(self.agent._prune_probe_threads(), 1)
            self.assertTrue(self.agent._take_pending_force_login())
            self.assertFalse(self.agent._take_pending_force_login())
            self.probe.observe.side_effect = None
            self.probe.observe.return_value = ONLINE
            self.assertEqual(self.agent.run_cycle(force_login=True).snapshot.state, 'online_external')
        finally:
            release.set()
            thread.join(3)
            for probe in self.agent._probe_threads:
                probe.join(3)
        self.auth.assert_not_called()
        self.assertEqual(self.agent.snapshot.state, 'online_external')

    def test_password_refusal_arriving_after_change_is_not_lost(self):
        def in_flight(*args, **kwargs):
            self.agent._network_changed.set()
            return AuthAttempt(AttemptKind.REJECTED, '账号已禁用')

        self.auth.side_effect = in_flight
        self.agent.run_cycle()
        self.agent.run_cycle()
        self.auth.assert_called_once()
        self.assertTrue(self.agent.login_block_requires_action)

    def test_notification_burst_wakes_a_sleeping_monitor_for_one_normal_check(self):
        # Exercise the real callback -> timer -> sleeping service loop rather than
        # calling run_cycle manually. Neither a real pipe nor a school login is used.
        first, second, stop, closed = (threading.Event() for _ in range(4))
        self.auth.side_effect = [TEMPORARY, SUCCESS]
        self.probe.observe.return_value = PARTIAL
        original_wait = self.agent._wait_for_next_cycle
        delays = []

        def waiting(event, delay):
            delays.append(delay)
            (first if len(delays) == 1 else second).set()
            return original_wait(event, delay)

        @contextmanager
        def listen(notify):
            self.notify = notify
            try:
                yield
            finally:
                closed.set()

        self.enterContext(patch.object(self.agent, '_wait_for_next_cycle', waiting))
        self.enterContext(patch.object(windows_network_events, 'watch_network_changes', listen))
        pipe = self.enterContext(patch.object(agent_module, 'NamedPipeServer'))
        pipe.return_value.serve_once.side_effect = stop.wait
        loop = threading.Thread(target=self.agent.serve_forever, args=(stop,), daemon=True)
        loop.start()
        try:
            self.assertTrue(first.wait(5))
            for _ in range(30):
                self.notify()
            self.assertTrue(second.wait(4), 'the link event should interrupt the 60s wait')
            self.assertEqual(self.agent.snapshot.state, 'online_campus')
            self.assertEqual(delays, [60, 60])
            self.assertEqual([c.kwargs['force_login'] for c in self.auth.call_args_list], [False, False])
        finally:
            stop.set()
            loop.join(3)
        self.assertTrue(closed.is_set())
        self.assertFalse(loop.is_alive())

    def test_closing_cancels_deferred_notifications(self):
        wake = threading.Event()
        with patch.object(windows_network_events, 'watch_network_changes') as watch, \
                patch.object(network_reconnect.threading, 'Timer') as timer:
            with network_reconnect.watch_reconnect(wake):
                notify = watch.call_args.args[0]
                notify()
                notify()
            timer.assert_called_once()
            timer.return_value.cancel.assert_called_once_with()
            timer.call_args.args[1]()
            notify()
            timer.assert_called_once()
            self.assertFalse(wake.is_set())
