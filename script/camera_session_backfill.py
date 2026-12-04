"""セッション meta の後付け生成（docs/design/camera_session_backfill.md）。

カメラ基盤の段階0 の作業 C-4 に対応する。既存蓄積（現行サーバの SQLite と
サイドカー）から、セッション meta（C-2 の形式）を読み取り専用で生成する。
既存蓄積は書き換えず、生成先は蓄積の外に取る。現行サーバの運転は止めない
（DB は読み取り専用で開き、蓄積側へは一切書き込まない）。

セッションの区切りは現行蓄積には無いため、本モジュールが生成時に定める
（C-2 §9）：カメラと取り込み経路ごとに、到着時刻（stored_at）の間隔が
閾値を超えた所で区切る。時刻の類別は C-3 の写像規則に従い、セッション
meta の clock はその要約として組み立てる（C-3 §8）。

本モジュールは生成と形式の整合確認だけを行い、合否の物差し（合格線）は
設けない。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from script import camera_profile, camera_session
from script.camera_time import (
    UnifiedCaptureTime,
    map_operating_time,
    map_snapshot_time,
    map_websocket_binary_time,
)

# セッション区切りの既定値。1台のカメラの「連続した撮影期間」を、1時間の
# 無受信で区切る（文書 §3）。撮影の実態に合わせて CLI で変更できる。
DEFAULT_GAP_THRESHOLD_SECONDS = 3600.0

# 経路の判別（文書 §2）。蓄積から判別できるのは、運転モード保存の印
# （サイドカーの operating_frame）と、WebSocket バイナリ経路の印
# （サイドカーの websocket_frame。段階1 S1-3 で保存時に付ける）である。
# どちらの印も無いフレームはスナップショット経路として扱う（印が付く
# 前の既存蓄積に含まれる WebSocket 経路分は判別できない。文書 §2）。
_PATH_SNAPSHOT = 'snapshot'
_PATH_OPERATING = 'operating'
_PATH_WEBSOCKET = 'websocket'
_ADAPTER_BY_PATH = {
    _PATH_SNAPSHOT: 'esp32cam_snapshot',
    _PATH_OPERATING: 'esp32cam_high_rate',
    _PATH_WEBSOCKET: 'esp32cam_websocket',
}


@dataclass(frozen=True)
class Frame:
    """蓄積側の1フレーム（snapshots 行＋サイドカー）と、その写像。"""

    filename: str
    relative_path: str
    camera_id: str
    stored_at: datetime
    # C-3 の写像結果。撮影時刻の値が蓄積に無い場合は None。
    mapped: UnifiedCaptureTime | None
    # 取り込み経路の判別（_PATH_SNAPSHOT / _PATH_OPERATING / _PATH_WEBSOCKET）。
    path: str
    # サイドカーが読めなかった（無い・壊れている）フレームの印。
    sidecar_missing: bool


def _parse_time(value):
    """蓄積側の ISO 8601 文字列を UTC の aware datetime にする。"""
    if value is None:
        return None
    text = value[:-1] + '+00:00' if value.endswith(('Z', 'z')) else value
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError(f'タイムゾーンのない時刻は蓄積の前提に反します: {value!r}')
    return parsed.astimezone(timezone.utc)


def _iso(value):
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def _read_sidecar(uploads_dir, relative_path):
    """画像のサイドカー（<ファイル名>.json）を読む。読めなければ None。"""
    path = uploads_dir / (relative_path + '.json')
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _classify(sidecar):
    """サイドカーから取り込み経路を判別する（文書 §2）。

    運転モードで保存されたフレームは、サイドカーに operating_frame
    （capture_time_estimated の印を含む）を持つ。WebSocket バイナリ
    経路で保存されたフレームは、サイドカーに websocket_frame を持つ
    （段階1 S1-3 で保存時に付ける印）。それ以外はスナップショット
    経路（POST /upload）として扱う。印が付く前の既存蓄積では
    WebSocket バイナリ経路の保存値はスナップショット経路と区別
    できないため、その分のフレームはスナップショット経路に寄せる
    （文書 §2 の制限）。
    """
    if sidecar is not None and isinstance(sidecar.get('operating_frame'), dict):
        return _PATH_OPERATING
    if sidecar is not None and isinstance(sidecar.get('websocket_frame'), dict):
        return _PATH_WEBSOCKET
    return _PATH_SNAPSHOT


def _map_frame(captured_at, stored_at, path):
    """保存値を C-3 の写像で統一表現にする。撮影時刻が無ければ None。"""
    if captured_at is None:
        return None
    if path == _PATH_OPERATING:
        return map_operating_time(captured_at, stored_at)
    if path == _PATH_WEBSOCKET:
        return map_websocket_binary_time(captured_at, stored_at)
    return map_snapshot_time(captured_at, stored_at)


def load_frames(db_path, uploads_dir, camera_id=None):
    """SQLite（読み取り専用）とサイドカーからフレーム列を読む。

    (フレームのリスト, 帰属できない行数) を返す。camera_id が NULL の行は
    どのセッションにも帰属できないため、欠落として数えて返す（黙って
    落とさない）。DB は mode=ro で開き、既存蓄積へは書き込まない。
    """
    uploads_dir = Path(uploads_dir)
    uri = 'file:' + quote(str(db_path)) + '?mode=ro'
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        if camera_id is None:
            rows = conn.execute(
                'SELECT filename, relative_path, camera_id, captured_at, stored_at'
                ' FROM snapshots ORDER BY stored_at, id').fetchall()
        else:
            rows = conn.execute(
                'SELECT filename, relative_path, camera_id, captured_at, stored_at'
                ' FROM snapshots WHERE camera_id = ? ORDER BY stored_at, id',
                (camera_id,)).fetchall()
    finally:
        conn.close()
    frames = []
    unattributed = 0
    for row in rows:
        if row['camera_id'] is None:
            unattributed += 1
            continue
        sidecar = _read_sidecar(uploads_dir, row['relative_path'])
        path = _classify(sidecar)
        captured_at = _parse_time(row['captured_at'])
        stored_at = _parse_time(row['stored_at'])
        frames.append(Frame(
            filename=row['filename'],
            relative_path=row['relative_path'],
            camera_id=row['camera_id'],
            stored_at=stored_at,
            mapped=_map_frame(captured_at, stored_at, path),
            path=path,
            sidecar_missing=sidecar is None,
        ))
    return frames, unattributed


def segment_sessions(frames, gap_threshold_seconds=DEFAULT_GAP_THRESHOLD_SECONDS):
    """フレーム列を (camera_id, 経路) ごとにセッションへ区切る（文書 §3）。

    到着時刻（stored_at）の昇順に並べ、直前のフレームからの間隔が閾値を
    超えた所で新しいセッションにする（間隔が閾値ちょうどの場合は同じ
    セッション）。{(camera_id, adapter): [セッション（フレームのリスト）, ...]}
    を返す。
    """
    groups = {}
    for frame in frames:
        groups.setdefault((frame.camera_id, frame.path), []).append(frame)
    result = {}
    for (device_id, path), group in sorted(groups.items()):
        ordered = sorted(group, key=lambda f: (f.stored_at, f.filename))
        sessions = [[ordered[0]]]
        for frame in ordered[1:]:
            gap = (frame.stored_at - sessions[-1][-1].stored_at).total_seconds()
            if gap > gap_threshold_seconds:
                sessions.append([frame])
            else:
                sessions[-1].append(frame)
        result[(device_id, _ADAPTER_BY_PATH[path])] = sessions
    return result


def _profile_ref(profiles_dir, device_id, warnings):
    """個体プロファイルが用意されている蓄積では、その参照を返す。

    profiles/<型式>/<個体識別子>.yaml が一意にあれば、C-1 の解決で
    resolved_hash を求める。用意がなければ None（C-2 §9）。
    """
    if profiles_dir is None:
        return None
    matches = sorted(Path(profiles_dir).glob(f'*/{device_id}.yaml'))
    if not matches:
        return None
    if len(matches) > 1:
        warnings.append(
            f'個体プロファイルが複数の型式にあります（{device_id}）。参照は null にします')
        return None
    unit_path = matches[0]
    model = unit_path.parent.name
    type_path = unit_path.parent / 'default.yaml'
    resolved, profile_warnings = camera_profile.resolve_files(
        model, type_path if type_path.is_file() else None, unit_path)
    warnings.extend(profile_warnings)
    return {'model': model, 'unit': device_id,
            'resolved_hash': camera_profile.profile_hash(resolved)}


def build_session_meta(device_id, adapter, frames, profile):
    """1セッション分の meta を組み立てる（C-2 §9 の対応、C-3 §8 の要約）。"""
    captured_values = [f.mapped.captured_at for f in frames
                       if f.mapped is not None and f.mapped.captured_at is not None]
    first_captured = min(captured_values) if captured_values else None
    last_captured = max(captured_values) if captured_values else None
    # started_at は撮影時刻の最小値から取る（C-2 §9）。撮影時刻が1件も
    # 得られないセッションでは、最初の到着時刻を開始時刻とする。
    started_at = first_captured if first_captured is not None else frames[0].stored_at
    # ended_at は到着時刻の最大値から取る（C-2 §9）。デバイス時計のずれで
    # started_at を下回る場合は、最後の撮影時刻を下限とする（セッションは
    # 最後の撮影時点までは続いているため）。
    ended_at = max(f.stored_at for f in frames)
    if last_captured is not None and ended_at < last_captured:
        ended_at = last_captured
    # 経路の写像（C-3）から clock の要約を取る。後付け生成の対象経路は
    # いずれも第3類であり、sync は持たない（C-3 §8）。
    sample = next((f.mapped for f in frames if f.mapped is not None), None)
    if sample is not None:
        clock = {'clock_source': sample.clock_source,
                 'time_class': sample.time_class,
                 'capture_time_estimated': sample.capture_time_estimated,
                 'sync': None}
    else:
        clock = {'clock_source': 'host' if adapter in ('esp32cam_high_rate', 'esp32cam_websocket') else 'device',
                 'time_class': 'estimated',
                 'capture_time_estimated': True,
                 'sync': None}
    basic = started_at.strftime('%Y%m%dT%H%M%SZ')
    meta = {
        'format_version': camera_session.FORMAT_VERSION,
        'session_id': f'{basic}_{device_id}',
        'status': 'closed',
        'camera': {'device_id': device_id, 'profile': profile},
        'adapter': adapter,
        # 期待撮影間隔は蓄積側では health 側の運用値であり、撮影の予定
        # としては定まらないため、期待数と欠損は未評価（null）とする
        # （文書 §5）。
        'frames': {'count_stored': len(frames),
                   'count_expected': None,
                   'first_captured_at': _iso(first_captured),
                   'last_captured_at': _iso(last_captured),
                   'missing': None},
        'started_at': _iso(started_at),
        'ended_at': _iso(ended_at),
        'clock': clock,
    }
    return meta


def generate(db_path, uploads_dir, out_dir, camera_id=None,
             gap_threshold_seconds=DEFAULT_GAP_THRESHOLD_SECONDS,
             profiles_dir=None, dry_run=False):
    """既存蓄積からセッション meta を生成し、要約を返す。

    生成先は <out_dir>/sessions/<session_id>/meta.json（C-2 §2 の標準の
    置き場）。閉じたセッションの meta は上書きしない（C-2 §7）：既に
    ある場合は生成を省き、要約の skipped に数える。
    """
    frames, unattributed = load_frames(db_path, uploads_dir, camera_id)
    warnings = []
    profiles = {}
    grouped = segment_sessions(frames, gap_threshold_seconds)
    sessions_dir = Path(out_dir) / 'sessions'
    written = []
    skipped = []
    used_ids = set()
    for (device_id, adapter), sessions in grouped.items():
        if device_id not in profiles:
            profiles[device_id] = _profile_ref(profiles_dir, device_id, warnings)
        for session_frames in sessions:
            meta = build_session_meta(device_id, adapter, session_frames,
                                      profiles[device_id])
            # 同じカメラ・同じ開始秒のセッションが経路違いで重なる場合は、
            # 名前に連番を付けて一意にする（決定的な並び順で付ける）。
            base_id = meta['session_id']
            suffix = 2
            while meta['session_id'] in used_ids:
                meta['session_id'] = f'{base_id}-{suffix}'
                suffix += 1
            used_ids.add(meta['session_id'])
            meta_warnings = camera_session.validate_session_meta(meta)
            warnings.extend(meta_warnings)
            target = sessions_dir / meta['session_id'] / 'meta.json'
            if target.exists():
                skipped.append(meta['session_id'])
                continue
            if not dry_run:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(
                    json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True) + '\n',
                    encoding='utf-8')
            written.append(meta['session_id'])
    summary = {
        'frames_total': len(frames),
        'frames_unattributed': unattributed,
        'sidecars_missing': sum(1 for f in frames if f.sidecar_missing),
        'sessions_written': written,
        'sessions_skipped_existing': skipped,
        'warnings': warnings,
    }
    return summary


def _main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(
        description='既存蓄積（SQLite＋サイドカー）からセッション meta を'
                    '読み取り専用で後付け生成する')
    parser.add_argument('--db', required=True, help='現行サーバの SQLite ファイル')
    parser.add_argument('--uploads', required=True, help='現行サーバの蓄積ルート（uploads）')
    parser.add_argument('--out', required=True,
                        help='生成先のルート（蓄積の外。<out>/sessions/ 配下に書く）')
    parser.add_argument('--camera', help='対象カメラの個体識別子（省略時は全カメラ）')
    parser.add_argument('--gap-threshold-seconds', type=float,
                        default=DEFAULT_GAP_THRESHOLD_SECONDS,
                        help='セッションを区切る無受信の間隔 [秒]（既定 3600）')
    parser.add_argument('--profiles-dir',
                        help='個体プロファイルの置き場（profiles/。省略時は参照なし）')
    parser.add_argument('--dry-run', action='store_true',
                        help='生成先へ書かず、要約だけを表示する')
    args = parser.parse_args(argv)
    summary = generate(args.db, args.uploads, args.out,
                       camera_id=args.camera,
                       gap_threshold_seconds=args.gap_threshold_seconds,
                       profiles_dir=args.profiles_dir,
                       dry_run=args.dry_run)
    for warning in summary['warnings']:
        print(f'warning: {warning}')
    for session_id in summary['sessions_written']:
        print(f'written: {session_id}')
    for session_id in summary['sessions_skipped_existing']:
        print(f'skipped (already exists): {session_id}')
    print(f"frames_total={summary['frames_total']}")
    print(f"frames_unattributed={summary['frames_unattributed']}")
    print(f"sidecars_missing={summary['sidecars_missing']}")
    print(f"sessions_written={len(summary['sessions_written'])}")
    print(f"sessions_skipped_existing={len(summary['sessions_skipped_existing'])}")
    return 0


if __name__ == '__main__':
    raise SystemExit(_main())
