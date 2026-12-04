import copy
import json
import subprocess
import sys
import sysconfig
import tempfile
import unittest
from pathlib import Path

from roadlight import audit, report
from roadlight.__main__ import FIXTURES, load
from roadlight.model import Conflict, InputError
from roadlight.store import open_store, submit
from roadlight.settlement import _MinCostFlow


def at(clock):
    return f'2026-01-02T{clock}:00+08:00'


class SettlementTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='roadlight-settle-')
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'road.sqlite'

    def settle(self, db, name):
        receipts = [submit(db, event) for event in load(FIXTURES / f'{name}.json')]
        return [row for row in receipts if row.get('status') in ('已过账', '已复核')]

    def test_three_closings_reallocation_and_net_balances(self):
        with open_store(self.path) as db:
            rows = self.settle(db, 'settlement')
            posting, review_one, review_two = rows

            # 初次过账：按贡献强度集中承付，整批 12 分全额入账。
            self.assertEqual(posting['allocations'],
                             {'电费一': {'甲路': 6}, '电费二': {'乙路': 6}})
            self.assertEqual(posting['pending'], 0)
            self.assertEqual([(e['bill'], e['zone'], e['direction']) for e in posting['entries']],
                             [('电费一', '甲路', '过账'), ('电费二', '乙路', '过账')])

            # 第一次复核：撤回乙表二后，乙路仍能承担电费一，电费二只能给甲。
            self.assertEqual(review_one['allocations'],
                             {'电费一': {'乙路': 6}, '电费二': {'甲路': 6}})
            self.assertEqual(review_one['pending'], 0)
            directions = {(e['bill'], e['zone']): e['direction'] for e in review_one['entries']}
            self.assertEqual(directions[('电费一', '乙路')], '补记')
            self.assertEqual(directions[('电费一', '甲路')], '冲减')
            self.assertEqual(directions[('电费二', '甲路')], '补记')
            self.assertEqual(directions[('电费二', '乙路')], '冲减')

            # 第二次复核：乙路时段一依据也被撤回，两笔合计仅 6 分可入账。
            self.assertEqual(review_two['allocations'],
                             {'电费一': {'甲路': 6}, '电费二': {}})
            self.assertEqual(review_two['pending'], 6)
            self.assertEqual(review_two['pending_by_bill'], {'电费一': 0, '电费二': 6})

            # 净余额：甲路仍承 6 分，乙路归零，待核 6 分。
            current = report.status(db)
            net = {}
            for row in current['allocations'].values():
                net[row['zone']] = net.get(row['zone'], 0) + row['amount']
            self.assertEqual(net, {'甲路': 6, '乙路': 0})
            self.assertEqual({key.split('/')[1]: row['amount']
                              for key, row in current['pending'].items()},
                             {'电费一': 0, '电费二': 6})
            self.assertTrue(audit.replay(db)['matched'])

    def test_review_keeps_original_entries_and_is_idempotent(self):
        events = load(FIXTURES / 'settlement.json')
        with open_store(self.path) as db:
            first = [submit(db, event) for event in events]
            before = audit.snapshot(db)
            # 原样重交最后一笔复核事件：返回原回执，不重复记账。
            self.assertEqual(submit(db, events[-1]), first[-1])
            self.assertEqual(submit(db, events[-1]), first[-1])
            self.assertEqual(audit.snapshot(db), before)

            # 同 ID 绑定不同内容须报冲突。
            tampered = copy.deepcopy(events[-1])
            tampered['rule_version'] = '被篡改'
            with self.assertRaises(Conflict):
                submit(db, tampered)

            # 原过账与历次调账分录都能按到达序号查回。
            post_seq = next(r['seq'] for e, r in zip(events, first)
                            if e['event_id'] == 'posting-关账一-1')
            view = report.timeline(db, at('22:30'), post_seq)
            self.assertEqual([(e['bill'], e['zone'], e['direction'], e['amount'])
                              for e in view['entries']],
                             [('电费一', '甲路', '过账', 6), ('电费二', '乙路', '过账', 6)])
            review_seq = first[-1]['seq']
            final_view = report.timeline(db, at('22:55'), review_seq)
            self.assertEqual(len(final_view['entries']), 9)

    def test_mid_period_lost_reception_blocks_whole_bill(self):
        with open_store(self.path) as db:
            posting = self.settle(db, 'settlement-gap')[0]
            eligibility = posting['eligibility']['电费四']
            # 丙路前后段恢复受光，但中段显式零贡献，整笔不能由丙路承担。
            self.assertFalse(eligibility['丙路']['eligible'])
            self.assertTrue(any('对必测点无正贡献' in reason for reason in eligibility['丙路']['reasons']))
            self.assertTrue(any('缺少始终有效的合格验收' in reason
                                for reason in eligibility['丙路']['reasons']))
            # 全程健康的丁路整笔承付，无需留待核款。
            self.assertEqual(posting['allocations'], {'电费四': {'丁路': 4}})
            self.assertEqual(posting['pending'], 0)
            self.assertTrue(audit.replay(db)['matched'])

    def test_bill_arrival_order_does_not_change_result(self):
        events = load(FIXTURES / 'settlement.json')
        head = [e for e in events if e['type'] in ('budget', 'bill')]
        tail = [e for e in events if e not in head]
        shuffled = [*reversed(head), *tail]
        with open_store(self.path) as db:
            receipts = [submit(db, event) for event in shuffled]
        posting = next(r for r in receipts if r.get('status') == '已过账')
        self.assertEqual(posting['allocations'],
                         {'电费一': {'甲路': 6}, '电费二': {'乙路': 6}})

    def test_budget_cap_forces_split_to_second_strongest_road(self):
        network = _MinCostFlow()
        network.edge('源', '账单', 6, 0)
        network.edge('账单', '强路', 6, 1)
        network.edge('账单', '弱路', 6, 2)
        network.edge('强路', '汇', 2, 0)
        network.edge('弱路', '汇', 6, 0)
        total = network.solve('源', '汇')
        self.assertEqual(total, 6)
        self.assertEqual(network.used('账单', '强路'), 2)
        self.assertEqual(network.used('账单', '弱路'), 4)

    def test_posting_twice_and_review_before_posting_are_rejected(self):
        events = load(FIXTURES / 'settlement.json')
        with open_store(self.path) as db:
            original = next(e for e in events if e['type'] == 'posting')
            for event in events:
                if event['type'] == 'review':
                    break
                submit(db, event)
            # 原样重交过账返回原回执；换标识再过账则撞上版本冲突。
            first_receipt = submit(db, original)
            self.assertEqual(submit(db, original), first_receipt)
            another = copy.deepcopy(original)
            another['event_id'] = 'posting-关账一-重复'
            with self.assertRaises(Conflict):
                submit(db, another)
        # 有账单与预算、但尚未过账时，复核须被拒绝。
        pending_path = self.path.parent / 'pending.sqlite'
        with open_store(pending_path) as db:
            for event in events:
                if event['type'] in ('posting', 'review', 'withdraw'):
                    continue
                submit(db, event)
            review = copy.deepcopy(next(e for e in events if e['type'] == 'review'))
            review['event_id'] = 'review-无过账-1'
            review['expected_version'] = 0
            with self.assertRaisesRegex(InputError, '复核前须先办理过账'):
                submit(db, review)

    def cli(self, *args):
        python = sys.executable or str(Path(sysconfig.get_config_var('BINDIR')) / 'python3')
        return subprocess.run([python, '-B', '-m', 'roadlight', *args], text=True,
                              capture_output=True, check=True, timeout=25).stdout

    def test_cli_settlement_entry_timeline_and_audit(self):
        outcome = json.loads(self.cli('结算', '--db', str(self.path),
                                      '--夹具', str(FIXTURES / 'settlement.json')))
        self.assertEqual(outcome['receipts'][-1]['status'], '已复核')
        snapshot = json.loads(self.cli('时点', '--db', str(self.path),
                                       '--业务时刻', at('22:30'), '--截至序号',
                                       str(outcome['receipts'][20]['seq'])))
        self.assertEqual(snapshot['settlements']['关账一']['status'], '已过账')
        self.assertEqual(len(snapshot['entries']), 2)
        audited = json.loads(self.cli('审计', '--db', str(self.path)))
        self.assertTrue(audited['matched'])


if __name__ == '__main__':
    unittest.main()
