import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from dorm_checkin import CheckinError
import ehall_login


class FakePage:
    url = 'https://uaaap.swu.edu.cn/cas/login?service=https%3A%2F%2Fehallxgdt.swu.edu.cn'

    def wait_for_timeout(self, milliseconds):
        pass


class FakeContext:
    def __init__(self, page):
        self.pages = [page]

    def add_cookies(self, cookies):
        pass

    def clear_cookies(self):
        pass


class FakeBrowser:
    def __init__(self):
        self.contexts = [FakeContext(FakePage())]


class FakeStore:
    def __init__(self, root):
        self.root = Path(root)
        self.cleared = False

    def token(self):
        return ''

    def browser_session(self, token):
        return None

    def clear_browser_session(self):
        self.cleared = True

    def save_browser_session(self, *args, **kwargs):
        pass


class _ContextManager:
    def __init__(self, value):
        self.value = value

    def __enter__(self):
        return self.value

    def __exit__(self, *exc):
        return False


class LoginFailureClassificationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = FakeStore(directory.name)
        self.credentials = SimpleNamespace(username='u', password='p')
        self.cancel = threading.Event()
        self.browser = FakeBrowser()

    def run_login(self, *, entered, on_idm):
        playwright = types.ModuleType('playwright')
        sync_api = types.ModuleType('playwright.sync_api')
        sync_api.sync_playwright = lambda: _ContextManager(object())
        playwright.sync_api = sync_api
        with patch.dict(sys.modules, {'playwright': playwright, 'playwright.sync_api': sync_api}), \
             patch.object(ehall_login.dorm_login, 'owned_browser',
                          return_value=_ContextManager(self.browser)), \
             patch.object(ehall_login.dorm_login, 'disguise_headless', return_value=False), \
             patch.object(ehall_login, '_open_service', return_value=None), \
             patch.object(ehall_login.dorm_login, 'enter_idm_login', return_value=entered), \
             patch.object(ehall_login.idm_login, 'on_idm_login_page', return_value=on_idm):
            return ehall_login.login(
                self.store, None, self.cancel, interactive=False,
                idm_credentials=self.credentials)

    def test_failure_to_reach_the_unified_login_page_is_a_network_error(self):
        with self.assertRaises(CheckinError) as caught:
            self.run_login(entered=False, on_idm=False)
        self.assertEqual(caught.exception.state, 'network_error')
        self.assertFalse(self.store.cleared)

    def test_school_credential_refusal_stays_login_required(self):
        attempted = SimpleNamespace(ok=False, reason='bad_credentials', attempts=[])
        with patch.object(ehall_login.idm_login, 'attempt_silent_login',
                          return_value=attempted):
            with self.assertRaises(CheckinError) as caught:
                self.run_login(entered=True, on_idm=True)
        self.assertEqual(caught.exception.state, 'login_required')
        self.assertTrue(self.store.cleared)


if __name__ == '__main__':
    unittest.main()
