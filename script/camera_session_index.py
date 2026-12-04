"""カメラ蓄積のセッション meta を走査し、JSON の索引を生成する。

使い方:
    camera_session_index.py <root> [<root> ...] [--out <出力ファイル>]

--out を省略すると標準出力へ書く。蓄積側へは一切書き込まず、索引は蓄積の
外に置く再生成可能な生成物とする（索引自体を正にしない）。合否の判定は
行わない。設計は docs/design/camera_session_index.md、セッション meta の
形式は docs/design/camera_sessions.md（C-2）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# 索引の各エントリで「欠けている必須項目」として洗い出す項目（C-2 §4）。
# camera.profile は個体プロファイルが無い蓄積では null が正であるため含め
# ない。ended_at は open の間 null が正であるため含めない。
MISSING_FIELDS = (
    'format_version',
    'session_id',
    'status',
    'camera.device_id',
    'adapter',
    'started_at',
    'clock.clock_source',
    'clock.time_class',
    'frames.count_stored',
)


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def read_object(path):
    data = read_json(path)
    if not isinstance(data, dict):
        raise ValueError('JSON の最上位はオブジェクトである必要があります')
    return data


def get_field(data, field):
    for key in field.split('.'):
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def select_fields(data, *fields):
    if not isinstance(data, dict):
        return None
    return {field: data.get(field) for field in fields}


def read_session(directory, path, root):
    meta_error = None
    try:
        meta = read_object(directory / 'meta.json')
    except (OSError, ValueError) as exc:
        meta = {}
        meta_error = str(exc)

    session_id = meta.get('session_id')
    if session_id is None:
        session_id = Path(os.path.abspath(directory)).name
    camera = meta.get('camera')
    if not isinstance(camera, dict):
        camera = {}
    frames = select_fields(
        meta.get('frames'),
        'count_stored', 'count_expected', 'first_captured_at', 'last_captured_at',
    )
    if frames is not None:
        missing = get_field(meta, 'frames.missing')
        frames['missing_count'] = missing.get('count') if isinstance(missing, dict) else None
    session = {
        'session_id': session_id,
        'format_version': meta.get('format_version'),
        'status': meta.get('status'),
        'camera': {
            'device_id': camera.get('device_id'),
            'profile': select_fields(camera.get('profile'), 'model', 'unit', 'resolved_hash'),
        },
        'adapter': meta.get('adapter'),
        'started_at': meta.get('started_at'),
        'ended_at': meta.get('ended_at'),
        'clock': select_fields(
            meta.get('clock'), 'clock_source', 'time_class', 'capture_time_estimated'),
        'frames': frames,
        'path': path,
        'root': root,
        'missing': [field for field in MISSING_FIELDS if get_field(meta, field) is None],
    }
    if meta_error is not None:
        session['meta_error'] = meta_error
    return session


def build_index(roots):
    sessions = []
    for root in roots:
        base = Path(root)
        if base.is_symlink():
            continue
        pending = [base]
        while pending:
            directory = pending.pop()
            with os.scandir(directory) as entries:
                files = []
                children = []
                for entry in entries:
                    if entry.is_file(follow_symlinks=False):
                        files.append(entry.name)
                    elif entry.is_dir(follow_symlinks=False):
                        children.append(Path(entry.path))
            if 'meta.json' in files:
                path = directory.relative_to(base).as_posix()
                sessions.append(read_session(directory, path, root))
                continue
            pending.extend(sorted(children, reverse=True))

    sessions.sort(key=lambda session: (session['started_at'] is None,
                                       session['started_at'] or '', session['session_id']))
    return {'format': 'camera-session-index', 'version': 1, 'roots': roots,
            'sessions': sessions}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('roots', nargs='+', metavar='root')
    parser.add_argument('--out', type=Path, help='出力ファイル（省略時は標準出力）')
    args = parser.parse_args(argv)
    for root in args.roots:
        if not Path(root).is_dir():
            parser.error(f'走査するディレクトリがありません: {root}')

    output = json.dumps(build_index(args.roots), indent=2, ensure_ascii=False) + '\n'
    if args.out is None:
        sys.stdout.write(output)
    else:
        args.out.write_bytes(output.encode('utf-8'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
