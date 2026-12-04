"""セッション索引（JSON）の生成（C-5）の確認。

いずれも形式の整合確認であり、新しい合格線は作らない
（docs/design/camera_session_index.md）。
"""

from __future__ import annotations

import json
from pathlib import Path

from script import camera_session_index


def _meta(**overrides):
    meta = {
        'format_version': 1,
        'session_id': '20261204T010000Z_esp32cam-01',
        'status': 'closed',
        'camera': {
            'device_id': 'esp32cam-01',
            'profile': {
                'model': 'esp32cam',
                'unit': 'esp32cam-01',
                'resolved_hash': '73f38f6b6c42',
            },
        },
        'adapter': 'esp32cam_snapshot',
        'started_at': '2026-12-04T01:00:00Z',
        'ended_at': '2026-12-04T02:00:00Z',
        'clock': {
            'clock_source': 'device',
            'time_class': 'estimated',
            'capture_time_estimated': True,
            'sync': None,
        },
        'frames': {
            'count_stored': 118,
            'count_expected': 120,
            'first_captured_at': '2026-12-04T01:00:00Z',
            'last_captured_at': '2026-12-04T01:59:30Z',
            'missing': {'count': 2, 'intervals': []},
        },
    }
    meta.update(overrides)
    return meta


def _write_session(root: Path, meta) -> Path:
    directory = root / 'sessions' / meta['session_id']
    directory.mkdir(parents=True)
    (directory / 'meta.json').write_text(
        json.dumps(meta, ensure_ascii=False), encoding='utf-8')
    return directory


def test_index_collects_sessions_and_lookup_by_session_id(tmp_path):
    root_a = tmp_path / 'a'
    root_b = tmp_path / 'b'
    _write_session(root_a, _meta())
    later = _meta(session_id='20261204T030000Z_esp32cam-01',
                  started_at='2026-12-04T03:00:00Z',
                  ended_at='2026-12-04T04:00:00Z', adapter='esp32cam_high_rate')
    _write_session(root_b, later)

    index = camera_session_index.build_index([str(root_a), str(root_b)])

    assert index['format'] == 'camera-session-index'
    assert index['version'] == 1
    assert index['roots'] == [str(root_a), str(root_b)]
    assert [s['session_id'] for s in index['sessions']] == [
        '20261204T010000Z_esp32cam-01', '20261204T030000Z_esp32cam-01']

    by_id = {s['session_id']: s for s in index['sessions']}
    first = by_id['20261204T010000Z_esp32cam-01']
    assert first['camera']['device_id'] == 'esp32cam-01'
    assert first['camera']['profile']['resolved_hash'] == '73f38f6b6c42'
    assert first['adapter'] == 'esp32cam_snapshot'
    assert first['clock'] == {
        'clock_source': 'device', 'time_class': 'estimated',
        'capture_time_estimated': True}
    assert first['frames']['count_stored'] == 118
    assert first['frames']['missing_count'] == 2
    assert first['path'] == 'sessions/20261204T010000Z_esp32cam-01'
    assert first['root'] == str(root_a)
    assert first['missing'] == []
    assert by_id['20261204T030000Z_esp32cam-01']['root'] == str(root_b)


def test_index_is_regenerable(tmp_path):
    _write_session(tmp_path, _meta())
    first = camera_session_index.build_index([str(tmp_path)])
    second = camera_session_index.build_index([str(tmp_path)])
    assert first == second


def test_missing_fields_are_listed(tmp_path):
    meta = _meta()
    del meta['adapter']
    meta['camera'] = {'device_id': 'esp32cam-01', 'profile': None}
    meta['frames'] = dict(meta['frames'], count_stored=None)
    _write_session(tmp_path, meta)

    (session,) = camera_session_index.build_index([str(tmp_path)])['sessions']
    assert session['missing'] == ['adapter', 'frames.count_stored']
    # プロファイルが無い蓄積では profile が null でも missing には出ない。
    assert session['camera']['profile'] is None


def test_unreadable_meta_becomes_entry_with_error(tmp_path):
    directory = tmp_path / 'sessions' / '20261204T050000Z_esp32cam-01'
    directory.mkdir(parents=True)
    (directory / 'meta.json').write_text('{broken', encoding='utf-8')

    (session,) = camera_session_index.build_index([str(tmp_path)])['sessions']
    assert session['session_id'] == '20261204T050000Z_esp32cam-01'
    assert 'meta_error' in session
    assert set(session['missing']) == set(camera_session_index.MISSING_FIELDS)


def test_main_writes_index_outside_storage(tmp_path):
    storage = tmp_path / 'storage'
    _write_session(storage, _meta())
    out = tmp_path / 'index.json'

    assert camera_session_index.main([str(storage), '--out', str(out)]) == 0

    index = json.loads(out.read_text(encoding='utf-8'))
    assert [s['session_id'] for s in index['sessions']] == [
        '20261204T010000Z_esp32cam-01']
    # 索引は蓄積の外に置き、蓄積側には meta 以外を書き足さない。
    assert not (storage / 'index.json').exists()
