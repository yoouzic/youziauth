import datetime as dt
import unittest
from unittest.mock import patch

from dorm_checkin import CheckinError, SHANGHAI
from dorm_location import bd09_to_gcj02, gcj02_to_bd09
import ehall_api
import ehall_login


STUDENT = '2025001'
BD_LAT, BD_LNG = 29.82747, 106.432539


def payload(*, signed=False, checked_date='2026-12-29', locations=None,
            times=('21:00', '23:30')):
    if locations is None:
        locations = [{
            'XSBH': STUDENT, 'DDDM': 'dorm-1', 'QDDD': '测试宿舍',
            'DDDM_DISPLAY': '测试宿舍', 'WDZB': str(BD_LAT), 'JDZB': str(BD_LNG),
            'YXFW': 200, 'DDLX': '2',
        }]
    info = {
        'XSBH': STUDENT, 'HAS_QD': '1' if signed else '0',
        'DKSJ': f'{checked_date} 22:43:03', 'QDDZ': '测试地址',
    }
    return {
        'DD_LIST': locations,
        'CONFIG_INFO': {'DKKSSJ': times[0], 'DKJSSJ': times[1], 'IN_TIME': '1'},
        'QD_INFO': info,
    }


class TaskMappingTests(unittest.TestCase):
    def setUp(self):
        self.current = dt.datetime(2026, 12, 29, 21, 30, tzinfo=SHANGHAI)

    def test_maps_location_window_and_both_coordinate_frames(self):
        task = ehall_api.task_from_payload(payload(), STUDENT, self.current)
        self.assertEqual(task.id, 'dorm-1')
        self.assertEqual(task.student, STUDENT)
        self.assertEqual(task.date, '2026-12-29')
        self.assertEqual((task.start, task.end), ('21:00', '23:30'))
        self.assertEqual(task.address, '测试宿舍')
        self.assertEqual(task.radius, '200')
        self.assertFalse(task.signed)
        self.assertEqual(task.points[0][0:2], ('dorm-1', '测试宿舍'))
        self.assertAlmostEqual(task.points[0][2], BD_LAT, places=6)
        self.assertAlmostEqual(task.points[0][3], BD_LNG, places=6)
        # The UI map still receives a GCJ02 point; it converts that to WGS84.
        gcj_lat, gcj_lng = bd09_to_gcj02(BD_LAT, BD_LNG)
        self.assertAlmostEqual(float(task.latitude), gcj_lat, places=7)
        self.assertAlmostEqual(float(task.longitude), gcj_lng, places=7)

    def test_signed_record_is_only_for_the_same_day(self):
        current = dt.datetime(2026, 12, 29, 23, 20, tzinfo=SHANGHAI)
        self.assertTrue(ehall_api.task_from_payload(
            payload(signed=True), STUDENT, current).signed)
        self.assertFalse(ehall_api.task_from_payload(
            payload(signed=True, checked_date='2026-12-28'), STUDENT, current).signed)

    def test_multiple_locations_keep_every_acceptable_point(self):
        locations = payload()['DD_LIST'] + [{
            'XSBH': STUDENT, 'DDDM': 'dorm-2', 'QDDD': '第二宿舍',
            'WDZB': '29.828000', 'JDZB': '106.433000', 'YXFW': '150',
        }]
        task = ehall_api.task_from_payload(payload(locations=locations), STUDENT, self.current)
        self.assertEqual(len(task.points), 2)
        self.assertEqual(task.address, '测试宿舍、第二宿舍')
        self.assertEqual(task.radius, '200')

    def test_missing_locations_means_no_task(self):
        self.assertIsNone(ehall_api.task_from_payload(
            payload(locations=[]), STUDENT, self.current))

    def test_missing_or_foreign_owner_is_rejected(self):
        data = payload()
        data['DD_LIST'][0]['XSBH'] = 'someone-else'
        with self.assertRaises(CheckinError):
            ehall_api.task_from_payload(data, STUDENT, self.current)
        data = payload()
        data['QD_INFO']['XSBH'] = 'someone-else'
        with self.assertRaises(CheckinError):
            ehall_api.task_from_payload(data, STUDENT, self.current)

    def test_incomplete_point_is_rejected_instead_of_guessing_a_radius(self):
        data = payload()
        del data['DD_LIST'][0]['YXFW']
        with self.assertRaises(CheckinError):
            ehall_api.task_from_payload(data, STUDENT, self.current)

    def test_invalid_window_is_rejected(self):
        with self.assertRaises(CheckinError):
            ehall_api.task_from_payload(
                payload(times=('21:00', '21:00')), STUDENT, self.current)


class PositionTests(unittest.TestCase):
    def setUp(self):
        self.current = dt.datetime(2026, 12, 29, 21, 30, tzinfo=SHANGHAI)
        self.task = ehall_api.task_from_payload(payload(), STUDENT, self.current)
        self.gcj_lat, self.gcj_lng = bd09_to_gcj02(BD_LAT, BD_LNG)

    def test_conversion_tracks_the_baidu_location(self):
        lat, lng = gcj02_to_bd09(self.gcj_lat, self.gcj_lng)
        self.assertAlmostEqual(lat, BD_LAT, delta=2e-6)
        self.assertAlmostEqual(lng, BD_LNG, delta=2e-6)

    def test_position_inside_radius_is_accepted(self):
        point, (lat, lng) = ehall_api.select_checkin_point(
            self.task, {'latitude': self.gcj_lat, 'longitude': self.gcj_lng})
        self.assertEqual(point[0], 'dorm-1')
        self.assertAlmostEqual(lat, BD_LAT, delta=2e-6)

    def test_far_away_position_is_refused_before_a_write(self):
        with self.assertRaises(CheckinError) as caught:
            ehall_api.select_checkin_point(
                self.task, {'latitude': self.gcj_lat + 0.01, 'longitude': self.gcj_lng})
        self.assertEqual(caught.exception.state, 'location_required')

    def test_payload_uses_the_location_code_and_baidu_coordinates(self):
        request = ehall_api.checkin_payload(
            self.task, {'latitude': self.gcj_lat, 'longitude': self.gcj_lng,
                        'address': '重庆市北碚区天生街道'})
        self.assertEqual(request['DDDM'], 'dorm-1')
        self.assertEqual(request['QDDZ'], '重庆市北碚区天生街道')
        self.assertAlmostEqual(request['WDZB'], BD_LAT, delta=2e-6)
        self.assertAlmostEqual(request['JDZB'], BD_LNG, delta=2e-6)

    def test_payload_falls_back_to_the_school_location_name(self):
        request = ehall_api.checkin_payload(
            self.task, {'latitude': self.gcj_lat, 'longitude': self.gcj_lng})
        self.assertEqual(request['QDDZ'], '测试宿舍')


class ReadbackTests(unittest.TestCase):
    def test_readback_requires_a_same_day_confirmed_record(self):
        from types import SimpleNamespace
        task = SimpleNamespace(date='2026-12-29', student=STUDENT)
        self.assertTrue(ehall_api.is_checked_in(
            payload(signed=True), task))
        self.assertFalse(ehall_api.is_checked_in(
            payload(signed=True, checked_date='2026-12-28'),
            task))
        self.assertFalse(ehall_api.is_checked_in(
            payload(signed=False), task))


class FakeStore:
    def __init__(self, session):
        self.session = session

    def browser_session(self, token):
        return self.session


class ApiFacadeTests(unittest.TestCase):
    def test_legacy_tokens_are_not_mistaken_for_an_ehall_session(self):
        api = ehall_api.EhallApi(FakeStore({'student': STUDENT, 'cookies': [{'name': 'x'}]}))
        with self.assertRaises(CheckinError) as caught:
            api.user('legacy-fighter-token')
        self.assertEqual(caught.exception.state, 'login_required')

    def test_session_without_cookies_is_rejected(self):
        store = FakeStore({'student': STUDENT, 'cookies': []})
        api = ehall_api.EhallApi(store)
        with self.assertRaises(CheckinError):
            api.user(ehall_api.TOKEN_PREFIX + STUDENT)

    def test_user_and_today_use_the_stored_session_then_the_posted_data(self):
        store = FakeStore({'student': STUDENT, 'cookies': [{'name': 'JSESSIONID'}]})
        api = ehall_api.EhallApi(store)
        token = ehall_api.TOKEN_PREFIX + STUDENT
        self.assertEqual(api.user(token), STUDENT)
        current = dt.datetime(2026, 12, 29, 21, 30, tzinfo=SHANGHAI)
        with patch.object(api, '_call', return_value=payload()) as call:
            task = api.today(token, STUDENT, current)
        call.assert_called_once_with(token, ehall_api.GET_KQ_PATH, {})
        self.assertEqual(task.id, 'dorm-1')

    def test_browser_response_classifies_login_and_business_errors(self):
        self.assertEqual(
            ehall_api.EhallApi._parse_response(
                {'status': 200, 'url': 'https://ehallxgdt.swu.edu.cn/x', 'text': '{"code":"0","data":{}}'}),
            {})
        with self.assertRaises(CheckinError) as caught:
            ehall_api.EhallApi._parse_response(
                {'status': 200, 'url': 'https://uaaap.swu.edu.cn/cas/login', 'text': ''})
        self.assertEqual(caught.exception.state, 'login_required')
        with self.assertRaises(CheckinError) as caught:
            ehall_api.EhallApi._parse_response(
                {'status': 200, 'url': 'https://ehallxgdt.swu.edu.cn/x',
                 'text': '{"code":"-1","msg":"未登录"}'})
        self.assertEqual(caught.exception.state, 'login_required')
        with self.assertRaises(CheckinError) as caught:
            ehall_api.EhallApi._parse_response(
                {'status': 200, 'url': 'https://ehallxgdt.swu.edu.cn/x',
                 'text': '{"code":"-1","msg":"非业务时间"}'})
        self.assertEqual(caught.exception.state, 'error')


class FakeCookieContext:
    def __init__(self, cookies):
        self._cookies = list(cookies)

    def cookies(self):
        return list(self._cookies)

    def clear_cookies(self):
        self._cookies = []

    def add_cookies(self, cookies):
        self._cookies.extend(cookies)


class LoginHelperTests(unittest.TestCase):
    def test_idm_adoption_keeps_the_pending_cas_session(self):
        context = FakeCookieContext([
            {'name': 'JSESSIONID', 'value': 'cas-session', 'domain': 'uaaap.swu.edu.cn', 'path': '/cas/'},
            {'name': 'JSESSIONID', 'value': 'idm-session', 'domain': 'idm.swu.edu.cn', 'path': '/am/'},
            {'name': 'AMAuthCookie', 'value': 'old', 'domain': '.swu.edu.cn', 'path': '/'},
        ])
        ehall_login._adopt_idm_cookies(context, {'AMAuthCookie': 'new', 'iPlanetDirectoryPro': 'p'})
        cookies = context.cookies()
        self.assertIn({'name': 'JSESSIONID', 'value': 'cas-session',
                       'domain': 'uaaap.swu.edu.cn', 'path': '/cas/'}, cookies)
        self.assertNotIn({'name': 'JSESSIONID', 'value': 'idm-session',
                          'domain': 'idm.swu.edu.cn', 'path': '/am/'}, cookies)
        self.assertNotIn({'name': 'AMAuthCookie', 'value': 'old',
                          'domain': '.swu.edu.cn', 'path': '/'}, cookies)
        self.assertIn({'name': 'AMAuthCookie', 'value': 'new',
                       'domain': '.swu.edu.cn', 'path': '/'}, cookies)

    def test_school_cookie_filter_includes_the_ehall_host(self):
        cookies = [
            {'name': 'JSESSIONID', 'value': 'x', 'domain': 'ehallxgdt.swu.edu.cn', 'path': '/', 'expires': -1},
            {'name': 'JSESSIONID', 'value': 'x', 'domain': 'unrelated.test', 'path': '/', 'expires': -1},
        ]
        import dorm_login
        self.assertEqual(len(dorm_login.school_cookies(cookies)), 1)


class ControllerWiringTests(unittest.TestCase):
    def test_controller_uses_the_ehall_adapter(self):
        import tempfile
        from pathlib import Path
        from dorm_checkin import Store
        from dorm_panel import DormController
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            controller = DormController(store)
            self.assertIsInstance(controller.api, ehall_api.EhallApi)
            self.assertIs(controller.api.store, store)
            self.assertIs(controller.api.cancel, controller.engine.cancel)


if __name__ == '__main__':
    unittest.main()
