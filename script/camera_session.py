"""セッション meta の形式検証（docs/design/camera_sessions.md）。

カメラ基盤の設計（§2.5）の形式定義の実装。セッション meta は JSON 文書で、
カメラ個体参照（個体 ID と個体プロファイルの解決ハッシュ。C-1 の形式）、
時刻の類別（設計 §2.3 の3類）、開始・終了時刻、フレーム総数と欠損の記録、
取り込み経路（アダプタ種別）、形式の版を持つ。本モジュールは形式の整合確認
だけを行い、合否の物差し（合格線）は設けない。
"""

import json
import math
import re
from datetime import datetime, timezone

from script.validation import is_valid_camera_id

FORMAT_VERSION = 1

# 取り込み経路（アダプタ種別）。設計 §2.2 の表に対応する。
ADAPTERS = (
    'esp32cam_snapshot',
    'esp32cam_high_rate',
    'esp32cam_websocket',
    'raspberry_pi',
    'jetson',
    'file_import',
)
STATUSES = ('open', 'closed')
# 撮影時刻の出所となる時計。カメラ側の蓄積は実時間（wall）系であり、
# 記録仕様 v1 の clock_source（sim / replay / wall）のうち wall に相当する
# 範囲だけを、デバイス申告かホスト側かで分けて持つ（文書 §5）。
CLOCK_SOURCES = ('device', 'host')
# 時刻の類別（設計 §2.3）。device_trusted = 第1類、offset_measured = 第2類、
# estimated = 第3類。
TIME_CLASSES = ('device_trusted', 'offset_measured', 'estimated')

_TOP_KEYS = frozenset({
    'format_version', 'session_id', 'status', 'camera', 'adapter',
    'started_at', 'ended_at', 'clock', 'frames',
})
_CAMERA_KEYS = frozenset({'device_id', 'profile'})
_PROFILE_KEYS = frozenset({'model', 'unit', 'resolved_hash'})
_CLOCK_KEYS = frozenset({'clock_source', 'time_class', 'capture_time_estimated', 'sync'})
_SYNC_KEYS = {
    'ntp': frozenset({'method', 'last_synced_at', 'sync_interval_seconds'}),
    'ping_pong': frozenset({'method', 'offset_low_us', 'offset_high_us',
                            'sample_lifetime_seconds', 'drift_ppm'}),
}
_FRAMES_KEYS = frozenset({'count_stored', 'count_expected', 'first_captured_at',
                          'last_captured_at', 'missing'})
_MISSING_KEYS = frozenset({'count', 'intervals'})
_INTERVAL_KEYS = frozenset({'from', 'to', 'count'})

# C-1 の解決ハッシュ（正規化ダンプの SHA-256 先頭12桁、16進小文字）。
_RESOLVED_HASH_RE = re.compile(r'[0-9a-f]{12}')
# セッション名は個体識別子と同じ文字種に寄せる（パスの部品になるため）。
_SESSION_NAME_RE = re.compile(r'[A-Za-z0-9_-]{1,128}')


class SessionMetaError(ValueError):
    """セッション meta の形式・値が不正。"""


def _warn_unknown(obj, known, prefix, warnings):
    for key in obj:
        if key not in known:
            warnings.append(f'未知のキー {prefix + key} は無視します')


def _require_keys(obj, keys, prefix):
    for key in sorted(keys):
        if key not in obj:
            raise SessionMetaError(f'必須キーがありません: {prefix + key}')


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_positive_number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def _parse_time(key, value):
    if not isinstance(value, str):
        raise SessionMetaError(f'{key} が文字列ではありません: {value!r}')
    text = value[:-1] + '+00:00' if value.endswith(('Z', 'z')) else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise SessionMetaError(f'{key} が ISO 8601 形式ではありません: {value!r}') from None
    if parsed.tzinfo is None:
        raise SessionMetaError(f'{key} にタイムゾーンがありません: {value!r}')
    return parsed


def _check_session_id(session_id, started_at):
    if not isinstance(session_id, str):
        raise SessionMetaError(f'session_id が文字列ではありません: {session_id!r}')
    basic = started_at.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    prefix = basic + '_'
    if not session_id.startswith(prefix):
        raise SessionMetaError(
            f'session_id が開始時刻（UTC）の基本形式＋セッション名になっていません: {session_id!r}')
    name = session_id[len(prefix):]
    if _SESSION_NAME_RE.fullmatch(name) is None:
        raise SessionMetaError(f'session_id のセッション名が不正です: {session_id!r}')


def _validate_camera(camera, warnings):
    if not isinstance(camera, dict):
        raise SessionMetaError('camera がオブジェクトではありません')
    _warn_unknown(camera, _CAMERA_KEYS, 'camera.', warnings)
    _require_keys(camera, _CAMERA_KEYS, 'camera.')
    device_id = camera['device_id']
    if not isinstance(device_id, str) or not is_valid_camera_id(device_id):
        raise SessionMetaError(f'camera.device_id が個体識別子の規則に合いません: {device_id!r}')
    profile = camera['profile']
    if profile is None:
        return
    if not isinstance(profile, dict):
        raise SessionMetaError('camera.profile がオブジェクトではありません')
    _warn_unknown(profile, _PROFILE_KEYS, 'camera.profile.', warnings)
    _require_keys(profile, _PROFILE_KEYS, 'camera.profile.')
    if not isinstance(profile['model'], str) or not profile['model']:
        raise SessionMetaError(f"camera.profile.model が空です: {profile['model']!r}")
    unit = profile['unit']
    if not isinstance(unit, str) or not is_valid_camera_id(unit):
        raise SessionMetaError(f'camera.profile.unit が個体識別子の規則に合いません: {unit!r}')
    resolved_hash = profile['resolved_hash']
    if not isinstance(resolved_hash, str) or _RESOLVED_HASH_RE.fullmatch(resolved_hash) is None:
        raise SessionMetaError(
            f'camera.profile.resolved_hash が解決ハッシュの形式（SHA-256 先頭12桁）'
            f'ではありません: {resolved_hash!r}')


def _validate_sync_ntp(sync, warnings):
    _warn_unknown(sync, _SYNC_KEYS['ntp'], 'clock.sync.', warnings)
    _require_keys(sync, _SYNC_KEYS['ntp'], 'clock.sync.')
    last_synced_at = sync['last_synced_at']
    interval = sync['sync_interval_seconds']
    if last_synced_at is None and interval is None:
        raise SessionMetaError(
            'clock.sync（ntp）は last_synced_at と sync_interval_seconds の'
            '少なくとも一方を持ちます')
    if last_synced_at is not None:
        _parse_time('clock.sync.last_synced_at', last_synced_at)
    if interval is not None and not _is_positive_number(interval):
        raise SessionMetaError(
            f'clock.sync.sync_interval_seconds が正の数値ではありません: {interval!r}')


def _validate_sync_ping_pong(sync, warnings):
    _warn_unknown(sync, _SYNC_KEYS['ping_pong'], 'clock.sync.', warnings)
    _require_keys(sync, _SYNC_KEYS['ping_pong'], 'clock.sync.')
    low = sync['offset_low_us']
    high = sync['offset_high_us']
    for key, value in (('offset_low_us', low), ('offset_high_us', high)):
        if not _is_int(value):
            raise SessionMetaError(f'clock.sync.{key} が整数ではありません: {value!r}')
    if low > high:
        raise SessionMetaError(
            f'clock.sync の offset 区間が逆転しています: [{low}, {high}]')
    for key in ('sample_lifetime_seconds', 'drift_ppm'):
        value = sync[key]
        if value is not None and not _is_positive_number(value):
            raise SessionMetaError(f'clock.sync.{key} が正の数値ではありません: {value!r}')


def _validate_clock(clock, warnings):
    if not isinstance(clock, dict):
        raise SessionMetaError('clock がオブジェクトではありません')
    _warn_unknown(clock, _CLOCK_KEYS, 'clock.', warnings)
    _require_keys(clock, _CLOCK_KEYS, 'clock.')
    if clock['clock_source'] not in CLOCK_SOURCES:
        raise SessionMetaError(f"clock.clock_source が不正です: {clock['clock_source']!r}")
    time_class = clock['time_class']
    if time_class not in TIME_CLASSES:
        raise SessionMetaError(f'clock.time_class が不正です: {time_class!r}')
    estimated = clock['capture_time_estimated']
    if not isinstance(estimated, bool):
        raise SessionMetaError(f'clock.capture_time_estimated が真偽値ではありません: {estimated!r}')
    sync = clock['sync']
    if time_class == 'estimated':
        # 第3類は申告値の裏付けが取れない類別であり、同期の材料は持たない。
        # 推定であることは capture_time_estimated で区別する（設計 §2.3）。
        if estimated is not True:
            raise SessionMetaError(
                'clock.time_class が estimated（第3類）の場合は '
                'capture_time_estimated が true である必要があります')
        if sync is not None:
            raise SessionMetaError('clock.time_class が estimated（第3類）の場合は sync は null です')
        return
    if estimated is not False:
        raise SessionMetaError(
            'clock.capture_time_estimated は第3類（estimated）でのみ true にします')
    if not isinstance(sync, dict):
        raise SessionMetaError('第1類・第2類では clock.sync が必要です')
    if time_class == 'device_trusted':
        if sync.get('method') != 'ntp':
            raise SessionMetaError(
                f"clock.time_class が device_trusted（第1類）の場合、sync.method は ntp です: "
                f"{sync.get('method')!r}")
        _validate_sync_ntp(sync, warnings)
    else:
        if sync.get('method') != 'ping_pong':
            raise SessionMetaError(
                f"clock.time_class が offset_measured（第2類）の場合、sync.method は ping_pong です: "
                f"{sync.get('method')!r}")
        _validate_sync_ping_pong(sync, warnings)


def _validate_missing(missing, warnings):
    if missing is None:
        return
    if not isinstance(missing, dict):
        raise SessionMetaError('frames.missing がオブジェクトではありません')
    _warn_unknown(missing, _MISSING_KEYS, 'frames.missing.', warnings)
    _require_keys(missing, _MISSING_KEYS, 'frames.missing.')
    count = missing['count']
    if not _is_int(count) or count < 0:
        raise SessionMetaError(f'frames.missing.count が 0 以上の整数ではありません: {count!r}')
    intervals = missing['intervals']
    if not isinstance(intervals, list):
        raise SessionMetaError('frames.missing.intervals がリストではありません')
    for index, interval in enumerate(intervals):
        prefix = f'frames.missing.intervals[{index}]'
        if not isinstance(interval, dict):
            raise SessionMetaError(f'{prefix} がオブジェクトではありません')
        _warn_unknown(interval, _INTERVAL_KEYS, prefix + '.', warnings)
        _require_keys(interval, _INTERVAL_KEYS, prefix + '.')
        start = _parse_time(prefix + '.from', interval['from'])
        end = _parse_time(prefix + '.to', interval['to'])
        if start > end:
            raise SessionMetaError(f'{prefix} の区間が逆転しています')
        count = interval['count']
        if count is not None and (not _is_int(count) or count < 0):
            raise SessionMetaError(f'{prefix}.count が 0 以上の整数または null ではありません: {count!r}')


def _validate_frames(frames, warnings):
    if not isinstance(frames, dict):
        raise SessionMetaError('frames がオブジェクトではありません')
    _warn_unknown(frames, _FRAMES_KEYS, 'frames.', warnings)
    _require_keys(frames, _FRAMES_KEYS, 'frames.')
    count_stored = frames['count_stored']
    if not _is_int(count_stored) or count_stored < 0:
        raise SessionMetaError(f'frames.count_stored が 0 以上の整数ではありません: {count_stored!r}')
    count_expected = frames['count_expected']
    if count_expected is not None and (not _is_int(count_expected) or count_expected < 0):
        raise SessionMetaError(
            f'frames.count_expected が 0 以上の整数または null ではありません: {count_expected!r}')
    first = frames['first_captured_at']
    last = frames['last_captured_at']
    first = _parse_time('frames.first_captured_at', first) if first is not None else None
    last = _parse_time('frames.last_captured_at', last) if last is not None else None
    if count_stored == 0 and (first is not None or last is not None):
        raise SessionMetaError('フレームが 0 件の場合は first/last_captured_at は null です')
    if first is not None and last is not None and first > last:
        raise SessionMetaError('frames の撮影時刻の範囲が逆転しています')
    _validate_missing(frames['missing'], warnings)


def validate_session_meta(meta):
    """セッション meta の形式を検証する。警告（未知のキー）のリストを返す。

    形式の整合確認のみで、合否の物差し（合格線）は設けない。
    """
    if not isinstance(meta, dict):
        raise SessionMetaError('セッション meta は JSON オブジェクトが必要です')
    warnings = []
    _require_keys(meta, _TOP_KEYS, '')
    _warn_unknown(meta, _TOP_KEYS, '', warnings)
    if not _is_int(meta['format_version']) or meta['format_version'] != FORMAT_VERSION:
        raise SessionMetaError(
            f"未対応の format_version です: {meta['format_version']!r}（対応は {FORMAT_VERSION}）")
    if meta['status'] not in STATUSES:
        raise SessionMetaError(f"status が不正です: {meta['status']!r}")
    if meta['adapter'] not in ADAPTERS:
        raise SessionMetaError(f"adapter が不正です: {meta['adapter']!r}")
    started_at = _parse_time('started_at', meta['started_at'])
    ended_at = meta['ended_at']
    if meta['status'] == 'closed':
        if ended_at is None:
            raise SessionMetaError('閉じたセッション（status = closed）では ended_at が必要です')
        if _parse_time('ended_at', ended_at) < started_at:
            raise SessionMetaError('ended_at が started_at より前です')
    elif ended_at is not None:
        raise SessionMetaError('進行中（status = open）のセッションでは ended_at は null です')
    _check_session_id(meta['session_id'], started_at)
    _validate_camera(meta['camera'], warnings)
    _validate_clock(meta['clock'], warnings)
    _validate_frames(meta['frames'], warnings)
    return warnings


def load_session_meta(path):
    """セッション meta の JSON ファイルを読み、(meta, 警告) を返す。"""
    with open(path, encoding='utf-8') as f:
        meta = json.load(f)
    warnings = validate_session_meta(meta)
    return meta, warnings


def _main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(
        description='セッション meta の形式を検証し、要約を表示する')
    parser.add_argument('path', help='セッション meta の JSON ファイル')
    args = parser.parse_args(argv)
    meta, warnings = load_session_meta(args.path)
    for warning in warnings:
        print(f'warning: {warning}')
    print(f"session_id={meta['session_id']}")
    print(f"status={meta['status']}")
    print(f"adapter={meta['adapter']}")
    print(f"device_id={meta['camera']['device_id']}")
    print(f"frames_stored={meta['frames']['count_stored']}")
    return 0


if __name__ == '__main__':
    raise SystemExit(_main())
