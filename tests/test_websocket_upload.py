from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest.mock import patch

from script.websocket_routes import _handle_binary_upload_connection, handle_binary_snapshot_upload
from tests.conftest import MINIMAL_JPEG


class FakeUploadWebSocket:
    def __init__(self, messages):
        self._messages = list(messages)
        self.sent = []

    def receive(self):
        return self._messages.pop(0)

    def send(self, payload: str) -> None:
        self.sent.append(payload)


JPEG_BYTES = MINIMAL_JPEG


def test_handle_binary_snapshot_upload_stores_frame_and_publishes_event(app):
    events = []
    app.extensions["snapshot_event_publisher"].subscribe(events.append)

    with app.app_context():
        response = handle_binary_snapshot_upload(
            JPEG_BYTES,
            camera_id="esp32cam-01",
            captured_at=datetime(2026, 5, 9, 2, 30, tzinfo=timezone.utc),
        )

    assert response["type"] == "snapshot.stored"
    assert response["camera_id"] == "esp32cam-01"
    assert response["snapshot"]["size"] == len(JPEG_BYTES)
    assert response["snapshot"]["url"].startswith("/files/")

    assert len(events) == 1
    assert events[0]["type"] == "snapshot.created"
    assert events[0]["camera_id"] == "esp32cam-01"
    assert events[0].raw_image == JPEG_BYTES


def test_handle_binary_snapshot_upload_rejects_non_jpeg_payload(app):
    with app.app_context():
        response = handle_binary_snapshot_upload(
            b"not-a-jpeg",
            camera_id="esp32cam-01",
            captured_at=datetime(2026, 5, 9, 2, 30, tzinfo=timezone.utc),
        )

    assert response == {
        "type": "snapshot.error",
        "message": "Invalid or corrupted JPEG payload",
    }


def test_handle_binary_snapshot_upload_marks_sidecar_as_websocket_frame(app):
    with app.app_context():
        response = handle_binary_snapshot_upload(
            JPEG_BYTES,
            camera_id="esp32cam-01",
            captured_at=datetime(2026, 5, 9, 2, 30, tzinfo=timezone.utc),
        )

    assert response["type"] == "snapshot.stored"
    upload_dir = app.extensions["storage"].upload_dir
    sidecars = list(upload_dir.rglob("*.jpg.json"))
    assert len(sidecars) == 1
    payload = json.loads(sidecars[0].read_text())
    # この経路の保存値は到着時刻ベースの推定であり、デバイス申告の
    # 撮影時刻と区別できる印がサイドカーに残る（段階1 S1-3）。
    assert payload["websocket_frame"] == {"capture_time_estimated": True}
    assert payload["device_id"] == "esp32cam-01"
    assert payload["captured_at"] == "2026-05-09T02:30:00+00:00"


def test_upload_metrics_track_invalid_binary_payload_errors(app):
    websocket = FakeUploadWebSocket([b"not-a-jpeg", None])

    with app.app_context():
        _handle_binary_upload_connection(websocket, camera_id="esp32cam-01")
        metrics = app.extensions["upload_metrics"].snapshot("esp32cam-01")

    assert metrics["frames_received"] == 0
    assert metrics["errors"] == 1
    assert metrics["last_error"] == "Invalid or corrupted JPEG payload"


def test_upload_metrics_track_frames_bytes_errors_and_disconnects(app):
    websocket = FakeUploadWebSocket([JPEG_BYTES, "text-control-message", None])

    with app.app_context():
        _handle_binary_upload_connection(websocket, camera_id="esp32cam-01")
        metrics = app.extensions["upload_metrics"].snapshot("esp32cam-01")

    assert metrics["camera_id"] == "esp32cam-01"
    assert metrics["connections"] == 1
    assert metrics["active_connections"] == 0
    assert metrics["disconnects"] == 1
    assert metrics["frames_received"] == 1
    assert metrics["bytes_received"] == len(JPEG_BYTES)
    assert metrics["errors"] == 1
    assert metrics["last_error"] == "Expected binary JPEG payload"
    assert metrics["last_frame_at"] is not None


def test_upload_rejects_oversized_payload(app):
    max_bytes = app.config["MAX_CONTENT_LENGTH"]
    oversized = b"\xff\xd8" + b"x" * max_bytes  # valid JPEG header but too large
    websocket = FakeUploadWebSocket([oversized, None])

    with app.app_context():
        _handle_binary_upload_connection(websocket, camera_id="esp32cam-01")
        metrics = app.extensions["upload_metrics"].snapshot("esp32cam-01")

    import json
    response = json.loads(websocket.sent[0])
    assert response["type"] == "snapshot.error"
    assert response["message"] == "Payload too large"
    assert metrics["errors"] == 1
    assert metrics["frames_received"] == 0


def test_upload_ws_rate_limit_throttles_rapid_frames(app):
    app.config["UPLOAD_WS_MIN_FRAME_INTERVAL_SECONDS"] = 9999.0
    websocket = FakeUploadWebSocket([JPEG_BYTES, JPEG_BYTES, None])

    with app.app_context(), patch("script.websocket_routes.time.monotonic", side_effect=[1.0, 2.0]):
        _handle_binary_upload_connection(websocket, camera_id="esp32cam-rate")
        metrics = app.extensions["upload_metrics"].snapshot("esp32cam-rate")

    import json
    assert json.loads(websocket.sent[0])["type"] == "snapshot.stored"
    assert json.loads(websocket.sent[1]) == {"type": "snapshot.error", "message": "Rate limit exceeded"}
    assert metrics["frames_received"] == 1
    assert metrics["errors"] == 1


def test_upload_rejects_payload_over_snapshot_limit_even_if_video_limit_is_larger(app):
    # MAX_CONTENT_LENGTH は画像と動画の大きい方なので、画像の判定には使えない。
    app.config["SNAPSHOT_MAX_CONTENT_LENGTH"] = len(JPEG_BYTES) - 1
    app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024
    websocket = FakeUploadWebSocket([JPEG_BYTES, None])

    with app.app_context():
        _handle_binary_upload_connection(websocket, camera_id="esp32cam-01")

    assert json.loads(websocket.sent[0])["message"] == "Payload too large"


def test_websocket_server_bounds_incoming_message_size(app):
    # 受信を組み立てる段階で打ち切らないと、認証なしの /ws/snapshots でも
    # 任意サイズのメッセージがメモリに載る。
    limit = app.config["SNAPSHOT_MAX_CONTENT_LENGTH"]
    max_message_size = app.config["SOCK_SERVER_OPTIONS"]["max_message_size"]

    assert limit < max_message_size <= limit + 64 * 1024
