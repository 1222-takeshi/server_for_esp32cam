from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from script import camera_profile
from script.camera_profile import ProfileError

REPO_ROOT = Path(__file__).resolve().parent.parent
PROFILES_DIR = REPO_ROOT / 'profiles' / 'esp32cam'
TYPE_PATH = PROFILES_DIR / 'default.yaml'
UNIT_PATH = PROFILES_DIR / 'example-01.yaml'

# ゴールデン（型式既定のみ／型式既定＋個体例の解決ハッシュ）。
# 値の出典は docs/design/camera_profiles.md のゴールデンの節。
GOLDEN_TYPE_ONLY = '2545355923c7'
GOLDEN_TYPE_AND_UNIT = '73f38f6b6c42'


def _root(parameters: dict) -> dict:
    return {'/**': {'ros__parameters': parameters}}


def _recompute_hash_per_documented_method(resolved: dict) -> str:
    """文書化された正本の方式（docs/design/camera_profiles.md）で独立に再計算する。
    実装の canonical_dump / profile_hash は使わない。"""

    def fmt(value: object) -> str:
        if isinstance(value, bool):
            return 'true' if value else 'false'
        if isinstance(value, str):
            return value
        if isinstance(value, int):
            return str(value)
        number = float(value)
        if number == int(number) and abs(number) < 1e15:
            return str(int(number))
        return repr(number)

    lines = [f'{key}={fmt(resolved[key])}' for key in camera_profile.DEFAULTS]
    return hashlib.sha256('\n'.join(lines).encode('utf-8')).hexdigest()[:12]


def test_type_default_resolves_without_warnings() -> None:
    resolved, warnings = camera_profile.resolve_files('esp32cam', TYPE_PATH)
    assert warnings == []
    assert resolved['profile.unit'] == 'default'
    assert resolved['imaging.resolution_width_px'] == 1600
    assert resolved['imaging.resolution_height_px'] == 1200
    # 型式既定の内部パラメータは公称値（較正版 0 = 未較正）。
    assert resolved['intrinsics.calibration_version'] == 0
    assert resolved['intrinsics.fx_px'] == pytest.approx(1231.9)


def test_individual_layers_over_type_default() -> None:
    resolved, warnings = camera_profile.resolve_files('esp32cam', TYPE_PATH, UNIT_PATH)
    assert warnings == []
    assert resolved['profile.unit'] == 'example-01'
    # 個体で書いた値が勝ち、書いていない値は型式既定から継ぐ。
    assert resolved['orientation.flip_vertical'] is True
    assert resolved['orientation.flip_horizontal'] is False
    assert resolved['installation.place'] == 'example-room'
    assert resolved['operation.expected_interval_seconds'] == pytest.approx(300.0)
    assert resolved['intrinsics.fx_px'] == pytest.approx(1231.9)


def test_resolved_hash_matches_documented_method() -> None:
    for paths in ((TYPE_PATH,), (TYPE_PATH, UNIT_PATH)):
        resolved, _ = camera_profile.resolve_files('esp32cam', *paths)
        assert camera_profile.profile_hash(resolved) == _recompute_hash_per_documented_method(
            resolved
        )


def test_golden_hashes() -> None:
    resolved_type, _ = camera_profile.resolve_files('esp32cam', TYPE_PATH)
    assert camera_profile.profile_hash(resolved_type) == GOLDEN_TYPE_ONLY
    resolved_unit, _ = camera_profile.resolve_files('esp32cam', TYPE_PATH, UNIT_PATH)
    assert camera_profile.profile_hash(resolved_unit) == GOLDEN_TYPE_AND_UNIT


def test_unknown_key_warns_and_is_ignored() -> None:
    root = _root(
        {
            'profile': {'model': 'esp32cam', 'unit': 'default', 'schema_version': 1},
            'imaging': {'resolution_width_px': 640, 'resolution_height_px': 480},
            'future': {'something': 1.0},
        }
    )
    resolved, warnings = camera_profile.resolve('esp32cam', root)
    assert resolved['imaging.resolution_width_px'] == 640
    assert any('future.something' in warning for warning in warnings)


def test_missing_profile_section_is_an_error() -> None:
    root = _root({'imaging': {'resolution_width_px': 640, 'resolution_height_px': 480}})
    with pytest.raises(ProfileError):
        camera_profile.resolve('esp32cam', root)


def test_model_mismatch_is_an_error() -> None:
    root = _root(
        {'profile': {'model': 'othercam', 'unit': 'default', 'schema_version': 1}}
    )
    with pytest.raises(ProfileError):
        camera_profile.resolve('esp32cam', root)


def test_unit_filename_must_match_profile_unit(tmp_path: Path) -> None:
    copied = tmp_path / 'renamed-99.yaml'
    copied.write_text(UNIT_PATH.read_text(encoding='utf-8'), encoding='utf-8')
    with pytest.raises(ProfileError):
        camera_profile.resolve_files('esp32cam', TYPE_PATH, copied)


def test_type_file_must_have_default_unit(tmp_path: Path) -> None:
    copied = tmp_path / 'default.yaml'
    copied.write_text(UNIT_PATH.read_text(encoding='utf-8'), encoding='utf-8')
    with pytest.raises(ProfileError):
        camera_profile.resolve_files('esp32cam', copied)


def test_installation_history_is_read_outside_resolution() -> None:
    root = camera_profile.load_file(UNIT_PATH)
    history = camera_profile.installation_history_of(root)
    assert len(history) == 1
    assert history[0]['revision'] == 1


def test_invalid_rotation_is_an_error() -> None:
    root = _root(
        {
            'profile': {'model': 'esp32cam', 'unit': 'default', 'schema_version': 1},
            'orientation': {'rotation_deg': 45},
        }
    )
    with pytest.raises(ProfileError):
        camera_profile.resolve('esp32cam', root)


def test_calibrated_requires_focal_length() -> None:
    root = _root(
        {
            'profile': {'model': 'esp32cam', 'unit': 'default', 'schema_version': 1},
            'intrinsics': {'calibration_version': 1},
        }
    )
    with pytest.raises(ProfileError):
        camera_profile.resolve('esp32cam', root)
