"""换接作业：在两盏主灯之间逐盏交接路口主照明，允许短时借用补光灯。

换接申请引用一份已批准的目标计划，冻结允许临时调动的灯位档位、受限窗面
预测上限和希望保住验收的服务区。预案在写入时按当前配光表、灯具配置、实档
和受光面规则做逐灯查表与向下取整核对，搜索满足全部路口下限与窗面上限的
完整逐灯路线；发令与回执在每次写入台账时重新裁定，预案本身不改变实档。
"""

from . import lighting
from .model import active, integer, require, text

EVENTS = {'change_apply', 'change_order', 'change_receipt'}
ROUTE_LIMIT = 500
POLICIES = ('少复测', '保急救')


def _junction_targets(view, scope):
    targets = {}
    for zone_id, zone in view.all('zone').items():
        if not active(zone, view.when):
            continue
        for cell_id, cell in zone['cells'].items():
            if cell['kind'] != '交叉口':
                continue
            target = f'道路/{zone_id}/{cell_id}'
            forecast = lighting.predict(view, cell['samples'])
            if any(name in scope for name, _, _ in forecast['combination']):
                targets[target] = {'zone': zone_id, 'cell': cell_id, 'samples': cell['samples'],
                                   'rule': zone['rule'], 'rule_seq': zone['seq'],
                                   'minimum': zone['junction_min']}
    return targets


def _forecast(view, samples, levels):
    return lighting.predict(view, samples, levels)


def _violations(view, app, levels, windows):
    """核对一个候选组合：受影响路口必测点下限与申请所列窗面上限。"""
    problems = []
    for target, ref in app['junctions'].items():
        forecast = _forecast(view, ref['samples'], levels)
        for point in forecast['points']:
            if point['total'] is None:
                problems.append({'target': target, 'reason': '缺少配光格或实际档', 'minimum': ref['minimum'],
                                 'rule': ref['rule'], 'rule_seq': ref['rule_seq'], **point})
            elif point['total'] < ref['minimum']:
                problems.append({'target': target, 'reason': '路口欠照', 'minimum': ref['minimum'],
                                 'total': point['total'], 'rule': ref['rule'], 'rule_seq': ref['rule_seq'], **point})
    for item in windows:
        window = view.need('window', item['window'])
        cap = min(item['cap'], window['limit'])
        forecast = _forecast(view, window['samples'], levels)
        for point in forecast['points']:
            if point['total'] is None:
                problems.append({'target': f"窗面/{item['window']}", 'reason': '缺少配光格或实际档',
                                 'cap': cap, 'limit': window['limit'], **point})
            elif point['total'] > cap:
                problems.append({'target': f"窗面/{item['window']}", 'reason': '窗面越限', 'cap': cap,
                                 'limit': window['limit'], 'total': point['total'], **point})
    return problems


def _gears(app, lamp):
    if lamp in app['borrow_map']:
        return sorted({app['borrow_map'][lamp], app['start_levels'][lamp]})
    return app['lamp_gears'][lamp]


def _step_kind(app, lamp, old, new):
    if lamp in app['borrow_map']:
        if old == app['start_levels'][lamp] and new != old:
            return '借灯'
        if new == app['start_levels'][lamp] and old != new:
            return '还灯'
        return '调灯'
    return '开灯' if new > old else '关灯'


def _step(app, lamp, old, new):
    return {'lamp': lamp, 'from_level': old, 'to_level': new, 'kind': _step_kind(app, lamp, old, new)}


def _search(view, app, start, windows):
    """从起始组合出发枚举完整逐灯路线，每个途经组合都须合规。

    补光灯只能借一次、还一次，且全程至多一盏补光灯处于借用状态；
    完工时所有补光灯必须回到起始档（由 goal 组合保证）。
    """
    blockers = _violations(view, app, start, windows)
    if blockers:
        return [], blockers
    goal = app['goal_levels']
    routes = []
    depth_cap = 2 * len(app['scope_order']) + 2

    def walk(state, path, borrowed, visited):
        if len(routes) >= ROUTE_LIMIT or len(path) > depth_cap:
            return
        if state == goal:
            routes.append(path)
            return
        for lamp in app['scope_order']:
            for gear in _gears(app, lamp):
                if gear == state[lamp]:
                    continue
                if lamp in app['borrow_map']:
                    home = app['start_levels'][lamp]
                    away = state[lamp] != home
                    if gear != home:
                        if away or borrowed:
                            continue  # 每灯至多借一次，且不得同时借用两盏补光灯
                        next_borrowed = {lamp}
                    else:
                        if not away:
                            continue
                        next_borrowed = set()
                else:
                    next_borrowed = borrowed
                nxt = dict(state)
                nxt[lamp] = gear
                key = tuple(sorted(nxt.items()))
                if key in visited or _violations(view, app, nxt, windows):
                    continue
                walk(nxt, path + [_step(app, lamp, state[lamp], gear)], next_borrowed, visited | {key})

    walk(start, [], set(), {tuple(sorted(start.items()))})
    return routes, []


def _route_states(app, start, steps):
    state = dict(start)
    states = [dict(start)]
    for step in steps:
        state[step['lamp']] = step['to_level']
        states.append(dict(state))
    return states


def _zone_combinations(view, app, levels):
    result = {}
    for zone_id in app['qualified_zones']:
        zone = view.need('zone', zone_id)
        cells = {}
        for cell_id, cell in zone['cells'].items():
            cells[cell_id] = [row for row in _forecast(view, cell['samples'], levels)['combination']]
        result[zone_id] = cells
    return result


def _resurvey(view, app, start, steps):
    """整条路线走完再定复测范围：组合在任一状态偏离起始组合的服务区。"""
    baseline = _zone_combinations(view, app, start)
    disturbed = set()
    for levels in _route_states(app, start, steps)[1:]:
        for zone_id, cells in _zone_combinations(view, app, levels).items():
            if cells != baseline[zone_id]:
                disturbed.add(zone_id)
    return sorted(disturbed)


def _score(app, steps, resurvey):
    # preserve 按申请中的优先级排列；保急救策略把保住的前缀数放在首位。
    prefix = next((i for i, zone_id in enumerate(app['preserve']) if zone_id in set(resurvey)),
                  len(app['preserve']))
    borrowed = sorted({step['lamp'] for step in steps if step['kind'] in ('借灯', '还灯')})
    sequence = [step['lamp'] for step in steps]
    if app['policy'] == '保急救':
        return [-prefix, len(resurvey), borrowed, sequence]
    return [len(resurvey), -prefix, borrowed, sequence]


def _indexed(candidates):
    for index, candidate in enumerate(candidates):
        candidate['index'] = index
    return candidates


def _eligible(view, app, start, windows):
    routes, blockers = _search(view, app, start, windows)
    if blockers:
        return [], blockers
    candidates = []
    for steps in routes:
        resurvey = _resurvey(view, app, start, steps)
        # 换接全程至少要有一个保验收服务区连续保有原验收资格（组合从未变化）。
        if not any(zone_id not in resurvey for zone_id in app['preserve']):
            continue
        candidates.append({'steps': steps, 'resurvey': resurvey,
                          'borrowed': sorted({step['lamp'] for step in steps
                                              if step['kind'] in ('借灯', '还灯')}),
                          'score': _score(app, steps, resurvey)})
    candidates.sort(key=lambda item: item['score'])
    return candidates, []


def _current_state(view, app):
    levels, missing = {}, []
    for lamp in app['scope_order']:
        record = view.get('lamp', lamp)
        if record is None:
            missing.append({'lamp': lamp, 'reason': '灯具配置缺失'})
            continue
        run = lighting.actual(view, lamp, record)
        if run is None:
            missing.append({'lamp': lamp, 'reason': '缺少登记实档'})
        else:
            levels[lamp] = run['level']
    return levels, missing


def _basis_current(view, app):
    """规则、配置或目标计划变化切断预案适用范围时，旧预案不得越界发令。"""
    breaks = []
    plan = view.get('plan', app['plan'])
    if plan is None or plan['rule'] != app['frozen']['plan_rule'] or plan['status'] == '拒绝':
        breaks.append({'reason': '目标计划已失效或规则版本变化', 'plan': app['plan']})
    for lamp, frozen in app['frozen']['lamps'].items():
        current = view.get('lamp', lamp)
        if current is None or any(current[k] != frozen[k] for k in ('config', 'generation', 'matrix', 'shield')):
            breaks.append({'reason': '预案窗内灯具配置已变化', 'lamp': lamp})
    for item in app['windows']:
        window = view.get('window', item['window'])
        if window is None or (window['rule'], window['seq']) != tuple(item['frozen']):
            breaks.append({'reason': '受限窗面规则已变化，须显式草拟新申请', 'window': item['window']})
    for ref in app['junctions'].values():
        zone = view.get('zone', ref['zone'])
        if zone is None or (zone['rule'], zone['seq']) != (ref['rule'], ref['rule_seq']):
            breaks.append({'reason': '路口受光面规则已变化，须显式草拟新申请', 'zone': ref['zone']})
    return breaks


def _readjudicate(view, app):
    """从当前实档组合重新搜索合规路线；返回 (候选, 卡点)。"""
    breaks = _basis_current(view, app)
    if breaks:
        return [], breaks
    levels, missing = _current_state(view, app)
    if missing:
        return [], missing
    if levels == app['goal_levels']:
        return [], []
    candidates, blockers = _eligible(view, app, levels, app['windows'])
    if not candidates and not blockers:
        blockers = _dead_end(view, app, levels)
    return _indexed(candidates), blockers


def _dead_end(view, app, levels):
    """说明当前组合卡在哪里：逐盏尝试所有合法动作并记录违规。"""
    moves = []
    for lamp in app['scope_order']:
        for gear in _gears(app, lamp):
            if gear == levels[lamp]:
                continue
            nxt = dict(levels)
            nxt[lamp] = gear
            moves.append({'lamp': lamp, 'to_level': gear,
                          'violations': _violations(view, app, nxt, app['windows'])})
    return [{'reason': '从当前实际组合不存在满足全部约束的完整换接路线', 'moves': moves}]


def _apply_changeover(view, key, rule, data, version):
    require(version == 1, '换接申请须使用新标识')
    plan_id = text(data['plan'])
    plan = view.need('plan', plan_id)
    require(plan['rule'] == rule, '目标计划规则版本不符')
    require(plan['status'] in ('批准', '已下发', '部分生效', '已生效'), '目标计划尚未批准')
    borrow_rows = data.get('borrow', [])
    require(isinstance(borrow_rows, list) and borrow_rows, '申请至少列出一盏可借用补光灯')
    policy = data.get('policy', '少复测')
    require(policy in POLICIES, '换接选案策略无效')
    borrow_map, start_levels, lamp_gears, scope_order = {}, {}, {}, []
    frozen_lamps = {}
    for row in borrow_rows:
        lamp = text(row['lamp'])
        level = integer(row['level'], 0, 1000)
        require(lamp not in borrow_map and lamp not in plan['levels'], '借用灯位重复或与目标计划灯位冲突')
        record = view.need('lamp', lamp)
        require(level in record['levels'], '借用档不在灯具可用档内')
        run = lighting.actual(view, lamp, record)
        require(run is not None, f'借用灯位 {lamp} 缺少登记实档')
        require(level != run['level'], '借用档与起始档相同，无需调动')
        borrow_map[lamp] = level
        start_levels[lamp] = run['level']
        lamp_gears[lamp] = record['levels']
        frozen_lamps[lamp] = {k: record[k] for k in ('config', 'generation', 'matrix', 'shield')}
        scope_order.append(lamp)
    target_levels = {}
    for lamp, level in plan['levels'].items():
        record = view.need('lamp', lamp)
        level = integer(level, 0, 1000)
        require(level in record['levels'], '目标档不在灯具可用档内')
        run = lighting.actual(view, lamp, record)
        require(run is not None, f'目标灯位 {lamp} 缺少登记实档')
        target_levels[lamp] = level
        start_levels[lamp] = run['level']
        lamp_gears[lamp] = record['levels']
        frozen_lamps[lamp] = {k: record[k] for k in ('config', 'generation', 'matrix', 'shield')}
        scope_order.append(lamp)
    window_rows = data.get('windows', [])
    require(isinstance(window_rows, list) and window_rows, '申请须列出受限窗面及预测上限')
    windows = []
    for row in window_rows:
        window_id = text(row['window'])
        cap = integer(row['cap'], 0)
        window = view.need('window', window_id)
        require(cap == window['limit'], '窗面预测上限与当前夜间规则不符，须显式草拟新申请')
        windows.append({'window': window_id, 'cap': cap, 'frozen': [window['rule'], window['seq']]})
    preserve = data.get('preserve', [])
    require(isinstance(preserve, list) and preserve, '申请须列出希望保住验收的服务区')
    preserve = [text(zone_id) for zone_id in preserve]
    require(len(set(preserve)) == len(preserve), '保验收服务区重复')
    qualified_zones = []
    for zone_id in preserve:
        zone = view.need('zone', zone_id)
        require(active(zone, view.when), f'服务区 {zone_id} 当前不在适用区间')
        verdict = view.get('acceptance', zone_id)
        require(verdict is not None and verdict['status'] == '合格' and verdict['rule'] == zone['rule'],
                f'服务区 {zone_id} 作业开始时没有合格实测')
        qualified_zones.append(zone_id)
    app = {'plan': plan_id, 'policy': policy, 'borrow_map': borrow_map, 'start_levels': start_levels,
           'goal_levels': {**{lamp: start_levels[lamp] for lamp in borrow_map}, **target_levels},
           'lamp_gears': lamp_gears, 'scope_order': scope_order, 'windows': windows, 'preserve': preserve,
           'qualified_zones': qualified_zones}
    app['junctions'] = _junction_targets(view, scope_order)
    require(app['junctions'], '申请灯位不影响任何路口必测点')
    start = {lamp: start_levels[lamp] for lamp in scope_order}
    candidates, blockers = _eligible(view, app, start, windows)
    if not candidates and not blockers:
        blockers = _dead_end(view, app, start)
    frozen = {'plan_rule': plan['rule']}
    app['frozen'] = frozen | {'lamps': frozen_lamps}
    view.edge(f'计划/{plan_id}', f'换接/{key}', '引用目标计划')
    for lamp in scope_order:
        view.edge(lamp, f'换接/{key}', '换接灯位')
    for item in windows:
        view.edge(f"窗面/{item['window']}", f'换接/{key}', '受限窗面')
    for zone_id in qualified_zones:
        view.edge(f'验收/{zone_id}', f'换接/{key}', '保验收服务区')
    if not candidates:
        payload = app | {'status': '拒绝', 'blockers': blockers, 'candidates': [], 'selected': None,
                         'start_combination': _combination(view, start), 'pending': None, 'orders': [],
                         'revisions': [], 'last_block': None}
        view.put('changeover', key, payload)
        return {'accepted': False, 'status': '拒绝', 'reason': '无满足全部约束的完整换接路线，第一步不予签发',
                'blockers': blockers}
    selected = candidates[0]
    _indexed(candidates)
    payload = app | {'status': '待发令', 'candidates': candidates, 'selected': selected, 'pending': None,
                     'orders': [], 'revisions': [], 'start_combination': _combination(view, start),
                     'blockers': [], 'last_block': None}
    view.put('changeover', key, payload)
    return {'status': '待发令', 'policy': policy, 'routes': len(candidates),
            'selected': selected, 'candidates': candidates,
            'next': selected['steps'][0], 'resurvey': selected['resurvey']}


def _combination(view, levels):
    rows = []
    for lamp in sorted(levels):
        record = view.need('lamp', lamp)
        rows.append([lamp, record['config'], levels[lamp]])
    return rows


def _apply_order(view, key, data):
    app = view.need('changeover', key)
    require(app['status'] not in ('拒绝', '完工'), '该换接申请已结束')
    require(app.get('pending') is None, '上一条指令尚无有效回执，不得抢发下一条')
    candidates, blockers = _readjudicate(view, app)
    if blockers or not candidates:
        app = app | {'status': '受阻', 'blockers': blockers or _dead_end(view, app, _current_state(view, app)[0])}
        view.put('changeover', key, app)
        return {'accepted': False, 'status': '受阻', 'reason': '当前实档下没有合规换接路线，指令不予签发',
                'blockers': app['blockers']}
    current, _ = _current_state(view, app)
    lamp_id = text(data['lamp'])
    level = integer(data['level'], 0, 1000)
    require(lamp_id in app['scope_order'], '灯位不在换接申请范围内')
    require(level in _gears(app, lamp_id), '档位不在该灯位本次允许调动的档内')
    # 指令在写入台账时复核：必须是从当前实档出发某条完整合规路线的第一步，
    # 不能用补录或偏差发生前查到的许可代替。
    feasible = [candidate for candidate in candidates
                if candidate['steps'][0]['lamp'] == lamp_id and candidate['steps'][0]['to_level'] == level]
    if not feasible:
        attempted = dict(current)
        attempted[lamp_id] = level
        block = {'requested': {'lamp': lamp_id, 'level': level},
                 'violations': _violations(view, app, attempted, app['windows']),
                 'available_next': [candidate['steps'][0] for candidate in candidates]}
        app['last_block'] = block
        view.put('changeover', key, app)
        return {'accepted': False, 'status': app['status'], 'reason': '该指令不是当前实档下任何合规换接路线的第一步，不予签发',
                'block': block}
    selected = feasible[0]
    if selected['steps'] != app['selected']['steps']:
        app['revisions'].append({'seq': view.seq, 'reason': '实际组合偏离原预案，按当前实档重新出案',
                                 'previous': app['selected'], 'selected': selected})
    app['selected'] = selected
    app['candidates'] = [{k: v for k, v in candidate.items()} for candidate in candidates]
    step = selected['steps'][0]
    require(current[step['lamp']] == step['from_level'], '预案起点与登记实档不符')
    order = {'lamp': step['lamp'], 'level': step['to_level'], 'kind': step['kind'],
             'from_level': step['from_level'], 'route_index': selected['index'], 'plan': app['plan']}
    view.put('change_order', f'{key}/{view.seq}', order)
    app['pending'] = order | {'order_seq': view.seq}
    app['orders'].append(app['pending'])
    app['status'] = '待回执'
    app['blockers'] = []
    view.put('changeover', key, app)
    view.edge(f'换接/{key}', f'指令/{view.seq}', step['kind'])
    return {'status': '已发令', 'lamp': step['lamp'], 'level': step['to_level'], 'kind': step['kind'],
            'order_seq': view.seq, 'resurvey': selected['resurvey']}


def _apply_receipt(view, key, rule, data):
    app = view.need('changeover', key)
    pending = app.get('pending')
    require(pending is not None, '没有待回执的换接指令')
    lamp_id = text(data['lamp'])
    require(lamp_id == pending['lamp'], '回执灯位与待回执指令不符')
    lamp = view.need('lamp', lamp_id)
    require(text(data['config']) == lamp['config'] and integer(data['generation'], 1) == lamp['generation'],
            '回执时刻与灯具配置或世代不符')
    level = integer(data['level'], 0, 1000)
    require(level in lamp['levels'], '实测档不在灯具可用档内')
    lighting._run(view, lamp_id, lamp['config'], lamp['generation'], level, key)
    deviation = level != pending['level']
    app['pending'] = None
    app['orders'][-1] = pending | {'receipt_seq': view.seq, 'actual_level': level,
                                   'deviation': deviation}
    current, missing = _current_state(view, app)
    if missing:
        app['status'] = '受阻'
        app['blockers'] = missing
        view.put('changeover', key, app)
        return {'accepted': False, 'status': '受阻', 'lamp': lamp_id, 'actual_level': level,
                'deviation': deviation, 'reason': '回执后仍缺少实档，无法继续裁定', 'blockers': missing}
    if current == app['goal_levels']:
        app['status'] = '完工'
        app['blockers'] = []
        view.put('changeover', key, app)
        return {'status': '完工', 'lamp': lamp_id, 'actual_level': level, 'deviation': deviation,
                'resurvey': app['selected']['resurvey'], 'next': None}
    candidates, blockers = _readjudicate(view, app)
    if blockers or not candidates:
        app['status'] = '受阻'
        app['blockers'] = blockers or _dead_end(view, app, current)
        view.put('changeover', key, app)
        return {'accepted': False, 'status': '受阻', 'lamp': lamp_id, 'actual_level': level,
                'deviation': deviation, 'reason': '按回执实档重新裁定后无合规路线', 'blockers': app['blockers']}
    selected = candidates[0]
    if selected['steps'] != app['selected']['steps']:
        app['revisions'].append({'seq': view.seq, 'reason': '回执档位与指令不同，按实际组合重新出案',
                                 'previous': app['selected'], 'selected': selected})
    app['selected'] = selected
    app['candidates'] = candidates
    app['status'] = '待发令'
    app['blockers'] = []
    view.put('changeover', key, app)
    return {'status': '待发令', 'lamp': lamp_id, 'actual_level': level, 'deviation': deviation,
            'next': selected['steps'][0], 'resurvey': selected['resurvey']}


def apply(view, kind, key, rule, data, version):
    require('/' not in key, '对象标识不能含斜杠')
    if kind == 'change_apply':
        return _apply_changeover(view, key, rule, data, version)
    if kind == 'change_order':
        return _apply_order(view, key, data)
    return _apply_receipt(view, key, rule, data)


def reconcile_pending(view, lamp_id):
    """非本作业实档入口（run/execute/补录）改变档位后，对接到待回执指令。

    真实档位与指令一致则记为外部确认，不一致则记为被实档覆盖；两种情况都
    清空待发状态，下一条指令必须从当前实档重新裁定，不能沿用补录前的许可。
    """
    for key, app in list(view.all('changeover').items()):
        pending = app.get('pending')
        if not pending or pending['lamp'] != lamp_id or 'backfill_seq' in pending:
            continue  # 已对账过的指令不重复处理（刷新在多个历史时点重放）
        record = view.get('lamp', lamp_id)
        run = lighting.actual(view, lamp_id, record) if record else None
        actual = run['level'] if run else None
        outcome = '外部确认' if actual == pending['level'] else '实档覆盖'
        app['orders'][-1] = pending | {'actual_level': actual, 'backfill_seq': view.seq,
                                       'backfill_outcome': outcome}
        app['pending'] = None
        app['status'] = '待发令'
        view.put('changeover', key, app)
