import datetime as dt
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import agent_ipc
import desktop_bridge
import dorm_points
import proxy_rules
# 没有注入 lptiyu 控制器的用例会让 DesktopBridge 现场造一个真控制器, 而真控制器
# 默认写 %LOCALAPPDATA%\youziauth\lptiyu —— 一次测试就把开发者本机的乐跑历史刷满。
# 把 Store 的默认根目录钉到临时目录: 显式传 root 的用例不受影响。
import lptiyu_store as _lptiyu_store

_ORIGINAL_STORE_INIT = _lptiyu_store.Store.__init__
_SCRATCH_STORE = Path(tempfile.mkdtemp(prefix="youziauth-lptiyu-test-"))


def _isolated_store_init(self, root=None, protector=None):
    _ORIGINAL_STORE_INIT(
        self, root if root is not None else _SCRATCH_STORE / "default", protector)


_lptiyu_store.Store.__init__ = _isolated_store_init

from desktop_bridge import DesktopBridge, PreviewBridge
from campus_auth_gui import GuiSettings
from dorm_accounts import DormAccounts
from dorm_checkin import Result, Settings, Store, Task
from dorm_location import map_pick_sample


def _at(value):
    return dt.datetime.fromisoformat(value)


class LeftoverCaptureProxyTests(unittest.TestCase):
    """旧版代理只在明确请求恢复时写回。"""

    def test_a_leftover_backup_in_the_capture_directory_is_recovered(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {'LOCALAPPDATA': tmp}), \
                    patch('proxy_guard.recover_stale_backup',
                          return_value=True) as recover:
                self.assertTrue(desktop_bridge.recover_leftover_capture_proxy())
            expected = (Path(tmp) / 'youziauth' / 'lptiyu' / 'capture'
                        / 'proxy_backup.json')
            self.assertEqual(Path(recover.call_args.args[0]), expected)

    def test_an_explicit_recovery_failure_reports_false(self):
        with patch('proxy_guard.recover_stale_backup', side_effect=OSError('nope')):
            self.assertFalse(desktop_bridge.recover_leftover_capture_proxy())

    def test_desktop_startup_does_not_start_legacy_proxy_recovery(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch('desktop_bridge.recover_leftover_capture_proxy') as recover, \
                patch('desktop_bridge.gui.ensure_user_config', side_effect=lambda p: p), \
                patch('desktop_bridge.gui.load_gui_settings', return_value=GuiSettings()), \
                patch('desktop_bridge.gui.is_startup_enabled', return_value=False):
            DesktopBridge(Path(tmp) / 'config.ini', dorm=MagicMock())
            recover.assert_not_called()


class FakeController:
    """账号层里的控制器替身：只关心「哪个档案目录、错峰多少、是否在忙」，不碰学校接口。"""

    def __init__(self, profile, stagger_seconds=0):
        self.store = Store(Path(profile))
        self.stagger_seconds = stagger_seconds
        self.latest = Result('idle', '尚未查询今日任务')
        self.busy = False
        self.closed = False
        self.cancelled = False
        self.polled = 0
        self.results = []

    def poll(self):
        self.polled += 1
        return True

    def start(self, action):
        self.started.append(action)
        return True

    def save(self, settings):
        self.store.save_settings(settings)

    def cancel(self):
        self.cancelled = True

    def drain(self):
        values, self.results = self.results, []
        if values:
            self.latest = values[-1]
        return values

    def schedule_text(self):
        return '自动打卡：关闭'

    def close(self):
        self.closed = True


class DesktopBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.controller = MagicMock()
        self.controller.latest = Result('idle', '尚未查询今日任务')
        self.controller.busy = False
        self.controller.store.settings.return_value = Settings()
        self.controller.store.root = Path(self.tmp.name) / 'dorm'
        self.controller.store.history.return_value = ''
        self.controller.schedule_text.return_value = '自动打卡：关闭'
        self.controller.drain.return_value = []
        self.patches = [
            patch('desktop_bridge.gui.ensure_user_config', side_effect=lambda p: p),
            patch('desktop_bridge.gui.load_gui_settings', return_value=GuiSettings('student', 'never-expose', 60)),
            patch('desktop_bridge.gui.is_startup_enabled', return_value=False),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.bridge = DesktopBridge(Path(self.tmp.name)/'config.ini', dorm=self.controller)
        self.addCleanup(self.bridge._close)

    def test_snapshot_excludes_secrets(self):
        state = self.bridge.snapshot()
        self.assertEqual(state['network']['username'], 'student')
        self.assertNotIn('password', state['network'])
        self.assertNotIn('never-expose', str(state))
        self.controller.store.token.assert_not_called()
        # 登录态只能来自「密文文件在不在」，绝不能为了把状态说准去解密会话令牌。
        self.assertTrue(self.controller.store.has_session.called)
        self.assertIsInstance(state['dorm']['has_session'], bool)

    def test_official_sports_link_uses_only_the_verified_wechat_uri(self):
        # 构建机上没有 weixin:// 协议, 先把「微信在不在」的探针钉成 True
        with patch('lptiyu_panel.wechat_installed', lambda: True), \
                patch('desktop_bridge.os.startfile', create=True) as launch:
            result = self.bridge.dispatch('lptiyu_open_official', {'uri': 'https://example.invalid/'})
        self.assertTrue(result['ok'])
        launch.assert_called_once_with('weixin://launchapplet/?app_id=wxb2043232183dac7f')

    def test_official_sports_link_failure_gives_wechat_search_fallback(self):
        with patch('desktop_bridge.os.startfile', side_effect=OSError('unavailable'), create=True):
            result = self.bridge.dispatch('lptiyu_open_official')
        self.assertFalse(result['ok'])
        self.assertIn('搜索「数体智慧体育」', result['message'])

    def test_preview_official_sports_link_does_not_launch_wechat(self):
        with patch('desktop_bridge.os.startfile', create=True) as launch:
            result = PreviewBridge().dispatch('lptiyu_open_official')
        self.assertTrue(result['ok'])
        self.assertIn('演示', result['message'])
        launch.assert_not_called()

    def test_dorm_login_state_degrades_instead_of_failing_the_snapshot(self):
        """会话文件读不动时只降级这一小块：不能把「读不出登录态」变成「后台连不上」。"""
        self.controller.store.has_session.side_effect = OSError('磁盘读不动')
        state = self.bridge.snapshot()
        self.assertIs(state['dorm']['has_session'], False)
        self.assertEqual(state['network']['username'], 'student')

    def test_proxy_section_is_present_and_shaped_for_the_ui(self):
        state = self.bridge.snapshot()
        proxy = state['proxy']
        for key in ('found', 'client', 'file', 'missing', 'pending', 'ok',
                    'blocked_by', 'message', 'can_apply', 'needs_reload', 'rules'):
            self.assertIn(key, proxy)
        self.assertIsInstance(proxy['message'], str)

    def test_a_broken_proxy_config_does_not_break_the_panel(self):
        """读不动别人的代理配置，只能是这块降级，绝不能让整个面板变成「后台连不上」。"""
        import proxy_rules

        with patch('desktop_bridge.proxy_rules.inspect', side_effect=OSError('读取被拒绝')):
            self.bridge._proxy_cache = None
            proxy = self.bridge.snapshot()['proxy']

        self.assertFalse(proxy['found'])
        self.assertFalse(proxy['can_apply'])
        self.assertEqual(proxy['missing'], [])
        self.assertEqual(proxy['blocked_by'], '代理配置无法读取')

    def test_apply_is_refused_when_there_is_nothing_to_write(self):
        import proxy_rules

        clean = proxy_rules.ProxyRuleReport(
            client='clash-verge-rev', root=Path(self.tmp.name), profile='p',
            rules_file=Path(self.tmp.name) / 'RULES01.yaml',
        )
        with patch('desktop_bridge.proxy_rules.inspect', return_value=clean):
            self.bridge._proxy_cache = None
            result = self.bridge.dispatch('proxy_rules_apply')

        self.assertTrue(result['ok'])
        self.assertIn('already go DIRECT', result['message'])

    def test_apply_writes_and_says_a_reload_is_needed(self):
        import proxy_rules

        needs_rule = proxy_rules.ProxyRuleReport(
            client='clash-verge-rev', root=Path(self.tmp.name), profile='p',
            rules_file=Path(self.tmp.name) / 'RULES01.yaml',
            missing_hosts=proxy_rules.NCSI_SUFFIXES,
        )
        pending = proxy_rules.ProxyRuleReport(
            client='clash-verge-rev', root=Path(self.tmp.name), profile='p',
            rules_file=Path(self.tmp.name) / 'RULES01.yaml',
            pending_hosts=proxy_rules.NCSI_SUFFIXES,
        )
        written = Path(self.tmp.name) / 'RULES01.yaml'
        with patch('desktop_bridge.proxy_rules.inspect', side_effect=[needs_rule, pending]), \
                patch('desktop_bridge.proxy_rules.apply', return_value=written) as apply:
            self.bridge._proxy_cache = None
            result = self.bridge.dispatch('proxy_rules_apply')

        apply.assert_called_once()
        self.assertTrue(result['ok'])
        # Written but not in the running config: the user has to reload Clash.
        self.assertIn('重新加载', result['message'])

    def test_apply_reports_nothing_to_do_without_a_rules_extension(self):
        import proxy_rules

        blocked = proxy_rules.ProxyRuleReport(
            client='clash-verge-rev', root=Path(self.tmp.name),
            missing_hosts=proxy_rules.NCSI_SUFFIXES,
            blocked_by='the current profile has no Rules extension',
        )
        with patch('desktop_bridge.proxy_rules.inspect', return_value=blocked):
            self.bridge._proxy_cache = None
            result = self.bridge.dispatch('proxy_rules_apply')

        self.assertFalse(result['ok'])
        self.assertIn('Rules extension', result['message'])

    def test_blank_password_is_preserved_by_existing_storage_contract(self):
        with patch('desktop_bridge.gui.save_gui_settings') as save:
            result = self.bridge.dispatch('network_save', {'username':'student', 'password':'', 'interval':90, 'startup':False})
        self.assertTrue(result['ok'])
        self.assertEqual(save.call_args.args[1].password, '')
        self.assertEqual(save.call_args.args[1].check_interval_seconds, 90)

    def test_update_check_asks_the_privileged_agent_and_never_downloads_here(self):
        state = self.bridge.snapshot()
        self.assertIn('update', state)
        self.assertEqual(state['update']['state'], 'idle')
        # 界面请求检查 = 向 agent 发一个不带参数的信号；桌面进程自己不再下载任何东西。
        with patch.object(self.bridge, '_agent_command') as command:
            self.bridge._agent = True
            self.assertTrue(self.bridge.dispatch('update_check')['ok'])
            command.assert_called_once_with('check-update')
        with patch.object(self.bridge._updates, 'check') as check:
            self.bridge._agent = True
            self.bridge.dispatch('update_check')
            check.assert_not_called()
        self.controller.start.assert_not_called()
        self.controller.poll.assert_not_called()

    def test_the_desktop_process_has_no_install_action_at_all(self):
        # 关键安全性质：未提权的界面**不能**触发安装。它连这个动作都没有，
        # 所以不存在「界面把包交给提权端」这条本地提权通道。
        self.assertFalse(self.bridge.dispatch('update_install', {'confirmed': True, 'version': '1.5.0'})['ok'])
        with patch.object(self.bridge._updates, 'install') as install:
            self.bridge.dispatch('update_install', {'confirmed': True, 'version': '1.5.0'})
            install.assert_not_called()

    def test_an_update_check_without_a_running_agent_is_refused(self):
        self.bridge._agent = False
        result = self.bridge.dispatch('update_check')
        self.assertFalse(result['ok'])
        self.assertIn('后台', result['message'])

    def test_the_interface_adopts_the_agents_update_status(self):
        accepted = self.bridge._updates.adopt({
            'state': 'installing', 'current_version': '1.8.4', 'latest_version': '1.9.0',
            'progress': 100, 'checked': '2026-10-10 18:00', 'message': '正在后台静默安装…',
            'detail': '', 'changes': {},
        })
        self.assertTrue(accepted)
        state = self.bridge.snapshot()['update']
        self.assertEqual(state['state'], 'installing')
        self.assertEqual(state['latest_version'], '1.9.0')
        # 形状不对或状态词不在词表里的一律拒绝：快照是外部数据。
        self.assertFalse(self.bridge._updates.adopt({'state': 'give-me-admin'}))
        self.assertFalse(self.bridge._updates.adopt({'state': 'idle', 'evil': 1}))

    def test_a_read_only_controller_refuses_to_check_or_install(self):
        # 界面这条控制器是只读的：真要有代码尝试让它自己下载，会明确失败而不是
        # 悄悄开始第二次互相打架的检查。
        with self.assertRaises(RuntimeError):
            self.bridge._updates.check()
        with self.assertRaises(RuntimeError):
            self.bridge._updates.install(True, '1.5.0')

    def test_losing_the_agent_clears_a_ready_update(self):
        self.bridge._updates.adopt({
            'state': 'ready', 'current_version': '1.8.4', 'latest_version': '1.9.0',
            'progress': 100, 'checked': '', 'message': '已下载', 'detail': '', 'changes': {},
        })
        self.assertEqual(self.bridge.snapshot()['update']['state'], 'ready')
        self.bridge._updates.disconnect()
        state = self.bridge.snapshot()['update']
        self.assertEqual(state['state'], 'idle')
        self.assertEqual(state['latest_version'], '')
        self.assertIn('后台', state['message'])

    def test_preview_update_download_is_synthetic_and_install_never_opens_windows(self):
        with patch('desktop_bridge.UpdateController') as controller:
            preview = PreviewBridge()
            self.assertEqual(preview.snapshot()['update']['state'], 'idle')
            with patch('desktop_bridge.time.monotonic', return_value=100):
                self.assertTrue(preview.dispatch('update_check')['ok'])
                self.assertEqual(preview.snapshot()['update']['state'], 'downloading')
            with patch('desktop_bridge.time.monotonic', return_value=110):
                update = preview.snapshot()['update']
                self.assertEqual(update['state'], 'ready')
            self.assertFalse(preview.dispatch('update_install', {'version': update['latest_version']})['ok'])
            self.assertTrue(preview.dispatch('update_install', {'confirmed': True, 'version': update['latest_version']})['ok'])
            self.assertEqual(preview.snapshot()['update']['state'], 'launched')
            controller.assert_not_called()

    def test_unknown_action_is_rejected(self):
        self.assertFalse(self.bridge.dispatch('__dict__', {})['ok'])
        self.controller.start.assert_not_called()

    def test_invalid_dorm_schedule_does_not_save(self):
        result = self.bridge.dispatch('dorm_save', {'enabled':True,'start':'23:30','end':'21:00','interval':300})
        self.assertFalse(result['ok'])
        self.controller.save.assert_not_called()

    def test_navigation_snapshot_does_not_submit_or_poll(self):
        self.bridge.snapshot()
        self.controller.start.assert_not_called()
        self.controller.poll.assert_not_called()

    def test_snapshot_reads_only_the_requested_log(self):
        dorm = self.controller.store.history
        dorm.return_value = 'dorm history'
        with patch('desktop_bridge.gui.tail_log', return_value='network history') as network, \
                patch.object(self.bridge, '_lptiyu_log', return_value='sports history') as sports:
            readers = {'network': network, 'dorm': dorm, 'lptiyu': sports}
            for selected in (None, '', 'invalid', 'network', 'dorm', 'lptiyu'):
                with self.subTest(selected=selected):
                    logs = self.bridge.snapshot(selected)['logs']
                    expected = {key: read.return_value for key, read in readers.items() if key == selected}
                    self.assertEqual(logs, expected)
                    for key, read in readers.items():
                        self.assertEqual(read.call_count, int(key == selected))
                        read.reset_mock()
            self.assertEqual(self.bridge.snapshot()['logs'],
                             {key: read.return_value for key, read in readers.items()})

    def test_preview_log_selection_does_not_modify_stored_history(self):
        preview = PreviewBridge()
        preview.dispatch('network_check')
        full = preview.snapshot()['logs']
        self.assertEqual(preview.snapshot(None)['logs'], {})
        self.assertEqual(preview.snapshot('network')['logs'], {'network': full['network']})
        self.assertEqual(preview.snapshot()['logs'], full)

    def test_concurrent_network_operation_is_rejected(self):
        self.bridge._network_gate.acquire()
        try:
            result = self.bridge.dispatch('network_check', {})
            self.assertFalse(result['ok'])
        finally:
            self.bridge._network_gate.release()

    def test_dorm_busy_rejection_reaches_frontend(self):
        self.controller.start.return_value = False
        self.assertFalse(self.bridge.dispatch('dorm_query', {})['ok'])

    def test_preview_uses_no_real_controller_and_no_external_side_effects(self):
        with patch('desktop_bridge.DormController') as real, patch('desktop_bridge.gui.save_gui_settings') as save:
            preview = PreviewBridge()
            self.assertTrue(preview.snapshot()['preview'])
            self.assertTrue(preview.dispatch('dorm_submit', {})['ok'])
            self.assertEqual(preview.snapshot()['dorm']['state'], 'signed')
            real.assert_not_called()
            save.assert_not_called()

    def test_location_authorization_does_not_start_school_operation(self):
        self.bridge._ui_dispatch = MagicMock()
        result = {'state':'ready','message':'定位正常','accuracy':141,'checked':'21:00:00'}
        with patch('desktop_bridge.probe_location', return_value=result) as probe:
            self.assertTrue(self.bridge.dispatch('location_authorize')['ok'])
            self.bridge._location_worker.join(2)
        probe.assert_called_once_with(ui_dispatch=self.bridge._ui_dispatch, source='windows',
                                      sample_path=self.controller.store.root / 'location-sample.json',
                                      label='')
        self.controller.start.assert_not_called()
        self.assertEqual(self.bridge.snapshot()['location']['state'], 'ready')

    def test_location_authorization_requires_foreground_desktop_dispatcher(self):
        self.assertFalse(self.bridge.dispatch('location_authorize')['ok'])

    def test_regular_preview_never_calls_real_location(self):
        with patch('desktop_bridge.probe_location') as probe:
            preview = PreviewBridge()
            self.assertTrue(preview.dispatch('location_authorize')['ok'])
            self.assertEqual(preview.snapshot()['location']['state'], 'ready')
            probe.assert_not_called()

    def test_saved_source_resets_previous_probe_and_applies_to_detection(self):
        self.controller.store = Store(Path(self.tmp.name) / 'dorm')
        self.controller.save.side_effect = self.controller.store.save_settings
        self.bridge._location_state = dict(state='ready', message='旧检测', accuracy=50, checked='21:00')
        payload = dict(enabled=False, start='21:00', end='23:30', interval=300, location_source='simulation')
        self.assertTrue(self.bridge.dispatch('dorm_save', payload)['ok'])
        self.assertEqual(getattr(self.controller.store.settings(), 'location_source', None), 'simulation')
        self.assertEqual(self.bridge.snapshot()['location']['state'], 'idle')
        sample_path = self.controller.store.root / 'location-sample.json'
        sample_path.write_text(json.dumps(dict(latitude=39.908823, longitude=116.397470,
                                               accuracy=141, timestamp=1700000000, source='WI_FI')), encoding='utf-8')
        with (patch('dorm_location.request_permission', side_effect=AssertionError('No simulated permission')),
              patch('dorm_location.read_position', side_effect=AssertionError('No simulated live position'))):
            self.assertTrue(self.bridge.dispatch('location_authorize')['ok'])
            self.bridge._location_worker.join(2)
        state = self.bridge.snapshot()['location']
        self.assertEqual(state['state'], 'ready')
        self.assertAlmostEqual(state['accuracy'], 141, delta=141 * 0.15)
        self.assertIn('模拟', state['message'])
        self.assertNotIn('latitude', state)
        self.controller.start.assert_not_called()

    def test_source_cannot_change_during_location_probe(self):
        self.bridge._location_gate.acquire()
        try:
            payload = dict(enabled=False, start='21:00', end='23:30', interval=300, location_source='simulation')
            self.assertFalse(self.bridge.dispatch('dorm_save', payload)['ok'])
            self.controller.save.assert_not_called()
        finally:
            self.bridge._location_gate.release()

    def test_unknown_location_source_does_not_save(self):
        payload = dict(enabled=False, start='21:00', end='23:30', interval=300, location_source='unknown')
        self.assertFalse(self.bridge.dispatch('dorm_save', payload)['ok'])
        self.controller.save.assert_not_called()

    def test_location_source_save_keeps_the_saved_schedule(self):
        self.controller.store = Store(Path(self.tmp.name) / 'dorm')
        self.controller.save.side_effect = self.controller.store.save_settings
        self.controller.store.save_settings(Settings(enabled=True, start='22:00', end='23:00', interval=600))
        result = self.bridge.dispatch('location_source_save', {'location_source': 'simulation'})
        self.assertTrue(result['ok'], result['message'])
        self.assertEqual(result['message'], '定位来源已切换为模拟定位（非实时）')
        saved = self.controller.store.settings()
        self.assertEqual(saved.location_source, 'simulation')
        self.assertEqual((saved.enabled, saved.start, saved.end, saved.interval),
                         (True, '22:00', '23:00', 600))
        self.assertEqual(self.bridge.snapshot()['location']['state'], 'idle')

    def test_location_source_save_rejects_unknown_sources(self):
        self.controller.store = Store(Path(self.tmp.name) / 'dorm')
        self.controller.save.side_effect = self.controller.store.save_settings
        self.assertFalse(self.bridge.dispatch('location_source_save', {'location_source': 'unknown'})['ok'])
        self.controller.save.assert_not_called()
        self.assertEqual(self.controller.store.settings().location_source, 'windows')

    def test_location_source_save_is_rejected_while_a_probe_runs(self):
        self.bridge._location_gate.acquire()
        try:
            self.assertFalse(self.bridge.dispatch('location_source_save', {'location_source': 'simulation'})['ok'])
            self.controller.save.assert_not_called()
        finally:
            self.bridge._location_gate.release()

    def test_preview_location_source_save_switches_without_touching_the_schedule(self):
        preview = PreviewBridge()
        payload = dict(enabled=False, start='21:00', end='23:30', interval=300, location_source='windows')
        self.assertTrue(preview.dispatch('dorm_save', payload)['ok'])
        self.assertTrue(preview.dispatch('location_source_save', {'location_source': 'simulation'})['ok'])
        settings = preview.snapshot()['dorm']['settings']
        self.assertEqual(settings['location_source'], 'simulation')
        self.assertEqual(settings['interval'], 300)
        self.assertIn('模拟', preview.snapshot()['location']['message'])
        self.assertFalse(preview.dispatch('location_source_save', {'location_source': 'unknown'})['ok'])
        self.assertEqual(preview.snapshot()['dorm']['settings']['location_source'], 'simulation')

    def test_preview_bridge_offers_the_proxy_hint_without_touching_anything(self):
        preview = PreviewBridge()
        proxy = preview.snapshot()['proxy']

        # 演示必须能看见这条提示，但绝不能真的去读写别人的代理配置。
        self.assertTrue(proxy['can_apply'])
        self.assertEqual(proxy['missing'], list(proxy_rules.NCSI_SUFFIXES))

        self.assertTrue(preview.dispatch('proxy_rules_apply')['ok'])
        self.assertFalse(preview.snapshot()['proxy']['can_apply'])
        # 再点一次就没有可写的了，不能重复「补写」。
        self.assertFalse(preview.dispatch('proxy_rules_apply')['ok'])

    def test_valid_save_can_recover_corrupt_settings(self):
        self.controller.store = Store(Path(self.tmp.name))
        self.controller.save.side_effect = self.controller.store.save_settings
        (self.controller.store.root / 'settings.json').write_text('{', encoding='utf-8')
        payload = dict(enabled=False, start='21:00', end='23:30', interval=300, location_source='windows')
        self.assertTrue(self.bridge.dispatch('dorm_save', payload)['ok'])
        self.assertEqual(self.controller.store.settings().location_source, 'windows')

    def test_preview_uses_saved_source_without_reading_real_samples(self):
        preview = PreviewBridge(real_location=True)
        payload = dict(enabled=False, start='21:00', end='23:30', interval=300, location_source='simulation')
        self.assertTrue(preview.dispatch('dorm_save', payload)['ok'])
        self.assertEqual(preview.snapshot()['dorm']['settings'].get('location_source'), 'simulation')
        with patch('desktop_bridge.probe_location', side_effect=AssertionError('Preview cannot read local samples')):
            self.assertTrue(preview.dispatch('location_authorize')['ok'])
        self.assertIn('模拟', preview.snapshot()['location']['message'])
        payload['location_source'] = 'windows'
        self.assertTrue(preview.dispatch('dorm_save', payload)['ok'])
        self.assertEqual(preview.snapshot()['location']['state'], 'idle')

class SimulationMapTests(unittest.TestCase):
    """The map picker end of the bridge: model, save, undo and the coordinate-exposure rule."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'dorm',
                           protector=MagicMock(protect=lambda b: b[::-1], unprotect=lambda b: b[::-1]))
        self.store.save_settings(Settings(location_source='simulation'))
        task = Task('task-1', 'form-1', 'publish-1', 'student', '2026-09-21', '每日查寝', '21:00',
                    '23:30', False, '重庆市北碚区天生街道2号', '800米', 'dorm-form',
                    '29.821186', '106.426239')
        self.controller = MagicMock()
        self.controller.latest = Result('ready', '今日任务待完成', task)
        self.controller.busy = False
        self.controller.store = self.store
        self.controller.schedule_text.return_value = '自动打卡：关闭'
        self.controller.drain.return_value = []
        # An established store: the list exists, so the shipped starter positions are not seeded
        # (that behaviour has its own test) and these tests see a clean slate.
        self.store.save_points(dorm_points.empty())
        self.patches = [
            patch('desktop_bridge.gui.ensure_user_config', side_effect=lambda p: p),
            patch('desktop_bridge.gui.load_gui_settings', return_value=GuiSettings('student', '', 60)),
            patch('desktop_bridge.gui.is_startup_enabled', return_value=False),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.bridge = DesktopBridge(Path(self.tmp.name) / 'config.ini', dorm=self.controller)
        self.addCleanup(self.bridge._close)
        self.sample_path = self.store.root / 'location-sample.json'

    def test_the_model_reports_the_saved_point_and_the_school_reference(self):
        self.store.save_sample(map_pick_sample(29.823693, 106.422310))
        model = self.bridge.simulation_map()
        self.assertTrue(model['ok'])
        self.assertAlmostEqual(model['point']['latitude'], 29.823693, places=6)
        self.assertTrue(model['point']['picked'])
        self.assertEqual(model['reference']['address'], '重庆市北碚区天生街道2号')
        self.assertEqual(model['reference']['radius_m'], 800.0)
        self.assertLess(model['distance_m'], 40.0)
        self.assertTrue(model['in_range'])
        self.assertIn('openstreetmap.org', model['tile_url'])
        self.assertIn('OpenStreetMap', model['attribution'])

    def test_the_model_offers_the_basemap_fallbacks_in_order(self):
        """The UI walks this list: preferred first, then whatever can still draw the campus."""
        model = self.bridge.simulation_map()
        providers = model['providers']
        self.assertEqual([entry['id'] for entry in providers], ['osm', 'amap'])
        self.assertEqual(providers[0]['url'], model['tile_url'],
                         'the legacy single-provider fields must describe the first entry')
        self.assertEqual(providers[0]['max_zoom'], model['max_zoom'])
        self.assertEqual(providers[0]['crs'], 'wgs84')
        for entry in providers:
            for placeholder in ('{z}', '{x}', '{y}'):
                self.assertIn(placeholder, entry['url'])
            self.assertTrue(entry['attribution'], 'every provider needs a credit on the canvas')
            self.assertIsInstance(entry['max_zoom'], int)
        fallback = providers[1]
        self.assertEqual(fallback['crs'], 'gcj02', 'a GCJ02 basemap needs the offset the UI applies')
        self.assertEqual(fallback['max_zoom'], 18, 'the fallback serves nothing past zoom 18')

    def test_every_provider_host_is_a_named_https_origin(self):
        """The UI's CSP has to list these hosts, so a templated or relative host would break it."""
        from urllib.parse import urlsplit
        for entry in self.bridge.simulation_map()['providers']:
            parts = urlsplit(entry['url'])
            self.assertEqual(parts.scheme, 'https', entry['id'])
            self.assertTrue(parts.hostname and '.' in parts.hostname,
                            f'{entry["id"]} needs a host the policy can name literally')
            self.assertNotIn('{', parts.hostname, 'the host itself must never be templated')

    def test_the_provider_list_is_a_copy_the_ui_cannot_corrupt(self):
        model = self.bridge.simulation_map()
        model['providers'][0]['url'] = 'https://example.invalid/{z}/{x}/{y}.png'
        self.assertEqual(self.bridge.simulation_map()['providers'][0]['url'],
                         'https://tile.openstreetmap.org/{z}/{x}/{y}.png')

    def test_the_model_is_refused_while_the_saved_source_is_real_location(self):
        self.store.save_settings(Settings(location_source='windows'))
        model = self.bridge.simulation_map()
        self.assertFalse(model['ok'])
        self.assertIn('模拟定位', model['message'])

    def test_a_captured_sample_is_adopted_into_the_list_and_kept(self):
        """The original Windows sample must stay visible and selectable, never be overwritten."""
        self.store.save_sample(map_pick_sample(29.800000, 106.400000, accuracy=141.0))
        model = self.bridge.simulation_map()
        self.assertEqual([point['name'] for point in model['points']], ['本机采样样本'])
        self.assertEqual(model['points'][0]['source'], 'SAMPLE')
        self.assertEqual(model['active_id'], model['points'][0]['id'])
        self.assertAlmostEqual(model['point']['latitude'], 29.800000, places=6)

        self.bridge.dispatch('simulation_point_save', {'latitude': 29.823693, 'longitude': 106.422310,
                                                        'name': '李园一舍'})
        model = self.bridge.simulation_map()
        self.assertEqual([point['name'] for point in model['points']], ['本机采样样本', '李园一舍'])
        self.assertAlmostEqual(self.store.sample()['latitude'], 29.823693, places=6)

        # Switching back restores the original sample, so nothing was destroyed by saving a pick.
        original = model['points'][0]['id']
        self.assertTrue(self.bridge.dispatch('simulation_point_select', {'id': original})['ok'])
        self.assertAlmostEqual(self.store.sample()['latitude'], 29.800000, places=6)
        self.assertEqual(self.store.sample()['source'], 'SAMPLE',
                         'the adopted point keeps its provenance, and the payload still says windows')
        from dorm_location import locate
        self.assertEqual(locate('simulation', self.sample_path)['provider'], 'windows')

    def test_the_list_heals_a_sample_that_disagrees_with_it(self):
        """1.5.2 could leave the sample and the list out of step; the list must win."""
        self.store.save_points(dorm_points.add(
            dorm_points.empty(), name='李园一舍', latitude=29.827439, longitude=106.422612,
            accuracy=100.0, saved_at='2026-09-24T10:01:02+08:00'))
        self.store.save_sample(map_pick_sample(29.823693, 106.422310))
        (self.store.root / 'location-sample.previous.json').write_text('{}', encoding='utf-8')
        model = self.bridge.simulation_map()
        names = [point['name'] for point in model['points']]
        self.assertIn('李园一舍', names)
        self.assertIn('本机采样样本', names, 'the sample the program actually replays is adopted')
        self.assertEqual(names[model['points'].index(next(p for p in model['points'] if p['active']))],
                         '本机采样样本')
        self.assertFalse((self.store.root / 'location-sample.previous.json').exists(),
                         'the legacy undo file is dropped')
        self.assertAlmostEqual(self.store.sample()['latitude'], 29.823693, places=6)

    def test_the_legacy_undo_file_is_adopted_instead_of_deleted(self):
        """1.5.2's 恢复上一个样本 file may hold the only copy of the original position."""
        self.store.save_points(dorm_points.add(
            dorm_points.empty(), name='李园一舍', latitude=29.827409, longitude=106.422742,
            accuracy=100.0, saved_at='2026-09-24T10:03:54+08:00'))
        self.store.save_sample(map_pick_sample(29.827409, 106.422742))
        (self.store.root / 'location-sample.previous.json').write_text(
            json.dumps(map_pick_sample(29.823693, 106.422310, accuracy=141.0)), encoding='utf-8')
        model = self.bridge.simulation_map()
        self.assertEqual([point['name'] for point in model['points']], ['李园一舍', '上一个样本'])
        adopted = model['points'][1]
        self.assertAlmostEqual(adopted['latitude'], 29.823693, places=6)
        self.assertEqual(adopted['source'], 'SAMPLE')
        self.assertEqual(model['active_id'], model['points'][0]['id'],
                         'the sample being replayed stays active')
        self.assertFalse((self.store.root / 'location-sample.previous.json').exists())
        self.assertAlmostEqual(self.store.sample()['latitude'], 29.827409, places=6)

    def test_the_mirror_always_matches_the_active_point(self):
        self.store.save_points(dorm_points.add(
            dorm_points.empty(), name='李园一舍', latitude=29.827439, longitude=106.422612,
            accuracy=100.0, saved_at='2026-09-24T10:01:02+08:00'))
        self.assertIsNone(self.store.sample(), 'nothing to replay yet')
        model = self.bridge.simulation_map()
        self.assertEqual(model['active_id'], model['points'][0]['id'])
        self.assertAlmostEqual(self.store.sample()['latitude'], 29.827439, places=6)
        self.assertAlmostEqual(model['point']['latitude'], 29.827439, places=6)

    def test_a_pick_is_saved_without_destroying_the_previous_position(self):
        self.store.save_sample(map_pick_sample(29.800000, 106.400000))
        result = self.bridge.dispatch('simulation_point_save', {'latitude': 29.823693,
                                                                 'longitude': 106.422310,
                                                                 'name': '宿舍楼下'})
        self.assertTrue(result['ok'])
        self.assertIn('已新建选点「宿舍楼下」', result['message'])
        self.assertIn('距学校基准点', result['message'])
        self.assertAlmostEqual(self.store.sample()['latitude'], 29.823693, places=6)
        self.assertEqual(self.store.sample()['source'], 'MAP_PICK')
        self.assertFalse((self.store.root / 'location-sample.previous.json').exists())

    def test_saving_the_same_name_moves_that_point_instead_of_adding_one(self):
        self.bridge.dispatch('simulation_point_save', {'latitude': 29.823693, 'longitude': 106.422310,
                                                        'name': '宿舍楼下'})
        result = self.bridge.dispatch('simulation_point_save', {'latitude': 29.825000,
                                                                 'longitude': 106.424000,
                                                                 'name': '宿舍楼下'})
        self.assertTrue(result['ok'])
        self.assertIn('已更新选点「宿舍楼下」的位置', result['message'])
        model = self.bridge.simulation_map()
        self.assertEqual(len(model['points']), 1)
        self.assertAlmostEqual(model['points'][0]['latitude'], 29.825000, places=6)

    def test_a_pick_outside_the_radius_is_reported_as_such(self):
        result = self.bridge.dispatch('simulation_point_save', {'latitude': 29.850000, 'longitude': 106.422310})
        self.assertTrue(result['ok'])
        self.assertIn('超出', result['message'])
        self.assertIn('800 米', result['message'])

    def test_a_pick_is_saved_even_before_the_school_point_is_known(self):
        self.controller.latest = Result('idle', '尚未查询今日任务')
        result = self.bridge.dispatch('simulation_point_save', {'latitude': 29.823693, 'longitude': 106.422310})
        self.assertTrue(result['ok'])
        self.assertIn('查询今日任务', result['message'])
        self.assertAlmostEqual(self.store.sample()['latitude'], 29.823693, places=6)
        model = self.bridge.simulation_map()
        self.assertIsNone(model['reference'])
        self.assertIsNone(model['distance_m'])
        self.assertIsNone(model['in_range'])

    def test_a_pick_survives_the_replay_path(self):
        self.bridge.dispatch('simulation_point_save', {'latitude': 29.823693, 'longitude': 106.422310})
        from dorm_location import locate
        position = locate('simulation', self.sample_path)
        self.assertEqual(position['provider'], 'windows')
        self.assertGreater(position['latitude'], 29.82)

    def test_unusable_picks_never_touch_the_stored_sample(self):
        self.store.save_sample(map_pick_sample(29.800000, 106.400000))
        for latitude, longitude in (('north', 106.4), (None, None), (91.0, 106.4), (29.8, 181.0)):
            with self.subTest(pick=(latitude, longitude)):
                result = self.bridge.dispatch('simulation_point_save',
                                              {'latitude': latitude, 'longitude': longitude})
                self.assertFalse(result['ok'])
                self.assertIn('选点坐标无效', result['message'])
        self.assertAlmostEqual(self.store.sample()['latitude'], 29.800000, places=6)
        self.assertEqual(self.bridge.simulation_map()['points'][0]['name'], '本机采样样本')

    def test_a_pick_is_refused_while_a_check_in_is_running(self):
        self.controller.busy = True
        result = self.bridge.dispatch('simulation_point_save', {'latitude': 29.823693, 'longitude': 106.422310})
        self.assertFalse(result['ok'])
        self.assertFalse(self.sample_path.exists())

    def test_renaming_the_adopted_sample_works_and_survives_switching(self):
        self.store.save_sample(map_pick_sample(29.800000, 106.400000))
        adopted = self.bridge.simulation_map()['points'][0]['id']
        self.bridge.dispatch('simulation_point_save', {'latitude': 29.823693, 'longitude': 106.422310,
                                                        'name': '李园一舍'})
        result = self.bridge.dispatch('simulation_point_rename', {'id': adopted, 'name': '原始采样'})
        self.assertTrue(result['ok'])
        self.assertIn('原始采样', result['message'])
        model = self.bridge.simulation_map()
        self.assertEqual([point['name'] for point in model['points']], ['原始采样', '李园一舍'])
        self.assertEqual(model['active_id'], model['points'][1]['id'], 'renaming does not switch')

    def test_deleting_the_active_point_switches_to_the_next_one(self):
        self.store.save_sample(map_pick_sample(29.800000, 106.400000))
        self.bridge.dispatch('simulation_point_save', {'latitude': 29.823693, 'longitude': 106.422310,
                                                        'name': '李园一舍'})
        model = self.bridge.simulation_map()
        active = next(point for point in model['points'] if point['active'])
        result = self.bridge.dispatch('simulation_point_delete', {'id': active['id']})
        self.assertTrue(result['ok'])
        self.assertIn('已自动切换到「本机采样样本」', result['message'])
        remaining = self.bridge.simulation_map()['points']
        self.assertEqual([point['name'] for point in remaining], ['本机采样样本'])
        self.assertAlmostEqual(self.store.sample()['latitude'], 29.800000, places=6)

    def test_deleting_the_last_point_leaves_no_location_to_replay(self):
        self.store.save_sample(map_pick_sample(29.800000, 106.400000))
        adopted = self.bridge.simulation_map()['points'][0]['id']
        result = self.bridge.dispatch('simulation_point_delete', {'id': adopted})
        self.assertTrue(result['ok'])
        self.assertIn('没有可用位置', result['message'])
        self.assertFalse(self.sample_path.exists(), 'no point means nothing to replay')
        self.assertEqual(self.bridge.simulation_map()['points'], [])

    def test_named_points_are_listed_and_the_newest_becomes_active(self):
        self.bridge.dispatch('simulation_point_save', {'latitude': 29.823693, 'longitude': 106.422310,
                                                        'name': '宿舍楼下'})
        self.bridge.dispatch('simulation_point_save', {'latitude': 29.825000, 'longitude': 106.424000,
                                                        'name': '图书馆北门'})
        model = self.bridge.simulation_map()
        self.assertEqual([point['name'] for point in model['points']], ['宿舍楼下', '图书馆北门'])
        self.assertEqual([point['active'] for point in model['points']], [False, True])
        self.assertEqual(model['active_id'], model['points'][1]['id'])
        self.assertAlmostEqual(model['point']['latitude'], 29.825000, places=6)

    def test_an_unnamed_pick_gets_a_generated_name(self):
        result = self.bridge.dispatch('simulation_point_save', {'latitude': 29.823693, 'longitude': 106.422310})
        self.assertTrue(result['ok'])
        self.assertIn('选点 1', result['message'])
        self.assertEqual(self.bridge.simulation_map()['points'][0]['name'], '选点 1')

    def test_switching_a_point_rewrites_the_replayed_sample(self):
        self.bridge.dispatch('simulation_point_save', {'latitude': 29.823693, 'longitude': 106.422310,
                                                        'name': '宿舍楼下'})
        self.bridge.dispatch('simulation_point_save', {'latitude': 29.825000, 'longitude': 106.424000,
                                                        'name': '图书馆北门'})
        model = self.bridge.simulation_map()
        first = model['points'][0]['id']
        result = self.bridge.dispatch('simulation_point_select', {'id': first})
        self.assertTrue(result['ok'])
        self.assertIn('宿舍楼下', result['message'])
        self.assertAlmostEqual(self.store.sample()['latitude'], 29.823693, places=6)
        self.assertEqual(self.bridge.simulation_map()['active_id'], first)
        from dorm_location import locate
        position = locate('simulation', self.sample_path)
        self.assertEqual(position['provider'], 'windows')

    def test_renaming_a_point(self):
        self.bridge.dispatch('simulation_point_save', {'latitude': 29.823693, 'longitude': 106.422310,
                                                        'name': '宿舍楼下'})
        point_id = self.bridge.simulation_map()['points'][0]['id']
        result = self.bridge.dispatch('simulation_point_rename', {'id': point_id, 'name': '宿舍东门'})
        self.assertTrue(result['ok'])
        self.assertIn('宿舍东门', result['message'])
        self.assertEqual(self.bridge.simulation_map()['points'][0]['name'], '宿舍东门')
        self.assertFalse(self.bridge.dispatch('simulation_point_rename', {'id': point_id, 'name': ''})['ok'])
        self.assertFalse(self.bridge.dispatch('simulation_point_rename', {'id': 'ghost', 'name': 'x'})['ok'])

    def test_deleting_an_idle_point_keeps_the_active_sample(self):
        self.bridge.dispatch('simulation_point_save', {'latitude': 29.823693, 'longitude': 106.422310,
                                                        'name': '宿舍楼下'})
        self.bridge.dispatch('simulation_point_save', {'latitude': 29.825000, 'longitude': 106.424000,
                                                        'name': '图书馆北门'})
        model = self.bridge.simulation_map()
        idle = model['points'][0]['id']
        self.assertTrue(self.bridge.dispatch('simulation_point_delete', {'id': idle})['ok'])
        after = self.bridge.simulation_map()
        self.assertEqual([point['name'] for point in after['points']], ['图书馆北门'])
        self.assertAlmostEqual(self.store.sample()['latitude'], 29.825000, places=6)

    def test_point_actions_are_refused_while_a_check_in_is_running(self):
        self.bridge.dispatch('simulation_point_save', {'latitude': 29.823693, 'longitude': 106.422310,
                                                        'name': '宿舍楼下'})
        point_id = self.bridge.simulation_map()['points'][0]['id']
        self.controller.busy = True
        for action, payload in (('simulation_point_save', {'latitude': 29.82, 'longitude': 106.42}),
                                ('simulation_point_select', {'id': point_id}),
                                ('simulation_point_rename', {'id': point_id, 'name': 'x'}),
                                ('simulation_point_delete', {'id': point_id})):
            with self.subTest(action=action):
                self.assertFalse(self.bridge.dispatch(action, payload)['ok'])

    def test_the_snapshot_never_exposes_coordinates(self):
        self.store.save_sample(map_pick_sample(29.823693, 106.422310))
        self.bridge.dispatch('simulation_point_save', {'latitude': 29.823693, 'longitude': 106.422310,
                                                        'name': '宿舍楼下'})
        state = json.dumps(self.bridge.snapshot(), ensure_ascii=False)
        self.assertNotIn('latitude', state)
        self.assertNotIn('29.82', state)
        self.assertNotIn('宿舍楼下', state)

    def test_the_location_check_names_the_point_it_used(self):
        self.store.save_points(dorm_points.add(
            dorm_points.empty(), name='杏园三舍', latitude=29.827439, longitude=106.422612,
            accuracy=100.0, saved_at='2026-09-24T10:03:54+08:00'))
        self.store.save_sample(map_pick_sample(29.827439, 106.422612))
        self.assertTrue(self.bridge.dispatch('location_authorize')['ok'])
        state = {'state': 'checking'}
        for _ in range(100):
            state = self.bridge.snapshot()['location']
            if state['state'] != 'checking':
                break
            time.sleep(0.05)
        self.assertEqual(state['state'], 'ready')
        self.assertIn('当前使用选点「杏园三舍」', state['message'])
        self.assertIn('未提交打卡', state['message'])

    def test_a_fresh_store_starts_with_the_shipped_positions(self):
        """A new install already has positions to choose from; 模拟定位 itself stays opt-in."""
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'dorm', protector=MagicMock(protect=lambda b: b[::-1],
                                                                        unprotect=lambda b: b[::-1]))
            store.save_settings(Settings(location_source='simulation'))
            controller = MagicMock()
            controller.latest = Result('idle', '尚未查询今日任务')
            controller.busy = False
            controller.store = store
            controller.schedule_text.return_value = ''
            controller.drain.return_value = []
            with patch('desktop_bridge.gui.ensure_user_config', side_effect=lambda p: p), \
                 patch('desktop_bridge.gui.load_gui_settings', return_value=GuiSettings('student', '', 60)), \
                 patch('desktop_bridge.gui.is_startup_enabled', return_value=False):
                bridge = DesktopBridge(Path(directory) / 'config.ini', dorm=controller)
                try:
                    model = bridge.simulation_map()
                finally:
                    bridge._close()
            self.assertEqual([point['name'] for point in model['points']],
                             [entry['name'] for entry in dorm_points.DEFAULT_POINTS])
            self.assertEqual(model['active_id'], model['points'][0]['id'],
                             'the first shipped position is ready to use')
            self.assertAlmostEqual(store.sample()['latitude'],
                                   dorm_points.DEFAULT_POINTS[0]['latitude'], places=6)
            self.assertEqual(Settings().location_source, 'windows',
                             'a fresh install still defaults to real location')

    def test_shipped_positions_survive_being_deleted(self):
        """Built-ins are ordinary points: deleting them must not resurrect them."""
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'dorm', protector=MagicMock(protect=lambda b: b[::-1],
                                                                        unprotect=lambda b: b[::-1]))
            store.save_settings(Settings(location_source='simulation'))
            controller = MagicMock()
            controller.latest = Result('idle', '尚未查询今日任务')
            controller.busy = False
            controller.store = store
            controller.schedule_text.return_value = ''
            controller.drain.return_value = []
            with patch('desktop_bridge.gui.ensure_user_config', side_effect=lambda p: p), \
                 patch('desktop_bridge.gui.load_gui_settings', return_value=GuiSettings('student', '', 60)), \
                 patch('desktop_bridge.gui.is_startup_enabled', return_value=False):
                bridge = DesktopBridge(Path(directory) / 'config.ini', dorm=controller)
                try:
                    for point in bridge.simulation_map()['points']:
                        bridge.dispatch('simulation_point_delete', {'id': point['id']})
                    model = bridge.simulation_map()
                finally:
                    bridge._close()
            self.assertEqual(model['points'], [])
            self.assertEqual(model['active_id'], '')

    def test_the_preview_picker_uses_demo_data_only(self):
        preview = PreviewBridge()
        self.assertTrue(preview.dispatch('location_source_save', {'location_source': 'simulation'})['ok'])
        model = preview.simulation_map()
        self.assertTrue(model['ok'])
        self.assertIn('示例宿舍', model['reference']['address'])
        self.assertTrue(preview.dispatch('simulation_point_save',
                                        {'latitude': 29.823000, 'longitude': 106.422000,
                                         'name': '演示·图书馆'})['ok'])
        self.assertEqual([point['name'] for point in preview.simulation_map()['points']],
                         ['演示·宿舍楼下', '演示·图书馆'])
        self.assertTrue(preview.dispatch('simulation_point_delete',
                                         {'id': preview.simulation_map()['active_id']})['ok'])
        self.assertEqual(preview.simulation_map()['active_id'],
                         preview.simulation_map()['points'][0]['id'])
        self.assertFalse(preview.dispatch('simulation_point_save', {'latitude': 'x'})['ok'])
        self.assertFalse(preview.simulation_map()['ok'] if
                         preview.dispatch('location_source_save', {'location_source': 'windows'})['ok']
                         else True)


class AccountSwitchTests(unittest.TestCase):
    """多账号在桥接层的接缝：快照、四个动作、交接副作用，以及「不许串账号」。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.accounts = DormAccounts(self.root / 'accounts', controller_factory=FakeController)
        self.patches = [
            patch('desktop_bridge.gui.ensure_user_config', side_effect=lambda p: p),
            patch('desktop_bridge.gui.load_gui_settings', return_value=GuiSettings('student', '', 60)),
            patch('desktop_bridge.gui.is_startup_enabled', return_value=False),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.bridge = DesktopBridge(self.root / 'config.ini', accounts=self.accounts)
        self.addCleanup(self.bridge._close)

    def test_an_injected_single_controller_has_no_account_layer(self):
        """注入控制器的调用点（测试、旧工具）不进账号层，前端因此也不会显示切换器。"""
        controller = MagicMock()
        controller.latest = Result('idle', '尚未查询今日任务')
        controller.busy = False
        controller.store.settings.return_value = Settings()
        controller.store.root = self.root / 'dorm'
        controller.store.history.return_value = ''
        controller.schedule_text.return_value = '自动打卡：关闭'
        controller.drain.return_value = []
        bridge = DesktopBridge(self.root / 'config.ini', dorm=controller)
        self.addCleanup(bridge._close)
        self.assertEqual(bridge.snapshot()['accounts'],
                         {'error': '', 'max': 0, 'active': '', 'items': [], 'busy': False})
        self.assertFalse(bridge.dispatch('account_add', {'name': 'x'})['ok'])
        controller.start.assert_not_called()

    def test_the_snapshot_carries_each_accounts_today_status(self):
        first = self.accounts.registry().active_id()
        self.accounts.controller.store.save_settings(Settings(enabled=True))
        self.accounts.controller.store.mark_signed('2026-10-04', '2023000001')
        self.accounts.add('张三')
        with patch('dorm_accounts.now', return_value=_at('2026-10-04T21:30:00+08:00')):
            block = self.bridge.snapshot()['accounts']
        rows = {item['id']: item for item in block['items']}
        self.assertTrue(rows[first]['enabled'])
        self.assertTrue(rows[first]['signed_today'])
        self.assertFalse(rows[first]['busy'])
        self.assertIsInstance(rows[first]['message'], str)
        second = self.accounts.registry().accounts()[1].id
        self.assertFalse(rows[second]['enabled'])
        self.assertFalse(rows[second]['signed_today'])
        self.assertFalse(block['busy'])
        self.assertNotIn(self.tmp.name, json.dumps(block))

    def test_every_account_reports_its_own_notification_with_its_name(self):
        """两个账号的同一种失败文案一模一样时，通知不能被去重吞掉一个。"""
        self.accounts.add('张三')
        accounts = self.accounts.registry().accounts()
        for account in accounts:
            controller = self.accounts._controller_for(account)
            controller.results = [Result('signed', '今日打卡已完成，当天不再重复检查',
                                         at='2026-10-04T21:05:00+08:00')]
        with patch('desktop_bridge.windows_notifications.show_toast') as toast:
            self.bridge._tick()
        messages = [call.args[0] for call in toast.call_args_list]
        self.assertEqual(len(messages), 2, '每个账号各自的结果都要提醒一次')
        self.assertIn('账号 1', messages[0])
        self.assertIn('张三', messages[1])

    def test_one_accounts_repeat_is_still_suppressed(self):
        controller = self.accounts.controller
        result = Result('signed', '今日打卡已完成，当天不再重复检查', at='2026-10-04T21:05:00+08:00')
        controller.results = [result]
        with patch('desktop_bridge.windows_notifications.show_toast') as toast:
            self.bridge._tick()
            controller.results = [result]
            self.bridge._tick()
        self.assertEqual(len(toast.call_args_list), 1)

    def test_cancelling_from_the_ui_reaches_every_account(self):
        self.accounts.add('张三')
        accounts = self.accounts.registry().accounts()
        controllers = [self.accounts._controller_for(account) for account in accounts]
        result = self.bridge.dispatch('dorm_cancel')
        self.assertTrue(result['ok'])
        self.assertIn('所有账号', result['message'])
        self.assertTrue(all(controller.cancelled for controller in controllers))

    def test_cancellation_reaches_both_controllers_while_another_action_holds_the_lock(self):
        dorm = self.accounts.controller
        sport = MagicMock()
        self.bridge._lptiyu_override = sport
        finished = threading.Event()
        results = []

        def cancel():
            try:
                results.append(self.bridge.dispatch('dorm_cancel'))
                results.append(self.bridge.dispatch('lptiyu_cancel'))
            finally:
                finished.set()

        worker = threading.Thread(target=cancel)
        try:
            with self.bridge._mutation:
                worker.start()
                self.assertTrue(finished.wait(2), '取消请求在等待其他操作释放锁')
                self.assertTrue(dorm.cancelled)
                sport.cancel_work.assert_called_once_with()
        finally:
            worker.join()
        self.assertEqual([result['ok'] for result in results], [True, True])

    def test_update_install_waits_for_every_account_not_just_the_active_one(self):
        self.accounts.add('张三')
        other = self.accounts.registry().accounts()[1]
        self.accounts._controller_for(other).busy = True
        with patch.object(self.bridge._updates, 'install', return_value='打开安装向导') as install:
            result = self.bridge.dispatch('update_install', {'confirmed': True, 'version': '9.9.9'})
        self.assertFalse(result['ok'])
        install.assert_not_called()

    def test_the_snapshot_lists_accounts_without_exposing_paths(self):
        self.bridge.dispatch('account_add', {'name': '张三'})
        block = self.bridge.snapshot()['accounts']
        self.assertEqual([item['name'] for item in block['items']], ['账号 1', '张三'])
        self.assertEqual([item['active'] for item in block['items']], [False, True])
        self.assertEqual(block['active'], block['items'][1]['id'])
        self.assertNotIn(self.tmp.name, json.dumps(block))

    def test_adding_an_account_switches_the_whole_dorm_view_to_it(self):
        self.bridge.dispatch('dorm_save', {'enabled': True, 'start': '21:00', 'end': '23:30',
                                           'interval': 600, 'location_source': 'windows'})
        first = self.bridge.snapshot()['dorm']['settings']
        self.assertEqual(first['interval'], 600)
        self.assertTrue(self.bridge.dispatch('account_add', {'name': '张三'})['ok'])
        second = self.bridge.snapshot()['dorm']
        self.assertEqual(second['settings']['interval'], 300)      # 新账号是默认值
        self.assertFalse(second['settings']['enabled'])
        self.assertEqual(second['schedule'], '自动打卡：关闭')

    def test_switching_back_restores_the_first_account_settings(self):
        self.bridge.dispatch('dorm_save', {'enabled': True, 'start': '21:00', 'end': '23:30',
                                           'interval': 600, 'location_source': 'windows'})
        first_id = self.bridge.snapshot()['accounts']['active']
        self.bridge.dispatch('account_add', {'name': '张三'})
        result = self.bridge.dispatch('account_switch', {'id': first_id})
        self.assertTrue(result['ok'])
        self.assertIn('账号 1', result['message'])
        self.assertEqual(self.bridge.snapshot()['dorm']['settings']['interval'], 600)
        self.assertEqual(self.bridge.snapshot()['accounts']['active'], first_id)

    def test_switching_resets_the_location_state_to_the_new_account_source(self):
        self.accounts.add('模拟账号')
        second_id = self.accounts.registry().active_id()
        second = self.accounts.controller
        second.store.save_settings(Settings(location_source='simulation'))
        self.accounts.switch(self.accounts.registry().accounts()[0].id)
        self.bridge._location_state = {'state': 'ready', 'message': '旧账号的定位结果',
                                       'source': 'windows', 'accuracy': 12, 'checked': '刚刚'}
        self.assertTrue(self.bridge.dispatch('account_switch', {'id': second_id})['ok'])
        self.assertIn('模拟', self.bridge.snapshot()['location']['message'])
        self.assertEqual(self.bridge.snapshot()['location']['state'], 'idle')

    def test_switching_is_allowed_while_an_account_is_checking_in(self):
        """第二阶段：切换只是换界面在看谁，后台账号的操作不受影响，也不再被拒绝。"""
        self.accounts.add('张三')
        second = self.accounts.registry().active_id()
        self.accounts.switch(self.accounts.registry().accounts()[0].id)
        busy = self.accounts.controller
        busy.busy = True
        result = self.bridge.dispatch('account_switch', {'id': second})
        self.assertTrue(result['ok'])
        self.assertIn('已切换', result['message'])
        self.assertEqual(self.bridge.snapshot()['accounts']['active'], second)
        self.assertTrue(busy.busy, '切走不影响后台账号正在进行的操作')
        self.assertFalse(busy.closed)

    def test_deleting_the_account_that_is_checking_in_is_refused_from_the_ui(self):
        self.accounts.add('正在打卡的')
        target = self.accounts.registry().active_id()
        profile = self.root / 'accounts' / target
        self.accounts.controller.busy = True
        result = self.bridge.dispatch('account_delete', {'id': target, 'confirmed': True})
        self.assertFalse(result['ok'])
        self.assertIn('正在打卡', result['message'])
        self.assertTrue(profile.is_dir())

    def test_renaming_uses_the_backend_clean_name(self):
        account_id = self.bridge.snapshot()['accounts']['active']
        self.assertTrue(self.bridge.dispatch('account_rename',
                                             {'id': account_id, 'name': '  张三\u0007  '})['ok'])
        self.assertEqual(self.bridge.snapshot()['accounts']['items'][0]['name'], '张三')
        self.assertFalse(self.bridge.dispatch('account_rename',
                                              {'id': account_id, 'name': '  '})['ok'])

    def test_deleting_requires_confirmation_and_removes_only_that_profile(self):
        keep = self.bridge.snapshot()['accounts']['active']
        self.bridge.dispatch('account_add', {'name': '要删的'})
        target = self.bridge.snapshot()['accounts']['active']
        profile = self.root / 'accounts' / target
        self.assertTrue(profile.is_dir())
        self.assertFalse(self.bridge.dispatch('account_delete', {'id': target})['ok'])
        self.assertTrue(profile.is_dir())
        self.assertFalse(self.bridge.dispatch('account_delete',
                                              {'id': target, 'confirmed': 'yes'})['ok'])
        self.assertTrue(profile.is_dir())
        self.assertTrue(self.bridge.dispatch('account_delete',
                                             {'id': target, 'confirmed': True})['ok'])
        self.assertFalse(profile.exists())
        self.assertEqual(self.bridge.snapshot()['accounts']['active'], keep)

    def test_the_last_account_cannot_be_deleted(self):
        only = self.bridge.snapshot()['accounts']['active']
        result = self.bridge.dispatch('account_delete', {'id': only, 'confirmed': True})
        self.assertFalse(result['ok'])
        self.assertEqual(len(self.bridge.snapshot()['accounts']['items']), 1)

    def test_unified_credentials_follow_the_active_account(self):
        first_root = self.bridge._active_idm_store().root
        self.bridge.dispatch('account_add', {'name': '张三'})
        second_root = self.bridge._active_idm_store().root
        self.assertNotEqual(first_root, second_root)
        self.assertEqual(first_root.parent.parent, self.root / 'accounts')
        self.assertEqual(second_root, self.root / 'accounts' / self.bridge.snapshot()['accounts']['active'] / 'idm')

    def test_active_account_status_uses_its_row_without_a_second_read(self):
        self.accounts.add('张三')
        active_id = self.accounts.registry().active_id()
        active = self.accounts.idm_store(active_id)
        with patch.object(active, 'exists', return_value=True), \
                patch.object(active, 'load', return_value=MagicMock(username='active-user')) as load:
            snapshot = self.bridge.snapshot(None)
        load.assert_called_once_with()
        self.assertTrue(snapshot['dorm']['has_idm_credentials'])
        self.assertEqual(snapshot['dorm']['idm_username'], 'active-user')
        for row in snapshot['accounts']['items']:
            self.assertEqual(row['idm_username'], 'active-user' if row['id'] == active_id else '')

    def test_a_broken_registry_degrades_the_dorm_block_and_not_the_snapshot(self):
        (self.root / 'accounts' / 'accounts.json').write_text('{', encoding='utf-8')
        state = self.bridge.snapshot()
        self.assertIn('损坏', state['accounts']['error'])
        self.assertEqual(state['accounts']['items'], [])
        self.assertIn('损坏', state['dorm']['message'])
        self.assertIn('network', state)                     # 校园网区块不受影响
        self.bridge._tick()                                 # 轮询安静跳过，不抛
        self.assertTrue(self.bridge.dispatch('account_add', {'name': 'x'})['ok'] is False)
        self.assertTrue(self.bridge.dispatch('dorm_query')['ok'] is False)
        self.bridge._close()

    def test_closing_the_bridge_closes_the_active_controller(self):
        controller = self.accounts.controller
        self.bridge._close()
        self.assertTrue(controller.closed)


    def test_the_preview_bridge_manages_demo_accounts_without_touching_disk(self):
        """预览/演示 bridge 也要能完整演示切换器，且一个字节都不写。"""
        with patch('desktop_bridge.DormAccounts') as real_accounts:
            preview = PreviewBridge()
            snapshot = preview.snapshot()
            state = snapshot['accounts']
            self.assertEqual(state['max'], 10)
            self.assertEqual(snapshot['lptiyu']['members']['max'], 10)
            self.assertEqual([item['name'] for item in state['items']], ['演示账号一', '演示账号二'])
            self.assertEqual(state['active'], 'demo1')
            self.assertFalse(state['busy'])
            self.assertTrue(state['items'][0]['signed_today'])
            self.assertTrue(state['items'][0]['enabled'])
            self.assertFalse(state['items'][1]['enabled'])
            self.assertEqual(preview.snapshot()['dorm']['idm_username'], '2026000000')

            self.assertTrue(preview.dispatch('account_switch', {'id': 'demo2'})['ok'])
            switched = preview.snapshot()
            self.assertEqual(switched['accounts']['active'], 'demo2')
            self.assertEqual(switched['dorm']['idm_username'], '')
            self.assertFalse(switched['dorm']['has_idm_credentials'])

            self.assertTrue(preview.dispatch('account_add', {'name': '演示·实验室'})['ok'])
            self.assertEqual(preview.snapshot()['accounts']['items'][-1]['name'], '演示·实验室')
            self.assertTrue(preview.dispatch('account_rename',
                                             {'id': 'demo2', 'name': '  改过的  '})['ok'])
            self.assertEqual(preview.snapshot()['accounts']['items'][1]['name'], '改过的')
            self.assertFalse(preview.dispatch('account_rename', {'id': 'demo2', 'name': ' '})['ok'])
            self.assertFalse(preview.dispatch('account_delete', {'id': 'demo2'})['ok'])
            self.assertTrue(preview.dispatch('account_delete',
                                             {'id': 'demo2', 'confirmed': True})['ok'])
            items = preview.snapshot()['accounts']['items']
            self.assertEqual([item['id'] for item in items], ['demo1', 'demo3'])
            self.assertEqual([item['active'] for item in items].count(True), 1,
                             '演示账号列表也必须有且只有一个活动账号')
            self.assertTrue(items[1]['active'], '删掉的是别的账号，活动账号不该换人')
            real_accounts.assert_not_called()

    def test_the_preview_bridge_cannot_delete_its_last_demo_account(self):
        preview = PreviewBridge()
        self.assertTrue(preview.dispatch('account_delete', {'id': 'demo2', 'confirmed': True})['ok'])
        result = preview.dispatch('account_delete', {'id': 'demo1', 'confirmed': True})
        self.assertFalse(result['ok'])
        self.assertIn('至少保留一个账号', result['message'])


class AgentSnapshotTickTests(unittest.TestCase):
    """_tick 读 SYSTEM 代理的 runtime.json：快照过期绝不能继续显示「连接正常」。

    2026-10-24：代理在 14:08 冻住（最后状态 online），界面却一直显示连接正常；用户点击
    后旧 agent_ipc 永久阻塞，于是「点击认证卡死且没有任何日志」。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.controller = MagicMock()
        self.controller.latest = Result('idle', '尚未查询今日任务')
        self.controller.busy = False
        self.controller.store.settings.return_value = Settings()
        self.controller.store.root = self.root / 'dorm'
        self.controller.store.history.return_value = ''
        self.controller.schedule_text.return_value = '自动打卡：关闭'
        self.controller.drain.return_value = []
        self.patches = [
            patch('desktop_bridge.gui.ensure_user_config', side_effect=lambda p: p),
            patch('desktop_bridge.gui.load_gui_settings', return_value=GuiSettings('student', '', 60)),
            patch('desktop_bridge.gui.is_startup_enabled', return_value=False),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.bridge = DesktopBridge(self.root / 'config.ini', dorm=self.controller)
        self.addCleanup(self.bridge._close)
        self.bridge._agent = True
        self.runtime = self.root / 'runtime.json'

    def _write_runtime(self, state, updated_at, detail='', update=None):
        agent_ipc.write_snapshot(self.runtime, agent_ipc.RuntimeSnapshot(
            'boot', state, False, '', detail, updated_at, update or {}))

    def test_agent_health_and_update_progress_recover_together(self):
        now = dt.datetime.now().astimezone()
        old = now - dt.timedelta(minutes=40)
        update = {'state': 'downloading', 'latest_version': '2.0', 'progress': 60}
        self.bridge._tick()
        self.assertEqual(self.bridge.snapshot()['network']['agent_health'], 'waiting')
        for when, health, state in ((now, 'running', 'downloading'), (old, 'stale', 'idle'),
                                    (now, 'running', 'downloading')):
            self._write_runtime('online_external', when.isoformat(), update=update)
            self.bridge._tick()
            snapshot = self.bridge.snapshot(None)
            self.assertEqual(snapshot['network']['agent_health'], health)
            self.assertEqual(snapshot['update']['state'], state)
            self.assertEqual(snapshot['update']['progress'], 0 if health == 'stale' else 60)
        self._write_runtime('online_external', now.isoformat(), update={'state': 'invalid'})
        self.bridge._tick()
        self.assertEqual(self.bridge.snapshot()['update']['state'], 'idle')
        self.runtime.write_text('{}', encoding='utf-8')
        self.bridge._tick()
        self.assertEqual(self.bridge.snapshot()['network']['agent_health'], 'waiting')

    def test_disabling_startup_clears_the_previous_service_status(self):
        self._write_runtime('online_external', dt.datetime.now().astimezone().isoformat(),
                            update={'state': 'installing', 'progress': 100})
        self.bridge._tick()
        with patch('desktop_bridge.gui.save_gui_settings'), patch('desktop_bridge.gui.set_startup_enabled'):
            result = self.bridge.dispatch('network_save', {'username': 'student', 'interval': 60, 'startup': False})
        self.assertTrue(result['ok'])
        snapshot = self.bridge.snapshot(None)
        self.assertEqual(snapshot['network']['state'], 'stopped')
        self.assertEqual(snapshot['network']['agent_health'], 'disabled')
        self.assertEqual(snapshot['update']['state'], 'idle')
        self.assertNotIn('安装前会征求确认', snapshot['update']['message'])

    def test_a_fresh_snapshot_keeps_its_mapping_and_shows_the_detection_time(self):
        fresh = dt.datetime.now().astimezone().replace(microsecond=0) - dt.timedelta(seconds=5)
        self._write_runtime('online_external', fresh.isoformat(), detail='already authenticated')
        self.bridge._tick()
        network = self.bridge.snapshot()['network']
        self.assertEqual(network['state'], 'online')
        self.assertEqual(network['message'], 'already authenticated')
        self.assertEqual(network['checked'], fresh.strftime('%H:%M:%S'),
                         '新鲜快照要显示真实检测时间，而不是「尚未执行连接检测」')
        self.assertEqual(self.bridge._last_agent.state, 'online_external')

    def test_a_frozen_snapshot_is_reported_as_an_error_not_as_online(self):
        frozen = (dt.datetime.now().astimezone().replace(microsecond=0)
                  - dt.timedelta(minutes=40))
        self._write_runtime('online_external', frozen.isoformat(), detail='already authenticated')
        with patch.object(self.bridge._notification_tracker, 'evaluate') as evaluate, \
                patch('desktop_bridge.windows_notifications.show_toast') as toast:
            self.bridge._tick()
        evaluate.assert_not_called()
        toast.assert_not_called()
        network = self.bridge.snapshot()['network']
        self.assertEqual(network['state'], 'error', '冻结的快照绝不能继续显示「连接正常」')
        self.assertEqual(network['message'],
                         f'后台检测已停止响应（最后同步于 {frozen.strftime("%H:%M")}）')
        self.assertEqual(network['checked'], frozen.strftime('%H:%M:%S'))
        self.assertEqual(self.bridge._last_agent.state, 'online_external',
                         '仍记录最后一份快照，重试/抑制通知还要用到它')

    def test_a_snapshot_without_a_trustworthy_time_is_never_shown_as_fresh(self):
        # 空、乱码、以及没有时区的本地时间都无法证明代理还活着，一律按过期处理。
        for value in ('', 'not-a-time', '2026-10-24T14:08:04'):
            with self.subTest(updated_at=value):
                self._write_runtime('online_campus', value, detail='already authenticated')
                with patch('desktop_bridge.windows_notifications.show_toast') as toast:
                    self.bridge._tick()
                network = self.bridge.snapshot()['network']
                self.assertEqual(network['state'], 'error')
                self.assertEqual(network['message'], '后台检测已停止响应',
                                 '不知道时间时不能编一个 HH:MM 出来')
                toast.assert_not_called()

    def test_network_actions_report_a_pipe_timeout_as_its_own_message_quickly(self):
        for action in ('network_check', 'network_start'):
            with self.subTest(action=action):
                with patch('desktop_bridge.agent_ipc.send_command',
                           side_effect=TimeoutError('no reply from agent')):
                    started = time.monotonic()
                    result = self.bridge.dispatch(action)
                    elapsed = time.monotonic() - started
                self.assertFalse(result['ok'])
                self.assertEqual(result['message'], '后台认证服务没有响应；请稍后重试，或重启电脑后再试。')
                self.assertLess(elapsed, 2.0, '超时必须是有界失败，不能把界面挂住')

    def test_update_check_timeout_does_not_fall_back_to_the_generic_message(self):
        with patch('desktop_bridge.agent_ipc.send_command',
                   side_effect=TimeoutError('no reply from agent')):
            result = self.bridge.dispatch('update_check')
        self.assertFalse(result['ok'])
        self.assertEqual(result['message'], '后台认证服务没有响应；请稍后重试，或重启电脑后再试。')

    def test_an_ordinary_pipe_error_keeps_the_bounded_generic_message(self):
        # 只把 TimeoutError 单独翻译；其它 OSError 仍是兜底的短句，不泄露原始异常。
        with patch('desktop_bridge.agent_ipc.send_command', side_effect=OSError('broken pipe')):
            result = self.bridge.dispatch('network_check')
        self.assertFalse(result['ok'])
        self.assertEqual(result['message'], '操作未完成，请检查本机权限、配置和网络后重试。')


class LptiyuBridgeTests(unittest.TestCase):
    """乐跑区块: 快照脱敏、动作分发、独立降级。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        from lptiyu_panel import LptiyuController
        from lptiyu_store import Settings, Store

        self.store = Store(Path(self.tmp.name) / 'lptiyu')
        self.store.save_identity({'name': '陈同学', 'student_num': '222025321102104',
                                  'uid': '17987537', 'school_id': '837',
                                  'card_id': '222025321102104'})
        self.store.save_token_record('LP-SECRET-TOKEN', issued_at='2026-11-11T01:07:18',
                                     source='test')
        self.store.save_settings(Settings(enabled=True, run_time='06:30'))
        self.controller = LptiyuController(store=self.store,
                                           clock=lambda: _at('2026-11-11T07:00:00'))
        self.addCleanup(self.controller.close)
        # 测试隔离: 本机研究库真实存在, 绝不能让它被后台同步读到; 采集 subprocess 钉死。
        lab = patch.object(Store, 'lab_dir', lambda self: '')
        grab = patch('lptiyu_panel.subprocess.run')
        lab.start(); grab.start()
        self.addCleanup(lab.stop); self.addCleanup(grab.stop)
        with patch('desktop_bridge.gui.ensure_user_config', side_effect=lambda p: p), \
             patch('desktop_bridge.gui.load_gui_settings', return_value=GuiSettings('student', 'never-expose', 60)), \
             patch('desktop_bridge.gui.is_startup_enabled', return_value=False):
            self.bridge = DesktopBridge(Path(self.tmp.name) / 'config.ini',
                                        dorm=MagicMock(), lptiyu=self.controller)

    def _save_term_limit(self, limit):
        return self.bridge.dispatch('lptiyu_save', {
            'member_id': self.store.active_member_id(), 'term_run_limit': limit})

    def test_snapshot_exposes_state_without_the_token_itself(self):
        state = self.bridge.snapshot()['lptiyu']
        self.assertTrue(state['available'])
        self.assertTrue(state['has_token'])
        self.assertNotIn('LP-SECRET-TOKEN', str(state), 'token 绝不能出现在快照里')
        self.assertEqual(state['identity']['name'], '陈同学')
        self.assertIn('自动跑步', state['schedule'])

    def test_lptiyu_term_count_binds_the_requested_member(self):
        member_id = self.store.active_member_id()
        with patch.object(self.controller, 'start_term_count', create=True, return_value=True) as start:
            self.assertFalse(self.bridge.dispatch('lptiyu_term_count', {'member_id': 'wrong'})['ok'])
            start.assert_not_called()
            self.assertTrue(self.bridge.dispatch('lptiyu_term_count', {'member_id': member_id})['ok'])
            start.assert_called_once_with(member_id)

    def test_lptiyu_term_progress_snapshot_uses_active_members_limit_and_cached_answer(self):
        member_id = self.store.active_member_id()
        self.assertTrue(self._save_term_limit(28)['ok'])
        self.store.record_sync('fixture')
        with patch.object(self.controller, 'term_progress', create=True,
                          return_value={'state': 'ready', 'count': 24,
                                        'checked_at': '2026-11-11T07:00:00'}) as cached, \
                patch.object(self.controller, 'start_term_count', create=True) as start:
            state = self.bridge.snapshot()['lptiyu']
            cached.assert_called_once_with(member_id)
            start.assert_not_called()
        self.assertEqual(state['term_progress'], {
            'member_id': member_id, 'state': 'ready', 'count': 24, 'limit': 28,
            'message': '', 'checked_at': '2026-11-11T07:00:00',
        })
        self.assertEqual(state['token_synced_at'], self.store.sync_record()['at'])

    def test_run_all_members_setting_round_trips(self):
        result = self.bridge.dispatch('lptiyu_save', {'enabled': True,
                                                      'run_time': '06:30',
                                                      'run_all_members': False})
        self.assertTrue(result['ok'])
        self.assertFalse(self.controller.store.settings().run_all_members)
        state = self.bridge.snapshot()['lptiyu']
        self.assertIs(state['settings']['run_all_members'], False)
        # 缺席时不回退默认: 沿用上一份设置
        self.bridge.dispatch('lptiyu_save', {'enabled': True, 'run_time': '06:30'})
        self.assertFalse(self.controller.store.settings().run_all_members)

    def test_snapshot_carries_run_progress_for_the_ui(self):
        self.controller._progress(2, 4,
                                  ['准备凭证', '生成轨迹', '提交成绩', '等待判定'],
                                  '正在生成跑步轨迹…')
        state = self.bridge.snapshot()['lptiyu']
        self.assertEqual(state['state'], 'running')
        self.assertEqual(state['progress'], {'step': 2, 'total': 4,
                                             'labels': ['准备凭证', '生成轨迹',
                                                        '提交成绩', '等待判定']})
        # 收尾状态把进度摘掉, 界面的进度条才不会挂在结果上
        self.controller._set_latest('signed', '今日跑步已完成')
        state = self.bridge.snapshot()['lptiyu']
        self.assertIsNone(state['progress'])

    def test_signed_today_does_not_hide_busy_dry_run_progress(self):
        self.store.mark_signed(dt.date.today().isoformat(), {'distance': '2.3 km'})
        self.assertEqual(self.bridge.snapshot()['lptiyu']['state'], 'signed')

        labels = ['准备凭证', '生成轨迹', '本地校验']
        message = '开始验证：正在检查凭证与账号状态…'
        self.controller._progress(1, len(labels), labels, message)
        with patch.object(self.controller, 'busy', True):
            state = self.bridge.snapshot()['lptiyu']
        self.assertTrue(state['busy'])
        self.assertEqual(state['state'], 'running')
        self.assertEqual(state['message'], message)
        self.assertEqual(state['progress'], {'step': 1, 'total': 3, 'labels': labels})

    def test_lptiyu_term_status_belongs_to_the_active_member(self):
        self.assertTrue(self._save_term_limit(28)['ok'])
        first_id = self.store.active_member_id()
        second = self.store.file_captured_credential({
            'token': 'STRANGER-TOKEN', 'uid': 17980009, 'student_num': '2025009',
            'school_id': '837', 'card_id': '2025009', 'source': 'capture'})
        self.store.switch_member(second['id'])
        self.controller._set_latest('term_count_unavailable', '第二位成员读取次数失败')
        self.assertTrue(self.bridge.dispatch('lptiyu_member_switch', {'id': first_id})['ok'])
        self.assertEqual(self.bridge.snapshot()['lptiyu']['state'], 'idle')

        self.controller._set_latest('term_quota', '第一位成员本学期有效跑步 28 次')
        self.store.switch_member(second['id'])
        self.controller._set_latest('signed', '第二位成员今日跑步已完成')
        self.store.switch_member(first_id)
        state = self.bridge.snapshot()['lptiyu']
        self.assertEqual(state['state'], 'term_quota')
        self.assertEqual(state['message'], '第一位成员本学期有效跑步 28 次')

    def test_run_status_describes_the_active_member_after_a_sweep(self):
        """轮跑把上一个人的结果留在 latest: 换回自己后两张卡片必须是同一次跑步。

        实测(v1.9.35): 21:53 轮跑完「222025321102107」, latest 停在
        「今日跑步已完成 · 2.51km」, 21:55 切回小王 —— 今日卡片写着别人的 2.51km,
        而「最近成绩」读的是小王自己的 2.27km。
        """
        day = dt.date.today().isoformat()
        first_id = self.store.active_member_id()
        self.store.mark_signed(day, {'distance': '2.27km', 'pace': "6'19\"",
                                     'zone': '西南大学-第一运动场跑区'})
        self.controller._set_latest('signed', "今日跑步已完成 · 2.27km · 配速 6'19\"/km")
        second = self.store.file_captured_credential({
            'token': 'STRANGER-TOKEN', 'uid': 17980009, 'student_num': '2025009',
            'school_id': '837', 'card_id': '2025009', 'source': 'capture'})
        self.store.switch_member(second['id'])
        self.store.mark_signed(day, {'distance': '2.51km', 'pace': "6'13\"",
                                     'zone': '西南大学第四运动场跑区'})
        self.controller._set_latest('signed', "今日跑步已完成 · 2.51km · 配速 6'13\"/km")
        self.store.switch_member(first_id)

        state = self.bridge.snapshot()['lptiyu']
        self.assertEqual(state['state'], 'signed')
        self.assertEqual(state['last']['distance'], '2.27km')
        self.assertIn('2.27km', state['message'])
        self.assertNotIn('2.51', state['message'],
                         '今日卡片不能挂着另一位成员的跑步距离')

    def test_today_message_and_last_record_read_the_same_run(self):
        """正文与「最近成绩」必须同源: 换谁算都只该有一个公里数。"""
        day = dt.date.today().isoformat()
        self.store.mark_signed(day, {'distance': '2.27km', 'pace': "6'19\"",
                                     'zone': '西南大学-第一运动场跑区'})
        # 内存里的收尾文案与落盘记录不一致时(例如老版本/别的成员留下的),
        # 卡片只认今天这条记录。
        self.controller._set_latest('signed', "今日跑步已完成 · 2.51km · 配速 6'13\"/km")
        state = self.bridge.snapshot()['lptiyu']
        self.assertEqual(state['state'], 'signed')
        self.assertEqual(state['message'], "今日跑步已完成 · 2.27km · 配速 6'19\"/km")
        self.assertEqual(state['last']['distance'], '2.27km',
                         '最近成绩与正文必须指向同一条跑步记录')

    def test_a_foreign_run_is_not_reported_on_the_active_members_card(self):
        first_id = self.store.active_member_id()
        second = self.store.file_captured_credential({
            'token': 'STRANGER-TOKEN', 'uid': 17980009, 'student_num': '2025009',
            'school_id': '837', 'card_id': '2025009', 'source': 'capture'})
        self.store.switch_member(second['id'])
        self.store.mark_signed(dt.date.today().isoformat(), {'distance': '2.51km'})
        self.controller._set_latest('signed', '今日跑步已完成 · 2.51km')
        self.store.switch_member(first_id)

        state = self.bridge.snapshot()['lptiyu']
        self.assertEqual(state['state'], 'idle', '自己今天还没跑, 不能显示「今日已完成」')
        self.assertNotIn('2.51', state['message'], '别人的跑步结果不能挂在今天卡片上')
        self.assertIsNone(state['last'], '最近成绩只看当前成员自己的记录')

    def test_yesterdays_signed_status_is_not_shown_as_today(self):
        yesterday = (dt.date.today() - dt.timedelta(days=1)).isoformat()
        self.store._m_write('status.json', {'state': 'signed',
                                            'message': '今日跑步已完成 · 2.27km',
                                            'detail': ''})
        self.store._m_write('signed.json', {'date': yesterday, 'distance': '2.27km',
                                            'pace': "6'19\"", 'zone': '第一运动场'})
        self.controller.latest = None                 # 重启后内存态是空的

        state = self.bridge.snapshot()['lptiyu']
        self.assertEqual(state['state'], 'idle', '跨零点后「今日」不能继续用昨天的结论')
        self.assertNotIn('今日跑步已完成', state['message'])
        self.assertEqual(state['last']['date'], yesterday, '最近成绩照实写昨天的日期')

    def test_lptiyu_term_status_is_historical_when_limit_cleared(self):
        self.assertTrue(self._save_term_limit(28)['ok'])
        self.controller._set_latest('term_quota', '本学期有效跑步 28 次')
        self.assertTrue(self._save_term_limit(None)['ok'])
        self.assertEqual(self.bridge.snapshot()['lptiyu']['state'], 'idle')
        self.store.mark_signed(dt.date.today().isoformat(), {'distance': '2.3 km'})
        state = self.bridge.snapshot()['lptiyu']
        self.assertEqual(state['state'], 'signed')
        self.assertIn('2.3 km', state['message'])

    def test_lptiyu_term_status_does_not_hide_busy_run_progress(self):
        self.assertTrue(self._save_term_limit(28)['ok'])
        self.controller._set_latest('term_quota', '本学期有效跑步 28 次')
        self.controller._progress(2, 4, ['凭证', '次数', '提交', '判定'], '正在读取次数')
        with patch.object(self.controller, 'busy', True):
            state = self.bridge.snapshot()['lptiyu']
        self.assertEqual(state['state'], 'running')
        self.assertEqual(state['progress']['step'], 2)

    def test_lptiyu_term_status_is_historical_when_limit_is_raised(self):
        self.assertTrue(self._save_term_limit(28)['ok'])
        self.store._m_write('status.json', {
            'state': 'term_quota', 'message': '已达上限（28/28 次）', 'term_run_limit': 28})
        self.assertEqual(self.bridge.snapshot()['lptiyu']['state'], 'term_quota')
        self.assertTrue(self._save_term_limit(32)['ok'])
        self.assertEqual(self.bridge.snapshot()['lptiyu']['state'], 'idle')

    def test_snapshot_exposes_the_member_list_without_secrets(self):
        state = self.bridge.snapshot()['lptiyu']
        members = state['members']
        self.assertEqual(members['error'], '')
        self.assertEqual(len(members['items']), 1)
        self.assertEqual(members['items'][0]['name'], '陈同学')
        self.assertTrue(members['items'][0]['active'])
        self.assertTrue(members['items'][0]['has_token'])
        self.assertNotIn('LP-SECRET-TOKEN', str(members), '成员清单也不该带出凭证')
        # 巡检结果跟着快照走: 探活一次后 alive 变成 False
        self.store.record_probe(False)
        item = self.bridge.snapshot()['lptiyu']['members']['items'][0]
        self.assertIs(item['alive'], False)

    def test_member_switch_changes_the_active_member(self):
        self.store.file_captured_credential({
            'token': 'STRANGER-TOKEN', 'uid': 17980009, 'student_num': '2025009',
            'school_id': '837', 'card_id': '2025009', 'source': 'capture'})
        members = self.store.members_status()
        stranger = next(item for item in members['items'] if not item['active'])
        result = self.bridge.dispatch('lptiyu_member_switch', {'id': stranger['id']})
        self.assertTrue(result['ok'])
        self.assertIn('切换', result['message'])
        self.assertEqual(self.store.identity()['student_num'], '2025009')
        snapshot = self.bridge.snapshot()['lptiyu']['members']
        self.assertEqual(snapshot['active'], stranger['id'])

    def test_member_rename_uses_the_cleaned_name(self):
        member = self.store.members_status()['items'][0]
        result = self.bridge.dispatch('lptiyu_member_rename',
                                      {'id': member['id'], 'name': '  柚子  '})
        self.assertTrue(result['ok'])
        self.assertIn('柚子', result['message'])
        self.assertEqual(self.store.members_status()['items'][0]['name'], '柚子')

    def test_member_delete_requires_confirmation_and_removes_data(self):
        member = self.store.members_status()['items'][0]
        refused = self.bridge.dispatch('lptiyu_member_delete', {'id': member['id']})
        self.assertFalse(refused['ok'], '没有确认就不能删成员')
        result = self.bridge.dispatch('lptiyu_member_delete',
                                      {'id': member['id'], 'confirmed': True})
        self.assertTrue(result['ok'])
        self.assertEqual(self.store.members_status()['items'], [])
        self.assertFalse(self.store.has_token(), '删除成员 = 退出账号, 凭证一起清')

    def test_member_import_requires_pin_and_a_file(self):
        import tempfile
        from lptiyu_credential import export_file_name, seal_credential
        # 没有 PIN / 没有 PIN 且没文件: 都被拒
        self.assertFalse(self.bridge.dispatch('lptiyu_member_import', {})['ok'])
        self.assertFalse(self.bridge.dispatch('lptiyu_member_import', {'pin': 'x'})['ok'])

    def test_member_import_files_the_credential(self):
        import tempfile
        from lptiyu_credential import export_file_name, seal_credential
        cred = {'token': 'IMPORTED-1', 'uid': 17980009, 'student_num': '2025009',
                'school_id': 837, 'card_id': '2025009'}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / export_file_name()
            path.write_text(json.dumps(seal_credential(cred, '888999')),
                            encoding='utf-8')
            from unittest import mock
            import lptiyu_credential as lc
            with mock.patch.object(lc, 'candidate_dirs', lambda: [Path(tmp)]):
                wrong = self.bridge.dispatch('lptiyu_member_import',
                                             {'pin': '000000'})
                self.assertFalse(wrong['ok'])
                self.assertIn('PIN', wrong['message'])
                result = self.bridge.dispatch('lptiyu_member_import',
                                              {'pin': '888999'})
            self.assertTrue(result['ok'])
            self.assertIn('导入', result['message'])
            members = self.store.members_status()
            filed = next(item for item in members['items']
                         if item['student_num'] == '2025009')
            self.assertTrue(filed['has_token'])
            # 新成员不顶掉活动成员
            self.assertTrue(members['items'][0]['active'])
            self.assertEqual(self.store.identity()['student_num'],
                             '222025321102104')

    def test_member_actions_refuse_while_the_controller_is_busy(self):
        self.controller.busy = True
        member = self.store.members_status()['items'][0]
        result = self.bridge.dispatch('lptiyu_member_switch', {'id': member['id']})
        self.assertFalse(result['ok'])
        self.assertIn('等待', result['message'])

    def test_snapshot_degrades_when_the_store_is_unreadable(self):
        self.controller.store.settings = lambda: (_ for _ in ()).throw(OSError('bad'))
        state = self.bridge.snapshot()['lptiyu']
        self.assertFalse(state['available'])
        self.assertEqual(state['message'], '乐跑设置暂时无法读取')

    def test_lptiyu_save_roundtrips_settings(self):
        result = self.bridge.dispatch('lptiyu_save', {
            'enabled': True, 'run_time': '06:30', 'dist_lo': 2.9, 'dist_hi': 3.1,
            'pace_lo': 245, 'pace_hi': 280, 'anchor_max_m': 20, 'max_per_day': 1,
            'time_lo': '06:00', 'time_hi': '23:00'})
        self.assertTrue(result['ok'])
        settings = self.store.settings()
        self.assertTrue(settings.enabled)
        self.assertEqual(settings.pace_range(), (245, 280))

    def test_obsolete_capture_proxy_port_is_ignored_when_saving_other_settings(self):
        result = self.bridge.dispatch('lptiyu_save', {'capture_proxy_port': 18781.5, 'run_time': '07:00'})
        self.assertTrue(result['ok'])
        settings = self.bridge.snapshot()['lptiyu']['settings']
        self.assertNotIn('capture_proxy_port', settings)
        self.assertEqual(settings['run_time'], '07:00')

    def test_lptiyu_term_limit_is_saved_preserved_on_partial_updates_and_removable(self):
        self.assertIsNone(self.bridge.snapshot()['lptiyu']['settings'].get('term_run_limit'))
        result = self._save_term_limit(28)
        self.assertTrue(result['ok'])
        self.assertEqual(self.bridge.snapshot()['lptiyu']['settings'].get('term_run_limit'), 28)

        result = self.bridge.dispatch('lptiyu_save', {'zone_id': '1874'})
        self.assertTrue(result['ok'])
        self.assertEqual(self.store.settings().term_run_limit, 28)

        result = self._save_term_limit(None)
        self.assertTrue(result['ok'])
        self.assertIsNone(self.store.settings().term_run_limit)

    def test_lptiyu_invalid_term_limit_keeps_saved_settings(self):
        self._save_term_limit(28)
        for invalid in (0, -1, 2.5, True, '28', ''):
            with self.subTest(invalid=invalid):
                result = self._save_term_limit(invalid)
                self.assertFalse(result['ok'])
                self.assertIn('学期跑步上限', result['message'])
                self.assertEqual(self.store.settings().term_run_limit, 28)

    def test_lptiyu_limit_follows_member_switch_and_rejects_stale_save(self):
        first = self.store.active_member_id()
        second = self.store.file_captured_credential({
            'token': 'SECOND-TOKEN', 'uid': 17980009, 'student_num': '2025009',
            'school_id': '837', 'card_id': '2025009', 'source': 'capture'})['id']
        self.assertTrue(self.bridge.dispatch('lptiyu_save', {
            'member_id': first, 'term_run_limit': 28})['ok'])
        self.assertTrue(self.bridge.dispatch('lptiyu_member_switch', {'id': second})['ok'])
        self.assertIsNone(self.bridge.snapshot()['lptiyu']['settings']['term_run_limit'])
        self.assertFalse(self.bridge.dispatch('lptiyu_save', {
            'member_id': first, 'term_run_limit': 30})['ok'])
        self.assertFalse(self.bridge.dispatch('lptiyu_save', {'term_run_limit': 30})['ok'])
        self.assertTrue(self.bridge.dispatch('lptiyu_save', {
            'member_id': second, 'term_run_limit': 32, 'run_time': '07:00'})['ok'])
        self.assertEqual(self.bridge.snapshot()['lptiyu']['settings']['term_run_limit'], 32)
        self.assertTrue(self.bridge.dispatch('lptiyu_member_switch', {'id': first})['ok'])
        settings = self.bridge.snapshot()['lptiyu']['settings']
        self.assertEqual(settings['term_run_limit'], 28)
        self.assertEqual(settings['run_time'], '07:00')

    def test_lptiyu_limit_requires_an_active_member(self):
        self.store.remove_member(self.store.active_member_id())
        result = self.bridge.dispatch('lptiyu_save', {'term_run_limit': 28})
        self.assertFalse(result['ok'])
        self.assertIn('成员', result['message'])
        self.assertTrue(self.bridge.dispatch('lptiyu_save', {'run_time': '07:00'})['ok'])
        self.assertIsNone(self.store.settings().term_run_limit)

    def test_saving_a_range_clears_the_legacy_single_pace(self):
        from lptiyu_store import Settings as LptiyuSettings

        self.store.save_settings(LptiyuSettings(enabled=True, pace_target=240))
        result = self.bridge.dispatch('lptiyu_save', {
            'enabled': True, 'run_time': '06:30', 'pace_lo': 245, 'pace_hi': 280})
        self.assertTrue(result['ok'])
        settings = self.store.settings()
        self.assertEqual(settings.pace_range(), (245, 280))
        self.assertEqual(settings.pace_target, 0, '区间一旦存在, 旧单点字段就该让位')

    def test_snapshot_answers_the_effective_pace_range(self):
        state = self.bridge.snapshot()['lptiyu']
        self.assertEqual(state['pace_range'], {'lo': 0, 'hi': 0}, '默认交给模板')
        from lptiyu_store import Settings as LptiyuSettings

        self.store.save_settings(LptiyuSettings(enabled=True, pace_target=240))
        state = self.bridge.snapshot()['lptiyu']
        self.assertEqual(state['pace_range'], {'lo': 240, 'hi': 240},
                         '旧版单点配速在快照里也要读成一个区间')

    def test_lptiyu_save_rejects_inverted_range_with_the_specific_reason(self):
        result = self.bridge.dispatch('lptiyu_save', {
            'enabled': False, 'run_time': '06:30', 'dist_lo': 3.0, 'dist_hi': 2.0,
            'pace_target': 0, 'anchor_max_m': 20, 'max_per_day': 1,
            'time_lo': '06:00', 'time_hi': '23:00'})
        self.assertFalse(result['ok'])
        self.assertIn('距离范围', result['message'])

    def test_lptiyu_actions_start_the_controller(self):
        self.assertTrue(self.bridge.dispatch('lptiyu_sync')['ok'])
        self.assertTrue(self.bridge.dispatch('lptiyu_cancel')['ok'])
        # sync 在后台线程写状态文件, 等它收尾再进入临时目录清理, 否则清理会撞上写入
        self.controller._wait_for_work()

    def test_lptiyu_collect_drains_results_but_does_not_poll_during_dispatch(self):
        with patch.object(self.controller, 'poll') as poll, \
             patch.object(self.controller, 'drain', return_value=[]) as drain:
            with self.bridge._mutation:
                self.bridge._collect_lptiyu()
                poll.assert_not_called()
                drain.assert_called_once_with()
            self.bridge._collect_lptiyu()
            poll.assert_called_once_with()
            self.assertEqual(drain.call_count, 2)

    def test_credential_age_counts_from_the_local_sync_not_the_issue_time(self):
        self.store.save_token_record('LP-SECRET-TOKEN', issued_at='2026-11-11T02:00:00')
        state = self.bridge.snapshot()['lptiyu']
        self.assertIsNone(state['token_age_hours'], '没同步过就不报「多久前同步」')
        self.store.record_sync('已同步研究库的最新凭证')
        state = self.bridge.snapshot()['lptiyu']
        self.assertLess(state['token_age_hours'], 0.1, '同步后相对时间必须归零重计')

    def test_sync_refreshes_the_ledger_even_when_the_token_is_already_current(self):
        from unittest.mock import patch

        with patch.object(self.store, 'sync_from_lab',
                          return_value=([], '本机凭证已是最新')):
            self.controller._sync()
        self.assertTrue(self.store.sync_record().get('at'))
        with patch.object(self.store, 'sync_from_lab',
                          return_value=([], '未找到研究库目录，请先在设置中填写路径')):
            self.controller._sync()
        self.assertEqual(self.store.sync_record().get('message'), '本机凭证已是最新',
                         '失败的同步不该把时间戳往前拨')

    def test_unselected_zone_shows_the_school_default_name(self):
        self.store.save_zone_list([
            {'id': '1873', 'name': '第二运动场跑区', 'is_default': 1, 'points': []},
            {'id': '1874', 'name': '第一运动场跑区', 'is_default': 0, 'points': []}])
        state = self.bridge.snapshot()['lptiyu']
        self.assertEqual(state['zone']['id'], '')
        self.assertEqual(state['zone']['name'], '第二运动场跑区')

    def test_snapshot_carries_the_renewal_ledger_without_the_token(self):
        self.store.record_renewal('ok', '凭证可用',
                                  next_due='2026-11-11T10:00:00')
        state = self.bridge.snapshot()['lptiyu']
        renewal = state['renewal']
        self.assertTrue(renewal['auto'], '自动续期默认开')
        self.assertEqual(renewal['state'], 'ok')
        self.assertEqual(renewal['next_due'], '2026-11-11T10:00:00')
        self.assertEqual(renewal['interval_min'], 180)
        self.assertEqual(renewal['lead_min'], 45)
        self.assertTrue(state['settings']['auto_renew'])
        self.assertNotIn('LP-SECRET-TOKEN', str(renewal))

    def test_lptiyu_renew_starts_the_controller(self):
        result = self.bridge.dispatch('lptiyu_renew')
        self.assertTrue(result['ok'])
        self.assertIn('续期', result['message'])
        self.controller._wait_for_work()

    def test_lptiyu_save_keeps_the_fields_the_form_does_not_show(self):
        from lptiyu_store import Settings as LptiyuSettings

        self.store.save_settings(LptiyuSettings(
            enabled=True, run_time='06:30', zone_id='1873', zone_name='第二运动场',
            max_per_day=2, renew_interval_min=240, lab_dir='D:/lab'))
        result = self.bridge.dispatch('lptiyu_save', {
            'enabled': True, 'run_time': '07:00', 'dist_lo': 2.0, 'dist_hi': 2.4,
            'pace_target': 0, 'anchor_max_m': 20, 'auto_renew': False})
        self.assertTrue(result['ok'])
        settings = self.store.settings()
        self.assertEqual(settings.run_time, '07:00')
        self.assertFalse(settings.auto_renew)
        self.assertEqual(settings.zone_id, '1873', '界面不露出的字段不该被保存重置')
        self.assertEqual(settings.max_per_day, 2)
        self.assertEqual(settings.renew_interval_min, 240)
        self.assertEqual(settings.lab_dir, 'D:/lab')

    def test_lptiyu_save_roundtrips_the_auto_renew_switch(self):
        result = self.bridge.dispatch('lptiyu_save', {
            'enabled': True, 'run_time': '06:30', 'dist_lo': 2.03, 'dist_hi': 2.35,
            'pace_target': 0, 'anchor_max_m': 20, 'max_per_day': 1,
            'time_lo': '06:00', 'time_hi': '23:00', 'auto_renew': False})
        self.assertTrue(result['ok'])
        self.assertFalse(self.store.settings().auto_renew)

    def test_snapshot_lists_zones_and_the_selected_field(self):
        from lptiyu_store import Settings as LptiyuSettings

        self.store.save_zone_list([{'id': '1873', 'name': '第二运动场', 'is_default': 0},
                                   {'id': '1874', 'name': '第一运动场', 'is_default': 1}])
        self.store.save_zone_points('1874', '第一运动场', [
            {'id': '1', 'lat': 29.8237, 'lng': 106.4302},
            {'id': '2', 'lat': 29.8245, 'lng': 106.4315},
            {'id': '3', 'lat': 29.8231, 'lng': 106.4318}])
        self.store.save_settings(LptiyuSettings(
            enabled=True, run_time='06:30', zone_id='1874', zone_name='第一运动场'))
        state = self.bridge.snapshot()['lptiyu']
        self.assertEqual([zone['id'] for zone in state['zones']], ['1874', '1873'],
                         '默认跑区排前面')
        self.assertEqual(state['zone']['id'], '1874')
        self.assertEqual(state['zone']['name'], '第一运动场')
        self.assertIn('贴点', state['zone']['summary']['text'])
        self.assertEqual(state['zone']['tuning']['direction'], 'auto')
        self.assertNotIn('29.82', str(state['zone']['summary']), '几何摘要不该带坐标')

    def test_saving_a_zone_keeps_its_own_tuning(self):
        result = self.bridge.dispatch('lptiyu_save', {
            'enabled': True, 'run_time': '06:30', 'zone_id': '1874',
            'zone_name': '第一运动场', 'zone_direction': 'cw',
            'zone_anchor_m': 12, 'zone_lane_m': 5})
        self.assertTrue(result['ok'])
        self.assertEqual(self.store.settings().zone_id, '1874')
        self.assertEqual(self.store.zone_tuning('1874')['direction'], 'cw')
        self.assertEqual(self.store.zone_tuning('1874')['anchor_m'], 12.0)

    def test_lptiyu_zones_starts_the_controller(self):
        with patch.object(type(self.controller), '_sync_zones',
                          lambda controller: controller._set_latest('zones', '已同步')):
            result = self.bridge.dispatch('lptiyu_zones')
        self.assertTrue(result['ok'])
        self.assertIn('跑区', result['message'])
        self.controller._wait_for_work()

    def test_zone_apply_reaches_the_controller(self):
        with patch.object(type(self.controller), '_apply_zone',
                          lambda ctl: ctl._set_latest('zones', '已切到第一运动场')):
            result = self.bridge.dispatch('lptiyu_zone_apply')
        self.assertTrue(result['ok'])
        self.controller._wait_for_work()
        self.assertEqual(self.controller.latest['state'], 'zones')

    def test_saving_a_zone_keeps_the_other_settings(self):
        self.bridge.dispatch('lptiyu_save', {'enabled': True, 'run_time': '06:30',
                                            'dist_lo': 2.9, 'dist_hi': 3.2,
                                            'zone_id': '1874', 'zone_name': '第一运动场'})
        self.assertEqual(self.store.settings().zone_id, '1874')
        self.bridge.dispatch('lptiyu_save', {'enabled': False})
        self.assertEqual(self.store.settings().zone_id, '1874',
                         '只改开关不能把已选跑区清掉')

    def test_the_snapshot_names_the_selected_zone_from_the_catalog(self):
        self.store.save_zone_points('1874', '第一运动场',
                                    [{'lat': 29.8237, 'lng': 106.4302, 'point_id': '1'},
                                     {'lat': 29.8245, 'lng': 106.4315, 'point_id': '2'},
                                     {'lat': 29.8231, 'lng': 106.4318, 'point_id': '3'}])
        # 设置里的名字是旧的(或者空的), 快照要按跑区目录纠正成当前这块
        self.store.save_settings(_lptiyu_store.Settings(
            zone_id='1874', zone_name='第二运动场'))
        zone = self.bridge.snapshot()['lptiyu']['zone']
        self.assertEqual(zone['id'], '1874')
        self.assertEqual(zone['name'], '第一运动场')

    def test_snapshot_reports_a_missing_capture_component(self):
        with patch.object(type(self.store), 'lab_dir', lambda store: ''):
            state = self.bridge.snapshot()['lptiyu']
        self.assertFalse(state['lab']['ok'])
        self.assertEqual(state['lab']['reason'], 'not_configured')

    def test_saving_a_lab_path_requires_lpctl(self):
        bad = self.bridge.dispatch('lptiyu_save', {
            'enabled': True, 'run_time': '06:30', 'lab_dir': str(Path(self.tmp.name))})
        self.assertFalse(bad['ok'])
        self.assertIn('lpctl.py', bad['message'])

        lab = Path(self.tmp.name) / 'lab'
        lab.mkdir()
        (lab / 'lpctl.py').write_text('# stub\n', encoding='utf-8')
        good = self.bridge.dispatch('lptiyu_save', {
            'enabled': True, 'run_time': '06:30', 'lab_dir': str(lab)})
        self.assertTrue(good['ok'])
        self.assertEqual(self.store.settings().lab_dir, str(lab))
        with patch.object(type(self.store), 'lab_dir', lambda store: str(lab)):
            state = self.bridge.snapshot()['lptiyu']
        self.assertTrue(state['lab']['ok'])
        self.assertEqual(state['lab']['found'], str(lab))

    def test_clearing_the_lab_path_falls_back_to_discovery(self):
        result = self.bridge.dispatch('lptiyu_save', {
            'enabled': True, 'run_time': '06:30', 'lab_dir': ''})
        self.assertTrue(result['ok'])
        self.assertEqual(self.store.settings().lab_dir, '')

    def test_export_samples_writes_a_markdown_file(self):
        self.controller.store.record_sample({'record_id': 'R1', 'zone_id': '1873',
                                             'zone_name': '第二运动场',
                                             'zone_points': [{'lat': 29.825441,
                                                              'lng': 106.428002}]})
        home = Path(self.tmp.name) / 'home'
        with patch('desktop_bridge.os.path.expanduser', return_value=str(home)):
            result = self.bridge.dispatch('lptiyu_export_samples')
        self.assertTrue(result['ok'])
        files = list((home / 'Desktop').glob('youziauth-轨迹样本-*.md'))
        self.assertEqual(len(files), 1)
        text = files[0].read_text(encoding='utf-8')
        self.assertIn('1873 第二运动场', text)
        self.assertIn('29.825441', text)

    def test_snapshot_has_a_capture_block(self):
        state = self.bridge.snapshot()['lptiyu']['capture']
        self.assertTrue(state['available'])
        self.assertIn('cert_installed', state)
        self.assertIn('state', state)

    def test_capture_actions_reach_the_controller(self):
        with patch.object(type(self.controller), '_capture_flow',
                          lambda ctl: ctl._set_latest('synced', '已采集凭证')):
            self.assertTrue(self.bridge.dispatch('lptiyu_capture')['ok'])
        self.controller._wait_for_work()
        self.assertTrue(self.bridge.dispatch('lptiyu_capture_stop')['ok'])
        self.assertEqual(self.controller.latest['state'], 'idle')

    def test_manual_capture_and_member_capture_do_not_require_a_configured_port(self):
        with patch.object(self.controller, 'start', return_value=True) as start:
            for operation in ('capture', 'capture_add'):
                with self.subTest(operation=operation):
                    self.assertTrue(self.bridge.dispatch('lptiyu_' + operation)['ok'])
                    start.assert_called_with(operation)

    def test_capture_stop_reports_proxy_recovery_failure(self):
        with patch.object(self.controller, 'capture_stop', return_value={
            'state': 'error', 'message': '已停止采集，系统代理恢复失败',
        }):
            result = self.bridge.dispatch('lptiyu_capture_stop')
        self.assertFalse(result['ok'])
        self.assertIn('恢复失败', result['message'])

    def test_network_recovery_can_dispatch_while_a_mutation_is_waiting(self):
        self.controller.busy = True
        result = []
        worker = threading.Thread(target=lambda: result.append(
            self.bridge.dispatch('lptiyu_recover_network')), daemon=True)
        with patch.object(self.controller, 'recover_network', create=True,
                          return_value={'state': 'idle', 'message': '已恢复旧版乐跑代理'}) as recover:
            try:
                with self.bridge._mutation:
                    worker.start()
                    worker.join(timeout=1)
                    self.assertFalse(worker.is_alive(), '恢复网络须跳过其他操作的锁')
            finally:
                worker.join(timeout=2)
            recover.assert_called_once_with()
        self.assertEqual(result, [{'ok': True, 'message': '已恢复旧版乐跑代理'}])

    def test_network_recovery_reports_a_controller_failure(self):
        with patch.object(self.controller, 'recover_network', create=True,
                          return_value={'state': 'error', 'message': '没有可安全恢复的原值'}):
            result = self.bridge.dispatch('lptiyu_recover_network')
        self.assertEqual(result, {'ok': False, 'message': '没有可安全恢复的原值'})

    def test_certificate_actions_report_their_detail(self):
        ca = self.controller.capture.ca
        with patch.object(type(ca), 'installed', lambda self: True), \
             patch.object(type(ca), 'install',
                          lambda self: {'ok': True, 'detail': '证书已装入当前用户'}):
            result = self.bridge.dispatch('lptiyu_cert_install')
        self.assertTrue(result['ok'])
        self.assertIn('证书', result['message'])

    def test_preview_bridge_keeps_term_limits_independent(self):
        preview = PreviewBridge()
        self.assertTrue(preview.dispatch('lptiyu_save', {
            'member_id': 'demo-m1', 'term_run_limit': 28})['ok'])
        self.assertTrue(preview.dispatch('lptiyu_member_switch', {'id': 'demo-m2'})['ok'])
        self.assertIsNone(preview.snapshot()['lptiyu']['settings']['term_run_limit'])
        self.assertTrue(preview.dispatch('lptiyu_save', {
            'member_id': 'demo-m2', 'term_run_limit': 32})['ok'])
        self.assertTrue(preview.dispatch('lptiyu_member_switch', {'id': 'demo-m1'})['ok'])
        self.assertEqual(preview.snapshot()['lptiyu']['settings']['term_run_limit'], 28)

    def test_preview_bridge_shows_a_distinct_term_count_for_each_member(self):
        preview = PreviewBridge()
        first = preview.snapshot()['lptiyu']['term_progress']
        self.assertEqual((first['member_id'], first['state'], first['count']),
                         ('demo-m1', 'ready', 24))
        self.assertTrue(preview.dispatch('lptiyu_member_switch', {'id': 'demo-m2'})['ok'])
        self.assertFalse(preview.dispatch('lptiyu_term_count', {'member_id': 'demo-m1'})['ok'])
        self.assertTrue(preview.dispatch('lptiyu_term_count', {'member_id': 'demo-m2'})['ok'])
        second = preview.snapshot()['lptiyu']['term_progress']
        self.assertEqual((second['member_id'], second['state'], second['count']),
                         ('demo-m2', 'ready', 17))

    def test_preview_bridge_has_a_self_consistent_lptiyu_block(self):
        preview = PreviewBridge()
        state = preview.snapshot()['lptiyu']
        self.assertTrue(state['available'])
        self.assertIn('settings', state)
        self.assertTrue(state['renewal']['auto'])
        self.assertTrue(preview.dispatch('lptiyu_run')['ok'])
        self.assertEqual(preview.snapshot()['lptiyu']['state'], 'signed')
        self.assertTrue(preview.dispatch('lptiyu_renew')['ok'])
        self.assertEqual(preview.snapshot()['lptiyu']['renewal']['state'], 'ok')
        self.assertTrue(preview.dispatch('lptiyu_cert_install')['ok'])
        self.assertTrue(preview.snapshot()['lptiyu']['capture']['cert_installed'])
        self.assertTrue(preview.dispatch('lptiyu_capture')['ok'])
        self.assertEqual(preview.snapshot()['lptiyu']['capture']['state'], 'waiting')
        self.assertTrue(preview.dispatch('lptiyu_capture_stop')['ok'])


if __name__ == '__main__':
    unittest.main()
