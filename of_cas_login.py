"""西南大学统一认证**新版**登录页（`of.swu.edu.cn/cas/login`）的识别与静默登录。

为什么会有这个模块（2026-12-02 实机根因）
----------------------------------------
旧的登录链路是三段式跳转：

    of.swu.edu.cn/cas/login  →  uaaap.swu.edu.cn/cas/login（推荐登录三选一）
                             →  idm.swu.edu.cn/am/UI/Login（账号密码表单）

学校的 `uaaap` 是 OAuth2 授权服务，`of.swu.edu.cn` 以 `client_id=cas6` +
`redirect_uri=.../cas/oauth/callback/SWU_CAS2_FEDERAL` 去换 code。12-02 起
这条路返回的是 uaaap 自己的错误页「**未认证授权的服务**」—— 也就是那个 client
不再被授权了。表现就是自动打卡每次都卡在登录阶段（`not_on_idm_form`），
人工打开登录窗口也只会看到那张错误页。

现在 `of.swu.edu.cn/cas/login` **自己就是账号密码表单页**了（新前端，
`#loginForm` + `#loginName` + `#loginPassword` + 图形验证码/滑块），不再需要
经过 uaaap 与 idm。所以正确的做法是：把它当作普通登录页直接填表提交，
和真人在浏览器里点「登录」完全一样。

页面协议（实测，见 .scratch/probe/）
------------------------------------
    GET  /cas/login?service=S            200  表单页 + 隐藏 `execution`
    GET  /cas/init?casFlowToken=&service=S
                                         200  JSON：{casFlowToken, isShowAlidatorCode,
                                                    captchaType, zhdl/yzmdl/smdl/federal,
                                                    tenant, client[]}
    POST /cas/login?service=S            302  → S?ticket=ST-...（成功）
                                         200/401 → 重新给表单，`#errmsg` 写明原因

表单字段：`loginName`、`loginPassword`（**页面 JS 用 RSA 加密**，调用方只填明文）、
`captcha`、`tenantId`、`execution`、`_eventId=submitCustom`、`login_type=username`、
`casFlowToken`、`bindView`、`geolocation`、`CaptchaRequestID`、`CaptchaRequestDATA`。

★ 只做「填表 + 点登录」，不自己拼 POST
--------------------------------------
密码的 RSA 加密、`casFlowToken` 回填、验证码弹层都是页面 JS 在做。用
``page.fill`` + 真点击，等价于真人操作，既不会漏字段也不会做出与真人不同的请求。
（旧 idm 那条路之所以要纯 HTTP 提交，是因为瑞数 WAF 会拦浏览器里的 POST；
这条新链路没有那层拦截 —— 实测浏览器提交能正常拿到服务端的 401/302。）

对外接口
--------
    on_of_cas_form(page)        当前页面是不是新版登录表单页
    captcha_required(page)      页面是否要求验证码（图形或滑块）
    submit_credentials(...)     填表并点登录，返回 SubmitResult
    JS_FIELD_IDS                表单元素 id，供 form_in_use 之类的探测复用
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from urllib.parse import urlsplit

OF_HOST = 'of.swu.edu.cn'
OF_LOGIN_PATH = '/cas/login'

SEL_USERNAME = '#loginName'
SEL_PASSWORD = '#loginPassword'
SEL_SUBMIT = '.login-btn'
SEL_ERROR = '#errmsg'
SEL_FLOW = '#casFlowToken'
SEL_CAPTCHA_FLAG = '#isShowAlidatorCode'
SEL_CAPTCHA_TYPE = '#captchaType'

# 页面上代表「人已经在输入」的字段 id（form_in_use 用）
JS_FIELD_IDS = ('loginName', 'loginPassword', 'captcha')


@dataclass
class SubmitResult:
    """一次填表提交的结果。"""

    ok: bool = False
    reason: str = ''            # ok=True 时为 'submitted'；否则见 failure reasons
    detail: str = ''            # 受控文案，可直接写日志
    message: str = ''           # 服务端在页面上给出的原文（截断），用于人工排查


def _url_parts(page):
    try:
        return urlsplit(page.url)
    except Exception:  # noqa: BLE001
        return None


def on_of_cas_form(page, wait_ms: int = 0) -> bool:
    """当前页面是否为新版统一认证登录表单页。

    `wait_ms > 0` 时先等表单渲染 —— 页面 JS 拉完 `/cas/init` 才会 `$("#body").show()`，
    直接 count() 可能撞在渲染前的空窗上。
    """
    parts = _url_parts(page)
    if parts is None or parts.scheme != 'https' or parts.hostname != OF_HOST:
        return False
    if not (parts.path or '').startswith(OF_LOGIN_PATH):
        return False
    try:
        if wait_ms > 0:
            page.wait_for_selector(SEL_USERNAME, timeout=wait_ms, state='attached')
        return page.locator(SEL_USERNAME).count() > 0 and page.locator(SEL_PASSWORD).count() > 0
    except Exception:  # noqa: BLE001
        return False


def left_of_login(page) -> bool:
    """页面是否已经不在登录地址上（= 提交被服务端接受，正在走跳转）。"""
    parts = _url_parts(page)
    if parts is None:
        return False
    return not (parts.scheme == 'https' and parts.hostname == OF_HOST
                and (parts.path or '').startswith(OF_LOGIN_PATH))


def read_captcha_policy(page) -> dict:
    """读页面当前的验证码策略（页面 JS 从 `/cas/init` 回填的隐藏字段）。"""
    try:
        return page.evaluate(
            """() => ({
                required: (document.querySelector('#isShowAlidatorCode') || {}).value === 'true',
                type: ((document.querySelector('#captchaType') || {}).value || ''),
                flow: ((document.querySelector('#casFlowToken') || {}).value || ''),
            })"""
        )
    except Exception:  # noqa: BLE001
        return {'required': False, 'type': '', 'flow': ''}


def captcha_required(page) -> bool:
    return bool(read_captcha_policy(page).get('required'))


def _read_error(page) -> str:
    try:
        text = page.eval_on_selector(SEL_ERROR, 'element => element.innerText') or ''
    except Exception:  # noqa: BLE001
        return ''
    return str(text).strip()[:120]


def _classify(message: str) -> str:
    """把服务端文案归类，决定还要不要重试。"""
    if not message:
        return 'unknown'
    if '验证码' in message:
        return 'captcha_wrong'
    if '密码' in message or '账号' in message or '用户名' in message:
        return 'bad_credentials'
    if '锁定' in message or '冻结' in message:
        return 'locked'
    return 'unknown'


def submit_credentials(page, username: str, password: str, cancel=None,
                       timeout: float = 25.0, log=None) -> SubmitResult:
    """在已打开的新版登录页填账号密码并点「登录」。

    账号密码以**明文**填进去：RSA 加密由页面自己的 `encrypt()` 在点击时完成，
    这样提交出去的报文与真人操作逐字节一致。

    返回 SubmitResult：
        ok=True                     服务端已接受，浏览器正在跳转（token 由上层 capture 捕获）
        reason='not_on_form'        当前不在登录表单页
        reason='captcha_required'   这次会话要求验证码，静默登录做不到，应交回人工
        reason='bad_credentials'    服务端明确说账号或密码错（**重试无意义**）
        reason='rejected'           其它被拒（文案读不出/未知）
        reason='timeout'            点完登录一直停在登录页又没有文案
    """
    def _log(message: str) -> None:
        if log:
            log(message)

    if not on_of_cas_form(page, wait_ms=8000):
        return SubmitResult(reason='not_on_form', detail='当前页面不是新版登录表单页')

    policy = read_captcha_policy(page)
    if policy.get('required'):
        return SubmitResult(
            reason='captcha_required',
            detail=f"本次会话要求验证码（type={policy.get('type') or 'default'}），静默登录无法完成",
        )

    check = getattr(cancel, 'is_set', None)
    if callable(check) and check():
        return SubmitResult(reason='cancelled')

    try:
        page.fill(SEL_USERNAME, username)
        page.fill(SEL_PASSWORD, password)
        page.wait_for_timeout(120)          # 与真人输入后的停顿相当，别贴太近
        page.click(SEL_SUBMIT)
    except Exception as exc:  # noqa: BLE001
        return SubmitResult(reason='not_on_form', detail=f'填写登录表单失败: {type(exc).__name__}')

    deadline = time.monotonic() + max(1.0, timeout)
    while time.monotonic() < deadline:
        if callable(check) and check():
            return SubmitResult(reason='cancelled')
        if left_of_login(page):
            _log('新版登录页：服务端已接受，浏览器正在走后续跳转')
            return SubmitResult(ok=True, reason='submitted', detail='登录被接受，正在跳转')

        message = _read_error(page)
        if message:
            kind = _classify(message)
            _log(f'新版登录页：服务端拒绝（{kind}）：{message}')
            return SubmitResult(reason=kind, detail='服务端拒绝了这次登录', message=message)
        page.wait_for_timeout(200)

    return SubmitResult(reason='timeout', detail='点击登录后页面没有变化')