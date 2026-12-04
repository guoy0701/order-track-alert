#!/usr/bin/env python3
"""order-track-alert：外贸订单物流自动追踪与异常预警。

一张订单表（CSV，Excel 可直接另存/打开） → 按运单号查物流 → 按规则判异常 →
同一异常只提醒一次 → 状态回写订单表 → 推送钉钉群 → 生成 HTML 看板。

只用 Python 标准库。默认 mock 查询源（离线样例数据），不调用任何收费接口。
"""
import argparse
import base64
import csv
import datetime as dt
import hashlib
import hmac
import html
import json
import os
import shutil
import sys
import time
import urllib.parse
import urllib.request

# ---------------------------------------------------------------- 常量

STATUS_CN = {
    'NotFound': '查询不到',
    'InfoReceived': '已揽收信息',
    'InTransit': '运输中',
    'AvailableForPickup': '到达待取',
    'OutForDelivery': '派送中',
    'DeliveryFailure': '投递失败',
    'Delivered': '已签收',
    'Exception': '异常',
    'Expired': '轨迹过期',
    'QueryFailed': '查询失败',
    'NoNumber': '没有运单号',
}

DEFAULT_RULES = {
    'no_number_days': 2,        # 发货后几天还没填运单号 → 提醒
    'not_found_days': 3,        # 发货后几天仍查询不到 → 单号可能填错
    'stale_days': 5,            # 轨迹几天没更新 → 停滞
    'stale_days_by_country': {'US': 4, 'GB': 4, 'DE': 5, 'AU': 6, 'BR': 8},
    'pickup_days': 3,           # 到达待取超过几天 → 提醒客户取件
    'remind_hours': 48,         # 同一异常没解决，隔多久再提醒一次（0=只提醒一次）
    'fail_alert_after': 3,      # 接口连续失败几次才报警（避免偶发抖动刷屏）
    # 轨迹描述里出现这些词就单独提醒（外贸件最常见的是清关扣件和退回）
    'hold_keywords': ['on hold', 'held by customs', 'clearance delay', 'returned to sender',
                      'return to shipper', 'refused', '扣关', '退回', '清关延误', '拒收'],
}

LEVEL_ORDER = {'高': 0, '中': 1, '低': 2}

OUT_COLUMNS = ['物流状态', '最新轨迹', '轨迹时间', '运输天数', '预警']


# ---------------------------------------------------------------- 工具

def parse_date(s):
    s = (s or '').strip()
    if not s:
        return None
    for fmt in ('%Y-%m-%d', '%Y/%m/%d', '%Y-%m-%d %H:%M', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M:%S'):
        try:
            return dt.datetime.strptime(s[:19].replace('Z', ''), fmt)
        except ValueError:
            continue
    try:
        return dt.datetime.fromisoformat(s.replace('Z', '+00:00')).replace(tzinfo=None)
    except ValueError:
        return None


def days_between(a, b):
    if not a or not b:
        return None
    return (b - a).total_seconds() / 86400.0


def read_orders(path):
    with open(path, encoding='utf-8-sig', newline='') as f:
        rows = list(csv.DictReader(f))
    need = ['订单号', '运单号', '发货日期']
    if rows:
        miss = [k for k in need if k not in rows[0]]
        if miss:
            raise SystemExit(f'订单表缺少列：{"、".join(miss)}（至少要有 订单号、运单号、发货日期）')
    return rows


def write_orders(path, rows):
    cols = []
    for r in rows:
        for k in r:
            if k not in cols:
                cols.append(k)
    for k in OUT_COLUMNS:
        if k not in cols:
            cols.append(k)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8-sig', newline='') as f:   # utf-8-sig：Excel 双击打开不乱码
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, '') for k in cols})
    os.replace(tmp, path)


# ---------------------------------------------------------------- 查询源

class MockProvider:
    """离线样例：从 JSON 文件读每个运单号的最新状态，用于演示和测试。"""
    name = 'mock'

    def __init__(self, path):
        with open(path, encoding='utf-8') as f:
            self.data = json.load(f)

    def query(self, numbers):
        out = {}
        for n in numbers:
            v = self.data.get(n)
            if v is None:
                out[n] = {'status': 'NotFound', 'desc': '', 'time': None}
            elif v.get('fail'):
                out[n] = {'error': v.get('fail')}
            else:
                out[n] = {'status': v['status'], 'desc': v.get('desc', ''), 'time': v.get('time')}
        return out


class Track17Provider:
    """17TRACK 开放接口 v2.2（需要自己的 17token；按官方文档字段编写）。
    先 register 再 gettrackinfo；一次最多 40 个单号。"""
    name = '17track'
    BASE = 'https://api.17track.net/track/v2.2/'

    def __init__(self, token, timeout=20):
        self.token = token
        self.timeout = timeout

    def _post(self, path, payload):
        req = urllib.request.Request(self.BASE + path, data=json.dumps(payload).encode(),
                                     headers={'17token': self.token, 'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return json.loads(r.read().decode('utf-8'))

    def query(self, numbers):
        out = {}
        for i in range(0, len(numbers), 40):
            batch = [{'number': n} for n in numbers[i:i + 40]]
            self._post('register', batch)          # 已注册过的会进 rejected，不影响查询
            data = self._post('gettrackinfo', batch).get('data') or {}
            for a in data.get('accepted') or []:
                ti = a.get('track_info') or {}
                ls = (ti.get('latest_status') or {}).get('status') or 'NotFound'
                ev = ti.get('latest_event') or {}
                out[a.get('number')] = {'status': ls, 'desc': ev.get('description') or '',
                                        'time': ev.get('time_iso') or ev.get('time_utc')}
            for rj in data.get('rejected') or []:
                n = rj.get('number')
                if n not in out:
                    out[n] = {'error': (rj.get('error') or {}).get('message') or 'rejected'}
        return out


def query_with_retry(provider, numbers, tries=3, backoff=1.5, sleep=time.sleep):
    """整批查询失败就退避重试；最后仍失败的单号标成 error，不当成物流异常。"""
    last = None
    for k in range(tries):
        try:
            return provider.query(numbers)
        except Exception as e:  # 网络超时、接口 5xx 等
            last = e
            if k < tries - 1:
                sleep(backoff * (2 ** k))
    return {n: {'error': f'接口失败：{last}'} for n in numbers}


# ---------------------------------------------------------------- 规则

def evaluate(order, track, today, rules, fail_count=0):
    """返回 (状态码, 预警列表)。预警 = [{'rule','level','text'}]"""
    alerts = []
    shipped = parse_date(order.get('发货日期'))
    promise = parse_date(order.get('承诺到达日期'))
    country = (order.get('目的国') or '').strip().upper()
    number = (order.get('运单号') or '').strip()

    if not number:
        status = 'NoNumber'
        if shipped and days_between(shipped, today) >= rules['no_number_days']:
            alerts.append({'rule': 'no_number', 'level': '中',
                           'text': f'发货 {int(days_between(shipped, today))} 天还没填运单号'})
        return status, alerts

    if track is None or 'error' in track:
        status = 'QueryFailed'
        if fail_count >= rules['fail_alert_after']:
            alerts.append({'rule': 'query_failed', 'level': '低',
                           'text': f'连续 {fail_count} 次查不到结果：{(track or {}).get("error", "")[:60]}'})
        return status, alerts

    status = track.get('status') or 'NotFound'
    last = parse_date(track.get('time'))

    if status == 'Delivered':
        return status, alerts

    if status == 'NotFound':
        if shipped and days_between(shipped, today) >= rules['not_found_days']:
            alerts.append({'rule': 'not_found', 'level': '中',
                           'text': f'发货 {int(days_between(shipped, today))} 天仍查不到轨迹，单号或承运商可能填错'})
    if status in ('Exception', 'DeliveryFailure', 'Expired'):
        alerts.append({'rule': 'exception', 'level': '高',
                       'text': f'{STATUS_CN.get(status, status)}：{track.get("desc", "")[:60]}'})
    desc_l = (track.get('desc') or '').lower()
    hit = next((k for k in rules.get('hold_keywords') or [] if k.lower() in desc_l), None)
    if hit and status not in ('Exception', 'DeliveryFailure', 'Expired'):
        alerts.append({'rule': 'hold', 'level': '高',
                       'text': f'轨迹出现“{hit}”：{track.get("desc", "")[:60]}'})
    if status == 'AvailableForPickup' and last and days_between(last, today) >= rules['pickup_days']:
        alerts.append({'rule': 'pickup', 'level': '中',
                       'text': f'到达待取已 {int(days_between(last, today))} 天，请提醒客户取件，超期会退回'})
    stale_limit = rules['stale_days_by_country'].get(country, rules['stale_days'])
    if status in ('InfoReceived', 'InTransit', 'OutForDelivery') and last \
            and days_between(last, today) >= stale_limit:
        alerts.append({'rule': 'stale', 'level': '中',
                       'text': f'轨迹 {int(days_between(last, today))} 天没更新（{country or "默认"}阈值 {stale_limit} 天）'})
    if promise and today.date() > promise.date():
        alerts.append({'rule': 'overdue', 'level': '高',
                       'text': f'超过承诺到达日 {(today.date() - promise.date()).days} 天未签收'})
    return status, alerts


# ---------------------------------------------------------------- 去重

def alert_key(number_or_order, alert, status):
    return f'{number_or_order}|{alert["rule"]}|{status}'


def dedup(alerts_by_order, state, now_ts, remind_hours):
    """state: {'sent': {key: ts}, 'fail': {number: n}}；返回本次要推送的预警。
    同一 (单号, 规则, 状态) 只推一次；remind_hours>0 时没解决的隔这么久再推一次。
    已经不再触发的 key 从 state 里清掉，以后再出现会当新异常重新提醒。"""
    sent = state.setdefault('sent', {})
    to_push, alive = [], set()
    for oid, items in alerts_by_order.items():
        for a in items:
            k = a['key']
            alive.add(k)
            prev = sent.get(k)
            if prev is None or (remind_hours and now_ts - prev >= remind_hours * 3600):
                to_push.append(dict(a, order=oid, repeat=prev is not None))
                sent[k] = now_ts
    for k in list(sent):
        if k not in alive:
            del sent[k]
    to_push.sort(key=lambda a: (LEVEL_ORDER.get(a['level'], 9), a['order']))
    return to_push


def load_state(path):
    if path and os.path.exists(path):
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    return {'sent': {}, 'fail': {}}


def save_state(path, state):
    if not path:
        return
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


# ---------------------------------------------------------------- 钉钉

def dingtalk_sign_url(webhook, secret, ts_ms=None):
    """钉钉自定义机器人“加签”：sign = base64(HmacSHA256(secret, f'{ts}\\n{secret}'))，再 urlencode。"""
    if not secret:
        return webhook
    ts_ms = ts_ms or int(time.time() * 1000)
    s = f'{ts_ms}\n{secret}'.encode('utf-8')
    sign = base64.b64encode(hmac.new(secret.encode('utf-8'), s, hashlib.sha256).digest()).decode()
    sep = '&' if '?' in webhook else '?'
    return f'{webhook}{sep}timestamp={ts_ms}&sign={urllib.parse.quote_plus(sign)}'


def build_message(pushes, orders_by_id, summary, today):
    lines = [f'### 物流预警 {today:%m-%d %H:%M}',
             f'在途 {summary["in_transit"]} 单 · 今日签收 {summary["delivered_today"]} 单 · '
             f'新预警 **{len(pushes)}** 条', '']
    grouped = {}
    for a in pushes:                                   # 同一订单的多条预警合成一段
        grouped.setdefault(a['order'], []).append(a)
    for oid, items in grouped.items():
        o = orders_by_id.get(oid, {})
        who = o.get('业务员') or '未分配'
        lv = min((a['level'] for a in items), key=lambda x: LEVEL_ORDER.get(x, 9))
        lines.append(f'- 【{lv}】{oid} {o.get("客户", "")} → {o.get("目的国", "")}'
                     f'｜{o.get("承运商", "")} {o.get("运单号", "") or "—"}｜跟进：{who}  ')
        for a in items:
            tag = '（再次提醒）' if a.get('repeat') else ''
            lines.append(f'  {a["text"]}{tag}  ')
    if not pushes:
        lines.append('今天没有新的异常。')
    return '\n'.join(lines)


def send_dingtalk(webhook, secret, title, text, timeout=15):
    url = dingtalk_sign_url(webhook, secret)
    body = json.dumps({'msgtype': 'markdown', 'markdown': {'title': title, 'text': text}}).encode()
    req = urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        res = json.loads(r.read().decode('utf-8'))
    if res.get('errcode') not in (0, None):
        raise RuntimeError(f'钉钉返回错误：{res}')
    return res


# ---------------------------------------------------------------- 看板

def build_dashboard(rows, pushes, summary, today):
    e = html.escape
    by_status, by_carrier = {}, {}
    for r in rows:
        by_status[r['物流状态']] = by_status.get(r['物流状态'], 0) + 1
        c = r.get('承运商') or '未填'
        d = by_carrier.setdefault(c, {'n': 0, 'alerts': 0, 'days': []})
        d['n'] += 1
        d['alerts'] += 1 if r.get('预警') else 0
        if r.get('运输天数'):
            d['days'].append(float(r['运输天数']))
    cards = ''.join(f'<div class="card"><b>{v}</b><span>{e(k)}</span></div>'
                    for k, v in sorted(by_status.items(), key=lambda x: -x[1]))
    carr = ''.join(
        f'<tr><td>{e(k)}</td><td>{v["n"]}</td><td>{v["alerts"]}</td>'
        f'<td>{(sum(v["days"]) / len(v["days"])):.1f}</td></tr>' if v['days'] else
        f'<tr><td>{e(k)}</td><td>{v["n"]}</td><td>{v["alerts"]}</td><td>—</td></tr>'
        for k, v in sorted(by_carrier.items()))
    al = ''.join(
        f'<tr class="lv{LEVEL_ORDER.get(a["level"], 2)}"><td>{e(a["level"])}</td><td>{e(a["order"])}</td>'
        f'<td>{e(a["text"])}{"（再次）" if a.get("repeat") else ""}</td></tr>' for a in pushes) \
        or '<tr><td colspan="3">没有新预警</td></tr>'
    tb = ''.join(
        '<tr>' + ''.join(f'<td>{e(str(r.get(k, "")))}</td>' for k in
                         ['订单号', '客户', '目的国', '承运商', '运单号', '发货日期', '承诺到达日期',
                          '物流状态', '运输天数', '预警']) + '</tr>' for r in rows)
    return f'''<!doctype html><meta charset="utf-8"><title>物流看板</title>
<style>
body{{font-family:"Microsoft YaHei",system-ui,sans-serif;margin:24px;color:#222;background:#f6f7f9}}
h1{{font-size:22px;margin:0 0 4px}} .sub{{color:#666;margin-bottom:16px}}
.cards{{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:18px}}
.card{{background:#fff;border-radius:8px;padding:12px 18px;box-shadow:0 1px 3px #0001;min-width:90px}}
.card b{{font-size:26px;display:block}} .card span{{color:#666;font-size:13px}}
table{{border-collapse:collapse;background:#fff;width:100%;margin-bottom:18px;font-size:13px}}
td,th{{border-bottom:1px solid #eee;padding:7px 9px;text-align:left}} th{{background:#fafafa}}
.lv0 td:first-child{{color:#fff;background:#d93026}} .lv1 td:first-child{{background:#fbbc04}}
h2{{font-size:16px;margin:18px 0 8px}} .grid{{display:grid;grid-template-columns:2fr 1fr;gap:18px}}
</style>
<h1>外贸订单物流看板</h1>
<div class="sub">更新于 {today:%Y-%m-%d %H:%M} · 共 {len(rows)} 单 · 在途 {summary["in_transit"]} · 本次新预警 {len(pushes)} 条</div>
<div class="cards">{cards}</div>
<div class="grid"><div><h2>本次预警（同一异常只提醒一次）</h2>
<table><tr><th>级别</th><th>订单</th><th>说明</th></tr>{al}</table></div>
<div><h2>承运商表现</h2><table><tr><th>承运商</th><th>单数</th><th>有预警</th><th>平均天数（含在途）</th></tr>{carr}</table></div></div>
<h2>订单明细（已回写状态）</h2>
<table><tr><th>订单号</th><th>客户</th><th>目的国</th><th>承运商</th><th>运单号</th><th>发货</th><th>承诺到达</th><th>状态</th><th>运输天数</th><th>预警</th></tr>{tb}</table>
'''


# ---------------------------------------------------------------- 主流程

def run(orders_path, provider, today, rules, state_path=None, out_dir='.',
        webhook=None, secret=None, write_back=True, sleep=time.sleep):
    rows = read_orders(orders_path)
    state = load_state(state_path)
    fails = state.setdefault('fail', {})
    numbers = sorted({(r.get('运单号') or '').strip() for r in rows if (r.get('运单号') or '').strip()
                      and r.get('物流状态') != '已签收'})
    tracks = query_with_retry(provider, numbers, sleep=sleep) if numbers else {}

    alerts_by_order, summary = {}, {'in_transit': 0, 'delivered_today': 0}
    for r in rows:
        oid = r.get('订单号') or ''
        n = (r.get('运单号') or '').strip()
        if r.get('物流状态') == '已签收':          # 已签收的不再查询，节省接口额度
            continue
        t = tracks.get(n)
        if n and (t is None or 'error' in t):
            fails[n] = fails.get(n, 0) + 1
        elif n:
            fails.pop(n, None)
        status, alerts = evaluate(r, t, today, rules, fails.get(n, 0))
        if status == 'QueryFailed' and r.get('物流状态'):
            pass                                   # 查询失败时保留上次状态，不覆盖
        else:
            r['物流状态'] = STATUS_CN.get(status, status)
            if t and 'error' not in t:
                r['最新轨迹'] = (t.get('desc') or '')[:80]
                r['轨迹时间'] = t.get('time') or ''
        shipped = parse_date(r.get('发货日期'))
        end = parse_date(t.get('time')) if status == 'Delivered' and t else today
        if shipped and end:
            r['运输天数'] = f'{max(0.0, days_between(shipped, end)):.1f}'
        if status == 'Delivered':
            last = parse_date(t.get('time'))
            if last and last.date() == today.date():
                summary['delivered_today'] += 1
        elif status not in ('NoNumber',):
            summary['in_transit'] += 1
        for a in alerts:
            a['key'] = alert_key(n or oid, a, status)
        alerts_by_order[oid] = alerts
        r['预警'] = '；'.join(f'[{a["level"]}]{a["text"]}' for a in alerts)

    pushes = dedup(alerts_by_order, state, int(today.timestamp()), rules['remind_hours'])
    orders_by_id = {r.get('订单号'): r for r in rows}
    msg = build_message(pushes, orders_by_id, summary, today)
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, 'dingtalk_message.md'), 'w', encoding='utf-8') as f:
        f.write(msg)
    with open(os.path.join(out_dir, 'dashboard.html'), 'w', encoding='utf-8') as f:
        f.write(build_dashboard(rows, pushes, summary, today))
    sent = False
    if webhook and pushes:
        send_dingtalk(webhook, secret, '物流预警', msg)
        sent = True
    if write_back:
        bak = orders_path + '.bak'
        shutil.copyfile(orders_path, bak)
        write_orders(orders_path, rows)
    save_state(state_path, state)
    return {'orders': len(rows), 'queried': len(numbers), 'pushes': pushes, 'sent': sent,
            'summary': summary, 'message': msg}


def main(argv=None):
    ap = argparse.ArgumentParser(description='外贸订单物流自动追踪与异常预警')
    ap.add_argument('orders', help='订单表 CSV（UTF-8 或 UTF-8 BOM）')
    ap.add_argument('--provider', choices=['mock', '17track'], default='mock')
    ap.add_argument('--mock-file', default=os.path.join(os.path.dirname(__file__), 'sample', 'mock_tracking.json'))
    ap.add_argument('--rules', help='规则 JSON，覆盖默认阈值')
    ap.add_argument('--state', default='alert_state.json', help='去重状态文件')
    ap.add_argument('--out', default='out', help='看板和消息输出目录')
    ap.add_argument('--today', help='指定“今天”（演示/补跑用），如 2026-12-04 09:00')
    ap.add_argument('--no-write-back', action='store_true', help='不回写订单表')
    ap.add_argument('--send', action='store_true',
                    help='真的推送钉钉（读环境变量 DINGTALK_WEBHOOK、DINGTALK_SECRET）；不加只生成消息文件')
    a = ap.parse_args(argv)

    rules = dict(DEFAULT_RULES)
    if a.rules:
        with open(a.rules, encoding='utf-8') as f:
            rules.update(json.load(f))
    today = parse_date(a.today) if a.today else dt.datetime.now()
    if a.provider == '17track':
        tok = os.environ.get('TRACK17_TOKEN')
        if not tok:
            raise SystemExit('用 17track 查询源要先设置环境变量 TRACK17_TOKEN')
        provider = Track17Provider(tok)
    else:
        provider = MockProvider(a.mock_file)
    webhook = os.environ.get('DINGTALK_WEBHOOK') if a.send else None
    if a.send and not webhook:
        raise SystemExit('加了 --send 但没设置 DINGTALK_WEBHOOK')
    res = run(a.orders, provider, today, rules, a.state, a.out, webhook,
              os.environ.get('DINGTALK_SECRET'), write_back=not a.no_write_back)
    print(f'订单 {res["orders"]} 单，查询 {res["queried"]} 个运单号，新预警 {len(res["pushes"])} 条，'
          f'{"已推送钉钉" if res["sent"] else "未推送（消息见 " + os.path.join(a.out, "dingtalk_message.md") + "）"}')
    for p in res['pushes']:
        print(f'  [{p["level"]}] {p["order"]} {p["text"]}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
