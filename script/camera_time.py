"""時刻の統一表現への写像（docs/design/camera_time_mapping.md）。

カメラ基盤の設計（§2.3）の「値＋出所＋不確かさ」の統一表現へ、現行経路の
保存値を写す規則の実装。統一表現はフレーム単位の撮影時刻を、類別
（device_trusted = 第1類／offset_measured = 第2類／estimated = 第3類）、
時計源（記録仕様 v1 の clock_source の wall の範囲をデバイス申告かホスト
側かで分けたもの。C-2 のセッション meta と同じ語彙）、推定の印、値
（点または区間）で表す。到着記録は撮影時刻とは別に残し、到着時刻を
撮影時刻へ置換しない。区間で表せる場合は単一値へ丸めない。

本モジュールは写像だけを行い、合否の物差し（合格線）は設けない。
セッション meta（C-2）の clock は、本モジュールの写像結果の要約として
組み立てる（写像規則の文書 §6）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from script.frame_protocol import CameraFrame, ClockSample

# 時刻の類別（設計 §2.3）。device_trusted = 第1類、offset_measured = 第2類、
# estimated = 第3類。C-2 のセッション meta と同じ値。
TIME_CLASSES = ('device_trusted', 'offset_measured', 'estimated')
# 撮影時刻の出所となる時計。C-2 と同じ語彙（device = デバイスの時計、
# host = 集約ホストの時計）。
CLOCK_SOURCES = ('device', 'host')


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat().replace('+00:00', 'Z')


def _require_aware(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None \
            or value.tzinfo.utcoffset(value) is None:
        raise ValueError(f'{name} must be a timezone-aware datetime')
    return value


@dataclass(frozen=True)
class UnifiedCaptureTime:
    """フレーム単位の撮影時刻の統一表現（写像規則の文書 §2）。"""

    time_class: str
    clock_source: str
    capture_time_estimated: bool
    # 点で表せる場合の撮影時刻（第1類・第3類）。第2類では None。
    captured_at: datetime | None
    # 区間で表す場合の撮影時刻の下限・上限（第2類）。単一値へ丸めない。
    captured_low: datetime | None
    captured_high: datetime | None
    # 到着記録。撮影時刻とは別に残し、撮影時刻へ置換しない。
    arrived_at: datetime | None

    def to_dict(self) -> dict:
        interval = None
        if self.captured_low is not None:
            interval = {'low': _iso(self.captured_low),
                        'high': _iso(self.captured_high)}
        return {
            'time_class': self.time_class,
            'clock_source': self.clock_source,
            'capture_time_estimated': self.capture_time_estimated,
            'captured_at': _iso(self.captured_at),
            'captured_interval': interval,
            'arrived_at': _iso(self.arrived_at),
        }


def map_snapshot_time(declared_at: datetime,
                      stored_at: datetime | None) -> UnifiedCaptureTime:
    """スナップショット経路（POST /upload）の保存値の写像（文書 §3）。

    保存値の captured_at はデバイス申告（X-Captured-At）であり、デバイス
    時計は起動時の NTP 同期に依存しサーバ側で裏付けが取れないため第3類。
    申告値をそのまま点の値とし、到着記録は stored_at を別に残す。
    """
    _require_aware(declared_at, 'declared_at')
    if stored_at is not None:
        _require_aware(stored_at, 'stored_at')
    return UnifiedCaptureTime(
        time_class='estimated',
        clock_source='device',
        capture_time_estimated=True,
        captured_at=declared_at,
        captured_low=None,
        captured_high=None,
        arrived_at=stored_at,
    )


def map_websocket_binary_time(stored_captured_at: datetime,
                              stored_at: datetime | None) -> UnifiedCaptureTime:
    """WebSocket バイナリ経路の保存値の写像（文書 §4）。

    この経路は撮影時刻情報を運ばず、保存値の captured_at は到着時刻
    （保存時のホスト時刻）である。したがって保存値は撮影時刻ではなく
    到着記録として写し、撮影時刻は不明（値なし）とする。到着時刻を
    撮影時刻へ置換しないための写像であり、類別は第3類。
    """
    _require_aware(stored_captured_at, 'stored_captured_at')
    if stored_at is not None:
        _require_aware(stored_at, 'stored_at')
    return UnifiedCaptureTime(
        time_class='estimated',
        clock_source='host',
        capture_time_estimated=True,
        captured_at=None,
        captured_low=None,
        captured_high=None,
        arrived_at=stored_at if stored_at is not None else stored_captured_at,
    )


def map_operating_time(stored_captured_at: datetime,
                       stored_at: datetime | None) -> UnifiedCaptureTime:
    """運転モードで保存されたフレームの保存値の写像（文書 §6）。

    保存値の captured_at は、offset 区間から求めた年齢区間の中点による
    推定 UTC であり、サイドカーに capture_time_estimated の印を持つ。
    区間そのものは蓄積に残らないため第2類へは戻せず、第3類として写す。
    """
    _require_aware(stored_captured_at, 'stored_captured_at')
    if stored_at is not None:
        _require_aware(stored_at, 'stored_at')
    return UnifiedCaptureTime(
        time_class='estimated',
        clock_source='host',
        capture_time_estimated=True,
        captured_at=stored_captured_at,
        captured_low=None,
        captured_high=None,
        arrived_at=stored_at,
    )


def map_high_rate_time(frame: CameraFrame, sample: ClockSample,
                       host_received_us: int,
                       host_received_at: datetime) -> UnifiedCaptureTime | None:
    """高レート経路の受信イベントの写像（文書 §5）。

    offset 区間と sample 寿命・レート誤差の仮定から撮影時刻の UTC 区間を
    求め、区間のまま写す（単一値へ丸めない）。有効な sample が無い場合
    （寿命切れ・boot 不一致・確実に未来の撮影）は写像できず None を返す。
    その場合も到着時刻や区間の中点へ置換しない（fail closed）。
    年齢区間の計算は script.frame_protocol の ClockSample.age_bounds_us
    （受信器の正の計算）を使う。
    """
    _require_aware(host_received_at, 'host_received_at')
    bounds = sample.age_bounds_us(frame, host_received_us)
    if bounds is None:
        return None
    age_low_us, age_high_us = bounds
    return UnifiedCaptureTime(
        time_class='offset_measured',
        clock_source='host',
        capture_time_estimated=False,
        captured_at=None,
        captured_low=host_received_at - timedelta(microseconds=age_high_us),
        captured_high=host_received_at - timedelta(microseconds=age_low_us),
        arrived_at=host_received_at,
    )


def map_device_trusted_time(declared_at: datetime,
                            stored_at: datetime | None) -> UnifiedCaptureTime:
    """第1類の写像（文書 §7）。NTP 同期が前提にできる端末（段階1以降の
    Pi・Jetson）向けで、現行経路にこの写像を使うものはない。デバイスの
    申告時刻を点の値として採用し、同期状態はセッション meta の
    clock.sync に併記する（C-2）。
    """
    _require_aware(declared_at, 'declared_at')
    if stored_at is not None:
        _require_aware(stored_at, 'stored_at')
    return UnifiedCaptureTime(
        time_class='device_trusted',
        clock_source='device',
        capture_time_estimated=False,
        captured_at=declared_at,
        captured_low=None,
        captured_high=None,
        arrived_at=stored_at,
    )
