"""Aggregate only; no generation hooks, chat exports or extra LLM requests."""
import ast
import asyncio
import hashlib
import json
import os
import re
import tempfile
import time
from collections import Counter, defaultdict, deque
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

TZ = timezone(timedelta(hours=8))
UNKNOWN = '未归因'
CAP = 24000
PATTERNS = {
    'dash': re.compile('——'),
    'contrast': re.compile(r'不是[^。！？\n]{1,25}(?:而是|，是)'),
    'confirm': re.compile(r'我记(?:下|住|牢|着)|这(?:句|话)[^。！？]{0,5}我(?:记|认|接|收)|这个我认|我接住了|收下了'),
    'summary': re.compile(r'说到底|归根结底|某种程度上|总之|总而言之|综上所述'),
    'question': re.compile(r'[?？][~～。！!」”）)]*$'),
}
MEDIA = re.compile(r'\[(?:Image|Voice|Video|Audio|File|Record|Sticker|图片|语音|视频|文件)(?:[:：][^\]]*)?\]', re.I)
SCENES = ('private', 'group')
_OBS_CMD_PAT = re.compile(r"^(?P<cmd>查看观察台日报)(?:\s*(?P<date>(?:20\d{2}[-/年])?\d{1,2}[-/月]\d{1,2}日?))?[？?。！!~～]*$")


def parse_command(text):
    """解析「查看观察台日报 [日期]」。返回 (是否指令, 日期 or None)。"""
    t = re.sub(r"\[@id:\d+;nickname:[^\]]*?\]", "", str(text or "")).strip()
    m = _OBS_CMD_PAT.match(t)
    if not m:
        return False, None
    raw = (m.group("date") or "").strip()
    if not raw:
        return True, None
    d = raw.replace("年", "-").replace("月", "-").replace("日", "").replace("/", "-")
    parts = [x for x in d.split("-") if x]
    try:
        if len(parts) == 3:
            y, mo, dd = int(parts[0]), int(parts[1]), int(parts[2])
        elif len(parts) == 2:
            y, mo, dd = datetime.now(TZ).year, int(parts[0]), int(parts[1])
        else:
            return True, None
        return True, date(y, mo, dd).isoformat()
    except Exception:
        return True, None


def literals(code):
    """Parse literal arguments only. Never evaluate sandbox code."""
    if not code or len(code) > 32768:
        return
    try:
        tree = ast.parse(code)
    except (ValueError, SyntaxError, RecursionError):
        return
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or getattr(node.func, 'id', '') != 'send_msg_text':
            continue
        arg = next((q.value for q in node.keywords if q.arg == 'message_text'),
                   node.args[1] if len(node.args) > 1 else None)
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            yield arg.value.strip()


class Sample:
    def __init__(self, address_re=None):
        self.c = Counter()
        self.address_re = address_re

    def text(self, text, repeated, known):
        c = self.c
        c['n'] += 1
        c['length'] += len(text)
        c['repeat'] += repeated
        c['coverage'] += known
        for key, rx in PATTERNS.items():
            c[key] += bool(rx.search(text))
        if self.address_re is not None:
            c['address'] += bool(self.address_re.search(text))

    def turn(self, parts):
        c = self.c
        c['media'] += parts == 0
        c['turns'] += parts > 0
        c['multi'] += parts > 1
        c['three'] += parts == 3
        c['parts'] += parts

    def stats(self):
        c = self.c
        n, t = c['n'], c['turns']
        def ratio(k, d, scale=100):
            return round(c[k] * scale / d, 2) if d else None
        out = dict(n=n, turns=t, avg_len=ratio('length', n, 1), avg_parts=ratio('parts', t, 1),
                   media=ratio('media', t + c['media']), multi=ratio('multi', t), three=ratio('three', t),
                   **{k: ratio(k, n) for k in [*PATTERNS, 'repeat', 'coverage']})
        out['address'] = ratio('address', n) if self.address_re is not None else None
        return out


def aggregate(rows, runs, address_re=None):
    matches = defaultdict(list)
    for run in runs:
        end = run['ts']
        start = end - min(240, max(0, run['ms'] or 0) / 1000) - 2
        for s in literals(run['code']):
            matches[run['k'], s].append((start, end + 2, run['model'] or UNKNOWN))
    overall = {s: Sample(address_re) for s in SCENES}
    models = {s: defaultdict(lambda: Sample(address_re)) for s in SCENES}
    recent = defaultdict(lambda: deque(maxlen=5))
    pending = {}

    def finish(k):
        scene, _, parts = pending.pop(k)
        overall[scene].turn(len(parts))
        # Model-specific turns require all parts attributed to one model.
        if len(set(parts)) == 1:
            models[scene][parts[0]].turn(len(parts))

    for r in rows:
        k, ts = r['k'], r['ts']
        scene = 'private' if k.startswith('onebot_v11-private_') else 'group'
        if k in pending and (r['interrupt'] or not 0 <= ts - pending[k][1] < 8):
            finish(k)
        raw = (r['body'] or '').strip()
        if not raw or raw.startswith(('[System', '[Sandbox', '[Debug]', '【人设哨兵】')):
            continue
        body = MEDIA.sub('', raw).strip()
        parts = pending[k][2] if k in pending else []
        pending[k] = (scene, ts, parts)
        if not body:
            continue
        bucket = matches.get((k, raw), [])
        hits = [a for a in bucket if a[0] <= ts <= a[1]]
        model = UNKNOWN
        if hits and len({a[2] for a in hits}) == 1:
            model = hits[0][2]
            bucket.remove(hits[0])
        parts.append(model)
        repeated = body in recent[k]
        recent[k].append(body)
        for sample in (overall[scene], models[scene][model]):
            sample.text(body, repeated, model != UNKNOWN)
    for k in list(pending):
        finish(k)
    return {s: {'stats': overall[s].stats(), 'models': {m: dict(v.stats(), media=None) for m, v in models[s].items()}} for s in SCENES}


def window(start, end, today):
    hi = date.fromisoformat(end) if end else today
    lo = date.fromisoformat(start) if start else hi - timedelta(days=6)
    if not date(2020, 1, 1) <= lo <= hi <= today or (hi - lo).days >= 31:
        raise ValueError('请选择不超过 31 天且不含未来日期的区间')
    return lo, hi


_cache = {}
_lock = asyncio.Lock()


async def collect(lo, hi, fresh=False):
    from tortoise import connections
    key = lo, hi
    if not fresh and key in _cache and time.monotonic() - _cache[key][0] < 90:
        return _cache[key][1]
    begin, end = [datetime.combine(d, datetime.min.time(), TZ).astimezone(timezone.utc)
                  for d in (lo, hi + timedelta(days=1))]
    query = connections.get('default').execute_query_dict
    rows = await query('''WITH timeline AS (
        SELECT id,chat_key AS k,create_time,sender_id,sender_name,content_text,
          lag(sender_id) OVER (PARTITION BY chat_key ORDER BY id) AS prev
        FROM chat_message WHERE create_time >= $1 AND create_time < $2 AND is_recalled=false
        AND chat_key ~ '^onebot_v11-(private|group)_' AND sender_name <> 'SYSTEM')
        SELECT k,extract(epoch from create_time)::float8 AS ts,content_text AS body,
        (prev IS DISTINCT FROM '-1') AS interrupt FROM timeline
        WHERE sender_id='-1' ORDER BY id LIMIT 24001''', [begin,end])
    runs = await query('''SELECT chat_key AS k,extract(epoch from create_time)::float8 AS ts,
        use_model AS model, exec_time_ms AS ms,code_text AS code FROM exec_code
        WHERE create_time >= $1 AND create_time < $2 AND success=true
        AND chat_key ~ '^onebot_v11-(private|group)_' AND code_text LIKE '%send_msg_text%'
        ORDER BY id LIMIT 24001''',[begin-timedelta(seconds=2),end+timedelta(seconds=242)])
    from . import core
    words = [w for w in re.split(r'[\s,，、]+', str(getattr(core._cfg(), 'OBSERVE_ADDRESS_WORDS', '') or '')) if w]
    address_re = re.compile('|'.join(map(re.escape, words))) if words else None
    out = await asyncio.to_thread(aggregate, rows[:CAP], runs[:CAP], address_re), max(len(rows),len(runs)) > CAP
    if len(_cache) >= 12:
        _cache.pop(next(iter(_cache)))
    _cache[key] = time.monotonic(), out
    return out


def save_snapshot(path, obj):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False, encoding='utf8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def freeze(payload, report, path, saved):
    scene = payload.get('scene')
    if scene not in SCENES or report['limited'] or payload.get('digest') != report['digest']:
        raise ValueError('预览已变化或采样被截断，请刷新后重试')
    stats = report['scenes'][scene]['now']
    if stats['n'] < 200 or report['end'] >= report['today']:
        raise ValueError('请选已结束的日期，且该场景至少有 200 条文本')
    new = {'start':report['start'], 'end':report['end'], 'stats':stats,
           'models':report['scenes'][scene]['models'], 'saved_at':datetime.now(TZ).isoformat()}
    if scene in saved:
        archive = path.with_name('approval-' + str(time.time_ns()) + '.json')
        save_snapshot(archive, saved)
    save_snapshot(path, {**saved,scene:new})


async def report(start='', end='', approval=None):
    from . import core
    async with _lock:
        today = datetime.now(TZ).date()
        lo, hi = window(start,end,today)
        old = core.load_baseline()
        try:
            a,b = window(old.get('from') or core._cfg().BASELINE_FROM,old.get('to') or core._cfg().BASELINE_TO,today)
        except ValueError:
            a = b = None
        now, cut = await collect(lo,hi,approval is not None)
        if a is not None:
            history, cut2 = await collect(a,b)
        else:
            history, cut2 = None, False
        path = core._data_dir() / 'approved_behavior_v1.json'
        saved = json.loads(path.read_text(encoding='utf8')) if path.exists() else {}
        data = dict(ok=True,start=str(lo),end=str(hi),today=str(today),
                    history_start=str(a) if a else None, history_end=str(b) if b else None,
                    limited=cut or cut2, scenes={s:dict(now=now[s]['stats'],
                    history=(history[s]['stats'] if history else None),
                    approved=saved.get(s),models=now[s]['models']) for s in SCENES})
        data['digest'] = hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()
        if approval is not None:
            freeze(approval,data,path,saved)
            return {'ok': True}
        return data


def register(router):
    from fastapi import Body, Depends
    from fastapi.responses import HTMLResponse
    from nekro_agent.services.user.deps import get_current_super_user

    @router.get('/observe',include_in_schema=False)
    async def page():
        return HTMLResponse(Path(__file__).with_name('observe.html').read_text(encoding='utf8'))

    @router.get('/api/observe')
    async def preview(start: str='',end: str=''):
        try:
            return await report(start,end)
        except ValueError:
            return {'ok':False,'error':'请检查日期及历史基线范围，最多 31 天'}

    @router.post('/api/observe/approve', dependencies=[Depends(get_current_super_user)])
    async def approve(payload: dict=Body(...)):
        try:
            return await report(str(payload.get('start','')),str(payload.get('end','')),payload)
        except ValueError as exc:
            return {'ok':False,'error':str(exc)}

    @router.get('/api/observe/settings')
    async def settings_get():
        from . import core
        cfg = core._cfg()
        keys = getattr(cfg, 'OBSERVE_REPORT_CHAT_KEYS', '') or cfg.REPORT_CHAT_KEYS or cfg.ALERT_CHAT_KEYS or ''
        return {'ok': True, 'enabled': bool(getattr(cfg, 'OBSERVE_REPORT_ENABLED', False)),
                'hour': int(getattr(cfg, 'OBSERVE_REPORT_HOUR', 23) or 0),
                'targets': [x.strip() for x in str(keys).replace('，', ',').split(',') if x.strip()]}

    @router.post('/api/observe/settings')
    async def settings_set(payload: dict=Body(default={})):
        from . import core
        from .plugin import plugin
        cfg = core._cfg()
        try:
            if 'enabled' in payload:
                cfg.OBSERVE_REPORT_ENABLED = bool(payload.get('enabled'))
            if 'hour' in payload:
                cfg.OBSERVE_REPORT_HOUR = max(0, min(23, int(payload.get('hour') or 0)))
            if 'chat_keys' in payload:
                cfg.OBSERVE_REPORT_CHAT_KEYS = str(payload.get('chat_keys') or '')
            plugin.save_config(cfg)
            return {'ok': True, 'enabled': bool(cfg.OBSERVE_REPORT_ENABLED), 'hour': int(cfg.OBSERVE_REPORT_HOUR)}
        except Exception as exc:
            return {'ok': False, 'error': str(exc)}

    @router.get('/api/observe/card.png', include_in_schema=False)
    async def card(day: str=''):
        from fastapi.responses import FileResponse
        from . import core
        target = day or datetime.now(TZ).date().isoformat()
        data = await report(target, target)
        path = core._data_dir() / 'observe_report_preview.png'
        from .observe_card import render_observe_card
        render_observe_card(data, path, title_font=str(getattr(core._cfg(), 'CARD_TITLE_FONT', 'smiley') or 'smiley'))
        return FileResponse(str(path), media_type='image/png')

    @router.post('/api/observe/report/send')
    async def send(payload: dict=Body(default={})):
        try:
            return {'ok': True, 'result': await send_daily_report(payload.get('day') or None, payload.get('chat_keys'))}
        except ValueError as exc:
            return {'ok': False, 'error': str(exc)}


async def send_daily_report(day=None, chat_keys=None):
    """生成并发送观察台日报卡片；只发给配置的会话。"""
    from . import core
    from .plugin import plugin
    cfg = core._cfg()
    keys_raw = chat_keys if chat_keys is not None else (getattr(cfg, 'OBSERVE_REPORT_CHAT_KEYS', '') or cfg.REPORT_CHAT_KEYS or cfg.ALERT_CHAT_KEYS or '')
    keys = [x.strip() for x in str(keys_raw).replace('，', ',').split(',') if x.strip()]
    if not keys:
        return {'ok': False, 'error': '没有配置观察台日报的会话'}
    target = str(day or datetime.now(TZ).date().isoformat())
    data = await report(target, target)
    priv = int(((data.get('scenes') or {}).get('private') or {}).get('now', {}).get('n', 0) or 0)
    grp = int(((data.get('scenes') or {}).get('group') or {}).get('now', {}).get('n', 0) or 0)
    if priv + grp <= 0:
        return {'ok': False, 'error': '当天没有可统计的发言', 'day': target}
    path = core._data_dir() / 'observe_report.png'
    from .observe_card import render_observe_card
    render_observe_card(data, path, title_font=str(getattr(cfg, 'CARD_TITLE_FONT', 'smiley') or 'smiley'))
    from nekro_agent.api import message as message_api
    from nekro_agent.schemas.agent_ctx import AgentCtx
    sent = []
    for key in keys:
        try:
            ctx = await AgentCtx.create_by_chat_key(chat_key=key)
            head = f"自然交互观察 · {target} 日报\n私聊 {priv} 条 · 群聊 {grp} 条\n指标说明见卡片底部；只统计趋势，不是人格分数。"
            await message_api.send_text(key, head, ctx, record=False)
            await message_api.send_image(key, core.publish_image(str(path), key), ctx, record=False)
            sent.append(key)
        except Exception as exc:
            plugin.logger.warning(f"[persona_guard] 观察台日报发送失败 {key}: {exc}")
    return {'ok': bool(sent), 'sent': sent, 'day': target}


async def daily_loop():
    """每天到点发一张观察台日报；按 last_observe_report_day 去重。"""
    from . import core
    from .plugin import plugin
    await asyncio.sleep(30)
    while True:
        try:
            cfg = core._cfg()
            if bool(getattr(cfg, 'OBSERVE_REPORT_ENABLED', False)):
                now = datetime.now(TZ)
                hour = int(getattr(cfg, 'OBSERVE_REPORT_HOUR', 23) or 0)
                keys_raw = getattr(cfg, 'OBSERVE_REPORT_CHAT_KEYS', '') or cfg.REPORT_CHAT_KEYS or cfg.ALERT_CHAT_KEYS or ''
                if str(keys_raw).strip() and now.hour >= hour:
                    state = core.load_state()
                    day = now.date().isoformat()
                    if state.get('last_observe_report_day') != day:
                        result = await send_daily_report(day)
                        if result.get('ok'):
                            state = core.load_state()
                            state['last_observe_report_day'] = day
                            core.save_state(state)
                            plugin.logger.info(f"[persona_guard] 观察台日报已发送: {day}")
                        else:
                            plugin.logger.warning(f"[persona_guard] 观察台日报未发送: {result.get('error') or result}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            plugin.logger.warning(f"[persona_guard] 观察台日报异常: {exc}")
        await asyncio.sleep(600)
