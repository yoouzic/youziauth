# 学工平台查寝打卡适配（2026-12-29）

## 结论

可以适配。学校把查寝打卡从旧的 `of.swu.edu.cn` fighter 表单迁到了学工平台的
`ehallxgdt.swu.edu.cn/xsfwdt/sys/swmcqdkappswu/*default/index.do`。新系统仍是
“统一认证 + 今日查寝”的流程，但登录态、接口和坐标系都换了，旧适配不能直接复用：

- 登录态由 fighter token 变为学校 CAS 会话；登录平台后应用还有自己的 `JSESSIONID`。
- 移动接口带站点动态防护，必须在真实浏览器页面内调用，纯 HTTP 或页面外的
  `context.request` 会被 HTTP 412/400 拦住。
- 打卡点和提交坐标是百度坐标（BD09），旧表单使用的是 GCJ02。

程序已完成适配：`ehall_login.py` 负责无窗口登录与保存会话，`ehall_api.py` 负责
查询、坐标校验和提交映射，`dorm_panel.py` 的默认打卡接口已切到 `EhallApi`。

## 登录链

```text
ehall 应用
  -> https://uaaap.swu.edu.cn/cas/login?service=...
  -> 点击“统一认证登录”（页面自带的 _goLogin，追加 federalEnable=true）
  -> https://idm.swu.edu.cn/am/UI/Login（4 位图片验证码）
  -> IDM OAuth code 回到 uaaap CAS
  -> CAS 给 ehall 应用签发票据，应用设置自己的 JSESSIONID
```

实测注意点：

1. 必须用 `dorm_login.owned_browser`（普通 Chrome + CDP + headless 伪装），不能直接用
   `playwright.chromium.launch` 探测该站点。普通 launch 会被动态防护判成自动化，
   子资源和登录跳转出现 400/412，或卡在 “CAS is Unavailable”。
2. IDM 密码仍由 `idm_login` 走纯 HTTP 提交，以绕开 WAF 对脚本 POST 的拦截；成功
   `X-AuthErrorCode=0` 后把 IDM cookie 移植进浏览器时，要**保留 uaaap 的 CAS 会话
   cookie**，否则 CAS 无法消费 IDM 返回的 code。
3. 会话保存为账号加密记录中的 `ehall-session-v1:<学号>` token + 学校 cookie；旧版
   fighter token 会被 `EhallApi` 判为需要重新登录，不会误当成新平台会话。
4. 页面读取到身份后还要让应用收尾约 2 秒再关闭浏览器；过早关闭可能只保存到不完整
   的 `JSESSIONID`，表现为下一次接口调用立刻“登录失效”。

## 接口

两个接口都在应用所在的同源页面中，以表单 `data=<URL 编码的 JSON>` POST：

```text
POST /xsfwdt/sys/swmcqdkappswu/MobileJrqdController/getKqInfo.do
POST /xsfwdt/sys/swmcqdkappswu/MobileJrqdController/addKqInfo.do
```

动态防护脚本会给浏览器内的每次请求追加临时的 `ZUY2FAwZ=` 查询参数；该值每次不同，
不能从静态脚本复制或提前生成。因此适配器每次都先打开页面，再在页面内 `fetch`
这两个接口。

`getKqInfo.do` 的 `data`：

| 字段 | 用途 |
|---|---|
| `CONFIG_INFO.DKKSSJ` / `DKJSSJ` | 今日可打卡时段的开始/结束 |
| `CONFIG_INFO.IN_TIME` | 服务端当前是否允许打卡 |
| `DD_LIST[].DDDM` | 打卡点编号，提交时要原样带回 |
| `DD_LIST[].QDDD` | 打卡点名称 |
| `DD_LIST[].JDZB` / `WDZB` | 打卡点经度/纬度（BD09） |
| `DD_LIST[].YXFW` | 允许范围（米） |
| `QD_INFO.HAS_QD` | 今日是否已打卡（`1` 为已打卡） |
| `QD_INFO.DKSJ` | 打卡时间 |

`addKqInfo.do` 的请求体由 `jrqd.js` 固定为：

```json
{"DDDM": "打卡点编号", "QDDZ": "打卡地点文字", "JDZB": 106.43, "WDZB": 29.82}
```

适配器提交的 `QDDZ` 优先使用定位对象里的地址，没有地址时使用打卡点名称；服务端是否
校验这一字段尚未用真实未打卡状态验证。`JDZB` / `WDZB` 则在本地先检查是否落在任一
`DD_LIST` 点的 `YXFW` 米范围内，通过后才发送。

## 坐标

平台发布和接受的坐标是 BD09。`dorm_location` 现有链路是：

```text
Windows 原始 WGS84 -> GCJ02（validate_position）
                    -> BD09（gcj02_to_bd09，提交时）
```

任务里的 `Task.latitude/longitude` 仍保存 GCJ02，供现有地图选择器换算成 WGS84 画
基准点；`Task.points` 保留每个打卡点的原始 BD09、名称、编号和范围。用已保存的
“李园一舍”WGS84 样本换算得到的 BD09 与平台发布的打卡点相差约二三十米，且与平台
自己的历史打卡坐标处在同一坐标框。

## 验证记录

- 真实账号（临时账号目录）完成了无窗口统一认证登录、`getKqInfo` 查询和本地范围校验；
  当日已经打卡时返回 `HAS_QD=1`。
- 真实账号登录后重新加载页面，接口可正常返回；直接 `curl` / `context.request` /
  非页面 `fetch` 则返回 412，说明必须走页面内请求。
- 提交接口按 `jrqd.js` 的参数实现；因为验证当天已经打卡，没有在真实账号上发送
  `addKqInfo.do`。正式使用后的第一次真实提交应再核对学校页面上的记录。

相关单元测试见 `tests/test_ehall_api.py` 和 `tests/test_ehall_login.py`，覆盖任务映射、
已打卡日期判断、坐标换算、范围拒绝、提交参数、登录响应分类、cookie 过滤和控制器接线。

## 自动登录额度

自动登录额度只统计真正到达学校认证/凭据提交阶段的尝试：

- 网络中断、打卡页面未能加载、未能进入统一认证登录页、用户取消等失败不扣次数；
  其中网络错误会按较短间隔（`TRANSIENT_RETRY_SECONDS`）继续尝试，并在额度未满时
  随时恢复自动登录。
- 已经进入 IDM 表单后出现的学校侧拒绝（账号密码错误、验证码错误、账号受控等）会计入
  每账号 3 次、整机 6 次的上限；达到上限后暂停自动重试并提示人工登录。
- 学校接受凭据并成功保存会话的登录同样计入一次学校侧尝试。

这样，网络故障恢复后可以自动继续打卡；学校明确拒绝时才按设计停下来，避免反复提交
凭据撞上学校的锁定策略。

## 登录身份校验

学工平台页面在会话尚未稳定时，可能把 `window.pageMeta.params.userId` 暴露为字符串
`"null"`（或 `undefined`）。它在 JavaScript 里为真，但不能当作学号。`ehall_login` 与
`EhallApi` 共用的 `clean_identity()` 会忽略 `null`、`undefined`、`none`、`nan`、`0`
等占位值并继续等待真实学号；保存会话前还会再次校验，无法确认时按网络错误重试，不再写出
`ehall-session-v1:null` 这类无效会话。

## 使用提示

- 升级后旧的 fighter 登录态不能复用，需要点一次「登录 / 重新登录」；保存过统一认证
  凭据的账号也可以在检查时段内由程序自动完成新平台登录。
- 每次查询或提交都会启动一个无窗口的临时 Chrome，以便让页面脚本完成动态签名；因此
  接口调用会比旧的纯 HTTP 方式慢几秒，但不需要用户操作。
- 学工平台当前公布的打卡时段是 21:00–23:30（具体以当天接口为准）。程序默认的自动
  检查时段仍是 21:00–23:15，可与学校时段保持一致，也可自行调整。
- 第一次在新平台提交后，请在学校页面核对打卡记录和定位结果；如果学校修改了
  `addKqInfo.do` 的参数或校验规则，再按新页面调整。
