import io
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import network_probe as net


(FIRST, FIRST_BODY), (SECOND, SECOND_BODY) = net.CONNECTIVITY_PROBES
THIRD, FOURTH = net.DIRECT_204_PROBES
CONFIG = SimpleNamespace(request_timeout_seconds=30, portal_url="http://portal.invalid/")


class PreferredProbeTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.responses = {THIRD: (204, b"")}
        self.portal = Mock(return_value=True)
        self.proxy = Mock(return_value=False)
        self.probe = net.NetworkProbe(portal_check=self.portal, proxy_path_check=self.proxy)
        opener = patch.object(net.DIRECT_OPENER, "open", self.fake_open)
        opener.start()
        self.addCleanup(opener.stop)

    def fake_open(self, request, timeout):
        self.assertEqual(timeout, 8)
        url = request.full_url
        self.requests.append(url)
        if url not in self.responses:
            raise TimeoutError("unreachable")
        status, body = self.responses[url]
        response = io.BytesIO(body)
        response.status = status
        return response

    def test_ten_rounds_recheck_the_working_endpoint_in_twelve_requests(self):
        for _ in range(10):
            self.assertTrue(net.check_external_internet(8))
        self.assertEqual(self.requests, [FIRST, SECOND, THIRD] * 10)

        self.requests.clear()
        for _ in range(10):
            self.assertEqual(self.probe.observe(CONFIG), net.NetworkObservation(True, False, False))
        self.assertEqual(self.requests, [FIRST, SECOND] + [THIRD] * 10)
        self.assertEqual(self.proxy.call_count, 10)
        self.portal.assert_not_called()

    def test_changed_responses_select_a_new_endpoint_then_reset_after_an_outage(self):
        self.probe.observe(CONFIG)
        self.requests.clear()
        self.responses = {
            THIRD: (200, b"sign in"), FIRST: (200, b"sign in"),
            SECOND: (200, SECOND_BODY.encode()),
        }
        self.assertTrue(self.probe.observe(CONFIG).internet_ok)
        self.assertEqual(self.requests, [THIRD, FIRST, SECOND])

        self.requests.clear()
        self.responses = {SECOND: (204, SECOND_BODY.encode())}
        self.assertEqual(self.probe.observe(CONFIG), net.NetworkObservation(False, True, False))
        self.assertEqual(self.requests, [SECOND, FIRST, THIRD, FOURTH])
        self.portal.assert_called_once_with(CONFIG.portal_url, 8)
        self.assertEqual(self.proxy.call_count, 2)

        self.requests.clear()
        self.responses = {FIRST: (200, FIRST_BODY.encode())}
        self.assertTrue(self.probe.observe(CONFIG).internet_ok)
        self.assertEqual(self.requests, [FIRST])

    def test_preference_is_local_to_the_instance_and_custom_checks_remain_in_control(self):
        self.probe.observe(CONFIG)
        self.requests.clear()
        self.responses[FIRST] = (200, FIRST_BODY.encode())
        other = net.NetworkProbe(portal_check=self.portal, proxy_path_check=self.proxy)
        other.observe(CONFIG)
        net.check_external_internet(8)
        self.probe.observe(CONFIG)
        custom = Mock(return_value=True)
        net.NetworkProbe(custom, self.portal, self.proxy).observe(CONFIG)
        custom.assert_called_once_with(8)
        self.assertEqual(self.requests, [FIRST, FIRST, THIRD])
