"""カメラ個体プロファイルの解決（docs/design/camera_profiles.md）。

カメラ基盤の設計（§2.4）の形式定義の実装。プロファイルは ROS 2 パラメータ
YAML の形で、層は コード既定値 < 型式既定ファイル < 個体プロファイル の順で
重ねる（後が勝つ）。解決・検証・正規化ダンプ／ハッシュの方式は sim 側の正本
（robots-unity-sim の parameter_profiles、sim2real_drivers/profile.py）に
追随し、カメラ側で独自の方式は作らない。正本との差は、カメラ schema が持つ
真偽値キーのダンプ表記（true/false）だけである。
"""

import hashlib
import math
from pathlib import Path

import yaml

SCHEMA_VERSION = 1

# schema の葉キーとコード既定値（正規化ダンプの並び順を兼ねる）。
# 0 や空文字列は「未指定」を表し、型式既定まで重ねて初めて意味を持つ項目がある
# （解像度・センサ諸元など。docs/design/camera_profiles.md 参照）。
DEFAULTS = {
    'profile.model': '',
    'profile.unit': '',
    'profile.schema_version': 1,
    'profile.revision': 1,
    'sensor.model': '',
    'sensor.pixel_size_um': 0.0,
    'sensor.lens_focal_length_mm': 0.0,
    'imaging.resolution_width_px': 0,
    'imaging.resolution_height_px': 0,
    'imaging.horizontal_fov_deg': 0.0,
    'capture.exposure_mode': 'auto',
    'capture.exposure_value': 0,
    'capture.jpeg_quality': 12,
    'orientation.rotation_deg': 0,
    'orientation.flip_horizontal': False,
    'orientation.flip_vertical': False,
    'intrinsics.calibration_version': 0,
    'intrinsics.fx_px': 0.0,
    'intrinsics.fy_px': 0.0,
    'intrinsics.cx_px': 0.0,
    'intrinsics.cy_px': 0.0,
    'intrinsics.distortion_model': '',
    'intrinsics.distortion_k1': 0.0,
    'intrinsics.distortion_k2': 0.0,
    'intrinsics.distortion_p1': 0.0,
    'intrinsics.distortion_p2': 0.0,
    'intrinsics.distortion_k3': 0.0,
    'installation.place': '',
    'installation.frame_id': '',
    'installation.position_x_m': 0.0,
    'installation.position_y_m': 0.0,
    'installation.position_z_m': 0.0,
    'installation.roll_deg': 0.0,
    'installation.pitch_deg': 0.0,
    'installation.yaw_deg': 0.0,
    'operation.expected_interval_seconds': 0.0,
}

_INT_KEYS = (
    'profile.schema_version',
    'profile.revision',
    'imaging.resolution_width_px',
    'imaging.resolution_height_px',
    'capture.exposure_value',
    'capture.jpeg_quality',
    'orientation.rotation_deg',
    'intrinsics.calibration_version',
)
_STR_KEYS = (
    'profile.model',
    'profile.unit',
    'sensor.model',
    'capture.exposure_mode',
    'intrinsics.distortion_model',
    'installation.place',
    'installation.frame_id',
)
_BOOL_KEYS = ('orientation.flip_horizontal', 'orientation.flip_vertical')


class ProfileError(ValueError):
    """プロファイルの形式・値が不正。"""


def load_file(path):
    """プロファイル YAML を読み、トップレベルの辞書を返す。"""
    with open(path, encoding='utf-8') as f:
        root = yaml.safe_load(f)
    if not isinstance(root, dict):
        raise ProfileError(f'プロファイルの形式が不正です: {path}')
    return root


def parameters_of(root):
    """トップレベルのノード名（/**）の下の ros__parameters を辿る。"""
    for value in root.values():
        if isinstance(value, dict) and isinstance(value.get('ros__parameters'), dict):
            return value['ros__parameters']
    raise ProfileError('ros__parameters が見つかりません（ROS 2 パラメータ YAML の形が必要です）')


def installation_history_of(root):
    """設置変更の履歴（解決の対象外のトップレベル節）を返す。無ければ空リスト。"""
    history = root.get('installation_history')
    if history is None:
        return []
    if not isinstance(history, list):
        raise ProfileError('installation_history はリスト形式が必要です')
    return history


def _flatten(node, prefix, out):
    for key, value in node.items():
        path = f'{prefix}.{key}' if prefix else str(key)
        if isinstance(value, dict):
            _flatten(value, path, out)
        else:
            out[path] = value


def _as_float(key, value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProfileError(f'{key} が有限な数値ではありません: {value!r}')
    value = float(value)
    if not math.isfinite(value):
        raise ProfileError(f'{key} が有限な数値ではありません: {value!r}')
    return value


def _as_int(key, value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProfileError(f'{key} が整数ではありません: {value!r}')
    if isinstance(value, float) and (not math.isfinite(value) or value != int(value)):
        raise ProfileError(f'{key} が整数ではありません: {value!r}')
    return int(value)


def _as_bool(key, value):
    if not isinstance(value, bool):
        raise ProfileError(f'{key} が真偽値ではありません: {value!r}')
    return value


def _apply_layer(resolved, root, warnings):
    params = parameters_of(root)
    flat = {}
    _flatten(params, '', flat)
    # profile 節は必須。各層に model / unit / schema_version の3つが揃っている
    # ことを要求する（正本と同じ要件。欠けた層を下の層の値で補って受理すると、
    # 同じ入力でも読み手によって有効値が変わりうるため）。
    if 'profile.model' not in flat:
        raise ProfileError('profile 節がありません')
    if 'profile.unit' not in flat:
        raise ProfileError('profile.unit がありません')
    if 'profile.schema_version' not in flat:
        raise ProfileError('profile.schema_version がありません')
    for key, value in flat.items():
        if key not in DEFAULTS:
            warnings.append(f'未知のキー {key} は無視します')
            continue
        if key in _STR_KEYS:
            if not isinstance(value, str):
                raise ProfileError(f'{key} が文字列ではありません: {value!r}')
            resolved[key] = value
        elif key in _BOOL_KEYS:
            resolved[key] = _as_bool(key, value)
        elif key in _INT_KEYS:
            resolved[key] = _as_int(key, value)
        else:
            resolved[key] = _as_float(key, value)


def check_identity(resolved, model):
    """profile 節の同一性（model / unit / schema_version）の確認。"""
    if resolved['profile.model'] != model:
        raise ProfileError(f"profile.model が {model} ではありません: {resolved['profile.model']}")
    if not resolved['profile.unit']:
        raise ProfileError('profile.unit がありません')
    if resolved['profile.schema_version'] != SCHEMA_VERSION:
        raise ProfileError(f"未対応の schema_version です: {resolved['profile.schema_version']}"
                           f'（対応は {SCHEMA_VERSION}）')


def validate_resolved(resolved):
    """解決済み有効値の構造検証（形式の整合確認のみ。合否の物差しは設けない）。"""
    def num(key):
        return float(resolved[key])

    def fail(key, what):
        raise ProfileError(f'{key} が {what} ではありません: {resolved[key]!r}')

    for key in DEFAULTS:
        if key not in _STR_KEYS and key not in _BOOL_KEYS and not math.isfinite(num(key)):
            fail(key, '有限な数値')
    if int(resolved['profile.revision']) < 1:
        fail('profile.revision', '1 以上')
    for key in ('sensor.pixel_size_um', 'sensor.lens_focal_length_mm'):
        if num(key) < 0:
            fail(key, '0 以上の有限値')
    # 解像度は幅・高さの組で意味を持つため、片方だけの指定は認めない。
    width = int(resolved['imaging.resolution_width_px'])
    height = int(resolved['imaging.resolution_height_px'])
    if (width > 0) != (height > 0):
        fail('imaging.resolution_width_px/resolution_height_px', '両方 0（未指定）か両方正')
    if width < 0 or height < 0:
        fail('imaging.resolution_width_px', '0 以上の整数')
    if num('imaging.horizontal_fov_deg') != 0 and not 0 < num('imaging.horizontal_fov_deg') < 180:
        fail('imaging.horizontal_fov_deg', '0（未指定）か 0 より大きく 180 未満の有限値')
    if int(resolved['capture.exposure_value']) < 0:
        fail('capture.exposure_value', '0 以上の整数')
    if int(resolved['capture.jpeg_quality']) < 0:
        fail('capture.jpeg_quality', '0 以上の整数')
    if int(resolved['orientation.rotation_deg']) not in (0, 90, 180, 270):
        fail('orientation.rotation_deg', '0 / 90 / 180 / 270 のいずれか')
    if int(resolved['intrinsics.calibration_version']) < 0:
        fail('intrinsics.calibration_version', '0 以上の整数')
    for key in ('intrinsics.fx_px', 'intrinsics.fy_px', 'intrinsics.cx_px', 'intrinsics.cy_px'):
        if num(key) < 0:
            fail(key, '0 以上の有限値')
    # 較正済み（版 1 以上）を名乗る場合は、焦点距離の較正値が要る。
    if int(resolved['intrinsics.calibration_version']) >= 1:
        for key in ('intrinsics.fx_px', 'intrinsics.fy_px'):
            if num(key) <= 0:
                fail(key, '較正済みの場合は正の有限値')
    if num('operation.expected_interval_seconds') < 0:
        fail('operation.expected_interval_seconds', '0 以上の有限値')


def resolve(model, type_root=None, unit_root=None):
    """型式既定と個体プロファイル（どちらも None 可 = その層なし）を
    コード既定値の上に重ねて有効値を確定する。(有効値, 警告) を返す。"""
    resolved = dict(DEFAULTS)
    warnings = []
    for root in (type_root, unit_root):
        if root is not None:
            _apply_layer(resolved, root, warnings)
            check_identity(resolved, model)
    validate_resolved(resolved)
    return resolved, warnings


def resolve_files(model, type_path=None, unit_path=None):
    """ファイルから解決する。ファイル名と profile.unit の対応も確認する:
    型式既定ファイルは unit = default、個体ファイルはファイル名（拡張子を除く）
    が個体識別子と一致すること（1個体1ファイル、ファイル名は個体識別子）。"""
    type_root = load_file(type_path) if type_path is not None else None
    unit_root = load_file(unit_path) if unit_path is not None else None
    if type_root is not None:
        unit = parameters_of(type_root).get('profile', {}).get('unit')
        if unit != 'default':
            raise ProfileError(f'型式既定ファイルの profile.unit は default が必要です: {unit!r}')
    if unit_root is not None:
        unit = parameters_of(unit_root).get('profile', {}).get('unit')
        stem = Path(unit_path).stem
        if unit != stem:
            raise ProfileError(
                f'個体ファイル名と profile.unit が一致しません: file={stem}, unit={unit!r}')
    return resolve(model, type_root, unit_root)


def _format(value):
    """正規化ダンプの値表記。正本（sim 側）と揃える: 文字列はそのまま、
    整数値は小数点なし、それ以外は最短の往復可能な 10 進表記。
    真偽値はカメラ schema の拡張として true/false と表記する。"""
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, str):
        return value
    if isinstance(value, int):
        return str(value)
    value = float(value)
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return repr(value)


def canonical_dump(resolved):
    """解決済み有効値の正規化ダンプ（key=value の行のリスト、schema の並び順）。"""
    return [f'{key}={_format(resolved[key])}' for key in DEFAULTS]


def profile_hash(resolved):
    """解決済みプロファイルの同一性確認用ハッシュ（正規化ダンプの SHA-256 先頭 12 桁）。
    正本（sim 側 parameter_profiles の profile_hash）と同じ計算。"""
    dump = '\n'.join(canonical_dump(resolved))
    return hashlib.sha256(dump.encode('utf-8')).hexdigest()[:12]


def _main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(
        description='カメラ個体プロファイルを解決し、正規化ダンプと解決ハッシュを表示する')
    parser.add_argument('model', help='カメラ型式（例: esp32cam）')
    parser.add_argument('--type', dest='type_path', help='型式既定ファイル')
    parser.add_argument('--unit', dest='unit_path', help='個体プロファイル')
    args = parser.parse_args(argv)
    resolved, warnings = resolve_files(args.model, args.type_path, args.unit_path)
    for warning in warnings:
        print(f'warning: {warning}')
    for line in canonical_dump(resolved):
        print(line)
    print(f'resolved_hash={profile_hash(resolved)}')
    return 0


if __name__ == '__main__':
    raise SystemExit(_main())
