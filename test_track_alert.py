import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import shutil
import tempfile
import unittest
import urllib.parse

import track_alert as ta

HERE = os.path.dirname(os.path.abspath(__file__))
TODAY = dt.datetime(2026, 12, 4, 9, 0)


def order(**kw):
    o = {'订单号': 'SO-1', '客户': 'C', '目的国': 'US', '承运商': 'DHL', '运单号': 'N1',
         '发货日期': '2026-11-28', '承诺到达日期': '2026-12-10', '业务员': 'Lily'}
    o.update(kw)
    return o


def rules_of(alerts):
    return sorted(a['rule'] for a in alerts)


class Rules(unittest.TestCase):
    R = dict(ta.DEFAULT_RULES)

    def test_no_number(self):
        st, al = ta.evaluate(order(运单号=''), None, TODAY, self.R)
        self.assertEqual(st, 'NoNumber')
        self.assertEqual(rules_of(al), ['no_number'])
        st, al = ta.evaluate(order(运单号='', 发货日期='2026-12-03'), None, TODAY, self.R)
        self.assertEqual(al, [])

    def test_not_found(self):
        st, al = ta.evaluate(order(), {'status': 'NotFound', 'time': None}, TODAY, self.R)
        self.assertEqual(rules_of(al), ['not_found'])
        _, al = ta.evaluate(order(发货日期='2026-12-03'), {'status': 'NotFound'}, TODAY, self.R)
        self.assertEqual(al, [])

    def test_exception_and_overdue(self):
        _, al = ta.evaluate(order(承诺到达日期='2026-12-01'),
                            {'status': 'Exception', 'desc': 'address', 'time': '2026-12-03T10:00:00'},
                            TODAY, self.R)
        self.assertEqual(rules_of(al), ['exception', 'overdue'])
        self.assertTrue(all(a['level'] == '高' for a in al))

    def test_stale_threshold_by_country(self):
        t = {'status': 'InTransit', 'desc': 'x', 'time': '2026-11-29T09:00:00'}   # 5 天
        _, al = ta.evaluate(order(目的国='US'), t, TODAY, self.R)      # US 4 天
        self.assertEqual(rules_of(al), ['stale'])
        _, al = ta.evaluate(order(目的国='BR'), t, TODAY, self.R)      # BR 8 天
        self.assertEqual(al, [])

    def test_hold_keyword(self):
        t = {'status': 'InTransit', 'desc': 'Shipment ON HOLD at customs', 'time': '2026-12-03T09:00:00'}
        _, al = ta.evaluate(order(), t, TODAY, self.R)
        self.assertEqual(rules_of(al), ['hold'])

    def test_pickup(self):
        t = {'status': 'AvailableForPickup', 'desc': 'x', 'time': '2026-11-30T09:00:00'}
        _, al = ta.evaluate(order(), t, TODAY, self.R)
        self.assertEqual(rules_of(al), ['pickup'])

    def test_delivered_never_alerts(self):
        _, al = ta.evaluate(order(承诺到达日期='2026-11-01'),
                            {'status': 'Delivered', 'time': '2026-12-03T10:00:00'}, TODAY, self.R)
        self.assertEqual(al, [])

    def test_query_failed_needs_consecutive(self):
        _, al = ta.evaluate(order(), {'error': '503'}, TODAY, self.R, fail_count=2)
        self.assertEqual(al, [])
        st, al = ta.evaluate(order(), {'error': '503'}, TODAY, self.R, fail_count=3)
        self.assertEqual((st, rules_of(al)), ('QueryFailed', ['query_failed']))


class Dedup(unittest.TestCase):
    def a(self, k):
        return {'SO-1': [{'rule': 'stale', 'level': '中', 'text': 't', 'key': k}]}

    def test_once_then_remind_then_reset(self):
        st = {}
        self.assertEqual(len(ta.dedup(self.a('N1|stale|InTransit'), st, 1000, 48)), 1)
        self.assertEqual(len(ta.dedup(self.a('N1|stale|InTransit'), st, 1000 + 3600, 48)), 0)
        again = ta.dedup(self.a('N1|stale|InTransit'), st, 1000 + 48 * 3600, 48)
        self.assertEqual(len(again), 1)
        self.assertTrue(again[0]['repeat'])
        ta.dedup({}, st, 1000 + 49 * 3600, 48)                  # 异常消失 → 清掉
        self.assertEqual(st['sent'], {})
        self.assertEqual(len(ta.dedup(self.a('N1|stale|InTransit'), st, 1000 + 50 * 3600, 48)), 1)

    def test_remind_zero_means_once(self):
        st = {}
        ta.dedup(self.a('k'), st, 0, 0)
        self.assertEqual(ta.dedup(self.a('k'), st, 10 ** 9, 0), [])

    def test_status_change_is_new_alert(self):
        st = {}
        ta.dedup(self.a('N1|stale|InTransit'), st, 0, 0)
        self.assertEqual(len(ta.dedup(self.a('N1|stale|OutForDelivery'), st, 1, 0)), 1)


class Retry(unittest.TestCase):
    def test_retry_then_success(self):
        calls = []

        class P:
            def query(self, ns):
                calls.append(1)
                if len(calls) < 3:
                    raise TimeoutError('timeout')
                return {n: {'status': 'InTransit'} for n in ns}
        waits = []
        r = ta.query_with_retry(P(), ['A'], tries=3, backoff=1, sleep=waits.append)
        self.assertEqual(r['A']['status'], 'InTransit')
        self.assertEqual(waits, [1, 2])

    def test_all_fail_marks_error(self):
        class P:
            def query(self, ns):
                raise OSError('down')
        r = ta.query_with_retry(P(), ['A', 'B'], tries=2, sleep=lambda s: None)
        self.assertIn('error', r['A'])
        self.assertIn('error', r['B'])


class DingTalk(unittest.TestCase):
    def test_sign(self):
        url = ta.dingtalk_sign_url('https://oapi.dingtalk.com/robot/send?access_token=x', 'SECxyz', 1700000000000)
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        self.assertEqual(q['timestamp'], ['1700000000000'])
        want = base64.b64encode(hmac.new(b'SECxyz', b'1700000000000\nSECxyz', hashlib.sha256).digest()).decode()
        self.assertEqual(q['sign'], [want])
        self.assertEqual(ta.dingtalk_sign_url('https://h/x', None), 'https://h/x')


class Track17(unittest.TestCase):
    def test_parse(self):
        p = ta.Track17Provider('tok')
        sent = []

        def fake_post(path, payload):
            sent.append(path)
            if path == 'register':
                return {}
            return {'data': {'accepted': [{'number': 'A', 'track_info': {
                'latest_status': {'status': 'InTransit'},
                'latest_event': {'description': 'Departed', 'time_iso': '2026-12-03T10:00:00+08:00'}}}],
                'rejected': [{'number': 'B', 'error': {'message': 'invalid'}}]}}
        p._post = fake_post
        r = p.query(['A', 'B'])
        self.assertEqual(sent, ['register', 'gettrackinfo'])
        self.assertEqual(r['A']['status'], 'InTransit')
        self.assertEqual(r['B'], {'error': 'invalid'})


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.orders = os.path.join(self.d, 'orders.csv')
        shutil.copyfile(os.path.join(HERE, 'sample', 'orders.csv'), self.orders)
        self.prov = ta.MockProvider(os.path.join(HERE, 'sample', 'mock_tracking.json'))

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def go(self, when):
        return ta.run(self.orders, self.prov, when, dict(ta.DEFAULT_RULES),
                      os.path.join(self.d, 'state.json'), os.path.join(self.d, 'out'),
                      sleep=lambda s: None)

    def test_sample_run_and_dedup(self):
        r1 = self.go(TODAY)
        got = sorted((p['order'], p['rule']) for p in r1['pushes'])
        self.assertEqual(got, [('SO-24101', 'hold'), ('SO-24101', 'overdue'), ('SO-24103', 'exception'),
                               ('SO-24105', 'stale'), ('SO-24107', 'no_number'), ('SO-24108', 'pickup')])
        self.assertEqual(r1['summary']['delivered_today'], 1)
        with open(self.orders, 'rb') as f:
            self.assertTrue(f.read(3) == b'\xef\xbb\xbf')       # Excel 友好
        rows = ta.read_orders(self.orders)
        by = {r['订单号']: r for r in rows}
        self.assertEqual(by['SO-24104']['物流状态'], '已签收')
        self.assertEqual(by['SO-24109']['物流状态'], '查询失败')
        self.assertIn('业务员', rows[0])                           # 原有列保留
        self.assertTrue(os.path.exists(self.orders + '.bak'))
        self.assertTrue(os.path.exists(os.path.join(self.d, 'out', 'dashboard.html')))
        r2 = self.go(TODAY + dt.timedelta(hours=1))
        self.assertEqual(r2['pushes'], [])                          # 同一异常不重复推
        self.assertLess(r2['queried'], r1['queried'])               # 已签收的不再查

    def test_failed_query_keeps_previous_status(self):
        rows = ta.read_orders(self.orders)
        for r in rows:
            if r['订单号'] == 'SO-24109':
                r['物流状态'] = '运输中'
        ta.write_orders(self.orders, rows)
        self.go(TODAY)
        by = {r['订单号']: r for r in ta.read_orders(self.orders)}
        self.assertEqual(by['SO-24109']['物流状态'], '运输中')

    def test_missing_columns(self):
        bad = os.path.join(self.d, 'bad.csv')
        with open(bad, 'w', encoding='utf-8') as f:
            f.write('order,tracking\n1,2\n')
        with self.assertRaises(SystemExit):
            ta.read_orders(bad)


if __name__ == '__main__':
    unittest.main()
