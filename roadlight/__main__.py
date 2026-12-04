import argparse
import json
import sqlite3
from pathlib import Path

from . import audit, report
from .model import InputError, require
from .store import GROUPS, SHARED, open_store, submit

FIXTURES = Path(__file__).parent / 'fixtures'


def load(path):
    events = json.loads(Path(path).read_text(encoding='utf-8'))
    require(isinstance(events, list) and all(isinstance(e, dict) for e in events), '夹具须为事件对象数组')
    return events


def consume(db, path, group=None):
    receipts = []
    for event in load(path):
        kind = event.get('type')
        require(isinstance(kind, str), '事件类型必须为文本')
        require(group is None or kind in SHARED or GROUPS.get(kind) == group or
                (group == '投诉' and kind == 'measure') or
                (group == '结算' and kind in ('measure', 'withdraw')), '入口不接收该业务事件')
        receipts.append(submit(db, event))
    return receipts


def parser():
    root = argparse.ArgumentParser(description='道路光环境验收与住户窗面复核台（离线）', add_help=False)
    root.add_argument('-h', '--help', action='help', help='显示帮助')
    commands = root.add_subparsers(dest='command', required=True, title='业务入口')
    descriptions = {'验收': '导入道路实测与裁定', '调光': '导入计划和逐灯回执', '投诉': '导入诉称、见证及关闭',
                    '结算': '导入批次预算、电费明细并办理过账与复核',
                    '演示': '执行换灯、卡档和校准撤回链路', '审计': '重放事件并核对存储',
                    '时点': '查询指定业务时刻与到达序号', '历史': '按窗面、灯位及夜间时刻查询签收'}
    for name, description in descriptions.items():
        command = commands.add_parser(name, help=description, description=description, add_help=False)
        command.add_argument('-h', '--help', action='help', help='显示帮助')
        command.add_argument('--db', required=True, help='SQLite 文件路径')
        if name in ('验收', '调光', '投诉', '结算'):
            command.add_argument('--夹具', required=True, help='UTF-8 JSON 事件数组')
        if name in ('时点', '历史'):
            command.add_argument('--业务时刻', required=True, help='带时区的 ISO 8601 时刻')
        if name == '时点':
            command.add_argument('--截至序号', required=True, type=int, help='可见的最大到达序号')
        if name == '历史':
            command.add_argument('--窗面', required=True, help='窗面标识')
            command.add_argument('--灯位', required=True, help='灯位标识')
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        with open_store(args.db) as db:
            if args.command == '演示':
                receipts = consume(db, FIXTURES / 'calibration.json')
                output = {'receipts': receipts, 'current': report.status(db), 'audit': audit.replay(db)}
            elif args.command == '审计':
                output = audit.replay(db)
            elif args.command == '时点':
                output = report.timeline(db, args.业务时刻, args.截至序号)
            elif args.command == '历史':
                output = report.treatment_history(db, args.窗面, args.灯位, args.业务时刻)
            else:
                output = {'receipts': consume(db, args.夹具, args.command), 'current': report.status(db)}
    except (InputError, OSError, ValueError, sqlite3.Error) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(output, ensure_ascii=False))
    return int(isinstance(output, dict) and output.get('matched') is False)


if __name__ == '__main__':
    raise SystemExit(main())
