"""Narrow desktop UI bridge. School/network operations remain in their existing engines."""
from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import math
import os
import sys
import threading
import time
from contextlib import nullcontext
from pathlib import Path

from app_update import UpdateController, read_current_version

import agent_ipc
import campus_auth
import campus_auth_gui as gui
import dorm_points
import proxy_rules
import windows_notifications
from dorm_accounts import MAX_ACCOUNTS, AccountError, DormAccounts
from dorm_checkin import Settings, now
from dorm_location import (PICK_SOURCE, distance_metres, gcj02_to_wgs84, map_pick_sample,
                           probe_location, radius_metres)
# 默认控制器类型由 dorm_accounts 构造；这里保留导入是因为测试会用它断言
# 「演示预览不得创建真实控制器」，并且它仍是本模块对外的控制器符号。
from dorm_panel import DormController  # noqa: F401
from lptiyu_members import MAX_MEMBERS

# 乐跑小程序的 weixin:// 地址统一由 lptiyu_panel 提供（采集时会自动唤起它）。


# The picker draws a real map, so tiles come from a third party. OpenStreetMap stays first because
# it needs no key and its licence is clear, but its tile servers are run by volunteers who block
# app-like traffic - measured here as HTTP 200 plus an "Access blocked" PNG and an `x-blocked`
# response header - and they are frequently unreachable from mainland China. So one keyless
# fallback sits behind it: 高德 answers the same z/x/y grid, and the UI applies the GCJ02 offset
# itself, so a campus still lands in the right place. With both gone the picker falls back to the
# offline grid, and everything except the tiles (grid, radius, markers, distance) keeps working.
TILE_PROVIDERS = (
    {'id': 'osm', 'name': 'OpenStreetMap', 'crs': 'wgs84', 'max_zoom': 19,
     'url': 'https://tile.openstreetmap.org/{z}/{x}/{y}.png',
     'attribution': '© OpenStreetMap contributors'},
    {'id': 'amap', 'name': '高德地图', 'crs': 'gcj02', 'max_zoom': 18,
     'url': 'https://webrd01.is.autonavi.com/appmaptile'
            '?lang=zh_cn&size=1&scale=1&style=8&x={x}&y={y}&z={z}',
     'attribution': '© 高德地图'},
)
# The preferred provider stays readable under the names the bridge used before it had a fallback.
TILE_URL = TILE_PROVIDERS[0]['url']
TILE_ATTRIBUTION = TILE_PROVIDERS[0]['attribution']
TILE_MAX_ZOOM = TILE_PROVIDERS[0]['max_zoom']
SIMULATION_SAMPLE = 'location-sample.json'
# Reading the proxy's config means parsing the generated config too, so it is
# cached. The UI polls the snapshot often and the answer changes only when the
# user edits their proxy.
PROXY_REPORT_TTL_SECONDS = 60
# 界面读的是 SYSTEM 代理落盘的 runtime.json，不是实时通话。代理一旦卡死，最后一条快照
# 会永远停在原处 —— 若原样映射成「连接正常」，用户就会对着一台其实需要网页认证的机器
# 反复点「立即检测」（2026-10-24 的现场）。所以超过「3 个检测间隔」且不少于 180 秒
# 没有更新就按「后台检测已停止响应」报告，而不是继续相信旧状态。
AGENT_STALE_MIN_SECONDS = 180
AGENT_STALE_INTERVALS = 3
AGENT_STALE_MESSAGE = '后台检测已停止响应'
# agent_ipc 现在保证命令在预算内失败并抛 TimeoutError；这两个入口把它翻译成用户
# 看得懂的短句，而不是笼统的「操作未完成」，更不能让 JS 的 pending 永远等下去。
AGENT_COMMAND_TIMEOUT_MESSAGE = '后台认证服务没有响应；请稍后重试，或重启电脑后再试。'


def tile_providers():
    """A fresh copy per call: the UI must never be able to mutate the module's own table."""
    return [dict(provider) for provider in TILE_PROVIDERS]


def agent_snapshot_updated_at(snapshot):
    """快照里代理最近一次检测的时间；缺失、不是 ISO 8601 或没有时区时返回 None。

    没有时区的本地时间无法与「现在」比较，按读不出来处理 —— 宁可说「检测已停止响应」，
    也不能凭一个不知道在哪个时区的时间证明代理还活着。
    """
    try:
        parsed = dt.datetime.fromisoformat(getattr(snapshot, 'updated_at', ''))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def agent_snapshot_is_stale(snapshot, check_interval_seconds, now=None):
    """代理是不是已经停止更新状态。时间读不出来也算停止：没法证明它还活着。"""
    updated_at = agent_snapshot_updated_at(snapshot)
    if updated_at is None:
        return True
    limit = max(AGENT_STALE_MIN_SECONDS, AGENT_STALE_INTERVALS * int(check_interval_seconds))
    current = now or dt.datetime.now().astimezone()
    return (current - updated_at).total_seconds() > limit


def stale_agent_message(updated_at):
    """过期提示：知道最近检测时间就把 HH:MM 带上，不知道就省掉，而不是编一个时间。"""
    if updated_at is None:
        return AGENT_STALE_MESSAGE
    return f'{AGENT_STALE_MESSAGE}（最后同步于 {updated_at.strftime("%H:%M")}）'


def network_settings(payload, previous):
    username = str(payload.get('username', '')).strip()
    if not username or username == 'YOUR_STUDENT_ID':
        raise ValueError('请填写你的校园网账号')
    interval = int(payload.get('interval', 60))
    if not 5 <= interval <= 3600:
        raise ValueError('检测间隔应为 5–3600 秒')
    if type(payload.get('startup', False)) is not bool:
        raise ValueError('开机自启动设置无效')
    return gui.GuiSettings(username, str(payload.get('password', '')), interval, previous.log_file)


def dorm_settings(payload):
    return Settings(payload.get('enabled', False), str(payload.get('start', '')),
                    str(payload.get('end', '')), int(payload.get('interval', 300)),
                    payload.get('location_source', 'windows')).validate()


def lptiyu_settings(payload, previous=None):
    """把界面提交的字段收成 Settings；**没提到的字段沿用上一份**。

    表单可以只提交部分字段，例如快速切换跑区。配置文件里的每日次数、有效时段
    和续期节奏也沿用已有设置。
    """
    from lptiyu_store import Settings as LptiyuSettings  # noqa: PLC0415

    base = previous if isinstance(previous, LptiyuSettings) else LptiyuSettings()

    def _float(key, default):
        try:
            return float(payload.get(key, getattr(base, key)))
        except (AttributeError, TypeError, ValueError):
            return default

    def _int(key, default):
        try:
            return int(payload.get(key, getattr(base, key)))
        except (AttributeError, TypeError, ValueError):
            return default

    def _text(key, fallback=''):
        value = payload.get(key, getattr(base, key, fallback))
        text = '' if value is None else str(value).strip()
        return text or fallback

    def _flag(key):
        return bool(payload.get(key, getattr(base, key, False)))

    # 表单一旦带上区间, 旧版单点配速就让位: 免得两个字段互相打架。
    has_range = 'pace_lo' in payload or 'pace_hi' in payload
    return LptiyuSettings(
        enabled=_flag('enabled'),
        run_time=_text('run_time', '06:30'),
        zone_id=_text('zone_id'),
        zone_name=_text('zone_name'),
        dist_lo=_float('dist_lo', 2.03),
        dist_hi=_float('dist_hi', 2.35),
        pace_lo=_int('pace_lo', 0),
        pace_hi=_int('pace_hi', 0),
        pace_target=0 if has_range else _int('pace_target', base.pace_target or 0),
        anchor_max_m=_float('anchor_max_m', 20.0),
        max_per_day=_int('max_per_day', 1),
        time_lo=_text('time_lo', '06:00'),
        time_hi=_text('time_hi', '23:00'),
        api_proxy=_text('api_proxy'),
        lab_dir=_text('lab_dir'),
        auto_renew=_flag('auto_renew'),
        renew_lead_min=_int('renew_lead_min', 45),
        renew_interval_min=_int('renew_interval_min', 180),
        run_all_members=_flag('run_all_members'),
        term_run_limit=payload.get('term_run_limit', base.term_run_limit),
    ).validate()


def _active_lptiyu_member(members):
    return next((item for item in members['items'] if item['id'] == members['active']), {})


def _lptiyu_term_progress(member_id='', limit=None, **fields):
    return {'member_id': member_id, 'limit': limit, 'state': 'idle', 'count': None,
            'message': '', 'checked_at': '', **fields}


def _lptiyu_done_message(signed):
    """「今日跑步已完成」这行字的唯一出处: 距离与配速都跟 signed.json 走。

    卡片正文和下面「最近成绩」必须读同一次跑步 —— 距离分两处各算一遍, 迟早
    对不上(轮跑后 latest 还挂着上一个人的结果时就会)。
    """
    if signed.get('quota'):
        return '今日额度已完成，无需再跑'
    distance = str(signed.get('distance') or '')
    pace = str(signed.get('pace') or '')
    text = '今日跑步已完成' + (f' · {distance}' if distance else '')
    return text + (f' · 配速 {pace}/km' if distance and pace else '')


def _check_lptiyu_limit_member(payload, active_id):
    if 'term_run_limit' not in payload:
        return
    if not active_id:
        raise ValueError('请先添加成员，再设置学期跑步上限。')
    if payload.get('member_id') != active_id:
        raise ValueError('请确认当前乐跑成员后重新保存学期上限。')


def sample_point(sample):
    """Map-ready view of a stored simulation sample; None when it cannot be read."""
    if not isinstance(sample, dict):
        return None
    try:
        latitude, longitude = float(sample['latitude']), float(sample['longitude'])
        accuracy = float(sample.get('accuracy', 0.0))
    except (KeyError, TypeError, ValueError):
        return None
    if not (math.isfinite(latitude) and math.isfinite(longitude)):
        return None
    source = str(sample.get('source') or '')
    return {'latitude': latitude, 'longitude': longitude, 'accuracy': accuracy,
            'source': source, 'picked': source == PICK_SOURCE}


def reference_point(task):
    """The school's own check-in point, converted from its GCJ02 frame into WGS84 for the map."""
    if task is None or not getattr(task, 'latitude', '') or not getattr(task, 'longitude', ''):
        return None
    try:
        latitude, longitude = gcj02_to_wgs84(float(task.latitude), float(task.longitude))
    except (TypeError, ValueError):
        return None
    return {'latitude': latitude, 'longitude': longitude, 'address': task.address,
            'radius_m': radius_metres(task.radius)}


def range_check(point, reference):
    """Distance to the school's point and whether it is inside the radius.

    Both sides are WGS84 here; the GCJ02 offset is very nearly constant across a campus, so the
    distance is within a metre of the frame the school measures in - and the school's own verify
    call remains the authority.
    """
    if not point or not reference:
        return None, None
    distance = distance_metres(point['latitude'], point['longitude'],
                               reference['latitude'], reference['longitude'])
    limit = reference.get('radius_m')
    return distance, (None if not limit else distance <= limit)


def saved_point_message(point, reference):
    return '模拟定位点已保存：' + _where_message(point, reference)


def _where_message(point, reference):
    """Distance wording shared by every action that makes a point active."""
    if reference is None:
        return '先查询今日任务，即可核对与学校基准点的距离。本次未提交打卡。'
    distance, in_range = range_check(point, reference)
    where = f'距学校基准点约 {round(distance)} 米'
    if in_range is False:
        return f'{where}，超出 {reference["radius_m"]:g} 米打卡范围，学校可能拒绝。本次未提交打卡。'
    return f'{where}，在打卡范围内。本次未提交打卡。'


def _point_sample(point):
    """A named point replayed as a sample: identical shape and source label to a fresh pick."""
    return {'latitude': float(point['latitude']), 'longitude': float(point['longitude']),
            'accuracy': float(point.get('accuracy', 100.0)), 'timestamp': time.time(),
            'source': point.get('source') or PICK_SOURCE}


def _same_position(sample, point):
    """Same spot within ~0.1 m, which is all the reconciliation needs to compare files."""
    if not sample or not point:
        return False
    return (abs(sample['latitude'] - float(point['latitude'])) < 1e-6
            and abs(sample['longitude'] - float(point['longitude'])) < 1e-6)


def _read_json(store, name):
    """Read one store file as a location sample; anything unreadable is treated as absent."""
    try:
        value = store._read(name, None)
    except (OSError, ValueError):
        return None
    return sample_point(value)


class LocationProbe:
    def _init_location(self):
        self._ui_dispatch = None
        self._location_gate = threading.Lock()
        self._location_worker = None
        self._reset_location('windows')

    def _reset_location(self, source):
        message = ('使用本机已保存的模拟定位样本，并非当前位置；检测不会提交打卡。'
                   if source == 'simulation' else '点击下方按钮请求系统授权并检测实时定位，不会提交打卡。')
        self._location_state = {'state':'idle', 'message':message, 'source':source,
                                'accuracy':None, 'checked':''}

    def _location_snapshot(self, source):
        if self._location_state.get('source') != source:
            self._reset_location(source)
        return dict(self._location_state, busy=self._location_gate.locked())

    def _start_location_probe(self, *, source='windows', sample_path=None, label=''):
        if source == 'windows' and self._ui_dispatch is None:
            raise RuntimeError('请在桌面主窗口中使用定位授权功能。')
        if not self._location_gate.acquire(blocking=False):
            raise RuntimeError('正在等待授权或定位结果，请稍候。')
        message = (f'正在读取选点「{label}」的位置，不会读取实时位置或提交打卡。'
                   if source == 'simulation' and label else
                   '正在读取本机模拟定位样本，不会读取实时位置或提交打卡。' if source == 'simulation' else
                   '请在系统提示中选择允许，随后等待实时定位（约 30 秒内）。')
        self._location_state = {'state':'checking','message':message, 'source':source,
                                'accuracy':None,'checked':''}
        def work():
            try:
                self._location_state = dict(probe_location(ui_dispatch=self._ui_dispatch, source=source,
                                                           sample_path=sample_path, label=label),
                                            source=source)
            except Exception:
                self._location_state = {'state':'error','message':'定位检测未完成，请检查所选来源后重试。',
                                        'source':source,'accuracy':None,'checked':''}
            finally:
                self._location_gate.release()
        self._location_worker = threading.Thread(target=work,daemon=True,name='youziauth-location-probe')
        self._location_worker.start()
        return '正在检测所选定位来源；本次不会提交打卡。'


def recover_leftover_capture_proxy():
    """按明确请求恢复旧版留下的系统代理备份。"""
    try:
        import proxy_guard

        root = (Path(os.environ.get('LOCALAPPDATA', str(Path.home() / 'AppData' / 'Local')))
                / 'youziauth' / 'lptiyu' / 'capture')
        return proxy_guard.recover_stale_backup(root / proxy_guard.BACKUP_NAME)
    except Exception:                  # noqa: BLE001 —— 恢复失败由调用方处理
        return False


class DesktopBridge(LocationProbe):
    def __init__(self, config_path=None, dorm=None, startup_mode=False, accounts=None,
                 lptiyu=None):
        self._init_location()
        self._config = gui.ensure_user_config(config_path or gui.DEFAULT_CONFIG_PATH)
        # 多账号：正式运行时由账号层提供「当前活动账号」的控制器（同一时刻只有一个活着，
        # 只有它在自动打卡）。注入 dorm（测试与旧调用点）时不叠账号层，直接用注入的控制器。
        self._dorm_override = dorm
        self._accounts = accounts
        if self._accounts is None and self._dorm_override is None:
            self._accounts = DormAccounts()
        # 乐跑：测试注入控制器；正式路径首次访问时才构造（加密库缺失时安静降级）。
        self._lptiyu_override = lptiyu
        self._lptiyu_instance = None
        self._lptiyu_init_lock = threading.Lock()
        self._lptiyu_notice = None
        self._lock = threading.RLock()
        self._mutation = threading.Lock()
        self._network_gate = threading.Lock()
        self._stop = threading.Event()
        self._network_wake = threading.Event()
        self._closed = threading.Event()
        self._worker = None
        self._monitoring = False
        self._startup_mode = startup_mode
        self._notice = None
        self._notification_tracker = windows_notifications.NotificationTracker()
        self._proxy_cache = None
        self._window_action = lambda action: None
        self._updates = UpdateController(read_current_version(gui.resource_path('VERSION')),
                                         self._config.parent / 'updates',
                                         Path(sys.executable) if getattr(sys, 'frozen', False) else None,
                                         # 界面不再自己检查和安装：那正是每次更新都要
                                         # 点一下确认 + 弹一次 UAC 的原因。状态来自
                                         # 常驻的提权代理。
                                         manual=False)
        self._reset_agent_status(gui.is_startup_enabled())

    def _reset_agent_status(self, enabled):
        """An enabled startup task is not yet evidence of a responsive service."""
        with self._lock:
            self._agent = enabled
            self._last_agent = None
            self._checked = ''
            if enabled:
                self._agent_health = 'waiting'
                self._state, self._message = 'checking', '等待系统认证代理…'
                self._updates.disconnect('等待后台服务同步更新状态。')
            else:
                self._agent_health = 'disabled'
                self._state, self._message = 'stopped', '等待检测校园网连接'
                self._updates.disconnect('在「校园网」页开启开机自启动后，后台服务会自动检查更新。')

    def _start_updates(self):
        """Nothing to start: the privileged agent owns the update lifecycle.

        Kept as the single place the bootstrap calls so the change is visible, and so a
        future "check now"请求 can be routed through the agent channel here.
        """
        return None

    @property
    def _dorm(self):
        """当前活动账号的控制器。

        账号档案不可用时这里会抛 AccountError —— 调用方分别处置：轮询与退出安静跳过
        （错误由快照呈现），界面操作用户会看到具体原因。绝不退回某个隐式默认账号。
        """
        if self._accounts is not None:
            return self._accounts.controller
        return self._dorm_override

    def _dorm_busy(self) -> bool:
        """是否有账号正在打卡（多账号下「忙」不再只等于当前账号忙）。"""
        if self._accounts is not None:
            return self._accounts.any_busy()
        return bool(self._dorm.busy)

    @property
    def _lptiyu(self):
        """乐跑控制器。加密依赖缺失时安静降级为 None —— 由快照呈现，不拖垮整页。"""
        if self._lptiyu_override is not None:
            return self._lptiyu_override
        with self._lptiyu_init_lock:
            if self._lptiyu_instance is None:
                try:
                    from lptiyu_panel import LptiyuController  # noqa: PLC0415

                    self._lptiyu_instance = LptiyuController()
                except Exception:  # noqa: BLE001 —— 缺依赖/坏安装都不该让界面挂掉
                    return None
        return self._lptiyu_instance

    def _lptiyu_snapshot(self):
        """乐跑区块：独立降级，绝不拖垮整个快照；**绝不包含 token 本身**。"""
        empty = {'state': 'idle', 'message': '尚未开始今天的跑步', 'busy': False,
                 'available': False, 'settings': None, 'schedule': '',
                  'term_progress': _lptiyu_term_progress(),
                 'identity': {}, 'has_token': False, 'token_age_hours': None, 'token_synced_at': '',
                 'zone': {'id': '', 'name': ''}, 'today_done': 0, 'today_max': 1,
                 'last': None, 'progress': None,
                 'pace_range': {'lo': 0, 'hi': 0},
                 'capture': {'state': 'idle', 'message': '', 'remaining_s': 0,
                             'cert_installed': False, 'fingerprint': '',
                              'available': False},
                 'renewal': {'auto': False, 'state': '', 'message': '',
                             'next_due': '', 'last_success': '',
                             'failures': 0, 'interval_min': 0, 'lead_min': 0}}
        controller = self._lptiyu
        if controller is None:
            empty['message'] = '乐跑功能在本机暂不可用'
            return empty
        try:
            store = controller.store
            settings = store.settings()
            identity = store.identity()
            daily = store.daily()
            latest = controller.latest or {}
            status = store.status()
            members = self._lptiyu_members_snapshot(store)
            busy = bool(controller.busy)
            # latest 只描述「最后一次操作的那个成员」: 轮跑或手动换号之后, 它可能
            # 属于另一个账号。今日卡片只讲活动成员自己的事 —— 否则正文写着别人的
            # 公里数, 下面「最近成绩」却是自己的, 两张卡片各说了一次跑步。
            active_member = str(members.get('active') or '')
            latest_member = str(latest.get('member_id') or '')
            foreign_latest = bool(latest_member and active_member
                                  and latest_member != active_member)
            if foreign_latest:
                latest = {}
            state = latest.get('state') or 'idle'
            message = latest.get('message') or ''
            # 跑步进行中的一拍进度(step/total/labels): 原样透传, 界面画分段进度条。
            # 收尾状态没有 progress, 老快照也没有 —— 界面按缺席处理。
            progress = latest.get('progress')
            if not isinstance(progress, dict):
                progress = None
            status_state = status.get('state')
            if status_state in ('signed', 'quota') and not store.is_signed_today():
                # 昨天落盘的结果不能冒充今天: 「今日」两个字只能由今天的记录支撑。
                status_state = None
            term_states = ('term_quota', 'term_count_unavailable')
            if not busy and (state in term_states or status_state in term_states):
                # 轮跑收尾后的 latest 可能属于其他成员，学期结果跟当前成员走。
                if status_state in term_states:
                    limit = settings.term_run_limit
                    if limit is None or status.get('term_run_limit', limit) != limit:
                        status_state = None
                state = status_state or 'idle'
                message = (status.get('message') if status_state else '') or empty['message']
                progress = None
            elif state == 'idle' and status_state:
                state = status_state
                message = status.get('message') or message
            signed = store.signed_record()
            signed_today = store.is_signed_today()
            if not (busy and progress is not None):
                if signed_today and (state in ('idle', 'running', 'signed')
                                     or foreign_latest):
                    # 「今日跑步已完成」的距离/配速只由今天的 signed.json 说话:
                    # 正文与「最近成绩」读同一次跑步, 两处不可能各算各的。
                    state = 'signed'
                    message = _lptiyu_done_message(signed)
                elif state in ('signed', 'quota') and not signed_today:
                    # 跨零点还挂着昨天的结果: 今天还没跑, 不能替昨天说「今日已完成」。
                    state = 'idle'
                    message = empty['message']
            synced = store.sync_record().get('at') or ''
            age = None
            if store.has_token() and synced:
                try:
                    synced_at = dt.datetime.fromisoformat(synced)
                    age = round((dt.datetime.now() - synced_at).total_seconds() / 3600.0, 1)
                except ValueError:
                    age = None
            last = None
            if signed.get('date'):
                last = {'date': signed.get('date'), 'distance': signed.get('distance', ''),
                        'pace': signed.get('pace', ''), 'zone': signed.get('zone', '')}
            renewal = store.renewal()
            try:
                failures = int(renewal.get('failures') or 0)
            except (TypeError, ValueError):
                failures = 0
            lab = store.lab_status()
            zones = []
            for zone_id, entry in (store.zones() or {}).items():
                if not isinstance(entry, dict):
                    continue
                zones.append({'id': str(zone_id),
                              'name': str(entry.get('name') or ''),
                              'default': bool(entry.get('is_default')),
                              'points': len(entry.get('points') or [])})
            zones.sort(key=lambda zone: (not zone['default'], zone['name'] or zone['id']))
            selected = str(settings.zone_id or '')
            default_name = next((z['name'] for z in zones if z['default']), '')
            settings_data = dataclasses.asdict(settings)
            settings_data['term_run_limit'] = _active_lptiyu_member(members).get('term_run_limit')
            member_id = members['active']
            return {
                'state': state, 'message': message, 'busy': busy,
                'available': True, 'progress': progress,
                'settings': settings_data,
                'term_progress': _lptiyu_term_progress(
                    member_id, settings_data['term_run_limit'], **controller.term_progress(member_id)),
                'schedule': controller.schedule_text(),
                'identity': {'name': identity.get('name', ''),
                             'student_num': identity.get('student_num', '')},
                'has_token': store.has_token(),
                'token_age_hours': age,
                'token_synced_at': synced,
                'members': members,
                'today_done': int(daily.get('run', 0)),
                'today_max': settings.max_per_day,
                'last': last,
                # 配速区间是后端算好的(含旧版单点配速的迁移), 界面不再自己拼。
                'pace_range': dict(zip(('lo', 'hi'), settings.pace_range())),
                # 研究库只供同步已有凭证与模板。
                'lab': lab,
                'capture': controller.capture_status(),
                # 跑区: 目录给下拉框, 选中跑区的几何摘要给「特调」这行字。
                'zones': zones,
                'zone': {'id': selected,
                         # 名称以跑区目录为准: 设置里存的名字可能来自更早的跑区,
                         # 只有 id 对得上才敢用它, 否则界面会显示一块对不上的场地。
                         'name': next((z['name'] for z in zones
                                       if z['id'] == selected and z['name']), '')
                                 or (str(settings.zone_name or '') if selected
                                     else default_name),
                         'tuning': store.zone_tuning(selected) if selected else
                                   {'direction': 'auto', 'lane_m': 0.0,
                                    'anchor_m': 0.0, 'start_deg': 0.0},
                         'summary': store.zone_summary(selected) if selected else None},
                # 续期台账: 只回答「何时试过/下次何时/结果」, 依旧不含凭证。
                'renewal': {'auto': bool(settings.auto_renew),
                            'state': str(renewal.get('state') or ''),
                            'message': str(renewal.get('message') or ''),
                            'next_due': str(renewal.get('next_due') or ''),
                            # 「上次真的问过服务器」与「上次确认成功」分开给: 失败
                            # 时界面要能指出「几点试过、为什么没成」。
                            'last_attempt': str(renewal.get('last_attempt') or ''),
                            'last_success': str(renewal.get('last_success') or ''),
                            'failures': failures,
                            'interval_min': int(settings.renew_interval_min),
                            'lead_min': int(settings.renew_lead_min)},
            }
        except Exception:  # noqa: BLE001 —— 乐跑区块读不动时只降级这一块
            empty['message'] = '乐跑设置暂时无法读取'
            return empty

    @staticmethod
    def _lptiyu_members_snapshot(store):
        """乐跑成员清单: 归 Store.members_status 管, 读不动就降级成错误行。"""
        try:
            return store.members_status()
        except Exception as exc:  # noqa: BLE001 —— 成员层坏了不拖垮乐跑区块
            return {'error': str(exc) or '成员清单不可用', 'max': 0, 'active': '',
                    'items': []}

    def _lptiyu_member_action(self, action, payload):
        """乐跑成员管理: 切换 / 重命名 / 删除(= 退出账号)。

        第一阶段只有一个控制器在跑, 而它操作的是「活动成员」的数据 ——
        所以这三个动作都必须等当前操作结束; 删除沿用 dorm 的第二道确认闸,
        并且删活动成员后由登记表把活动指针落到第一个剩余成员(可能为空)。
        """
        controller = self._lptiyu
        if controller is None:
            raise RuntimeError('乐跑功能在本机暂不可用')
        if controller.busy:
            raise RuntimeError('请等待当前跑步操作完成后再管理成员。')
        store = controller.store
        member_id = str(payload.get('id') or '')
        if action == 'lptiyu_member_switch':
            member = store.switch_member(member_id)
            self._notice = None          # 通知去重键跟人走, 与 dorm 换号同理
            return f'已切换到「{member.name}」'
        if action == 'lptiyu_member_rename':
            member = store.rename_member(member_id, payload.get('name'))
            return f'已改名为「{member.name}」'
        if payload.get('confirmed') is not True:
            raise RuntimeError('请先确认删除该成员及其在本机的全部凭证数据。')
        member, leftover = store.remove_member(member_id)
        message = f'已删除「{member.name}」及其全部本机数据'
        if leftover:
            message += f'（部分文件被占用没删净：members/{member.id}，重启后可再试）'
        self._notice = None
        return message

    def _lptiyu_log(self):
        """乐跑的历史记录文本；读不动时给空串，由前端按「暂无记录」呈现。"""
        controller = self._lptiyu
        if controller is None:
            return ''
        try:
            return controller.store.history()
        except Exception:  # noqa: BLE001
            return ''

    def _accounts_snapshot(self):
        """账号列表：只给界面「谁、叫什么、当前用哪个、今天什么状态」，不含任何路径。"""
        empty = {'error': '', 'max': 0, 'active': '', 'items': [], 'busy': False}
        if self._accounts is None:
            return empty
        block = self._accounts.snapshot()
        for item in block['items']:
            try:
                status = self._idm_credential_status(self._accounts.idm_store(item['id']))
            except AccountError:
                status = {'has_idm_credentials': False, 'idm_username': ''}
            item.update(status)
        return block

    def _idm_status_for_active(self, accounts):
        """同一份快照复用当前账号那一行，避免重复解密。多账号出错时不能读全局凭据。"""
        if self._accounts is None:
            return self._idm_credential_status()
        active = next((row for row in accounts['items'] if row['id'] == accounts['active']), {})
        return {'has_idm_credentials': active.get('has_idm_credentials', False),
                'idm_username': active.get('idm_username', '')}

    def _dorm_has_session(self):
        """学校登录态：本机是否保存着学校会话。

        只用 store.has_session()（看密文文件在不在），**绝不调用 store.token() 去解密** ——
        快照是只读的，会话令牌属于「绝不进快照」的那一类秘密，这条边界有测试守着
        （test_snapshot_excludes_secrets）。宁可老实说「未登录」（代价是多点一次登录），
        也不能为了把状态说准而把令牌读进内存。

        只回答「有没有」，不校验会话是否仍然有效 —— 有效性由一次真实查询确认。
        这个方向的误报是安全的：把「需要重新登录」说成「已登录」才会让人对着一个
        点了没反应的按钮发呆。任何异常都降级为「没有」，不让整页快照失败。
        """
        try:
            return bool(self._dorm.store.has_session())
        except Exception:  # noqa: BLE001
            return False

    def _idm_credential_status(self, store=None):
        """统一认证凭据状态：仅返回「是否已保存」与学号，绝不回传密码。

        任何异常都降级为「未保存」——凭据读取失败不应让整个界面快照出错。
        store 为空时读全局默认目录（注入控制器的旧调用点）；
        多账号下由调用方传入该账号自己的存储，避免把别人的学号显示给当前账号。
        """
        try:
            if store is None:
                from idm_credentials import IdmCredentialStore  # noqa: PLC0415

                store = IdmCredentialStore()
            if not store.exists():
                return {'has_idm_credentials': False, 'idm_username': ''}
            creds = store.load()
            return {'has_idm_credentials': True,
                    'idm_username': (creds.username if creds else '')}
        except Exception:  # noqa: BLE001
            return {'has_idm_credentials': False, 'idm_username': ''}

    def _active_idm_store(self, account_id=None):
        """当前（或指定）账号的统一认证凭据存储；账号层缺席时退回全局目录。"""
        if self._accounts is not None:
            return self._accounts.idm_store(account_id)
        from idm_credentials import IdmCredentialStore  # noqa: PLC0415

        return IdmCredentialStore()

    def _proxy_report(self, force=False):
        """Cached: does the local proxy route the Windows probe hosts DIRECT?

        On a machine whose traffic goes through a proxy, those two hostnames
        decide both Windows' captive-portal verdict and whether this app can tell
        a healthy uplink from a broken one. When the rules are absent we can offer
        to add them -- but only ever with the user's agreement, and only from the
        UI process, because the config lives in the user's own AppData.
        """
        now = time.monotonic()
        with self._lock:
            cached = self._proxy_cache
            if not force and cached is not None and now - cached[0] < PROXY_REPORT_TTL_SECONDS:
                return cached[1]
        try:
            report = proxy_rules.inspect()
        except Exception:  # noqa: BLE001 - a broken proxy config must not break the panel.
            report = proxy_rules.ProxyRuleReport(blocked_by='代理配置无法读取')
        with self._lock:
            self._proxy_cache = (now, report)
        return report

    def _proxy_snapshot(self):
        report = self._proxy_report()
        return {
            'found': report.found,
            'client': report.client,
            'file': str(report.rules_file) if report.rules_file else '',
            'missing': list(report.missing_hosts),
            'pending': list(report.pending_hosts),
            'ok': report.ok,
            'blocked_by': report.blocked_by,
            'message': proxy_rules.describe(report),
            # Only worth offering when there is something we can actually write.
            'can_apply': report.needs_rule,
            'needs_reload': report.needs_reload,
            'rules': list(report.existing_rules),
        }

    def _read_logs(self, log_type, log_file):
        """The desktop requests one visible tab, or None outside the records page."""
        logs = {}
        if log_type in ('network', 'all'):
            logs['network'] = gui.tail_log(gui.resolve_log_path(self._config, log_file))
        if log_type in ('dorm', 'all'):
            try:
                logs['dorm'] = self._dorm.store.history()
            except Exception:  # A missing account must not break the rest of the snapshot.
                logs['dorm'] = ''
        if log_type in ('lptiyu', 'all'):
            logs['lptiyu'] = self._lptiyu_log()
        return logs

    def snapshot(self, log_type='all'):
        """Read only. Never expose passwords, tokens, coordinates or raw school payloads."""
        with self._lock:
            settings = gui.load_gui_settings(self._config)
            # 边界隔离：某个设置文件读不动时，只降级「寝室打卡」区块，
            # **绝不让整个快照失败**。否则前端 refresh() 的 catch 会显示
            # 「界面暂时无法连接后台」，把「一个设置文件坏了」误报成「后台连不上」，
            # 让人完全找不到方向（实测踩过：一个 BOM 就让整个面板断连）。
            # 注意这不改变 fail-closed 语义：Engine 仍会因读不动配置而拒绝执行。
            settings_error = ''
            bus = False
            result = None
            try:
                controller = self._dorm
                ds = controller.store.settings()
                location_source = ds.location_source
                dorm_settings = dataclasses.asdict(ds)
                schedule = controller.schedule_text()
                bus = bool(controller.busy)
                result = controller.latest
            except AccountError as exc:
                # 账号档案出了问题：说的是「哪个文件怎么了」，不是含糊的「设置读不动」。
                fallback = Settings()
                location_source = fallback.location_source
                dorm_settings = dataclasses.asdict(fallback)
                schedule = settings_error = str(exc)
            except Exception:  # noqa: BLE001
                fallback = Settings()
                location_source = fallback.location_source
                dorm_settings = dataclasses.asdict(fallback)
                schedule = '打卡设置无法读取，请打开寝室打卡设置重新保存'
                settings_error = schedule
            task = result.task if result is not None else None
            accounts = self._accounts_snapshot()
            accounts_error = self._accounts.error if self._accounts is not None else ''
            return {
                'preview': False,
                'update': self._updates.snapshot(),
                'location': self._location_snapshot(location_source),
                'accounts': accounts,
                'network': {
                    'username': '' if settings.username == 'YOUR_STUDENT_ID' else settings.username,
                    'interval': settings.check_interval_seconds, 'startup': self._agent,
                    'agent_health': self._agent_health,
                    'monitoring': self._monitoring or self._agent,
                    'busy': self._network_gate.locked(), 'state': self._state,
                    'message': self._message, 'checked': self._checked,
                    'has_password': (self._config.parent / 'credential.dat').exists(),
                },
                'dorm': {
                    'state': result.state if result is not None else 'error',
                    'message': accounts_error or settings_error
                               or (result.message if result is not None else '打卡状态无法读取'),
                    'busy': bus, 'settings': dorm_settings,
                    'schedule': schedule,
                    'task': ({k: getattr(task, k) for k in
                              ('title', 'date', 'start', 'end', 'address', 'signed')} if task else None),
                    # 学校登录态：只暴露「本机有没有会话」，绝不回传会话内容本身。
                    'has_session': self._dorm_has_session(),
                    # 只暴露「是否已保存」与学号，绝不回传密码；多账号下读的是当前账号那一份。
                    **self._idm_status_for_active(accounts),
                },
                'lptiyu': self._lptiyu_snapshot(),
                'logs': self._read_logs(log_type, settings.log_file),
                'proxy': self._proxy_snapshot(),
            }

    def dispatch(self, action, payload=None):
        if not isinstance(payload, (dict, type(None))):
            return {'ok': False, 'message': '设置格式无效'}
        if self._closed.is_set():
            return {'ok': False, 'message': '程序正在退出'}
        # 取消和网络恢复都需要能在其他操作（例如 UAC）占用锁时执行。
        interrupt = action in ('dorm_cancel', 'lptiyu_cancel', 'lptiyu_recover_network')
        guard = nullcontext() if interrupt else self._mutation
        with guard:
            try:
                message = self._dispatch(action, payload or {})
                return {'ok': True, 'message': message or '操作已完成'}
            except (ValueError, TypeError):
                return {'ok': False, 'message': '请检查填写内容：账号不能为空，时间须为 HH:MM，间隔须在允许范围内。'}
            except RuntimeError as exc:
                return {'ok': False, 'message': str(exc)}
            except Exception:
                # Do not send raw OS/network exceptions across the JS bridge.
                return {'ok': False, 'message': '操作未完成，请检查本机权限、配置和网络后重试。'}

    def _account_action(self, action, payload):
        """账号管理：新建 / 切换 / 重命名 / 删除。

        第二阶段每个账号都有自己的控制器在后台跑，所以「切换」只是换界面在看哪个账号：
        不再需要等打卡结束，也不再交接控制器 —— 正在进行的打卡留在后台跑完（或由
        「取消当前操作」取消）。只有「删除正在打卡的那个账号」会被账号层拒绝。
        界面上「删除」与后端一样要显式确认，前端弹窗只是第一道，这里是第二道。
        """
        if self._accounts is None:
            raise RuntimeError('当前运行方式不支持多账号。')
        if self._location_gate.locked():
            raise RuntimeError('请等待定位检测完成后再管理账号。')
        if action == 'account_add':
            return self._after_account_change(self._accounts.add(payload.get('name')))
        if action == 'account_switch':
            return self._after_account_change(
                self._accounts.switch(str(payload.get('id') or '')))
        if action == 'account_rename':
            return self._accounts.rename(str(payload.get('id') or ''), payload.get('name'))
        if payload.get('confirmed') is not True:
            raise RuntimeError('请先确认删除该账号及其在本机的全部数据。')
        return self._after_account_change(
            self._accounts.remove(str(payload.get('id') or '')))

    def _after_account_change(self, message):
        """换人之后：定位状态与通知去重键都跟人走，否则界面会沿用上一个账号的判定。"""
        self._notice = None
        try:
            source = self._dorm.store.settings().location_source
        except Exception:  # noqa: BLE001 - 新账号设置读不动时，定位状态回到默认展示
            source = 'windows'
        self._reset_location(source)
        return message

    def _dispatch(self, action, payload):
        if action == 'update_check':
            # 界面自己不再下载或安装。要「立刻检查」就走 agent 的指令通道：那是一个
            # **不带任何参数**的信号，提权端仍然自己决定下载和安装什么。
            return self._request_agent_update_check()
        if action in ('account_add', 'account_switch', 'account_rename', 'account_delete'):
            return self._account_action(action, payload)
        if action == 'location_authorize':
            source = self._dorm.store.settings().location_source
            return self._start_location_probe(source=source,
                                              sample_path=self._dorm.store.root / 'location-sample.json',
                                              label=self._active_point_label() if source == 'simulation' else '')
        if action == 'network_save':
            settings = network_settings(payload, gui.load_gui_settings(self._config))
            startup = payload.get('startup', False)
            if startup != self._agent and (self._monitoring or self._network_gate.locked()):
                raise RuntimeError('请先停止本地后台检测并等待当前检测完成，再更改开机自启动。')
            gui.save_gui_settings(self._config, settings)
            if startup != self._agent:
                gui.set_startup_enabled(startup)
                if gui.is_startup_enabled() != startup:
                    raise RuntimeError('账号已保存；开机自启动未变更，请完成 Windows 管理员授权后重试。')
                self._reset_agent_status(startup)
            if self._agent:
                self._agent_command('reload-config')
            return '校园网设置已保存'
        if action == 'proxy_rules_check':
            return proxy_rules.describe(self._proxy_report(force=True))
        if action == 'proxy_rules_apply':
            # Only ever reached because the user pressed the button. The write
            # happens here, in the UI process, so the file keeps belonging to the
            # user rather than to the SYSTEM agent.
            report = self._proxy_report(force=True)
            if report.blocked_by:
                raise RuntimeError(report.blocked_by)
            if not report.needs_rule:
                return proxy_rules.describe(report)
            written = proxy_rules.apply(report)
            after = self._proxy_report(force=True)
            if after.needs_reload:
                return (f'已写入 {written.name}，并备份了原文件；'
                        '请到 Clash Verge 重新加载配置后才会生效')
            return f'已写入 {written.name}，并备份了原文件；规则已生效'
        if action in ('network_check', 'network_start'):
            if self._agent:
                try:
                    self._agent_command('retry' if action == 'network_check' else 'reload-config')
                except TimeoutError:
                    # 命令管道到点没有回音（旧实现会永久阻塞，前端按钮从此一直禁用）。
                    # 明确告诉用户「后台服务没响应」，而不是笼统的「操作未完成」。
                    raise RuntimeError(AGENT_COMMAND_TIMEOUT_MESSAGE) from None
                return ('已通知后台服务重新检测' if action == 'network_check'
                        else '已通知后台服务开始后台检测')
            if self._monitoring or not self._network_gate.acquire(blocking=False):
                raise RuntimeError('校园网检测正在运行，请等待完成或先停止后台检测。')
            try:
                config = gui.build_auth_config(self._config)
                if not config.username or config.username == 'YOUR_STUDENT_ID':
                    raise ValueError('请先保存校园网账号')
            except Exception:
                self._network_gate.release()
                raise
            self._stop.clear()
            self._network_wake.clear()
            self._monitoring = action == 'network_start'
            self._state, self._message = 'checking', '正在检测校园网连接…'
            self._worker = threading.Thread(target=self._network_work,
                                            args=(config, self._monitoring), daemon=True)
            self._worker.start()
            return '已开始后台检测' if action == 'network_start' else '正在检测，请稍候'
        if action == 'network_stop':
            if self._agent:
                raise RuntimeError('后台服务由开机自启动管理；如需关闭，请取消开机自启动并保存。')
            self._stop.set()
            self._network_wake.set()
            return '正在停止，当前网络请求结束后生效'
        if action in ('dorm_login', 'dorm_query', 'dorm_submit', 'dorm_logout'):
            if not self._dorm.start(action.removeprefix('dorm_')):
                raise RuntimeError('打卡操作正在进行，请等待完成或取消当前操作。')
            return '操作已开始，请查看任务状态'
        if action == 'lptiyu_open_official':
            from lptiyu_panel import OFFICIAL_MINI_PROGRAM_URI, open_mini_program
            if not open_mini_program(OFFICIAL_MINI_PROGRAM_URI):
                raise RuntimeError('无法打开小程序，请在微信搜索「数体智慧体育」。')
            return '已请求微信打开小程序。若未弹出，请在微信搜索「数体智慧体育」。'
        if action == 'lptiyu_diagnose':
            controller = self._lptiyu
            if controller is None:
                raise RuntimeError('乐跑功能在本机暂不可用')
            from lptiyu_share import build_diagnose
            try:
                report = controller.capture_diagnose()
            except Exception as exc:  # noqa: BLE001 —— 自检自己出错也要说清楚
                raise RuntimeError(f'自检失败：{exc}') from None
            try:
                version = (Path(__file__).with_name('VERSION')
                           .read_text(encoding='utf-8').strip())
            except OSError:
                version = ''
            stamp = dt.datetime.now().strftime('%Y%m%d-%H%M')
            desktop = Path(os.path.expanduser('~')) / 'Desktop'
            target = desktop / f'youziauth-采集诊断-{stamp}.md'
            try:
                desktop.mkdir(parents=True, exist_ok=True)
                target.write_text(build_diagnose(report, version=version), encoding='utf-8')
            except OSError as exc:
                raise RuntimeError(f'写不了桌面文件：{exc}') from None
            return f'{report.get("verdict")}（已存 {target.name}）'
        if action == 'lptiyu_export_samples':
            controller = self._lptiyu
            if controller is None:
                raise RuntimeError('乐跑功能在本机暂不可用')
            from lptiyu_share import build_markdown
            try:
                version = (Path(__file__).with_name('VERSION')
                           .read_text(encoding='utf-8').strip())
            except OSError:
                version = ''
            stamp = dt.datetime.now().strftime('%Y%m%d-%H%M')
            desktop = Path(os.path.expanduser('~')) / 'Desktop'
            target = desktop / f'youziauth-轨迹样本-{stamp}.md'
            try:
                desktop.mkdir(parents=True, exist_ok=True)
                target.write_text(build_markdown(controller.store, version=version),
                                  encoding='utf-8')
            except OSError as exc:
                raise RuntimeError(f'写不了桌面文件：{exc}') from None
            return f'已导出 {target.name}（在桌面），原样发回即可'
        if action in ('lptiyu_capture', 'lptiyu_capture_add'):
            controller = self._lptiyu
            if controller is None:
                raise RuntimeError('乐跑功能在本机暂不可用')
            if not controller.start(action.removeprefix('lptiyu_')):
                raise RuntimeError('乐跑操作正在进行，请等待完成或取消当前操作。')
            if action == 'lptiyu_capture_add':
                return '正在准备采集新成员凭证…'
            return '正在准备采集乐跑凭证…'
        if action in ('lptiyu_capture_stop', 'lptiyu_recover_network'):
            controller = self._lptiyu
            if controller is None:
                raise RuntimeError('乐跑功能在本机暂不可用')
            result = (controller.recover_network() if action == 'lptiyu_recover_network'
                      else controller.capture_stop())
            if result['state'] == 'error':
                raise RuntimeError(result['message'])
            return result['message']
        if action in ('lptiyu_cert_install', 'lptiyu_cert_remove'):
            controller = self._lptiyu
            if controller is None:
                raise RuntimeError('乐跑功能在本机暂不可用')
            try:
                result = (controller.capture_cert_install()
                          if action == 'lptiyu_cert_install'
                          else controller.capture_cert_remove())
            except Exception as exc:  # noqa: BLE001 —— 文案已经写好了, 原样带给界面
                raise RuntimeError(str(getattr(exc, 'message', exc))) from None
            return str(result.get('detail') or '完成')
        if action == 'lptiyu_term_count':
            controller = self._lptiyu
            if controller is None:
                raise RuntimeError('乐跑功能在本机暂不可用')
            member_id = controller.store.active_member_id()
            if not member_id or payload.get('member_id') != member_id:
                raise RuntimeError('请确认当前乐跑成员后再查询学期跑步次数。')
            if not controller.start_term_count(member_id):
                raise RuntimeError('学期次数暂时无法刷新，请稍后重试。')
            return '正在查询本学期有效跑步次数'
        if action in ('lptiyu_run', 'lptiyu_dry', 'lptiyu_sync', 'lptiyu_renew',
                      'lptiyu_zones', 'lptiyu_zone_apply'):
            controller = self._lptiyu
            if controller is None:
                raise RuntimeError('乐跑功能在本机暂不可用')
            if not controller.start(action.removeprefix('lptiyu_')):
                raise RuntimeError('乐跑操作正在进行，请等待完成或取消当前操作。')
            if action == 'lptiyu_sync':
                return '正在同步凭证，请稍候'
            if action == 'lptiyu_renew':
                return '正在确认并续期凭证，请稍候'
            if action == 'lptiyu_zones':
                return '正在读取每个跑区的打卡点，请稍候'
            if action == 'lptiyu_zone_apply':
                return '正在把选中的跑区同步到小程序，请稍候'
            if action == 'lptiyu_run':
                return '开始今天的跑步：正在检查凭证与账号状态…'
            if action == 'lptiyu_dry':
                return '开始全链验证：正在检查凭证与账号状态…'
            return '操作已开始，请查看任务状态'
        if action in ('lptiyu_member_switch', 'lptiyu_member_rename', 'lptiyu_member_delete'):
            return self._lptiyu_member_action(action, payload)
        if action == 'lptiyu_member_import':
            controller = self._lptiyu
            if controller is None:
                raise RuntimeError('乐跑功能在本机暂不可用')
            if controller.busy:
                raise RuntimeError('请等待当前跑步操作完成后再导入成员。')
            pin = str(payload.get('pin') or '').strip()
            if not pin:
                raise RuntimeError('请输入和对方约定好的 PIN。')
            from lptiyu_credential import (CredentialFileError, find_latest_export,
                                           open_credential_file)
            found = find_latest_export()
            if found is None:
                raise RuntimeError('没有找到凭证文件：让对方发来的 '
                                   'lptiyu-credential-*.json 存到桌面或下载文件夹后再试。')
            try:
                cred = open_credential_file(found, pin)
            except CredentialFileError as exc:
                raise RuntimeError(f'{found.name}：{exc}') from None
            cred['source'] = 'export-file'
            filed = controller.store.file_captured_credential(cred)
            return (f'已导入「{filed.get("name")}」的凭证（文件 {found.name}）。'
                    + ('' if filed.get('is_active') else '在成员栏切换到 TA 即可代跑。'))
        if action == 'lptiyu_cancel':
            controller = (self._lptiyu_override if self._lptiyu_override is not None
                          else self._lptiyu_instance)
            if controller is None:
                raise RuntimeError('没有正在进行的乐跑操作。')
            controller.cancel_work()
            return '已请求取消当前操作；已发出的提交不能撤回。'
        if action == 'lptiyu_save':
            controller = self._lptiyu
            if controller is None:
                raise RuntimeError('乐跑功能在本机暂不可用')
            if controller.busy:
                raise RuntimeError('请等待当前跑步操作完成后再保存设置。')
            store = controller.store
            try:
                previous = store.settings()
            except Exception:  # noqa: BLE001 —— 设置坏了按默认起步, 由 validate 兜底
                previous = None
            save_term_run_limit = 'term_run_limit' in payload
            active_id = store.active_member_id() if save_term_run_limit else None
            try:
                _check_lptiyu_limit_member(payload, active_id)
                settings = lptiyu_settings(payload, previous=previous)
            except ValueError as exc:
                raise RuntimeError(str(exc)) from None
            if 'lab_dir' in payload and str(payload.get('lab_dir') or '').strip():
                lab_path = Path(str(payload['lab_dir']).strip())
                if not (lab_path / 'lpctl.py').is_file():
                    raise RuntimeError(
                        f'这个目录里没有 lpctl.py，不是研究库：{lab_path}')
            try:
                store.save_settings(settings, save_term_run_limit=save_term_run_limit,
                                    expected_member_id=active_id)
            except ValueError as exc:
                raise RuntimeError(str(exc)) from None
            if settings.zone_id and any(key in payload for key in
                                        ('zone_direction', 'zone_anchor_m', 'zone_lane_m')):
                store.save_zone_tuning(settings.zone_id, {
                    'direction': payload.get('zone_direction', 'auto'),
                    'anchor_m': payload.get('zone_anchor_m', 0),
                    'lane_m': payload.get('zone_lane_m', 0)})
            return '跑步、跑区与续期设置已保存'
        if action == 'dorm_cancel':
            # 多账号：每个账号都有自己的控制器在跑，「取消当前操作」必须能取消所有账号里
            # 正在进行的那一个，否则用户看着 A 的页面就取消不了 B 的操作。
            if self._accounts is not None:
                self._accounts.cancel_all()
            else:
                self._dorm.cancel()
            return '已请求取消所有账号正在进行的操作；已发出的提交不能撤回，自动打卡设置不会改变。'
        if action == 'dorm_save':
            if self._dorm.busy or self._location_gate.locked():
                raise RuntimeError('请等待当前打卡或定位检测完成后再保存设置。')
            settings = dorm_settings(payload)
            self._dorm.save(settings)
            if settings.location_source != self._location_state.get('source'):
                self._reset_location(settings.location_source)
            return '定位来源与自动打卡设置已保存'
        if action == 'location_source_save':
            return self._save_location_source(payload.get('location_source', ''))
        if action == 'simulation_point_save':
            return self._save_simulation_point(payload)
        if action == 'simulation_point_select':
            return self._select_simulation_point(payload)
        if action == 'simulation_point_rename':
            return self._rename_simulation_point(payload)
        if action == 'simulation_point_delete':
            return self._delete_simulation_point(payload)
        if action == 'location_settings':
            os.startfile('ms-settings:privacy-location')
            return '已打开 Windows 定位设置'
        if action == 'idm_credentials_save':
            username = str(payload.get('idm_username') or '').strip()
            password = str(payload.get('idm_password') or '')
            try:
                from idm_credentials import IdmCredentials  # noqa: PLC0415

                # 存进当前账号自己的档案目录：多账号下学号密码绝不能互相串。
                self._active_idm_store().save(
                    IdmCredentials(username=username, password=password).validate())
            except ValueError as exc:
                raise RuntimeError(str(exc)) from None
            return '统一认证凭据已加密保存，登录时将自动填写并识别验证码'
        if action == 'idm_credentials_clear':
            try:
                self._active_idm_store().clear()
            except Exception:  # noqa: BLE001
                raise RuntimeError('统一认证凭据清除失败，请检查本机权限后重试') from None
            return '统一认证凭据已清除，登录将需要人工输入账号密码和验证码'
        if action in ('hide', 'quit'):
            self._window_action(action)
            return '已隐藏到托盘' if action == 'hide' else '正在退出'
        raise RuntimeError('不支持的操作')

    def _save_location_source(self, source):
        """Change only the location source; the schedule stays exactly as saved."""
        if source not in ('windows', 'simulation'):
            raise ValueError('定位来源无效')
        if self._dorm.busy or self._location_gate.locked():
            raise RuntimeError('请等待当前打卡或定位检测完成后再切换定位来源。')
        return self._apply_location_source(source)

    def _apply_location_source(self, source):
        current = self._dorm.store.settings()
        if current.location_source != source:
            self._dorm.save(dataclasses.replace(current, location_source=source))
            self._reset_location(source)
        return ('定位来源已切换为模拟定位（非实时）' if source == 'simulation'
                else '定位来源已切换为真实定位（Windows / Wi-Fi）')

    def simulation_map(self):
        """Model for the map picker: saved points, the active one and the school's reference.

        Deliberately the one place that reports coordinates to the UI, and only while the saved
        source is 模拟定位: these are points the user chooses to submit, never a live Windows fix.
        """
        store = self._dorm.store
        if store.settings().location_source != 'simulation':
            return {'ok': False, 'message': '请先把定位来源保存为模拟定位，再使用地图选点。'}
        state = self._sync_simulation_points(store)
        point = sample_point(store.sample())
        reference = reference_point(self._dorm.latest.task)
        distance, in_range = range_check(point, reference)
        return {'ok': True, 'point': point, 'reference': reference,
                'distance_m': distance, 'in_range': in_range,
                'points': [dict(entry, active=entry['id'] == state['active']) for entry in state['points']],
                'active_id': state['active'],
                'tile_url': TILE_URL, 'attribution': TILE_ATTRIBUTION, 'max_zoom': TILE_MAX_ZOOM,
                'providers': tile_providers()}

    def _sync_simulation_points(self, store):
        """Make the list and the replayed sample agree, with the list as the source of truth.

        Runs before the picker is shown and before every point action, so the two files cannot
        drift apart - which is exactly how 1.5.2 lost a point: 恢复上一个样本 rewrote the sample
        without telling the list. Positions the list does not hold yet are adopted instead of
        dropped: a captured Windows fix, the 1.5.2 undo file, or a file from any older version.
        """
        state = store.points()
        if not (store.root / 'location-points.json').exists():
            # First run for this store: ship the built-in starter positions instead of an empty list.
            state = dorm_points.seeded(now().isoformat(timespec='seconds'))
            store.save_points(state)
        adopted = []
        for sample, label in ((_read_json(store, 'location-sample.previous.json'),
                               dorm_points.PREVIOUS_SAMPLE_NAME),
                              (sample_point(store.sample()), dorm_points.SAMPLE_NAME)):
            if sample and dorm_points.holding(state, sample['latitude'], sample['longitude']) is None:
                state = dorm_points.add(state, name=label, source=dorm_points.SAMPLE_SOURCE,
                                        latitude=sample['latitude'], longitude=sample['longitude'],
                                        accuracy=sample['accuracy'],
                                        saved_at=now().isoformat(timespec='seconds'))
                adopted.append(label)
        # The mirror is what the program actually replays, so it wins the active flag.
        mirror = sample_point(store.sample())
        if mirror is not None:
            held = dorm_points.holding(state, mirror['latitude'], mirror['longitude'])
            if held is not None and held['id'] != state['active']:
                state = dorm_points.activate(state, held['id'])
        if not state['active'] and state['points']:
            state = dorm_points.activate(state, state['points'][0]['id'])
        if adopted or (store.points() != state):
            store.save_points(state)
        store.drop_legacy_backup()
        active = dorm_points.find(state, state['active'])
        if active is None:
            if mirror is not None:
                store.clear_sample()          # no selectable point means nothing to replay
        elif not _same_position(mirror, active):
            store.save_sample(_point_sample(active))
        return state

    def _active_point_label(self):
        """The name of the point that is currently replayed, for messages that name it."""
        state = self._sync_simulation_points(self._dorm.store)
        active = dorm_points.find(state, state['active'])
        return active['name'] if active else ''

    def _simulation_write_guard(self):
        store = self._dorm.store
        if store.settings().location_source != 'simulation':
            raise RuntimeError('请先把定位来源保存为模拟定位，再使用地图选点。')
        if self._dorm.busy or self._location_gate.locked():
            raise RuntimeError('请等待当前打卡或定位检测结束后，再修改模拟定位点。')
        return store

    def _save_simulation_point(self, payload):
        store = self._simulation_write_guard()
        self._sync_simulation_points(store)
        try:
            sample = map_pick_sample(payload.get('latitude'), payload.get('longitude'))
        except ValueError as exc:
            raise RuntimeError(str(exc)) from None
        before = store.points()
        try:
            state = dorm_points.add(before, name=payload.get('name'),
                                    latitude=sample['latitude'], longitude=sample['longitude'],
                                    accuracy=sample['accuracy'],
                                    saved_at=now().isoformat(timespec='seconds'))
        except ValueError as exc:
            raise RuntimeError(str(exc)) from None
        point = dorm_points.find(state, state['active'])
        store.save_points(state)
        store.save_sample(_point_sample(point))
        self._reset_location('simulation')
        verb = (f'已更新选点「{point["name"]}」的位置'
                if dorm_points.find(before, point['id']) else f'已新建选点「{point["name"]}」')
        return (f'{verb}：' + _where_message(sample_point(_point_sample(point)),
                                             reference_point(self._dorm.latest.task)))

    def _select_simulation_point(self, payload):
        store = self._simulation_write_guard()
        self._sync_simulation_points(store)
        try:
            state = dorm_points.activate(store.points(), str(payload.get('id') or ''))
        except ValueError as exc:
            raise RuntimeError(str(exc)) from None
        point = dorm_points.find(state, state['active'])
        store.save_points(state)
        store.save_sample(_point_sample(point))
        self._reset_location('simulation')
        return (f'已切换到选点「{point["name"]}」：'
                + _where_message(sample_point(_point_sample(point)),
                                 reference_point(self._dorm.latest.task)))

    def _rename_simulation_point(self, payload):
        store = self._simulation_write_guard()
        self._sync_simulation_points(store)
        try:
            state = dorm_points.rename(store.points(), str(payload.get('id') or ''), payload.get('name'))
        except ValueError as exc:
            raise RuntimeError(str(exc)) from None
        store.save_points(state)
        return f'选点已重命名为「{dorm_points.find(state, str(payload.get("id") or ""))["name"]}」。'

    def _delete_simulation_point(self, payload):
        store = self._simulation_write_guard()
        state = self._sync_simulation_points(store)
        point = dorm_points.find(state, str(payload.get('id') or ''))
        try:
            remaining = dorm_points.remove(state, str(payload.get('id') or ''))
        except ValueError as exc:
            raise RuntimeError(str(exc)) from None
        if remaining['points'] and not remaining['active']:
            remaining = dorm_points.activate(remaining, remaining['points'][0]['id'])
        store.save_points(remaining)
        active = dorm_points.find(remaining, remaining['active'])
        label = point['name'] if point else ''
        if active is None:
            store.clear_sample()
            self._reset_location('simulation')
            return (f'已删除选点「{label}」：模拟定位现在没有可用位置，自动打卡会因缺少位置而跳过；'
                    '请在地图上重新选点。')
        store.save_sample(_point_sample(active))
        self._reset_location('simulation')
        return (f'已删除选点「{label}」，已自动切换到「{active["name"]}」。'
                if active['id'] != (point or {}).get('id') else f'已删除选点「{label}」。')

    def _agent_command(self, command):
        agent_ipc.send_command('youziauth-agent', agent_ipc.AgentCommand(command), timeout_ms=3000)

    def _request_agent_update_check(self):
        """Ask the privileged agent to check for an update right now.

        The signal carries no path, version or signature: the agent decides everything,
        so a compromised desktop process cannot make SYSTEM install an arbitrary file.
        """
        if not self._agent:
            raise RuntimeError('后台检测未在运行；开启后会自动检查更新，也可以在这里立即请求一次。')
        try:
            self._agent_command('check-update')
        except TimeoutError:
            # 代理没在预算内回话：说清楚是「没响应」，不要退回笼统的失败提示。
            raise RuntimeError(AGENT_COMMAND_TIMEOUT_MESSAGE) from None
        except OSError:
            raise RuntimeError('无法联系后台服务，请稍后重试或检查后台检测是否在运行。') from None
        return '已开始检查更新；发现新版本会自动安装，无需再确认。'

    def _network_work(self, config, monitor):
        def report(ok, message):
            with self._lock:
                self._state = 'online' if ok else 'offline'
                self._message = message
                self._checked = dt.datetime.now().strftime('%H:%M:%S')

        try:
            if monitor:
                gui.monitor_network(
                    config, self._stop, self._network_wake, report,
                    startup_mode=self._startup_mode, verbose=False,
                    reload_config=lambda: gui.build_auth_config(self._config),
                )
            elif not self._closed.is_set():
                logger = campus_auth.configure_logging(config.log_file, verbose=False)
                ok = campus_auth.run_once(campus_auth.CampusAuthClient(config, logger), logger)
                report(ok, '网络连接正常' if ok else '认证未成功，请检查账号与网络')
        except Exception:
            with self._lock:
                self._state, self._message = 'error', '网络检测未完成，请检查设置后重试'
        finally:
            with self._lock:
                self._monitoring = False
                if self._stop.is_set():
                    self._state, self._message = 'stopped', '后台检测已停止'
            self._network_gate.release()

    def _collect_dorm(self):
        """所有账号各跑一拍 + 通知。账号档案读不出来时安静跳过：错误由快照呈现，
        而不是每秒把同一句话抛进托盘状态里。"""
        if self._accounts is not None:
            if self._accounts.error:
                return
            try:
                events = self._accounts.poll()
            except AccountError:
                return
        else:
            try:
                self._dorm.poll()
                events = [('', result) for result in self._dorm.drain()]
            except AccountError:
                return
        for label, result in events:
            # 文案也进去重键：状态没变但文案升级了（Engine._track_transient 在连续失败
            # 第 5 次会把"该去改什么"写进去）时必须再提醒一次，否则一晚 58 次失败
            # 只会弹第一条，人根本不知道要去动代理设置。
            # 账号名同样进去重键：多账号下两个账号的失败文案可能一模一样，
            # 少了这一项，第二个账号的问题会被当成重复通知吞掉。
            notice = (label, result.at[:10], result.task.key if result.task else '',
                      result.state, result.message)
            if result.state in ('signed', 'login_required', 'location_required', 'uncertain', 'error', 'network_error') and notice != self._notice:
                self._notice = notice
                windows_notifications.show_toast(windows_notifications.build_dorm_toast(
                    f'{label}：{result.message}' if label else result.message))

    def _collect_lptiyu(self):
        """乐跑自动流水线跑一拍 + 通知。组件不可用时安静跳过，错误由快照呈现。"""
        controller = self._lptiyu
        if controller is None:
            return
        try:
            # 排程启动和保存设置、切换成员共用一把锁，已完成的事件照常取出。
            if self._mutation.acquire(blocking=False):
                try:
                    controller.poll()
                finally:
                    self._mutation.release()
            events = controller.drain()
        except Exception:  # noqa: BLE001
            return
        for result in events:
            notice = (result.get('at', '')[:10], result.get('state'), result.get('message'))
            if result.get('state') in ('signed', 'uncertain', 'need_token', 'error', 'quota') \
                    and notice != self._lptiyu_notice:
                self._lptiyu_notice = notice
                windows_notifications.show_toast(windows_notifications.build_lptiyu_toast(
                    result.get('message', '')))

    def _agent_check_interval(self):
        """判定快照是否过期用的检测间隔；设置读不动时用默认 60 秒（更严格的一侧）。"""
        try:
            return gui.load_gui_settings(self._config).check_interval_seconds
        except Exception:  # noqa: BLE001 - 轮询每秒都跑，读配置失败绝不能让它抛
            return gui.GuiSettings().check_interval_seconds

    def _tick(self):
        self._collect_dorm()
        self._collect_lptiyu()
        if self._agent:
            try:
                snapshot = agent_ipc.read_snapshot(gui.agent_runtime_path(self._config))
            except (OSError, ValueError):
                with self._lock:
                    if self._agent and self._agent_health != 'waiting':
                        self._reset_agent_status(True)
                return
            updated_at = agent_snapshot_updated_at(snapshot)
            stale = agent_snapshot_is_stale(snapshot, self._agent_check_interval())
            with self._lock:
                if not self._agent:  # Disabled while runtime.json was being read.
                    return
                self._last_agent = snapshot
                self._checked = updated_at.strftime('%H:%M:%S') if updated_at else ''
                if stale:
                    # 网络和更新来自同一份快照，过期后都不能继续展示为正常运行。
                    self._agent_health = 'stale'
                    self._state = 'error'
                    self._message = stale_agent_message(updated_at)
                    self._updates.disconnect('后台服务已停止响应，暂时无法确认更新进度。')
                    return
                self._agent_health = 'running'
                state = {'online_external':'online', 'online_campus':'online',
                         'waiting_for_network':'checking', 'auth_failed':'offline'}.get(snapshot.state, 'error')
                self._state, self._message = state, snapshot.detail or snapshot.state
                if not self._updates.adopt(getattr(snapshot, 'update', None)):
                    self._updates.disconnect('后台服务暂未提供有效的更新状态。')
            toast = self._notification_tracker.evaluate(snapshot)
            if toast:
                windows_notifications.show_toast(toast)

    def _close(self):
        self._closed.set()
        self._stop.set()
        self._network_wake.set()
        self._updates.close()
        try:
            lptiyu = self._lptiyu
            if lptiyu is not None:
                lptiyu.close()
        except Exception:  # noqa: BLE001 —— 退出流程不因乐跑组件受阻
            pass
        close = self._accounts.close if self._accounts is not None else None
        try:
            if close is not None:
                close()
            else:
                self._dorm.close()
        except AccountError:
            pass  # 档案层已经不可用，退出流程照样要走完


class PreviewBridge(LocationProbe):
    """Explicit in-memory demo. No real controllers, credentials, timers or system actions."""
    def __init__(self, real_location=False):
        self._init_location()
        self._real_location = real_location
        self._window_action = lambda action: None
        self._update_started = None
        self._demo_term_counts = {'demo-m1': 24, 'demo-m2': 17}
        self._demo_term_checked_at = dict.fromkeys(
            self._demo_term_counts, dt.datetime.now().isoformat(timespec='seconds'))
        self._data = {
            'preview': True,
            'update': dict(state='idle', current_version=read_current_version(gui.resource_path('VERSION')),
                           latest_version='', progress=0, downloaded_bytes=0, total_bytes=0,
                           checked='', busy=False, message='演示预览：更新只使用虚拟数据，不联网、不下载、不安装。'),
            'network': {'username':'2026000000', 'interval':60, 'startup':False,
                        'monitoring':False, 'busy':False, 'state':'stopped',
                        'message':'尚未检测，点击即可查看连接状态', 'checked':'', 'has_password':True},
            # 演示里默认演「检测到代理缺少直连规则」，好让这条提示能被看见和点。
            'proxy': {'found':True, 'client':'clash-verge-rev', 'file':'演示/RULES01.yaml',
                      'missing':['msftconnecttest.com', 'msftncsi.com'], 'pending':[],
                      'ok':False, 'blocked_by':'', 'can_apply':True, 'needs_reload':False,
                      'rules':[], 'message':'演示：检测到代理缺少 Windows 探测域名的直连规则'},
            'dorm': {'state':'idle', 'message':'查询今日任务，开始今晚的安排', 'busy':False,
                     'settings':dataclasses.asdict(Settings()), 'schedule':'自动打卡：关闭', 'task':None,
                     # 真实 bridge 会补上这三项；演示里也让它们跟着账号走，界面文案才自洽。
                     'has_session':True,
                     'has_idm_credentials':True, 'idm_username':'2026000000'},
            'lptiyu': {'state':'idle', 'message':'今天的跑步，安排在清晨', 'busy':False,
                       'available':True, 'schedule':'自动跑步：关闭',
                       'settings':dataclasses.asdict(lptiyu_settings({})),
                       'identity':{'name':'演示同学', 'student_num':'2026000000'},
                       'has_token':True, 'token_age_hours':3.2,
                       'today_done':0, 'today_max':1,
                       'last':{'date':dt.date.today().isoformat(), 'distance':'2.31km',
                               'pace':"4'05\"", 'zone':'第一运动场'},
                       'pace_range':{'lo':0, 'hi':0},
                       'capture':{'state':'idle', 'message':'', 'remaining_s':0,
                                   'cert_installed':False, 'fingerprint':'', 'available':True},
                       'zones':[{'id':'1873', 'name':'演示·第二运动场', 'default':False, 'points':4},
                                {'id':'1874', 'name':'演示·第一运动场', 'default':True, 'points':4},
                                {'id':'1876', 'name':'演示·南区操场', 'default':False, 'points':0}],
                       'zone':{'id':'', 'name':'演示·第一运动场',
                               'tuning':{'direction':'auto','lane_m':0.0,'anchor_m':0.0,'start_deg':0.0},
                               'summary':None},
                       'renewal':{'auto':True, 'state':'ok', 'message':'凭证可用',
                                  'next_due':(dt.datetime.now()+dt.timedelta(hours=3))
                                             .isoformat(timespec='seconds'),
                                  'last_success':dt.datetime.now().isoformat(timespec='seconds'),
                                  'failures':0, 'interval_min':180, 'lead_min':45},
                       'members':{'error':'', 'max':MAX_MEMBERS, 'active':'demo-m1',
                                  'items':[{'id':'demo-m1', 'name':'演示成员一',
                                            'student_num':'2026000000', 'uid':'1',
                                            'active':True, 'has_token':True,
                                            'alive':True},
                                           {'id':'demo-m2', 'name':'演示成员二',
                                            'student_num':'2026000001', 'uid':'2',
                                            'active':False, 'has_token':False,
                                            'alive':None}]}},
            'accounts': {'error':'', 'max':MAX_ACCOUNTS, 'active':'demo1', 'busy':False,
                         'items':[{'id':'demo1', 'name':'演示账号一', 'active':True,
                                   'has_idm_credentials':True, 'idm_username':'2026000000',
                                   # 演示里也要自洽：切到哪个账号，登录卡就跟着说谁的登录态。
                                   'has_session':True,
                                   'missing':False, 'enabled':True, 'state':'signed',
                                   'message':'今日打卡已完成，当天不再重复检查',
                                   'busy':False, 'signed_today':True},
                                  {'id':'demo2', 'name':'演示账号二', 'active':False,
                                   'has_idm_credentials':False, 'idm_username':'',
                                   'has_session':False,
                                   'missing':False, 'enabled':False, 'state':'idle',
                                   'message':'尚未查询今日任务', 'busy':False,
                                   'signed_today':False}]},
            'simulation': {'point': {'latitude': 29.823693, 'longitude': 106.422310},
                           'points': dorm_points.add(
                               dorm_points.empty(), name='演示·宿舍楼下',
                               latitude=29.823693, longitude=106.422310, accuracy=100.0,
                               saved_at=now().isoformat(timespec='seconds'))},
            'logs': {'network':'', 'dorm':'', 'lptiyu':''},
        }

    def _preview_reference(self):
        """Fixed demo check-in point, in the same WGS84 frame the picker works in."""
        return {'latitude': 29.823940, 'longitude': 106.422470,
                'address': '示例宿舍（演示）', 'radius_m': 800.0}

    def simulation_map(self):
        if self._data['dorm']['settings']['location_source'] != 'simulation':
            return {'ok': False, 'message': '请先把定位来源保存为模拟定位，再使用地图选点。'}
        sample = self._data['simulation']['point']
        point = sample_point(dict(sample, accuracy=sample.get('accuracy', 100.0),
                                  source=sample.get('source', PICK_SOURCE)))
        reference = self._preview_reference()
        distance, in_range = range_check(point, reference)
        named = self._data['simulation']['points']
        return {'ok': True, 'point': point, 'reference': reference,
                'distance_m': distance, 'in_range': in_range,
                'points': [dict(entry, active=entry['id'] == named['active']) for entry in named['points']],
                'active_id': named['active'],
                'tile_url': TILE_URL, 'attribution': TILE_ATTRIBUTION, 'max_zoom': TILE_MAX_ZOOM,
                'providers': tile_providers()}

    def _preview_points(self):
        return self._data['simulation']['points']

    def _save_preview_point(self, payload):
        if self._data['dorm']['settings']['location_source'] != 'simulation':
            return {'ok': False, 'message': '请先把定位来源保存为模拟定位，再使用地图选点。'}
        before = self._preview_points()
        try:
            sample = map_pick_sample(payload.get('latitude'), payload.get('longitude'))
            state = dorm_points.add(before, name=payload.get('name'),
                                    latitude=sample['latitude'], longitude=sample['longitude'],
                                    accuracy=sample['accuracy'],
                                    saved_at=now().isoformat(timespec='seconds'))
        except ValueError as exc:
            return {'ok': False, 'message': str(exc)}
        simulation = self._data['simulation']
        point = dorm_points.find(state, state['active'])
        simulation['point'] = _point_sample(point)
        simulation['points'] = state
        verb = (f'已更新选点「{point["name"]}」的位置'
                if dorm_points.find(before, point['id']) else f'已新建选点「{point["name"]}」')
        return {'ok': True, 'message': f'演示：{verb}：'
                                       + _where_message(sample_point(_point_sample(point)),
                                                        self._preview_reference())}

    def _select_preview_point(self, point_id):
        try:
            state = dorm_points.activate(self._preview_points(), str(point_id or ''))
        except ValueError as exc:
            return {'ok': False, 'message': str(exc)}
        point = dorm_points.find(state, state['active'])
        simulation = self._data['simulation']
        simulation['point'] = _point_sample(point)
        simulation['points'] = state
        return {'ok': True, 'message': f'演示：已切换到选点「{point["name"]}」：'
                                       + _where_message(sample_point(_point_sample(point)),
                                                        self._preview_reference())}

    def _rename_preview_point(self, payload):
        try:
            state = dorm_points.rename(self._preview_points(), str(payload.get('id') or ''), payload.get('name'))
        except ValueError as exc:
            return {'ok': False, 'message': str(exc)}
        self._data['simulation']['points'] = state
        return {'ok': True, 'message': f'演示：选点已重命名为「{dorm_points.find(state, str(payload.get("id") or ""))["name"]}」。'}

    def _delete_preview_point(self, point_id):
        state = self._preview_points()
        point = dorm_points.find(state, str(point_id or ''))
        try:
            remaining = dorm_points.remove(state, str(point_id or ''))
        except ValueError as exc:
            return {'ok': False, 'message': str(exc)}
        if remaining['points'] and not remaining['active']:
            remaining = dorm_points.activate(remaining, remaining['points'][0]['id'])
        simulation = self._data['simulation']
        simulation['points'] = remaining
        active = dorm_points.find(remaining, remaining['active'])
        label = point['name'] if point else ''
        if active is None:
            return {'ok': True, 'message': f'演示：已删除选点「{label}」：模拟定位现在没有可用位置，'
                                           '自动打卡会因缺少位置而跳过；请在地图上重新选点。'}
        simulation['point'] = _point_sample(active)
        return {'ok': True, 'message': f'演示：已删除选点「{label}」，已自动切换到「{active["name"]}」。'}

    def snapshot(self, log_type='all'):
        if self._update_started is not None:
            elapsed = time.monotonic() - self._update_started
            update = self._data['update']
            if elapsed >= 4:
                update.update(state='ready', busy=False, progress=100, downloaded_bytes=update['total_bytes'],
                              checked='演示', message='新版本已准备好（演示）；未下载或校验真实安装包。')
                self._update_started = None
            elif elapsed >= 2:
                update.update(state='verifying', progress=100, downloaded_bytes=update['total_bytes'],
                              message='正在演示签名校验，未运行系统校验程序。')
        data = copy.deepcopy(self._data)
        if log_type != 'all':
            data['logs'] = {key: text for key, text in data['logs'].items() if key == log_type}
        lp = data['lptiyu']
        member_id = lp['members']['active']
        lp['settings']['term_run_limit'] = _active_lptiyu_member(lp['members']).get('term_run_limit')
        count = self._demo_term_counts.get(member_id)
        lp['term_progress'] = _lptiyu_term_progress(
            member_id, lp['settings']['term_run_limit'], count=count,
            state='ready' if count is not None else 'idle',
            checked_at=self._demo_term_checked_at.get(member_id, ''))
        return dict(data,
                    location=self._location_snapshot(self._data['dorm']['settings']['location_source']),
                    location_diagnostic=self._real_location)

    def dispatch(self, action, payload=None):
        payload = payload or {}
        n, d = self._data['network'], self._data['dorm']
        try:
            if action == 'proxy_rules_apply':
                proxy = self._data['proxy']
                if not proxy['can_apply']:
                    return {'ok': False, 'message': proxy['message']}
                proxy.update(can_apply=False, ok=True, missing=[],
                             message='演示：已模拟补写直连规则（没有读写任何代理配置）。')
                return {'ok': True, 'message': '演示：已补写直连规则，并备份了原文件。'}
            if action == 'proxy_rules_check':
                return {'ok': True, 'message': self._data['proxy']['message']}
            if action == 'update_check':
                if self._data['update']['busy']:
                    return {'ok': False, 'message': '演示更新正在进行，请稍候。'}
                self._update_started = time.monotonic()
                self._data['update'].update(state='downloading', latest_version='9.0.0', progress=35,
                                            downloaded_bytes=36700160, total_bytes=104857600, busy=True,
                                            message='正在演示后台下载，不会连接 GitHub 或写入安装包。')
            elif action == 'update_install':
                update = self._data['update']
                if payload.get('confirmed') is not True or update['state'] != 'ready' or payload.get('version') != update['latest_version']:
                    return {'ok': False, 'message': '请等待演示下载完成，并重新确认版本。'}
                update.update(state='launched', busy=False, message='演示安装确认已完成；没有打开真实安装程序。')
            elif action == 'location_authorize':
                source = d['settings']['location_source']
                if self._real_location and source == 'windows':
                    try:
                        return {'ok':True,'message':self._start_location_probe()}
                    except RuntimeError as exc:
                        return {'ok':False,'message':str(exc)}
                active = dorm_points.find(self._preview_points(), self._preview_points()['active'])
                named = f'当前使用选点「{active["name"]}」，' if source == 'simulation' and active else ''
                message = (f'模拟定位检测通过（演示）：{named}未读取本机样本或实时位置。' if source == 'simulation' else
                           '定位检测通过（演示）；未读取真实位置。')
                self._location_state = {'state':'ready','message':message,'source':source,
                                        'accuracy':50,'checked':'演示'}
            elif action == 'network_save':
                value = network_settings(payload, gui.GuiSettings())
                n.update(username=value.username, interval=value.check_interval_seconds, startup=payload['startup'])
            elif action in ('network_check', 'network_start'):
                n.update(state='online', message='网络连接正常（演示）', checked=dt.datetime.now().strftime('%H:%M:%S'))
                n['monitoring'] = action == 'network_start'
                self._data['logs']['network'] += '演示 · 校园网连接检测完成\n'
            elif action == 'network_stop':
                n.update(monitoring=False, state='stopped', message='后台检测已停止（演示）')
            elif action == 'location_source_save':
                source = payload.get('location_source', '')
                if source not in ('windows', 'simulation'):
                    return {'ok':False, 'message':'定位来源无效'}
                if self._location_gate.locked():
                    return {'ok':False, 'message':'请等待定位检测完成后再切换定位来源。'}
                if source != d['settings']['location_source']:
                    self._reset_location(source)
                    d['settings']['location_source'] = source
            elif action == 'simulation_point_save':
                return self._save_preview_point(payload)
            elif action == 'simulation_point_select':
                return self._select_preview_point(payload.get('id'))
            elif action == 'simulation_point_rename':
                return self._rename_preview_point(payload)
            elif action == 'simulation_point_delete':
                return self._delete_preview_point(payload.get('id'))
            elif action == 'dorm_save':
                if self._location_gate.locked():
                    return {'ok':False, 'message':'请等待定位检测完成后再保存设置。'}
                settings = dorm_settings(payload)
                if settings.location_source != d['settings']['location_source']:
                    self._reset_location(settings.location_source)
                d['settings'] = dataclasses.asdict(settings)
                d['schedule'] = '自动打卡：' + ('开启（演示）' if d['settings']['enabled'] else '关闭')
            elif action == 'dorm_login':
                d.update(state='logged_in', message='学校登录成功（演示，不会打开真实认证）',
                         has_session=True)
            elif action in ('dorm_query', 'dorm_submit'):
                signed = action == 'dorm_submit'
                d.update(state='signed' if signed else 'ready', message='今日打卡已完成（演示）' if signed else '今日任务待完成（演示）',
                         task={'title':'晚间寝室打卡', 'date':dt.date.today().isoformat(),
                               'start':'21:00', 'end':'23:30', 'address':'示例宿舍', 'signed':signed})
                self._data['logs']['dorm'] += '演示 · ' + d['message'] + '\n'
            elif action == 'dorm_logout':
                d.update(state='login_required', message='请重新登录学校账号', task=None, has_session=False)
                d['settings']['enabled'] = False
                d['schedule'] = '自动打卡：关闭'
            elif action == 'lptiyu_save':
                lp = self._data['lptiyu']
                previous = lptiyu_settings(lp['settings'])
                member = _active_lptiyu_member(lp['members'])
                try:
                    _check_lptiyu_limit_member(payload, member.get('id', ''))
                    settings = lptiyu_settings(payload, previous=previous)
                except ValueError as exc:
                    return {'ok': False, 'message': str(exc)}
                lp['settings'] = dataclasses.asdict(settings)
                term_limit = lp['settings'].pop('term_run_limit')
                if member and 'term_run_limit' in payload:
                    member['term_run_limit'] = term_limit
                lp['schedule'] = '自动跑步：' + ('开启（演示）' if lp['settings']['enabled'] else '关闭')
                lp['renewal']['auto'] = bool(lp['settings']['auto_renew'])
                lp['renewal']['interval_min'] = int(lp['settings']['renew_interval_min'])
                lp['renewal']['lead_min'] = int(lp['settings']['renew_lead_min'])
                lo, hi = lptiyu_settings(lp['settings']).pace_range()
                lp['pace_range'] = {'lo': lo, 'hi': hi}
                selected = str(lp['settings'].get('zone_id') or '')
                zone = next((item for item in lp['zones'] if item['id'] == selected), None)
                lp['zone'] = {'id': selected, 'name': zone['name'] if zone else '',
                              'tuning': {'direction': str(payload.get('zone_direction') or 'auto'),
                                         'lane_m': float(payload.get('zone_lane_m') or 0.0),
                                         'anchor_m': float(payload.get('zone_anchor_m') or 0.0),
                                         'start_deg': 0.0},
                              'summary': None}
            elif action == 'lptiyu_term_count':
                member_id = self._data['lptiyu']['members']['active']
                if not member_id or payload.get('member_id') != member_id:
                    return {'ok': False, 'message': '请确认当前乐跑成员后再查询学期跑步次数。'}
                self._demo_term_checked_at[member_id] = dt.datetime.now().isoformat(timespec='seconds')
                return {'ok': True, 'message': '已刷新本学期有效跑步次数（演示）'}
            elif action == 'lptiyu_run':
                lp = self._data['lptiyu']
                lp.update(state='signed', message="今日跑步已完成 · 2.98km · 配速 4'02\"/km（演示）",
                          busy=False, today_done=1, has_token=True)
                lp['last'] = {'date': dt.date.today().isoformat(), 'distance': '2.98km',
                              'pace': "4'02\"", 'zone': lp['zone']['name'] or '第二运动场'}
                self._data['logs']['lptiyu'] += f'{dt.datetime.now().isoformat(timespec="seconds")} [signed] {lp["message"]}\n'
            elif action == 'lptiyu_dry':
                lp = self._data['lptiyu']
                lp.update(state='checked', message='全链验证通过，未提交（演示）', busy=False)
            elif action == 'lptiyu_sync':
                self._data['lptiyu'].update(has_token=True, token_age_hours=0.0,
                                            message='已同步研究库的最新凭证（演示）')
            elif action == 'lptiyu_open_official':
                return {'ok': True, 'message': '演示：正式桌面端会请求微信打开「数体智慧体育」。'}
            elif action == 'lptiyu_diagnose':
                return {'ok': True, 'message': '演示：会生成 youziauth-采集诊断.md。'}
            elif action == 'lptiyu_export_samples':
                return {'ok': True, 'message': '演示：会导出 youziauth-轨迹样本.md。'}
            elif action == 'lptiyu_cert_install':
                self._data['lptiyu']['capture'].update(cert_installed=True,
                                                       fingerprint='DEMO0000000000')
                return {'ok': True, 'message': '演示：证书会装进当前用户的受信任根。'}
            elif action == 'lptiyu_cert_remove':
                self._data['lptiyu']['capture'].update(cert_installed=False,
                                                       fingerprint='')
                return {'ok': True, 'message': '演示：证书已卸载。'}
            elif action in ('lptiyu_capture', 'lptiyu_capture_add'):
                lp = self._data['lptiyu']
                if not lp['capture']['cert_installed']:
                    return {'ok': False, 'message': '请先安装采集证书。'}
                lp['capture'].update(state='waiting', remaining_s=300,
                                     message='等待小程序登录（演示）')
                lp.update(state='capturing', message='等待小程序登录（演示）')
                if action == 'lptiyu_capture_add':
                    return {'ok': True, 'message': '演示：抓到后自动归档并切换到新成员。'}
                return {'ok': True, 'message': '开始采集（演示）'}
            elif action == 'lptiyu_capture_stop':
                lp = self._data['lptiyu']
                lp['capture'].update(state='idle', remaining_s=0, message='已停止采集')
                lp.update(state='idle', message='已停止采集（演示）')
                return {'ok': True, 'message': '已停止采集（演示）'}
            elif action == 'lptiyu_recover_network':
                lp = self._data['lptiyu']
                if lp['capture']['state'] == 'waiting':
                    lp['capture'].update(state='idle', remaining_s=0, message='已停止采集（演示）')
                    lp.update(state='idle', message='已停止采集（演示）', busy=False)
                return {'ok': True, 'message': '演示：可恢复乐跑旧版留下的代理设置。'}
            elif action == 'lptiyu_member_import':
                return {'ok': True, 'message': '演示：会解密凭证文件并自动入档为新成员。'}
            elif action in ('lptiyu_member_switch', 'lptiyu_member_rename',
                            'lptiyu_member_delete'):
                members = self._data['lptiyu'].setdefault(
                    'members', {'error': '', 'max': MAX_MEMBERS, 'active': '', 'items': []})
                member_id = str((payload or {}).get('id') or '')
                if action == 'lptiyu_member_switch':
                    for item in members['items']:
                        item['active'] = item['id'] == member_id
                    members['active'] = member_id
                    target = next((item for item in members['items']
                                   if item['id'] == member_id), None)
                    return {'ok': True,
                            'message': f"已切换到「{(target or {}).get('name', member_id)}」（演示）"}
                if action == 'lptiyu_member_rename':
                    name = str((payload or {}).get('name') or '').strip() or '演示成员'
                    for item in members['items']:
                        if item['id'] == member_id:
                            item['name'] = name
                    return {'ok': True, 'message': f'已改名为「{name}」（演示）'}
                members['items'] = [item for item in members['items']
                                    if item['id'] != member_id]
                if members['active'] == member_id:
                    members['active'] = members['items'][0]['id'] if members['items'] else ''
                    for item in members['items']:
                        item['active'] = item['id'] == members['active']
                return {'ok': True, 'message': '已删除该成员（演示）'}
            elif action == 'lptiyu_zones':
                lp = self._data['lptiyu']
                for index, zone in enumerate(lp['zones']):
                    if not zone['points']:
                        lp['zones'][index] = dict(zone, points=4)
                lp.update(state='zones', message='已同步 3 个跑区的点位（演示）')
                self._data['logs']['lptiyu'] += (
                    f'{dt.datetime.now().isoformat(timespec="seconds")} [zones] 已同步跑区点位（演示）\n')
            elif action == 'lptiyu_zone_apply':
                lp = self._data['lptiyu']
                selected = str(lp['settings'].get('zone_id') or '')
                zone = next((item for item in lp['zones'] if item['id'] == selected), None)
                name = (zone or {}).get('name') or selected
                lp['zone'] = dict(lp['zone'], id=selected, name=name)
                message = f'已切到 {name}（演示）'
                lp.update(state='zones', message=message)
                self._data['logs']['lptiyu'] += (
                    f'{dt.datetime.now().isoformat(timespec="seconds")} [zones] {message}\n')
                return {'ok': True, 'message': message}
            elif action == 'lptiyu_renew':
                lp = self._data['lptiyu']
                lp.update(has_token=True, message='已确认凭证可用（演示）')
                lp['renewal'].update(state='ok', message='凭证可用', failures=0,
                                     last_success=dt.datetime.now().isoformat(timespec='seconds'),
                                     next_due=(dt.datetime.now()+dt.timedelta(
                                         minutes=lp['renewal'].get('interval_min') or 180))
                                     .isoformat(timespec='seconds'))
                self._data['logs']['lptiyu'] += (
                    f'{dt.datetime.now().isoformat(timespec="seconds")} [ok] 凭证可用（演示）\n')
            elif action in ('lptiyu_cancel',):
                self._data['lptiyu'].update(busy=False, state='idle', message='已取消当前操作（演示）')
            elif action in ('account_add', 'account_switch', 'account_rename', 'account_delete'):
                return self._preview_account(action, payload)
            elif action in ('hide', 'quit'):
                self._window_action(action)
            elif action not in ('dorm_cancel', 'location_settings'):
                return {'ok':False, 'message':'不支持的操作'}
            return {'ok':True, 'message':'演示操作完成，未访问学校服务或修改真实设置'}
        except (ValueError, TypeError):
            return {'ok':False, 'message':'请检查账号、时间和间隔，结束时间须晚于开始时间。'}

    def _preview_account(self, action, payload):
        """演示账号：只改内存里这一份快照，不碰任何真实档案、凭据或目录。"""
        accounts = self._data['accounts']
        items = accounts['items']
        active = next((item for item in items if item['active']), None)
        if action == 'account_add':
            if len(items) >= accounts['max']:
                return {'ok': False, 'message': f"演示：最多 {accounts['max']} 个账号。"}
            clean = dorm_points.clean_name(payload.get('name')) or f'演示账号{len(items)+1}'
            for item in items:
                item['active'] = False
            items.append({'id': f'demo{len(items)+1}', 'name': clean, 'active': True,
                          'has_idm_credentials': False, 'idm_username': '', 'missing': False,
                          'enabled': False, 'state': 'idle', 'message': '尚未查询今日任务',
                          'busy': False, 'signed_today': False})
            accounts['active'] = items[-1]['id']
            return {'ok': True, 'message': f'演示：已新建账号「{clean}」，未写入任何本机数据。'}
        if action == 'account_switch':
            target = next((item for item in items if item['id'] == payload.get('id')), None)
            if target is None:
                return {'ok': False, 'message': '演示：找不到这个账号。'}
            for item in items:
                item['active'] = item is target
            accounts['active'] = target['id']
            # 演示也要自洽：学号、「已保存凭据」和登录态都跟着换人，否则切换后界面还在说上一个账号。
            self._data['dorm']['has_idm_credentials'] = target['has_idm_credentials']
            self._data['dorm']['idm_username'] = target['idm_username']
            self._data['dorm']['has_session'] = target['has_session']
            return {'ok': True, 'message': f"演示：已切换到账号「{target['name']}」。"
                                           '未读取或写入真实档案。'}
        if action == 'account_rename':
            target = next((item for item in items if item['id'] == payload.get('id')), None)
            if target is None:
                return {'ok': False, 'message': '演示：找不到这个账号。'}
            clean = dorm_points.clean_name(payload.get('name'))
            if not clean:
                return {'ok': False, 'message': '演示：账号名称不能为空。'}
            target['name'] = clean
            return {'ok': True, 'message': f'演示：账号已重命名为「{clean}」。'}
        if payload.get('confirmed') is not True:
            return {'ok': False, 'message': '演示：请先确认删除该账号。'}
        if len(items) <= 1:
            return {'ok': False, 'message': '演示：至少保留一个账号。'}
        target = next((item for item in items if item['id'] == payload.get('id')), None)
        if target is None:
            return {'ok': False, 'message': '演示：找不到这个账号。'}
        remaining = [item for item in items if item is not target]
        if not any(item['active'] for item in remaining):
            remaining[0]['active'] = True          # 删掉的是活动账号：顶上一个，且只能有一个
        items.clear()
        items.extend(remaining)
        accounts['active'] = next(item['id'] for item in items if item['active'])
        return {'ok': True, 'message': f"演示：已删除账号「{target['name']}」，未删除任何真实数据。"}

    def _tick(self):
        pass

    def _close(self):
        pass
