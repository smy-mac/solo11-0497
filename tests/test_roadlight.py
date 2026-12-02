import copy
import json
import subprocess
import sys
import sysconfig
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import roadlight
from roadlight import audit, report
from roadlight.__main__ import FIXTURES, consume, load
from roadlight.model import Conflict, InputError
from roadlight.store import open_store, submit


def at(clock):
    return f'2026-01-02T{clock}:00+08:00'


def event_seq(receipts, event_id):
    return next(row['seq'] for row in receipts if row['event_id'] == event_id)


def setUpModule():
    print(f'roadlight.__file__ = {roadlight.__file__}', flush=True)


class RoadlightTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='roadlight-test-')
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'roadlight.sqlite'

    def fixture(self, db, name):
        return consume(db, FIXTURES / f'{name}.json')

    def test_survey_coverage_dark_area_and_uniformity(self):
        with open_store(self.path) as db:
            receipts = self.fixture(db, 'survey-normal')
            last = receipts[-1]['seq']
            missing = report.timeline(db, at('21:04'), last - 1)['acceptance']['路口']
            self.assertEqual(missing['status'], '缺证')
            self.assertEqual(missing['missing'], [{'cell': '人行道', 'xy': [1, 0]}])
            self.assertEqual(missing['cells']['人行道']['values'], [])
            self.assertEqual(missing['outside'][0]['xy'], [99, 0])
            good = report.status(db)['acceptance']['路口']
            self.assertEqual(good['status'], '合格')
            self.assertTrue(good['minimum']['passed'] and good['uniformity']['passed'])
            self.assertEqual(good['mean'], {'sum': 34, 'count': 2})
            self.assertEqual(good['dark_regions'], [{'area': 1, 'cells': ['暗格'], 'coordinates': [[-1, 0]], 'passed': True}])
            self.fixture(db, 'survey-failure')
            poor = report.status(db)['acceptance']['路口']
            self.assertEqual(poor['status'], '不合格')
            self.assertTrue(poor['minimum']['passed'])
            self.assertFalse(poor['uniformity']['passed'])
            self.fixture(db, 'survey-dark-failure')
            extension = report.status(db)['acceptance']['路口']['dark_regions'][0]
            self.assertEqual(extension['area'], 2)
            self.assertIn('路口', extension['cells'])
            self.assertFalse(extension['passed'])
            self.assertTrue(db.execute("SELECT COUNT(*) FROM dependencies WHERE relation='道路裁定'").fetchone()[0])

    def test_dispatch_does_not_change_actual_and_dimming_rejection_cites_lamps(self):
        with open_store(self.path) as db:
            rows = self.fixture(db, 'lighting-failure')
            refusal = rows[-2]
            self.assertFalse(refusal['accepted'])
            self.assertFalse(rows[-1]['accepted'])
            point = refusal['failures'][0]
            self.assertEqual((point['total'], point['minimum']), (13, 18))
            self.assertEqual({row['lamp']: row['contribution'] for row in point['cells']}, {'A': 5, 'B': 8, 'C': 0})
            self.assertEqual(report.status(db)['plans']['欠照']['status'], '拒绝')
            rows = self.fixture(db, 'lighting-normal')
            dispatch = event_seq(rows, 'dispatch-正常计划-3')
            view = report.timeline(db, at('21:15'), dispatch)
            self.assertEqual(view['plans']['正常计划']['status'], '已下发')
            self.assertEqual(view['operation']['A']['level'], 500)
            self.assertEqual(view['execution'], {})
            self.assertEqual(rows[-2]['status'], '部分生效')
            self.assertEqual(rows[-1]['status'], '已生效')
            view = report.status(db)
            self.assertEqual(view['operation']['A']['level'], 750)
            self.assertEqual(view['operation']['C']['seq'], 7)

    def test_missing_matrix_cell_blocks_plan_but_zero_is_explicit(self):
        events = load(FIXTURES / 'lighting-normal.json')
        del events[0]['data']['cells']['3,0,0,北,开放']
        with open_store(self.path) as db:
            for event in events[:-2]:
                last = submit(db, event)
            self.assertFalse(last['accepted'])
            prediction = report.status(db)['predictions']['道路/路口/路口']
            self.assertFalse(prediction['known'])
            self.assertIsNone(prediction['points'][0]['total'])
            self.assertEqual(prediction['points'][0]['cells'][2]['contribution'], 0)

    def test_case_eligibility_duplicate_and_road_gate(self):
        with open_store(self.path) as db:
            rows = self.fixture(db, 'complaint-failure')
            self.assertEqual(rows[14]['case'], '首案')
            self.assertEqual(rows[14]['status'], '并入在办')
            before = report.timeline(db, at('21:03'), rows[16]['seq'])
            self.assertEqual(before['reviews']['首案']['witness']['excess'], 5)
            reasons = {row['id']: row['reasons'] for row in before['reviews']['首案']['rejected']}
            self.assertIn('窗面见证不在适用夜间规则时段', reasons['白天'])
            self.assertIn('测量方向不符', reasons['错向'])
            self.assertFalse(rows[-1]['accepted'])
            self.assertEqual(rows[-1]['review']['witness']['excess'], 0)
            self.assertIn('道路/路口/路口', rows[-1]['review']['road_problems'])
            self.assertEqual(report.status(db)['closures'], [])
            self.fixture(db, 'complaint-normal')
        with open_store(self.path) as db:
            view = report.status(db)
            self.assertEqual(view['reviews']['首案']['status'], '已关闭')
            self.assertEqual(len(view['cases']), 1)
            self.assertEqual(view['closures'][0]['case'], '首案')
            self.assertEqual(view['closures'][0]['signer'], '演示签收岗')
            self.assertEqual(len(report.history(db, '窗一', 'A', at('21:10'))), 1)
            self.assertTrue(audit.replay(db)['matched'])

    def test_replacement_and_late_old_generation_keep_two_signatures(self):
        with open_store(self.path) as db:
            rows = self.fixture(db, 'replacement')
            seq = rows[-1]['seq']
            old_known = report.timeline(db, at('21:14'), 29)
            old_corrected = report.timeline(db, at('21:14'), seq)
            self.assertEqual(old_known['operation']['A']['seq'], 5)
            self.assertEqual(old_corrected['operation']['A']['seq'], 32)
            self.assertEqual(old_corrected['operation']['A']['end'], '2026-01-02T13:25:00.000000+00:00')
            installed = report.timeline(db, at('21:25'), seq)
            self.assertEqual(installed['operation']['A']['status'], '未知')
            self.assertEqual(installed['acceptance']['路口']['status'], '待重测')
            self.assertEqual(installed['acceptance']['远段']['seq'], old_known['acceptance']['远段']['seq'])
            road_only = report.timeline(db, at('21:29'), seq)
            self.assertEqual(road_only['acceptance']['路口']['status'], '合格')
            self.assertEqual(road_only['reviews']['首案']['status'], '复开待见证')
            self.assertFalse(rows[-3]['accepted'])
            view = report.status(db)
            self.assertEqual(view['operation']['A']['generation'], 2)
            self.assertEqual(view['operation']['A']['seq'], 31)
            self.assertEqual([c['combination'][0][1] for c in view['closures']], ['A@1', 'A@2'])
            self.assertEqual(view['closures'][0], old_known['closures'][0])

    def test_late_actual_gear_correction_invalidates_old_combination_only(self):
        events = load(FIXTURES / 'replacement.json')
        with open_store(self.path) as db:
            for event in events[:31]:
                submit(db, event)
            # Actual level changed after the original measurements and arrived after replacement.
            late = copy.deepcopy(events[31])
            for position in (26, 27, 28):
                self.assertEqual(events[position]['object_id'], '换前计划')
            late['data']['level'] = 750
            row = submit(db, late)
            self.assertEqual(row['status'], '偏差待处置')
            prior = report.timeline(db, at('21:18'), 31)
            corrected = report.timeline(db, at('21:18'), row['seq'])
            self.assertEqual(prior['operation']['A']['level'], 500)
            self.assertEqual(corrected['operation']['A']['level'], 750)
            self.assertEqual(corrected['acceptance']['路口']['status'], '待重测')
            self.assertEqual(corrected['closures'], prior['closures'])
            current = report.status(db)
            self.assertEqual(current['operation']['A']['generation'], 2)
            self.assertEqual(current['operation']['A']['level'], 500)
            self.assertEqual(current['operation']['C']['seq'], 7)

    def test_stuck_local_recovery_and_new_claim_links(self):
        with open_store(self.path) as db:
            rows = self.fixture(db, 'stuck')
            before = report.timeline(db, at('21:39'), rows[-1]['seq'])
            after = report.timeline(db, at('21:40'), rows[-1]['seq'])
            plan = after['plans']['双灯夜调']
            self.assertEqual(before['plans']['双灯夜调']['status'], '部分生效')
            self.assertEqual(plan['execution']['A']['status'], '卡档')
            self.assertEqual(plan['execution']['B']['status'], '成功')
            self.assertEqual(plan['status'], '偏差待处置')
            self.assertEqual(after['operation']['A']['level'], 1000)
            self.assertEqual(after['reviews']['首案']['predicted_peak'], 16)
            self.assertEqual(after['reviews']['首案']['status'], '复开待见证')
            self.assertEqual(before['acceptance']['远段'], after['acceptance']['远段'])
            result = report.status(db)
            self.assertEqual(result['plans']['欠照救济']['status'], '拒绝')
            self.assertEqual(result['reviews']['首案']['status'], '已关闭')
            self.assertEqual(result['cases']['后案']['previous'], {'case': '首案', 'closure': 53, 'different_configuration': False})
            changed = load(FIXTURES / 'calibration.json')[13]
            changed['event_id'] = '更改后独立诉称'
            changed['object_id'] = '迁移后的诉称'
            changed['at'] = at('21:52')
            # At a new window rule the same physical window still links its prior closure.
            window = copy.deepcopy(load(FIXTURES / 'calibration.json')[9])
            window.update(event_id='下一窗规则', at=at('22:05'), expected_version=1, rule_version='夜间-2')
            window['data'].update(start=at('22:05'), end=at('23:10'))
            submit(db, window)
            changed.update(at=at('22:06'), rule_version='夜间-2')
            changed['data'].update(start=at('22:06'), end=at('22:07'))
            submit(db, changed)
            self.assertEqual(report.status(db)['cases'][changed['object_id']]['previous']['closure'], 53)

    def test_claim_after_shield_change_links_different_configuration(self):
        events = load(FIXTURES / 'stuck.json')
        original = events[53]
        with open_store(self.path) as db:
            for event in events[:48]:
                submit(db, event)
            claim = copy.deepcopy(original)
            claim['at'] = claim['data']['start'] = at('21:47')
            submit(db, claim)
            link = report.status(db)['cases']['后案']['previous']
            self.assertEqual(link, {'case': '首案', 'closure': 38, 'different_configuration': True})

    def test_withdrawal_failure_recovery_conserves_evidence_and_closures(self):
        events = load(FIXTURES / 'calibration.json')
        with open_store(self.path) as db:
            rows = [submit(db, event) for event in events[:55]]
            old = report.timeline(db, at('21:50'), 54)
            corrected = report.timeline(db, at('21:50'), 55)
            self.assertEqual(old['reviews']['首案']['status'], '已关闭')
            self.assertEqual(corrected['acceptance']['路口']['status'], '待重测')
            self.assertEqual(corrected['reviews']['首案']['status'], '待复核')
            self.assertEqual(corrected['reviews']['首案']['witness']['id'], '遮光见证')
            self.assertFalse(corrected['reviews']['首案']['ready'])
            self.assertEqual(corrected['closures'], old['closures'])
            self.assertEqual(corrected['acceptance']['远段'], old['acceptance']['远段'])
            withdrawal_reasons = {r['id']: r['reasons'] for r in corrected['acceptance']['路口']['rejected']}
            self.assertIn('校准在该时刻失信', withdrawal_reasons['遮光重测-路口'])
            self.assertNotIn('校准在该时刻失信', withdrawal_reasons['换灯重测-路口'])
            self.assertEqual(corrected['acceptance']['路口']['cells']['暗格']['values'][0]['calibration'], '甲-1')
            before = audit.snapshot(db)

            def crash(stage):
                self.assertEqual(stage, '道路裁定后')
                self.assertGreater(len(audit.snapshot(db)['records']), len(before['records']))
                raise RuntimeError('模拟中断')

            with self.assertRaisesRegex(RuntimeError, '模拟中断'):
                submit(db, events[55], fail=crash)
            self.assertEqual(audit.snapshot(db), before)
        with open_store(self.path) as db:
            self.assertEqual(audit.snapshot(db), before)
            receipt = submit(db, events[55])
            self.assertEqual(receipt['seq'], rows[-1]['seq'] + 1)
            once = audit.snapshot(db)
            self.assertEqual(submit(db, events[55]), receipt)
            self.assertEqual(audit.snapshot(db), once)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE domain='acceptance' AND seq=?",
                                        (receipt['seq'],)).fetchone()[0], 1)
            submit(db, events[56])
            road_recovered = report.status(db)
            self.assertEqual(road_recovered['acceptance']['路口']['status'], '合格')
            self.assertFalse(road_recovered['reviews']['首案']['ready'])
            for event in events[57:]:
                submit(db, event)
            recovered = report.status(db)
            self.assertEqual(recovered['acceptance']['路口']['status'], '合格')
            self.assertEqual(recovered['reviews']['首案']['status'], '已关闭')
            self.assertEqual(len(recovered['closures']), 4)
            self.assertEqual(recovered['closures'][:3], old['closures'])
            self.assertEqual(recovered['acceptance']['远段'], old['acceptance']['远段'])
            self.assertEqual(sum(len(c['values']) for c in recovered['acceptance']['路口']['cells'].values()), 3)
            self.assertTrue(audit.replay(db)['matched'])

    def test_concurrent_version_conflict_and_invalid_event_atomicity(self):
        events = load(FIXTURES / 'lighting-normal.json')
        with open_store(self.path) as db:
            for event in events[:13]:
                submit(db, event)
            before = audit.snapshot(db)
            bad = copy.deepcopy(events[13])
            bad['rule_version'] = '错误规则'
            with self.assertRaises(InputError):
                submit(db, bad)
            self.assertEqual(audit.snapshot(db), before)
        race = threading.Barrier(2)

        def approve(label):
            modify = copy.deepcopy(events[13])
            modify['event_id'] = label
            modify['at'] = at('21:11') if label == '乙班' else at('21:10')
            with open_store(self.path) as db:
                race.wait(timeout=5)
                try:
                    return submit(db, modify)
                except Conflict:
                    return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(approve, ['甲班', '乙班']))
        with open_store(self.path) as db:
            self.assertEqual(sum(row is not None for row in outcomes), 1)
            self.assertEqual(report.status(db)['plans']['正常计划']['status'], '批准')
            after = audit.snapshot(db)
            self.assertEqual(len(after['events']), len(before['events']) + 1)
            self.assertEqual(len(after['records']), len(before['records']) + 1)
            added = set(after['dependencies']) - set(before['dependencies'])
            winner = next(row for row in outcomes if row)
            self.assertEqual({row[0] for row in added}, {winner['seq']})
            self.assertEqual({row[-1] for row in added}, {'审批依据'})
            self.assertEqual({row[3] for row in added}, {'道路/路口/路口', '道路/路口/人行道', '窗面/窗一'})
            changed = copy.deepcopy(events[0])
            changed['data']['cells'].clear()
            with self.assertRaises(Conflict):
                submit(db, changed)
            self.assertEqual(audit.snapshot(db), after)

    def test_measurement_correction_as_of_and_half_open_end(self):
        with open_store(self.path) as db:
            rows = self.fixture(db, 'survey-normal')
            correction = copy.deepcopy(load(FIXTURES / 'survey-normal.json')[-1])
            correction.update(event_id='仪表抄录更正', expected_version=1)
            correction['data']['readings'][0]['value'] = 60
            revised = submit(db, correction)
            old = report.timeline(db, at('21:04'), rows[-1]['seq'])
            new = report.timeline(db, at('21:04'), revised['seq'])
            self.assertEqual(old['acceptance']['路口']['status'], '合格')
            self.assertEqual(new['acceptance']['路口']['status'], '不合格')
            self.assertEqual(new['road_evidence']['人行道原始']['seq'], revised['seq'])
            self.assertEqual(old['road_evidence']['人行道原始']['readings'][0]['value'], 16)
            self.assertNotIn('路口', report.timeline(db, at('23:59'), revised['seq'])['acceptance'])

    def cli(self, *args):
        python = sys.executable or str(Path(sysconfig.get_config_var('BINDIR')) / 'python3')
        result = subprocess.run([python, '-B', '-m', 'roadlight', *args], text=True,
                                capture_output=True, check=True, timeout=25)
        return result.stdout

    def test_public_entries_each_from_empty_and_demo_audit(self):
        for command, subsystem in [('验收', 'survey'), ('调光', 'lighting'), ('投诉', 'complaint')]:
            self.assertIn('SQLite 文件路径', self.cli(command, '--help'))
            for scenario in ('normal', 'failure'):
                with self.subTest(command=command, scenario=scenario):
                    path = self.path.parent / f'{subsystem}-{scenario}.sqlite'
                    outcome = json.loads(self.cli(command, '--db', str(path), '--夹具',
                                                  str(FIXTURES / (path.stem + '.json'))))
                    self.assertGreater(len(outcome['receipts']), 12)
                    self.assertIn('current', outcome)
                    audited = json.loads(self.cli('审计', '--db', str(path)))
                    self.assertTrue(audited['matched'])
        demo = json.loads(self.cli('演示', '--db', str(self.path)))
        self.assertTrue(demo['audit']['matched'])
        old = json.loads(self.cli('时点', '--db', str(self.path), '--业务时刻', at('21:14'), '--截至序号', '29'))
        self.assertEqual(old['operation']['A']['generation'], 1)
        self.assertEqual(len(demo['current']['closures']), 4)
        history = json.loads(self.cli('历史', '--db', str(self.path), '--窗面', '窗一', '--灯位', 'A',
                                      '--业务时刻', at('22:03')))
        self.assertEqual(len(history['treatments']), 3)
        self.assertEqual(len(history['closures']), 4)

    def import_lighting(self, events):
        path = self.path.parent / '调光事件.json'
        path.write_text(json.dumps(events, ensure_ascii=False), encoding='utf-8')
        return json.loads(self.cli('调光', '--db', str(self.path), '--夹具', str(path)))

    def plan_at(self, key, clock, seq):
        result = json.loads(self.cli('时点', '--db', str(self.path), '--业务时刻', at(clock),
                                     '--截至序号', str(seq)))
        return result['plans'][key]

    def revised_zone(self, events, key, clock, rule, minimum):
        original = next(event for event in events if event['type'] == 'zone' and event['object_id'] == key)
        event = copy.deepcopy(original)
        event.update(event_id=f'规则修订-{key}', at=at(clock), rule_version=rule, expected_version=1)
        event['data'].update(start=at(clock), junction_min=minimum)
        return event

    def test_public_cli_draft_keeps_original_junction_rule_and_new_plan_can_execute(self):
        events = load(FIXTURES / 'lighting-failure.json')
        draft = self.import_lighting(events[:-2])
        draft_seq = draft['receipts'][-1]['seq']
        original = draft['current']['plans']['欠照']
        start = original['start']
        target = '道路/路口/路口'
        basis = original['surface_rules'][start][target]
        self.assertEqual((original['rule'], basis['rule'], basis['junction_min']), ('网络-1', '道路-1', 18))
        self.assertEqual(basis['seq'], event_seq(draft['receipts'], 'zone-路口-1'))
        failure = original['draft_precheck'][start][0]
        self.assertEqual((failure['total'], failure['minimum'], failure['rule_seq']), (13, 18, basis['seq']))
        self.assertEqual(original['surface_rules'][start]['窗面/窗一']['limit'], 9)

        revised = self.revised_zone(events, '路口', '21:11', '道路-2', 1)
        refusal = self.import_lighting([revised, *events[-2:]])
        revised_receipt, rejected, blocked = refusal['receipts']
        self.assertFalse(rejected['accepted'])
        self.assertFalse(blocked['accepted'])
        change = next(item for item in rejected['failures'] if item['target'] == target)
        self.assertIn('冻结受光面规则已过时', change['reason'])
        self.assertEqual(change['frozen'], basis)
        self.assertEqual((change['current']['rule'], change['current']['junction_min'], change['current']['seq']),
                         ('道路-2', 1, revised_receipt['seq']))
        self.assertEqual(refusal['current']['operation']['A']['level'], 500)
        self.assertEqual(self.plan_at('欠照', '21:16', draft_seq), original)

        fresh = []
        for event in events[-3:]:
            event = copy.deepcopy(event)
            event.update(object_id='新计划', event_id='新-' + event['event_id'], at=at('21:11'))
            fresh.append(event)
        fresh.append({'type': 'execute', 'object_id': '新计划', 'event_id': '新计划-A-实档',
                      'at': at('21:12'), 'expected_version': 3, 'rule_version': '网络-1',
                      'data': {'lamp': 'A', 'config': 'A@1', 'generation': 1, 'plan_version': 1, 'level': 250}})
        executed = self.import_lighting(fresh)
        self.assertEqual([item['status'] for item in executed['receipts']], ['草拟', '批准', '已下发', '已生效'])
        new_plan = executed['current']['plans']['新计划']
        self.assertEqual(new_plan['surface_rules'][start][target], change['current'])
        self.assertEqual(new_plan['draft_precheck'][start], [])
        self.assertEqual(executed['current']['operation']['A']['level'], 250)
        after = self.plan_at('欠照', '21:16', executed['receipts'][-1]['seq'])
        self.assertEqual(after['status'], '拒绝')
        self.assertEqual(after['surface_rules'], original['surface_rules'])
        self.assertEqual(after['draft_precheck'], original['draft_precheck'])
        self.assertEqual(self.import_lighting([events[-2]])['receipts'], [rejected])
        with open_store(self.path) as db:
            self.assertIn((f"规则/zone/路口/{basis['seq']}", '计划/欠照'), db.execute(
                'SELECT source, target FROM dependencies WHERE seq=? AND relation=?',
                (draft_seq, '冻结受光面规则')).fetchall())
        self.assertTrue(json.loads(self.cli('审计', '--db', str(self.path)))['matched'])

    def test_public_cli_dispatch_checks_approved_scope_across_execution_window(self):
        events = load(FIXTURES / 'lighting-normal.json')
        approved = self.import_lighting(events[:14])['receipts'][-1]
        self.assertEqual(approved['status'], '批准')
        dispatch = events[14]
        # Both late-arriving rule events become effective inside the execution window.
        unrelated = self.revised_zone(events, '远段', '21:30', '远段-2', 100)
        related = self.revised_zone(events, '路口', '21:31', '道路-2', 1)
        other_path = self.path.parent / '远段规则.sqlite'
        inputs = self.path.parent / '远段规则.json'
        inputs.write_text(json.dumps([*events[:14], unrelated, dispatch], ensure_ascii=False), encoding='utf-8')
        allowed = json.loads(self.cli('调光', '--db', str(other_path), '--夹具', str(inputs)))
        self.assertEqual(allowed['receipts'][-1]['status'], '已下发')

        denied = self.import_lighting([unrelated, related, dispatch])
        receipt = denied['receipts'][-1]
        self.assertFalse(receipt['accepted'])
        self.assertEqual(receipt['status'], '拒绝')
        self.assertEqual({item['target'] for item in receipt['failures']}, {'道路/路口/路口', '道路/路口/人行道'})
        self.assertEqual({item['at'] for item in receipt['failures']}, {'2026-01-02T13:31:00.000000+00:00'})
        self.assertEqual(denied['current']['execution'], {})
        self.assertIsNone(denied['current']['plans']['正常计划']['dispatch_seq'])
        self.assertEqual(self.plan_at('正常计划', '21:31', approved['seq'])['status'], '批准')
        self.assertEqual(self.import_lighting([events[13]])['receipts'], [approved])

    def test_public_cli_freezes_known_rule_transition_and_blocks_new_window_rule(self):
        events = load(FIXTURES / 'lighting-normal.json')
        scheduled = self.revised_zone(events, '路口', '21:31', '道路-2', 19)
        first = self.import_lighting([*events[:12], scheduled, *events[12:14]])
        plan = first['current']['plans']['正常计划']
        target = '道路/路口/路口'
        self.assertEqual([rule[target]['rule'] for rule in plan['surface_rules'].values()], ['道路-1', '道路-2'])
        self.assertEqual(first['receipts'][-1]['status'], '批准')

        window = copy.deepcopy(next(event for event in events if event['type'] == 'window'))
        window.update(event_id='窗面边界修订', at=at('21:32'), expected_version=1, rule_version='夜间-2')
        window['data'].update(start=at('21:32'), limit=7)
        outcome = self.import_lighting([window, events[14]])['receipts']
        rejection = outcome[-1]
        self.assertFalse(rejection['accepted'])
        self.assertEqual({failure['target'] for failure in rejection['failures']}, {'窗面/窗一'})
        self.assertEqual({failure['frozen']['limit'] for failure in rejection['failures']}, {9})
        self.assertEqual({failure['current']['limit'] for failure in rejection['failures']}, {7})
