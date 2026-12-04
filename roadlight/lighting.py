from .model import active, integer, interval, iso, point, require, text

EVENTS = {'matrix', 'lamp', 'run', 'plan', 'approve', 'dispatch', 'execute'}
ROTATIONS = {
    '北': lambda x, y: (x, y), '东': lambda x, y: (-y, x),
    '南': lambda x, y: (-x, -y), '西': lambda x, y: (y, -x),
}


def surfaces(view):
    for key, zone in view.all('zone').items():
        if active(zone, view.when):
            for name, cell in zone['cells'].items():
                yield f'道路/{key}/{name}', cell['samples']
    for key, window in view.all('window').items():
        yield f'窗面/{key}', window['samples']


def actual(view, name, lamp):
    return view.get('run', f"{name}/{lamp['config']}")


def predict(view, samples, overrides=None):
    rows, relevant, combination, receipts = [], {}, [], []
    known = True
    overrides = overrides or {}
    for xy in samples:
        cells, total = [], 0
        for name, lamp in sorted(view.all('lamp').items()):
            matrix = view.need('matrix', lamp['matrix'])
            dx, dy = xy[0] - lamp['xy'][0], xy[1] - lamp['xy'][1]
            dx, dy = ROTATIONS[lamp['transform']](dx, dy)
            key = f"{lamp['height']},{dx},{dy},{lamp['direction']},{lamp['shield']}"
            full = matrix['cells'].get(key)
            run = actual(view, name, lamp)
            level = overrides.get(name, run['level'] if run else None)
            contribution = 0 if full == 0 else None if full is None or level is None else full * level // 1000
            known &= contribution is not None
            total += contribution or 0
            if full != 0:
                relevant[name] = (lamp, level, run)
            cells.append({'lamp': name, 'generation': lamp['generation'], 'configuration': lamp['config'],
                          'matrix': lamp['matrix'], 'matrix_seq': matrix['seq'], 'cell': key,
                          'full': full, 'level': level, 'contribution': contribution})
        rows.append({'xy': xy, 'total': total if all(c['contribution'] is not None for c in cells) else None,
                     'cells': cells})
    for name, (lamp, level, run) in sorted(relevant.items()):
        combination.append([name, lamp['config'], level])
        if run:
            receipts.append(run['seq'])
    return {'known': known, 'operating': all(row[2] is not None for row in combination),
            'points': rows, 'combination': combination, 'receipts': receipts}


def refresh(view, kind, key, result):
    if kind not in {'matrix', 'lamp', 'run', 'execute', 'zone', 'window', 'change_receipt'}:
        return set()
    lamp = result.get('lamp')
    old_targets = view.affected(lamp) if lamp else set()
    touched = set()
    current = dict(surfaces(view))
    for target, samples in current.items():
        forecast = predict(view, samples)
        old = view.get('prediction', target)
        if old is None or any(old.get(k) != v for k, v in forecast.items()):
            view.put('prediction', target, forecast)
            for name, _, _ in forecast['combination']:
                view.edge(name, target, '配光')
            touched.add(target)
    for target in view.all('prediction').keys() - current.keys():
        if not view.need('prediction', target).get('inactive'):
            view.put('prediction', target, {'inactive': True})
    return touched | old_targets


def combination_since(view, target):
    current, since = None, None
    boundaries = {row['effective']: row for _, row in view.history('prediction', target)}
    for forecast in boundaries.values():
        combination = forecast.get('combination')
        if combination != current:
            current, since = combination, forecast['effective']
    return since


def _run(view, lamp_id, configuration, generation, level, plan=None):
    lamp = view.need('lamp', lamp_id)
    require(lamp['config'] == configuration and lamp['generation'] == generation,
            '回执时刻与灯具配置或世代不符')
    require(level in lamp['levels'], '实测档不在灯具可用档内')
    view.put('run', f'{lamp_id}/{configuration}',
             {'lamp': lamp_id, 'config': configuration, 'generation': generation, 'level': level, 'plan': plan})
    view.edge(f'配置/{configuration}', f'运行/{view.seq}', '实际运行')


def _assess(view, levels):
    forecasts, rules, failures = {}, {}, []
    for target, samples in surfaces(view):
        forecast = predict(view, samples, levels)
        if not any(row[0] in levels for row in forecast['combination']):
            continue
        forecasts[target] = forecast
        surface, object_id, *cell_ids = target.split('/')
        domain = 'zone' if surface == '道路' else 'window'
        row = view.need(domain, object_id)
        reference = {'domain': domain, 'object_id': object_id, 'rule': row['rule'], 'seq': row['seq'],
                     'effective': row['effective'], 'start': row['start'], 'end': row['end']}
        if domain == 'window':
            rules[target] = reference | {'limit': row['limit']}
            continue
        cell = row['cells'][cell_ids[0]]
        rules[target] = reference | {'kind': cell['kind'], 'junction_min': row['junction_min']}
        if cell['kind'] == '交叉口':
            for sample in forecast['points']:
                if sample['total'] is None or sample['total'] < row['junction_min']:
                    failures.append({'target': target, 'rule': row['rule'], 'rule_seq': row['seq'],
                                     'minimum': row['junction_min'],
                                     'reason': '缺少配光格或实际档' if sample['total'] is None else '路口欠照',
                                     **sample})
    return forecasts, rules, failures


def _boundaries(view, start, end):
    boundaries = {start}
    for domain in ('lamp', 'run', 'zone', 'window'):
        for _, row in view.at(end).history(domain):
            for when in (row['effective'], row.get('start'), row.get('end')):
                if when and start < when < end:
                    boundaries.add(when)
    return boundaries


def _draft_basis(view, start, end, levels):
    forecasts, rules, problems = _assess(view.at(start), levels)
    timeline = {start: rules}
    precheck = {start: problems}
    for when in sorted(_boundaries(view, start, end) - {start}):
        _, current_rules, current_problems = _assess(view.at(when), levels)
        if current_rules != rules:
            timeline[when] = current_rules
            rules = current_rules
        if current_problems != problems:
            precheck[when] = current_problems
            problems = current_problems
    return forecasts, timeline, precheck


def _validate_plan_window(view, plan):
    frozen_rules = plan.get('surface_rules')
    if not frozen_rules:
        return {}, [{'reason': '计划缺少冻结的受光面规则，请显式草拟新计划'}]
    boundaries = _boundaries(view, plan['start'], plan['end']) | frozen_rules.keys()
    assessments, failures = {}, []
    expected_rules = {}
    frozen_configs = {target: [row[:2] for row in forecast['combination']]
                      for target, forecast in plan['forecasts'].items()}
    for when in sorted(boundaries):
        expected_rules = frozen_rules.get(when, expected_rules)
        instant = view.at(when)
        forecasts, rules, problems = _assess(instant, plan['levels'])
        assessments[when] = forecasts
        changed_rules = {target for target in rules.keys() | expected_rules.keys()
                         if rules.get(target) != expected_rules.get(target)}
        for target in sorted(changed_rules):
            failures.append({'at': when, 'target': target, 'reason': '冻结受光面规则已过时，请显式草拟新计划',
                             'frozen': expected_rules.get(target), 'current': rules.get(target)})
        failures.extend({'at': when, **problem} for problem in problems if problem['target'] not in changed_rules)
        for name, frozen in plan['lamps'].items():
            lamp = instant.get('lamp', name)
            if lamp is None or any(lamp[k] != v for k, v in frozen.items()):
                failures.append({'at': when, 'lamp': name, 'reason': '计划窗内灯具配置已变化'})
        current = {target: [row[:2] for row in forecast['combination']] for target, forecast in forecasts.items()}
        if current != frozen_configs:
            failures.append({'at': when, 'reason': '受影响范围或配光配置已变化'})
    return assessments, failures


def apply(view, kind, key, rule, data, version):
    require('/' not in key, '对象标识不能含斜杠')
    if kind == 'matrix':
        require(version == 1, '矩阵版本不可改写')
        cells = data['cells']
        require(isinstance(cells, dict), '矩阵必须为对象')
        for cell, value in cells.items():
            height, dx, dy, direction, shield = cell.split(',')
            integer(int(height), 1)
            int(dx)
            int(dy)
            require(direction in ROTATIONS, '配光格方向无效')
            text(shield)
            integer(value, 0)
        view.put('matrix', key, {'cells': cells, 'rule': rule})
        return {'status': '矩阵已登记'}
    if kind == 'lamp':
        old = view.get('lamp', key)
        latest = view.at('9999').get('lamp', key)
        require(old == latest, '灯具配置须按业务时刻登记')
        generation = integer(data['generation'], 1)
        require(generation == 1 if old is None else generation in (old['generation'], old['generation'] + 1),
                '灯具世代不连续')
        view.need('matrix', data['matrix'])
        direction = data['direction']
        transform = data.get('transform', direction)
        require(direction in ROTATIONS and transform in ROTATIONS, '朝向或方向变换无效')
        levels = sorted({integer(level, 0, 1000) for level in data['levels']})
        require(levels, '至少需要一个可用档')
        view.put('lamp', key, {'config': f'{key}@{version}', 'generation': generation, 'matrix': data['matrix'],
                               'xy': point(data['xy']), 'height': integer(data['height'], 1), 'direction': direction,
                               'transform': transform, 'shield': text(data['shield']), 'levels': levels, 'rule': rule})
        return {'status': '配置已登记', 'lamp': key, 'configuration': f'{key}@{version}'}
    if kind == 'run':
        _run(view, key, text(data['config']), integer(data['generation'], 1), integer(data['level'], 0, 1000))
        return {'status': '实档已登记', 'lamp': key}
    if kind == 'plan':
        require(version == 1, '计划须使用新标识')
        start, end = interval(data)
        require(view.when <= start, '计划不能追溯草拟')
        levels = data['levels']
        require(isinstance(levels, dict) and levels, '计划至少包含一盏灯')
        start_view = view.at(start)
        lamps = {}
        for name, level in levels.items():
            lamp = start_view.need('lamp', name)
            require(integer(level, 0, 1000) in lamp['levels'], '计划档不在灯具可用档内')
            lamps[name] = {k: lamp[k] for k in ('generation', 'config')}
        forecasts, surface_rules, precheck = _draft_basis(view, start, end, levels)
        for name in lamps:
            view.edge(name, f'计划/{key}', '冻结灯位')
        for target in forecasts:
            view.edge(f'计划/{key}', target, '冻结受光面')
        for rules in surface_rules.values():
            for reference in rules.values():
                view.edge(f"规则/{reference['domain']}/{reference['object_id']}/{reference['seq']}",
                          f'计划/{key}', '冻结受光面规则')
        view.put('plan', key, {'status': '草拟', 'start': start, 'end': end, 'levels': levels, 'lamps': lamps,
                               'rule': rule, 'plan_version': version, 'forecasts': forecasts,
                               'surface_rules': surface_rules, 'draft_precheck': precheck, 'execution': {}})
        return {'status': '草拟'}
    plan = view.need('plan', key)
    require(rule == plan['rule'], '计划规则版本不符')
    if kind in ('approve', 'dispatch'):
        require(view.when >= view.at('9999').need('plan', key)['effective'], '计划操作时刻倒序')
        expected = '草拟' if kind == 'approve' else '批准'
        if plan['status'] != expected or view.when >= plan['end']:
            return {'accepted': False, 'status': plan['status'], 'reason': '计划状态或时间不允许该操作'}
        assessments, failures = _validate_plan_window(view, plan)
        if failures:
            view.put('plan', key, plan | {'status': '拒绝', 'failures': failures, 'assessments': assessments})
            return {'accepted': False, 'status': '拒绝', 'reason': '路口下限、冻结配置或受光面规则校验失败', 'failures': failures}
        status = '批准' if kind == 'approve' else '已下发'
        for target in plan['forecasts']:
            view.edge(f'计划/{key}', target, '审批依据' if kind == 'approve' else '下发依据')
        view.put('plan', key, plan | {'status': status, 'assessments': assessments,
                                     'dispatch_seq': view.seq if kind == 'dispatch' else None})
        return {'status': status}
    lamp_id = text(data['lamp'])
    require(lamp_id in plan['lamps'], '灯位不在计划内')
    require(active(plan, view.when) and plan.get('dispatch_seq'), '计划未下发或不在执行窗内')
    require(integer(data['plan_version'], 1) == plan['plan_version'], '回执计划版本不符')
    require(data['config'] == plan['lamps'][lamp_id]['config'] and
            integer(data['generation'], 1) == plan['lamps'][lamp_id]['generation'], '回执与冻结灯具不符')
    level = integer(data['level'], 0, 1000)
    _run(view, lamp_id, data['config'], data['generation'], level, key)
    view.put('execution', f'{key}/{lamp_id}', {'lamp': lamp_id, 'level': level,
             'planned': plan['levels'][lamp_id], 'config': data['config'], 'generation': data['generation'],
             'status': '成功' if level == plan['levels'][lamp_id] else '卡档'})
    boundaries = {view.when}
    boundaries.update(row['effective'] for item, row in view.at('9999').history('execution') if item.startswith(key + '/')
                      and row['effective'] > view.when)
    receipt_status = None
    for when in sorted(boundaries):
        instant = view.at(when)
        execution = {item.split('/')[1]: row for item, row in instant.all('execution').items()
                     if item.startswith(key + '/')}
        status = '部分生效' if len(execution) < len(plan['lamps']) else '已生效'
        if any(row['status'] == '卡档' for row in execution.values()):
            status = '偏差待处置'
        instant.put('plan', key, plan | {'status': status, 'execution': execution})
        if when == view.when:
            receipt_status = status
    return {'status': receipt_status, 'lamp': lamp_id, 'deviation': level != plan['levels'][lamp_id]}
