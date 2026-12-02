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
        signed_roads_valid = all(roads.get(target) is not None and
            set(signed['readings']).issubset(_trusted_signed_readings(view, target, signed))
            for target, signed in closure['roads'].items())
        if (witness_valid and treatment_current and closure['treatment'] == treatment['seq'] and signed_roads_valid and closure['rule'] == window['rule'] and
                closure['combination'] == forecast['combination'] and witness and not witness['excess'] and
                not road_problems and not (previous and previous.get('reopened'))):
            status = '已关闭'
        elif witness is None or witness['excess']:
            status = '复开待见证' if witness is None else '待处置'
        if status != '已关闭' and (witness is None or witness['at'] < closure['effective']
                                  or witness['seq'] == closure['witness']['seq']):
            ready = False
    return {'status': status, 'ready': ready, 'since': since, 'rule': window['rule'],
            'combination': forecast['combination'], 'witness': witness, 'rejected': rejected,
            'roads': roads, 'road_problems': road_problems, 'treatment': treatment['seq'] if treatment else None,
            'treatment_current': treatment_current, 'closure': closure['seq'] if closure else None,
            'predicted_peak': max((r['total'] for r in forecast['points']), default=0) if forecast['known'] else None,
            'reopened': bool(closure and status != '已关闭')}


def _trusted_signed_readings(view, target, signed):
    _, zone_id, cell_id = target.split('/')
    zone = view.need('zone', zone_id)
    return {item['seq'] for item in view.all('road').values() if item['seq'] in signed['readings'] and
            not survey.trust(view, item, zone['cells'][cell_id]['samples'])[0]}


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
    view.put('closure', key, {'signer': signer, 'rule': rule, 'window_rule_seq': window['seq'],
                             'combination': review['combination'], 'witness': review['witness'],
                             'roads': review['roads'], 'treatment': review['treatment'], 'night': [window['start'], window['end']]})
    view.edge(f'投诉/{key}', f'关闭/{view.seq}', '签收')
    _write_review(view, key, review | {'status': '已关闭', 'closure': view.seq, 'reopened': False})
    return {'status': '已关闭', 'closure': view.seq}
