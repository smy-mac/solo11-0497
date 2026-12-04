"""电费分摊结算。

一盏路灯同时照亮多段道路，电费却按灯位出具。本模块在月底关账时把每笔
电费明细分摊给确实接受过照明服务、且在批次预算内仍有余额的服务区。

资格判定按结算时已收到的记录回看整个左闭右开用电时段，并在规则、运行或
验收发生变化的时点切分子时段分别核对：

1. 运行：灯位在每个子时段都以账单所列配置与档位实际运行；
2. 受光：账单灯位在该服务区全部必测点的配光格都可查齐，且至少一个必测点
   取得正贡献（显式零贡献不能建立分摊关系），逐灯取整沿用 lighting.predict；
3. 验收：每个适用规则时段都能取到该规则下、采样时刻落在时段内的合格裁定，
   期末合格不能补上中途的缺证，校准撤回后的失信实测由 survey 裁定排除。

分摊先求整批合法入账金额的最大值，再在所有最优解中按固定政策取舍：
每笔费用优先集中承付给贡献最强的合格道路，仅在预算受限时才拆向次强道路
（贡献相同按道路标识排序）。账单到达顺序不影响结果。复核不增量修补，而是
按当前事实重算整批目标分摊，再以冲减、补记分录落到与原过账一致的净额，
原始分录始终保留，可按到达序号回看。
"""

from . import lighting, survey
from .model import integer, interval, require, text

EVENTS = {'budget', 'bill', 'posting', 'review'}
POLICY = '贡献优先集中承付'


def _boundaries(view, bill, zones):
    """收集用电时段内任一服务区的运行、规则与验收变化时点。"""
    start, end = bill['start'], bill['end']
    points = {start}
    known = view.at('9999')
    for zone_id in zones:
        for domain, key in (('lamp', bill['lamp']), ('run', f"{bill['lamp']}/{bill['config']}"),
                            ('zone', zone_id), ('acceptance', zone_id)):
            for _, row in known.history(domain, key):
                for when in (row['effective'], row.get('start'), row.get('end')):
                    if when and start < when < end:
                        points.add(when)
    return sorted(points)


def _mandatory_samples(zone):
    return [xy for cell in zone['cells'].values() if not cell['exempt'] for xy in cell['samples']]


def _reception(instant, lamp_id, zone):
    """核对配光格齐全性、正贡献，并汇总该子时段的贡献强度。"""
    forecast = lighting.predict(instant, _mandatory_samples(zone))
    complete, positive, strength = True, False, 0
    for point in forecast['points']:
        entry = next(cell for cell in point['cells'] if cell['lamp'] == lamp_id)
        if entry['full'] is None:
            complete = False
        contribution = entry['contribution']
        if contribution is not None:
            strength += contribution
            if contribution > 0:
                positive = True
    return complete, positive, strength


def _rule_spans(view, zone_id, instants, start, end):
    """按子时段边界归并适用规则时段，边界处规则失效即视为缺证。"""
    spans, current_start, current_rule = [], None, None
    for when in instants:
        zone = view.at(when).get('zone', zone_id)
        if zone is None or not (zone['start'] <= when < zone['end']):
            return None
        if current_rule is None:
            current_start, current_rule = when, zone['rule']
        elif zone['rule'] != current_rule:
            spans.append((current_start, when, current_rule))
            current_start, current_rule = when, zone['rule']
    if current_rule is not None:
        spans.append((current_start, end, current_rule))
    return spans


def _qualified_verdicts(view, zone_id, spans):
    """每个规则时段取结算视角下仍可信的合格裁定。

    历史 acceptance 行是写入时刻的投影：校准撤回或迟到实档之后，旧的“合格”
    行可能已被刷新替换，也可能只是无人触发刷新而留在历史里。这里对裁定引用
    的每份实测重新走 survey.trust，显式排除失信或与当前运行不符的旧依据，
    期末合格也无法补上中途规则时段的缺证。
    """
    known = view.at('9999')
    verdicts = known.history('acceptance', zone_id)
    chosen = []
    for lo, hi, rule in spans:
        usable = None
        for _, verdict in verdicts:
            if verdict['status'] != '合格' or verdict['rule'] != rule:
                continue
            if not (lo <= verdict['effective'] < hi):
                continue
            historical = view.at(verdict['effective'])
            zone = historical.get('zone', zone_id)
            if zone is None or zone['rule'] != rule:
                continue
            trusted = True
            for cell_id, cell in verdict['cells'].items():
                readings = cell['values']
                if not readings:
                    continue
                samples = zone['cells'][cell_id]['samples']
                for reading in readings:
                    evidence = known.get('road', reading['id'])
                    if evidence is None or survey.trust(view, evidence, samples)[0]:
                        trusted = False
                        break
                if not trusted:
                    break
            if trusted:
                usable = verdict
                break
        if usable is None:
            return None
        chosen.append(usable)
    return chosen


def evaluate_bill(view, bill, zones):
    """返回每个服务区对该笔账单的资格、贡献强度与拒入理由。"""
    result = {}
    instants = _boundaries(view, bill, zones)
    for zone_id in zones:
        reasons, strength = [], 0
        spans = _rule_spans(view, zone_id, instants, bill['start'], bill['end'])
        if spans is None:
            reasons.append('用电时段内缺少适用的服务区规则')
            spans = []
        for when in instants:
            instant = view.at(when)
            lamp = instant.get('lamp', bill['lamp'])
            run = instant.get('run', f"{bill['lamp']}/{bill['config']}")
            zone = instant.get('zone', zone_id)
            if lamp is None or lamp.get('config') != bill['config']:
                reasons.append(f'{when} 灯位未以账单配置实际运行')
                continue
            if run is None or run['level'] != bill['level']:
                reasons.append(f'{when} 实档与账单档位不符或缺少运行回执')
                continue
            if zone is None:
                reasons.append(f'{when} 服务区规则未覆盖该时刻')
                continue
            complete, positive, part = _reception(instant, bill['lamp'], zone)
            strength += part
            if not complete:
                reasons.append(f'{when} 必测点配光格未查齐')
            if not positive:
                reasons.append(f'{when} 对必测点无正贡献')
        if spans:
            verdicts = _qualified_verdicts(view, zone_id, spans)
            if verdicts is None:
                reasons.append('适用规则时段内缺少始终有效的合格验收')
                basis = []
            else:
                basis = [verdict['seq'] for verdict in verdicts]
        else:
            basis = []
        result[zone_id] = {'eligible': not reasons, 'strength': strength, 'reasons': reasons,
                           'verdicts': basis}
    return result


class _MinCostFlow:
    """整数容量的最小费用最大流（Bellman-Ford 最短路增广，确定性遍历）。"""

    def __init__(self):
        self.nodes = []
        self.graph = {}

    def node(self, name):
        if name not in self.graph:
            self.nodes.append(name)
            self.graph[name] = []
        return name

    def edge(self, src, dst, capacity, cost):
        self.node(src)
        self.node(dst)
        forward = {'to': dst, 'cap': capacity, 'cost': cost, 'rev': len(self.graph[dst])}
        backward = {'to': src, 'cap': 0, 'cost': -cost, 'rev': len(self.graph[src])}
        self.graph[src].append(forward)
        self.graph[dst].append(backward)

    def solve(self, source, sink):
        flow = 0
        while True:
            distance = {name: float('inf') for name in self.nodes}
            previous = {}
            distance[source] = 0
            for _ in range(len(self.nodes) - 1):
                changed = False
                for src in self.nodes:
                    if distance[src] == float('inf'):
                        continue
                    for index, edge in enumerate(self.graph[src]):
                        if edge['cap'] > 0 and distance[src] + edge['cost'] < distance[edge['to']]:
                            distance[edge['to']] = distance[src] + edge['cost']
                            previous[edge['to']] = (src, index)
                            changed = True
                if not changed:
                    break
            if sink not in previous:
                return flow
            bottleneck = float('inf')
            name = sink
            while name != source:
                src, index = previous[name]
                bottleneck = min(bottleneck, self.graph[src][index]['cap'])
                name = src
            name = sink
            while name != source:
                src, index = previous[name]
                edge = self.graph[src][index]
                edge['cap'] -= bottleneck
                self.graph[name][edge['rev']]['cap'] += bottleneck
                name = src
            flow += bottleneck

    def used(self, src, dst):
        total = 0
        for edge in self.graph[src]:
            if edge['to'] == dst and edge['cost'] >= 0:
                reverse = self.graph[dst][edge['rev']]
                total += reverse['cap']
        return total


def _allocate(bills, budgets, eligibility):
    """整批入账最大化；并列时按贡献强度排序集中承付。"""
    bill_ids = sorted(bills)
    zone_ids = sorted(budgets)
    network = _MinCostFlow()
    source, sink = '源', '汇'
    network.node(source)
    for bill_id in bill_ids:
        network.edge(source, f'账单/{bill_id}', bills[bill_id]['amount'], 0)
    for bill_id in bill_ids:
        ranked = sorted(((zone_id, eligibility[bill_id][zone_id]) for zone_id in zone_ids
                         if eligibility[bill_id][zone_id]['eligible']),
                        key=lambda item: (-item[1]['strength'], item[0]))
        for rank, (zone_id, _) in enumerate(ranked, start=1):
            network.edge(f'账单/{bill_id}', f'道路/{zone_id}', bills[bill_id]['amount'], rank)
    for zone_id in zone_ids:
        network.edge(f'道路/{zone_id}', sink, budgets[zone_id], 0)
    network.solve(source, sink)
    allocations = {bill_id: {} for bill_id in bill_ids}
    for bill_id in bill_ids:
        for zone_id in zone_ids:
            amount = network.used(f'账单/{bill_id}', f'道路/{zone_id}')
            if amount:
                allocations[bill_id][zone_id] = amount
    return allocations


def _settle(view, batch, rule, kind):
    bills = dict(sorted((key, row) for key, row in view.at('9999').all('bill').items()
                        if row['batch'] == batch))
    bill_ids = sorted(bills)
    require(bills, '批次内没有可结算的电费明细')
    if kind == 'posting':
        require(view.get('settlement', batch) is None, '批次已办理过账，须改用复核')
        require(all(view.when >= row['end'] for row in bills.values()), '过账时刻不得早于账单用电时段终点')
    else:
        previous = view.get('settlement', batch)
        require(previous is not None, '复核前须先办理过账')
        require(view.when >= previous['effective'], '复核时刻早于上次结算')
    budgets = {row['zone']: row['amount'] for row in view.at('9999').all('budget').values()
               if row['batch'] == batch}
    zones = sorted(budgets)
    eligibility = {bill_id: evaluate_bill(view, bill, zones) for bill_id, bill in bills.items()}
    target = _allocate(bills, budgets, eligibility)

    entries = []
    for bill_id in bill_ids:
        for zone_id in zones:
            wanted = target[bill_id].get(zone_id, 0)
            current = view.at('9999').get('allocation', f'{batch}/{bill_id}/{zone_id}')
            held = current['amount'] if current else 0
            delta = wanted - held
            if delta == 0:
                continue
            direction = '过账' if kind == 'posting' else '补记' if delta > 0 else '冲减'
            entries.append({'bill': bill_id, 'zone': zone_id, 'direction': direction,
                            'amount': abs(delta)})
    total_declared = sum(row['amount'] for row in bills.values())
    allocated = sum(sum(row.values()) for row in target.values())
    pending_by_bill = {bill_id: bills[bill_id]['amount'] - sum(target[bill_id].values())
                       for bill_id in bill_ids}

    relation = '过账' if kind == 'posting' else '复核调账'
    for bill_id in bill_ids:
        view.edge(f'账单/{bill_id}', f'结算/{batch}', relation)
        for zone_id in target[bill_id]:
            for seq in eligibility[bill_id][zone_id]['verdicts']:
                view.edge(f'验收/{zone_id}/{seq}', f'结算/{batch}', '合格依据')
        for _, run in view.at('9999').history('run', f"{bills[bill_id]['lamp']}/{bills[bill_id]['config']}"):
            if run['effective'] < bills[bill_id]['end']:
                view.edge(f'运行/{run["seq"]}', f'结算/{batch}', '实档依据')
    for order, entry in enumerate(entries):
        view.put('entry', f'{batch}/{view.seq}/{order}/{entry["bill"]}/{entry["zone"]}',
                 {'batch': batch, **entry})
    for bill_id in bill_ids:
        for zone_id in zones:
            amount = target[bill_id].get(zone_id, 0)
            if amount or view.at('9999').get('allocation', f'{batch}/{bill_id}/{zone_id}'):
                view.put('allocation', f'{batch}/{bill_id}/{zone_id}',
                         {'batch': batch, 'bill': bill_id, 'zone': zone_id, 'amount': amount})
        view.put('pending', f'{batch}/{bill_id}',
                 {'batch': batch, 'bill': bill_id, 'amount': pending_by_bill[bill_id]})
    summary = {'status': '已过账' if kind == 'posting' else '已复核', 'rule': rule, 'policy': POLICY,
               'total_declared': total_declared, 'allocated': allocated,
               'pending': total_declared - allocated, 'allocations': target,
               'pending_by_bill': pending_by_bill, 'eligibility': eligibility,
               'entries': entries}
    view.put('settlement', batch, summary)
    return {'status': summary['status'], 'batch': batch, 'policy': POLICY,
            'allocated': allocated, 'pending': summary['pending'],
            'allocations': target, 'pending_by_bill': pending_by_bill,
            'eligibility': eligibility, 'entries': entries}


def apply(view, kind, key, rule, data, version):
    require('/' not in key, '对象标识不能含斜杠')
    if kind == 'budget':
        require(version == 1, '批次预算须使用新标识')
        batch, zone_id = text(data['batch']), text(data['zone'])
        amount = integer(data['amount'], 0)
        record_key = f'{batch}/{zone_id}'
        require(view.at('9999').get('budget', record_key) is None, '同批次同服务区预算已登记')
        view.put('budget', record_key, {'batch': batch, 'zone': zone_id, 'amount': amount, 'rule': rule})
        return {'status': '预算已登记', 'batch': batch, 'zone': zone_id, 'amount': amount}
    if kind == 'bill':
        require(version == 1, '电费明细须使用新标识')
        require(view.at('9999').get('bill', key) is None, '电费明细编号重复')
        start, end = interval(data)
        bill = {'batch': text(data['batch']), 'amount': integer(data['amount'], 1),
                'lamp': text(data['lamp']), 'config': text(data['config']),
                'level': integer(data['level'], 0, 1000), 'start': start, 'end': end}
        view.put('bill', key, bill)
        view.edge(f'账单/{key}', f"批次/{bill['batch']}", '电费明细')
        return {'status': '电费明细已登记', 'bill': key, **bill}
    if kind == 'posting':
        return _settle(view, key, rule, 'posting')
    if kind == 'review':
        return _settle(view, key, rule, 'review')
    raise ValueError('未知结算事件类型')
