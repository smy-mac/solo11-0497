from itertools import product

from . import lighting
from .model import active, integer, interval, point, require, text

EVENTS = {'zone', 'calibration', 'withdraw', 'measure'}

# 服务区开关：登记为真后，道路裁定采用“共同修正量区间 + 全修正下保证合格”的取点核算。
# 缺省为假，旧格式验收逐点取最新可信读数的行为保持不变。
CORRECTION_ACCEPTANCE = 'correction_acceptance'


def measurement(view, data, samples):
    readings = {}
    for sample in data['readings']:
        xy = tuple(point(sample['xy']))
        require(xy not in readings, '实测坐标重复')
        readings[xy] = integer(sample['value'], 0)
    require(readings, '至少提供一个实测值')
    calibration = text(data['calibration'])
    view.need('calibration', calibration)
    combination = data['combination']
    require(isinstance(combination, list), '现场组合必须为列表')
    names = set()
    for entry in combination:
        require(isinstance(entry, list) and len(entry) == 3, '现场组合项须包含灯位、配置、档位')
        name, config, level = entry
        require(text(name) not in names, '现场灯位重复')
        text(config)
        integer(level, 0, 1000)
        names.add(name)
    forecast = lighting.predict(view, samples)
    return {'calibration': calibration, 'combination': sorted(combination),
            'observed_receipts': forecast['receipts'], 'observed_combination': forecast['combination'],
            'readings': [{'xy': list(xy), 'value': value} for xy, value in sorted(readings.items())]}


def trust(view, evidence, samples):
    when = evidence['effective']
    historical = view.at(when)
    cal = historical.get('calibration', evidence['calibration'])
    reasons = []
    if cal is None or not active(cal, when):
        reasons.append('校准未覆盖测量时刻')
    for _, withdrawal in view.at('9999').history('withdrawal'):
        if withdrawal['calibration'] == evidence['calibration'] and active(withdrawal, when):
            reasons.append('校准在该时刻失信')
            break
    forecast = lighting.predict(historical, samples)
    if not forecast['operating'] or evidence['combination'] != forecast['combination']:
        reasons.append('现场组合与实际运行不符')
    return reasons, forecast['receipts']


def apply(view, kind, key, rule, data, version):
    require('/' not in key, '对象标识不能含斜杠')
    if kind == 'zone':
        require(not any(row['rule'] == rule for _, row in view.at('9999').history('zone', key)), '服务区规则版本不可改写')
        start, end = interval(data)
        require(view.when == start, '服务区规则登记时点须为生效起点')
        correction_acceptance = data.get(CORRECTION_ACCEPTANCE, False)
        require(type(correction_acceptance) is bool, '带误差验收开关必须为布尔值')
        cells, coordinates = {}, set()
        for name, cell in data['cells'].items():
            require('/' not in text(name), '网格标识不能含斜杠')
            xy = point(cell['xy'])
            require(tuple(xy) not in coordinates, '网格坐标重复')
            coordinates.add(tuple(xy))
            require(cell['kind'] in {'交叉口', '人行道', '路段'}, '网格类别无效')
            samples = [point(x) for x in cell['samples']]
            require(samples and len({tuple(x) for x in samples}) == len(samples), '网格取样点为空或重复')
            flags = {flag: cell.get(flag, False) for flag in ('exempt', 'allow_dark', 'forbid_dark')}
            require(all(type(value) is bool for value in flags.values()), '网格标志必须为布尔值')
            require(not flags['exempt'] or (flags['allow_dark'] and not flags['forbid_dark']), '豁免点须在允许暗区内')
            cells[name] = {'kind': cell['kind'], 'xy': xy, 'samples': samples, **flags}
        require(cells and any(not item['exempt'] for item in cells.values()), '须有照度与均匀度必测点')
        bounds = {field: integer(data[field], 0, 1000 if field == 'uniformity' else None)
                  for field in ('minimum', 'uniformity', 'junction_min', 'dark_threshold', 'dark_area')}
        view.put('zone', key, {'rule': rule, 'start': start, 'end': end, 'cells': cells,
                               CORRECTION_ACCEPTANCE: correction_acceptance, **bounds})
        return {'status': '服务区已登记'}
    if kind == 'calibration':
        require(version == 1, '仪表校准版本不可改写')
        start, end = interval(data)
        require(view.when == start, '校准登记时点须为有效起点')
        correction = data.get('correction')
        correction_interval = None
        if correction is not None:
            require(isinstance(correction, list) and len(correction) == 2
                    and all(type(value) is int for value in correction), '修正量区间须为两个整数端点')
            low, high = correction
            require(low <= high, '修正量区间端点须按从小到大排列')
            correction_interval = [low, high]
        payload = {'start': start, 'end': end, 'instrument': text(data['instrument']), 'rule': rule}
        if correction_interval is not None:
            payload['correction'] = correction_interval
        view.put('calibration', key, payload)
        return {'status': '校准已登记'}
    if kind == 'withdraw':
        require(version == 1, '撤回声明须使用新标识')
        start, end = interval(data)
        calibration = text(data['calibration'])
        view.at('9999').need('calibration', calibration)
        view.put('withdrawal', key, {'start': start, 'end': end, 'calibration': calibration, 'reason': text(data['reason'])})
        view.edge(f'校准/{calibration}', f'撤回/{key}', '授信撤回')
        return {'status': '撤回已登记', 'revisit': start}
    zone_id, cell_id = text(data['zone']), text(data['cell'])
    zone = view.need('zone', zone_id)
    require(active(zone, view.when) and zone['rule'] == rule and cell_id in zone['cells'], '实测不适用该服务区规则或网格')
    previous = view.at('9999').get('road', key)
    require(previous is None or (previous['zone'], previous['cell'], previous['effective']) ==
            (zone_id, cell_id, view.when), '实测更正须保留原网格与测量时刻')
    evidence = measurement(view, data, zone['cells'][cell_id]['samples'])
    view.put('road', key, evidence | {'zone': zone_id, 'cell': cell_id, 'rule': rule})
    view.edge(f"校准/{evidence['calibration']}", f'实测/{view.seq}', '授信')
    return {'status': '实测已归档'}


def dark_regions(zone, dark):
    coordinates = {tuple(zone['cells'][name]['xy']): name for name in dark}
    regions = []
    while coordinates:
        seed = min(coordinates)
        todo, members = [seed], [coordinates.pop(seed)]
        while todo:
            x, y = todo.pop()
            for neighbor in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                if neighbor in coordinates:
                    todo.append(neighbor)
                    members.append(coordinates.pop(neighbor))
        permitted = len(members) <= zone['dark_area'] and all(zone['cells'][name]['allow_dark'] and
                    not zone['cells'][name]['forbid_dark'] for name in members)
        regions.append({'cells': sorted(members), 'area': len(members), 'passed': permitted,
                        'coordinates': [zone['cells'][name]['xy'] for name in sorted(members)]})
    return regions


# ---------------------------------------------------------------------------
# 共同修正量区间与带误差验收
# ---------------------------------------------------------------------------

def correction_of(calibration):
    """校准申报的整数修正量闭区间；未申报按零修正 [0,0]。"""
    interval = (calibration or {}).get('correction')
    if not interval:
        return 0, 0
    return int(interval[0]), int(interval[1])


def calibration_intervals(view):
    return {key: correction_of(item) for key, item in view.all('calibration').items()}


def _correction_grid(cals, intervals):
    if not cals:
        yield {}
        return
    ranges = [range(intervals[cal][0], intervals[cal][1] + 1) for cal in cals]
    for combo in product(*ranges):
        yield dict(zip(cals, combo))


def _entry(choice):
    """投影/签收使用的读数条目，形状与旧验收 cells.values 一致。"""
    return {'xy': choice['xy'], 'value': choice['value'], 'id': choice['id'], 'seq': choice['seq'],
            'receipts': choice['receipts'], 'calibration': choice['calibration']}


def collect(view, key):
    """按现行规则、实档与撤回范围筛出可用实测，并按坐标汇总候选读数。

    返回每个网格的候选（含全部可用读数）、逐坐标最新可信读数、缺点、越界点与拒因。
    """
    zone = view.need('zone', key)
    evidence = view.all('road')
    cells, missing, outside, rejected = {}, [], [], []
    any_evidence = False
    for name, cell in zone['cells'].items():
        forecast = lighting.predict(view, cell['samples'])
        since = lighting.combination_since(view, f'道路/{key}/{name}')
        candidates = sorted(((eid, item) for eid, item in evidence.items() if item['zone'] == key
                             and item['cell'] == name and item['rule'] == zone['rule']),
                            key=lambda row: (row[1]['effective'], row[1]['seq']))
        expected = {tuple(xy) for xy in cell['samples']}
        choices = {xy: [] for xy in expected}
        latest = {}
        for eid, item in candidates:
            any_evidence = True
            reasons, receipts = trust(view, item, cell['samples'])
            if item['combination'] != forecast['combination']:
                reasons.append('实测组合与当前网格不符')
            elif since and item['effective'] < since:
                reasons.append('实测早于本轮实际运行')
            if reasons:
                rejected.append({'id': eid, 'seq': item['seq'], 'reasons': reasons})
            for sample in item['readings']:
                xy = tuple(sample['xy'])
                if xy not in expected:
                    outside.append({'cell': name, 'id': eid, 'seq': item['seq'], **sample})
                elif not reasons:
                    choice = {'xy': list(xy), 'value': sample['value'], 'id': eid, 'seq': item['seq'],
                              'receipts': receipts, 'calibration': item['calibration'], 'cell': name}
                    choices[xy].append(choice)
                    latest[xy] = choice
        absent = expected - set(latest)
        missing.extend({'cell': name, 'xy': list(xy)} for xy in sorted(absent))
        cells[name] = {'cell': cell, 'forecast': forecast, 'choices': choices, 'latest': latest,
                       'expected': expected}
    return {'zone': zone, 'cells': cells, 'missing': missing, 'outside': outside,
            'rejected': rejected, 'any_evidence': any_evidence}


def evaluate_basis(zone, picked, intervals):
    """核算一套具体取点在所有允许共同修正量下是否全部合格。

    picked: 每个必测/取样坐标选定的一条读数（dict 含 cell/xy/value/calibration）。
    同一校准的读数共用一个修正量，不同校准独立取区间内整数。真实值 = max(0, 读数+修正)。
    返回 (guaranteed, proof)；proof 含最坏均匀度、最坏最低值、最暗配置暗区与首个反例。
    """
    cals = sorted({choice['calibration'] for choice in picked})
    worst_uni = None
    worst_min = None
    dark_low = None
    checked = 0
    failure = None
    for assignment in _correction_grid(cals, intervals):
        checked += 1
        true_values = [max(0, choice['value'] + assignment.get(choice['calibration'], 0)) for choice in picked]
        required_index = [i for i, choice in enumerate(picked) if not zone['cells'][choice['cell']]['exempt']]
        required = [true_values[i] for i in required_index]
        count = len(required)
        total = sum(required)
        lowest = min(required) if required else 0
        minimum_ok = total > 0 and lowest >= zone['minimum']
        uniformity_margin = count * lowest * 1000 - zone['uniformity'] * total
        uniformity_ok = total > 0 and uniformity_margin >= 0
        dark_names = []
        for name in zone['cells']:
            cell_values = [true_values[i] for i, choice in enumerate(picked) if choice['cell'] == name]
            if any(value < zone['dark_threshold'] for value in cell_values):
                dark_names.append(name)
        regions = dark_regions(zone, dark_names)
        dark_ok = all(region['passed'] for region in regions)
        if worst_uni is None or uniformity_margin < worst_uni[0]:
            worst_uni = (uniformity_margin, dict(assignment), list(true_values), lowest, total, count)
        if worst_min is None or lowest < worst_min[0]:
            worst_min = (lowest, dict(assignment))
        if dark_low is None:
            dark_low = regions
        if failure is None and not (minimum_ok and uniformity_ok and dark_ok):
            reasons = []
            if not minimum_ok:
                reasons.append(f'最低照度在修正量 {assignment} 下为 {lowest:g}，低于门槛 {zone["minimum"]}')
            if not uniformity_ok:
                floor = lowest * count * 1000 // total if total else 0
                reasons.append(f'均匀度在修正量 {assignment} 下为 {floor}‰，低于门槛 {zone["uniformity"]}‰')
            if not dark_ok:
                reasons.append('暗区面积或豁免条件不满足')
            failure = {'assignment': dict(assignment), 'true_values': list(true_values),
                       'minimum': lowest, 'uniformity_margin': uniformity_margin,
                       'dark_regions': regions, 'reasons': reasons}
            break
    low_assignment = {cal: intervals[cal][0] for cal in cals}
    dark_names_low = []
    for name in zone['cells']:
        cell_values = [max(0, choice['value'] + low_assignment.get(choice['calibration'], 0))
                        for choice in picked if choice['cell'] == name]
        if any(value < zone['dark_threshold'] for value in cell_values):
            dark_names_low.append(name)
    dark_worst_regions = dark_regions(zone, dark_names_low)
    proof = {'assignments_checked': checked, 'failure': failure,
             'worst_uniformity': {'margin': worst_uni[0], 'corrections': worst_uni[1],
                                  'true_values': worst_uni[2], 'lowest': worst_uni[3],
                                  'total': worst_uni[4], 'count': worst_uni[5],
                                  'uniformity_permille': worst_uni[3] * worst_uni[5] * 1000 // worst_uni[4]
                                  if worst_uni[4] else None},
             'worst_minimum': {'value': worst_min[0], 'corrections': worst_min[1]},
             'dark_worst_regions': dark_worst_regions}
    return failure is None, proof


def basis_record(zone, picked, intervals, guaranteed, proof):
    points = []
    for choice in picked:
        low, high = intervals[choice['calibration']]
        points.append({'cell': choice['cell'], 'xy': list(choice['xy']), 'reading_id': choice['id'],
                       'seq': choice['seq'], 'calibration': choice['calibration'], 'raw': choice['value'],
                       'correction': [low, high]})
    return {'guaranteed': guaranteed, 'points': points,
            'calibrations': {cal: list(intervals[cal]) for cal in sorted({p['calibration'] for p in points})},
            'proof': proof}


def find_bases(view, key):
    """枚举每个坐标的可选读数组合，找出全部“全修正下合格”的完整取点。"""
    return _find_bases(view, key, view.need('zone', key))


def _find_bases(view, key, zone, restricted=None):
    gathered = collect(view, key)
    intervals = calibration_intervals(view)
    slots = []
    for name in sorted(zone['cells']):
        cell = zone['cells'][name]
        for xy in sorted({tuple(sample) for sample in cell['samples']}):
            choices = gathered['cells'][name]['choices'][xy] if gathered else []
            if restricted is not None:
                allowed = {ref['seq'] for ref in restricted}
                choices = [ch for ch in choices if ch['seq'] in allowed]
            slots.append((name, xy, choices))
    guaranteed, uncovered = [], []
    selections = 0

    def dfs(index, picked):
        nonlocal selections
        if index == len(slots):
            selections += 1
            ok, proof = evaluate_basis(zone, picked, intervals)
            record = basis_record(zone, picked, intervals, ok, proof)
            (guaranteed if ok else uncovered).append((record, list(picked)))
            return
        for choice in slots[index][2]:
            dfs(index + 1, picked + [choice])

    dfs(0, [])
    return {'key': key, 'gathered': gathered, 'slots': slots, 'guaranteed': guaranteed,
            'uncovered': uncovered, 'selections': selections, 'intervals': intervals}


def find_guaranteed_within(view, zone, signed_points):
    """复核时在已签范围内重新找一套完整依据，并重新核算共同修正量。

    仅采纳仍通过现行授信复核（有效期/撤回范围/运行组合）的签入读数。
    返回 (record, picked) 或 None。
    """
    intervals = calibration_intervals(view)
    road_items = {row['seq']: row for _key, row in view.history('road')}
    picked = []
    for ref in signed_points:
        item = road_items.get(ref['seq'])
        if item is None:
            return None
        cell = zone['cells'].get(ref['cell'])
        if cell is None or tuple(ref['xy']) not in {tuple(sample) for sample in cell['samples']}:
            return None
        reasons, _ = trust(view, item, cell['samples'])
        if reasons:
            return None
        picked.append({'cell': ref['cell'], 'xy': list(ref['xy']), 'value': ref['raw'],
                       'id': ref['reading_id'], 'seq': ref['seq'], 'receipts': [],
                       'calibration': ref['calibration']})
    slots = {(name, xy) for name in zone['cells'] for xy in
             {tuple(sample) for sample in zone['cells'][name]['samples']}}
    covered = {(choice['cell'], tuple(choice['xy'])) for choice in picked}
    if covered != slots or len(picked) != len(slots):
        return None
    ok, proof = evaluate_basis(zone, picked, intervals)
    if not ok:
        return None
    return basis_record(zone, picked, intervals, True, proof), picked


def _legacy_payload(view, key, zone, gathered):
    cells, required, dark = {}, [], []
    for name, info in gathered['cells'].items():
        cell, forecast = info['cell'], info['forecast']
        values = {xy: _entry(choice) for xy, choice in info['latest'].items()}
        measured = [sample['value'] for sample in values.values()]
        if not cell['exempt']:
            required.extend(measured)
        if any(value < zone['dark_threshold'] for value in measured):
            dark.append(name)
        cells[name] = {'values': list(values.values()), 'combination': forecast['combination']}
    regions = dark_regions(zone, dark)
    minimum = uniformity = mean = None
    if gathered['missing']:
        previously_signed = any(row['status'] in ('合格', '待重测') for _, row in view.history('acceptance', key))
        status = '待重测' if previously_signed else '缺证' if gathered['any_evidence'] else '待采样'
    else:
        lowest, total, count = min(required), sum(required), len(required)
        mean = {'sum': total, 'count': count}
        minimum = {'value': lowest, 'threshold': zone['minimum'], 'passed': total > 0 and lowest >= zone['minimum']}
        uniformity = {'value': lowest * count * 1000 // total if total else None,
                      'threshold': zone['uniformity'], 'passed': total > 0 and lowest * count * 1000 >= zone['uniformity'] * total}
        status = '合格' if minimum['passed'] and uniformity['passed'] and all(r['passed'] for r in regions) else '不合格'
    return {'status': status, 'cells': cells, 'minimum': minimum, 'mean': mean,
            'uniformity': uniformity, 'dark_regions': regions}


def _robust_payload(view, key, zone, analysis):
    gathered = analysis['gathered']
    base = _legacy_payload(view, key, zone, gathered)
    robust = {'enabled': True, 'status': None, 'basis': None, 'bases': [], 'cannot': None,
              'selections': analysis['selections']}
    if gathered['missing']:
        robust['status'] = 'coverage'
        return base | {'robust': robust}
    guaranteed = analysis['guaranteed']
    if guaranteed:
        record, picked = guaranteed[0]
        cells = {name: {'values': [], 'combination': gathered['cells'][name]['forecast']['combination']}
                 for name in zone['cells']}
        for choice in picked:
            cells[choice['cell']]['values'].append(_entry(choice))
        worst_uni = record['proof']['worst_uniformity']
        worst_min = record['proof']['worst_minimum']
        base.update({
            'status': '合格',
            'cells': cells,
            'minimum': {'value': worst_min['value'], 'threshold': zone['minimum'], 'passed': True,
                         'guaranteed': True, 'corrections': worst_min['corrections']},
            'mean': {'sum': worst_uni['total'], 'count': worst_uni['count']},
            'uniformity': {'value': worst_uni['uniformity_permille'], 'threshold': zone['uniformity'],
                           'passed': True, 'guaranteed': True, 'corrections': worst_uni['corrections'],
                           'worst_margin': worst_uni['margin']},
            'dark_regions': record['proof']['dark_worst_regions'],
        })
        robust.update({'status': 'guaranteed', 'basis': record,
                       'bases': [item[0] for item in guaranteed]})
        return base | {'robust': robust}
    # 完全覆盖但没有任何一套取点能在全部允许修正下合格：名义值达标也不能签收。
    first_record = analysis['uncovered'][0][0] if analysis['uncovered'] else None
    first_picked = analysis['uncovered'][0][1] if analysis['uncovered'] else []
    cells = {name: {'values': [], 'combination': gathered['cells'][name]['forecast']['combination']}
             for name in zone['cells']}
    for choice in first_picked:
        cells[choice['cell']]['values'].append(_entry(choice))
    robust.update({'status': 'uncovered', 'cannot': first_record})
    base.update({'status': '无法保证', 'cells': cells})
    return base | {'robust': robust}


def refresh(view, key):
    zone = view.need('zone', key)
    if not active(zone, view.when):
        return
    old = view.get('acceptance', key)
    robust = bool(zone.get(CORRECTION_ACCEPTANCE))
    analysis = _find_bases(view, key, zone) if robust else None
    gathered = analysis['gathered'] if robust else collect(view, key)
    body = _robust_payload(view, key, zone, analysis) if robust else _legacy_payload(view, key, zone, gathered)
    payload = {'status': body['status'], 'rule': zone['rule'], 'rule_seq': zone['seq'],
               'cells': body['cells'], 'missing': gathered['missing'], 'outside': gathered['outside'],
               'rejected': gathered['rejected'], 'minimum': body['minimum'], 'mean': body['mean'],
               'uniformity': body['uniformity'], 'dark_regions': body['dark_regions']}
    if 'robust' in body:
        payload['robust'] = body['robust']
    if old is not None and all(old.get(k) == v for k, v in payload.items()):
        return
    view.put('acceptance', key, payload)
    for cell in payload['cells'].values():
        for reading in cell['values']:
            view.edge(f"实测/{reading['seq']}", f'验收/{key}', '道路裁定')
            for seq in reading['receipts']:
                view.edge(f'运行/{seq}', f'验收/{key}', '现场组合')
