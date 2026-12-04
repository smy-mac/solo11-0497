"""两台仪表、两个必测坐标的共同修正量回归。

覆盖任务要求的完整链路：
- bias-pilot.json 旧业务入口（验收 CLI / consume）提交，全修正下保证合格的两套取点；
- 逐点最新混合取点在允许修正下会出现 (5,25)、均匀度不足；
- 只提供甲点一、乙点二时证据齐全但“无法保证”，窗面即使见证处置合规也不能签收；
- 夜班两种互斥签收做法（单套主证据 / 主证据+备选范围），撤回主证据校准后的不同复核结局；
- 备选范围做法下再撤另一校准，原签收失效；后续补入的合格读数可恢复道路合格，
  但不能改写或补进已失效的原签收；用“时点”对照撤回前后到达序号；
- 旧格式夹具行为不变，新库与旧夹具均通过原审计重放。
"""

import json
import subprocess
import sys
import sysconfig
import tempfile
import unittest
from pathlib import Path

from roadlight import audit, report, survey
from roadlight.__main__ import FIXTURES, consume
from roadlight.model import InputError, iso
from roadlight.store import View, open_store, submit

ZONE = '试点路'
ROAD_RULE = '道路-试办'
NIGHT_RULE = '夜间-1'
WINDOW = '窗一试'
JIA, YI, BING, DING = '甲-试', '乙-试', '丙-窗', '丁-复'
J1, J2, Y1, Y2 = '试测-甲-点一', '试测-甲-点二', '试测-乙-点一', '试测-乙-点二'
CASE = '试案'


def at(hm):
    return f'2026-01-02T{hm}:00+08:00'


def event(type_, object_id, event_id, hm, expected, rule, data):
    return {'event_id': event_id, 'object_id': object_id, 'type': type_, 'at': at(hm),
            'expected_version': expected, 'rule_version': rule, 'data': data}


def matrix_event():
    return event('matrix', '合成矩阵', 't-matrix', '20:00', 0, '网络-1',
                 {'cells': {'10,0,0,北,无': 1000, '10,10,0,北,无': 1000, '10,11,0,北,无': 1000}})


def lamp_event():
    return event('lamp', 'L1', 't-lamp', '20:00', 0, '网络-1',
                 {'generation': 1, 'matrix': '合成矩阵', 'direction': '北', 'transform': '北',
                  'xy': [0, 0], 'height': 10, 'shield': '无', 'levels': [0, 500, 1000]})


def run_event():
    return event('run', 'L1', 'run-L1-1', '20:00', 0, '网络-1',
                 {'config': 'L1@1', 'generation': 1, 'level': 500})


def zone_event(flag=True):
    data = {'start': at('20:00'), 'end': at('23:59'), 'minimum': 5, 'uniformity': 500,
            'junction_min': 18, 'dark_threshold': 5, 'dark_area': 2,
            'cells': {'点一': {'xy': [10, 0], 'samples': [[10, 0]], 'kind': '路段'},
                      '点二': {'xy': [11, 0], 'samples': [[11, 0]], 'kind': '路段'}}}
    if flag:
        data['correction_acceptance'] = True
    return event('zone', ZONE, 't-zone', '20:00', 0, ROAD_RULE, data)


def window_event():
    return event('window', WINDOW, 't-window', '20:00', 0, NIGHT_RULE,
                 {'start': at('21:00'), 'end': at('23:00'), 'direction': '北', 'limit': 9,
                  'samples': [[0, 0]]})


def calibration(cal_id, eid, instrument, hm='20:00', start='20:00', end='23:59', correction=None):
    data = {'start': at(start), 'end': at(end), 'instrument': instrument}
    if correction is not None:
        data['correction'] = correction
    return event('calibration', cal_id, eid, hm, 0, '网络-1', data)


def measure(object_id, eid, hm, cal, cell, xy, value, rule=ROAD_RULE):
    return event('measure', object_id, eid, hm, 0, rule,
                 {'zone': ZONE, 'cell': cell, 'calibration': cal,
                  'combination': [['L1', 'L1@1', 500]], 'readings': [{'xy': xy, 'value': value}]})


def four_measures():
    # 点一：乙 21:01 先测、甲 21:05 最新；点二：甲 21:06 先测、乙 21:07 最新。
    return [measure(Y1, 't-m-y1', '21:01', YI, '点一', [10, 0], 10),
            measure(J1, 't-m-j1', '21:05', JIA, '点一', [10, 0], 10),
            measure(J2, 't-m-j2', '21:06', JIA, '点二', [11, 0], 20),
            measure(Y2, 't-m-y2', '21:07', YI, '点二', [11, 0], 20)]


def base_ledger(include_bing=True):
    events = [matrix_event(), lamp_event(), run_event(), zone_event(), window_event(),
              calibration(JIA, 't-cal-jia', '甲', correction=[-5, 5]),
              calibration(YI, 't-cal-yi', '乙', correction=[-5, 5])]
    if include_bing:
        events.append(calibration(BING, 't-cal-bing', '丙'))
    return events


def case_chain(close_data, close_eid='t-close-1', close_version=2,
               witness_id='试窗见证丙', witness_eid='t-wit-bing', witness_cal=BING, witness_hm='21:20'):
    return [
        event('claim', CASE, 't-claim', '21:00', 0, NIGHT_RULE,
              {'window': WINDOW, 'description': '巡测共同偏差试办投诉', 'start': at('21:00'), 'end': at('21:50')}),
        event('treatment', CASE, 't-treatment', '21:10', 1, NIGHT_RULE,
              {'method': '调光', 'runs': ['run-L1-1']}),
        event('witness', witness_id, witness_eid, witness_hm, 0, NIGHT_RULE,
              {'window': WINDOW, 'direction': '北', 'calibration': witness_cal,
               'combination': [['L1', 'L1@1', 500]], 'readings': [{'xy': [0, 0], 'value': 4}]}),
        event('close', CASE, close_eid, '21:30', close_version, NIGHT_RULE, close_data),
    ]


def withdrawal(object_id, eid, hm, start, end, cal, reason='比对失准'):
    return event('withdraw', object_id, eid, hm, 0, '校准-1',
                 {'start': at(start), 'end': at(end), 'calibration': cal, 'reason': reason})


def seq_of(receipts, eid):
    return next(row['seq'] for row in receipts if row['event_id'] == eid)


def first_closure_payload(db):
    return db.execute("SELECT payload FROM records WHERE domain='closure' AND object_id=? "
                      "ORDER BY effective, seq LIMIT 1", (CASE,)).fetchone()[0]


class BiasCorrectionTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='roadlight-bias-')
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'bias.sqlite'

    def cli(self, *args):
        python = sys.executable or str(Path(sysconfig.get_config_var('BINDIR')) / 'python3')
        result = subprocess.run([python, '-B', '-m', 'roadlight', *args], text=True,
                                capture_output=True, check=True, timeout=30)
        return json.loads(result.stdout)

    def test_committed_fixture_pilot_has_two_guaranteed_bases(self):
        with open_store(self.path) as db:
            receipts = consume(db, FIXTURES / 'bias-pilot.json')
            self.assertEqual(len(receipts), 12)
            status = report.status(db)
            acceptance = status['acceptance'][ZONE]
            self.assertEqual(acceptance['status'], '合格')
            robust = acceptance['robust']
            self.assertEqual(robust['status'], 'guaranteed')
            self.assertEqual(robust['selections'], 4)
            self.assertEqual(len(robust['bases']), 2)
            by_ids = {frozenset(p['reading_id'] for p in base['points']): base
                      for base in robust['bases']}
            self.assertEqual(set(by_ids), {frozenset({J1, J2}), frozenset({Y1, Y2})})
            jia_base = by_ids[frozenset({J1, J2})]
            self.assertEqual([p['calibration'] for p in jia_base['points']], [JIA, JIA])
            self.assertEqual(jia_base['calibrations'], {JIA: [-5, 5]})
            worst = jia_base['proof']['worst_uniformity']
            self.assertEqual(worst['true_values'], [5, 15])
            self.assertEqual(worst['uniformity_permille'], 500)
            self.assertEqual(worst['margin'], 0)
            self.assertEqual(jia_base['proof']['worst_minimum']['value'], 5)
            # 逐点取最新（甲点一 + 乙点二）是另一套混合取点：全局最坏确实出现 5 和 25。
            view = View(db, iso(at('21:30')), db.execute('SELECT MAX(seq) FROM events').fetchone()[0])
            analysis = survey.find_bases(view, ZONE)
            self.assertEqual(len(analysis['uncovered']), 2)
            intervals = survey.calibration_intervals(view)
            mixed = [{'value': 10, 'calibration': JIA}, {'value': 20, 'calibration': YI}]
            grid = list(survey._correction_grid(sorted({JIA, YI}), intervals))
            margins = []
            for assignment in grid:
                values = [max(0, ch['value'] + assignment[ch['calibration']]) for ch in mixed]
                lowest, total = min(values), sum(values)
                margins.append((2 * lowest * 1000 - 500 * total, values, assignment))
            worst_margin, worst_values, worst_assignment = min(margins, key=lambda row: row[0])
            self.assertEqual((worst_values, worst_assignment),
                             ([5, 25], {'甲-试': -5, '乙-试': 5}))
            self.assertLess(worst_margin, 0)
            self.assertTrue(audit.replay(db)['matched'])
        # 原业务入口（验收 CLI）与审计重放同样成立。
        cli_path = Path(self.temp.name) / 'cli-bias.sqlite'
        outcome = self.cli('验收', '--db', str(cli_path), '--夹具', str(FIXTURES / 'bias-pilot.json'))
        self.assertEqual(outcome['current']['acceptance'][ZONE]['status'], '合格')
        audited = self.cli('审计', '--db', str(cli_path))
        self.assertTrue(audited['matched'])

    def test_sparse_complete_but_uncovered_blocks_window_signoff(self):
        with open_store(self.path) as db:
            for event in base_ledger():
                submit(db, event)
            submit(db, measure(J1, 't-m-j1-only', '21:05', JIA, '点一', [10, 0], 10))
            submit(db, measure(Y2, 't-m-y2-only', '21:07', YI, '点二', [11, 0], 20))
            acceptance = report.status(db)['acceptance'][ZONE]
            self.assertEqual(acceptance['missing'], [])
            self.assertEqual(acceptance['status'], '无法保证')
            self.assertEqual(acceptance['robust']['status'], 'uncovered')
            self.assertIn('均匀度', acceptance['robust']['cannot']['proof']['failure']['reasons'][0])
            # 窗面见证与处置全部合规，仍不能签收。
            receipts = [submit(db, event) for event in case_chain({'signer': '试办签收岗'})]
            close_receipt = receipts[-1]
            self.assertFalse(close_receipt.get('accepted', True))
            self.assertEqual(close_receipt['status'], '待复核')
            self.assertEqual(close_receipt['review']['road_problems'],
                             ['道路/试点路/点一', '道路/试点路/点二'])
            self.assertEqual(report.status(db)['closures'], [])
            self.assertTrue(audit.replay(db)['matched'])

    def test_primary_only_signature_turns_case_to_review_after_withdrawal(self):
        with open_store(self.path) as db:
            receipts = []
            receipts += [submit(db, e) for e in base_ledger()]
            receipts += [submit(db, e) for e in four_measures()]
            close_data = {'signer': '夜班主证据岗', 'approach': 'primary',
                          'basis': [J1, J2]}
            receipts += [submit(db, e) for e in case_chain(close_data)]
            close_seq = seq_of(receipts, 't-close-1')
            original_payload = first_closure_payload(db)
            before = report.timeline(db, at('21:40'), close_seq)
            self.assertEqual(before['acceptance'][ZONE]['status'], '合格')
            self.assertEqual(before['reviews'][CASE]['status'], '已关闭')
            self.assertEqual(len(before['closures']), 1)
            closure = before['closures'][0]
            self.assertEqual(closure['signing']['mode'], 'primary')
            self.assertEqual([p['reading_id'] for p in closure['signing']['basis']['points']], [J1, J2])
            self.assertEqual(closure['roads']['道路/试点路/点一']['readings'],
                             [seq_of(receipts, 't-m-j1')])
            self.assertEqual(closure['roads']['道路/试点路/点二']['readings'],
                             [seq_of(receipts, 't-m-j2')])
            # 撤回主证据（甲），范围覆盖甲的两条读数。
            wd = withdrawal('撤回-甲', 't-wd-jia', '21:40', '21:00', '21:30', JIA)
            wd_receipt = submit(db, wd)
            wseq = wd_receipt['seq']
            pre = report.timeline(db, at('21:40'), wseq - 1)
            post = report.timeline(db, at('21:40'), wseq)
            self.assertEqual(pre['reviews'][CASE]['status'], '已关闭')
            self.assertEqual(pre['acceptance'][ZONE]['status'], '合格')
            current = post['acceptance'][ZONE]
            self.assertEqual(current['status'], '合格')
            self.assertEqual([p['reading_id'] for p in current['robust']['basis']['points']], [Y1, Y2])
            review = post['reviews'][CASE]
            self.assertEqual(review['status'], '待复核')
            self.assertFalse(review['ready'])
            self.assertIsNone(review['sustaining'])
            self.assertEqual(len(post['closures']), 1)
            self.assertEqual(first_closure_payload(db), original_payload)
            self.assertEqual(report.status(db)['closures'][0]['signing']['basis']['points'][0]['reading_id'], J1)
            self.assertTrue(audit.replay(db)['matched'])

    def test_scope_signature_survives_with_alternative_then_fails_when_second_withdrawn(self):
        with open_store(self.path) as db:
            receipts = []
            receipts += [submit(db, e) for e in base_ledger()]
            receipts += [submit(db, e) for e in four_measures()]
            close_data = {'signer': '夜班备选岗', 'approach': 'scope',
                          'basis': [J1, J2], 'alternative': [Y1, Y2]}
            receipts += [submit(db, e) for e in case_chain(close_data)]
            original_payload = first_closure_payload(db)
            closure = report.status(db)['closures'][0]
            self.assertEqual(closure['signing']['mode'], 'scope')
            self.assertEqual([p['reading_id'] for p in closure['signing']['basis']['points']], [J1, J2])
            self.assertEqual([p['reading_id'] for p in closure['signing']['scope']['points']], [Y1, Y2])
            # 撤去主证据校准甲：备选范围（乙）仍可信且构成完整保证依据，原签收继续有效。
            submit(db, withdrawal('撤回-甲', 't-wd-jia', '21:40', '21:00', '21:30', JIA))
            after_jia = report.status(db)
            self.assertEqual(after_jia['acceptance'][ZONE]['status'], '合格')
            review = after_jia['reviews'][CASE]
            self.assertEqual(review['status'], '已关闭')
            self.assertTrue(review['ready'])
            self.assertEqual(review['sustaining']['mode'], 'scope')
            self.assertEqual([p['reading_id'] for p in review['sustaining']['basis']['points']], [Y1, Y2])
            self.assertEqual(first_closure_payload(db), original_payload)
            # 再撤去另一份校准乙：已签范围全部失信，原签收必须失效。
            submit(db, withdrawal('撤回-乙', 't-wd-yi', '22:05', '21:00', '21:15', YI))
            after_yi = report.status(db)
            self.assertEqual(after_yi['acceptance'][ZONE]['status'], '待重测')
            self.assertEqual(len(after_yi['acceptance'][ZONE]['missing']), 2)
            self.assertEqual(after_yi['reviews'][CASE]['status'], '待复核')
            self.assertIsNone(after_yi['reviews'][CASE]['sustaining'])
            self.assertEqual(first_closure_payload(db), original_payload)
            # 后来补入的合格读数（丁校准，零修正）恢复道路合格，但不能补进已失效签收。
            submit(db, calibration(DING, 't-cal-ding', '丁', hm='22:14', start='22:14'))
            receipts.append(submit(db, measure('试补-丁-点一', 't-m-d1', '22:15', DING, '点一', [10, 0], 10)))
            receipts.append(submit(db, measure('试补-丁-点二', 't-m-d2', '22:15', DING, '点二', [11, 0], 20)))
            recovered = report.status(db)
            self.assertEqual(recovered['acceptance'][ZONE]['status'], '合格')
            self.assertEqual([p['reading_id'] for p in recovered['acceptance'][ZONE]['robust']['basis']['points']],
                             ['试补-丁-点一', '试补-丁-点二'])
            self.assertEqual(recovered['reviews'][CASE]['status'], '待复核')
            self.assertFalse(recovered['reviews'][CASE]['ready'])
            self.assertEqual(first_closure_payload(db), original_payload)
            # 新窗面见证 + 新签收产生第二个关闭快照；原签收及其范围原样保留。
            submit(db, event('witness', '试窗见证丁', 't-wit-ding', '22:20', 0, NIGHT_RULE,
                             {'window': WINDOW, 'direction': '北', 'calibration': DING,
                              'combination': [['L1', 'L1@1', 500]], 'readings': [{'xy': [0, 0], 'value': 4}]}))
            second = submit(db, event('close', CASE, 't-close-2', '22:25', 3, NIGHT_RULE,
                                      {'signer': '复核签收岗'}))
            self.assertEqual(second['status'], '已关闭')
            final = report.status(db)
            self.assertEqual(final['reviews'][CASE]['status'], '已关闭')
            self.assertEqual(len(final['closures']), 2)
            self.assertEqual(first_closure_payload(db), original_payload)
            self.assertEqual(final['closures'][0]['signing']['scope']['points'][0]['reading_id'], Y1)
            second_closure = final['closures'][1]
            self.assertEqual(second_closure['roads']['道路/试点路/点一']['readings'],
                             [seq_of(receipts, 't-m-d1')])
            self.assertEqual(second_closure['roads']['道路/试点路/点二']['readings'],
                             [seq_of(receipts, 't-m-d2')])
            self.assertTrue(audit.replay(db)['matched'])

    def test_legacy_fixture_has_no_robust_section_and_still_replays(self):
        with open_store(self.path) as db:
            receipts = consume(db, FIXTURES / 'survey-normal.json')
            self.assertGreater(len(receipts), 10)
            acceptance = report.status(db)['acceptance']['路口']
            self.assertEqual(acceptance['status'], '合格')
            self.assertNotIn('robust', acceptance)
            self.assertEqual(acceptance['mean'], {'sum': 34, 'count': 2})
            self.assertEqual(survey.correction_of({'correction': [-3, 7]}), (-3, 7))
            self.assertEqual(survey.correction_of({}), (0, 0))
            self.assertEqual(survey.correction_of(None), (0, 0))
            self.assertTrue(audit.replay(db)['matched'])

    def test_bad_correction_interval_and_flag_roll_back(self):
        with open_store(self.path) as db:
            before = audit.snapshot(db)
            bad_cal = calibration(JIA, 'bad-cal', '甲', correction=[5, -5])
            with self.assertRaises(InputError):
                submit(db, bad_cal)
            bad_zone = zone_event()
            bad_zone['event_id'] = 'bad-zone'
            bad_zone['data']['correction_acceptance'] = '是'
            with self.assertRaises(InputError):
                submit(db, bad_zone)
            self.assertEqual(audit.snapshot(db), before)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM events').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
