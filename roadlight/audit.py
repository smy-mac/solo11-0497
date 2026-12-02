import json
from tempfile import TemporaryDirectory
from pathlib import Path

from .store import open_store, submit

TABLES = ('events', 'records', 'dependencies')


def snapshot(db):
    return {table: db.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall() for table in TABLES}


def replay(db):
    # A read transaction pins the source while other connections may write.
    db.execute('BEGIN')
    try:
        expected = snapshot(db)
        raw = [json.loads(row[0]) for row in db.execute('SELECT raw FROM events ORDER BY seq')]
    finally:
        db.rollback()
    with TemporaryDirectory(prefix='roadlight-audit-') as tmp:
        with open_store(Path(tmp) / 'audit.sqlite') as target:
            for event in raw:
                submit(target, event)
            actual = snapshot(target)
    differences = [table for table in TABLES if actual[table] != expected[table]]
    return {'matched': not differences, 'events': len(raw), 'differences': differences,
            'rows': {table: len(rows) for table, rows in expected.items()}}
