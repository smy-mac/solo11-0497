from datetime import datetime, timedelta

from . import lighting, survey
from .model import active, integer, interval, point, require, text

EVENTS = {'window', 'claim', 'witness', 'treatment', 'close'}


def _forecast(view, window):
    return lighting.predict(view, window['samples'])


def _road_scope(view, lamps):
    targets = set()
    for lamp in lamps:
        targets.update(view.affected(lamp))
    return sorted(t for t in targets if t.startswith('道路/'))


def _eligible_witnesses(view, case, window, forecast, since):
    eligible, rejected = [], []
    for key, item in view.all('witness').items():
        if item['window'] != case['window']:
            continue
        reasons, receipts = survey.trust(view, item, window['samples'])
        if not active(window, item['effective']) or item['rule'] != window['rule']:
            reasons.append('窗面见证不在适用夜间规则时段')
        if item['direction'] != window['direction']:
            reasons.append('测量方向不符')
        if item['combination'] != forecast['combination']:
            reasons.append('窗面见证组合与当前运行不符')
        if item['effective'] < since:
            reasons.append('见证早于本次复核或处置生效')
        values = {tuple(r['xy']): r['value'] for r in item['readings']}
        if any(tuple(xy) not in values for xy in window['samples']):
            reasons.append('窗面取样点未覆盖')
        if reasons:
            rejected.append({'id': key, 'seq': item['seq'], 'reasons': reasons})
            continue
        peak = max(values[tuple(xy)] for xy in window['samples'])
        eligible.append({'id': key, 'seq': item['seq'], 'at': item['effective'], 'peak': peak,
                         'limit': window['limit'], 'excess': max(0, peak - window['limit']), 'receipts': receipts})
    return sorted(eligible, key=lambda row: (row['at'], row['seq'])), rejected


def evaluate(view, key):
    case = view.need('case', key)
    window = view.need('window', case['window'])
    forecast = _forecast(view, window)
    treatment = view.get('treatment', key)
    closure = view.get('closure', key)
    previous = view.get('case_review', key)
    since = max(case['accepted_at'], window['start'], treatment['effective'] if treatment else case['accepted_at'])
    operating_since = lighting.combination_since(view, f"窗面/{case['window']}")
    if operating_since:
        since = max(since, operating_since)
    if previous and previous.get('combination') == forecast['combination']:
        since = max(since, previous.get('since', since))
    eligible, rejected = _eligible_witnesses(view, case, window, forecast, since)
    witness = eligible[-1] if eligible else None
    lamps = [row[0] for row in forecast['combination']]
    targets = set(_road_scope(view, lamps))
    if treatment:
        targets.update(treatment['roads'])
    if closure:
        targets.update(closure['roads'])
    roads, road_problems = {}, []
    for target in sorted(targets):
        _, zone_id, cell_id = target.split('/')
        zone = view.get('zone', zone_id)
        verdict = view.get('acceptance', zone_id)
        cell = zone['cells'].get(cell_id) if zone and active(zone, view.when) else None
        if cell is None or verdict is None:
            roads[target] = None
        else:
            values = verdict['cells'].get(cell_id)
            current = lighting.predict(view, cell['samples'])['combination']
            if verdict['rule'] == zone['rule'] and verdict['status'] == '合格' and values and values['combination'] == current:
                roads[target] = {'seq': verdict['seq'], 'rule': verdict['rule'], 'rule_seq': verdict['rule_seq'], 'combination': current,
                                 'readings': [r['seq'] for r in values['values']]}
            else:
                roads[target] = None
        if roads[target] is None:
            road_problems.append(target)
    treatment_current = bool(treatment and all(
        (lamp := view.get('lamp', item['lamp'])) and lamp['config'] == item['config'] and
        (run := lighting.actual(view, item['lamp'], lamp)) and run['level'] == item['level']
        for item in treatment['runs']))
    ready = bool(active(window, view.when) and witness and not witness['excess'] and treatment_current and not road_problems)
    status = '待见证' if witness is None else '待处置' if witness['excess'] else '待复核'
    if not witness and treatment:
        status = '待复核'
    if closure:
        witness_valid = any(row['seq'] == closure['witness']['seq'] for row in eligible)
        # A closure remains signed while its own evidence remains eligible. The current review can diverge.
        signed_roads_valid, sustaining = _closure_road_check(view, closure, roads)
        if (witness_valid and treatment_current and closure['treatment'] == treatment['seq'] and signed_roads_valid and closure['rule'] == window['rule'] and
                closure['combination'] == forecast['combination'] and witness and not witness['excess'] and
                not road_problems and not (previous and previous.get('reopened'))):
            status = '已关闭'
        elif witness is None or witness['excess']:
            status = '复开待见证' if witness is None else '待处置'
        if status != '已关闭' and (witness is None or witness['at'] < closure['effective']
                                  or witness['seq'] == closure['witness']['seq']):
            ready = False
    else:
        sustaining = None
    return {'status': status, 'ready': ready, 'since': since, 'rule': window['rule'],
            'combination': forecast['combination'], 'witness': witness, 'rejected': rejected,
            'roads': roads, 'road_problems': road_problems, 'treatment': treatment['seq'] if treatment else None,
            'treatment_current': treatment_current, 'closure': closure['seq'] if closure else None,
            'predicted_peak': max((r['total'] for r in forecast['points']), default=0) if forecast['known'] else None,
            'reopened': bool(closure and status != '已关闭'), 'sustaining': sustaining}


def _trusted_signed_readings(view, target, signed):
    _, zone_id, cell_id = target.split('/')
    zone = view.need('zone', zone_id)
    return {item['seq'] for item in view.all('road').values() if item['seq'] in signed['readings'] and
            not survey.trust(view, item, zone['cells'][cell_id]['samples'])[0]}


def _resolve_reading_seq(view, reference):
    if isinstance(reference, int) and not isinstance(reference, bool):
        return integer(reference, 1)
    require(isinstance(reference, str) and reference.strip(), '签收读数标识无效')
    road = view.get('road', reference)
    if road is not None:
        return road['seq']
    row = view.db.execute('SELECT seq FROM events WHERE event_id=? AND seq<=?',
                          (reference, view.seq)).fetchone()
    require(row is not None, f'签收读数引用不存在：{reference}')
    return row[0]


def _roads_from_basis(review, zone_id, picked):
    """把签收的一套取点身份写进关闭快照的道路读数列表。"""
    roads = {}
    for target, road in review['roads'].items():
        _surface, target_zone, cell_id = target.split('/')
        if target_zone != zone_id or road is None:
            roads[target] = road
            continue
        roads[target] = dict(road, readings=[choice['seq'] for choice in picked if choice['cell'] == cell_id])
    return roads


def _resolve_signing(view, review, data):
    """核验夜班签收采用的做法与证据范围，返回 (signing, closure_roads)；未申报新做法返回 None。

    现场只采用一种做法：primary 只认一套主证据；scope 在主证据之外圈定一份经核验的备选范围。
    """
    approach = data.get('approach')
    basis_refs = data.get('basis')
    alternative_refs = data.get('alternative')
    if approach is None and basis_refs is None and alternative_refs is None:
        return None
    mode_aliases = {'primary': 'primary', '主证据': 'primary', '单套': 'primary', '单套主证据': 'primary',
                    'scope': 'scope', '备选': 'scope', '备选范围': 'scope', '备选证据范围': 'scope'}
    raw_mode = text(approach) if approach is not None else ('scope' if alternative_refs is not None else 'primary')
    mode = mode_aliases.get(raw_mode)
    require(mode is not None, '签收做法无效，只允许主证据或备选范围')
    if mode == 'scope':
        require(isinstance(alternative_refs, list) and alternative_refs, '备选范围做法须圈定经核验的备选读数')
    else:
        require(alternative_refs is None, '单套主证据做法不得附带备选证据范围')
    zone_ids = {target.split('/')[1] for target, road in review['roads'].items() if road is not None}
    require(len(zone_ids) == 1, '一次签收的共同修正依据须属于同一个服务区')
    zone_id = next(iter(zone_ids))
    zone = view.need('zone', zone_id)
    require(bool(zone.get(survey.CORRECTION_ACCEPTANCE)), '带误差签收要求该服务区开启带误差验收')
    analysis = survey.find_bases(view, zone_id)
    guaranteed = analysis['guaranteed']
    require(guaranteed, '当前证据下不存在全部修正量均合格的完整取点，不能签收')

    def match(refs):
        wanted = sorted(_resolve_reading_seq(view, ref) for ref in refs)
        matches = [(record, picked) for record, picked in guaranteed
                   if sorted(point['seq'] for point in record['points']) == wanted]
        require(len(matches) == 1, '指定读数不是一套经核验的完整合格依据，或存在重复身份')
        return matches[0]

    if basis_refs is not None:
        basis_record, basis_picked = match(basis_refs)
    else:
        basis_record, basis_picked = guaranteed[0]
    signing = {'mode': mode, 'basis': basis_record, 'scope': None}
    closure_roads = _roads_from_basis(review, zone_id, basis_picked)
    if mode == 'scope':
        scope_record, _scope_picked = match(alternative_refs)
        signing['scope'] = scope_record
    return signing, closure_roads


def _closure_road_check(view, closure, roads):
    """复核原签收的道路依据是否仍成立。

    旧格式或单套主证据签收：快照内签过的每条原件都必须仍通过授信复核。
    备选范围签收：主证据失效后，允许在仍可信的已签备选范围内重新找一套
    完整依据并重新核算共同修正量；原签收记录与范围本身不改写。
    """
    signed_items = list(closure['roads'].items())
    primary_ok = all(roads.get(target) is not None and
                     set(signed['readings']).issubset(_trusted_signed_readings(view, target, signed))
                     for target, signed in signed_items)
    signing = closure.get('signing')
    if not signing:
        return primary_ok, None
    if primary_ok:
        return True, {'mode': 'primary', 'basis': signing.get('basis')}
    if signing.get('mode') == 'scope':
        scope = signing.get('scope') or {}
        zone_ids = {target.split('/')[1] for target, _signed in signed_items}
        for zone_id in sorted(zone_ids):
            zone = view.get('zone', zone_id)
            if zone is None:
                return False, None
            refound = survey.find_guaranteed_within(view, zone, scope.get('points', []))
            if refound is not None:
                record, _picked = refound
                return True, {'mode': 'scope', 'zone': zone_id, 'basis': record}
    return False, None


def refresh(view, targets, deviation=False):
    for key, case in view.all('case').items():
        payload = evaluate(view, key)
        old = view.get('case_review', key)
        window = view.need('window', case['window'])
        peak = payload['predicted_peak']
        if (deviation and f"窗面/{case['window']}" in targets and payload['closure'] and
                peak is not None and peak > window['limit']):
            payload['status'] = '复开待见证'
            payload['reopened'] = True
            payload['since'] = max(payload['since'], view.when)
            payload['ready'] = False
        if old is None or any(old.get(k) != v for k, v in payload.items()):
            _write_review(view, key, payload)


def _write_review(view, key, payload):
    view.put('case_review', key, payload)
    if payload['witness']:
        view.edge(f"见证/{payload['witness']['seq']}", f'投诉/{key}', '窗面裁定')
    for target, road in payload['roads'].items():
        if road:
            view.edge(f"验收/{target.split('/')[1]}/{road['seq']}", f'投诉/{key}', '道路服务')
    sustaining = payload.get('sustaining')
    if sustaining and sustaining.get('basis'):
        for point in sustaining['basis'].get('points', []):
            view.edge(f"实测/{point['seq']}", f'投诉/{key}', '复核维持')


def apply(view, kind, key, rule, data, version):
    require('/' not in key, '对象标识不能含斜杠')
    if kind == 'window':
        require(not any(row['rule'] == rule for _, row in view.at('9999').history('window', key)), '窗面规则版本不可改写')
        start, end = interval(data)
        require(view.when <= start, '窗面边界须在夜间时段前登记')
        samples = [point(xy) for xy in data['samples']]
        require(samples and len({tuple(xy) for xy in samples}) == len(samples), '窗面取样点为空或重复')
        require(data['direction'] in lighting.ROTATIONS, '窗面朝向无效')
        view.put('window', key, {'rule': rule, 'start': start, 'end': end, 'samples': samples,
                                'direction': data['direction'], 'limit': integer(data['limit'], 0)})
        return {'status': '窗面已登记'}
    if kind == 'claim':
        require(version == 1, '诉称须使用新标识')
        window_id = text(data['window'])
        window = view.need('window', window_id)
        start, end = interval(data)
        require(window['rule'] == rule and window['start'] <= start < end <= window['end'], '诉称不在同一夜间规则窗内')
        require(start <= view.when, '诉称起点不得晚于受理时刻')
        combination = _forecast(view.at(start), window)['combination']
        claim = {'window': window_id, 'rule': rule, 'start': start, 'end': end, 'combination': combination,
                 'accepted_at': view.when, 'description': text(data['description'])}
        previous_close = None
        for other, case in reversed(list(view.all('case').items())):
            if case['window'] != window_id:
                continue
            closure = view.get('closure', other)
            review = view.get('case_review', other)
            if closure and (previous_close is None or (closure['effective'], closure['seq']) >
                            (previous_close[1]['effective'], previous_close[1]['seq'])):
                previous_close = (other, closure)
            if (review and review['status'] != '已关闭' and case['rule'] == rule and case['combination'] == combination and
                    any(row['case'] == other and start < row['end'] and row['start'] < end
                        for row in view.all('claim').values())):
                view.put('claim', key, claim | {'case': other})
                view.edge(f'诉称/{key}', f'投诉/{other}', '重复归属')
                return {'status': '并入在办', 'case': other}
        link = None
        if previous_close:
            other, closure = previous_close
            link = {'case': other, 'closure': closure['seq'], 'different_configuration':
                    [(x[0], x[1]) for x in closure['combination']] != [(x[0], x[1]) for x in combination]}
            view.edge(f'关闭/{closure["seq"]}', f'投诉/{key}', '前案')
        view.put('claim', key, claim | {'case': key})
        view.put('case', key, claim | {'previous': link})
        review = evaluate(view, key)
        _write_review(view, key, review)
        return {'status': review['status'], 'case': key}
    if kind == 'witness':
        window_id = text(data['window'])
        window = view.need('window', window_id)
        direction = data['direction']
        require(direction in lighting.ROTATIONS, '见证方向无效')
        previous = view.at('9999').get('witness', key)
        require(previous is None or (previous['window'], previous['effective']) == (window_id, view.when),
                '见证更正须保留原窗面与测量时刻')
        evidence = survey.measurement(view, data, window['samples'])
        view.put('witness', key, evidence | {'window': window_id, 'direction': direction, 'rule': rule})
        view.edge(f"校准/{evidence['calibration']}", f'见证/{view.seq}', '授信')
        return {'status': '见证已归档'}
    case = view.need('case', key)
    window = view.need('window', case['window'])
    require(window['rule'] == rule, '处置需使用当前窗面规则')
    require(view.when >= view.at('9999').need('case_review', key)['effective'], '处置或签收时刻早于当前复核')
    if kind == 'treatment':
        previous_review = view.need('case_review', key)
        require(previous_review['status'] != '已关闭', '已关闭案件须先复开')
        method = data['method']
        require(method in ('调光', '遮光'), '处置方式无效')
        receipt_ids = data['runs']
        require(isinstance(receipt_ids, list) and receipt_ids, '处置需要生效回执')
        window_target = f"窗面/{case['window']}"
        runs, roads, names = [], set(), set()
        available = {row['seq']: row for _, row in view.history('run')}
        for reference in receipt_ids:
            if isinstance(reference, str):
                row = view.db.execute('SELECT seq FROM events WHERE event_id=? AND seq<=?',
                                      (reference, view.seq)).fetchone()
                require(row is not None, '处置回执事件不存在')
                seq = row[0]
            else:
                seq = integer(reference, 1)
            run = available.get(seq)
            require(run is not None and run['lamp'] not in names, '处置回执不存在或灯位重复')
            lamp = view.need('lamp', run['lamp'])
            current = lighting.actual(view, run['lamp'], lamp)
            require(current == run, '处置回执不是当前实际运行')
            earlier = [row for _, row in view.history('lamp',run['lamp']) if row['config'] != lamp['config']]
            before_install = (datetime.fromisoformat(lamp['effective']) - timedelta(microseconds=1)).isoformat(timespec='microseconds')
            prior_view = view.at(before_install) if earlier else view
            impacted = view.affected(run['lamp']) | prior_view.affected(run['lamp'])
            require(window_target in impacted, '处置回执与窗面无关')
            if method == '遮光':
                require(earlier and earlier[-1]['shield'] != lamp['shield'], '遮光处置缺少遮光变更')
            names.add(run['lamp'])
            roads.update(t for t in impacted if t.startswith('道路/'))
            runs.append(run)
            view.edge(f'运行/{seq}', f'投诉/{key}', '处置生效')
        view.put('treatment', key, {'method': method, 'runs': runs, 'roads': sorted(roads), 'rule': rule,
                                    'night': [window['start'], window['end']]})
        review = evaluate(view, key)
        _write_review(view, key, review)
        return {'status': review['status']}
    review = evaluate(view, key)
    signer = text(data['signer'])
    if review['status'] == '已关闭' or not review['ready']:
        return {'accepted': False, 'status': review['status'], 'reason': '缺少适用处置、窗面实测或合格道路验收，或案件已关闭',
                'review': review}
    signing_plan = _resolve_signing(view, review, data)
    signing = None
    closure_roads = review['roads']
    if signing_plan is not None:
        signing, closure_roads = signing_plan
    closure = {'signer': signer, 'rule': rule, 'window_rule_seq': window['seq'],
               'combination': review['combination'], 'witness': review['witness'],
               'roads': closure_roads, 'treatment': review['treatment'], 'night': [window['start'], window['end']]}
    if signing is not None:
        # 签收时圈定的做法、主依据与备选范围随关闭快照不可改写。
        closure['signing'] = signing
    view.put('closure', key, closure)
    view.edge(f'投诉/{key}', f'关闭/{view.seq}', '签收')
    close_review = review | {'status': '已关闭', 'closure': view.seq, 'reopened': False}
    if signing is not None:
        close_review['sustaining'] = {'mode': signing['mode'], 'basis': signing['basis']}
    _write_review(view, key, close_review)
    return {'status': '已关闭', 'closure': view.seq}
