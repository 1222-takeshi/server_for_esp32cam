from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from script import camera_time
from script.frame_protocol import CameraFrame, ClockSample

UTC = timezone.utc


def test_snapshot_maps_to_estimated_with_declared_value() -> None:
    declared = datetime(2026, 12, 4, 1, 0, 0, tzinfo=UTC)
    stored = datetime(2026, 12, 4, 1, 0, 5, tzinfo=UTC)
    result = camera_time.map_snapshot_time(declared, stored)
    assert result.time_class == 'estimated'
    assert result.clock_source == 'device'
    assert result.capture_time_estimated is True
    # 申告値をそのまま点の値とし、到着時刻へ置換しない。
    assert result.captured_at == declared
    assert result.captured_low is None and result.captured_high is None
    assert result.arrived_at == stored


def test_websocket_binary_maps_stored_value_to_arrival_only() -> None:
    # この経路の保存値 captured_at は到着時刻であり、撮影時刻ではない。
    stored_captured = datetime(2026, 12, 4, 1, 0, 5, tzinfo=UTC)
    stored = datetime(2026, 12, 4, 1, 0, 5, 2000, tzinfo=UTC)
    result = camera_time.map_websocket_binary_time(stored_captured, stored)
    assert result.time_class == 'estimated'
    assert result.clock_source == 'host'
    assert result.capture_time_estimated is True
    # 到着時刻を撮影時刻へ置換しない: 撮影時刻は不明（値なし）。
    assert result.captured_at is None
    assert result.captured_low is None and result.captured_high is None
    assert result.arrived_at == stored
    # stored_at が無い蓄積では、保存値そのものが到着記録になる。
    result = camera_time.map_websocket_binary_time(stored_captured, None)
    assert result.arrived_at == stored_captured
    assert result.captured_at is None


def test_operating_maps_to_estimated_with_stored_value() -> None:
    stored_captured = datetime(2026, 12, 4, 1, 0, 0, 500000, tzinfo=UTC)
    stored = datetime(2026, 12, 4, 1, 0, 1, tzinfo=UTC)
    result = camera_time.map_operating_time(stored_captured, stored)
    assert result.time_class == 'estimated'
    assert result.clock_source == 'host'
    assert result.capture_time_estimated is True
    # 中点推定の保存値を推定として写す（第2類の区間へは戻さない）。
    assert result.captured_at == stored_captured
    assert result.captured_low is None and result.captured_high is None
    assert result.arrived_at == stored


def _sample() -> ClockSample:
    # host が sent_us に ping を送り、デバイス時刻 device_us で受け、
    # host の received_us に pong が戻った交換。
    return ClockSample.from_exchange(
        boot_id=7, device_us=5_000_000, sent_us=1_000_000,
        received_us=1_002_000)


def _frame() -> CameraFrame:
    return CameraFrame(boot_id=7, sequence=1, captured_us=4_990_000,
                       sent_us=4_995_000, jpeg=b'\xff\xd8\xff\xd9')


def test_high_rate_maps_to_offset_measured_interval() -> None:
    sample = _sample()
    frame = _frame()
    received_us = 1_010_000
    received_at = datetime(2026, 12, 4, 1, 0, 10, tzinfo=UTC)
    result = camera_time.map_high_rate_time(
        frame, sample, received_us, received_at)
    assert result is not None
    assert result.time_class == 'offset_measured'
    assert result.clock_source == 'host'
    assert result.capture_time_estimated is False
    assert result.captured_at is None
    # 区間は受信器の正の計算（age_bounds_us）と一致し、単一値へ丸めない。
    age_low_us, age_high_us = sample.age_bounds_us(frame, received_us)
    assert (age_low_us, age_high_us) == (17_998, 20_002)
    assert result.captured_low == received_at - timedelta(microseconds=age_high_us)
    assert result.captured_high == received_at - timedelta(microseconds=age_low_us)
    assert result.captured_low < result.captured_high
    assert result.arrived_at == received_at


def test_high_rate_without_valid_sample_maps_to_nothing() -> None:
    sample = _sample()
    frame = _frame()
    # sample の寿命（既定10秒）を過ぎた受信では写像しない。
    received_at = datetime(2026, 12, 4, 1, 0, 30, tzinfo=UTC)
    result = camera_time.map_high_rate_time(
        frame, sample, 1_002_000 + 10_000_001, received_at)
    assert result is None


def test_device_trusted_maps_declared_value() -> None:
    declared = datetime(2026, 12, 4, 1, 0, 0, tzinfo=UTC)
    stored = datetime(2026, 12, 4, 1, 0, 1, tzinfo=UTC)
    result = camera_time.map_device_trusted_time(declared, stored)
    assert result.time_class == 'device_trusted'
    assert result.clock_source == 'device'
    assert result.capture_time_estimated is False
    assert result.captured_at == declared
    assert result.arrived_at == stored


def test_each_current_path_maps_to_exactly_one_class() -> None:
    # 現行経路の保存値が3類のいずれかへ一意に写ること（文書 §7 の対応表）。
    declared = datetime(2026, 12, 4, 1, 0, 0, tzinfo=UTC)
    stored = datetime(2026, 12, 4, 1, 0, 5, tzinfo=UTC)
    classes = {
        camera_time.map_snapshot_time(declared, stored).time_class,
        camera_time.map_websocket_binary_time(declared, stored).time_class,
        camera_time.map_operating_time(declared, stored).time_class,
        camera_time.map_high_rate_time(
            _frame(), _sample(), 1_010_000, stored).time_class,
    }
    assert classes == {'estimated', 'offset_measured'}
    assert classes <= set(camera_time.TIME_CLASSES)


def test_naive_datetime_is_rejected() -> None:
    naive = datetime(2026, 12, 4, 1, 0, 0)
    aware = datetime(2026, 12, 4, 1, 0, 0, tzinfo=UTC)
    with pytest.raises(ValueError):
        camera_time.map_snapshot_time(naive, aware)
    with pytest.raises(ValueError):
        camera_time.map_operating_time(aware, naive)


def test_to_dict_shape() -> None:
    sample = _sample()
    received_at = datetime(2026, 12, 4, 1, 0, 10, tzinfo=UTC)
    result = camera_time.map_high_rate_time(_frame(), sample, 1_010_000,
                                            received_at)
    assert result is not None
    as_dict = result.to_dict()
    assert as_dict['time_class'] == 'offset_measured'
    assert as_dict['captured_at'] is None
    assert as_dict['captured_interval'] == {
        'low': '2026-12-04T01:00:09.979998Z',
        'high': '2026-12-04T01:00:09.982002Z',
    }
    assert as_dict['arrived_at'] == '2026-12-04T01:00:10Z'
    point = camera_time.map_snapshot_time(
        datetime(2026, 12, 4, 1, 0, 0, tzinfo=UTC), None).to_dict()
    assert point['captured_at'] == '2026-12-04T01:00:00Z'
    assert point['captured_interval'] is None
    assert point['arrived_at'] is None
