"""Check-in adapter for the 2026 SWU ehall student-services platform.

The dorm check-in moved from the old ``of.swu.edu.cn`` fighter form to the
``swmcqdkappswu`` application on ``ehallxgdt.swu.edu.cn``.  The new application
is a Wisedu mobile page behind a RiverSecurity-style dynamic WAF:

* authentication is a CAS session (no fighter token header);
* every API call is signed in the browser by the WAF script (the added
  ``ZUY2FAwZ=`` query value differs per request), so plain HTTP replay fails;
* a headless browser launched through ``dorm_login.owned_browser`` passes the
  dynamic protection, while a plain ``playwright.chromium.launch`` does not
  reliably do so;
* the check-in points and the submitted coordinates are BD09 (Baidu), not the
  GCJ02 frame used by the legacy form.

This module therefore performs every API call through a short-lived browser
session.  Login is handled by :mod:`ehall_login`; this module only maps the two
documented endpoints used by the app:

    POST .../MobileJrqdController/getKqInfo.do   (read)
    POST .../MobileJrqdController/addKqInfo.do   (write)

The API methods keep the same shape as ``dorm_api.SwuApi`` so the existing
engine can use the adapter without knowing about the transport.
"""
from __future__ import annotations

import json
import math
import re
import threading
import time
from urllib.parse import urlsplit

from dorm_checkin import CheckinError, Task, parse_time
from dorm_location import bd09_to_gcj02, distance_metres, gcj02_to_bd09
import dorm_login


ORIGIN = 'https://ehallxgdt.swu.edu.cn'
APP_PATH = '/xsfwdt/sys/swmcqdkappswu/*default/index.do'
APP_URL = ORIGIN + APP_PATH
API_ROOT = '/xsfwdt/sys/swmcqdkappswu/MobileJrqdController/'
GET_KQ_PATH = API_ROOT + 'getKqInfo.do'
ADD_KQ_PATH = API_ROOT + 'addKqInfo.do'

# This marker keeps a legacy fighter token from being mistaken for an ehall
# browser session.  The value after the colon is the student number; the token
# itself is only a local lookup key, never sent to the school.
TOKEN_PREFIX = 'ehall-session-v1:'

APP_HOST = 'ehallxgdt.swu.edu.cn'
LOGIN_HOSTS = ('uaaap.swu.edu.cn', 'idm.swu.edu.cn')

# Page load includes the WAF challenge and the SPA bootstrap.  Keep it finite:
# the engine retries on a transient failure, while a wrong URL or an expired
# session must not occupy the worker indefinitely.
APP_LOAD_SECONDS = 45

_JS_POST = """async (args) => {
    const response = await fetch(args.url, {
        method: 'POST',
        headers: {'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8'},
        body: 'data=' + encodeURIComponent(JSON.stringify(args.data || {})),
        credentials: 'include'
    });
    return {status: response.status, url: response.url, text: await response.text()};
}"""

_JS_IDENTITY = """() => {
    const params = window.pageMeta && window.pageMeta.params;
    return (params && params.userId) || window.userId || '';
}"""

_IDENTITY_PLACEHOLDERS = frozenset({'null', 'undefined', 'none', 'nan', '0'})


def clean_identity(value):
    """Return a usable student id, ignoring shell placeholder values.

    The ehall page sometimes exposes the literal string "null" as ``userId``
    while the authenticated app shell is still loading.  It is truthy in
    JavaScript and used to be accepted as a student id, saving a session for
    the bogus student "null".  Never treat a placeholder as an identity.
    """
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return ''
    text = str(value).strip()
    if not text or text.lower() in _IDENTITY_PLACEHOLDERS:
        return ''
    return text


def _as_float(value, label):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise CheckinError('error', f'学校打卡点的{label}数据无效，已停止') from None
    if not math.isfinite(number):
        raise CheckinError('error', f'学校打卡点的{label}数据无效，已停止')
    return number


def _date_prefix(value):
    match = re.match(r'(\d{4}-\d{2}-\d{2})', str(value or ''))
    return match.group(1) if match else ''


def _checked_in(data, date, student=''):
    """Whether ``data`` says this student has already checked in for ``date``."""
    if not isinstance(data, dict):
        return False
    info = data.get('QD_INFO')
    if not isinstance(info, dict) or str(info.get('HAS_QD')) != '1':
        return False
    if student and info.get('XSBH') and str(info['XSBH']) != str(student):
        return False
    stamped = _date_prefix(info.get('DKSJ'))
    return not stamped or stamped == date


def task_from_payload(data, student, current):
    """Map ``getKqInfo`` data to the engine's Task, or None when no task is published."""
    if not isinstance(data, dict):
        raise CheckinError('error', '学校打卡信息格式不正确')
    student = str(student or '')
    if not student:
        raise CheckinError('error', '登录身份不明确，请重新登录')

    config = data.get('CONFIG_INFO')
    if not isinstance(config, dict) or not config:
        return None
    locations = data.get('DD_LIST')
    if not isinstance(locations, list) or not locations:
        return None
    info = data.get('QD_INFO') if isinstance(data.get('QD_INFO'), dict) else {}
    if info.get('XSBH') and str(info['XSBH']) != student:
        raise CheckinError('error', '任务账号与登录账号不一致，已停止')

    points = []
    names = []
    for item in locations:
        if not isinstance(item, dict):
            raise CheckinError('error', '学校打卡点数据不完整，已停止')
        if item.get('XSBH') and str(item['XSBH']) != student:
            raise CheckinError('error', '任务账号与登录账号不一致，已停止')
        code = str(item.get('DDDM') or '').strip()
        name = str(item.get('QDDD') or item.get('DDDM_DISPLAY') or '').strip()
        if not code or not name:
            raise CheckinError('error', '学校打卡点数据不完整，已停止')
        latitude = _as_float(item.get('WDZB'), '纬度')
        longitude = _as_float(item.get('JDZB'), '经度')
        radius = _as_float(item.get('YXFW'), '范围')
        if not (-90 <= latitude <= 90 and -180 <= longitude <= 180) or radius <= 0:
            raise CheckinError('error', '学校打卡点数据无效，已停止')
        points.append((code, name, latitude, longitude, radius))
        names.append(name)

    start = str(config.get('DKKSSJ') or '').strip()
    end = str(config.get('DKJSSJ') or '').strip()
    try:
        if parse_time(start) >= parse_time(end):
            raise ValueError
    except ValueError:
        raise CheckinError('error', '学校打卡时段不明确，已停止') from None

    date = current.date().isoformat()
    first = points[0]
    # The existing map picker works in WGS84 and converts the task's GCJ02 point.
    # Convert the first BD09 point to GCJ02 here so that view stays correct.
    ui_lat, ui_lng = bd09_to_gcj02(first[2], first[3])
    return Task(
        id=first[0], form_id='', publish_id='', student=student, date=date,
        title='今日查寝打卡', start=start, end=end,
        signed=_checked_in(data, date, student),
        address='、'.join(names), radius=f'{first[4]:g}', dorm_form='',
        latitude=f'{ui_lat:.8f}', longitude=f'{ui_lng:.8f}', points=tuple(points),
    )


def _baidu_position(position):
    """Convert the engine's GCJ02 position to the BD09 tuple the new form accepts."""
    try:
        latitude = float(position['latitude'])
        longitude = float(position['longitude'])
    except (KeyError, TypeError, ValueError):
        raise CheckinError('location_required', '定位数据无效，未提交') from None
    if (not math.isfinite(latitude) or not math.isfinite(longitude)
            or not -90 <= latitude <= 90 or not -180 <= longitude <= 180):
        raise CheckinError('location_required', '定位数据无效，未提交')
    return gcj02_to_bd09(latitude, longitude)


def select_checkin_point(task, position):
    """Pick the first published point within its own radius; raise when none matches."""
    if not getattr(task, 'points', ()):
        raise CheckinError('error', '学校未公布今日打卡范围，已停止')
    bd_latitude, bd_longitude = _baidu_position(position)
    for point in task.points:
        code, name, latitude, longitude, radius = point
        if distance_metres(bd_latitude, bd_longitude, latitude, longitude) <= radius:
            return point, (bd_latitude, bd_longitude)
    raise CheckinError('location_required', '当前位置不在学校打卡范围内，未提交')


def checkin_payload(task, position, address=''):
    """Build the exact JSON document the mobile page sends to ``addKqInfo.do``."""
    point, (bd_latitude, bd_longitude) = select_checkin_point(task, position)
    place = str(address or position.get('address') or point[1] or '').strip()
    if not place:
        place = '校内打卡'
    return {
        'DDDM': point[0],
        'QDDZ': place[:120],
        'JDZB': bd_longitude,
        'WDZB': bd_latitude,
    }


def is_checked_in(data, task):
    return _checked_in(data, task.date, task.student)


class EhallApi:
    """Engine-facing API that runs the WAF-signed endpoints in a browser page."""

    def __init__(self, store=None, cancel=None):
        self.store = store
        self.cancel = cancel

    def _session(self, token):
        if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX):
            raise CheckinError('login_required', '学校登录已失效，请重新登录')
        if self.store is None:
            raise CheckinError('login_required', '学校登录已失效，请重新登录')
        try:
            session = self.store.browser_session(token)
        except CheckinError:
            raise CheckinError('login_required', '学校登录已失效，请重新登录') from None
        if (not isinstance(session, dict) or not session.get('student')
                or not isinstance(session.get('cookies'), list) or not session['cookies']):
            raise CheckinError('login_required', '学校登录已失效，请重新登录')
        return session

    def user(self, token):
        session = self._session(token)
        return str(session['student'])

    def today(self, token, student, current):
        session = self._session(token)
        if str(session['student']) != str(student):
            raise CheckinError('login_required', '登录账号与当前会话不一致，请重新登录')
        data = self._call(token, GET_KQ_PATH, {})
        return task_from_payload(data, student, current)

    def verify(self, token, task, position):
        # The new application has no separate server-side verify endpoint.  Its
        # page performs exactly this distance check before calling addKqInfo, so
        # refuse an out-of-range point locally before any write is attempted.
        select_checkin_point(task, position)

    def submit(self, token, task, position):
        payload = checkin_payload(task, position)
        self._call(token, ADD_KQ_PATH, payload)
        return True

    def is_signed(self, token, task):
        data = self._call(token, GET_KQ_PATH, {})
        return is_checked_in(data, task)

    # -- browser transport -------------------------------------------------
    def _call(self, token, path, data):
        session = self._session(token)
        student = str(session['student'])
        cookies = session['cookies']
        cancel = self.cancel if self.cancel is not None else threading.Event()
        try:
            from playwright.sync_api import sync_playwright  # noqa: PLC0415
        except ImportError:
            raise CheckinError(
                'error', '缺少打卡组件，请安装 requirements-dorm.txt 中的依赖或使用完整安装包') from None

        try:
            with sync_playwright() as playwright:
                with dorm_login.owned_browser(playwright, cancel, headless=True) as browser:
                    context = browser.contexts[0]
                    try:
                        context.add_cookies(cookies)
                    except Exception:
                        raise CheckinError('login_required', '学校登录已失效，请重新登录') from None
                    page = context.pages[0] if context.pages else context.new_page()
                    dorm_login.disguise_headless(page)
                    try:
                        page.goto(APP_URL, wait_until='domcontentloaded', timeout=60000)
                    except Exception:
                        if cancel.is_set():
                            raise CheckinError('cancelled', '操作已取消') from None
                        raise CheckinError(
                            'network_error', '打卡页面未能加载，请检查网络后重试') from None

                    identity = self._await_app(page, cancel)
                    if identity != student:
                        if not identity:
                            raise CheckinError('login_required', '学校登录已失效，请重新登录')
                        raise CheckinError('login_required', '登录账号与当前会话不一致，请重新登录')

                    try:
                        raw = page.evaluate(_JS_POST, {'url': ORIGIN + path, 'data': data})
                    except Exception:
                        if cancel.is_set():
                            raise CheckinError('cancelled', '操作已取消') from None
                        raise CheckinError(
                            'network_error', '学校接口调用未完成，请稍后重试') from None
                    finally:
                        # The API response (and the WAF) may rotate cookies.  Save
                        # what the browser holds after the call.
                        try:
                            refreshed = dorm_login.school_cookies(context.cookies())
                            if refreshed:
                                self.store.save_browser_session(token, student, refreshed)
                        except Exception:
                            pass          # a refreshed session is nice-to-have, not required
        except CheckinError:
            raise
        except Exception:
            if cancel.is_set():
                raise CheckinError('cancelled', '操作已取消') from None
            raise CheckinError('network_error', '学校接口调用未完成，请稍后重试') from None
        return self._parse_response(raw)

    def _await_app(self, page, cancel):
        """Wait for the authenticated app shell; return its student id or raise."""
        deadline = time.monotonic() + APP_LOAD_SECONDS
        while time.monotonic() < deadline:
            if cancel.is_set():
                raise CheckinError('cancelled', '操作已取消')
            if page.is_closed():
                raise CheckinError('cancelled', '操作已取消')
            try:
                url = page.url
                parts = urlsplit(url)
                host = (parts.hostname or '').lower()
                if host in LOGIN_HOSTS:
                    raise CheckinError('login_required', '学校登录已失效，请重新登录')
                if host == APP_HOST:
                    identity = clean_identity(page.evaluate(_JS_IDENTITY))
                    if identity:
                        return identity
                    if page.title() in ('400', '403', '412'):
                        raise CheckinError('error', '学校打卡页面拒绝访问，请稍后重试')
            except CheckinError:
                raise
            except Exception:
                pass                  # navigation in progress destroys the JS context
            page.wait_for_timeout(500)
        raise CheckinError('network_error', '学校打卡页面未能加载，请稍后重试')

    @staticmethod
    def _parse_response(raw):
        if not isinstance(raw, dict):
            raise CheckinError('network_error', '学校接口返回格式不正确，请稍后重试')
        status = raw.get('status')
        url = str(raw.get('url') or '')
        text = raw.get('text')
        if 'uaaap.swu.edu.cn' in url or 'idm.swu.edu.cn' in url:
            raise CheckinError('login_required', '学校登录已失效，请重新登录')
        if status in (401, 403):
            raise CheckinError('login_required', '学校登录已失效，请重新登录')
        if not isinstance(status, int) or status >= 400:
            raise CheckinError('network_error', f'学校接口暂不可用（HTTP {status}），请稍后重试')
        try:
            result = json.loads(text)
        except (TypeError, ValueError):
            raise CheckinError('network_error', '学校接口返回格式不正确，请稍后重试') from None
        if not isinstance(result, dict):
            raise CheckinError('network_error', '学校接口返回格式不正确，请稍后重试')
        code = str(result.get('code'))
        if code == '0':
            return result.get('data')
        message = str(result.get('msg') or '')
        if code in ('401', '403') or any(word in message for word in ('登录', '会话', '认证')):
            raise CheckinError('login_required', '学校登录已失效，请重新登录')
        raise CheckinError('error', '学校接口未确认操作，请在学校页面核实', detail=f'code={code}')
