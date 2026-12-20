"""セッション meta の後付け生成（C-4）の確認。

いずれも形式の整合確認であり、新しい合格線は作らない
（docs/design/camera_session_backfill.md）。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from script import camera_profile, camera_session, camera_session_backfill

_SCHEMA = """
CREATE TABLE cameras (
    camera_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    expected_interval_seconds INTEGER NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT NOT NULL UNIQUE,
    relative_path TEXT NOT NULL UNIQUE,
    size INTEGER NOT NULL,
    camera_id TEXT,
    captured_at TEXT,
    stored_at TEXT NOT NULL,
    inference_status TEXT NOT NULL,
    inference_error TEXT
);
"""


def _add_snapshot(conn, uploads, name, *, camera_id='esp32cam-01',
                  captured_at='2026-12-04T01:00:00+00:00',
                  stored_at='2026-12-04T01:00:05+00:00',
                  sidecar='default'):
    relative_path = f'{camera_id}/images/{name}'
    image_path = uploads / relative_path
    image_path.parent.mkdir(parents=True, exist_ok=True)
    image_path.write_bytes(b'\xff\xd8\xff\xd9')
    if sidecar == 'default':
        payload = {'device_id': camera_id, 'captured_at': captured_at}
        (uploads / (relative_path + '.json')).write_text(
            json.dumps(payload), encoding='utf-8')
    elif sidecar == 'operating':
        payload = {'device_id': camera_id, 'captured_at': captured_at,
                   'operating_frame': {'boot_id': 1, 'generation': 1, 'sequence': 7,
                                       'capture_time_estimated': True,
                                       'model_sha256': 'x' * 64}}
        (uploads / (relative_path + '.json')).write_text(
            json.dumps(payload), encoding='utf-8')
    elif sidecar == 'websocket':
        payload = {'device_id': camera_id, 'captured_at': captured_at,
                   'websocket_frame': {'capture_time_estimated': True}}
        (uploads / (relative_path + '.json')).write_text(
            json.dumps(payload), encoding='utf-8')
    elif sidecar == 'missing':
        pass
    conn.execute(
        'INSERT INTO snapshots (filename, relative_path, size, camera_id,'
        ' captured_at, stored_at, inference_status, inference_error)'
        ' VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
        (name, relative_path, 4, camera_id, captured_at, stored_at, 'done', None))


@pytest.fixture()
def storage(tmp_path: Path):
    uploads = tmp_path / 'uploads'
    uploads.mkdir()
    db_path = tmp_path / 'esp32cam.sqlite3'
    conn = sqlite3.connect(db_path)
    conn.executescript(_SCHEMA)
    conn.execute(
        'INSERT INTO cameras VALUES (?, ?, ?, ?, ?, ?)',
        ('esp32cam-01', 'esp32cam-01', 300,
         '2026-12-04T00:00:00+00:00', '2026-12-04T03:00:00+00:00', 1))
    yield conn, db_path, uploads
    conn.close()


def _hash_tree(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob('*')) if p.is_file()}


def _read_meta(out: Path, session_id: str) -> dict:
    return json.loads((out / 'sessions' / session_id / 'meta.json')
                      .read_text(encoding='utf-8'))


def test_snapshot_frames_split_by_gap(storage, tmp_path: Path) -> None:
    conn, db_path, uploads = storage
    # 1時間以内の間隔は同じセッション、2時間空くと次のセッション。
    _add_snapshot(conn, uploads, 'a.jpg',
                  captured_at='2026-12-04T01:00:00+00:00',
                  stored_at='2026-12-04T01:00:05+00:00')
    _add_snapshot(conn, uploads, 'b.jpg',
                  captured_at='2026-12-04T01:30:00+00:00',
                  stored_at='2026-12-04T01:30:05+00:00')
    _add_snapshot(conn, uploads, 'c.jpg',
                  captured_at='2026-12-04T03:30:00+00:00',
                  stored_at='2026-12-04T03:30:05+00:00')
    conn.commit()
    out = tmp_path / 'out'
    summary = camera_session_backfill.generate(db_path, uploads, out)
    assert summary['frames_total'] == 3
    assert summary['frames_unattributed'] == 0
    assert len(summary['sessions_written']) == 2
    first = _read_meta(out, '20261204T010000Z_esp32cam-01')
    assert first['status'] == 'closed'
    assert first['adapter'] == 'esp32cam_snapshot'
    assert first['camera'] == {'device_id': 'esp32cam-01', 'profile': None}
    # スナップショット経路は申告値の裏付けが取れないため第3類（C-3 §3）。
    assert first['clock'] == {'clock_source': 'device', 'time_class': 'estimated',
                              'capture_time_estimated': True, 'sync': None}
    assert first['started_at'] == '2026-12-04T01:00:00Z'
    assert first['ended_at'] == '2026-12-04T01:30:05Z'
    assert first['frames']['count_stored'] == 2
    assert first['frames']['first_captured_at'] == '2026-12-04T01:00:00Z'
    assert first['frames']['last_captured_at'] == '2026-12-04T01:30:00Z'
    # 期待数と欠損は、蓄積からは撮影の予定が定まらないため未評価（null）。
    assert first['frames']['count_expected'] is None
    assert first['frames']['missing'] is None
    assert camera_session.validate_session_meta(first) == []
    second = _read_meta(out, '20261204T033000Z_esp32cam-01')
    assert second['frames']['count_stored'] == 1
    assert camera_session.validate_session_meta(second) == []


def test_gap_equal_to_threshold_stays_in_session(storage, tmp_path: Path) -> None:
    conn, db_path, uploads = storage
    _add_snapshot(conn, uploads, 'a.jpg',
                  captured_at='2026-12-04T01:00:00+00:00',
                  stored_at='2026-12-04T01:00:00+00:00')
    _add_snapshot(conn, uploads, 'b.jpg',
                  captured_at='2026-12-04T02:00:00+00:00',
                  stored_at='2026-12-04T02:00:00+00:00')
    conn.commit()
    summary = camera_session_backfill.generate(db_path, uploads, tmp_path / 'out')
    assert len(summary['sessions_written']) == 1


def test_operating_frames_form_high_rate_session(storage, tmp_path: Path) -> None:
    conn, db_path, uploads = storage
    _add_snapshot(conn, uploads, 'a.jpg', sidecar='operating',
                  captured_at='2026-12-04T01:00:00+00:00',
                  stored_at='2026-12-04T01:00:05+00:00')
    _add_snapshot(conn, uploads, 'b.jpg',
                  captured_at='2026-12-04T01:00:30+00:00',
                  stored_at='2026-12-04T01:00:35+00:00')
    conn.commit()
    out = tmp_path / 'out'
    summary = camera_session_backfill.generate(db_path, uploads, out)
    # 経路が違えばセッションは分かれる。
    assert len(summary['sessions_written']) == 2
    operating = _read_meta(out, '20261204T010000Z_esp32cam-01')
    assert operating['adapter'] == 'esp32cam_high_rate'
    # 運転モード保存は、区間が蓄積に残らないため第3類（C-3 §6）。
    assert operating['clock'] == {'clock_source': 'host', 'time_class': 'estimated',
                                  'capture_time_estimated': True, 'sync': None}
    assert operating['frames']['count_stored'] == 1
    assert camera_session.validate_session_meta(operating) == []


def test_websocket_frames_form_websocket_session(storage, tmp_path: Path) -> None:
    conn, db_path, uploads = storage
    _add_snapshot(conn, uploads, 'a.jpg', sidecar='websocket',
                  captured_at='2026-12-04T01:00:05+00:00',
                  stored_at='2026-12-04T01:00:05+00:00')
    _add_snapshot(conn, uploads, 'b.jpg',
                  captured_at='2026-12-04T01:00:30+00:00',
                  stored_at='2026-12-04T01:00:35+00:00')
    conn.commit()
    out = tmp_path / 'out'
    summary = camera_session_backfill.generate(db_path, uploads, out)
    # 経路が違えばセッションは分かれる。
    assert len(summary['sessions_written']) == 2
    websocket = _read_meta(out, '20261204T010005Z_esp32cam-01')
    assert websocket['adapter'] == 'esp32cam_websocket'
    # WebSocket 経路の保存値は到着時刻であり、撮影時刻は不明（C-3 §4）。
    assert websocket['clock'] == {'clock_source': 'host', 'time_class': 'estimated',
                                  'capture_time_estimated': True, 'sync': None}
    assert websocket['frames']['count_stored'] == 1
    assert websocket['frames']['first_captured_at'] is None
    assert websocket['frames']['last_captured_at'] is None
    # 開始時刻は撮影時刻が得られないため最初の到着時刻から取る。
    assert websocket['started_at'] == '2026-12-04T01:00:05Z'
    assert camera_session.validate_session_meta(websocket) == []


def test_inputs_are_not_modified(storage, tmp_path: Path) -> None:
    conn, db_path, uploads = storage
    _add_snapshot(conn, uploads, 'a.jpg')
    conn.commit()
    conn.close()
    before = _hash_tree(tmp_path / 'uploads')
    db_before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    camera_session_backfill.generate(db_path, uploads, tmp_path / 'out')
    assert _hash_tree(tmp_path / 'uploads') == before
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == db_before


def test_existing_meta_is_not_overwritten(storage, tmp_path: Path) -> None:
    conn, db_path, uploads = storage
    _add_snapshot(conn, uploads, 'a.jpg')
    conn.commit()
    out = tmp_path / 'out'
    first = camera_session_backfill.generate(db_path, uploads, out)
    assert len(first['sessions_written']) == 1
    target = out / 'sessions' / first['sessions_written'][0] / 'meta.json'
    content = target.read_text(encoding='utf-8')
    second = camera_session_backfill.generate(db_path, uploads, out)
    assert second['sessions_written'] == []
    assert second['sessions_skipped_existing'] == first['sessions_written']
    assert target.read_text(encoding='utf-8') == content


def test_dry_run_writes_nothing(storage, tmp_path: Path) -> None:
    conn, db_path, uploads = storage
    _add_snapshot(conn, uploads, 'a.jpg')
    conn.commit()
    out = tmp_path / 'out'
    summary = camera_session_backfill.generate(db_path, uploads, out, dry_run=True)
    assert len(summary['sessions_written']) == 1
    assert not (out / 'sessions').exists()


def test_unattributed_and_missing_sidecar_are_counted(storage, tmp_path: Path) -> None:
    conn, db_path, uploads = storage
    _add_snapshot(conn, uploads, 'a.jpg', sidecar='missing')
    _add_snapshot(conn, uploads, 'b.jpg', camera_id=None,
                  captured_at='2026-12-04T01:05:00+00:00',
                  stored_at='2026-12-04T01:05:05+00:00', sidecar='missing')
    conn.commit()
    summary = camera_session_backfill.generate(db_path, uploads, tmp_path / 'out')
    assert summary['frames_total'] == 1
    assert summary['frames_unattributed'] == 1
    assert summary['sidecars_missing'] == 1
    # サイドカーが無いフレームは、運転モードの印が確認できないため
    # スナップショット経路として扱う。
    assert len(summary['sessions_written']) == 1


def test_profile_reference_is_resolved_when_present(storage, tmp_path: Path) -> None:
    conn, db_path, uploads = storage
    _add_snapshot(conn, uploads, 'a.jpg')
    conn.commit()
    profiles = tmp_path / 'profiles'
    model_dir = profiles / 'esp32cam'
    model_dir.mkdir(parents=True)
    (model_dir / 'default.yaml').write_text(
        '/**:\n  ros__parameters:\n'
        '    profile: {model: esp32cam, unit: default, schema_version: 1, revision: 1}\n',
        encoding='utf-8')
    (model_dir / 'esp32cam-01.yaml').write_text(
        '/**:\n  ros__parameters:\n'
        '    profile: {model: esp32cam, unit: esp32cam-01, schema_version: 1, revision: 1}\n'
        '    installation: {place: test-room}\n',
        encoding='utf-8')
    out = tmp_path / 'out'
    camera_session_backfill.generate(db_path, uploads, out, profiles_dir=profiles)
    meta = _read_meta(out, '20261204T010000Z_esp32cam-01')
    resolved, _ = camera_profile.resolve_files(
        'esp32cam', model_dir / 'default.yaml', model_dir / 'esp32cam-01.yaml')
    assert meta['camera']['profile'] == {
        'model': 'esp32cam', 'unit': 'esp32cam-01',
        'resolved_hash': camera_profile.profile_hash(resolved)}
    assert camera_session.validate_session_meta(meta) == []


def test_same_start_second_across_paths_gets_unique_ids(storage, tmp_path: Path) -> None:
    conn, db_path, uploads = storage
    _add_snapshot(conn, uploads, 'a.jpg', sidecar='operating',
                  captured_at='2026-12-04T01:00:00+00:00',
                  stored_at='2026-12-04T01:00:05+00:00')
    _add_snapshot(conn, uploads, 'b.jpg',
                  captured_at='2026-12-04T01:00:00+00:00',
                  stored_at='2026-12-04T01:00:06+00:00')
    conn.commit()
    out = tmp_path / 'out'
    summary = camera_session_backfill.generate(db_path, uploads, out)
    assert len(summary['sessions_written']) == 2
    assert len(set(summary['sessions_written'])) == 2
    for session_id in summary['sessions_written']:
        meta = _read_meta(out, session_id)
        assert camera_session.validate_session_meta(meta) == []


def test_camera_filter(storage, tmp_path: Path) -> None:
    conn, db_path, uploads = storage
    _add_snapshot(conn, uploads, 'a.jpg')
    _add_snapshot(conn, uploads, 'b.jpg', camera_id='esp32cam-02',
                  captured_at='2026-12-04T01:01:00+00:00',
                  stored_at='2026-12-04T01:01:05+00:00')
    conn.commit()
    summary = camera_session_backfill.generate(
        db_path, uploads, tmp_path / 'out', camera_id='esp32cam-02')
    assert summary['frames_total'] == 1
    assert summary['sessions_written'] == ['20261204T010100Z_esp32cam-02']
