import json
from datetime import datetime, timezone


class InputError(ValueError):
    pass


class Conflict(InputError):
    pass


def require(condition, reason):
    if not condition:
        raise InputError(reason)


def iso(value):
    date = datetime.fromisoformat(value)
    require(date.utcoffset() is not None, '时刻必须包含时区')
    return date.astimezone(timezone.utc).isoformat(timespec='microseconds')


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def integer(value, minimum=None, maximum=None):
    require(type(value) is int and (minimum is None or value >= minimum)
            and (maximum is None or value <= maximum), '整数超出允许范围')
    return value


def text(value):
    require(isinstance(value, str) and bool(value.strip()), '标识或文本不能为空')
    return value


def point(value):
    require(isinstance(value, list) and len(value) == 2, '坐标必须为两个整数')
    return [integer(v) for v in value]


def interval(data):
    start, end = iso(data['start']), iso(data['end'])
    require(start < end, '区间起点必须早于终点')
    return start, end


def active(data, when):
    return data['start'] <= when < data['end']
