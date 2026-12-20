from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from script import camera_session
from script.camera_session import SessionMetaError

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_PATH = REPO_ROOT / 'docs' / 'design' / 'camera_session.example.json'


def _base_meta() -> dict:
    """第3類（スナップショット経路）の閉じたセッションの最小の正しい meta。"""
    return {
        'format_version': 1,
        'session_id': '20261204T010000Z_patrol',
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
            'missing': {
                'count': 2,
                'intervals': [
                    {'from': '2026-12-04T01:30:00Z', 'to': '2026-12-04T01:31:00Z', 'count': 2},
                ],
            },
        },
    }


def test_example_file_is_valid() -> None:
    meta, warnings = camera_session.load_session_meta(EXAMPLE_PATH)
    assert warnings == []
    assert meta['session_id'] == '20261204T010000Z_example-patrol'
    assert meta['camera']['profile']['resolved_hash'] == '73f38f6b6c42'


def test_base_meta_is_valid() -> None:
    assert camera_session.validate_session_meta(_base_meta()) == []


def test_device_trusted_meta_is_valid() -> None:
    meta = _base_meta()
    meta['adapter'] = 'raspberry_pi'
    meta['clock'] = {
        'clock_source': 'device',
        'time_class': 'device_trusted',
        'capture_time_estimated': False,
        'sync': {
            'method': 'ntp',
            'last_synced_at': '2026-12-04T00:59:00Z',
            'sync_interval_seconds': None,
        },
    }
    assert camera_session.validate_session_meta(meta) == []


def test_offset_measured_meta_is_valid() -> None:
    meta = _base_meta()
    meta['adapter'] = 'esp32cam_high_rate'
    meta['clock'] = {
        'clock_source': 'device',
        'time_class': 'offset_measured',
        'capture_time_estimated': False,
        'sync': {
            'method': 'ping_pong',
            'offset_low_us': -1200,
            'offset_high_us': 3400,
            'sample_lifetime_seconds': 10,
            'drift_ppm': 200,
        },
    }
    assert camera_session.validate_session_meta(meta) == []


def test_open_session_is_valid() -> None:
    meta = _base_meta()
    meta['status'] = 'open'
    meta['ended_at'] = None
    assert camera_session.validate_session_meta(meta) == []


def test_profile_may_be_null() -> None:
    meta = _base_meta()
    meta['camera']['profile'] = None
    assert camera_session.validate_session_meta(meta) == []


def test_missing_top_level_key_is_rejected() -> None:
    meta = _base_meta()
    del meta['frames']
    with pytest.raises(SessionMetaError):
        camera_session.validate_session_meta(meta)


def test_unsupported_format_version_is_rejected() -> None:
    meta = _base_meta()
    meta['format_version'] = 2
    with pytest.raises(SessionMetaError):
        camera_session.validate_session_meta(meta)


def test_session_id_must_match_started_at() -> None:
    meta = _base_meta()
    meta['session_id'] = '20261204T020000Z_patrol'
    with pytest.raises(SessionMetaError):
        camera_session.validate_session_meta(meta)


def test_session_id_name_charset_is_enforced() -> None:
    meta = _base_meta()
    meta['session_id'] = '20261204T010000Z_pat rol'
    with pytest.raises(SessionMetaError):
        camera_session.validate_session_meta(meta)


def test_invalid_device_id_is_rejected() -> None:
    meta = _base_meta()
    meta['camera']['device_id'] = 'bad id!'
    with pytest.raises(SessionMetaError):
        camera_session.validate_session_meta(meta)


def test_invalid_resolved_hash_is_rejected() -> None:
    meta = _base_meta()
    meta['camera']['profile']['resolved_hash'] = '73F38F6B6C42'
    with pytest.raises(SessionMetaError):
        camera_session.validate_session_meta(meta)


def test_closed_session_requires_ended_at() -> None:
    meta = _base_meta()
    meta['ended_at'] = None
    with pytest.raises(SessionMetaError):
        camera_session.validate_session_meta(meta)


def test_open_session_must_not_have_ended_at() -> None:
    meta = _base_meta()
    meta['status'] = 'open'
    with pytest.raises(SessionMetaError):
        camera_session.validate_session_meta(meta)


def test_ended_at_before_started_at_is_rejected() -> None:
    meta = _base_meta()
    meta['ended_at'] = '2026-12-04T00:30:00Z'
    with pytest.raises(SessionMetaError):
        camera_session.validate_session_meta(meta)


def test_timestamp_without_timezone_is_rejected() -> None:
    meta = _base_meta()
    meta['started_at'] = '2026-12-04T01:00:00'
    with pytest.raises(SessionMetaError):
        camera_session.validate_session_meta(meta)


def test_estimated_class_requires_estimated_flag() -> None:
    meta = _base_meta()
    meta['clock']['capture_time_estimated'] = False
    with pytest.raises(SessionMetaError):
        camera_session.validate_session_meta(meta)


def test_estimated_class_must_not_have_sync() -> None:
    meta = _base_meta()
    meta['clock']['sync'] = {'method': 'ntp', 'last_synced_at': None, 'sync_interval_seconds': 3600}
    with pytest.raises(SessionMetaError):
        camera_session.validate_session_meta(meta)


def test_offset_interval_must_not_be_inverted() -> None:
    meta = _base_meta()
    meta['clock'] = {
        'clock_source': 'device',
        'time_class': 'offset_measured',
        'capture_time_estimated': False,
        'sync': {
            'method': 'ping_pong',
            'offset_low_us': 3400,
            'offset_high_us': -1200,
            'sample_lifetime_seconds': 10,
            'drift_ppm': 200,
        },
    }
    with pytest.raises(SessionMetaError):
        camera_session.validate_session_meta(meta)


def test_device_trusted_requires_sync_evidence() -> None:
    meta = _base_meta()
    meta['clock'] = {
        'clock_source': 'device',
        'time_class': 'device_trusted',
        'capture_time_estimated': False,
        'sync': {'method': 'ntp', 'last_synced_at': None, 'sync_interval_seconds': None},
    }
    with pytest.raises(SessionMetaError):
        camera_session.validate_session_meta(meta)


def test_unknown_key_warns_but_passes() -> None:
    meta = _base_meta()
    meta['future_extension'] = {'anything': 1}
    warnings = camera_session.validate_session_meta(meta)
    assert warnings == ['未知のキー future_extension は無視します']


def test_negative_frame_count_is_rejected() -> None:
    meta = _base_meta()
    meta['frames']['count_stored'] = -1
    with pytest.raises(SessionMetaError):
        camera_session.validate_session_meta(meta)


def test_zero_frames_must_not_have_captured_range() -> None:
    meta = _base_meta()
    meta['frames']['count_stored'] = 0
    with pytest.raises(SessionMetaError):
        camera_session.validate_session_meta(meta)


def test_missing_interval_must_not_be_inverted() -> None:
    meta = _base_meta()
    meta['frames']['missing']['intervals'][0]['from'] = '2026-12-04T01:32:00Z'
    with pytest.raises(SessionMetaError):
        camera_session.validate_session_meta(meta)


def test_meta_built_from_current_storage_items_is_valid() -> None:
    """現行蓄積（snapshots 行＋サイドカー）の項目から組み立てた meta が
    形式に合うこと（docs/design/camera_sessions.md の対応表の確認）。"""
    # snapshots 行の形（script/metadata.py の snapshots 表）。
    snapshot_rows = [
        {'filename': 'a.jpg', 'relative_path': 'esp32cam-01/images/a.jpg', 'size': 1024,
         'camera_id': 'esp32cam-01', 'captured_at': '2026-12-04T01:00:00+00:00',
         'stored_at': '2026-12-04T01:00:05+00:00', 'inference_status': 'done',
         'inference_error': None},
        {'filename': 'b.jpg', 'relative_path': 'esp32cam-01/images/b.jpg', 'size': 1024,
         'camera_id': 'esp32cam-01', 'captured_at': '2026-12-04T01:59:30+00:00',
         'stored_at': '2026-12-04T01:59:35+00:00', 'inference_status': 'done',
         'inference_error': None},
    ]
    # サイドカー（.jpg.json）の形（script/storage.py の _write_metadata）。
    sidecar = {'device_id': 'esp32cam-01', 'captured_at': '2026-12-04T01:00:00+00:00'}
    captured = sorted(row['captured_at'] for row in snapshot_rows)
    meta = {
        'format_version': 1,
        'session_id': '20261204T010000Z_patrol',
        'status': 'closed',
        # camera.device_id ← snapshots.camera_id / サイドカー device_id。
        'camera': {'device_id': sidecar['device_id'], 'profile': None},
        'adapter': 'esp32cam_snapshot',
        # started_at / ended_at ← フレーム範囲（captured_at の最小・最大）。
        'started_at': captured[0],
        'ended_at': '2026-12-04T02:00:00+00:00',
        # スナップショット経路は申告値の裏付けが取れないため第3類。
        'clock': {'clock_source': 'device', 'time_class': 'estimated',
                  'capture_time_estimated': True, 'sync': None},
        'frames': {
            # count_stored ← snapshots の件数。
            'count_stored': len(snapshot_rows),
            'count_expected': None,
            'first_captured_at': captured[0],
            'last_captured_at': captured[-1],
            'missing': None,
        },
    }
    assert camera_session.validate_session_meta(meta) == []


def test_load_rejects_non_object_json(tmp_path: Path) -> None:
    path = tmp_path / 'meta.json'
    path.write_text(json.dumps([1, 2, 3]), encoding='utf-8')
    with pytest.raises(SessionMetaError):
        camera_session.load_session_meta(path)


def test_deep_copy_of_example_stays_valid() -> None:
    meta = json.loads(EXAMPLE_PATH.read_text(encoding='utf-8'))
    assert camera_session.validate_session_meta(copy.deepcopy(meta)) == []
