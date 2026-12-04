import argparse
import json
import sqlite3
from pathlib import Path

from . import audit, diagnosis, report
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
                (group == '投诉' and kind == 'measure'), '入口不接收该业务事件')
        receipts.append(submit(db, event))
    return receipts


def parser():
    root = argparse.ArgumentParser(description='道路光环境验收与住户窗面复核台（离线）', add_help=False)
    root.add_argument('-h', '--help', action='help', help='显示帮助')
    commands = root.add_subparsers(dest='command', required=True, title='业务入口')
    descriptions = {'验收': '导入道路实测与裁定', '调光': '导入计划、逐灯回执与离线试调诊断',
                    '投诉': '导入诉称、见证及关闭',
                    '演示': '执行换灯、卡档和校准撤回链路', '审计': '重放事件并核对存储',
                    '时点': '查询指定业务时刻与到达序号', '历史': '按窗面、灯位及夜间时刻查询签收',
                    '试诊': '不写台账，预检试调申请能否安全做及安排区分能力',
                    '试查': '查询一次试调的两份试测裁决与可派查灯位'}
    for name, description in descriptions.items():
        command = commands.add_parser(name, help=description, description=description, add_help=False)
        command.add_argument('-h', '--help', action='help', help='显示帮助')
        command.add_argument('--db', required=True, help='SQLite 文件路径')
        if name in ('验收', '调光', '投诉'):
            command.add_argument('--夹具', required=True, help='UTF-8 JSON 事件数组')
        if name in ('时点', '历史'):
            command.add_argument('--业务时刻', required=True, help='带时区的 ISO 8601 时刻')
        if name == '时点':
            command.add_argument('--截至序号', required=True, type=int, help='可见的最大到达序号')
        if name == '历史':
            command.add_argument('--窗面', required=True, help='窗面标识')
            command.add_argument('--灯位', required=True, help='灯位标识')
        if name == '试查':
            command.add_argument('--试调', required=True, help='试调申请对象标识')
            command.add_argument('--业务时刻', help='带时区的 ISO 8601 时刻（默认最新）')
            command.add_argument('--截至序号', type=int, help='可见的最大到达序号（默认最新）')
        if name == '试诊':
            command.add_argument('--申请', required=True, help='试调申请 data 对象 JSON（或 trial 事件）')
            command.add_argument('--受理时刻', help='受理业务时刻（默认取台账最新时刻；完整事件取其 at）')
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
            elif args.command == '试查':
                output = diagnosis.evaluate(db, args.试调, args.业务时刻, args.截至序号)
            elif args.command == '试诊':
                application_doc = json.loads(Path(args.申请).read_text(encoding='utf-8'))
                when = args.受理时刻
                if isinstance(application_doc, dict) and application_doc.get('type') == 'trial':
                    when = when or application_doc.get('at')
                    application = application_doc.get('data', {})
                else:
                    application = application_doc
                output = diagnosis.plan(db, application, when=when)
            else:
                output = {'receipts': consume(db, args.夹具, args.command), 'current': report.status(db)}
    except (InputError, OSError, ValueError, sqlite3.Error) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(output, ensure_ascii=False))
    return int(isinstance(output, dict) and output.get('matched') is False)


if __name__ == '__main__':
    raise SystemExit(main())
