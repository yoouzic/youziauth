import ctypes as ct
import unittest
from unittest.mock import Mock, patch

import windows_network_events as events


class NetworkEventTests(unittest.TestCase):
    def setUp(self):
        self.ip, self.wifi = Mock(), Mock()
        self.ip.NotifyNetworkConnectivityHintChange.return_value = 0
        self.ip.NotifyUnicastIpAddressChange.return_value = 0
        self.ip.CancelMibChangeNotify2.return_value = 0
        self.wifi.WlanOpenHandle.return_value = 0
        self.wifi.WlanRegisterNotification.return_value = 0
        self.wifi.WlanCloseHandle.return_value = 0
        loader = patch.object(events, "_load", {"iphlpapi.dll": self.ip,
                                                 "wlanapi.dll": self.wifi}.__getitem__)
        loader.start()
        self.addCleanup(loader.stop)
        self.change = Mock()

    def test_only_connectivity_improvements_wake_the_worker(self):
        with events.watch_network_changes(self.change):
            callback, _, initial, handle = self.ip.NotifyNetworkConnectivityHintChange.call_args.args
            self.assertTrue(initial)
            self.ip.NotifyUnicastIpAddressChange.assert_not_called()
            self.assertEqual(ct.sizeof(events._Hint), 12)
            for level, expected in [(3, 0), (3, 0), (4, 0), (2, 0), (1, 0),
                                    (2, 1), (4, 2), (3, 3), (1, 3), (3, 4),
                                    (1, 4), (4, 5), (2, 5), (3, 6), (0, 6), (5, 6),
                                    (1, 6), (0, 6), (2, 7)]:
                callback(None, events._Hint(level, 1))
                callback(None, events._Hint(level, 2))
                self.assertEqual(self.change.call_count, expected)
            self.change.assert_called_with()
        self.ip.CancelMibChangeNotify2.assert_called_once_with(handle._obj)

    def test_wifi_can_wake_with_no_ip_change_and_ignores_failed_or_short_events(self):
        with events.watch_network_changes(self.change):
            handle, source, ignore, callback, *_ = self.wifi.WlanRegisterNotification.call_args.args
            self.assertEqual(source, 8)
            self.assertTrue(ignore)
            payload = (ct.c_uint32 * 141)()
            event = events._Notification(source=8, code=10, size=ct.sizeof(payload))
            callback(None, None)
            callback(ct.byref(event), None)
            event.data = ct.addressof(payload)
            for event.source, event.code, event.size, payload[140] in [
                (16, 10, 564, 0), (8, 7, 564, 0), (8, 21, 564, 0),
                (8, 10, 563, 0), (8, 10, 564, 1),
            ]:
                callback(ct.byref(event), None)
            self.change.assert_not_called()
            payload[140] = 0
            callback(ct.byref(event), None)
            self.change.assert_called_once_with()
        self.wifi.WlanCloseHandle.assert_called_once_with(handle, None)

    def test_old_windows_and_failed_hint_registration_fall_back_to_ipv4_add(self):
        for error in (AttributeError, 5):
            with self.subTest(error=error):
                self.ip.NotifyNetworkConnectivityHintChange.side_effect = [error]
                self.change.reset_mock()
                with events.watch_network_changes(self.change):
                    family, callback, _, initial, _ = self.ip.NotifyUnicastIpAddressChange.call_args.args
                    self.assertEqual(family, 2)
                    self.assertFalse(initial)
                    for change in (0, 2, 3, 1):
                        callback(None, None, change)
                    self.change.assert_called_once_with()

    def test_unavailable_wifi_does_not_break_ip_and_body_exception_closes_both(self):
        self.wifi.WlanRegisterNotification.return_value = 5
        with self.assertRaisesRegex(RuntimeError, "body"):
            with events.watch_network_changes(self.change):
                self.wifi.WlanCloseHandle.assert_called_once()
                callback = self.ip.NotifyNetworkConnectivityHintChange.call_args.args[0]
                callback(None, events._Hint(1))
                callback(None, events._Hint(2))
                self.change.assert_called_once_with()
                raise RuntimeError("body")
        self.ip.CancelMibChangeNotify2.assert_called_once()
        self.wifi.WlanCloseHandle.assert_called_once()

    def test_closed_callback_is_inert_and_pinned_if_cancel_fails(self):
        self.ip.CancelMibChangeNotify2.return_value = 5
        with patch.object(events, "_uncancelled", []) as pinned:
            with events.watch_network_changes(self.change):
                callback = self.ip.NotifyNetworkConnectivityHintChange.call_args.args[0]
                callback(None, events._Hint(1))
            self.assertEqual(pinned, [callback])
            callback(None, events._Hint(3))
            self.change.assert_not_called()

    def test_no_native_support_still_runs_the_body(self):
        for loader in (None, Mock(side_effect=OSError)):
            with patch.object(events, "_load", loader), events.watch_network_changes(self.change):
                self.change.assert_not_called()
        self.ip.CancelMibChangeNotify2.assert_not_called()
        self.wifi.WlanCloseHandle.assert_not_called()


if __name__ == "__main__":
    unittest.main()
