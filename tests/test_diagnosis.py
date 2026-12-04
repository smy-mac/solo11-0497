import copy
import json
import subprocess
import sys
import sysconfig
import tempfile
import unittest
from pathlib import Path

from roadlight import audit, diagnosis, report
from roadlight.model import InputError
from roadlight.store import View, open_store, submit


def at(clock):
    return f'2026-01-02T{clock}:00+08:00'


MATRIX_CELLS = {
    '3,0,0,北,开放': 12, '3,1,0,北,开放': 0,
    '4,0,0,北,开放': 12, '4,1,0,北,开放': 12,
    '5,0,0,北,开放': 0, '5,1,0,北,开放': 12,
    '6,0,0,北,开放': 24, '6,1,0,北,开放': 24,
}


def world_events(minimum=24, matrix_cells=None, lamps=None, zone_id='两点路口', cell_id='交叉',
                 samples=((0, 0), (1, 0)), calibration='甲-1'):
    """P=(0,0)、Q=(1,0) 两点路口：A/B/C 满档贡献 12/12/0 与 0/12/12，
    不参与试调的 D 在两点各贡献 24。"""
    cells = dict(MATRIX_CELLS if matrix_cells is None else matrix_cells)
    lamp_specs = lamps or [('A', 3), ('B', 4), ('C', 5), ('D', 6)]
    events = []

    def add(eid, typ, obj, clock, data, exp=0, rule='网络-1'):
        events.append({'event_id': eid, 'type': typ, 'object_id': obj, 'at': at(clock),
                       'expected_version': exp, 'rule_version': rule, 'data': data})

    add('matrix-两点', 'matrix', '两点矩阵', '20:00', {'cells': cells})
    for name, height in lamp_specs:
        add(f'lamp-{name}', 'lamp', name, '20:00',
            {'generation': 1, 'matrix': '两点矩阵', 'xy': [0, 0], 'height': height,
             'direction': '北', 'shield': '开放', 'levels': [0, 250, 500, 750, 1000]})
    for name, _ in lamp_specs:
        add(f'run-{name}-满档', 'run', name, '20:00',
            {'config': f'{name}@1', 'generation': 1, 'level': 1000})
    add('zone-两点', 'zone', zone_id, '20:00', {
        'start': at('20:00'), 'end': at('23:59'), 'minimum': 0, 'uniformity': 0,
        'junction_min': minimum, 'dark_threshold': 100000, 'dark_area': 1,
        'cells': {cell_id: {'xy': list(samples[0]), 'kind': '交叉口',
                            'samples': [list(xy) for xy in samples], 'forbid_dark': True}}},
        rule='道路-两点-1')
    add('cal-甲', 'calibration', calibration, '20:00',
        {'start': at('20:00'), 'end': at('23:59'), 'instrument': '甲'})
    return events


def trial_application(trial_id='两点试调', arrangements=None, minimum_window=('20:50', '21:40'),
                      suspicious=('A', 'B', 'C'), dim=('A', 0), zone_id='两点路口', cell_id='交叉'):
    if arrangements is None:
        arrangements = [
            {'id': '前后P', 'slots': [
                {'id': '降前P', 'phase': 'before', 'xy': [0, 0]},
                {'id': '降后P', 'phase': 'after', 'xy': [0, 0]}]},
            {'id': '降后PQ', 'slots': [
                {'id': '降后P', 'phase': 'after', 'xy': [0, 0]},
                {'id': '降后Q', 'phase': 'after', 'xy': [1, 0]}]},
        ]
    start, end = minimum_window
    return {'event_id': f'trial-{trial_id}', 'type': 'trial', 'object_id': trial_id,
            'at': at('20:40'), 'expected_version': 0, 'rule_version': '试调-1',
            'data': {'zone': zone_id, 'cell': cell_id, 'start': at(start), 'end': at(end),
                     'suspicious': list(suspicious), 'dim': {'lamp': dim[0], 'level': dim[1]},
                     'arrangements': arrangements}}


def read_event(trial_id, read_id, slot, clock, xy, value, combination, calibration='甲-1',
               arrangement=None):
    data = {'trial': trial_id, 'slot': slot, 'xy': list(xy), 'value': value,
            'calibration': calibration, 'combination': combination}
    if arrangement:
        data['arrangement'] = arrangement
    return {'event_id': f'read-{read_id}', 'type': 'trial_read', 'object_id': read_id,
            'at': at(clock), 'expected_version': 0, 'rule_version': '试调-1', 'data': data}


def run_event(lamp, event_id, clock, level, expected_version, config=None, generation=1):
    return {'event_id': event_id, 'type': 'run', 'object_id': lamp, 'at': at(clock),
            'expected_version': expected_version, 'rule_version': '网络-1',
            'data': {'config': config or f'{lamp}@1', 'generation': generation, 'level': level}}


def withdraw_event(event_id, clock, start, end, calibration='甲-1', object_id='校准撤回-试调'):
    return {'event_id': event_id, 'type': 'withdraw', 'object_id': object_id, 'at': at(clock),
            'expected_version': 0, 'rule_version': '校准-1',
            'data': {'start': at(start), 'end': at(end), 'calibration': calibration,
                     'reason': '试调后比对发现偏移'}}


# P 点相关灯位的现场组合（配光格为 0 的灯不进组合）
COMBO_P_FULL = [['A', 'A@1', 1000], ['B', 'B@1', 1000], ['D', 'D@1', 1000]]
COMBO_P_DIM = [['A', 'A@1', 0], ['B', 'B@1', 1000], ['D', 'D@1', 1000]]
COMBO_Q_AFTER = [['B', 'B@1', 1000], ['C', 'C@1', 1000], ['D', 'D@1', 1000]]


class DiagnosisTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='roadlight-diag-')
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'diag.sqlite'

    def open(self):
        return open_store(self.path)

    def seed(self, events):
        with self.open() as db:
            receipts = [submit(db, event) for event in events]
        return receipts

    def test_planning_derives_each_arrangement_identifiable_lamps_and_selects(self):
        with self.open() as db:
            for event in world_events(24):
                submit(db, event)
            receipt = submit(db, trial_application())
            self.assertTrue(receipt['accepted'], receipt)
            self.assertEqual(receipt['status'], '已许可')
            by_id = {a['id']: a for a in receipt['arrangements']}
            self.assertEqual(by_id['前后P']['identifiable'], ['A'])
            self.assertEqual([(h['lamp'], h['predicted'], h['difference'])
                              for h in by_id['前后P']['hypotheses']],
                             [('A', [36, 36], 0), ('B', [36, 24], 12), ('C', [48, 36], 12)])
            self.assertEqual(by_id['前后P']['confusion'],
                             [{'signature': 12, 'lamps': ['B', 'C']}])
            self.assertEqual(by_id['降后PQ']['identifiable'], ['C'])
            self.assertEqual([(h['lamp'], h['predicted'], h['difference'])
                              for h in by_id['降后PQ']['hypotheses']],
                             [('A', [36, 48], -12), ('B', [24, 36], -12), ('C', [36, 36], 0)])
            self.assertEqual(by_id['降后PQ']['confusion'],
                             [{'signature': -12, 'lamps': ['A', 'B']}])
            self.assertEqual(receipt['selected']['id'], '前后P')
            self.assertIn('优先保住 A', receipt['reason'])
            self.assertIn('B、C', receipt['reason'])
            timeline = report.timeline(db, at('21:40'), receipt['seq'])
            self.assertEqual(timeline['trials']['两点试调']['status'], '已许可')
            self.assertEqual(timeline['trial_rulings']['两点试调']['status'], '证据尚缺')

    def test_junction_min_25_rejects_because_b_dark_strand_p_drops_to_24(self):
        with self.open() as db:
            for event in world_events(25):
                submit(db, event)
            receipt = submit(db, trial_application())
            self.assertFalse(receipt['accepted'])
            self.assertEqual(receipt['status'], '拒绝')
            failure = next(f for f in receipt['safety_failures']
                           if f['hypothesis'] == 'B' and f['stage'] == '降档' and f['xy'] == [0, 0])
            self.assertEqual((failure['total'], failure['minimum']), (24, 25))
            self.assertEqual(failure['reason'], '路口欠照')
            # 照常出光（仅 A 降档）的 P 预测是 36，能过 25；拒绝只来自失光假设。
            self.assertTrue(any(f['hypothesis'] == 'B' for f in receipt['safety_failures']))
            trial = report.timeline(db, at('21:40'), receipt['seq'])['trials']['两点试调']
            self.assertEqual(trial['status'], '拒绝')
            with self.assertRaises(InputError):
                submit(db, read_event('两点试调', '不应登记', 1, '20:55', [0, 0], 36, COMBO_P_FULL))

    def test_selected_arrangement_unique_locate_then_late_run_withdraws_conclusion(self):
        with self.open() as db:
            for event in world_events(24):
                submit(db, event)
            app = submit(db, trial_application())
            app_seq = app['seq']
            r1 = submit(db, read_event('两点试调', '试测-前后P-降前', 1, '20:55',
                                       [0, 0], 36, COMBO_P_FULL))
            self.assertEqual(r1['verdict']['status'], diagnosis.STATUS_MISSING)
            dim = submit(db, run_event('A', 'run-A-降档', '21:00', 0, expected_version=1))
            r2 = submit(db, read_event('两点试调', '试测-前后P-降后', 2, '21:10',
                                       [0, 0], 36, COMBO_P_DIM))
            verdict = r2['verdict']
            self.assertEqual(verdict['status'], diagnosis.STATUS_UNIQUE)
            self.assertEqual(verdict['lamp'], 'A')
            self.assertTrue(verdict['dispatchable'])
            self.assertEqual(verdict['offsets'], {'A': 0})
            restore = submit(db, run_event('A', 'run-A-满档恢复', '21:30', 1000, expected_version=2))

            current = diagnosis.evaluate(db, '两点试调')
            self.assertEqual(current['status'], diagnosis.STATUS_UNIQUE)
            self.assertEqual(current['lamp'], 'A')
            tl = report.timeline(db, at('21:40'), restore['seq'])
            self.assertEqual(tl['trial_rulings']['两点试调']['lamp'], 'A')
            self.assertEqual(tl['operation']['A']['level'], 1000)

            # 晚到的原实档记录：业务时刻在降档后读数之前、恢复之前，称 A 当时仍满档。
            late = submit(db, run_event('A', 'run-A-晚到满档', '21:05', 1000, expected_version=3))
            withdrawn = diagnosis.evaluate(db, '两点试调')
            self.assertEqual(withdrawn['status'], diagnosis.STATUS_DISABLED)
            self.assertFalse(withdrawn['dispatchable'])
            blocked = [b for b in withdrawn['blockers'] if b.get('slot') == 2]
            self.assertTrue(blocked)
            self.assertIn('现场组合与实际运行不符', blocked[0]['reason'])
            self.assertTrue(any(r['slot'] == 2 and not r['trusted'] for r in withdrawn['readings']))

            # 按补录前的到达序号查询，仍还原当时有据可查的唯一定位。
            before_late = diagnosis.evaluate(db, '两点试调', when=at('21:40'), seq=late['seq'] - 1)
            self.assertEqual(before_late['status'], diagnosis.STATUS_UNIQUE)
            self.assertEqual(before_late['lamp'], 'A')

            # 两份试测与恢复实档都仍然查得到。
            view = View(db, at('21:40'), late['seq'])
            reads = [row for _, row in view.all('trial_read').items()]
            self.assertEqual({row['read_id'] for row in reads},
                             {'试测-前后P-降前', '试测-前后P-降后'})
            a_runs = [row for _, row in view.history('run', 'A/A@1')]
            self.assertIn(('2026-01-02T13:30:00.000000+00:00', restore['seq']),
                          [(row['effective'], row['seq']) for row in a_runs])
            late_row = next(row for row in a_runs if row['seq'] == late['seq'])
            self.assertEqual((late_row['effective'], late_row['level']),
                             ('2026-01-02T13:05:00.000000+00:00', 1000))
            self.assertTrue(audit.replay(db)['matched'])

        # 公开 CLI 试查：当前被撤下，按补录前序号还原。
        out = json.loads(self.cli('试查', '--db', str(self.path), '--试调', '两点试调'))
        self.assertEqual(out['status'], diagnosis.STATUS_DISABLED)
        old = json.loads(self.cli('试查', '--db', str(self.path), '--试调', '两点试调',
                                  '--业务时刻', at('21:40'), '--截至序号', str(late['seq'] - 1)))
        self.assertEqual(old['status'], diagnosis.STATUS_UNIQUE)
        self.assertEqual(old['lamp'], 'A')

    def test_calibration_withdrawal_blocks_even_with_unchanged_readings(self):
        with self.open() as db:
            for event in world_events(24):
                submit(db, event)
            submit(db, trial_application())
            submit(db, read_event('两点试调', '试测-降前', 1, '20:55', [0, 0], 36, COMBO_P_FULL))
            submit(db, run_event('A', 'run-A-降档', '21:00', 0, expected_version=1))
            submit(db, read_event('两点试调', '试测-降后', 2, '21:10', [0, 0], 36, COMBO_P_DIM))
            restore = submit(db, run_event('A', 'run-A-恢复', '21:30', 1000, expected_version=2))
            verdict = diagnosis.evaluate(db, '两点试调')
            self.assertEqual(verdict['status'], diagnosis.STATUS_UNIQUE)

            wd = submit(db, withdraw_event('wd-试调-覆盖两份', '21:35', '20:50', '21:15'))
            poisoned = diagnosis.evaluate(db, '两点试调')
            self.assertEqual(poisoned['status'], diagnosis.STATUS_DISABLED)
            self.assertFalse(poisoned['dispatchable'])
            self.assertEqual({b['slot'] for b in poisoned['blockers']}, {1, 2})
            self.assertTrue(all('校准在该时刻失信' in b['reason'] for b in poisoned['blockers']))
            restored_view = diagnosis.evaluate(db, '两点试调', when=at('21:40'), seq=wd['seq'] - 1)
            self.assertEqual(restored_view['status'], diagnosis.STATUS_UNIQUE)
            self.assertEqual(restored_view['lamp'], 'A')

            view = View(db, at('21:40'), wd['seq'])
            self.assertEqual(len(view.all('trial_read')), 2)
            self.assertIsNotNone(view.get('run', 'A/A@1'))
            self.assertTrue(audit.replay(db)['matched'])

    def test_withdrawal_covering_only_one_read_still_blocks(self):
        with self.open() as db:
            for event in world_events(24):
                submit(db, event)
            submit(db, trial_application())
            submit(db, read_event('两点试调', '试测-降前', 1, '20:55', [0, 0], 36, COMBO_P_FULL))
            submit(db, run_event('A', 'run-A-降档', '21:00', 0, expected_version=1))
            submit(db, read_event('两点试调', '试测-降后', 2, '21:10', [0, 0], 36, COMBO_P_DIM))
            wd = submit(db, withdraw_event('wd-仅覆盖降前', '21:35', '20:50', '21:02',
                                           object_id='撤回-单份'))
            verdict = diagnosis.evaluate(db, '两点试调')
            self.assertEqual(verdict['status'], diagnosis.STATUS_DISABLED)
            self.assertEqual([b['slot'] for b in verdict['blockers']], [1])
            self.assertIn('校准在该时刻失信', verdict['blockers'][0]['reason'])
            before = diagnosis.evaluate(db, '两点试调', seq=wd['seq'] - 1)
            self.assertEqual(before['status'], diagnosis.STATUS_UNIQUE)

    def test_pq_readings_48_is_ambiguous_ab_and_36_36_locates_c(self):
        pq_only = [{'id': '降后PQ', 'slots': [
            {'id': '降后P', 'phase': 'after', 'xy': [0, 0]},
            {'id': '降后Q', 'phase': 'after', 'xy': [1, 0]}]}]
        path_a = self.path.parent / 'pq-ab.sqlite'
        with open_store(path_a) as db:
            for event in world_events(24):
                submit(db, event)
            submit(db, trial_application('PQ试调', arrangements=pq_only))
            submit(db, run_event('A', 'run-A-降档', '21:00', 0, expected_version=1))
            # 实际失光 A、偏移 0：P=36、Q=48 —— A(δ0) 与 B(δ12) 都能解释。
            submit(db, read_event('PQ试调', 'PQ-P-36', 1, '21:05', [0, 0], 36, COMBO_P_DIM,
                                  arrangement='降后PQ'))
            submit(db, read_event('PQ试调', 'PQ-Q-48', 2, '21:06', [1, 0], 48, COMBO_Q_AFTER,
                                  arrangement='降后PQ'))
            ambiguous = diagnosis.evaluate(db, 'PQ试调')
            self.assertEqual(ambiguous['status'], diagnosis.STATUS_MULTIPLE)
            self.assertEqual(ambiguous['lamps'], ['A', 'B'])
            self.assertEqual(ambiguous['offsets'], {'A': 0, 'B': 12})
            rows = {row['lamp']: row for row in ambiguous['hypotheses']}
            self.assertTrue(rows['A']['compatible'])
            self.assertTrue(rows['B']['compatible'])  # 不能因 36 吻合 A 就排除 B
            self.assertFalse(rows['C']['compatible'])
            self.assertTrue(audit.replay(db)['matched'])

        # 另一轮：实际失光 C、偏移 0，降后 P、Q 都读 36 → 唯一 C。
        path_c = self.path.parent / 'pq-c.sqlite'
        with open_store(path_c) as db:
            for event in world_events(24):
                submit(db, event)
            submit(db, trial_application('PQ试调C', arrangements=pq_only))
            submit(db, run_event('A', 'run-A-降档', '21:00', 0, expected_version=1))
            submit(db, read_event('PQ试调C', 'P-C-36', 1, '21:20', [0, 0], 36, COMBO_P_DIM,
                                  arrangement='降后PQ'))
            submit(db, read_event('PQ试调C', 'Q-C-36', 2, '21:21', [1, 0], 36, COMBO_Q_AFTER,
                                  arrangement='降后PQ'))
            located = diagnosis.evaluate(db, 'PQ试调C')
            self.assertEqual(located['status'], diagnosis.STATUS_UNIQUE)
            self.assertEqual(located['lamp'], 'C')
            self.assertEqual(located['offsets'], {'C': 0})

        # 前后 P 安排遇到 C 失光、偏移 0：读数 (48,36) 只能缩到 B、C。
        path_bc = self.path.parent / 'before-p-bc.sqlite'
        with open_store(path_bc) as db:
            for event in world_events(24):
                submit(db, event)
            submit(db, trial_application('前后试调C'))
            submit(db, read_event('前后试调C', 'C-降前P-48', 1, '20:55', [0, 0], 48, COMBO_P_FULL))
            submit(db, run_event('A', 'run-A-降档', '21:00', 0, expected_version=1))
            submit(db, read_event('前后试调C', 'C-降后P-36', 2, '21:10', [0, 0], 36, COMBO_P_DIM))
            narrowed = diagnosis.evaluate(db, '前后试调C')
            self.assertEqual(narrowed['status'], diagnosis.STATUS_MULTIPLE)
            self.assertEqual(narrowed['lamps'], ['B', 'C'])

    def test_derivation_uses_actual_matrix_not_lamp_names(self):
        cells = {
            '1,0,0,北,开放': 10, '1,2,0,北,开放': 0,   # X：P 10，Q 0
            '2,0,0,北,开放': 0,  '2,2,0,北,开放': 10,  # Y：P 0，Q 10
            '3,0,0,北,开放': 5,  '3,2,0,北,开放': 5,   # Z：不参与试调，两点各 5
        }
        lamps = [('X', 1), ('Y', 2), ('Z', 3)]
        app = trial_application('异路口试调', suspicious=('X', 'Y'), dim=('X', 0),
                                zone_id='异路口', cell_id='交叉',
                                arrangements=[{'id': '降后两点', 'slots': [
                                    {'id': 'P', 'phase': 'after', 'xy': [0, 0]},
                                    {'id': 'Q', 'phase': 'after', 'xy': [2, 0]}]}])
        # 修正世界构造的坐标与矩阵键一致。
        events = world_events(0, matrix_cells=cells, lamps=lamps, zone_id='异路口',
                              samples=((0, 0), (2, 0)))
        app['data']['zone'] = '异路口'
        with self.open() as db:
            for event in events:
                submit(db, event)
            receipt = submit(db, app)
            self.assertTrue(receipt['accepted'], receipt)
            arr = receipt['arrangements'][0]
            # 自定义配光下两个假设的差签名各自独占：X=(5,15) 差 -10，Y=(5,5) 差 0。
            self.assertEqual(arr['identifiable'], ['X', 'Y'])
            vectors = {h['lamp']: h['predicted'] for h in arr['hypotheses']}
            self.assertEqual(vectors, {'X': [5, 15], 'Y': [5, 5]})
            self.assertEqual(receipt['selected']['id'], '降后两点')
            # 按该安排实际读数 (5,5) 也唯一定位 Y（不是按灯名猜的 A/C）。
            submit(db, run_event('X', 'run-X-降档', '21:00', 0, expected_version=1))
            combo_p = [['X', 'X@1', 0], ['Z', 'Z@1', 1000]]
            combo_q = [['Y', 'Y@1', 1000], ['Z', 'Z@1', 1000]]
            submit(db, read_event('异路口试调', '异-P', 1, '21:05', [0, 0], 5, combo_p,
                                  arrangement='降后两点'))
            submit(db, read_event('异路口试调', '异-Q', 2, '21:06', [2, 0], 5, combo_q,
                                  arrangement='降后两点'))
            verdict = diagnosis.evaluate(db, '异路口试调')
            self.assertEqual(verdict['status'], diagnosis.STATUS_UNIQUE)
            self.assertEqual(verdict['lamp'], 'Y')
            self.assertTrue(audit.replay(db)['matched'])

    def test_cli_dimming_entry_accepts_trial_events_and_diagnose_dry_run(self):
        events = world_events(24)
        events.append(trial_application())
        fixture = self.path.parent / 'trial-events.json'
        fixture.write_text(json.dumps(events, ensure_ascii=False), encoding='utf-8')
        outcome = json.loads(self.cli('调光', '--db', str(self.path), '--夹具', str(fixture)))
        self.assertTrue(outcome['receipts'][-1]['accepted'])
        self.assertEqual(outcome['receipts'][-1]['selected']['id'], '前后P')
        self.assertIn('两点试调', outcome['current']['trials'])
        self.assertTrue(json.loads(self.cli('审计', '--db', str(self.path)))['matched'])

        app_file = self.path.parent / 'application.json'
        app_file.write_text(json.dumps(trial_application()['data'], ensure_ascii=False), encoding='utf-8')
        dry = json.loads(self.cli('试诊', '--db', str(self.path), '--申请', str(app_file)))
        self.assertTrue(dry['accepted'])
        self.assertEqual(dry['selected']['id'], '前后P')

        bad_events = world_events(25)
        bad_path = self.path.parent / 'trial25.sqlite'
        bad_fixture = self.path.parent / 'trial25-events.json'
        bad_app = trial_application()
        bad_app['event_id'] = 'trial-申请25'
        bad_events.append(bad_app)
        bad_fixture.write_text(json.dumps(bad_events, ensure_ascii=False), encoding='utf-8')
        bad_outcome = json.loads(self.cli('调光', '--db', str(bad_path), '--夹具', str(bad_fixture)))
        self.assertFalse(bad_outcome['receipts'][-1]['accepted'])
        dry25_file = self.path.parent / 'application25.json'
        dry25_file.write_text(json.dumps(bad_app['data'], ensure_ascii=False), encoding='utf-8')
        dry25 = json.loads(self.cli('试诊', '--db', str(bad_path), '--申请', str(dry25_file)))
        self.assertFalse(dry25['accepted'])
        self.assertTrue(any(f['total'] == 24 for f in dry25['safety_failures']))

    def cli(self, *args):
        python = sys.executable or str(Path(sysconfig.get_config_var('BINDIR')) / 'python3')
        result = subprocess.run([python, '-B', '-m', 'roadlight', *args], text=True,
                                capture_output=True, check=True, timeout=30, cwd='/workspace')
        return result.stdout


if __name__ == '__main__':
    unittest.main()
