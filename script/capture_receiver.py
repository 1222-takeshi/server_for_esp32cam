"""Isolated, memory-bounded receiver for experimental ESP32-CAM live frames."""

from __future__ import annotations

import hmac
import json
import math
import secrets
import time
from contextlib import suppress
from http import HTTPStatus
from io import BytesIO
from threading import Event, Lock, Thread, current_thread

from PIL import Image, UnidentifiedImageError
from websockets.datastructures import MultipleValuesError
from websockets.exceptions import ConnectionClosed
from websockets.sync.server import serve

from script.clock_diagnostics import ClockDiagnostics
from script.detector import Detection
from script.frame_protocol import (
    ClockSample, ClockWindow, FrameOrder, HEADER, MAX_GENERATION, MAX_JPEG_BYTES, PROFILE_HEADER,
    decode_frame,
)


TEXT_LIMIT = 512
UINT64_MAX = 2**64 - 1
MAX_PIXELS = 1_000_000
# Clock exchanges slower than this carry the least reliable offsets
# (production round trips measure ~12 ms at p50 and ~39 ms at p99), so
# their samples still count as clock contact but are not admitted to the
# clock window that frame ages are judged against.
MAX_CLOCK_SAMPLE_ROUND_TRIP_US = 100_000


class SinkFailure(RuntimeError):
    """The observation stream cannot be trusted after its sink fails."""


def _uint(value, *, zero=False):
    return (isinstance(value, int) and not isinstance(value, bool)
            and (0 if zero else 1) <= value <= UINT64_MAX)


def _jpeg_header(jpeg):
    if not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9"):
        return False
    try:
        with Image.open(BytesIO(jpeg)) as image:
            width, height = image.size
            return (image.format == "JPEG" and 0 < width <= 1600
                    and 0 < height <= 1200 and width * height <= MAX_PIXELS)
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
        return False


def _text_message(raw, *, profiles=False):
    if len(raw.encode("utf-8")) > TEXT_LIMIT:
        raise ValueError("text_size")
    try:
        item = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise ValueError("invalid_json") from exc
    if not isinstance(item, dict):
        raise ValueError("invalid_text")
    kind = item.get("type")
    if kind == "clock.pong":
        if (set(item) != {"type", "id", "boot_id", "device_us"}
                or not isinstance(item["id"], str)
                or len(item["id"]) != 16
                or not _uint(item["boot_id"]) or not _uint(item["device_us"])):
            raise ValueError("invalid_pong")
    elif kind == "capture.status":
        fields = {"type", "boot_id", "attempts", "captured", "capture_failures",
                  "stale", "sent", "send_failures"}
        if set(item) != fields or not _uint(item["boot_id"]):
            raise ValueError("invalid_status")
        if any(not _uint(item[field], zero=True) for field in fields - {"type", "boot_id"}):
            raise ValueError("invalid_status")
    elif profiles and kind == "profile.hello":
        if (set(item) != {"type", "schema", "boot_id", "generation_floor", "profiles"}
                or type(item["schema"]) is not int or item["schema"] != 2
                or not _uint(item["boot_id"])
                or not _uint(item["generation_floor"], zero=True)
                or item["generation_floor"] > MAX_GENERATION
                or item["profiles"] != ["eco", "tracking"]):
            raise ValueError("invalid_profile_hello")
    elif profiles and kind == "profile.ack":
        if (set(item) != {"type", "boot_id", "generation", "mode", "applied_us"}
                or not _uint(item["boot_id"]) or not _uint(item["applied_us"])
                or not _uint(item["generation"]) or item["generation"] > MAX_GENERATION
                or type(item["mode"]) is not str or item["mode"] not in {"eco", "tracking"}):
            raise ValueError("invalid_profile_ack")
    else:
        raise ValueError("unknown_type")
    return item


def _detections(value):
    """Keep inference records small, JSON safe, and free of arbitrary model data."""
    if not isinstance(value, list) or len(value) > 300:
        raise ValueError("invalid_detections")
    result = []
    for item in value:
        if not isinstance(item, Detection):
            raise ValueError("invalid_detections")
        if (not isinstance(item.label, str) or not item.label.strip()
                or len(item.label) > 64 or any(ord(char) < 32 for char in item.label)):
            raise ValueError("invalid_detections")
        values = (item.score, item.x1, item.y1, item.x2, item.y2)
        if any(isinstance(v, bool) or not isinstance(v, (int, float))
                or not 0 <= v <= 1 or not math.isfinite(v) for v in values):
            raise ValueError("invalid_detections")
        if item.x1 >= item.x2 or item.y1 >= item.y2:
            raise ValueError("invalid_detections")
        if item.track_id is not None and not _uint(item.track_id):
            raise ValueError("invalid_detections")
        result.append({"label": item.label, "score": item.score, "x1": item.x1,
                       "y1": item.y1, "x2": item.x2, "y2": item.y2,
                       "track_id": item.track_id})
    return result


def raw_clock_ns() -> int:
    """Read the Linux host clock without NTP rate adjustments."""
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)


def _raw_clock_us() -> int:
    return raw_clock_ns() // 1000


class CaptureReceiver:
    def __init__(self, *, camera_id, device_api_key, detector=None, event_sink=None,
                 clock_us=None, max_age_ms=500, max_duration_s=3600,
                 max_frames=100_000, max_messages=200_000, profile=None,
                 result_sink=None, continuous=False, health_check=None, inference_reserve_ms=0,
                 tracking_ping_interval_ms=2000):
        key = device_api_key.encode("utf-8") if isinstance(device_api_key, str) else device_api_key
        if not isinstance(key, bytes) or not key:
            raise ValueError("A nonempty device API key is required")
        if not isinstance(camera_id, str) or not camera_id or len(camera_id) > 64:
            raise ValueError("Invalid camera ID")
        if not all(isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in
                   (max_age_ms, max_duration_s, max_frames, max_messages)):
            raise ValueError("Invalid receiver limit")
        if type(continuous) is not bool or continuous and profile is None:
            raise ValueError("Continuous capture requires an acknowledged profile")
        if type(inference_reserve_ms) is not int or not 0 <= inference_reserve_ms < max_age_ms:
            raise ValueError("Inference reserve must be within the freshness limit")
        if type(tracking_ping_interval_ms) is not int or not 50 <= tracking_ping_interval_ms <= 2000:
            raise ValueError("Tracking ping interval must be 50..2000ms")
        self.camera_id = camera_id
        self._key = key
        self.detector = detector
        self.sink = event_sink or (lambda event: None)
        self.clock_diagnostics = ClockDiagnostics.from_env()
        self.result_sink, self.profile, self.continuous = result_sink, profile, continuous
        self.health_check = health_check
        self.clock_us = clock_us or _raw_clock_us
        self.max_age_us = max_age_ms * 1000
        self.inference_reserve_us = inference_reserve_ms * 1000
        self.tracking_ping_interval_us = tracking_ping_interval_ms * 1000
        self.max_duration_us = max_duration_s * 1_000_000
        self.max_frames = max_frames
        self.max_messages = max_messages
        self.order = FrameOrder()
        self.active = False
        self._session_lock = Lock()
        self._event_lock = Lock()
        self._sink_failed = Event()
        self._stop_requested = Event()
        self._current_cancel = None
        self._current_websocket = None
        self._current_worker = None
        self._session_stopping = None

    @property
    def failed(self):
        return self._sink_failed.is_set()

    def close(self):
        """Stop from an external thread; never call from event_sink."""
        with self._session_lock:
            self._stop_requested.set()
            cancel = self._current_cancel
            websocket = self._current_websocket
            worker = self._current_worker
        if self.profile is not None:
            self.profile.disconnect()  # Hold synchronously, even if recv/teardown is delayed.
        if cancel is not None:
            cancel()
        # Fence any sink call that started before cancellation. A sink must be
        # bounded and must not call close() recursively.
        with self._event_lock:
            pass
        if websocket is not None:
            self._close(websocket)
        if worker is not None and worker.ident is not None and worker is not current_thread():
            worker.join(timeout=0.2)

    def _emit(self, *, _counter=None, _frame=None, **fields):
        with self._event_lock:
            if (self._session_stopping is not None
                    and self._session_stopping.is_set()
                    and not (fields.get("status") == "dropped"
                             and fields.get("reason") == "cancelled")):
                return
            if self._sink_failed.is_set():
                raise SinkFailure()
            try:
                if _counter is not None:
                    fields["counters"] = _counter()
                event = {"camera_id": self.camera_id, **fields}
                self.sink(event)
                if _frame is not None and self.result_sink is not None:
                    self.result_sink(_frame, event)
            except Exception as exc:
                self._sink_failed.set()
                raise SinkFailure() from exc

    def _authorized(self, camera_id, provided):
        if camera_id != self.camera_id or not isinstance(provided, str):
            return False
        return hmac.compare_digest(provided.encode("utf-8"), self._key)

    @staticmethod
    def _close(websocket):
        with suppress(ConnectionClosed, OSError, TimeoutError):
            websocket.close()

    def handle(self, websocket, camera_id, provided_key):
        if (not self._authorized(camera_id, provided_key) or self.failed
                or self._stop_requested.is_set()):
            self._close(websocket)
            return
        wake = Event()
        stopping = Event()
        worker_done = Event()
        session_closed = Event()
        slot_lock = Lock()
        counter_lock = Lock()
        waiting = None
        running = None
        counters = {"frames": 0, "accepted": 0, "dropped": 0, "overwritten": 0,
                    "failed": 0, "inferred": 0, "fresh_success": 0}

        def bump(*names):
            with counter_lock:
                for name in names:
                    counters[name] += 1
                return dict(counters)

        def emit_counted(*names, **fields):
            self._emit(_counter=lambda: bump(*names), **fields)

        def age_high_now(metadata, now):
            return metadata["age_high_us"] + max(0, now - metadata["host_received_us"])

        def cancel_session():
            nonlocal waiting, running
            with slot_lock:
                if stopping.is_set():
                    return
                stopping.set()
                cancelled = [item for item in (waiting, running) if item is not None]
                waiting = None
                running = None
                for _, metadata in cancelled:
                    if not self.failed:
                        with suppress(SinkFailure):
                            emit_counted("dropped", status="dropped", reason="cancelled",
                                         **metadata)
            wake.set()

        def release_session():
            # Both transport/profile teardown AND native inference must finish
            # before another connection can use the detector or profile state.
            with self._session_lock:
                if (session_closed.is_set() and (worker is None or worker_done.is_set())
                        and self._session_stopping is stopping):
                    self.active = False
                    self._current_cancel = None
                    self._current_websocket = None
                    self._current_worker = None
                    self._session_stopping = None

        def inference_worker():
            nonlocal waiting, running
            try:
                while not stopping.is_set():
                    wake.wait(timeout=0.1)
                    with slot_lock:
                        if stopping.is_set():
                            break
                        item = waiting
                        waiting = None
                        running = item
                        wake.clear()
                    if item is None:
                        continue
                    frame, metadata = item
                    started = self.clock_us()
                    with slot_lock:
                        if stopping.is_set():
                            break
                        if self.profile is not None and not self.profile.allows(frame):
                            running = None
                            emit_counted("dropped", status="dropped", reason="profile_changed", **metadata)
                            continue
                        if age_high_now(metadata, started) > self.max_age_us:
                            running = None
                            emit_counted("dropped", status="dropped", reason="expired_queue",
                                         queue_checked_us=started, **metadata)
                            continue
                        if age_high_now(metadata, started) + self.inference_reserve_us > self.max_age_us:
                            running = None
                            emit_counted("dropped", status="dropped", reason="insufficient_inference_time",
                                         queue_checked_us=started, **metadata)
                            continue
                    try:
                        detections = _detections(self.detector.detect(frame.jpeg))
                    except Exception:  # Model errors are intentionally not logged.
                        with slot_lock:
                            if stopping.is_set():
                                break
                            running = None
                            emit_counted("failed", status="failed", infer_started_us=started,
                                         infer_finished_us=self.clock_us(), **metadata)
                        continue
                    with slot_lock:
                        if stopping.is_set():
                            break
                        running = None
                        finished = self.clock_us()
                        if age_high_now(metadata, finished) > self.max_age_us:
                            emit_counted("inferred", "dropped", status="dropped",
                                         reason="expired_result", infer_started_us=started,
                                         infer_finished_us=finished, **metadata)
                        else:
                            def publish(frame=frame, started=started, finished=finished,
                                        detections=detections, metadata=metadata):
                                emit_counted("inferred", "fresh_success", _frame=frame, status="success",
                                             infer_started_us=started, infer_finished_us=finished,
                                             detections=detections, **metadata)

                            if self.profile is None:
                                publish()
                            elif not self.profile.publish_result(frame, publish):
                                emit_counted("inferred", "dropped", status="dropped", reason="profile_changed",
                                             infer_started_us=started, infer_finished_us=finished, **metadata)
            except SinkFailure:
                stopping.set()
            finally:
                worker_done.set()
                release_session()

        worker = Thread(target=inference_worker, daemon=True) if self.detector is not None else None
        with self._session_lock:
            rejected = self.active or self.failed or self._stop_requested.is_set()
            if not rejected:
                self.active = True
                self._current_cancel = cancel_session
                self._current_websocket = websocket
                self._current_worker = worker
                self._session_stopping = stopping
        if rejected:
            self._close(websocket)
            return
        if worker is not None:
            worker.start()
        begun = self.clock_us()
        next_ping = begun
        last_ping = None
        pending = None
        sample = None
        clock_window = ClockWindow()
        boot = None
        messages = 0

        def ping(now):
            nonce = secrets.token_hex(8)
            websocket.send(json.dumps({"type": "clock.ping", "id": nonce}))
            return nonce, now

        try:
            while True:
                if self.failed or self._stop_requested.is_set() or stopping.is_set():
                    break
                now = self.clock_us()
                if self.health_check is not None:
                    self.health_check()  # Cached state only; no filesystem/SQL/native work.
                if not self.continuous and (now - begun >= self.max_duration_us or messages >= self.max_messages):
                    break
                if self.profile is not None:
                    command = self.profile.command()  # Watchdog at each <=0.1s receive iteration.
                    if command is not None:
                        websocket.send(json.dumps(command))
                    if not self.profile.connected and now - begun >= 5_000_000:
                        self._emit(status="closed", reason="profile_hello_timeout")
                        break
                    with slot_lock:
                        if waiting is not None and not self.profile.allows(waiting[0]):
                            previous, waiting = waiting, None
                            emit_counted("dropped", status="dropped", reason="profile_changed", **previous[1])
                if pending is not None and now - pending[1] > 1_000_000:
                    self._emit(status="closed", reason="clock_timeout")
                    break
                interval = 2_000_000
                if self.profile is not None:
                    with self.profile.lock:
                        if self.profile.requested == "tracking":
                            interval = self.tracking_ping_interval_us
                if last_ping is not None:
                    next_ping = last_ping + interval
                if now >= next_ping and pending is None:
                    pending = ping(now)
                    last_ping, next_ping = now, now + interval
                # Wake by the next control deadline even without incoming JPEGs.
                deadline = next_ping if pending is None else pending[1] + 1_000_000
                timeout = min(.1, max(.001, (deadline - self.clock_us()) / 1_000_000))
                try:
                    raw = websocket.receive(timeout=timeout)
                except TimeoutError:
                    continue
                except (ConnectionClosed, OSError):
                    break
                if raw is None:
                    if getattr(websocket, "connected", False):
                        continue
                    break
                messages += 1
                received = self.clock_us()
                if isinstance(raw, str):
                    try:
                        item = _text_message(raw, profiles=self.profile is not None)
                        if item["type"].startswith("profile."):
                            if boot is not None and item["boot_id"] != boot:
                                raise ValueError("boot_mismatch")
                            boot = item["boot_id"]
                            if item["type"] == "profile.hello":
                                self.profile.hello(boot, item["generation_floor"])
                            else:
                                self.profile.acknowledge(boot, item["generation"], item["mode"], item["applied_us"])
                        elif item["type"] == "clock.pong":
                            if pending is None or item["id"] != pending[0]:
                                raise ValueError("clock_nonce")
                            if boot is not None and item["boot_id"] != boot:
                                raise ValueError("boot_mismatch")
                            sample = ClockSample.from_exchange(item["boot_id"],
                                                               item["device_us"],
                                                               pending[1], received)
                            admitted = (received - pending[1]
                                        <= MAX_CLOCK_SAMPLE_ROUND_TRIP_US)
                            if admitted:
                                clock_window.add(sample)
                            boot = item["boot_id"]
                            ping_sent_us = pending[1]
                            pending = None
                            self._emit(status="clock", boot_id=boot,
                                       clock_device_us=item["device_us"],
                                       host_received_us=received,
                                       offset_low_us=sample.offset_low_us,
                                       offset_high_us=sample.offset_high_us,
                                       round_trip_us=received - sample.received_us +
                                       sample.offset_high_us - sample.offset_low_us,
                                       drift_bound_ppm=200,
                                       sample_admitted=admitted)
                            if self.clock_diagnostics is not None:
                                self.clock_diagnostics.exchange(
                                    window=clock_window, sample=sample,
                                    rtt_us=received - ping_sent_us,
                                    received_us=received, admitted=admitted)
                        else:
                            if boot is not None and item["boot_id"] != boot:
                                raise ValueError("boot_mismatch")
                            boot = item["boot_id"]
                            self._emit(status="device_status", host_received_us=received,
                                       **{k: v for k, v in item.items() if k != "type"})
                    except ValueError as exc:
                        self._emit(status="closed", reason=str(exc))
                        break
                    continue
                if not isinstance(raw, bytes):
                    self._emit(status="closed", reason="invalid_message")
                    break
                if bump("frames")["frames"] > self.max_frames and not self.continuous:
                    break
                try:
                    frame = decode_frame(raw, allow_profiles=self.profile is not None)
                except ValueError:
                    self._emit(status="closed", reason="invalid_frame")
                    break
                metadata = {"boot_id": frame.boot_id, "sequence": frame.sequence,
                            "captured_us": frame.captured_us, "sent_us": frame.sent_us,
                            "host_received_us": received, "payload_bytes": len(raw)}
                if self.profile is not None:
                    metadata["mode_generation"] = frame.mode_generation
                if boot is not None and frame.boot_id != boot:
                    self._emit(status="closed", reason="boot_mismatch", **metadata)
                    break
                boot = frame.boot_id
                classification, gap = self.order.observe(frame)
                if classification in {"duplicate", "stale", "retired_boot"}:
                    reason = classification
                else:
                    metadata.update(classification=classification, sequence_gap=gap)
                    reason = None
                if reason is None and not _jpeg_header(frame.jpeg):
                    reason = "invalid_jpeg"
                elif reason is None and self.profile is not None and not self.profile.allows(frame):
                    reason = "profile_unconfirmed"
                elif reason is None and sample is None:
                    reason = "clock_unknown"
                elif reason is None:
                    age = clock_window.age_bounds_us(frame, received)
                    if age is None:
                        reason = "clock_expired"
                        if self.clock_diagnostics is not None:
                            self.clock_diagnostics.expired(
                                window=clock_window, frame=frame, received_us=received)
                    elif age[1] > self.max_age_us:
                        reason = "stale_capture"
                    else:
                        metadata.update(age_low_us=age[0], age_high_us=age[1])
                if reason:
                    emit_counted("dropped", status="dropped", reason=reason, **metadata)
                    continue
                # Publish acceptance and hand off its frame atomically with
                # cancellation. Otherwise close() can miss an accepted frame.
                with slot_lock:
                    if stopping.is_set():
                        break
                    emit_counted("accepted", status="accepted", **metadata)
                    if self.detector is not None:
                        replaced = waiting
                        waiting = (frame, metadata)
                        if replaced is not None:
                            emit_counted("overwritten", "dropped", status="dropped",
                                         reason="overwritten", **replaced[1])
                        wake.set()
        except (SinkFailure, ConnectionClosed, OSError, TimeoutError):
            pass
        finally:
            cancel_session()
            if worker is not None:
                worker.join(timeout=0.2)
            self._close(websocket)
            if self.profile is not None:
                self.profile.disconnect()
            session_closed.set()
            release_session()


def create_receiver(*, camera_id="esp32cam-01", device_api_key, detector=None,
                    event_sink=None, clock_us=None, max_age_ms=500,
                    max_duration_s=3600, max_frames=100_000, max_messages=200_000,
                    profile=None, result_sink=None, continuous=False, health_check=None, inference_reserve_ms=0,
                    tracking_ping_interval_ms=2000):
    """Build an isolated receiver; caller supplies a private key."""
    return CaptureReceiver(camera_id=camera_id, device_api_key=device_api_key,
                           detector=detector, event_sink=event_sink, clock_us=clock_us,
                           max_age_ms=max_age_ms, max_duration_s=max_duration_s,
                           max_frames=max_frames, max_messages=max_messages,
                           profile=profile, result_sink=result_sink, continuous=continuous,
                           health_check=health_check, inference_reserve_ms=inference_reserve_ms,
                           tracking_ping_interval_ms=tracking_ping_interval_ms)


class _SocketAdapter:
    def __init__(self, connection):
        self.connection = connection

    def receive(self, timeout=None):
        return self.connection.recv(timeout=timeout)

    def send(self, payload):
        self.connection.send(payload)

    def close(self):
        self.connection.close()


def serve_live(receiver, host="127.0.0.1", port=8765):
    """Return a websockets server with bounded ingress and TCP backpressure.

    Use as ``with serve_live(receiver, host, port) as server: server.serve_forever()``.
    The (2, 1) high/low watermarks pause socket reads, with bounded read-buffer
    overshoot. Each message is at most one ECF1/opt-in ECF2 envelope. Disable
    compression to avoid expansion and CPU spikes.
    """
    path = f"/ws/cameras/{receiver.camera_id}/live"

    def request_key(request):
        try:
            return request.headers.get("X-API-Key")
        except MultipleValuesError:  # Duplicate credential headers aren't accepted.
            return None

    def process_request(connection, request):
        if request.path == "/healthz":
            return connection.respond(HTTPStatus.OK, json.dumps(
                {"ok": not receiver._sink_failed.is_set(), "active": receiver.active}))
        if request.path != path:
            return connection.respond(HTTPStatus.NOT_FOUND, "Not found")
        if not receiver._authorized(receiver.camera_id, request_key(request)):
            return connection.respond(HTTPStatus.FORBIDDEN, "Forbidden")
        if receiver.active or receiver.failed or receiver._stop_requested.is_set():
            return connection.respond(HTTPStatus.SERVICE_UNAVAILABLE, "Unavailable")
        return None

    def handler(connection):
        receiver.handle(_SocketAdapter(connection), receiver.camera_id,
                        request_key(connection.request))

    return serve(handler, host, port, process_request=process_request,
                 max_size=(PROFILE_HEADER.size if receiver.profile is not None else HEADER.size) + MAX_JPEG_BYTES,
                 max_queue=(2, 1), open_timeout=3 if receiver.profile is not None else 10,
                 compression=None, ping_interval=20, close_timeout=1)
