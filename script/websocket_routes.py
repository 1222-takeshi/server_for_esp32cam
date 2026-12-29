from __future__ import annotations

import atexit
import json
import os
import time
from datetime import datetime, timezone
from uuid import uuid4

from flask import Flask, current_app, request
from flask_sock import Sock

from script.auth import check_device_api_key, check_device_api_key_for_device
from script.events import SnapshotEventPublisher
from script.retention import apply_upload_retention
from script.routes import _serialize_snapshot, _validate_device_id, _validate_jpeg_image
from script.websocket_hub import ConnectionLimitExceeded, WebSocketHub, WebSocketLike

_MESSAGE_SIZE_MARGIN_BYTES = 64 * 1024


def _keep_connection_open(websocket: WebSocketLike) -> None:
    receive = getattr(websocket, "receive", None)
    if receive is None:
        return

    while receive() is not None:
        continue


def _annotate_websocket_sidecar(stored) -> None:
    """保存したフレームのサイドカーへ、この経路の出所と推定の印を残す。

    この経路は撮影時刻情報を運ばず、保存値の captured_at は到着時刻
    （保存時のホスト時刻）である。受け口契約（docs/design/
    ingest_contract.md §3.2・§4）に従い、その値がデバイス申告の撮影
    時刻ではなく到着時刻ベースの推定であることを、蓄積時点で区別
    できるようにする。運転モード保存が operating_frame を保存後の
    サイドカー追記で残す形と同じであり、captured_at の値そのものは
    変えない。
    """
    storage = current_app.extensions["storage"]
    sidecar = (storage.upload_dir / stored.relative_path).with_suffix(".jpg.json")
    payload = json.loads(sidecar.read_text())
    payload["websocket_frame"] = {"capture_time_estimated": True}
    temporary = sidecar.with_name(f".{sidecar.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(payload))
        os.replace(temporary, sidecar)
    finally:
        temporary.unlink(missing_ok=True)


def handle_binary_snapshot_upload(
    data: bytes,
    *,
    camera_id: str,
    captured_at: datetime | None = None,
) -> dict[str, object]:
    jpeg_error = _validate_jpeg_image(data)
    if jpeg_error:
        return {"type": "snapshot.error", "message": jpeg_error}

    captured_at = captured_at or datetime.now(timezone.utc)
    stored = current_app.extensions["storage"].save_image(
        data,
        "image/jpeg",
        device_id=camera_id,
        captured_at=captured_at,
    )
    try:
        _annotate_websocket_sidecar(stored)
    except Exception:
        current_app.extensions["storage"].delete_image_by_relative_path(
            stored.relative_path
        )
        return {"type": "snapshot.error", "message": "Failed to store snapshot metadata"}
    snapshot = current_app.extensions["metadata_store"].record_snapshot(stored)
    current_app.extensions["inference_service"].enqueue_snapshot(snapshot.id)
    current_app.extensions["snapshot_event_publisher"].publish_snapshot_created(
        snapshot, image_bytes=data
    )
    current_app.extensions["upload_metrics"].record_frame(camera_id, len(data))
    apply_upload_retention(stored)
    return {
        "type": "snapshot.stored",
        "camera_id": camera_id,
        "snapshot": {
            **_serialize_snapshot(snapshot),
            "url": f"/files/{snapshot.filename}",
        },
    }


def _check_camera_upload_auth(camera_id: str, provided: str | None) -> dict[str, object] | None:
    """Return a websocket error payload if `provided` may not upload as `camera_id`.

    Mirrors `_check_device_matches_path` in routes.py: a key must first pass
    the general device-auth check (any configured device key), and then must
    specifically match the key assigned to `camera_id` — otherwise a key
    valid for one camera could be used to impersonate another.
    """
    if not check_device_api_key(provided):
        return {"type": "error", "message": "Unauthorized"}
    if not check_device_api_key_for_device(camera_id, provided):
        return {"type": "error", "message": "Forbidden"}
    return None


def _handle_binary_upload_connection(websocket: WebSocketLike, *, camera_id: str) -> None:
    receive = getattr(websocket, "receive", None)
    if receive is None:
        return

    metrics = current_app.extensions["upload_metrics"]
    metrics.record_connection(camera_id)
    min_interval = current_app.config.get("UPLOAD_WS_MIN_FRAME_INTERVAL_SECONDS", 1.0)
    last_frame_at: float | None = None
    try:
        while True:
            message = receive()
            if message is None:
                return

            if isinstance(message, str):
                error_message = "Expected binary JPEG payload"
                metrics.record_error(camera_id, error_message)
                response = {"type": "snapshot.error", "message": error_message}
            elif len(message) > current_app.config["SNAPSHOT_MAX_CONTENT_LENGTH"]:
                error_message = "Payload too large"
                metrics.record_error(camera_id, error_message)
                response = {"type": "snapshot.error", "message": error_message}
            else:
                now = time.monotonic()
                if last_frame_at is not None and now - last_frame_at < min_interval:
                    error_message = "Rate limit exceeded"
                    metrics.record_error(camera_id, error_message)
                    response = {"type": "snapshot.error", "message": error_message}
                else:
                    last_frame_at = now
                    response = handle_binary_snapshot_upload(message, camera_id=camera_id)
                    if response.get("type") == "snapshot.error":
                        metrics.record_error(camera_id, str(response.get("message", "Upload failed")))
            websocket.send(json.dumps(response))
    finally:
        metrics.record_disconnect(camera_id)


def register_websocket_routes(
    app: Flask,
    publisher: SnapshotEventPublisher,
    *,
    max_connections: int = 50,
    max_pending_events: int = 256,
) -> WebSocketHub:
    hub = WebSocketHub(
        publisher,
        max_connections=max_connections,
        max_pending_events=max_pending_events,
    )
    # 受信中のメッセージをこの大きさで打ち切る（超過時は 1009 で切断）。
    # 上限を少し超えただけのフレームには "Payload too large" を返せるよう、
    # 画像の上限より余裕を持たせる。
    server_options = dict(app.config.get("SOCK_SERVER_OPTIONS") or {})
    server_options.setdefault(
        "max_message_size",
        app.config["SNAPSHOT_MAX_CONTENT_LENGTH"] + _MESSAGE_SIZE_MARGIN_BYTES,
    )
    app.config["SOCK_SERVER_OPTIONS"] = server_options
    sock = Sock(app)

    @sock.route("/ws/snapshots")
    def snapshots(websocket):
        try:
            disconnect = hub.connect(websocket)
        except ConnectionLimitExceeded:
            websocket.send(json.dumps({"type": "error", "message": "Too many connections"}))
            return
        try:
            _keep_connection_open(websocket)
        finally:
            disconnect()

    @sock.route("/ws/cameras/<camera_id>/snapshots")
    def camera_snapshots(websocket, camera_id: str):
        if _validate_device_id(camera_id):
            websocket.send(json.dumps({"type": "error", "message": "Invalid camera_id"}))
            return
        try:
            disconnect = hub.connect(websocket, camera_id=camera_id)
        except ConnectionLimitExceeded:
            websocket.send(json.dumps({"type": "error", "message": "Too many connections"}))
            return
        try:
            _keep_connection_open(websocket)
        finally:
            disconnect()

    @sock.route("/ws/cameras/<camera_id>/upload")
    def camera_upload(websocket, camera_id: str):
        if _validate_device_id(camera_id):
            websocket.send(json.dumps({"type": "error", "message": "Invalid camera_id"}))
            return
        auth_error = _check_camera_upload_auth(camera_id, request.headers.get("X-API-Key"))
        if auth_error is not None:
            websocket.send(json.dumps(auth_error))
            return
        try:
            disconnect = hub.connect(websocket, camera_id=camera_id, receive_events=False)
        except ConnectionLimitExceeded:
            websocket.send(json.dumps({"type": "error", "message": "Too many connections"}))
            return
        try:
            _handle_binary_upload_connection(websocket, camera_id=camera_id)
        finally:
            disconnect()

    app.extensions["sock"] = sock
    app.extensions["websocket_hub"] = hub
    atexit.register(hub.close, wait=False)
    return hub
