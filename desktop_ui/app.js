'use strict';
const $ = id => document.getElementById(id);
const titles = {overview:'今日概览',network:'校园网',dorm:'寝室打卡',lptiyu:'乐跑',records:'运行记录',updates:'软件更新'};
let state = null, logType = 'network', pending = false, refreshTask = null, epoch = 0, syncedEpoch = -1, timer, proxyIgnored = false;
const interruptPending = new Set();
const dirty = {network:false, dorm:false, lptiyu:false};
const revisions = {network:0, dorm:0, lptiyu:0};
let sourceDirty = false, sourceRevision = 0;
let api, pollTimer=null, hiddenInTray=false, idlePoll=false;
let mapState = null;
let mapDrag = null, mapSuppressPick = false, mapNameFor = null, accountNameFor = null, memberNameFor = null;
let lpMemberShown = null, lpMemberFlip = false;   // 主卡成员标记: 换人时闪一下
let termLimitDraft = null;
let termCountKey = '', termCountRequest = '';
const MAP_TILE = 256, MAP_MIN_ZOOM = 13, MAP_MAX_ZOOM = 19;
const MAP_TILE_TRIES = 3, MAP_TILE_BACKOFF = [1200, 4000];  // ms before each retry of one tile
const MAP_TILE_STALL = 8000;   // ms with nothing drawn before the next provider takes the frame

/* 运行记录的滚动位置 --------------------------------------------------------------------------
   日志是升序的（最旧在上），但人点开它多半是想看「刚才那一下为什么失败」，也就是最后几行。
   所以打开、切标签、点刷新都落在最新一行；已经手动上滚翻旧记录时不再打断，只在角上累计
   「N 条新记录」。status 行是每分钟一次的例行检测，不吵醒这个计数。 */
// 边界要写死：\s+\w+ 这种「量词接量词」在只有一个空格时会让 \s+ 把空格吃光，永远匹配不上。
const LOG_STATUS_LINE = /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} +\w+ current auth status:/;
const logView = {showNewest:false, stick:true, unread:0, upto:0};

/* 运行记录的显示整理 --------------------------------------------------------------------------
   两份日志都是排障用的原始记录，原样铺在页面上就是一屏「每隔半小时一句、句句相同」。所以这里只
   整理**显示**：按天分段（日期只写一次）、把机器话换成用户看得懂的短句、连续相同的记录合成一条。
   **不做跨天合并** —— 并成「连续 N 天」看着简洁，但哪天不一样就看不出来了，而「哪天不一样」
   正是这份记录要回答的事。解析不出来的行原样保留；history.log 与 agent.log 本身都不动。 */
const WEEKDAYS = ['周日','周一','周二','周三','周四','周五','周六'];
function dayTitle(year, month, day){
  return `${Number(month)}月${Number(day)}日 `
    + WEEKDAYS[new Date(Number(year), Number(month) - 1, Number(day)).getDay()];
}
// 同一天的行归成一段，看不懂的行原样插在流里，不猜也不丢。
function groupByDay(text, parse){
  const blocks = [];
  for(const line of String(text || '').split('\n')){
    if(!line.trim()) continue;
    const record = parse(line);
    if(!record){blocks.push({raw:line}); continue;}
    const last = blocks[blocks.length - 1];
    if(last && last.entries && last.day === record.day) last.entries.push(record);
    else blocks.push({day:record.day, title:record.title, entries:[record]});
  }
  return blocks;
}

/* 寝室打卡：history.log 一行一次检查，写成「时间 [内部状态] 文案 · 诊断」。 */
const DORM_LINE = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\s+\[([^\]]*)\]\s*(.*)$/;
// 当天已经打过卡，这一次只是例行复查：它只重复上一条已经说过的事。
const DORM_ROUTINE = '今日打卡已完成，当天不再重复检查';
// 后端文案里最啰嗦的一句，换成用户看得懂的两个字。
const DORM_SHORT = {'服务器已确认今日任务完成':'打卡完成', [DORM_ROUTINE]:'今日已完成'};
function dormRecord(line){
  const m = DORM_LINE.exec(line.trim());
  if(!m) return null;
  const body = m[7] || '', cut = body.lastIndexOf(' · ');
  // 连文案都没有的行读不出「发生了什么」，按读不动处理：原样显示，别把内部状态名当说明给出
  // （正常写入的 history.log 不会只有状态没有文案）。
  if(!body) return null;
  return {
    day:`${m[1]}-${m[2]}-${m[3]}`, title:dayTitle(m[1], m[2], m[3]),
    time:`${m[4]}:${m[5]}`, state:m[6],
    message:cut === -1 ? body : body.slice(0, cut),
    detail:cut === -1 ? '' : body.slice(cut + 3),
  };
}
function dormRecordText(record){
  const label = DORM_SHORT[record.message] || record.message || record.state || '检查';
  const text = record.detail ? label + ' · ' + record.detail : label;
  // 1.8.28–1.8.31 的旧记录把计数段写成了「连续第 连续第 N 次」（生产端已修）。历史文件不动，
  // 显示时收掉重复的前缀，免得同一页里新旧两种写法并排。
  return text.replace(/连续第\s+连续第\s+/g, '连续第 ');
}
function compactDormLog(text){
  const lines = [];
  for(const block of groupByDay(text, dormRecord)){
    if(!block.entries){lines.push(block.raw); continue;}
    // 这一天真的打上卡了，才轮得到那句例行复查被丢掉。
    const done = block.entries.some(record => record.state === 'signed' && record.message !== DORM_ROUTINE);
    lines.push(block.title);
    for(const record of block.entries){
      if(done && record.message === DORM_ROUTINE) continue;
      // 寝室打卡重复几次就是几次（几点失败过本身是证据），这里不合并。
      lines.push('  ' + record.time + '  ' + dormRecordText(record));
    }
  }
  return lines.join('\n');
}

/* 乐跑：history.log 与寝室打卡同一行格式。和另外两个模块一样把噪音折起来：
   例行探活（凭证可用）一天只占一行、标出次数与最后一次时间；连续相同的记录合并。
   换号、需要人动手、链路故障、跑步结果这些真正发生过的事原样保留。 */
const LPTIYU_ROUTINE = new Set(['凭证可用', '尚未开始今天的跑步']);
function compactLptiyuLog(text){
  const lines = [];
  for(const block of groupByDay(text, dormRecord)){
    if(!block.entries){lines.push(block.raw); continue;}
    const runs = [];
    const routine = new Map();          // 例行动作可能隔几小时来一次, 按文案归并
    for(const record of block.entries){
      const rendered = dormRecordText(record);
      // 默认状态不是记录: 旧版本每次造控制器都写一行, 折叠成「×99」也还是噪音。
      if(record.state === 'idle' && record.message === '尚未开始今天的跑步') continue;
      if(LPTIYU_ROUTINE.has(record.message)){
        const seen = routine.get(rendered);
        if(seen){seen.count++; seen.until = record.time; continue;}
        const run = {time:record.time, until:record.time, text:rendered, count:1};
        routine.set(rendered, run);
        runs.push(run);
        continue;
      }
      const last = runs[runs.length - 1];
      if(last && last.text === rendered){last.count++; last.until = record.time; continue;}
      runs.push({time:record.time, until:record.time, text:rendered, count:1});
    }
    lines.push(block.title);
    for(const run of runs){
      lines.push('  ' + run.time + '  ' + run.text
        + (run.count > 1 ? `（×${run.count}，至 ${run.until}）` : ''));
    }
  }
  return lines.join('\n');
}

/* 校园网：agent.log 是英文机器话（「时间 级别 消息」）。心跳和例行检测占了绝大多数篇幅，句句
   一模一样，所以除了按天分段，还把已知消息换成短句、把连续相同的一条合成「（×N，至 HH:MM）」。
   不认识的句子原样保留，只去掉时间戳和级别里的信息量最低的部分。 */
const NET_LINE = /^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):\d{2}\s+([A-Z]+)\s+(.*)$/;
// 非 INFO 的级别要在显示里留下痕迹，否则一句普通的「失败」和一次崩溃看起来一样。
const NET_LEVEL = {WARNING:'警告', ERROR:'错误', CRITICAL:'严重'};
// 自动更新的状态词，与更新页、auto_update.STATES 同一套。
const NET_UPDATE_STATE = {idle:'等待检查', checking:'正在检查', downloading:'正在后台下载',
  verifying:'正在校验', ready:'准备安装', up_to_date:'已是最新', installing:'正在安装',
  installed:'已更新完成', error:'更新未完成', launching:'正在安装', launched:'已更新完成'};
function updateRecoveryLabel(state,detail){
  if(state==='installing'&&detail==='installer recovery pending')return '正在确认程序启动';
  if(state==='installed'&&detail==='reboot required')return '等待重启';
  if(state==='installed'&&detail==='tray deferred')return '等待登录启动托盘';
  return '';
}
// 例行行：心跳与「已认证」的例行检测。它们每分钟/每半小时来一条，不该把人从旧记录里叫回来。
const LOG_ROUTINE_LINE = /^\d{2}:\d{2}\s+(?:后台检查正常|例行检测：已认证)(?:（×\d+，至 \d{2}:\d{2}）)?$/;
// 乐跑自己的例行行：探活成功一天出现好几次，不该把人从旧记录里叫回来。
const LPTIYU_ROUTINE_LINE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\s+\[(?:ok|idle)\]\s+(?:凭证可用|尚未开始今天的跑步)/;
function netLabel(message){
  let m;
  if(message==='network connection changed; checking connectivity now')return '网络连接已变化，正在重新检测';
  // 心跳：句尾的「)」容忍缺失，日志被写了一半时也认得出。
  if(/^uplink is up; background check running \(every \d+s\)?$/.test(message)) return '后台检查正常';
  if((m = /^current auth status: (\S+)$/.exec(message))){
    if(m[1] === 'authenticated') return '例行检测：已认证';
    if(m[1] === 'unauthenticated') return '检测到未认证，准备重新认证';
    return '认证状态：' + m[1];
  }
  if(/^forcing a fresh login attempt$/.test(message)) return '开始重新认证';
  if(/^login succeeded: /.test(message)) return '认证成功';
  if((m = /^login failed: (.*)$/.exec(message))) return '认证失败：' + m[1];
  if((m = /^login attempt failed before server response: (.*)$/.exec(message))) return '认证请求未送达：' + m[1];
  if(/^portal reports an authenticated session but the uplink is down; leaving the session alone$/.test(message))
    return '学校会话仍有效，但外网不通，暂不处理';
  if((m = /^automatic update \((\w+)\): state=(\w+) current=(\S*) latest=(\S*)(?:\s+(.*))?$/.exec(message))){
    const version = (m[4] || m[3] || '').replace(/^v/, '');
    // 尾部通常是 detail=…；以后加了别的字段也照抄，不能因为多一个字段就退回整行原文。
    const tail = (m[5] || '').replace(/^detail=/, '');
    const recovery = updateRecoveryLabel(m[2],tail);
    return (m[1] === 'requested' ? '手动检查更新：' : '后台更新：')
      + (recovery || NET_UPDATE_STATE[m[2]] || m[2]) + (version ? '（v' + version + '）' : '')
      + (tail&&!recovery ? ' · ' + tail : '');
  }
  if((m = /^automatic update failed: (.*)$/.exec(message))) return '自动更新未完成（' + m[1] + '）';
  if((m = /^automatic update disabled: (.*)$/.exec(message))) return '自动更新未启用：' + m[1];
  if((m = /^update result recovery failed: (.*)$/.exec(message))) return '更新结果处理失败（' + m[1] + '）';
  if((m = /^periodic update check failed: (.*)$/.exec(message))) return '定时检查更新失败（' + m[1] + '）';
  if((m = /^network probe failed: (.*)$/.exec(message))) return '网络检测失败：' + m[1];
  // 「外网可通」是探测端点给的答案，不是门户给的：captive portal 常把探测域名放行，
  // 于是用户会看到「外网可通」和登录成功前后脚出现。这条日志就是解释它为什么去登录。
  if(/^uplink probe passed but the portal reports no campus session; authenticating anyway$/.test(message))
    return '探测显示外网可通，但门户说这台机器未认证，正在重新认证';
  if((m = /^campus session check failed: (.*)$/.exec(message))) return '校园网会话检查失败：' + m[1];
  if(/^manual retry requested; running a forced check now$/.test(message)) return '收到手动检测请求，立刻检查一轮';
  if((m = /^agent command channel failed: (.*)$/.exec(message))) return '界面通道异常：' + m[1];
  return '';
}
function netRecord(line){
  const m = NET_LINE.exec(line.trim());
  if(!m) return null;
  return {
    day:`${m[1]}-${m[2]}-${m[3]}`, title:dayTitle(m[1], m[2], m[3]),
    time:`${m[4]}:${m[5]}`, level:m[6], message:m[7] || '',
  };
}
function netRecordText(record){
  // 认不出来就原样给人看：这条日志本身就是排障材料，翻译不了也别丢。
  const text = netLabel(record.message) || record.message || record.level;
  return NET_LEVEL[record.level] ? NET_LEVEL[record.level] + ' ' + text : text;
}
function compactNetworkLog(text){
  const lines = [];
  for(const block of groupByDay(text, netRecord)){
    if(!block.entries){lines.push(block.raw); continue;}
    const runs = [];
    for(const record of block.entries){
      const line = netRecordText(record), last = runs[runs.length - 1];
      // 「前后相同」的那些只留一条：次数和最后一次的时刻写进括号，别的都省略。
      if(last && last.text === line){last.count++; last.until = record.time; continue;}
      runs.push({time:record.time, until:record.time, text:line, count:1});
    }
    if(!runs.length) continue;          // 一整天只剩默认状态, 就别留个空标题
    lines.push(block.title);
    for(const run of runs){
      lines.push('  ' + run.time + '  ' + run.text
        + (run.count > 1 ? `（×${run.count}，至 ${run.until}）` : ''));
    }
  }
  return lines.join('\n');
}

function logText(raw){
  if(logType === 'dorm')return compactDormLog(raw);
  if(logType === 'lptiyu')return compactLptiyuLog(raw);
  return compactNetworkLog(raw);
}
// 例行 status 行每分钟一条，不该被算成「新记录」。压缩后的心跳/例行检测行同样不算。
function isStatusLine(line){return LOG_STATUS_LINE.test(line) || LOG_ROUTINE_LINE.test(line)
  || LPTIYU_ROUTINE_LINE.test(line);}
// 用户眼里「一条记录」的数量：非空、且不是例行 status 的行。
function logTold(text){return text.split('\n').filter(line=>line.trim()&&!isStatusLine(line)).length;}
// 元素没有渲染出来（还没显示 / 测试桩）时按「在底部」处理：只有真正能滚动时才谈打断。
function logsAtEnd(el){
  if(!el || !('scrollTop' in el))return true;
  const height=Number(el.clientHeight)||0;
  if(!height)return true;
  return el.scrollHeight-(el.scrollTop+height)<=4;
}
function clearLogJump(){
  logView.unread=0;
  const badge=$('log-jump');
  if(badge)badge.hidden=true;
}
function scrollLogsToEnd(fast=false){
  const el=$('log-output');
  if(!el || !('scrollTop' in el))return;
  const to=el.scrollHeight;
  if(!fast && typeof el.scrollTo==='function')el.scrollTo({top:to,behavior:'smooth'});
  else el.scrollTop=to;
  // 平滑滚动期间 scroll 事件还没到，先把状态摆对：否则紧接着的一次快照会把「新记录」又数一遍。
  logView.stick=true;
  clearLogJump();
}
function placeLogJump(){
  const el=$('log-output'), jump=$('log-jump');
  if(!el || !jump || !jump.style)return;
  if(typeof el.getBoundingClientRect!=='function')return;
  jump.style.top=(el.getBoundingClientRect().bottom-46)+'px';
}
function showLogJump(){
  const jump=$('log-jump');
  if(!jump)return;
  $('log-jump-count').textContent=String(logView.unread);
  jump.hidden=false;   // 先让它可见，再算位置：定位只是锦上添花，不该挡住提示本身
  placeLogJump();
}
function applyLogView(el, text){
  // 内容没变就不要重写 textContent：整体替换文本会把滚动条弹回顶部，1.5 秒一次的快照足以
  // 让人永远读不完一段旧记录。
  const change=text!==el.textContent;
  if(change)el.textContent=text;
  // 追不追最新，只看用户此刻滚到哪（和显式的「切标签 / 点刷新」）。判断必须排在写回 stick
  // 之前，否则刚上滚的人会被当成「还在底部」被拽回去；「有未读」同理不能当成追底的理由，
  // 否则提示胶囊一出现，后面每次空刷新都会把正在读旧记录的人拽走。
  const shot=logView.showNewest;
  logView.showNewest=false;
  if(!('scrollTop' in el))return;
  const priorStick=logView.stick;
  const atEnd=logsAtEnd(el);
  const told=logTold(text);
  const follow=shot||priorStick||atEnd;
  // 先在「追底之前」结算：这时多出来的记录才是用户还没看到的。基线只在内容真的变了之后前进，
  // 所以 1.5 秒一次的心跳空转不会动它；日志被轮转、条数变少时基线跟着回退，下一次才不会把
  // 整段旧日志都当成新的。
  if(change&&!follow)logView.unread+=Math.max(0,told-logView.upto);
  logView.stick=follow;
  if(change)logView.upto=told;
  if(follow){
    el.scrollTop=el.scrollHeight;
    clearLogJump();
    return;
  }
  if(logView.unread)showLogJump();
}
function renderLogs(){
  if($('records').hidden)return;
  const raw=state?.logs?.[logType];
  if(typeof raw!=='string'||(raw===logView.raw&&!logView.showNewest))return;
  const text=logText(raw), el=$('log-output');
  logView.raw=raw;
  el.hidden=!text.trim();
  $('empty-records').hidden=!!text.trim();
  if(el.hidden){
    logView.unread=0;
    logView.stick=true;
    if($('log-jump'))$('log-jump').hidden=true;
    return;
  }
  applyLogView(el,text);
}
function openRecords(){
  logView.showNewest=true;
  logView.raw=null;
  clearLogJump();
  // Do not leave the previous tab's history under a different account or label.
  $('log-output').hidden=true;
  $('empty-records').hidden=true;
  if(state)state.logs={};
  if(!document.hidden&&!hiddenInTray)return refresh();
}
if($('log-output') && typeof $('log-output').addEventListener === 'function'){
  $('log-output').addEventListener('scroll',()=>{
    const atEnd=logsAtEnd($('log-output'));
    logView.stick=atEnd;
    if(atEnd)clearLogJump();
  });
}
if($('log-jump')){
  $('log-jump').onclick=()=>scrollLogsToEnd();
  window.addEventListener('resize',()=>{if(!$('log-jump').hidden)placeLogJump();});
}

function notify(message, error=false) {
  clearTimeout(timer);
  $('toast').textContent = message;
  $('toast').classList.toggle('error', error);
  $('toast').hidden = false;
  timer = setTimeout(() => {$('toast').hidden = true;}, error ? 7000 : 4200);
}
function navigate() {
  const page = location.hash.slice(1) in titles ? location.hash.slice(1) : 'overview';
  for (const id of Object.keys(titles)) $(id).hidden = id !== page;
  document.querySelectorAll('.nav-link').forEach(link => {
    const active = link.hash === '#' + page;
    link.classList.toggle('active', active);
    if(active) link.setAttribute('aria-current','page'); else link.removeAttribute('aria-current');
  });
  $('page-context').textContent = titles[page];
  // 从别处进「运行记录」时直接落在最新一行：这是这一页最常见的来意，翻旧记录靠往上滚。
  if(page === 'records')openRecords();
  if(page === 'lptiyu'){
    if(state)renderLptiyu();
  }else termCountKey='';
  window.scrollTo(0,0);
}
window.addEventListener('hashchange', navigate);
window.desktopHidden = () => {hiddenInTray=true;syncPolling();};
window.desktopNavigate = page => {
  if(page in titles)location.hash=page;
  hiddenInTray=false;
  syncPolling();
};
navigate();
const dateFormatter=new Intl.DateTimeFormat('zh-CN',{month:'long',day:'numeric',weekday:'long'});
function updateDate(){
  const date=dateFormatter.format(new Date());
  if($('date-label').textContent===date)return false;
  $('date-label').textContent=date;
  return true;
}
updateDate();

function badge(id, text, tone='') {$(id).textContent=text;$(id).className='badge'+(tone ? ' '+tone : '');}
function sourceSummary(simulation) {return simulation?'模拟定位':'真实定位（Windows / Wi-Fi）';}
function renderSaveState(kind) {
  const value=dirty[kind]||(kind==='lptiyu'&&termLimitDraft!==null);
  $(kind+'-save-state').textContent = value ? '有未保存的修改' : '设置已同步';
  $(kind+'-save-state').classList.toggle('dirty',value);
}
function markDirty(kind, value) {
  dirty[kind] = value;
  renderSaveState(kind);
}
['network','dorm','lptiyu'].forEach(kind=>$(kind+'-form').addEventListener('input',event=>{
  if(kind==='lptiyu'&&event?.target?.id==='lp-zone-select')return;
  if(event?.target?.id==='lp-term-run-limit'){
    const member=activeMember();
    if(member&&!event.target.disabled){
      termLimitDraft={memberId:member.id};
      renderSaveState(kind);
    }
    return;
  }
  revisions[kind]++;
  markDirty(kind,true);
}));

function savedLocationSource(){return state?.dorm.settings.location_source||'windows';}
function requireSavedLocationSource(){
  if(!state||syncedEpoch!==epoch){notify('定位设置尚未同步，请稍后重试。',true);return false;}
  if($('location-source').value===savedLocationSource())return true;
  notify('请先保存定位来源，再检测或提交。',true);
  location.hash='dorm';$('location-source').focus();
  return false;
}
// 代理直连规则提示。只在「能修」或「写了但还没生效」时出现，且用户点了「暂不处理」
// 之后本次运行不再打扰 —— 这是别人的代理配置，只在用户同意时才动。
function renderProxyHint(p){
  const hint=$('proxy-hint');
  if(!hint)return;
  const show=!!p&&!proxyIgnored&&(p.can_apply||p.needs_reload);
  hint.hidden=!show;
  if(!show)return;
  const proxy=p.client||'代理';
  $('proxy-hint-title').textContent=p.can_apply?'代理可能让「能不能上网」判断失真':'规则已写入，等待代理重新加载';
  $('proxy-hint-text').textContent=p.can_apply
    ? `检测到 ${proxy} 没有把 Windows 的连通性探测域名直连。探测因此测的是代理、而不是校园链路，会出现「显示已连接却打不开网页」。补写两条直连规则即可修复，会先备份原文件。`
    : `${p.message}。请到 ${proxy} 重新加载配置后生效。`;
  const apply=$('proxy-apply');
  if(apply)apply.hidden=!p.can_apply;
}
const distanceEnds=['lo','hi'];
function renderDistanceEditor(){
  const inputs=distanceEnds.map(end=>$('lp-dist-'+end));
  const distances=inputs.map(input=>Number(input.value));
  const valid=distances[0]<distances[1]&&inputs.every(input=>input.value&&input.validity?.valid!==false);
  $('lp-dist-hint').textContent=valid
    ?distances.map(distance=>distance.toFixed(2)).join('–')+' 公里'
    :'距离待修正';
  distanceEnds.forEach((end,index)=>{
    const slider=$('lp-dist-'+end+'-slider');
    if(valid)slider.value=String(distances[index]);
    const label=Number(slider.value).toFixed(2)+' 公里';
    slider.setAttribute('aria-valuetext',label);
    $('lp-dist-'+end+'-value').textContent=label;
  });
}
function paceLabel(seconds){
  const s=Math.round(Number(seconds)||0);
  if(!s)return '自动';
  return `${Math.floor(s/60)}'${String(s%60).padStart(2,'0')}"`;
}
/* 配速写成「4'05"」这种分钟加秒, 比让人换算秒数直观。也容忍 4'5 / 4:05 / 240
   (最后一种是旧版秒数); 但「4」这种只有一个数字的写法不当分钟猜, 直接判无效。 */
function parsePace(text){
  const raw=String(text??'').trim().replace(/[\u2032\u2019]/g,"'").replace(/[\u2033\u201d]/g,'"');
  if(!raw)return 0;
  let m=/^(\d{1,2})\s*'\s*(\d{0,2})\s*"?$/.exec(raw);
  if(m)return Number(m[1])*60+Number(m[2]||0);
  m=/^(\d{1,2})\s*[:：]\s*(\d{1,2})$/.exec(raw);
  if(m)return Number(m[1])*60+Number(m[2]);
  if(/^\d{2,3}$/.test(raw))return Number(raw);
  return Number.NaN;
}
function paceRangeLabel(lo,hi){
  const a=Math.round(Number(lo)||0),b=Math.round(Number(hi)||0);
  if(!a&&!b)return '自动';
  if(!a||!b||a===b)return paceLabel(a||b);
  return `${paceLabel(a)}–${paceLabel(b)}`;
}
function paceBoundsError(lo,hi){
  if(Number.isNaN(lo)||Number.isNaN(hi))return '配速格式示例为 4′05″，留空为自动。';
  if((lo>0)!==(hi>0))return '请填写两端配速，或都留空使用自动配速。';
  if(lo&&(lo<120||hi>700||hi<120||lo>700))return '配速需在每公里 2′00″–11′40″ 之间。';
  if(lo>hi)return '最快配速需快于或等于最慢配速。';
  return '';
}
function renderPaceEditor(){
  const lo=parsePace($('lp-pace-lo').value),hi=parsePace($('lp-pace-hi').value);
  const invalid=paceBoundsError(lo,hi),automatic=!invalid&&!lo&&!hi;
  const values=invalid||automatic?[270,300]:[lo,hi];
  $('lp-pace-panel').dataset.mode=automatic?'auto':'custom';
  $('lp-pace-hint').textContent=invalid?'配速待修正':paceRangeLabel(lo,hi);
  $('lp-pace-auto').disabled=automatic;
  ['fast','slow'].forEach((end,index)=>{
    const seconds=values[index],slider=$(`lp-pace-${end}-slider`);
    slider.value=String(seconds);
    slider.setAttribute('aria-valuetext',`${Math.floor(seconds/60)} 分 ${seconds%60} 秒每公里`);
    $(`lp-pace-${end}-value`).textContent=paceLabel(seconds);
  });
}
/* 快照里的区间是后端算好的(含旧版单点配速的迁移); 老快照才退回字段自己拼。 */
function paceWindow(lp){
  const s=(lp&&lp.settings)||{},r=(lp&&lp.pace_range)||{};
  if(r.lo!==undefined||r.hi!==undefined)return [Number(r.lo)||0,Number(r.hi)||0];
  if(s.pace_lo!==undefined||s.pace_hi!==undefined)return [Number(s.pace_lo)||0,Number(s.pace_hi)||0];
  const legacy=Number(s.pace_target)||0;
  return [legacy,legacy];
}
function render() {
  if(!state) return;
  const n=state.network,d=state.dorm,simulation=savedLocationSource()==='simulation';
  $('preview-tag').hidden = !state.preview;
  $('preview-tag').textContent = state.location_diagnostic ? '真实定位诊断 · 其他功能为演示' : '演示预览';
  $('overview-location-source').textContent=sourceSummary(simulation);
  // Only the real-location mode needs instructions; the simulation wording is dropped.
  $('location-mode-hint').hidden=simulation;
  $('location-mode-hint').textContent='实时位置由 Windows 决定来源，不保证只使用 Wi-Fi。如遇系统权限提示，请选择允许；已拒绝的权限需在 Windows 定位设置中开启。';
  const locationState=state.location||{state:'idle',message:simulation?'点击按钮检测已保存的模拟位置，不会提交打卡。':'点击按钮授权并检测定位，不会提交打卡。',busy:false};
  $('location-message').textContent=(simulation&&locationState.state==='ready'?'模拟定位（非实时）· ':'')+locationState.message;
  $('location-message').classList.toggle('location-success',locationState.state==='ready');
  $('location-message').classList.toggle('location-error',!['idle','checking','ready'].includes(locationState.state));
  $('authorize-location').disabled=pending||syncedEpoch!==epoch||locationState.busy;
  $('authorize-location').textContent=simulation
    ? (locationState.busy?'正在检测模拟定位…':'检测模拟定位')
    : (locationState.busy?'正在授权 / 检测…':'授权并检测定位');
  $('location-checked').textContent=locationState.checked ? (simulation?'最近模拟检测 · ':'最近检测 · ')+locationState.checked : '仅检测定位，不会提交打卡';
  $('network-status').textContent=n.message;
  $('network-summary').textContent=n.message;
  renderProxyHint(state.proxy);
  $('checked-label').textContent=n.checked ? (n.startup?'最近同步 · ':'最近检测 · ')+n.checked : '尚未执行连接检测';
  const names={online:'网络已连接',offline:'需要重新连接',checking:'正在检测',stopped:'尚未检测',error:'需要检查设置'};
  $('network-headline').textContent=names[n.state] || '等待检测';
  badge('network-badge',n.state==='online'?'连接正常':n.state==='checking'?'检测中':n.state==='offline'?'未连接':n.state==='error'?'检测异常':'等待检测',n.state==='online'?'success':['offline','error'].includes(n.state)?'warning':'');
  const dormNames={signed:'今日已完成',ready:'今日待打卡',idle:'查看今日安排',logged_in:'已登录，待查询',login_required:'需要学校登录',uncertain:'结果待确认',location_required:'需要检查定位',expired:'任务已过期',waiting:'等待学校时段',no_task:'今天暂无任务',error:'需要检查',network_error:'网络异常',cancelled:'操作已取消',busy:'处理中'};
  const dormLabel=d.busy?'正在处理…':(dormNames[d.state]||'请查看任务状态');
  $('dorm-headline').textContent=dormLabel;
  $('dorm-summary').textContent=d.message;
  const tone=d.state==='signed'?'success':['uncertain','error','network_error','location_required','login_required'].includes(d.state)?'warning':'';
  badge('dorm-badge',dormLabel,tone);badge('task-badge',dormLabel,tone);
  const waiting=n.startup&&n.agent_health==='waiting', stale=n.startup&&n.agent_health==='stale';
  const unavailable=stale?'后台服务未响应':waiting?'等待后台服务':'';
  $('monitor-summary').textContent=unavailable||(n.startup?'系统后台服务运行中':n.monitoring?'正在后台检测':'未开启');
  $('auto-summary').textContent=d.settings.enabled ? d.settings.start+'–'+d.settings.end : '未开启';
  badge('monitor-badge',unavailable||(n.startup?'系统后台服务':n.monitoring?'运行中':'未开启'),
    stale?'warning':!waiting&&n.monitoring?'success':'');
  $('agent-hint').textContent=stale?'后台状态已过期，请点击「立即检测」重试。'
    :waiting?'已开启开机自启动，正在等待后台服务同步状态。'
    :n.startup?'由系统后台服务持续运行；停用请取消开机自启动并保存。':'开启前请先保存设置。';
  $('overview-attention').textContent=n.state!=='online'?'从一次连接检测开始':d.state==='signed'?'今天的安排，已妥当':d.state==='ready'?'别忘了今晚的寝室打卡':'看看今天的寝室安排';
  $('task-title').textContent=d.task?d.task.title:'先看看今天的安排';
  $('task-message').textContent=d.busy?'正在处理，请稍候；学校登录可能需要在浏览器中完成。':d.message;
  if(d.state==='location_required'&&locationState.state==='ready'&&!d.busy)$('task-message').textContent=(simulation?'模拟定位检测已通过（非实时）。':'定位检测已通过。')+'请查询今日任务，刷新任务状态后再提交。';
  $('task-details').hidden=!d.task;
  if(d.task){$('task-date').textContent=d.task.date;$('task-time').textContent=d.task.start+'–'+d.task.end;$('task-address').textContent=d.task.address||'以学校任务为准';}
  $('schedule').textContent=d.schedule;
  if(!dirty.network){$('username').value=n.username;$('interval').value=n.interval;$('startup').checked=n.startup;}
  if(!dirty.dorm){$('auto-enabled').checked=d.settings.enabled;$('auto-start').value=d.settings.start;$('auto-end').value=d.settings.end;$('auto-interval').value=d.settings.interval;}
  if(syncedEpoch===epoch&&!sourceDirty&&$('location-source').value!==savedLocationSource())$('location-source').value=savedLocationSource();
  $('save-location-source').disabled=pending||syncedEpoch!==epoch||$('location-source').value===savedLocationSource();
  $('password-hint').textContent=n.has_password?'已保存加密密码；留空保存即可保留。':'尚未保存密码，请填写后保存。';
  document.querySelectorAll('[data-action="network_check"]').forEach(b=>b.disabled=pending||n.busy||(!n.startup&&n.monitoring));
  document.querySelectorAll('[data-action="network_start"]').forEach(b=>b.disabled=pending||n.busy||n.monitoring);
  document.querySelectorAll('[data-action="network_stop"]').forEach(b=>b.disabled=pending||!n.monitoring||n.startup);
  document.querySelectorAll('[data-action="dorm_login"],[data-action="dorm_query"]').forEach(b=>b.disabled=pending||d.busy);
  $('submit-dorm').disabled=pending||syncedEpoch!==epoch||d.busy||!['ready','uncertain'].includes(d.state);
  $('submit-dorm').firstChild.textContent=d.state==='uncertain'?'回查提交结果 ':'提交今日打卡 ';
  $('cancel-dorm').disabled=interruptPending.has('dorm_cancel')||!(d.busy||state.accounts?.busy);
  $('logout-dorm').disabled=pending||d.busy;
  renderLogin(d,pending);
  $('idm-clear').disabled=!d.has_idm_credentials||pending||d.busy;
  $('idm-username').disabled=pending||d.busy;
  $('idm-password').disabled=pending||d.busy;
  renderLptiyu();
  renderAccounts();
  if(!simulation&&mapState)closeMap();
  $('open-map-picker').hidden=!simulation||!!mapState;
  document.querySelectorAll('button[type="submit"]').forEach(b=>b.disabled=pending||(b.closest('form').id==='dorm-form'&&d.busy));
  renderUpdates();
  renderLogs();
}
function updateSize(bytes){
  if(bytes<1024)return bytes+' B';
  if(bytes<1048576)return (bytes/1024).toFixed(1)+' KiB';
  return (bytes/1048576).toFixed(1)+' MiB';
}
const SHOWN_CHANGES = 12;
const BACKEND_MAX_CHANGES = 60;   // 与 app_update.MAX_CHANGES_ENTRIES 保持一致
const CHANGE_KINDS = {feat:'新增', fix:'修复', perf:'优化', refactor:'调整', revert:'回退'};
const CHANGE_RESERVE = '在 GitHub 上查看发布记录';
// 与 app_update.NO_CHANGES 是两句话，别把常量名也叫成它：那边讲后端为什么取不到，
// 这边只在快照根本没有这一层时兜底。
const CHANGE_FALLBACK = '这次更新的具体内容暂时取不到。';
function changeRows(changes){
  // 没有这一层（老快照、非 ready 状态）就什么都不显示，绝不用兜底文案把卡片撑出来。
  if(!changes||typeof changes!=='object')return {items:[],more:'',total:0,note:''};
  // 只信形状对得上的字段：后端不可用或版本不匹配时，这里必须降级，不能抛。
  const entries=Array.isArray(changes.entries)?changes.entries:[];
  const items=entries.slice(0,SHOWN_CHANGES).map(entry=>{
    // 只认真的对象：String(null ?? '') 会渲染成 "null" 这一行。
    if(!entry||typeof entry!=='object')return '';
    const subject=typeof entry.subject==='string'?entry.subject.trim():'';
    if(!subject)return '';
    const date=typeof entry?.date==='string'?entry.date.trim():'';
    // 手写中文说明自带的标签本就是中文（如「重点」），直接用；只有英文提交类型才翻译。
    const raw=typeof entry.kind==='string'?entry.kind.trim():'';
    const kind=raw?(CHANGE_KINDS[raw]||raw):'';
    const line=(kind?kind+' · ':'')+subject+(date?' · '+date:'');
    return line;
  }).filter(Boolean);
  // 后端快照封顶 60 条（app_update.MAX_CHANGES_ENTRIES），所以条目正好顶到 60 且
  // more 为真时，total 不一定是真实总数 —— 那时只说「更多」，不写一个没底的具体数字。
  const known=Number.isInteger(changes.total)&&changes.total>=items.length?changes.total:items.length;
  const capped=changes.more===true&&entries.length>=BACKEND_MAX_CHANGES;
  const total=capped?0:known;
  const more=capped?'还有更多更新内容未列出，可在 GitHub 上查看完整记录。'
    :total>SHOWN_CHANGES?'还有 '+(total-SHOWN_CHANGES)+' 条更新内容未列出，可在 GitHub 上查看完整记录。'
    :total>items.length?'还有 '+(total-items.length)+' 条更新内容未列出，可在 GitHub 上查看完整记录。':'';
  // note 是「为什么没有说明」，后面接 ChangeReserve 那个链接；两者不重复同一句话。
  const note=typeof changes.note==='string'?changes.note.trim():'';
  return {items,more,total,note:items.length?note:(note||CHANGE_FALLBACK)};
}
function renderChanges(u){
  // 「这次改了什么」在**发现新版本的那一刻**就该出现：说明是在下载安装包之前取的，
  // 要等几十 MB 下完才显示等于让用户在整个下载期间都不知道自己在等什么。所以
  // downloading / verifying 也要显示。launching/launched 是旧 agent 的词，保留兼容。
  const changes=['downloading','verifying','ready','installing','installed',
                 'launching','launched'].includes(u.state)?u.changes:null;
  const {items,more,total,note}=changeRows(changes);
  $('update-changes').hidden=!(items.length||note);
  $('update-changes-summary').textContent=items.length
    ?u.current_version+' → v'+u.latest_version+(total?' · 共 '+total+' 条':' · 更多改动'):'';
  // 后端文本只经 textContent 进 DOM：提交标题可能带 < & 之类的字符。
  $('update-changes-list').replaceChildren(...items.map(text=>{
    const item=document.createElement('li');item.textContent=text;return item;
  }));
  $('update-changes-more').textContent=more;
  $('update-changes-more').hidden=!more;
  // 每次都重建「说明 + 手工出口」：说明是一句话，出口另起一行，两者不重复同一句话。
  const noteText=note?note+' ':'';
  const lead=document.createElement('span');lead.textContent=noteText;
  const link=document.createElement('a');
  link.textContent=CHANGE_RESERVE;
  link.href='https://github.com/yoouzic/youziauth/releases';
  link.target='_blank';
  link.rel='noopener noreferrer';
  $('update-changes-note').replaceChildren(lead,link);
}
function renderUpdates(){
  const u=state.update,error=u.state==='error';
  const installed=u.state==='installed';
  const recovery=updateRecoveryLabel(u.state,u.detail);
  const done=installed&&!recovery;
  const busy=['checking','downloading','verifying','installing','ready'].includes(u.state);
  // 后台自动更新：界面只报进度，不再有「可以安装 / 已打开安装向导」这类需要用户
  // 参与的状态。安装由常驻的提权代理完成。
  const names={idle:'等待检查',checking:'正在检查',downloading:'正在后台下载',verifying:'正在验证',
    ready:'准备安装',up_to_date:'无需更新',installing:'正在后台安装',installed:'已自动更新',
    error:'更新未完成',launching:'正在安装',launched:'已自动更新'};
  badge('update-status',recovery||names[u.state]||'等待检查',error?'error':done||u.state==='up_to_date'?'success':'');
  $('update-current-version').textContent=u.current_version;
  $('update-latest-version').textContent=u.latest_version||'尚未检查';
  $('update-message').textContent=u.message;
  $('update-checked').textContent=u.checked?'最近检查 · '+u.checked:'尚未检查';
  $('check-updates').textContent=error?'再检查一次':busy?'正在检查…':'立即检查';
  $('check-updates').disabled=pending||syncedEpoch!==epoch||busy;
  const progressVisible=['downloading','verifying','ready','installing','installed'].includes(u.state);
  $('update-progress').hidden=!progressVisible;
  $('update-progress').value=u.progress;
  $('update-progress-label').textContent=progressVisible?'后台更新进度 · '+Math.round(u.progress)+'%':'后台更新进度';
  $('update-download-size').textContent=u.total_bytes?updateSize(u.downloaded_bytes)+' / '+updateSize(u.total_bytes)
    :u.downloaded_bytes||u.state==='downloading'?updateSize(u.downloaded_bytes)+' · 总大小未知':'尚未下载';
  // 安装结束后保留实际结果，包含待重启和托盘延后启动的情况。
  const notice=done?'已自动更新到 '+u.latest_version+' · '+u.message
    :installed?u.message:error?'自动更新未完成 · '+u.message:'';
  // Keep polling quiet, including the live region when its text has not changed.
  if($('update-notice-text').textContent!==notice)$('update-notice-text').textContent=notice;
  $('update-notice').classList.toggle('error',error);
  $('update-notice').hidden=!installed&&!error;
  renderChanges(u);
}
function requireUpdateSync(){
  if(!state||syncedEpoch!==epoch){notify('更新状态尚未同步，请稍后重试。',true);return false;}
  if(pending){notify('其他操作正在处理，请稍后重试。',true);return false;}
  return true;
}
async function refresh(automatic=false){
  if(!api)return;
  if(refreshTask){
    // A manual refresh can join a poll and still needs the form/scroll state applied.
    if(!automatic)idlePoll=false;
    return refreshTask;
  }
  idlePoll=automatic;
  const started=epoch;
  refreshTask=(async()=>{
    const requestedLog=()=>location.hash==='#records'?logType:null;
    do{
      const selected=requestedLog(), timerAtStart=pollTimer;
      let next;
      try{next=await api.snapshot(selected);}catch{next=null;}
      if(started!==epoch)return;
      // A tab change or window restore overtook the read. Fetch the latest view once.
      if(selected!==requestedLog()||(pollTimer!==null&&pollTimer!==timerAtStart))continue;
      if(next){
        // Bridge payloads are plain JSON. Skip the DOM only for routine, synced polls.
        if(idlePoll&&syncedEpoch===started&&JSON.stringify(next)===JSON.stringify(state))return;
        state=next;syncedEpoch=started;$('connection-error').hidden=true;
      }else{
        syncedEpoch=-1;$('connection-error').hidden=false;
      }
      render();
      return;
    }while(!document.hidden&&!hiddenInTray);
  })();
  try{await refreshTask;}finally{refreshTask=null;}
}
function actBlocksOnUac(action,payload){
  // The bridge waits for the elevated helper, so the form is blocked until UAC is answered.
  return action==='network_save'&&!!state&&payload.startup!==state.network.startup;
}
async function interruptOperation(action){
  if(interruptPending.has(action))return;
  interruptPending.add(action);
  render();
  try{
    const result=await api.dispatch(action,{});
    notify(result.message,!result.ok);
  }catch(error){
    const operation=action==='lptiyu_recover_network'?'恢复':'取消';
    notify(`未收到${operation}结果，请检查后台连接后重试。`,true);
  }finally{
    interruptPending.delete(action);
    render();
    if(refreshTask)await refreshTask;
    await refresh();
  }
}
async function act(action,payload={}){
  if(!api)return false;
  if(['dorm_cancel','lptiyu_cancel','lptiyu_recover_network'].includes(action))return interruptOperation(action);
  if(pending)return false;
  const simulation=savedLocationSource()==='simulation'&&(action==='location_authorize'||(action==='dorm_submit'&&state.dorm.state!=='uncertain'));
  pending=true;epoch++;render();
  if(actBlocksOnUac(action,payload))notify('请在 Windows 提示中选择“是”以授予管理员授权，页面会在授权结束后继续。');
  let ok=false;
  try{const result=await api.dispatch(action,payload);ok=result.ok;notify((simulation?'模拟定位（非实时）· ':'')+result.message,!ok);}
  catch(error){notify('操作未完成，请检查后台连接后重试。',true);}
  finally{pending=false;epoch++;if(refreshTask)await refreshTask;await refresh();render();}
  if(ok&&syncedEpoch!==epoch)notify('操作已执行，但状态尚未同步，请等待状态刷新后再继续。',true);
  return ok&&syncedEpoch===epoch;
}
document.querySelectorAll('[data-action]').forEach(button=>button.addEventListener('click',()=>{
  const action=button.dataset.action;
  if(['network_check','network_start'].includes(action)&&dirty.network){notify('校园网设置尚未保存，请先保存再检测。',true);location.hash='network';return;}
  if(action==='location_authorize'&&!requireSavedLocationSource())return;
  // 代理规则提示是本地决定，不问后台：点了不再打扰，直到下次启动。
  if(action==='proxy_rules_ignore'){proxyIgnored=true;$('proxy-hint').hidden=true;return;}
  act(action);
}));
$('network-form').addEventListener('submit',async event=>{
  event.preventDefault();
  const payload={username:$('username').value,password:$('password').value,interval:Number($('interval').value),startup:$('startup').checked};
  const revision=revisions.network;
  if(await act('network_save',payload)){if(revision===revisions.network){markDirty('network',false);$('password').value='';}render();}
});
$('location-source').addEventListener('change',()=>{sourceRevision++;sourceDirty=true;markDirty('dorm',true);});
distanceEnds.forEach((end,index)=>{
  const input=$('lp-dist-'+end);
  input.addEventListener('input',renderDistanceEditor);
  $('lp-dist-'+end+'-slider').addEventListener('input',()=>{
    // Both tracks share an axis. Keep the exact-input bounds and use integer steps.
    const values=distanceEnds.map(side=>Math.round(Number($('lp-dist-'+side+'-slider').value)*100));
    const min=Math.round(Number(input.min)*100);
    const max=Math.round(Number(input.max)*100);
    const lower=index===0?min:Math.max(min,values[0]+1);
    const upper=index===0?Math.min(max,values[1]-1):max;
    values[index]=Math.max(lower,Math.min(upper,values[index]));
    distanceEnds.forEach((side,i)=>{$('lp-dist-'+side).value=(values[i]/100).toFixed(2);});
    renderDistanceEditor();
  });
});
['lp-pace-lo','lp-pace-hi'].forEach(id=>$(id).addEventListener('input',renderPaceEditor));
['lp-pace-fast-slider','lp-pace-slow-slider'].forEach((id,index)=>$(id).addEventListener('input',()=>{
  const values=['lp-pace-fast-slider','lp-pace-slow-slider'].map(key=>Number($(key).value));
  if(values[0]>values[1])values[index]=values[1-index];
  $('lp-pace-lo').value=paceLabel(values[0]);
  $('lp-pace-hi').value=paceLabel(values[1]);
  renderPaceEditor();
}));
$('lp-pace-auto').addEventListener('click',()=>{
  $('lp-pace-lo').value='';
  $('lp-pace-hi').value='';
  revisions.lptiyu++;
  markDirty('lptiyu',true);
  renderPaceEditor();
});
const zoneSelect=$('lp-zone-select');
if(zoneSelect)zoneSelect.addEventListener('change',async ()=>{
  const zoneId=$('lp-zone-select').value;
  const zone=(state.lptiyu?.zones||[]).find(item=>item.id===zoneId);
  const hadDraft=dirty.lptiyu;
  markDirty('lptiyu',true);
  const revision=++revisions.lptiyu;
  if(await act('lptiyu_save',{zone_id:zoneId,zone_name:zone?.name||''})){
    if(!hadDraft&&revision===revisions.lptiyu)markDirty('lptiyu',false);
    render();
  }
});
$('lptiyu-form').addEventListener('invalid',event=>{
  for(let panel=event.target.closest('details');panel;panel=panel.parentElement?.closest('details'))panel.open=true;
},true);
$('lptiyu-form').addEventListener('submit',async event=>{
  event.preventDefault();
  if(state.lptiyu?.busy){notify('请等待当前跑步操作完成后再保存设置。',true);return;}
  const paceLo=parsePace($('lp-pace-lo').value),paceHi=parsePace($('lp-pace-hi').value);
  const paceError=paceBoundsError(paceLo,paceHi);
  if(paceError){
    $('lp-pace-panel').open=true;
    $('lp-pace-exact').open=true;
    notify(paceError,true);
    return;
  }
  const payload={enabled:$('lp-enabled').checked,run_all_members:$('lp-run-all').checked,run_time:$('lp-run-time').value,
    dist_lo:Number($('lp-dist-lo').value),dist_hi:Number($('lp-dist-hi').value),
    pace_lo:paceLo,pace_hi:paceHi,anchor_max_m:Number($('lp-anchor').value),
    auto_renew:$('lp-auto-renew').checked,lab_dir:$('lp-lab').value.trim(),
    zone_id:$('lp-zone-select').value,
    zone_name:(state.lptiyu?.zones||[]).find(z=>z.id===$('lp-zone-select').value)?.name||''};
  if(payload.dist_lo>=payload.dist_hi){
    $('lp-dist-panel').open=true;
    $('lp-dist-exact').open=true;
    $('lp-dist-lo').focus();
    notify('最短距离须小于最长距离。',true);
    return;
  }
  const member=activeMember(),draft=termLimitDraft;
  if(member){
    if(!requireLptiyuSync())return;
    const limitText=$('lp-term-run-limit').value.trim();
    const termLimit=limitText?Number(limitText):null;
    if(termLimit!==null&&(!Number.isSafeInteger(termLimit)||termLimit<1)){
      notify('学期跑步上限须为正整数，留空表示不限。',true);return;}
    payload.member_id=member.id;
    payload.term_run_limit=termLimit;
  }
  const revision=revisions.lptiyu;
  if(await act('lptiyu_save',payload)){
    if(draft===termLimitDraft)termLimitDraft=null;
    if(revision===revisions.lptiyu)markDirty('lptiyu',false);
    else renderSaveState('lptiyu');
    render();
  }
});
$('lp-submit').onclick=()=>confirmAction('开始今天的跑步？',
  '将使用保存的凭证完成一次课外跑，并自动核对学校的判定。',()=>act('lptiyu_run'));
$('dorm-form').addEventListener('submit',async event=>{
  event.preventDefault();
  const payload={enabled:$('auto-enabled').checked,start:$('auto-start').value,end:$('auto-end').value,interval:Number($('auto-interval').value)};
  if(payload.start>=payload.end){notify('结束时间必须晚于开始时间，暂不支持跨日时段。',true);return;}
  const revision=revisions.dorm;
  if(await act('dorm_save',payload)){
    if(revision===revisions.dorm){markDirty('dorm',false);sourceDirty=false;}
    render();
  }
});
$('save-location-source').addEventListener('click',async()=>{
  if(!state||syncedEpoch!==epoch){notify('定位设置尚未同步，请稍后重试。',true);return;}
  const source=$('location-source').value,saved=savedLocationSource();
  if(source===saved){notify('定位来源已是当前设置。');return;}
  const revision=sourceRevision;
  if(await act('location_source_save',{location_source:source})){
    if(revision===sourceRevision){sourceDirty=false;$('location-source').value=savedLocationSource();markDirty('dorm',false);}
    render();
  }
});
/* 「管理静默登录」是折叠区：凭据表单不再和「打卡定位」挤在同一列，也不再让整页多一张
   "表单卡"。展开与否由用户决定，render() 每 1.5 秒重绘也不碰它，所以不会自己弹回去。 */
function setLoginPanel(open){
  $('idm-panel').hidden=!open;
  $('idm-toggle').setAttribute('aria-expanded',open?'true':'false');
  if(open&&!$('idm-username').disabled)$('idm-username').focus();
}
$('idm-toggle').onclick=()=>setLoginPanel($('idm-panel').hidden);
$('idm-credential-form').addEventListener('submit',async event=>{
  event.preventDefault();
  if(!state||syncedEpoch!==epoch){notify('凭据状态尚未同步，请稍后重试。',true);return;}
  const username=$('idm-username').value.trim();
  const password=$('idm-password').value;
  if(!username){notify('请填写统一认证学号。',true);return;}
  if(!password&&!state.dorm.has_idm_credentials){notify('首次保存需要填写密码。',true);return;}
  if(await act('idm_credentials_save',{idm_username:username,idm_password:password})){
    $('idm-password').value='';
    $('idm-save-state').textContent='已保存';
    render();
  }
});
$('idm-clear').onclick=()=>confirmAction('清除已保存的学号密码？',
  '只删除本机保存的统一认证学号密码，下次登录需人工输入。当前学校登录态和校园网账号都不受影响。',
  async()=>{if(await act('idm_credentials_clear')){$('idm-password').value='';$('idm-save-state').textContent='';render();}});
$('toggle-password').addEventListener('click',()=>{const show=$('password').type==='password';$('password').type=show?'text':'password';$('toggle-password').setAttribute('aria-label',show?'隐藏密码':'显示密码');$('toggle-password').setAttribute('aria-pressed',String(show));});
let confirmation=null,previousFocus=null;
function confirmAction(title,text,action){previousFocus=document.activeElement;$('confirm-title').textContent=title;$('confirm-text').textContent=text;confirmation=action;$('confirm-dialog').showModal();$('confirm-cancel').focus();}
$('confirm-cancel').onclick=()=>$('confirm-dialog').close();
$('confirm-dialog').addEventListener('close',()=>{confirmation=null;previousFocus?.focus();});
$('confirm-ok').onclick=()=>{const action=confirmation;$('confirm-dialog').close();if(action)action();};
/* 带输入的弹窗(密码框): 目前用于导入凭证的 PIN。确认时把输入值传给回调。 */
let prompting=null;
function promptAction(title,text,action){
  previousFocus=document.activeElement;
  $('prompt-title').textContent=title;$('prompt-text').textContent=text;
  $('prompt-input').value='';prompting=action;
  $('prompt-dialog').showModal();$('prompt-input').focus();
}
$('prompt-cancel').onclick=()=>$('prompt-dialog').close();
$('prompt-dialog').addEventListener('close',()=>{prompting=null;previousFocus?.focus();});
$('prompt-ok').onclick=()=>{const action=prompting;const value=$('prompt-input').value;$('prompt-dialog').close();if(action)action(value);};
$('prompt-input').addEventListener('keydown',e=>{if(e.key==='Enter')$('prompt-ok').click();});
$('check-updates').onclick=()=>{
  // 浏览器不会把点击派发给 disabled 的按钮，但这里仍然显式挡住：同步状态、进行中的
  // 操作、以及代理正在下载/准备安装时都不该再发一次检查。
  if($('check-updates').disabled)return;
  if(!requireUpdateSync())return;
  if(state.update.busy){notify('后台正在检查、下载或安装更新，请稍候。');return;}
  // 只发一个「现在检查一下」的请求；下载、验签、安装都在提权代理那边完成。
  act('update_check');
};
$('submit-dorm').onclick=()=>{
  if(!requireSavedLocationSource())return;
  const source=savedLocationSource(),recheck=state.dorm.state==='uncertain';
  const text=recheck
    ? '仅向学校查询已有提交结果，不会重新提交打卡，也不会读取或发送新的位置坐标。'
    : (source==='simulation'
      ? '将使用已保存的模拟位置（非实时），向学校发送登录凭据、打卡信息和这个位置。'
      : '将使用 Windows 实时定位，向学校发送登录凭据、打卡信息和当前位置。')+'学校仍会核验，可能拒绝；提交后会自动核对结果。';
  confirmAction(recheck?'回查提交结果？':'提交今日打卡？',text,()=>{
    if(!requireSavedLocationSource())return;
    if(source!==savedLocationSource()||recheck!==(state.dorm.state==='uncertain')){notify('定位来源或任务状态已变化，请重新确认。',true);return;}
    act(recheck?'dorm_query':'dorm_submit');
  });
};
$('logout-dorm').onclick=()=>confirmAction('退出学校登录？','这会同时关闭自动打卡。校园网账号不受影响，下次打卡需要重新登录学校账号。',async()=>{if(await act('dorm_logout')){markDirty('dorm',false);render();}});

/* 打卡账号 ---------------------------------------------------------------------------------
   所有开启了自动打卡的账号都会在各自时段内自动打卡，但 state.dorm 仍然只描述活动账号，切换
   后整页设置跟着换，所以前端不为每个账号留一份表单副本。账号栏因此要一眼看出每个账号今天的
   状态：下拉框后缀和汇总文字都直接读快照。老快照可能完全没有 accounts 层，那时整条账号栏不
   出现；也可能缺 busy/enabled/signed_today，一律按假值处理，其余功能照常。 */
function accountItems(){return state?.accounts?.items||[];}
function activeAccount(){
  const items=accountItems();
  return items.find(account=>account.active)||items.find(account=>account.id===state?.accounts?.active)||null;
}
function activeAccountId(){const active=activeAccount();return active?active.id:'';}
// 后缀按优先级只取第一个命中的。顺序是有意的：没开自动打卡的账号，它上一次的状态只是历史，
// 不该盖过「未开启自动打卡」这句更该让人知道的话。
const accountSuffixState={login_required:' · 需要重新登录',location_required:' · 需要检查定位',error:' · 需要检查',network_error:' · 需要检查',ready:' · 今日待打卡',no_task:' · 今天暂无任务'};
function accountLabel(account){
  const suffix=account.missing?' · 档案缺失'
    :account.busy?' · 处理中'
    :account.signed_today?' · 今日已完成'
    :!account.enabled?' · 未开启自动打卡'
    :accountSuffixState[account.state]||' · 等待时段';
  return account.name+(account.idm_username?` · ${account.idm_username}`:'')+suffix;
}
// 汇总只在多账号时出现：单个账号的自动打卡状态在下面的设置卡片里已经说清楚了。
function accountSummary(items){
  if(items.length<2)return '';
  const enabledCount=items.filter(account=>account.enabled).length;
  if(!enabledCount)return '';
  return `自动打卡：${enabledCount} 个账号已开启 · ${items.filter(account=>account.signed_today).length} 个今日已完成`;
}
function requireAccountSync(){
  if(!state||syncedEpoch!==epoch){notify('账号状态尚未同步，请稍后重试。',true);return false;}
  // 清单读不出来时后端会拒绝每一个账号操作，这里先按它的原话说明，不让按钮白点。
  if(state.accounts?.error){notify(state.accounts.error,true);return false;}
  return true;
}
/* 乐跑 --------------------------------------------------------------------------------------
   快照只给「有没有凭证、什么时候同步的」，不给凭证本身；状态词与后端的受控词表一一对应。
   老快照可能没有 lptiyu 区块，整页按「尚未开始」呈现，其余功能照常。 */
const LP_NAMES={signed:'今日已完成',running:'正在跑步',checked:'验证通过',idle:'看看今天的安排',
  synced:'凭证已同步',need_token:'等待凭证',quota:'今日已完成',uncertain:'结果待确认',
  term_quota:'已达学期上限',term_count_unavailable:'次数读取失败',
  waiting:'等待时段',error:'需要检查',cancelled:'操作已取消',
  /* 断网不是判决: 后端会一直退避重试, 这行字要说清「还在等网」而不是「今天没戏了」。 */
  offline:'网络不通 · 会自动重试',
  renewed:'凭证已续期',token_ok:'凭证可用',cooldown:'稍后再试',zones:'跑区已同步'};
/* 续期台账只回答「何时试过、下次何时、结果如何」：续期是后台维护动作，
   文案要让人一眼看出「还活着 / 什么时候会再看一眼 / 要不要自己动一次」。 */
function clockText(iso){
  if(!iso)return '';
  const at=new Date(iso);
  if(Number.isNaN(at.getTime()))return '';
  return `${String(at.getHours()).padStart(2,'0')}:${String(at.getMinutes()).padStart(2,'0')}`;
}
function renewalText(lp,rn){
  // 老快照没有 renewal 区块: 不要说一套它没告诉过我们的话。
  if(rn.auto===undefined&&rn.interval_min===undefined)return '自动续期：等待状态同步。';
  if(rn.auto===false)return lp.has_token
    ?'自动续期已关闭：跑步前不会先确认凭证，可点「立即续期」手动确认一次。'
    :'自动续期已关闭：拿到凭证后可以打开它，跑步前自动确认可用。';
  const minutes=Number(rn.interval_min)||0;
  const every=minutes>=60?`每 ${Number((minutes/60).toFixed(1))} 小时`:`每 ${minutes} 分钟`;
  // 只写「下次」的话，后台每三小时真跑一遍，这行字也看不出任何变化：
  // 「上次」才是让人相信它还活着的那个时间戳。
  const last=clockText(rn.last_success)||clockText(rn.last_attempt);
  const next=clockText(rn.next_due);
  const when=[last?`上次 ${last}`:'',next?`下次 ${next}`:''].filter(Boolean).join('，');
  const head=`自动续期：${minutes?every+'确认一次':'每次跑步前确认'}`+(when?`，${when}`:'');
  const needs=rn.message&&['need_user','error','cooldown','capped'].includes(rn.state);
  return needs?`${head} · ${rn.message}`:head;
}
function renderRunStatus(lp,s){
  const label=lp.busy?'正在处理…':(LP_NAMES[lp.state]||'请查看任务状态');
  const tone=lp.state==='signed'?'success':['need_token','error','offline','uncertain','quota','term_count_unavailable'].includes(lp.state)?'warning':'';
  const member=activeMember();
  const who=(member&&member.name)||(lp.identity&&lp.identity.name)||'';
  badge('lp-badge',label,tone);badge('lp-task-badge',label,tone);
  $('lp-headline').textContent=label;
  // 首页「今日乐跑」卡把跑步的人放在最前面: 换了号一眼就能看出来。
  $('lp-summary').textContent=(who?who+' · ':'')+lp.message;
  // busy 时状态行跟着当前阶段的文案走: 后端把阶段文案放在 message 里,
  // 有 progress 就直接用它; 老后端没有 progress, 退回通用文案。
  const term=lp.term_progress,limit=s.term_run_limit;
  const showsTermLimit=lp.state==='term_quota'&&term?.state==='ready'&&term.member_id===member?.id
    &&Number.isSafeInteger(term.count)&&Number.isSafeInteger(limit)&&limit>0&&term.count>=limit;
  const message=lp.busy?(lp.progress?lp.message:'正在处理，请稍候。')
    :showsTermLimit?'本次已跳过':lp.message;
  if($('lp-message').textContent!==message)$('lp-message').textContent=message;
  renderLpSteps(lp);
  $('lp-details').hidden=!s.run_time;
  // 名称以 zone 区块为准，只有拿不到名字才退到 id。
  const zone=lp.zone?.name||lp.zone?.id||s.zone_name||s.zone_id||'未指定';
  $('lp-zone').textContent=zone;
  if(s.run_time){
    $('lp-distance').textContent=`${s.dist_lo}–${s.dist_hi} km`;
    $('lp-pace-detail').textContent=paceRangeLabel(...paceWindow(lp));
    const last=lp.last;
    $('lp-last').textContent=last
      ?[last.date,last.distance,last.zone!==zone?last.zone:''].filter(Boolean).join(' · ')||'—':'—';
  }
  $('lp-auto-summary').textContent=s.enabled?`${s.run_time||'06:30'} 自动`:'未开启';
  $('lp-submit').disabled=pending||syncedEpoch!==epoch||lp.busy||['signed','quota'].includes(lp.state);
  $('lp-cancel').hidden=!lp.busy;
  $('lp-cancel').disabled=interruptPending.has('lptiyu_cancel')||!lp.busy;
  $('lp-dry').disabled=pending||lp.busy;
  $('lp-zone-refresh').disabled=pending||lp.busy;
}
function termCountContext(lp,member){
  // 进入页面、切换成员和新增跑步记录时读取一次。普通快照轮询只读取缓存。
  return JSON.stringify([member.id,lp.last?.date,lp.today_done,lp.token_synced_at,lp.renewal?.last_success]);
}
function canRefreshTermCount(lp,member){
  return !!(api&&lp?.term_progress&&lp.available!==false&&member&&lp.has_token
    &&!lp.busy&&!pending&&syncedEpoch===epoch&&!termCountRequest
    &&!(lp.term_progress.member_id===member.id&&lp.term_progress.state==='loading'));
}
async function refreshTermCount(announce=false){
  const lp=state?.lptiyu,member=activeMember();
  if(!canRefreshTermCount(lp,member))return;
  termCountKey=termCountContext(lp,member);
  termCountRequest=member.id;
  renderTermProgress(lp,lp.settings||{});
  try{
    const result=await api.dispatch('lptiyu_term_count',{member_id:member.id});
    if(announce&&!result.ok)notify(result.message,true);
  }catch(error){
    if(announce)notify('无法刷新跑步次数，请稍后重试。',true);
  }finally{
    termCountRequest='';
    await refresh();
  }
}
function renderTermProgress(lp,s){
  const countNode=$('lp-term-count');
  if(!countNode)return;
  const member=activeMember();
  const progress=member&&lp.term_progress?.member_id===member.id?lp.term_progress:null;
  const count=Number.isSafeInteger(progress?.count)&&progress.count>=0?progress.count:null;
  const limit=member&&Number.isSafeInteger(s.term_run_limit)&&s.term_run_limit>0?s.term_run_limit:null;
  const loading=Boolean(member&&(progress?.state==='loading'||termCountRequest===member.id));
  const canRefresh=canRefreshTermCount(lp,member);
  const cap=$('lp-term-limit'),meter=$('lp-term-progress');
  countNode.textContent=count===null?'—':String(count);
  cap.textContent=limit===null?'':`上限 ${limit} 次`;
  cap.hidden=limit===null;
  meter.hidden=count===null||limit===null;
  if(!meter.hidden){
    meter.max=limit;
    meter.value=Math.min(count,limit);
    meter.setAttribute('aria-label',`本学期已有效跑步 ${count} 次，上限 ${limit} 次`);
  }
  let hint='尚未查询';
  if(!member)hint='添加成员后可查询';
  else if(loading)hint=count===null?'正在读取校方记录…':'正在更新次数…';
  else if(progress?.state==='error')hint=count===null?(progress.message||'读取失败，可重试'):'更新失败，显示上次记录';
  else if(progress?.state==='need_token'||!lp.has_token)hint=count===null?'更新凭证后可查询':'显示上次记录 · 凭证待更新';
  else if(count!==null){
    const last=clockText(progress.checked_at);
    const at=new Date(progress.checked_at);
    const day=last&&at.toDateString()!==new Date().toDateString()?`${at.getMonth()+1}月${at.getDate()}日 `:'';
    hint=last?`校方记录 · ${day}${last} 更新`:'校方记录';
  }
  const meta=$('lp-term-meta');
  if(meta.textContent!==hint)meta.textContent=hint;
  $('lp-term-refresh').disabled=!canRefresh;
}
$('lp-term-refresh')?.addEventListener('click',()=>refreshTermCount(true));

function renderTermLimit(lp,s){
  const member=activeMember(),input=$('lp-term-run-limit');
  input.disabled=!member||pending||syncedEpoch!==epoch||lp.busy||lp.available===false;
  if(termLimitDraft&&termLimitDraft.memberId!==member?.id){
    // 轮跑会暂时切换活动成员，等本轮结束后再决定是否清除草稿。
    if(lp.busy)return;
    termLimitDraft=null;
    renderSaveState('lptiyu');
  }
  if(!termLimitDraft)input.value=member?String(s.term_run_limit??''):'';
  $('lp-term-run-limit-hint').textContent=member
    ?`「${member.name}」的有效次数达到上限后，跳过本次跑步。`
    :'添加或导入成员后可设置。';
}
function renderRunSettings(lp,s){
  renderTermLimit(lp,s);
  if(dirty.lptiyu)return;
  $('lp-enabled').checked=!!s.enabled;
  $('lp-run-all').checked=s.run_all_members!==false;
  $('lp-run-all').disabled=pending;
  $('lp-run-time').value=s.run_time||'06:30';
  $('lp-dist-lo').value=s.dist_lo??2.03;
  $('lp-dist-hi').value=s.dist_hi??2.35;
  renderDistanceEditor();
  const [paceLo,paceHi]=paceWindow(lp);
  $('lp-pace-lo').value=paceLo?paceLabel(paceLo):'';
  $('lp-pace-hi').value=paceHi?paceLabel(paceHi):'';
  renderPaceEditor();
  $('lp-anchor').value=s.anchor_max_m??20;
  $('lp-auto-renew').checked=s.auto_renew!==false;
  const zones=Array.isArray(lp.zones)?lp.zones:[];
  const select=$('lp-zone-select');
  const selected=(lp.zone&&lp.zone.id)||s.zone_id||'';
  const wanted=[{id:'', name:'未指定（跟随小程序）'},
    ...zones.map(zone=>({id:zone.id,
      name:`${zone.name||zone.id}${zone.points?' · '+zone.points+' 点':''}`}))];
  const signature=wanted.map(zone=>zone.id+':'+zone.name).join('|')+'#'+selected;
  if(select&&select.dataset.signature!==signature){
    // 只在真的变了时重建, 否则每次轮询都会把用户正在展开的下拉收起来
    select.dataset.signature=signature;
    select.replaceChildren(...wanted.map(zone=>{
      const option=document.createElement('option');
      option.value=zone.id;
      option.textContent=zone.name;
      return option;
    }));
  }
  if(select&&select.value!==selected)select.value=selected;
  if($('lp-zone-apply'))$('lp-zone-apply').disabled=pending||lp.busy||!selected;
  const lab=lp.lab||{};
  $('lp-lab').value=lab.configured||'';
  $('lp-lab-hint').textContent=lab.ok?'已找到研究库，可同步已有凭证和模板。'
    :(lab.reason==='missing_lpctl'?'这个目录里没有 lpctl.py，检查路径是否正确'
      :'未找到研究库。');
  $('lp-schedule').textContent=lp.schedule||'自动跑步：关闭';
  $('lp-schedule').hidden=!s.enabled;
}
function captureText(cap){
  const state=cap.state||'idle';
  if(state==='waiting'){
    const left=Math.ceil(Number(cap.remaining_s)||0);
    return left?`正在等待小程序请求（还剩 ${Math.max(1,Math.round(left/60))} 分钟）`
      :'正在等待小程序请求';
  }
  if(state==='captured')return '已抓到凭证';
  if(state==='timeout')return '等待超时：再点一次「开始采集」';
  if(state==='error')return cap.message||'采集失败';
  return cap.message||'未开始采集';
}
function renderRunCredential(lp){
  badge('lp-token-badge',lp.has_token?'凭证就绪':'待同步',lp.has_token?'success':'warning');
  $('lp-first-use').hidden=!!lp.has_token;
  $('lp-open-official').disabled=pending;
  $('lp-renew-line').textContent=lp.available===false
    ?'自动续期：乐跑功能在本机暂不可用。'
    :renewalText(lp,lp.renewal||{});
  const age=lp.token_age_hours;
  const ageText=age==null?'凭证已就绪':age<1/60?'刚刚同步'
    :`${age<1?Math.max(1,Math.round(age*60))+' 分钟前':age.toFixed(1)+' 小时前'}同步`;
  // sync.json 只在真抓到新 token 时前移，探活续期不动它 —— 只看它会永远写着
  // 「3.5 小时前同步」，而后台其实每三小时都在确认这枚凭证还能用。
  const confirmed=clockText((lp.renewal||{}).last_success);
  const cap=lp.capture||{};
  const captureUnavailable=lp.available===false||cap.available===false;
  $('lp-credential-line').textContent=lp.has_token
    ?(confirmed?`凭证可用 · ${confirmed} 确认`:ageText)
    :(captureUnavailable?'尚未同步凭证。':cap.cert_installed
      ?'尚未同步凭证，可以开始采集或导入。':'可导入凭证，首次采集请在「采集设置」中安装证书。');
  $('lp-identity-line').textContent=lp.identity?.name?`当前成员：${lp.identity.name}`:'';
  document.querySelectorAll('[data-action="lptiyu_sync"],[data-action="lptiyu_renew"]').forEach(b=>b.disabled=pending||lp.busy);
  $('lp-member-import').disabled=pending||lp.busy||lp.available===false||!!lp.members?.error;
  $('lp-recover-network').disabled=interruptPending.has('lptiyu_recover_network');
  $('lp-cert-line').textContent=cap.cert_installed
    ?`采集证书：已安装（${cap.fingerprint||'—'}）`
    :'采集证书：未安装，先装一次才能采集';
  $('lp-capture-line').textContent=captureText(cap);
  $('lp-cert-install').disabled=pending||lp.busy||captureUnavailable||cap.cert_installed;
  $('lp-cert-remove').disabled=pending||lp.busy||!cap.cert_installed;
  $('lp-capture-start').disabled=pending||lp.busy||captureUnavailable||cap.state==='waiting'||!cap.cert_installed;
  $('lp-capture-stop').disabled=pending||cap.state!=='waiting';
}
function renderLptiyu(){
  const lp=state.lptiyu||{state:'idle',message:'',busy:false,has_token:false};
  const settings=lp.settings||{};
  renderRunStatus(lp,settings);
  renderRunCredential(lp);
  renderMembers(lp);
  renderActiveMemberChip(lp);
  renderRunSettings(lp,settings);
  renderTermProgress(lp,settings);
  if(!$('lptiyu').hidden){
    const member=activeMember();
    if(!lp.has_token)termCountKey='';
    if(canRefreshTermCount(lp,member)&&termCountKey!==termCountContext(lp,member))refreshTermCount();
  }
}
/* 跑步进度: 后端在 busy 期间给 progress={step,total,labels,text}, 这里画成分段
   进度条 —— 每段是固定阶段(准备凭证/生成轨迹/提交成绩/等待判定), 做完的填实,
   在做的描蓝脉冲。收尾状态和老快照没有 progress, 整条隐藏。 */
function renderLpSteps(lp){
  const strip=$('lp-steps');
  if(!strip)return;
  const progress=lp.busy?lp.progress:null;
  const labels=progress&&Array.isArray(progress.labels)?progress.labels:null;
  if(!labels||!progress.total){
    strip.hidden=true;
    if(strip.children.length)strip.replaceChildren();
    strip.dataset.signature='';
    return;
  }
  const signature=labels.join('|')+'#'+progress.step+'#'+progress.total;
  if(strip.dataset.signature!==signature){
    strip.dataset.signature=signature;
    strip.replaceChildren(...labels.map((label,index)=>{
      const item=document.createElement('li');
      const step=index+1;
      item.textContent=label;
      item.className=step<progress.step?'done':(step===progress.step?'active':'');
      return item;
    }));
  }
  strip.hidden=false;
}
/* 主卡成员标记: 成员栏在下卡的凭证区, 跑步的人不在上卡根本看不见 —— 换号
   成不成功全靠 toast 一闪。这里把「当前成员」常驻在主卡, 换人时闪一下。 */
function renderActiveMemberChip(lp){
  const chip=$('lp-active-member');
  if(!chip)return;
  const member=activeMember();
  const name=(member&&member.name)||(lp.identity&&lp.identity.name)||'';
  const num=(member&&member.student_num)||(lp.identity&&lp.identity.student_num)||'';
  if(!name){
    chip.hidden=true;
    $('lp-active-member-name').textContent='';
    lpMemberShown=null;
    return;
  }
  const text=`当前成员：${name}`+(num?` · ${num}`:'');
  $('lp-active-member-name').textContent=text;
  chip.hidden=false;
  if(lpMemberShown!==null&&lpMemberShown!==text){
    // 两个动画类交替着加, CSS 动画才会真的重放(同一家不加不减是不会重播的)。
    lpMemberFlip=!lpMemberFlip;
    chip.classList.toggle('flash-a',lpMemberFlip);
    chip.classList.toggle('flash-b',!lpMemberFlip);
  }
  lpMemberShown=text;
}
/* 乐跑成员支持切换、手动采集、导入、重命名与退出。 */
function memberItems(){return state?.lptiyu?.members?.items||[];}
function activeMember(){
  const members=state?.lptiyu?.members||{},items=members.items||[];
  return items.find(member=>member.active)||items.find(member=>member.id===members.active)||null;
}
function memberLabel(member){
  return member.name+(member.student_num?` · ${member.student_num}`:'')
    +(member.signed_today?' · 今日已跑':'')
    +(member.alive===false?' · 凭证已失效':member.has_token?'':' · 无凭证');
}
function requireLptiyuSync(){
  if(!state||syncedEpoch!==epoch){notify('状态尚未同步，请稍后重试。',true);return false;}
  if(state.lptiyu?.members?.error){notify(state.lptiyu.members.error,true);return false;}
  return true;
}
function renderMembers(lp){
  const bar=$('lp-member-bar');
  if(!bar)return;
  const members=lp.members||{},items=members.items||[],error=members.error||'';
  bar.hidden=lp.available===false||!(items.length||error);
  // 成员栏可见时, 「当前成员：X」这行就是冗余的, 藏掉减少一层视觉噪音。
  $('lp-identity-line').hidden=!bar.hidden;
  if(bar.hidden)return;
  const select=$('lp-member');
  const options=items.map(member=>[member.id,memberLabel(member)]);
  const signature=JSON.stringify(options);
  if(select.dataset.signature!==signature){
    select.dataset.signature=signature;
    select.replaceChildren(...options.map(([id,text])=>{
      const option=document.createElement('option');
      option.value=id;
      option.textContent=text;
      return option;
    }));
  }
  const active=activeMember(),activeId=active?active.id:'';
  if(syncedEpoch===epoch)select.value=activeId;   // 状态没同步时不覆盖用户正在做的选择
  const blocked=Boolean(pending||error||lp.busy),max=members.max||0,full=max>0&&items.length>=max;
  const captureEnabled=lp.available!==false&&lp.capture?.available!==false
    &&lp.capture?.state!=='waiting'&&lp.capture?.cert_installed;
  select.disabled=blocked||!items.length;
  $('lp-member-name').disabled=blocked;
  $('lp-member-add').disabled=blocked||full||!captureEnabled;
  $('lp-member-rename').disabled=blocked||!items.length;
  $('lp-member-delete').disabled=blocked||!items.length;
  const dead = items.filter(member=>member.alive===false).map(member=>member.name);
  $('lp-member-error').textContent=error;
  $('lp-member-state').textContent=error?''
    :(full?`最多 ${max} 个成员。`
      :captureEnabled?'「添加成员」会打开微信小程序采集凭证。':'可通过「导入凭证」添加成员。')
    +(dead.length?` 「${dead.join('、')}」的凭证已失效，可导入新的凭证文件。`:'');
  // 名字框只在真的换了活动成员时回写：它同时是重命名的输入框, 不能被后台重绘冲掉。
  if(memberNameFor!==activeId){
    memberNameFor=activeId;
    $('lp-member-name').value=active?active.name:'';
  }
}
/* 学校登录 ---------------------------------------------------------------------------------
   登录态只有后端能回答：快照里的 has_session 直接读本机保存的学校会话。不用 state 反推 ——
   「今日已完成」「等待时段」「自动打卡已关闭」都在读会话**之前**就返回了，反推会把「今天没查过」
   说成「已登录」。宁可让人多点一次「学校登录」，也不能让人以为已经登录。
   老快照没有这个字段，那时一律说「尚未确认」，不猜。
   凭据与账号归属：统一认证凭据存在每个打卡账号自己的档案里，所以这里必须点名是谁的，
   否则切换账号后这张卡的归属会静默改变，而用户看不出来。 */
function renderLogin(d,pending){
  const session=d.has_session,account=activeAccount();
  const expired=d.state==='login_required',loggedIn=session===true;
  const subject=account?`打卡账号「${account.name}」`:'本机';
  badge('login-badge',
    expired?'登录已失效':loggedIn?'已登录':session===false?'未登录':'尚未确认',
    expired?'error':loggedIn?'success':session===false?'warning':'');
  $('login-line').textContent=expired
    ?`${subject}的学校登录已失效，点「学校登录 / 重新登录」才能继续打卡。`
    :loggedIn?`${subject}已登录学校账号。`
    :session===false?`${subject}尚未登录学校账号，点「学校登录 / 重新登录」即可开始。`
    :`${subject}的登录状态尚未确认，可以先查询今日任务。`;
  $('idm-credential-state').textContent=d.has_idm_credentials
    ?`静默登录已就绪（学号 ${d.idm_username||'未知'}）`
    :'静默登录未设置：每次登录需手动输入学号密码和验证码';
  $('idm-toggle').textContent=d.has_idm_credentials?'管理静默登录':'设置静默登录';
  $('idm-toggle').disabled=pending||d.busy;
}
function renderAccounts(){
  const bar=$('account-bar');
  if(!bar)return;
  const accounts=state.accounts||{},items=accounts.items||[],error=accounts.error||'';
  bar.hidden=!(items.length||error);
  const select=$('dorm-account');
  select.replaceChildren(...items.map(account=>{
    const option=document.createElement('option');
    option.value=account.id;
    option.textContent=accountLabel(account);
    return option;
  }));
  const active=activeAccount(),activeId=active?active.id:'';
  if(syncedEpoch===epoch)select.value=activeId;   // 状态没同步时不覆盖用户正在做的选择
  // 切换账号只是界面行为：打卡中的账号可以照常选、照常删，后端会拒绝动作并给出原因。
  const blocked=Boolean(pending||error),max=accounts.max||0,full=max>0&&items.length>=max;
  select.disabled=blocked||!items.length;
  $('account-name').disabled=blocked;
  $('account-add').disabled=blocked||full;
  $('account-rename').disabled=blocked||!items.length;
  $('account-delete').disabled=blocked||!items.length;
  $('account-state').textContent=error||(full?`最多 ${max} 个账号`:'')||accountSummary(items);
  // 名字框只在真的换了活动账号时回写：它同时也是新建账号的输入框，不能被后台重绘冲掉。
  if(accountNameFor!==activeId){
    accountNameFor=activeId;
    $('account-name').value=active?active.name:'';
  }
}
$('dorm-account').addEventListener('change',()=>{
  const id=$('dorm-account').value;
  if(!id||id===activeAccountId())return;             // 选中的就是活动账号：什么都不做
  const confirmedEpoch=syncedEpoch;
  const switching=async()=>{
    if(!requireAccountSync())return;
    if(syncedEpoch!==confirmedEpoch){notify('账号状态已变化，请重新选择要切换的账号。',true);render();return;}
    if(await act('account_switch',{id})){
      closeMap();
      $('account-name').value='';
      accountNameFor=null;
      markDirty('dorm',false);
      sourceDirty=false;
    }
    render();
  };
  if(dirty.dorm||sourceDirty){
    confirmAction('切换账号？','寝室打卡设置或定位来源还有未保存的修改，切换账号会放弃这些修改。',switching);
    $('dorm-account').value=activeAccountId();       // 还没切换成功，下拉框先回到活动账号
  }else switching();
});
$('account-add').onclick=async()=>{
  if(!requireAccountSync())return;
  if(await act('account_add',{name:$('account-name').value})){
    $('account-name').value='';
    markDirty('dorm',false);
    sourceDirty=false;
  }
  render();
};
$('account-rename').onclick=async()=>{
  const active=activeAccount();
  if(!active||!requireAccountSync())return;
  const name=$('account-name').value;
  if(!name.trim()){notify('请填写账号名称，最多 24 个字。',true);return;}
  if(await act('account_rename',{id:active.id,name}))accountNameFor=null;   // 按后端清洗后的名字回填
  render();
};
/* 导入凭证文件: 对方在自己电脑用提取器生成 lptiyu-credential-*.json 发来,
   存到桌面/下载后点这里, 输入口头约定好的 PIN 即可入档。 */
$('lp-member-import').onclick=()=>{
  if(!requireLptiyuSync())return;
  promptAction('导入成员凭证',
    '把对方发来的凭证文件(lptiyu-credential-*.json)存到桌面或下载文件夹，输入你们约定好的 PIN。',
    async pin=>{
      if(!pin.trim()){notify('PIN 不能为空。',true);return;}
      if(await act('lptiyu_member_import',{pin}))render();
    });
};
$('account-delete').onclick=()=>{
  const active=activeAccount();
  if(!active||!requireAccountSync())return;
  confirmAction(`删除账号「${active.name}」？`,'会同时删除这个账号在本机的打卡设置、已保存的打卡点、当日打卡记录和登录凭据；无法撤销。',async()=>{
    await act('account_delete',{id:active.id,confirmed:true});
    render();
  });
};
/* 乐跑成员: 切换/重命名/删除。删除=退出账号, 与账号删除一样要过第二道确认。 */
$('lp-member').addEventListener('change',async()=>{
  const id=$('lp-member').value;
  const active=activeMember();
  if(!id||!active||id===active.id)return;             // 选中的就是活动成员：什么都不做
  if(!requireLptiyuSync()){$('lp-member').value=active.id;return;}
  await act('lptiyu_member_switch',{id});
  render();
});
$('lp-member-rename').onclick=async()=>{
  const active=activeMember();
  if(!active||!requireLptiyuSync())return;
  const name=$('lp-member-name').value;
  if(!name.trim()){notify('请填写成员名字，最多 24 个字。',true);return;}
  if(await act('lptiyu_member_rename',{id:active.id,name}))memberNameFor=null;  // 按后端清洗后的名字回填
  render();
};
$('lp-member-delete').onclick=()=>{
  const active=activeMember();
  if(!active||!requireLptiyuSync())return;
  confirmAction(`删除成员「${active.name}」？`,'会同时删除这个成员在本机的身份、跑步凭证和个人跑步上限，无法撤销。',async()=>{
    await act('lptiyu_member_delete',{id:active.id,confirmed:true});
    render();
  });
};
$('quit').onclick=()=>confirmAction('退出 youziauth？','退出将停止本程序的后台检测和自动打卡。已启用的系统认证代理仍会运行。',()=>act('quit'));
$('refresh-records').onclick=async()=>{logView.showNewest=true;await refresh();if($('connection-error').hidden)notify('运行记录已刷新');};
document.querySelectorAll('[data-log]').forEach(button=>button.onclick=()=>{
  logType=button.dataset.log;
  document.querySelectorAll('[data-log]').forEach(b=>{
    b.classList.toggle('selected',b===button);
    b.setAttribute('aria-pressed',String(b===button));
  });
  return openRecords();
});

/* Simulation map picker ---------------------------------------------------------------------
   The one place this UI renders coordinates: the point the user chooses to submit, and the
   school's own published check-in point. A live Windows fix is never drawn here, and the whole
   card stays closed until the saved source is 模拟定位 and the user opens it. */
function mapScale(zoom){return MAP_TILE*Math.pow(2,zoom);}
function mapX(lng,zoom){return (lng+180)/360*mapScale(zoom);}
function mapY(lat,zoom){const s=Math.sin(lat*Math.PI/180);return (0.5-Math.log((1+s)/(1-s))/(4*Math.PI))*mapScale(zoom);}
function mapLng(x,zoom){return x/mapScale(zoom)*360-180;}
function mapLat(y,zoom){const n=Math.PI-2*Math.PI*y/mapScale(zoom);return 180/Math.PI*Math.atan(0.5*(Math.exp(n)-Math.exp(-n)));}
function mapMetresPerPixel(lat,zoom){return 156543.03392*Math.cos(lat*Math.PI/180)/Math.pow(2,zoom);}
function mapToGcj02(latitude,longitude){
  // Byte-for-byte the same offset dorm_location.wgs84_to_gcj02 applies, so the browser and the
  // bridge cannot disagree about where a GCJ02 basemap draws a place.
  if(!(longitude>=72.004&&longitude<=137.8347&&latitude>=0.8293&&latitude<=55.8271))
    return {latitude,longitude};
  const x=longitude-105,y=latitude-35,ee=.00669342162296594323;
  let a=-100+2*x+3*y+.2*y*y+.1*x*y+.2*Math.sqrt(Math.abs(x));
  let b=300+x+2*y+.1*x*x+.1*x*y+.1*Math.sqrt(Math.abs(x));
  const wave=(20*Math.sin(6*x*Math.PI)+20*Math.sin(2*x*Math.PI))*2/3;
  a+=wave+(20*Math.sin(y*Math.PI)+40*Math.sin(y*Math.PI/3))*2/3;
  a+=(160*Math.sin(y*Math.PI/12)+320*Math.sin(y*Math.PI/30))*2/3;
  b+=wave+(20*Math.sin(x*Math.PI)+40*Math.sin(x*Math.PI/3))*2/3;
  b+=(150*Math.sin(x*Math.PI/12)+300*Math.sin(x*Math.PI/30))*2/3;
  const rad=latitude*Math.PI/180,magic=1-ee*Math.pow(Math.sin(rad),2),root=Math.sqrt(magic);
  a=a*180/((6378245*(1-ee))/(magic*root)*Math.PI);
  b=b*180/(6378245/root*Math.cos(rad)*Math.PI);
  return {latitude:latitude+a,longitude:longitude+b};
}
/* Basemap providers -------------------------------------------------------------------------
   Tiles come from a third party, and that third party can fail. OpenStreetMap's volunteer servers
   block app-like traffic outright (HTTP 200 plus an "Access blocked" PNG and an `x-blocked`
   header) and are slow, or entirely unreachable, from mainland China. Worse, a request can simply
   hang: no load, no error, which is the bare-grid report this change fixes. So tiles are retried,
   a provider that draws nothing within MAP_TILE_STALL hands the frame to the next one, and the
   status line says which provider is drawing.
   There is deliberately no pre-flight probe. One was written first and had to be dropped: on a
   measured campus connection the very first HEAD request to OpenStreetMap from a cold WebView2
   timed out at 30 s while the tiles themselves arrived, so probing only replaced a working basemap
   with the fallback. The block case is not detectable from an <img> at all - the block body is a
   perfectly valid PNG - and it is left to the status line to say the basemap is not coming. */
function mapProviders(state){
  const listed=(state&&state.providers||[]).filter(provider=>provider&&provider.url);
  if(listed.length)return listed;
  // Bridges from before the fallback shipped send one provider as three loose fields.
  return state&&state.tile_url
    ?[{id:'default',name:'',url:state.tile_url,attribution:state.attribution||'',
       max_zoom:state.max_zoom||MAP_MAX_ZOOM,crs:'wgs84'}]
    :[];
}
function mapProvider(state){
  const list=mapProviders(state);
  return list[(state&&state.provider_index)||0]||list[0]||null;
}
function mapTileUrl(provider,zoom,x,y){
  return provider.url.replace('{z}',zoom).replace('{x}',x).replace('{y}',y);
}
function mapMaxZoom(state){
  const provider=mapProvider(state);
  const limit=provider&&provider.max_zoom?provider.max_zoom:MAP_MAX_ZOOM;
  return Math.max(MAP_MIN_ZOOM,Math.min(MAP_MAX_ZOOM,limit));
}
function mapTileCentre(state,provider){
  // A GCJ02 provider draws its own offset grid. Projecting tiles from the offset centre while
  // markers and picks stay on the plain WGS84 centre makes the offset cancel, so campus features
  // and pins line up while every coordinate the picker produces is still WGS84. It is exact only
  // while the offset is locally constant; measured over the whole zoom range on the campus this is
  // used at (.scratch/wb2probe/gcj_alignment.py) the residual stays under ~1.1 px, and 0.5 px at
  // the zoom the picker opens on - far below the 7 px marker dot and the 100 m+ check-in radius.
  const chosen=provider||mapProvider(state);
  if(!chosen||chosen.crs!=='gcj02')return state.center;
  return mapToGcj02(state.center.latitude,state.center.longitude);
}
function mapTileCounts(state){
  // Only the level on screen counts. drawMapTiles skips every other level, so a stale-zoom tile
  // must not decide the credit, the failover or the status line either.
  const tiles=Object.entries(state.tiles||{})
    .filter(([key])=>Number(key.split('/')[0])===state.zoom)
    .map(entry=>entry[1]);
  return {total:tiles.length,ready:tiles.filter(tile=>tile.ready).length,
          failed:tiles.filter(tile=>tile.failed).length,
          pending:tiles.filter(tile=>!tile.ready&&!tile.failed).length};
}
function mapBasemapFailed(state){
  if(state.basemap_stalled)return true;
  const counts=mapTileCounts(state);
  return counts.failed>0&&counts.ready===0&&counts.pending===0;
}
function mapStopStall(state){
  if(state.basemap_stall)clearTimeout(state.basemap_stall);
  state.basemap_stall=null;
}
function mapDropTiles(state){
  mapStopStall(state);
  for(const tile of Object.values(state.tiles||{}))if(tile.timer)clearTimeout(tile.timer);
  state.tiles={};
  state.basemap_stalled=false;
}
function mapFailOver(state){
  // Hand the frame to the next provider. Bounded: it only ever walks forward.
  const list=mapProviders(state);
  const next=(state.provider_index||0)+1;
  if(next>=list.length)return false;
  state.provider_index=next;
  mapDropTiles(state);
  if(mapState===state)renderMap();
  return true;
}
function mapWatchStall(state){
  // The fast path for a frame where nothing at all has drawn: fail over at once instead of letting
  // every tile burn its own deadline and retries first. A partly-drawn frame keeps its tiles and
  // relies on their individual deadlines, so this guard is not the only way out of a hang.
  if(state.basemap_stall||state.basemap_stalled)return;
  state.basemap_stall=setTimeout(()=>{
    state.basemap_stall=null;
    if(mapState!==state)return;
    const counts=mapTileCounts(state);
    if(!counts.total||counts.ready)return;      // map data arrived after all
    if(mapFailOver(state))return;
    state.basemap_stalled=true;                 // nothing left to try: report it instead of waiting
    renderMap();
  },MAP_TILE_STALL);
}
function mapDistance(from,to){
  const radius=6371000,first=from.latitude*Math.PI/180,second=to.latitude*Math.PI/180;
  const dLat=second-first,dLng=(to.longitude-from.longitude)*Math.PI/180;
  const a=Math.sin(dLat/2)**2+Math.cos(first)*Math.cos(second)*Math.sin(dLng/2)**2;
  return 2*radius*Math.asin(Math.min(1,Math.sqrt(a)));
}
function mapSize(canvas){return {width:canvas.width||640,height:canvas.height||360};}
function mapEventPoint(event){
  // Canvas coordinates, not CSS pixels: the canvas is stretched to the dialog width. offsetX is
  // measured from the padding edge while getBoundingClientRect returns the border box, so the 1 px
  // frame has to come off before scaling - dividing by the border box skews every pick outwards as
  // it approaches the right and bottom edges, by about a metre at zoom 17.
  const canvas=$('map-canvas');
  let x=event.offsetX,y=event.offsetY;
  if(typeof x!=='number'||typeof y!=='number')return null;
  const rect=canvas.getBoundingClientRect?canvas.getBoundingClientRect():null;
  if(rect&&rect.width&&canvas.width){
    const style=typeof getComputedStyle==='function'?getComputedStyle(canvas):null;
    const borderX=style?(parseFloat(style.borderLeftWidth)||0)+(parseFloat(style.borderRightWidth)||0):0;
    const borderY=style?(parseFloat(style.borderTopWidth)||0)+(parseFloat(style.borderBottomWidth)||0):0;
    const innerWidth=rect.width-borderX,innerHeight=rect.height-borderY;
    x=x*canvas.width/(innerWidth>0?innerWidth:rect.width);
    y=y*canvas.height/(innerHeight>0?innerHeight:rect.height);
  }
  return {x,y};
}
function zoomMap(step){
  if(!mapState)return;
  mapState.zoom=Math.max(MAP_MIN_ZOOM,Math.min(mapMaxZoom(mapState),mapState.zoom+step));
  mapDropTiles(mapState);                  // a new zoom needs new tiles
  renderMap();
}
function panMap(dx,dy){
  // Dragging right moves the map right, so the centre travels the other way.
  const zoom=mapState.zoom;
  mapState.center={latitude:mapLat(mapY(mapState.center.latitude,zoom)-dy,zoom),
                   longitude:mapLng(mapX(mapState.center.longitude,zoom)-dx,zoom)};
  renderMap();
}
function mapScreen(state,lat,lng,size){
  return {x:mapX(lng,state.zoom)-mapX(state.center.longitude,state.zoom)+size.width/2,
          y:mapY(lat,state.zoom)-mapY(state.center.latitude,state.zoom)+size.height/2};
}
function mapPointAt(state,size,x,y){
  return {latitude:mapLat(mapY(state.center.latitude,state.zoom)+(y-size.height/2),state.zoom),
          longitude:mapLng(mapX(state.center.longitude,state.zoom)+(x-size.width/2),state.zoom)};
}
function mapBounds(state,size){
  const topLeft=mapPointAt(state,size,0,0),bottomRight=mapPointAt(state,size,size.width,size.height);
  return {north:topLeft.latitude,west:topLeft.longitude,south:bottomRight.latitude,east:bottomRight.longitude};
}
function mapRange(state,point){
  if(!point||!state.reference)return null;
  const metres=mapDistance(point,state.reference),limit=state.reference.radius_m;
  return {metres,inRange:limit?metres<=limit:null};
}
function mapRound(value){return Math.round(value*1e6)/1e6;}
function mapBadge(state){
  const target=state.picked||state.point;
  if(!target)return '未选择位置';
  const prefix=state.picked?'待保存 · ':'已保存 · ';
  const range=mapRange(state,target);
  if(!range)return prefix+'距基准点未知';
  const within=range.inRange===false?'（超出范围）':range.inRange===true?'（范围内）':'';
  return prefix+'距基准点 '+Math.round(range.metres)+' 米'+within;
}
function drawMapGrid(ctx,state,size){
  const bounds=mapBounds(state,size),step=0.002;   // ~220 m of latitude
  ctx.save();ctx.strokeStyle='rgba(93,113,133,.22)';ctx.lineWidth=1;
  for(let lat=Math.ceil(bounds.south/step)*step;lat<=bounds.north;lat+=step){
    const point=mapScreen(state,lat,bounds.west,size);
    ctx.beginPath();ctx.moveTo(0,point.y);ctx.lineTo(size.width,point.y);ctx.stroke();
  }
  for(let lng=Math.ceil(bounds.west/step)*step;lng<=bounds.east;lng+=step){
    const point=mapScreen(state,bounds.north,lng,size);
    ctx.beginPath();ctx.moveTo(point.x,0);ctx.lineTo(point.x,size.height);ctx.stroke();
  }
  ctx.restore();
  const width=100/mapMetresPerPixel(state.center.latitude,state.zoom);
  if(width>=24&&width<=size.width/3){
    ctx.save();ctx.strokeStyle='#4a5b6b';ctx.lineWidth=2;
    ctx.beginPath();ctx.moveTo(12,size.height-14);ctx.lineTo(12+width,size.height-14);ctx.stroke();
    ctx.fillStyle='#4a5b6b';ctx.font='11px system-ui';ctx.fillText('100 米',12,size.height-20);ctx.restore();
  }
}
function drawMapTiles(ctx,state,size){
  if(!state.useTiles||!state.tiles)return;
  const centre=mapTileCentre(state);
  const centreX=mapX(centre.longitude,state.zoom),centreY=mapY(centre.latitude,state.zoom);
  for(const [key,tile] of Object.entries(state.tiles)){
    const [zoom,x,y]=key.split('/').map(Number);
    if(zoom!==state.zoom||!tile.ready)continue;
    ctx.drawImage(tile.image,x*MAP_TILE-(centreX-size.width/2),y*MAP_TILE-(centreY-size.height/2),MAP_TILE,MAP_TILE);
  }
}
function mapTileOwner(key,tile){
  // A tile is live iff the picker still holds this exact object under this key. Comparing the state
  // object instead was a bug: a reload (saving, switching, renaming or deleting a point with the
  // dialog open) replaces mapState but keeps the tile map, so every in-flight tile lost its
  // repaint, its retry and its share of the failover.
  return mapState&&mapState.tiles&&mapState.tiles[key]===tile?mapState:null;
}
function mapTileDeadline(key,tile){
  // A request can hang: no load, no error. That is the failure this whole change exists for, so
  // every tile carries its own deadline - one tile arriving must not excuse the others.
  clearTimeout(tile.timer);
  tile.timer=setTimeout(()=>{
    tile.timer=null;
    if(!mapTileOwner(key,tile)||tile.ready||tile.failed)return;
    mapTileFailed(key,tile);
  },MAP_TILE_STALL);
}
function mapStartTile(state,key,tile){
  const provider=mapProvider(state);
  if(!provider)return;
  const [zoom,x,y]=key.split('/').map(Number);
  tile.attempts+=1;
  tile.ready=false;
  tile.failed=false;
  const image=new Image();
  tile.image=image;
  image.onload=()=>{
    const live=mapTileOwner(key,tile);     // a provider switch or a close retires the tile
    if(!live)return;
    tile.ready=true;
    live.basemap_stalled=false;            // a late tile contradicts "nothing is coming"
    renderMap();
  };
  image.onerror=()=>{
    if(!mapTileOwner(key,tile))return;
    mapTileFailed(key,tile);
  };
  image.src=mapTileUrl(provider,zoom,x,y);
  mapTileDeadline(key,tile);
}
function mapTileFailed(key,tile){
  const state=mapTileOwner(key,tile);
  if(!state)return;
  tile.ready=false;
  clearTimeout(tile.timer);
  if(tile.attempts<MAP_TILE_TRIES){
    // A blip must not poison the tile for the rest of the session: this used to be a one-way
    // "failed" flag, so one dropped request left a bare grid until the dialog was reopened.
    tile.timer=setTimeout(()=>{
      tile.timer=null;
      const live=mapTileOwner(key,tile);
      if(!live)return;
      mapStartTile(live,key,tile);
    },MAP_TILE_BACKOFF[Math.min(tile.attempts-1,MAP_TILE_BACKOFF.length-1)]);
    return;
  }
  tile.failed=true;
  if(mapCheckBasemap(state))renderMap();   // nothing left to try: show it on the status line
}
function mapCheckBasemap(state){
  const counts=mapTileCounts(state);
  if(!counts.total)return false;
  if(counts.ready||counts.pending)return false;
  if(mapFailOver(state))return false;
  return true;
}
function loadMapTiles(state,size){
  if(!state.useTiles||typeof Image!=='function')return;
  if(!mapProvider(state))return;
  const zoom=Math.max(MAP_MIN_ZOOM,Math.min(mapMaxZoom(state),state.zoom));
  state.tiles=state.tiles||{};
  const centre=mapTileCentre(state);
  const centreX=mapX(centre.longitude,zoom),centreY=mapY(centre.latitude,zoom);
  const span=Math.pow(2,zoom);
  const first={x:Math.floor((centreX-size.width/2)/MAP_TILE),y:Math.floor((centreY-size.height/2)/MAP_TILE)};
  const last={x:Math.floor((centreX+size.width/2)/MAP_TILE),y:Math.floor((centreY+size.height/2)/MAP_TILE)};
  for(let x=first.x;x<=last.x;x++)for(let y=first.y;y<=last.y;y++){
    if(y<0||y>=span)continue;
    const column=((x%span)+span)%span,key=zoom+'/'+column+'/'+y;
    if(state.tiles[key])continue;
    const tile={image:null,ready:false,failed:false,attempts:0,timer:null};
    state.tiles[key]=tile;
    mapStartTile(state,key,tile);
  }
  if(!mapTileCounts(state).ready)mapWatchStall(state);
}
function drawMapMarker(ctx,point,colour,label){
  ctx.save();ctx.beginPath();ctx.arc(point.x,point.y,7,0,Math.PI*2);
  ctx.fillStyle=colour;ctx.fill();ctx.strokeStyle='#fff';ctx.lineWidth=2;ctx.stroke();
  ctx.fillStyle=colour;ctx.font='12px system-ui';ctx.fillText(label,point.x+11,point.y+4);ctx.restore();
}
function mapPendingLabel(state){
  // While the user is typing a name, the pending marker carries it: the label they see on the map
  // is the one that will be saved.
  const typed=($('map-point-name').value||'').trim();
  return typed?`待保存：${typed}`:'待保存';
}
function mapSavedLabel(state){
  const active=(state.points||[]).find(point=>point.active);
  if(active)return active.name;
  return state.point&&state.point.picked?'已保存（地图选点）':'已保存（本机样本）';
}
function mapCredit(state){
  // The map data needs its credit; the licence asks for it, so it is drawn on the canvas instead
  // of taking a paragraph of its own. Only while third-party data is actually on the canvas: with
  // the basemap off, or with every tile still failing, the grid underneath is ours alone.
  if(!state.useTiles)return '';
  if(!mapTileCounts(state).ready)return '';
  const provider=mapProvider(state);
  return (provider&&provider.attribution)||state.attribution||'© OpenStreetMap contributors';
}
function mapBasemapNote(state){
  // The reported bug was silence: a failed basemap and a switched-off one looked identical.
  if(!state.useTiles)return '';
  const counts=mapTileCounts(state);
  const onFallback=(state.provider_index||0)>0;
  const provider=mapProvider(state);
  if(mapBasemapFailed(state))
    return '在线底图暂时连不上，已回退离线网格。点「重试底图」可再试一次。';
  if(counts.ready&&onFallback&&provider&&provider.name)
    return '首选底图暂时连不上，已改用备用底图：'+provider.name+'。';
  if(!counts.ready&&counts.pending)return '正在加载在线底图…';
  return '';
}
function renderBasemapState(state){
  const note=$('map-basemap-note');
  if(note){
    const text=mapBasemapNote(state);
    note.hidden=!text;
    note.textContent=text;
    note.classList.toggle('warn',mapBasemapFailed(state));
  }
  const retry=$('map-basemap-retry');
  if(retry)retry.hidden=!mapBasemapFailed(state);
}
function drawMap(ctx,canvas,state){
  const size=mapSize(canvas);
  ctx.clearRect(0,0,size.width,size.height);
  ctx.fillStyle='#eef1f4';ctx.fillRect(0,0,size.width,size.height);
  drawMapGrid(ctx,state,size);
  loadMapTiles(state,size);
  drawMapTiles(ctx,state,size);
  if(state.reference){
    const point=mapScreen(state,state.reference.latitude,state.reference.longitude,size);
    if(state.reference.radius_m){
      const radius=state.reference.radius_m/mapMetresPerPixel(state.reference.latitude,state.zoom);
      ctx.save();ctx.beginPath();ctx.arc(point.x,point.y,radius,0,Math.PI*2);
      ctx.fillStyle='rgba(52,120,196,.10)';ctx.fill();
      ctx.strokeStyle='rgba(52,120,196,.55)';ctx.setLineDash([6,4]);ctx.stroke();ctx.restore();
    }
    drawMapMarker(ctx,point,'#2f6fb2','学校打卡点');
  }
  if(state.point){
    drawMapMarker(ctx,mapScreen(state,state.point.latitude,state.point.longitude,size),'#c2703a',
                  mapSavedLabel(state));
  }
  if(state.picked)drawMapMarker(ctx,mapScreen(state,state.picked.latitude,state.picked.longitude,size),'#c0392b',
                                mapPendingLabel(state));
  const credit=mapCredit(state);
  if(credit){
    ctx.save();ctx.font='10px system-ui';ctx.textAlign='right';
    ctx.fillStyle='rgba(41,51,62,.6)';
    ctx.fillText(credit,size.width-8,size.height-6);
    ctx.restore();
  }
}
function mapPointLabel(point){
  const range=mapRange(mapState,point);
  return range?`${point.name} · ${Math.round(range.metres)} 米`:point.name;
}
function renderPoints(){
  const select=$('map-points');
  if(!select||!mapState)return;
  const points=mapState.points||[];
  const options=points.map(point=>{
    const option=document.createElement('option');
    option.value=point.id;
    option.textContent=mapPointLabel(point);
    return option;
  });
  if(mapState.point&&!points.some(point=>point.active)){
    // The replayed sample is not one of the saved points: a captured sample, or a deleted point.
    const option=document.createElement('option');
    option.value='';
    option.textContent='当前样本（未命名）';
    options.unshift(option);
  }
  select.replaceChildren(...options);
  select.value=mapState.active_id||'';
  select.disabled=!options.length;
  const active=points.find(point=>point.active);
  $('map-point-state').textContent=active
    ? `当前生效：${active.name}${active.saved_at?'（'+active.saved_at.slice(0,16).replace('T',' ')+'）':''}`
    : (mapState.point?'当前生效：未命名的样本。':'尚未保存任何选点：在地图上点击后保存。');
  // The name box follows the active point, but only when it actually changes: it used to be
  // rewritten on every redraw, and tile loads redraw constantly, so typing was being wiped.
  const activeId=active?active.id:'';
  if(mapNameFor!==activeId){
    mapNameFor=activeId;
    $('map-point-name').value=active?active.name:'';
  }
  $('map-point-rename').disabled=!active;
  $('map-point-delete').disabled=!active;
}
function renderMap(){
  const canvas=$('map-canvas');
  if(!canvas||!mapState)return;
  mapState.useTiles=$('map-tiles').checked;
  // 高德 has no zoom 19: past its top level the tiles come back blank, so the frame follows the
  // provider's own ceiling instead of the global one.
  mapState.zoom=Math.max(MAP_MIN_ZOOM,Math.min(mapMaxZoom(mapState),mapState.zoom));
  $('map-distance-badge').textContent=mapBadge(mapState);
  $('map-summary').textContent=mapState.reference
    ? '学校打卡点：'+(mapState.reference.address||'以学校任务为准')+'，允许半径约 '+
      (mapState.reference.radius_m?Math.round(mapState.reference.radius_m)+' 米':'未知')+'。点击地图放置标记。'
    : '尚未查询今日任务，地图上没有学校基准点；仍可先选点并保存，查询任务后即可核对距离。';
  $('map-save').disabled=!mapState.picked;
  renderPoints();
  const ctx=canvas.getContext?canvas.getContext('2d'):null;
  if(ctx)drawMap(ctx,canvas,mapState);
  // After the draw, never before: the status line reports the tile state the draw just settled.
  renderBasemapState(mapState);
}
function applyMapModel(model){
  const centre=model.reference||model.point||mapState?.center||{latitude:0,longitude:0};
  // A reload (saving or switching a point) keeps the provider the picker already settled on.
  mapState={...model,center:{latitude:centre.latitude,longitude:centre.longitude},
            zoom:mapState?.zoom||17,picked:null,tiles:mapState?.tiles||{},
            provider_index:mapState?.provider_index||0,
            basemap_stalled:false,basemap_stall:null};
  const dialog=$('map-dialog');
  if(dialog&&!dialog.open)dialog.showModal();
  renderMap();render();
}
function clearMapState(){
  if(mapState)mapDropTiles(mapState);
  mapState=null;
  $('map-save').disabled=true;
  $('map-distance-badge').textContent='未选择位置';
  const note=$('map-basemap-note');
  if(note){note.hidden=true;note.textContent='';note.classList.toggle('warn',false);}
  const retry=$('map-basemap-retry');
  if(retry)retry.hidden=true;
}
function closeMap(){
  clearMapState();
  const dialog=$('map-dialog');
  if(dialog&&dialog.open)dialog.close();
}
async function loadMapModel(){
  if(!api||!api.simulation_map)throw new Error('地图选点需要桌面程序支持，请更新后再试。');
  const model=await api.simulation_map();
  if(!model||model.ok===false)throw new Error(model?.message||'地图数据读取失败，请稍后重试。');
  return model;
}
async function openMap(){
  if(!state||syncedEpoch!==epoch){notify('定位设置尚未同步，请稍后重试。',true);return;}
  if(savedLocationSource()!=='simulation'){notify('请先把定位来源保存为模拟定位，再使用地图选点。',true);return;}
  try{applyMapModel(await loadMapModel());}
  catch(error){notify(error.message,true);}
}
async function reloadMap(){
  try{applyMapModel(await loadMapModel());}catch{closeMap();render();}
}
$('open-map-picker').onclick=openMap;
$('map-close').onclick=()=>{closeMap();render();};
$('map-dialog').addEventListener('close',()=>{clearMapState();render();});
$('map-zoom-in').onclick=()=>zoomMap(1);
$('map-zoom-out').onclick=()=>zoomMap(-1);
$('map-recenter').onclick=()=>{
  if(!mapState)return;
  const target=mapState.reference||mapState.point;
  if(target)mapState.center={latitude:target.latitude,longitude:target.longitude};
  renderMap();
};
$('map-tiles').addEventListener('change',()=>{
  if(!mapState)return;
  // Switching the basemap back on must clear a previous failure, not just the tiles.
  mapDropTiles(mapState);
  renderMap();
});
$('map-basemap-retry').onclick=()=>{
  // Back to the preferred provider with a clean slate: the manual version of the automatic retry,
  // for when the network came back after the dialog was already open.
  if(!mapState)return;
  mapState.provider_index=0;
  mapDropTiles(mapState);
  renderMap();
};
$('map-canvas').addEventListener('wheel',event=>{
  if(!mapState)return;
  event.preventDefault();
  zoomMap(event.deltaY<0?1:-1);
});
$('map-canvas').addEventListener('pointerdown',event=>{
  if(!mapState)return;
  const point=mapEventPoint(event);
  if(!point)return;
  mapDrag={x:point.x,y:point.y};
  mapSuppressPick=false;
  const canvas=$('map-canvas');
  canvas.setPointerCapture?.(event.pointerId);
  canvas.classList.toggle('dragging',true);
});
$('map-canvas').addEventListener('pointermove',event=>{
  if(!mapState||!mapDrag)return;
  const point=mapEventPoint(event);
  if(!point)return;
  const dx=point.x-mapDrag.x,dy=point.y-mapDrag.y;
  if(Math.abs(dx)<2&&Math.abs(dy)<2)return;   // a twitchy hand is still a click
  mapSuppressPick=true;
  mapDrag={x:point.x,y:point.y};
  panMap(dx,dy);
});
for(const ending of ['pointerup','pointercancel']){
  $('map-canvas').addEventListener(ending,()=>{
    mapDrag=null;
    $('map-canvas').classList.toggle('dragging',false);
  });
}
$('map-points').addEventListener('change',async()=>{
  const id=$('map-points').value;
  if(!mapState||!id||id===mapState.active_id)return;
  if(await act('simulation_point_select',{id}))await reloadMap();
});
$('map-point-name').addEventListener('input',()=>{if(mapState)renderMap();});
$('map-point-rename').onclick=async()=>{
  const active=(mapState?.points||[]).find(entry=>entry.active);
  if(!active)return;
  const name=$('map-point-name').value;
  if(await act('simulation_point_rename',{id:active.id,name})){
    mapNameFor=null;                    // refresh the box from the stored (cleaned) name
    await reloadMap();
  }
};
$('map-point-delete').onclick=()=>{
  const active=(mapState?.points||[]).find(entry=>entry.active);
  if(!active)return;
  confirmAction(`删除选点「${active.name}」？`,'删除只影响这一个选点；如果它是当前生效的点，会自动切换到列表里的下一个。',async()=>{
    if(await act('simulation_point_delete',{id:active.id}))await reloadMap();
  });
};
$('map-canvas').addEventListener('click',event=>{
  if(!mapState)return;
  if(mapSuppressPick){mapSuppressPick=false;return;}   // the click that ended a drag is not a pick
  const point=mapEventPoint(event);
  if(!point)return;
  const target=mapPointAt(mapState,mapSize($('map-canvas')),point.x,point.y);
  mapState.picked={latitude:mapRound(target.latitude),longitude:mapRound(target.longitude)};
  renderMap();
});
$('map-canvas').addEventListener('keydown',event=>{
  if(!mapState)return;
  if(event.key==='+'||event.key==='='){zoomMap(1);event.preventDefault();return;}
  if(event.key==='-'||event.key==='_'){zoomMap(-1);event.preventDefault();return;}
  const metres=event.shiftKey?200:50;
  const moves={ArrowLeft:[-metres,0],ArrowRight:[metres,0],ArrowUp:[0,metres],ArrowDown:[0,-metres]};
  const move=moves[event.key];
  if(!move)return;
  event.preventDefault();
  mapState.center={latitude:mapState.center.latitude+move[1]/111320,
                   longitude:mapState.center.longitude+move[0]/(111320*Math.cos(mapState.center.latitude*Math.PI/180))};
  renderMap();
});
$('map-save').onclick=async()=>{
  if(!mapState||!mapState.picked)return;
  const {latitude,longitude}=mapState.picked;
  if(await act('simulation_point_save',{latitude,longitude,name:$('map-point-name').value}))await reloadMap();
};

// Only the visual snapshot pauses. The Python tray loop keeps running independently.
function syncPolling(){
  if(document.hidden||hiddenInTray){
    if(pollTimer!==null)clearInterval(pollTimer);
    pollTimer=null;
  }else if(api&&pollTimer===null){
    pollTimer=setInterval(()=>{
      const dayChanged=updateDate();
      refresh(!dayChanged);
    },1500);
    updateDate();
    refresh();
  }
}
document.addEventListener('visibilitychange',syncPolling);
function connect(){if(api||!window.pywebview?.api)return;api=window.pywebview.api;syncPolling();}
window.addEventListener('pywebviewready',connect);
connect();
// Only the isolated preview server sets this query. Native production uses the bridge only.
if(new URLSearchParams(location.search).get('preview')==='1'){
  api={snapshot:async log=>{const r=await fetch('/api/state?log='+(log||''));if(!r.ok)throw Error();return r.json();},dispatch:async(action,payload)=>{const r=await fetch('/api/action',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action,payload})});if(!r.ok)throw Error();return r.json();},simulation_map:async()=>{const r=await fetch('/api/simulation-map');if(!r.ok)throw Error();return r.json();}};
  syncPolling();
}
setTimeout(()=>{if(!api)$('connection-error').hidden=false;},6000);
