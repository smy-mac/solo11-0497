"""离线试调诊断：试调申请的安全预审、取样安排区分能力推导与两次试测裁决。

现场假设（题目明确约定）：申请人列出的可疑灯位中恰有一盏完全失光，
其余灯照常出光；同一轮两次读数共用同一个未知整数偏移。

所有光学计算都复用 ``roadlight.lighting`` 的配光格、配置、离散档位与
逐灯向下取整规则；档位是否有据可查则沿用 ``roadlight.survey`` 的校准、
撤回与现场组合授信语义。试调只产出许可与裁决，实际降档/恢复仍由
``run`` 等原入口登记，试测单独归档，不进入道路验收。
"""

from . import lighting, survey
from .model import InputError, active, integer, interval, iso, point, require, text

EVENTS = {'trial', 'trial_read'}
# 公开事件数组也允许使用中文类型名，提交时归一到规范类型。
EVENT_ALIASES = {'试调': 'trial', '试测': 'trial_read'}

PHASE_ALIASES = {
    'before': 'before', 'after': 'after',
    '降档前': 'before', '降前': 'before', '降档之前': 'before', '前': 'before',
    'before-dim': 'before', 'pre': 'before',
    '降档后': 'after', '降后': 'after', '降档之后': 'after', '后': 'after',
    'after-dim': 'after', 'post': 'after',
}

POLICY = ('优先选择能唯一查清灯位最多的安排；数量并列时优先包含降档前基线'
          '读数（前后对照）的安排，以保住对本次降档灯位的直接定位机会；'
          '仍并列时优先唯一灯位包含被降档灯的安排；再并列按申请顺序。')


# ---------------------------------------------------------------------------
# 光学辅助
# ---------------------------------------------------------------------------

def dark_point(row, dark):
    """把某个取样点预测行中失光灯的贡献强制为 0，重算逐灯取整后的总和。

    失光假设下该灯不出光，即使其配光格或实档未知也按 0 处理；其余灯若
    缺格或缺档，总和仍为 None（未知），由安全预审与裁决分别拦截。
    """
    total, known = 0, True
    for cell in row['cells']:
        contribution = 0 if cell['lamp'] in dark else cell['contribution']
        if contribution is None:
            known = False
            continue
        total += contribution
    return row['xy'], total if known else None


def dark_totals(forecast, dark):
    return [dark_point(row, set(dark)) for row in forecast['points']]


def _slot_prediction(view, xy, phase, dim_name, dim_level, dark, at=None):
    overrides = {} if phase == 'before' else {dim_name: dim_level}
    forecast = lighting.predict(view if at is None else view.at(at), [tuple(xy)], overrides)
    return dict(dark_totals(forecast, {dark}))[tuple(xy)]


# ---------------------------------------------------------------------------
# 申请规范化与排试推导
# ---------------------------------------------------------------------------

def _normalize_slot(raw, index):
    require(isinstance(raw, dict), '取样槽位须为对象')
    xy_raw = raw.get('xy', raw.get('point'))
    require(isinstance(xy_raw, list) and len(xy_raw) == 2, '取样槽位坐标须为两个整数')
    xy = [integer(xy_raw[0]), integer(xy_raw[1])]
    phase = PHASE_ALIASES.get(str(raw.get('phase', raw.get('stage', ''))).strip())
    require(phase in ('before', 'after'), '取样阶段须为降档前(before)或降档后(after)')
    slot_id = raw.get('id') or raw.get('slot_id') or f'槽{index + 1}'
    text(slot_id)
    return {'index': index + 1, 'id': str(slot_id), 'phase': phase, 'xy': xy}


def _normalize_arrangements(data):
    raw = data.get('arrangements')
    if raw is None:
        raw = data.get('arrangement', data.get('sampling', data.get('schedule')))
    if raw is None:
        return []
    if isinstance(raw, dict) and 'slots' not in raw and ('xy' in raw or 'phase' in raw):
        raw = [raw]
    require(isinstance(raw, list) and raw, '至少给出一套两次取样安排')
    arrangements = []
    for order, item in enumerate(raw):
        if isinstance(item, list):
            slots_raw, arr_id = item, f'安排{order + 1}'
        else:
            require(isinstance(item, dict), '取样安排须为对象')
            arr_id = str(item.get('id') or item.get('name') or f'安排{order + 1}')
            slots_raw = item.get('slots', item.get('readings', item.get('schedule')))
        require(isinstance(slots_raw, list) and len(slots_raw) == 2,
                f'安排 {arr_id} 须恰好包含两次取样')
        slots = [_normalize_slot(slot, i) for i, slot in enumerate(slots_raw)]
        arrangements.append({'id': arr_id, 'order': order, 'slots': slots})
    return arrangements


def _normalize_application(view, data):
    require(isinstance(data, dict), '试调申请数据须为对象')
    zone_id = text(data.get('zone', data.get('zone_id')))
    cell_id = text(data.get('cell', data.get('cell_id')))
    zone = view.need('zone', zone_id)
    cell = zone['cells'].get(cell_id)
    require(cell is not None, f'服务区 {zone_id} 缺少网格 {cell_id}')
    require(cell['kind'] == '交叉口', '离线试调仅面向交叉口路口采样点')
    samples = [tuple(point(xy)) for xy in cell['samples']]
    require(samples, '交叉口网格缺少采样点')

    window = data.get('window') if isinstance(data.get('window'), dict) else {}
    window_data = dict(data)
    window_data.setdefault('start', window.get('start'))
    window_data.setdefault('end', window.get('end'))
    start, end = interval(window_data)
    require(view.when <= start, '试调申请不能在窗口开始后才受理')

    suspicious_raw = data.get('suspicious', data.get('suspects'))
    require(isinstance(suspicious_raw, list) and suspicious_raw, '须给出至少一个可疑灯位')
    suspicious, seen = [], set()
    for name in suspicious_raw:
        name = text(name)
        require(name not in seen, '可疑灯位重复')
        seen.add(name)
        view.need('lamp', name)
        suspicious.append(name)

    dim_raw = data.get('dim', data.get('reduction', data.get('action')))
    if not isinstance(dim_raw, dict):
        dim_raw = {'lamp': data.get('dim_lamp', data.get('lamp')),
                   'level': data.get('dim_level', data.get('level'))}
    dim_name = text(dim_raw.get('lamp', dim_raw.get('lamp_id')))
    dim_level = integer(dim_raw.get('level', dim_raw.get('target')), 0, 1000)
    dim_lamp = view.need('lamp', dim_name)
    require(dim_level in dim_lamp['levels'], '降档目标档不在灯具可用档内')
    start_view = view.at(start)
    current = lighting.actual(start_view, dim_name, dim_lamp)
    if current is None:
        return {'structure_error': '降档灯位在窗口起点缺少有回执支持的实际档'}
    if dim_level >= current['level']:
        return {'structure_error': f'降档方案须低于当前实档（当前 {current["level"]}，目标 {dim_level}）'}

    arrangements = _normalize_arrangements(data)
    return {'zone_id': zone_id, 'cell_id': cell_id, 'zone': zone, 'cell': cell,
            'samples': samples, 'start': start, 'end': end,
            'suspicious': suspicious, 'dim_name': dim_name, 'dim_level': dim_level,
            'dim_current': current['level'], 'arrangements': arrangements}


def _active_zone(view, zone_id, when):
    rows = view.at(when).history('zone', zone_id)
    active_rows = [row for _, row in rows if active(row, when)]
    if active_rows:
        return active_rows[-1]
    return rows[-1][1] if rows else None


def safety_checks(view, norm):
    """逐一假定每盏可疑灯失光，在窗口内所有规则/运行边界时刻核对全部
    路口采样点的原档与降档两个阶段。返回失败清单与核对时刻清单。"""
    start, end = norm['start'], norm['end']
    boundaries = sorted(lighting._boundaries(view, start, end))
    failures, instants = [], []
    for when in boundaries:
        instant = view.at(when)
        zone_rule = _active_zone(view, norm['zone_id'], when)
        if zone_rule is None:
            failures.append({'at': when, 'target': f"道路/{norm['zone_id']}/{norm['cell_id']}",
                             'reason': '缺少适用的路口规则'})
            continue
        minimum = zone_rule['junction_min']
        instants.append({'at': when, 'rule': zone_rule['rule'], 'rule_seq': zone_rule['seq'],
                         'junction_min': minimum})
        for hypothesis in norm['suspicious']:
            for stage, overrides in (('原档', {}),
                                     ('降档', {norm['dim_name']: norm['dim_level']})):
                forecast = lighting.predict(instant, norm['samples'], overrides)
                for xy, total in dark_totals(forecast, {hypothesis}):
                    if total is None:
                        failures.append({
                            'at': when, 'target': f"道路/{norm['zone_id']}/{norm['cell_id']}",
                            'rule': zone_rule['rule'], 'rule_seq': zone_rule['seq'],
                            'hypothesis': hypothesis, 'stage': stage, 'xy': list(xy),
                            'total': None, 'minimum': minimum,
                            'reason': '缺少配光格或实档'})
                    elif total < minimum:
                        failures.append({
                            'at': when, 'target': f"道路/{norm['zone_id']}/{norm['cell_id']}",
                            'rule': zone_rule['rule'], 'rule_seq': zone_rule['seq'],
                            'hypothesis': hypothesis, 'stage': stage, 'xy': list(xy),
                            'total': total, 'minimum': minimum,
                            'reason': '路口欠照'})
    return failures, instants


def analyze_arrangement(view, norm, arrangement):
    """推导一套两次取样安排在各失光假设下的预测向量与混淆关系。

    同一轮两次读数共用一个未知整数偏移，因此两个假设能否产生同一份读数，
    只取决于两槽预测之差是否相等：``r1-r0 == p_h1-p_h0``。差签名相同的
    灯位互相混淆；签名独占的灯位对任何偏移都能被唯一查清。
    """
    sample_set = {tuple(xy) for xy in norm['samples']}
    result = {'id': arrangement['id'], 'order': arrangement['order'],
              'slots': arrangement['slots'], 'feasible': True, 'reasons': [],
              'hypotheses': [], 'identifiable': [], 'confusion': []}
    for slot in arrangement['slots']:
        if tuple(slot['xy']) not in sample_set:
            result['feasible'] = False
            result['reasons'].append(f"槽位 {slot['id']} 坐标 {slot['xy']} 不是该交叉口规则覆盖的采样点")
    if len(arrangement['slots']) != 2:
        result['feasible'] = False
        result['reasons'].append('安排必须包含两次取样')
    if not result['feasible']:
        return result

    base = view.at(norm['start'])
    vectors, signatures = {}, {}
    evaluable = True
    for hypothesis in norm['suspicious']:
        pair = []
        for slot in arrangement['slots']:
            value = _slot_prediction(base, slot['xy'], slot['phase'],
                                     norm['dim_name'], norm['dim_level'], hypothesis)
            if value is None:
                evaluable = False
            pair.append(value)
        vectors[hypothesis] = pair
        signatures[hypothesis] = None if any(v is None for v in pair) else pair[0] - pair[1]
    if not evaluable:
        result['evaluable'] = False
        result['reasons'].append('存在缺少配光格或实档的假设，无法推导区分能力')
        return result
    result['evaluable'] = True
    groups = {}
    for hypothesis, signature in signatures.items():
        groups.setdefault(signature, []).append(hypothesis)
    for hypothesis in norm['suspicious']:
        confused = sorted(groups[signatures[hypothesis]], key=norm['suspicious'].index)
        result['hypotheses'].append({
            'lamp': hypothesis,
            'predicted': vectors[hypothesis],
            'difference': signatures[hypothesis],
            'confused_with': [name for name in confused if name != hypothesis],
            'uniquely_identifiable': len(confused) == 1})
    result['identifiable'] = [h for h in norm['suspicious'] if len(groups[signatures[h]]) == 1]
    result['confusion'] = [{'signature': signature, 'lamps': sorted(members, key=norm['suspicious'].index)}
                          for signature, members in sorted(groups.items(), key=lambda kv: min(
                              norm['suspicious'].index(n) for n in kv[1]))
                          if len(members) > 1]
    return result


def select_arrangement(analyses, norm):
    feasible = [a for a in analyses if a.get('feasible') and a.get('evaluable')]
    if not feasible:
        return None
    ranked = sorted(feasible, key=lambda a: (
        -len(a['identifiable']),
        0 if any(s['phase'] == 'before' for s in a['slots']) else 1,
        0 if norm['dim_name'] in a['identifiable'] else 1,
        a['order']))
    selected = ranked[0]
    opportunities = []
    for a in analyses:
        if a.get('identifiable'):
            opportunities.append(f"{a['id']} 可查清 {('、'.join(a['identifiable']))}")
    if len(feasible) > 1 and opportunities:
        reason = ('候选安排的定位机会分别为：' + '；'.join(opportunities) + '。按选用规则优先保住 '
                  + ('、'.join(selected['identifiable']) if selected['identifiable']
                     else '对照取样') + ' 这一机会，选定安排「' + selected['id'] + '」。')
    else:
        reason = f"按选用规则选定安排「{selected['id']}」。"
    if selected['confusion']:
        pairs = ['、'.join(group['lamps']) for group in selected['confusion']]
        reason += f"选中安排仍会混淆灯位：{'；'.join(pairs)}（同组读数差签名相同，需派查组内灯位）。"
    return {'id': selected['id'], 'selection_policy': POLICY, 'selection_reason': reason}


def plan_application(view, data):
    """离线诊断一次试调申请。返回可直接落账/回给值班员的裁决 dict。

    结构非法（缺对象、字段类型错）抛 InputError 并由提交层回滚；
    方案不安全或无法推导时返回 accepted=False 的业务拒绝裁决。
    """
    norm = _normalize_application(view, data)
    if 'structure_error' in norm:
        return {'accepted': False, 'status': '拒绝', 'reason': norm['structure_error'],
                'safety_failures': [], 'arrangements': []}
    failures, instants = safety_checks(view, norm)
    analyses = [analyze_arrangement(view, norm, arr) for arr in norm['arrangements']]
    selection = select_arrangement(analyses, norm)
    public_arrangements = [{k: a[k] for k in ('id', 'order', 'slots', 'feasible', 'reasons',
                                              'evaluable', 'hypotheses', 'identifiable', 'confusion')}
                           for a in analyses]
    base = {
        'zone': norm['zone_id'], 'cell': norm['cell_id'],
        'zone_rule': norm['zone']['rule'], 'zone_rule_seq': norm['zone']['seq'],
        'junction_min': norm['zone']['junction_min'],
        'start': norm['start'], 'end': norm['end'],
        'suspicious': norm['suspicious'],
        'dim': {'lamp': norm['dim_name'], 'level': norm['dim_level'], 'current': norm['dim_current']},
        'check_instants': instants,
        'arrangements': public_arrangements,
        'selection_policy': POLICY,
    }
    if failures:
        return {'accepted': False, 'status': '拒绝',
                'reason': '任一可疑灯失光假设下，试调窗口内存在必查路口点低于路口下限或配光/实档未知，方案不能发给现场',
                'safety_failures': failures, **base}
    if selection is None:
        return {'accepted': False, 'status': '拒绝',
                'reason': '申请中没有可执行的两次取样安排（点位须落在该交叉口规则覆盖的采样点上）',
                'safety_failures': [], **base}
    selected_full = next(a for a in analyses if a['id'] == selection['id'])
    record = dict(base)
    record['selected'] = {'id': selection['id'], 'slots': selected_full['slots'],
                         'identifiable': selected_full['identifiable'],
                         'confusion': selected_full['confusion'],
                         'selection_reason': selection['selection_reason']}
    record['status'] = '已许可'
    return {'accepted': True, 'status': '已许可', 'reason': selection['selection_reason'],
            'selection': selection, 'selected': record['selected'],
            'safety_failures': [], 'record': record}


def plan(db, data, when=None, seq=None):
    """不写台账的公开预检入口：按指定（或台账最新的）业务时刻与到达序号裁决。"""
    if seq is None:
        seq = db.execute('SELECT COALESCE(MAX(seq),0) FROM events').fetchone()[0]
    if when is None:
        when = db.execute('SELECT MAX(effective) FROM events').fetchone()[0] or '1970-01-01T00:00:00+00:00'
    from .store import View
    return plan_application(View(db, iso(when), seq), data)


# ---------------------------------------------------------------------------
# 两次试测的时点裁决
# ---------------------------------------------------------------------------

STATUS_MISSING = '证据尚缺'
STATUS_DISABLED = '证据失信'
STATUS_CONTRADICT = '全部矛盾'
STATUS_MULTIPLE = '多灯相容'
STATUS_UNIQUE = '唯一灯位'


def _read_evidence(read):
    return {'effective': read['effective'], 'calibration': read['calibration'],
            'combination': read['combination']}


def adjudicate(view, trial_id):
    """按给定 View 的业务时刻与到达序号，对一次试调的两份试测做裁决。

    档位解释只承认有实际回执支持、且与现场组合授信一致的档位；试调目标档
    不能补齐缺失实档。校准未覆盖或被撤回、现场组合与实际运行不符的试测
    一律视为失去档位/仪表依据。
    """
    trial = view.get('trial', trial_id)
    if trial is None:
        return {'trial': trial_id, 'status': STATUS_MISSING, 'dispatchable': False,
                'reason': '该到达序号下没有试调申请记录', 'readings': [], 'blockers': []}
    if trial.get('status') != '已许可' or 'selected' not in trial:
        return {'trial': trial_id, 'status': '申请未许可', 'dispatchable': False,
                'permitted': False, 'reason': trial.get('reason', '试调申请未获许可，不能登记或解释试测'),
                'readings': [], 'blockers': [], 'hypotheses': [], 'lamps': [], 'lamp': None,
                'at': view.when, 'as_of_seq': view.seq}
    selected = trial['selected']
    slots = selected['slots']
    reads = [row for _, row in view.all('trial_read').items() if row['trial'] == trial_id]
    reads_by_slot = {}
    for read in reads:
        reads_by_slot.setdefault(read['slot_index'], []).append(read)

    verdict = {'trial': trial_id, 'status': STATUS_MISSING, 'dispatchable': False,
               'arrangement': selected['id'], 'selected_reason': selected.get('selection_reason'),
               'at': view.when, 'as_of_seq': view.seq, 'readings': [],
               'blockers': [], 'hypotheses': [], 'lamps': [], 'lamp': None, 'offsets': {}}

    valid_vectors = {}
    for slot in slots:
        index = slot['index']
        candidates = reads_by_slot.get(index, [])
        read = sorted(candidates, key=lambda row: (row['effective'], row['seq']))[-1] if candidates else None
        if read is None:
            verdict['blockers'].append({'slot': index, 'reason': f"缺少第 {index} 份试测（{slot['id']}）"})
            continue
        xy = tuple(read['xy'])
        entry = {'slot': index, 'read_id': read.get('read_id'), 'at': read['effective'],
                 'xy': list(xy), 'value': read['value'], 'calibration': read['calibration'],
                 'combination': read['combination'], 'trusted': False, 'reasons': [], 'receipts': []}
        if xy != tuple(slot['xy']):
            entry['reasons'].append(f"读数点位 {list(xy)} 与获准点位 {slot['xy']} 不符")
        reasons, receipts = survey.trust(view, _read_evidence(read), [xy])
        entry['reasons'].extend(reasons)
        entry['receipts'] = receipts
        if entry['reasons']:
            verdict['blockers'].append({'slot': index, 'read_id': read.get('read_id'),
                                        'reason': '；'.join(entry['reasons'])})
            verdict['readings'].append(entry)
            continue
        entry['trusted'] = True
        historical = view.at(read['effective'])
        forecast = lighting.predict(historical, [xy])
        vectors = {}
        for hypothesis in trial['suspicious']:
            total = dict(dark_totals(forecast, {hypothesis}))[xy]
            vectors[hypothesis] = total
        valid_vectors[index] = {'read': read, 'xy': xy, 'vectors': vectors}
        verdict['readings'].append(entry)

    if verdict['blockers'] and any(not r['trusted'] for r in verdict['readings']):
        verdict['status'] = STATUS_DISABLED
        verdict['reason'] = '存在失去仪表校准或实际档位依据的试测，不能据此派查'
        return verdict
    if len(valid_vectors) != 2:
        verdict['status'] = STATUS_MISSING
        verdict['reason'] = '两份试测尚未到齐或未全部通过授信核对'
        return verdict

    first, second = valid_vectors[slots[0]['index']], valid_vectors[slots[1]['index']]
    r0, r1 = first['read']['value'], second['read']['value']
    matches, hypothesis_rows = [], []
    unknown = []
    for hypothesis in trial['suspicious']:
        p0, p1 = first['vectors'][hypothesis], second['vectors'][hypothesis]
        if p0 is None or p1 is None:
            unknown.append(hypothesis)
            hypothesis_rows.append({'lamp': hypothesis, 'predicted': [p0, p1],
                                    'compatible': False, 'offset': None, 'reason': '配光格或实档未知'})
            continue
        delta0, delta1 = r0 - p0, r1 - p1
        compatible = delta0 == delta1
        if compatible:
            matches.append(hypothesis)
        hypothesis_rows.append({'lamp': hypothesis, 'predicted': [p0, p1],
                                'compatible': compatible,
                                'offset': delta0 if compatible else None,
                                'delta_pair': [delta0, delta1]})
    verdict['hypotheses'] = hypothesis_rows
    if unknown:
        verdict['status'] = STATUS_MISSING
        verdict['reason'] = '失光假设 ' + '、'.join(unknown) + ' 所需配光格或实档未知，无法完整解释读数'
        verdict['blockers'].append({'reason': verdict['reason']})
        return verdict
    if not matches:
        verdict['status'] = STATUS_CONTRADICT
        verdict['reason'] = '两份有效读数与全部可疑灯失光假设都不能用同一个整数偏移解释'
        return verdict
    verdict['lamps'] = matches
    verdict['offsets'] = {row['lamp']: row['offset'] for row in hypothesis_rows if row['compatible']}
    if len(matches) == 1:
        verdict['status'] = STATUS_UNIQUE
        verdict['lamp'] = matches[0]
        verdict['dispatchable'] = True
        verdict['reason'] = f"两份试测仅与 {matches[0]} 失光相容（共用偏移 {verdict['offsets'][matches[0]]}），可派人检查灯位 {matches[0]}"
    else:
        verdict['status'] = STATUS_MULTIPLE
        verdict['reason'] = '读数可由多个可疑灯位在不同共用偏移下解释，不能点名派查：' + '、'.join(matches)
    return verdict


def evaluate(db, trial_id, when=None, seq=None):
    """公开查询入口：按业务时刻与到达序号（均可空=最新）还原裁决。"""
    if seq is None:
        seq = db.execute('SELECT COALESCE(MAX(seq),0) FROM events').fetchone()[0]
    if when is None:
        when = db.execute('SELECT MAX(effective) FROM events').fetchone()[0] or '1970-01-01T00:00:00+00:00'
    from .store import View
    return adjudicate(View(db, when, seq), trial_id)


def rulings(view):
    return {trial_id: adjudicate(view, trial_id) for trial_id in view.all('trial')}


# ---------------------------------------------------------------------------
# 事件入口（由 store.submit 按类型路由到本模块）
# ---------------------------------------------------------------------------

def apply_trial(view, key, rule, data, version):
    require('/' not in key, '对象标识不能含斜杠')
    require(version == 1, '试调申请须使用新标识')
    ruling = plan_application(view, data)
    record = ruling.pop('record', None)
    if record is None:
        view.put('trial', key, {'status': '拒绝', 'rule': rule,
                                'reason': ruling.get('reason'),
                                'safety_failures': ruling.get('safety_failures', []),
                                'arrangements': ruling.get('arrangements', [])})
        return {'accepted': False, 'status': '拒绝', 'trial': key,
                'reason': ruling['reason'], 'safety_failures': ruling.get('safety_failures', []),
                'arrangements': ruling.get('arrangements', [])}
    record['rule'] = rule
    view.put('trial', key, record)
    view.edge(f"规则/{record['zone']}/{record['zone_rule_seq']}", f'试调/{key}', '预审规则')
    for arr in record['arrangements']:
        for slot in arr['slots']:
            view.edge(f"道路/{record['zone']}/{record['cell']}", f'试调/{key}', '取样点')
    return {'accepted': True, 'status': '已许可', 'trial': key,
            'reason': ruling['reason'], 'selection': ruling['selection'],
            'selected': ruling['selected'], 'safety_failures': [],
            'arrangements': record['arrangements']}


def apply_trial_read(view, key, rule, data, version):
    require('/' not in key, '对象标识不能含斜杠')
    require(version == 1, '试测登记须使用新标识')
    trial_id = text(data.get('trial', data.get('trial_id')))
    trial = view.get('trial', trial_id)
    require(trial is not None, f'试调申请 {trial_id} 不存在')
    require(trial.get('status') == '已许可', f'试调申请 {trial_id} 未获许可，不能登记试测')
    selected = trial['selected']
    arrangement_id = str(data.get('arrangement', data.get('arrangement_id', selected['id'])))
    require(arrangement_id == selected['id'], '试测只能使用许可选定的取样安排')

    slot_ref = data.get('slot', data.get('slot_index'))
    slots = selected['slots']
    slot = None
    if isinstance(slot_ref, int):
        slot = next((item for item in slots if item['index'] == slot_ref), None)
    else:
        slot = next((item for item in slots if str(item['id']) == str(slot_ref)
                     or str(item['index']) == str(slot_ref)), None)
    require(slot is not None, '试测槽位不在获准的两次取样安排内')

    xy_raw = data.get('xy', data.get('point'))
    require(isinstance(xy_raw, list) and len(xy_raw) == 2, '试测坐标须为两个整数')
    xy = [integer(xy_raw[0]), integer(xy_raw[1])]
    require(tuple(xy) == tuple(slot['xy']), '试测点位与获准槽位不符')
    value = integer(data.get('value', data.get('reading')), 0)
    calibration = text(data.get('calibration'))
    view.need('calibration', calibration)

    combination = data.get('combination', [])
    require(isinstance(combination, list), '现场组合必须为列表')
    names = set()
    for entry in combination:
        require(isinstance(entry, list) and len(entry) == 3, '现场组合项须包含灯位、配置、档位')
        name, config, level = entry
        require(text(name) not in names, '现场灯位重复')
        text(config)
        integer(level, 0, 1000)
        names.add(name)

    require(trial['start'] <= view.when < trial['end'], '试测采样时刻不在试调窗口内')
    existing = [row for _, row in view.all('trial_read').items()
                if row['trial'] == trial_id and row['slot_index'] == slot['index']]
    require(not existing, f"第 {slot['index']} 份试测已经登记，两次取样不得重复")

    payload = {'read_id': key, 'trial': trial_id, 'arrangement': arrangement_id,
               'slot_index': slot['index'], 'slot_id': slot['id'], 'phase': slot['phase'],
               'xy': xy, 'value': value, 'calibration': calibration,
               'combination': sorted(combination), 'rule': rule}
    view.put('trial_read', key, payload)
    view.edge(f"校准/{calibration}", f"试测/{view.seq}", '授信')
    view.edge(f'试调/{trial_id}', f'试测/{view.seq}', '试测归档')

    verdict = adjudicate(view, trial_id)
    view.put('trial_verdict', trial_id, {'verdict_seq': view.seq, **verdict})
    return {'status': '试测已归档', 'trial': trial_id, 'slot': slot['index'],
            'read': key, 'verdict': verdict}


def apply(view, kind, key, rule, data, version):
    kind = EVENT_ALIASES.get(kind, kind)
    if kind == 'trial':
        return apply_trial(view, key, rule, data, version)
    if kind == 'trial_read':
        return apply_trial_read(view, key, rule, data, version)
    raise InputError(f'诊断模块不接收事件类型 {kind}')


# 语义化公开别名：db 级预检与裁决入口。
diagnose = plan
diagnose_application = plan_application
trial_verdict = evaluate
verdict = evaluate

