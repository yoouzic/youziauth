"""Login to the 2026 SWU ehall check-in platform.

The login chain is:

    ehall app  -> uaaap CAS /cas/login?service=...
               -> click 统一认证登录 (the page's _goLogin appends federalEnable=true)
               -> idm.swu.edu.cn/am/UI/Login (4-digit image captcha)
               -> IDM OAuth code -> uaaap CAS consumes it
               -> ehall app session (JSESSIONID)

The IDM password submission deliberately reuses :mod:`idm_login`, which sends it
over plain HTTP and therefore bypasses the WAF that blocks scripted browser
POSTs.  After success, IDM's cookies are transplanted while the uaaap CAS session
cookie is preserved: the CAS server needs that session to consume the OAuth code
it receives from IDM.  The resulting browser session is stored as the account's
encrypted login record, using an ``ehall-session-v1:`` token marker.
"""
from __future__ import annotations

import time
from urllib.parse import urlsplit

from dorm_checkin import CheckinError
from ehall_api import APP_HOST, APP_URL, TOKEN_PREFIX, clean_identity
import dorm_login
import idm_login


ENTRY_SECONDS = 45
POST_AUTH_SECONDS = 35


def _identity(page):
    try:
        value = page.evaluate(
            "() => { const p = window.pageMeta && window.pageMeta.params; "
            "return (p && p.userId) || window.userId || ''; }"
        )
    except Exception:
        return ''
    return clean_identity(value)


def _host_kind(page):
    """Return ``app``, ``login`` or ``other`` from the current page URL."""
    try:
        parts = urlsplit(page.url)
    except Exception:
        return 'other'
    host = (parts.hostname or '').lower()
    if host == APP_HOST:
        return 'app'
    if host in ('uaaap.swu.edu.cn', 'idm.swu.edu.cn'):
        return 'login'
    return 'other'


def _open_service(page, cancel):
    """Open the app and return the identity, or None when CAS asks for login."""
    try:
        page.goto(APP_URL, wait_until='domcontentloaded', timeout=90000)
    except Exception:
        if cancel.is_set():
            raise CheckinError('cancelled', '登录已取消') from None
        raise CheckinError('network_error', '学校打卡页面未能加载，请检查网络后重试') from None
    deadline = time.monotonic() + ENTRY_SECONDS
    while time.monotonic() < deadline:
        if cancel.is_set():
            raise CheckinError('cancelled', '登录已取消')
        if page.is_closed():
            raise CheckinError('cancelled', '登录窗口已关闭')
        kind = _host_kind(page)
        if kind == 'login':
            return None
        if kind == 'app':
            identity = _identity(page)
            if identity:
                return identity
        page.wait_for_timeout(500)
    raise CheckinError('network_error', '学校打卡页面未能加载，请稍后重试')


def _wait_for_app(page, cancel, seconds):
    """Wait until the app shows its authenticated identity; return '' on timeout."""
    deadline = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < deadline:
        if cancel.is_set():
            raise CheckinError('cancelled', '登录已取消')
        if page.is_closed():
            raise CheckinError('cancelled', '登录窗口已关闭')
        if _host_kind(page) == 'app':
            identity = _identity(page)
            if identity:
                return identity
        page.wait_for_timeout(500)
    return ''


def _adopt_idm_cookies(context, cookies):
    """Replace IDM's browser cookies without dropping the pending uaaap CAS session."""
    kept = []
    for cookie in context.cookies():
        host = str(cookie.get('domain') or '').lstrip('.').lower()
        if host == 'idm.swu.edu.cn':
            continue
        if host == 'swu.edu.cn' and cookie.get('name') in cookies:
            continue
        kept.append(cookie)
    context.clear_cookies()
    context.add_cookies(kept)
    context.add_cookies([
        {'name': name, 'value': value, 'domain': '.swu.edu.cn', 'path': '/'}
        for name, value in cookies.items()
    ])


def login(store, api, cancel, timeout=300, *, interactive=True, idm_credentials=None,
          idm_store=None):
    """Login and persist the ehall browser session; return the student number."""
    try:
        session = store.browser_session(store.token())
    except CheckinError:
        if not interactive:
            raise
        session = None
    cookies = session.get('cookies', []) if session else []
    credentials = dorm_login.resolve_idm_credentials(idm_credentials, idm_store)
    if not interactive and not cookies and credentials is None:
        raise CheckinError(
            'login_required', '没有可恢复的学校会话，也没有保存统一认证凭据：请手动登录一次')
    try:
        from playwright.sync_api import sync_playwright  # noqa: PLC0415
    except ImportError:
        raise CheckinError(
            'error', '缺少登录组件，请安装 requirements-dorm.txt 中的依赖或使用完整安装包') from None

    log = dorm_login.attempt_log(store)
    try:
        with sync_playwright() as playwright, \
                dorm_login.owned_browser(playwright, cancel, headless=not interactive) as browser:
            context = browser.contexts[0]
            if cookies:
                context.add_cookies(cookies)
            page = context.pages[0] if context.pages else context.new_page()
            dorm_login.disguise_headless(page)
            log('打开学工平台：' + ('复用已有会话' if cookies else '没有可恢复的会话'))
            try:
                student = _open_service(page, cancel)
            except CheckinError as exc:
                if exc.state == 'network_error' and cookies:
                    log('旧会话未能加载打卡页：清空学校 cookie 后重试')
                    context.clear_cookies()
                    student = _open_service(page, cancel)
                else:
                    raise

            if not student:
                log('学工平台要求统一认证登录')
                page.wait_for_timeout(500)
                silent = None
                if credentials is not None:
                    entered = dorm_login.enter_idm_login(page, cancel, timeout=20)
                    if entered and idm_login.on_idm_login_page(page, wait_ms=10000):
                        def fresh_session():
                            log('重走 SSO 链路换取新会话')
                            context.clear_cookies()
                            _open_service(page, cancel)
                            dorm_login.enter_idm_login(page, cancel, timeout=20)
                            page.wait_for_timeout(1000)

                        silent = idm_login.attempt_silent_login(
                            page, credentials.username, credentials.password,
                            cancel=cancel, fresh_session=fresh_session, log=log,
                        )
                        if silent.ok or silent.reason == 'unconfirmed':
                            _adopt_idm_cookies(context, silent.cookies)
                            target = dorm_login.resume_target(silent.resume_url) or APP_URL
                            log('统一认证通过：接回学工平台会话')
                            page.goto(target, wait_until='domcontentloaded', timeout=90000)
                            student = _wait_for_app(page, cancel, POST_AUTH_SECONDS)
                            if not student:
                                raise CheckinError(
                                    'network_error', '统一认证已完成，但未能进入打卡页面，请重试')
                        else:
                            log(f'静默登录未通过：reason={silent.reason}')
                            if not interactive:
                                message = ('统一认证提示「用户名或密码错误」：请更新已保存的凭据后重试'
                                           if silent.reason == 'bad_credentials'
                                           else '无人值守登录未完成：需要人工验证，或请手动登录一次')
                                raise CheckinError('login_required', message)
                            # Give the user a clean form rather than a stale captcha.
                            if not dorm_login.form_in_use(page):
                                try:
                                    fresh_session()
                                except Exception:
                                    pass
                    elif not interactive:
                        try:
                            where = page.url.split('?', 1)[0]
                        except Exception:
                            where = ''
                        log('未能进入统一认证登录页'
                            + (f'（{where[:120]}）' if where else '')
                            + '：按网络或认证页加载失败处理，不扣自动登录次数')
                        raise CheckinError(
                            'network_error',
                            '未能进入统一认证登录页，可能是网络或认证页面加载失败，稍后自动重试')

                if not student:
                    if not interactive:
                        raise CheckinError('login_required', '需要人工完成学校统一认证登录')
                    student = _wait_for_app(page, cancel, timeout)
                    if not student:
                        raise CheckinError('login_required', '登录等待超时，请重试')

            # The app sets its identity before its final session cookie and the
            # WAF's per-page state have necessarily settled.  Give them a moment
            # before closing this browser; an immediate close can save an
            # incomplete JSESSIONID and make the very next API call look logged out.
            page.wait_for_timeout(2000)
            student = _identity(page) or student
            student = clean_identity(student)
            if not student:
                raise CheckinError(
                    'network_error', '未能确认学工平台登录身份，请稍后重试')
            token = TOKEN_PREFIX + student
            current_cookies = dorm_login.school_cookies(context.cookies())
            if not current_cookies:
                raise CheckinError('login_required', '未能取得学校会话，请重新登录')
            store.save_browser_session(token, student, current_cookies)
            log(f'登录完成：学工平台会话已保存（学号 {student}，cookie {len(current_cookies)} 个）')
            return student
    except CheckinError as exc:
        if not interactive and exc.state == 'login_required':
            store.clear_browser_session()
        raise
    except Exception:
        if not interactive:
            raise CheckinError('error', '登录会话恢复未完成，请稍后重试或手动登录') from None
        raise CheckinError('login_required', '登录未完成，请重新打开登录窗口') from None
