import copy
import json
import subprocess
import sys
import sysconfig
import tempfile
import unittest
from pathlib import Path

from roadlight import audit, changeover, report
from roadlight.__main__ import FIXTURES, consume, load
from roadlight.model import InputError
from roadlight.store import open_store, submit


def at(clock):
    return f'2026-01-02T{clock}:00+08:00'


def base_events():
    return load(FIXTURES / 'changeover.json')[:-2]


def apply_event(key, policy):
    return {
        'type': 'change_apply', 'object_id': key, 'event_id': f'change-{key}-1',
        'at': at('21:20'), 'expected_version': 0, 'rule_version': '网络-1',
        'data': {'plan': '夜班目标', 'policy': policy,
                 'borrow': [{'lamp': 'C', 'level': 1000}, {'lamp': 'D', 'level': 1000}],
                 'windows': [{'window': '窗一', 'cap': 10}],
                 'preserve': ['急救通道', '普通一', '普通二']}}


def order_event(key, version, clock, lamp, level, eid):
    return {'type': 'change_order', 'object_id': key, 'event_id': eid, 'at': at(clock),
            'expected_version': version, 'rule_version': '网络-1',
            'data': {'lamp': lamp, 'level': level}}


def receipt_event(key, version, clock, lamp, level, eid):
    return {'type': 'change_receipt', 'object_id': key, 'event_id': eid, 'at': at(clock),
            'expected_version': version, 'rule_version': '网络-1',
            'data': {'lamp': lamp, 'config': f'{lamp}@1', 'generation': 1, 'level': level}}


class ChangeoverTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='roadlight-co-')
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'road.sqlite'

    def build(self, events):
        with open_store(self.path) as db:
            rows = [submit(db, event) for event in events]
        return rows

    def state(self, clock='23:00', seq=None):
        with open_store(self.path) as db:
            if seq is None:
                seq = db.execute('SELECT COALESCE(MAX(seq),0) FROM events').fetchone()[0]
            return report.timeline(db, at(clock), seq)

    def test_stable_plan_selection_and_resurvey_scope(self):
        rows = self.build([*base_events(), apply_event('少复测案', '少复测'),
                           apply_event('保急救案', '保急救')])
        receipts = {row['event_id']: row for row in rows if 'change-' in row['event_id']}
        few = receipts['change-少复测案-1']
        keep = receipts['change-保急救案-1']
        self.assertEqual([s['lamp'] for s in few['selected']['steps']], ['C', 'A', 'B', 'C'])
        self.assertEqual(few['resurvey'], ['急救通道'])
        self.assertEqual([s['lamp'] for s in keep['selected']['steps']], ['D', 'A', 'B', 'D'])
        self.assertEqual(keep['resurvey'], ['普通一', '普通二'])
        co = self.state()['changeovers']
        self.assertEqual(len(co['少复测案']['candidates']), 2)
        self.assertEqual(co['少复测案']['start_combination'],
                         [['A', 'A@1', 1000], ['B', 'B@1', 0], ['C', 'C@1', 0], ['D', 'D@1', 0]])

    def test_first_moves_without_borrow_are_all_blocked(self):
        # 补光灯在路口点为显式零贡献时，借灯无法补足路口，等价于没有可用补光灯：
        # 申请被拒、第一步不予签发，回执列出每个候选动作的具体违规。
        events = copy.deepcopy(base_events())
        for event in events:
            if event['type'] == 'matrix':
                event['data']['cells']['8,0,0,北,开放'] = 0
                event['data']['cells']['9,0,0,北,开放'] = 0
        with open_store(self.path) as db:
            for item in events:
                submit(db, item)
            refusal = submit(db, apply_event('无灯可借', '少复测'))
        self.assertFalse(refusal['accepted'])
        self.assertIn('无满足全部约束', refusal['reason'])
        moves = {(m['lamp'], m['to_level']): m['violations']
                 for m in refusal['blockers'][0]['moves']}
        # 关 A 欠照、开 B 越限；借 C/D 本身合规但无法把路线带到目标组合。
        self.assertTrue(any(item['reason'] == '路口欠照' for item in moves[('A', 0)]))
        self.assertTrue(any(item['reason'] == '窗面越限' for item in moves[('B', 1000)]))
        self.assertEqual(moves[('C', 1000)], [])
        self.assertEqual(moves[('D', 1000)], [])
        self.assertEqual(self.state()['changeovers']['无灯可借']['status'], '拒绝')

    def test_orders_and_receipts_step_through_to_completion(self):
        key = '少复测案'
        events = [*base_events(), apply_event(key, '少复测')]
        plan = [('C', 1000, '21:21'), ('A', 0, '21:22'), ('B', 1000, '21:23'), ('C', 0, '21:24')]
        version = 1
        for index, (lamp, level, clock) in enumerate(plan):
            events.append(order_event(key, version, clock, lamp, level, f'order-{key}-{index}'))
            version += 1
            events.append(receipt_event(key, version, clock, lamp, level, f'receipt-{key}-{index}'))
            version += 1
        rows = self.build(events)
        order_rows = [row for row in rows if row.get('status') == '已发令']
        receipt_rows = [row for row in rows if 'actual_level' in row]
        self.assertEqual([(row['lamp'], row['kind']) for row in order_rows],
                         [('C', '借灯'), ('A', '关灯'), ('B', '开灯'), ('C', '还灯')])
        self.assertEqual([row['status'] for row in receipt_rows[:-1]], ['待发令'] * 3)
        self.assertEqual(rows[-1]['status'], '完工')
        view = self.state()
        self.assertEqual(view['changeovers'][key]['status'], '完工')
        self.assertEqual({lamp: row['level'] for lamp, row in view['operation'].items()},
                         {'A': 0, 'B': 1000, 'C': 0, 'D': 0})
        self.assertEqual(len(view['change_orders']), 4)
        self.assertTrue(self.audited())

    def _db(self):
        return self.path

    def audited(self):
        with open_store(self.path) as db:
            return audit.replay(db)['matched']

    def test_cannot_skip_pending_receipt_or_reuse_stale_permission(self):
        key = '少复测案'
        events = [*base_events(), apply_event(key, '少复测')]
        events.append(order_event(key, 1, '21:21', 'C', 1000, 'order-0'))
        self.build(events)
        # No receipt yet: the next order must be refused.
        with open_store(self.path) as db:
            with self.assertRaisesRegex(InputError, '上一条指令尚无有效回执'):
                submit(db, order_event(key, 2, '21:22', 'A', 0, 'order-jump'))
        # Backfill: C already returned to zero through the plain actual-gear entry.
        backfill = {'type': 'run', 'object_id': 'C', 'event_id': 'run-C-补录', 'at': at('21:21:30'),
                    'expected_version': 1, 'rule_version': '网络-1',
                    'data': {'config': 'C@1', 'generation': 1, 'level': 0}}
        with open_store(self.path) as db:
            receipt = submit(db, backfill)
            self.assertEqual(receipt['lamp'], 'C')
            before = audit.snapshot(db)
            # Requesting A off now must be re-adjudicated against the current (zero) combination.
            refusal = submit(db, order_event(key, 2, '21:22', 'A', 0, 'order-a-off'))
        self.assertFalse(refusal['accepted'])
        self.assertEqual(refusal['status'], '待发令')
        self.assertEqual(refusal['block']['requested'], {'lamp': 'A', 'level': 0})
        self.assertTrue(any(item['target'] == '道路/路口/路口' and item['reason'] == '路口欠照'
                            for item in refusal['block']['violations']))
        self.assertEqual(refusal['block']['available_next'][0]['lamp'], 'C')
        view = self.state()
        app_row = view['changeovers'][key]
        self.assertEqual(app_row['status'], '待发令')
        self.assertEqual(view['operation']['C']['level'], 0)
        # 已签发的借灯指令（无有效回执、被补录实档覆盖）仍可查；预案与发令均未写实档。
        self.assertEqual(len(view['change_orders']), 1)
        order_log = app_row['orders'][0]
        self.assertNotIn('receipt_seq', order_log)
        self.assertEqual(order_log['backfill_outcome'], '实档覆盖')
        self.assertEqual(order_log['actual_level'], 0)
        with open_store(self.path) as db:
            run_history = db.execute("SELECT object_id, payload FROM records WHERE domain='run' ORDER BY seq").fetchall()
        self.assertEqual([json.loads(payload)['level'] for _, payload in run_history if _.startswith('C/')],
                         [0, 0])
        self.assertTrue(self.audited())

    def test_deviating_receipt_is_saved_and_route_re_adjudicated(self):
        key = '少复测案'
        events = [*base_events(), apply_event(key, '少复测'),
                  order_event(key, 1, '21:21', 'C', 1000, 'order-0')]
        # C is a zero/full lamp only; simulate a stuck lamp by a receipt matching an allowed gear
        # different from the order is impossible here, so instead C confirms full then A sticks.
        events.append(receipt_event(key, 2, '21:21', 'C', 1000, 'receipt-c'))
        events.append(order_event(key, 3, '21:22', 'A', 0, 'order-1'))
        events.append(receipt_event(key, 4, '21:22', 'A', 1000, 'receipt-a-stuck'))
        rows = self.build(events)
        stuck = rows[-1]
        self.assertTrue(stuck['deviation'])
        self.assertEqual(stuck['status'], '待发令')
        view = self.state()
        # From actual combination (A full, C full), the next feasible first step is still A off.
        self.assertEqual(stuck['next']['lamp'], 'A')
        revision = view['changeovers'][key]['revisions']
        self.assertTrue(any('按实际组合重新出案' in item['reason'] for item in revision))
        self.assertEqual(view['operation']['A']['level'], 1000)

    def test_completion_reopens_surveys_until_matching_measurement(self):
        key = '少复测案'
        events = [*base_events(), apply_event(key, '少复测')]
        plan = [('C', 1000, '21:21'), ('A', 0, '21:22'), ('B', 1000, '21:23'), ('C', 0, '21:24')]
        version = 1
        for index, (lamp, level, clock) in enumerate(plan):
            events.append(order_event(key, version, clock, lamp, level, f'order-{index}'))
            version += 1
            events.append(receipt_event(key, version, clock, lamp, level, f'receipt-{index}'))
            version += 1
        self.build(events)
        # After the borrow takes effect, the time-point query already flags the served road.
        mid = self.state(clock='21:21:30', seq=self._seq_of('receipt-0'))
        self.assertEqual(mid['changeovers'][key]['selected']['resurvey'], ['急救通道'])
        finished = self.state()
        verdicts = {k: v['status'] for k, v in finished['acceptance'].items()}
        # 借灯涉及的急救通道待重测；两段普通道路组合从未变化，沿用原验收。
        # 路口主灯由 A 换成 B，组合本身变化，按既有验收语义同样待重测。
        self.assertEqual(verdicts, {'路口': '待重测', '急救通道': '待重测',
                                    '普通一': '合格', '普通二': '合格'})
        rejected = finished['acceptance']['急救通道']['rejected']
        self.assertTrue(any('实测早于本轮实际运行' in item['reasons'] for item in rejected))
        # A fresh measurement matching the restored combination restores acceptance.
        measure = {'type': 'measure', 'object_id': '急救复测', 'event_id': 'measure-急救复测',
                   'at': at('21:30'), 'expected_version': 0, 'rule_version': '急救-1',
                   'data': {'zone': '急救通道', 'cell': '路段', 'calibration': '甲-1',
                            'combination': [['C', 'C@1', 0]],
                            'readings': [{'xy': [4, 0], 'value': 9}]}}
        with open_store(self.path) as db:
            submit(db, measure)
        restored = self.state()
        self.assertEqual(restored['acceptance']['急救通道']['status'], '合格')
        self.assertTrue(self.audited())

    def _seq_of(self, event_id):
        with open_store(self.path) as db:
            return db.execute('SELECT seq FROM events WHERE event_id=?', (event_id,)).fetchone()[0]

    def test_rule_change_cuts_off_old_application(self):
        key = '少复测案'
        events = [*base_events(), apply_event(key, '少复测'),
                  order_event(key, 1, '21:21', 'C', 1000, 'order-0'),
                  receipt_event(key, 2, '21:21', 'C', 1000, 'receipt-0')]
        self.build(events)
        zone = next(event for event in base_events() if event['type'] == 'zone'
                    and event['object_id'] == '路口')
        revised = copy.deepcopy(zone)
        revised.update(event_id='zone-路口-2', at=at('21:25'), expected_version=1, rule_version='道路-2')
        revised['data'].update(start=at('21:25'), junction_min=11)
        with open_store(self.path) as db:
            submit(db, revised)
            blocked = submit(db, order_event(key, 3, '21:26', 'A', 0, 'order-after-rule'))
        self.assertFalse(blocked['accepted'])
        self.assertTrue(any('路口受光面规则已变化' in item['reason'] for item in blocked['blockers']))

    def cli(self, *args):
        python = sys.executable or str(Path(sysconfig.get_config_var('BINDIR')) / 'python3')
        return subprocess.run([python, '-B', '-m', 'roadlight', *args], text=True,
                              capture_output=True, check=True, timeout=25).stdout

    def test_missing_actual_gear_blocks_release(self):
        # 缺实档：申请引用一盏没有任何实档的新灯位，必须报缺实档而不是放行。
        extra_lamp = {'type': 'lamp', 'object_id': 'E', 'event_id': 'lamp-E-1',
                      'at': at('20:00'), 'expected_version': 0, 'rule_version': '网络-1',
                      'data': {'generation': 1, 'matrix': '换接矩阵', 'xy': [0, 0], 'height': 6,
                               'direction': '北', 'shield': '开放', 'levels': [0, 1000]}}
        missing_event = apply_event('缺档案', '少复测')
        missing_event['data']['borrow'] = [{'lamp': 'E', 'level': 1000}]
        with open_store(self.path) as db:
            for item in base_events():
                submit(db, item)
            submit(db, extra_lamp)
            with self.assertRaisesRegex(InputError, '借用灯位 E 缺少登记实档'):
                submit(db, missing_event)

    def test_missing_matrix_cell_makes_combination_unknown(self):
        # 缺配光格时逐灯预测保留未知量，违规核对把该组合判为“缺少配光格或实际档”，不予放行。
        events = copy.deepcopy(base_events())
        for event in events:
            if event['type'] == 'matrix':
                del event['data']['cells']['9,4,0,北,开放']
        with open_store(self.path) as db:
            for item in events:
                submit(db, item)
            from roadlight import changeover as co
            from roadlight.model import iso
            from roadlight.store import View
            view = View(db, iso(at('21:20')),
                        db.execute('SELECT COALESCE(MAX(seq),0)+1 FROM events').fetchone()[0])
            forecast = co._forecast(view, [[4, 0]], {'D': 1000})
            self.assertFalse(forecast['known'])
            self.assertIsNone(forecast['points'][0]['total'])
            cell_d = next(c for c in forecast['points'][0]['cells'] if c['lamp'] == 'D')
            self.assertIsNone(cell_d['full'])
            self.assertIsNone(cell_d['contribution'])

    def test_forecast_uses_lamp_table_and_floor_rounding(self):
        # 非满档借用时，贡献按 full*level//1000 逐灯向下取整后求和。
        events = copy.deepcopy(base_events())
        for event in events:
            if event['type'] == 'lamp' and event['object_id'] == 'C':
                event['data']['levels'] = [0, 555, 1000]
            if event['type'] == 'matrix':
                event['data']['cells']['8,0,0,北,开放'] = 19
        event = apply_event('取整案', '少复测')
        event['data']['borrow'] = [{'lamp': 'C', 'level': 555}, {'lamp': 'D', 'level': 1000}]
        with open_store(self.path) as db:
            for item in events:
                submit(db, item)
            receipt = submit(db, event)
        # C@555 在路口贡献 19*555//1000=10，A 满档 10，合计 20，不触发窗面（C 在窗面为零）。
        first = receipt['selected']['steps'][0]
        self.assertEqual((first['lamp'], first['to_level']), ('C', 555))
        view = self.state()
        point = view['predictions']['道路/路口/路口']['points'][0]
        cell_c = next(c for c in point['cells'] if c['lamp'] == 'C')
        self.assertEqual(cell_c['full'], 19)

    def test_cli_changeover_through_dimming_entry_and_audit_replay(self):
        path = self.path.parent / 'changeover.json'
        path.write_text(json.dumps([*base_events(), apply_event('少复测案', '少复测')],
                                   ensure_ascii=False), encoding='utf-8')
        out = json.loads(self.cli('调光', '--db', str(self.path), '--夹具', str(path)))
        self.assertEqual(out['receipts'][-1]['resurvey'], ['急救通道'])
        audited = json.loads(self.cli('审计', '--db', str(self.path)))
        self.assertTrue(audited['matched'])
        timeline = json.loads(self.cli('时点', '--db', str(self.path), '--业务时刻', at('21:21'),
                                       '--截至序号', str(len(out['receipts']))))
        self.assertEqual(timeline['changeovers']['少复测案']['status'], '待发令')


if __name__ == '__main__':
    unittest.main()
