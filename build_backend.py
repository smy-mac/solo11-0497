"""Build the pure-Python wheel using the standard library."""

import base64
import csv
import hashlib
import io
import tomllib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parent


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    with (ROOT / 'pyproject.toml').open('rb') as source:
        project = tomllib.load(source)['project']
    distribution = f"{project['name']}-{project['version']}"
    info = f'{distribution}.dist-info'
    name = f'{distribution}-py3-none-any.whl'
    entries = {}
    for pattern in ('roadlight/*.py', 'roadlight/migrations/*.sql', 'roadlight/fixtures/*.json'):
        for path in sorted(ROOT.glob(pattern)):
            entries[path.relative_to(ROOT).as_posix()] = path.read_bytes()
    entries[f'{info}/METADATA'] = (
        f"Metadata-Version: 2.1\nName: {project['name']}\nVersion: {project['version']}\n"
        f"Summary: {project['description']}\nRequires-Python: {project['requires-python']}\n\n"
    ).encode('utf-8')
    entries[f'{info}/WHEEL'] = b'Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n'
    record = io.StringIO(newline='')
    writer = csv.writer(record)
    with ZipFile(Path(wheel_directory) / name, 'w', compression=ZIP_DEFLATED) as wheel:
        for path, data in entries.items():
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode('ascii')
            writer.writerow((path, f'sha256={digest}', len(data)))
            wheel.writestr(path, data)
        writer.writerow((f'{info}/RECORD', '', ''))
        wheel.writestr(f'{info}/RECORD', record.getvalue())
    return name
