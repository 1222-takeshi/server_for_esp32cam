from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gevent import monkey as gevent_monkey

from script.detector import Detection
from script.storage import StoredImage, StoredVideo

_MIN_RETURNING_SQLITE_VERSION = (3, 35, 0)


@dataclass(frozen=True, slots=True)
class DetectionRecord:
    label: str
    score: float
    x1: float
    y1: float
    x2: float
    y2: float
    track_id: int | None = None


@dataclass(frozen=True, slots=True)
class SnapshotRecord:
    id: int
    filename: str
    relative_path: str
    size: int
    camera_id: str | None
    captured_at: datetime | None
    stored_at: datetime
    inference_status: str
    inference_error: str | None
    detections: tuple[DetectionRecord, ...] = ()


@dataclass(frozen=True, slots=True)
class VideoRecord:
    id: int
    filename: str
    relative_path: str
    size: int
    camera_id: str
    captured_at: datetime | None
    stored_at: datetime
    duration_ms: int | None
    content_type: str
    sha256: str | None
    processing_status: str
    processing_error: str | None


@dataclass(frozen=True, slots=True)
class CameraRecord:
    camera_id: str
    display_name: str
    expected_interval_seconds: int
    first_seen_at: datetime
    last_seen_at: datetime
    is_active: bool


@dataclass(frozen=True, slots=True)
class CameraSummary:
    camera: CameraRecord
    latest_snapshot: SnapshotRecord | None
    latest_detection_at: datetime | None
    status: str


ALLOWED_LOG_LEVELS = frozenset({"info", "warning", "error", "critical"})

# SQLite has a default limit on the number of bound parameters per statement
# (SQLITE_MAX_VARIABLE_NUMBER, historically 999). Every `IN (...)` clause
# built from a caller-supplied list (filenames, relative_paths, camera_ids,
# snapshot_ids) must chunk against this limit instead of assuming the list
# stays small -- a multi-camera fleet or a large retention sweep can easily
# exceed 999 items, which previously raised sqlite3.OperationalError
# ("too many SQL variables") instead of degrading gracefully.
_SQLITE_IN_CLAUSE_CHUNK_SIZE = 500
# Page size for the keyset-paginated retention candidate scan below --
# distinct from the IN-clause chunk size above (this bounds one SELECT's
# result set, not the number of bound parameters).
_RETENTION_LOOKUP_BATCH_SIZE = 500
# Page size for the keyset-paginated pending-snapshot scan used by the
# InferenceService startup recovery sweep (#407) -- same rationale as
# _RETENTION_LOOKUP_BATCH_SIZE above: bounds one SELECT's result set so an
# unusually large pending/processing backlog after a restart can't build an
# unbounded single fetchall() result.
_PENDING_SNAPSHOT_BATCH_SIZE = 500


def _chunked(items: list[object], size: int) -> list[list[object]]:
    """Split `items` into consecutive chunks of at most `size` elements."""
    return [items[offset : offset + size] for offset in range(0, len(items), size)]


@dataclass(frozen=True, slots=True)
class DeviceLogRecord:
    id: int
    camera_id: str
    level: str
    message: str
    logged_at: datetime


@dataclass(frozen=True, slots=True)
class DesiredConfigRecord:
    camera_id: str
    version: int
    config: dict[str, object]
    updated_at: datetime
    updated_by: str
    last_acknowledged_version: int | None
    last_acknowledged_at: datetime | None
    last_acknowledged_message: str | None
    last_acknowledged_success: bool | None
    last_firmware_version: str | None
    last_free_heap: int | None


class DesiredConfigVersionConflict(Exception):
    def __init__(self, current_version: int, expected_version: int):
        self.current_version = current_version
        self.expected_version = expected_version
        super().__init__(
            f"expected_version {expected_version} does not match current version {current_version}"
        )


def _parse_datetime(value: str | None) -> datetime | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _camera_status(
    last_seen_at: datetime | None,
    expected_interval_seconds: int,
    *,
    now: datetime | None = None,
) -> str:
    if last_seen_at is None:
        return "offline"

    reference = now or datetime.now(tz=timezone.utc)
    age = reference - last_seen_at
    interval = max(expected_interval_seconds, 1)
    if age <= timedelta(seconds=interval * 2):
        return "healthy"
    if age <= timedelta(seconds=interval * 6):
        return "stale"
    return "offline"


class SQLiteMetadataStore:
    # Each OS thread gets its own sqlite3 connection via _local below, so
    # concurrent writers are common: an upload's
    # record_snapshot()/apply_upload_retention() can race a retention scan
    # or another camera's upload. WAL mode still serializes writers, and
    # without busy_timeout set, SQLite's default is to raise "database is
    # locked" (SQLITE_BUSY) immediately instead of retrying -- turning a
    # transient lock into a failed request (and, on /upload, a wasted
    # device wake/retry cycle) instead of a few milliseconds of wait.
    _BUSY_TIMEOUT_MS = 5000

    def __init__(self, db_path: str | Path, *, default_expected_interval_seconds: int = 300,
                 device_log_max_rows: int = 0, device_log_max_age_seconds: int = 0):
        for value in (device_log_max_rows, device_log_max_age_seconds):
            if type(value) is not int or not 0 <= value <= 2**63 - 1:
                raise ValueError("Device log budgets must be nonnegative integers")
        try:
            datetime.now(timezone.utc) - timedelta(seconds=device_log_max_age_seconds)
        except OverflowError as exc:
            raise ValueError("Device log age budget is too large") from exc
        self._device_log_max_rows = device_log_max_rows
        self._device_log_max_age_seconds = device_log_max_age_seconds
        if sqlite3.sqlite_version_info < _MIN_RETURNING_SQLITE_VERSION:
            detected_version = ".".join(str(part) for part in sqlite3.sqlite_version_info)
            raise RuntimeError(
                "SQLite 3.35.0 or newer is required for metadata writes; "
                f"detected {detected_version}"
            )

        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._default_expected_interval_seconds = default_expected_interval_seconds
        self._local = threading.local()
        self._shared_connection: sqlite3.Connection | None = None

        old_mask = os.umask(0o177)
        try:
            init_conn = sqlite3.connect(self.db_path, check_same_thread=True)
        finally:
            os.umask(old_mask)
        os.chmod(self.db_path, 0o600)
        try:
            init_conn.row_factory = sqlite3.Row
            init_conn.execute("PRAGMA journal_mode = WAL")
            init_conn.execute("PRAGMA synchronous = NORMAL")
            init_conn.execute(f"PRAGMA busy_timeout = {self._BUSY_TIMEOUT_MS}")
            self._initialize_schema(init_conn)
            self._migrate_schema(init_conn)
            with init_conn:
                init_conn.execute("PRAGMA foreign_keys = ON")
        finally:
            init_conn.close()

    def _get_connection(self) -> sqlite3.Connection:
        # Under a monkey-patched gevent worker (the only supported
        # production deployment -- Dockerfile, docs/deployment.md),
        # threading.local() becomes greenlet-local, not OS-thread-local:
        # gevent's WSGI server spawns a new greenlet per accepted
        # connection, so every request got its own fresh, never-reused
        # sqlite3 connection (and its own connect() + 3 PRAGMA statements)
        # instead of sharing the one connection the single real OS thread
        # this worker model actually provides (see #299). Outside that case
        # (tests, a dev server, a gthread worker), genuine OS threads exist
        # and sqlite3 connections (opened with check_same_thread=True)
        # aren't safe to share across them, so threading.local()'s
        # per-thread isolation is kept.
        #
        # Checked fresh on every call (is_module_patched() is just a dict
        # lookup) rather than cached once at construction: under `gunicorn
        # --preload` (script/server.py, gunicorn_preload_requested()),
        # __init__ runs in the master process before gunicorn forks
        # workers, and gevent.monkey.patch_all() only happens inside each
        # worker's own post-fork init_process() -- caching the pre-fork
        # (unpatched) result here would have made every worker fall back
        # to the per-greenlet behavior this fix exists to remove.
        if gevent_monkey.is_module_patched("threading"):
            if self._shared_connection is None:
                self._shared_connection = self._open_connection()
            return self._shared_connection
        conn = getattr(self._local, "connection", None)
        if conn is None:
            conn = self._open_connection()
            self._local.connection = conn
        return conn

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"PRAGMA busy_timeout = {self._BUSY_TIMEOUT_MS}")
        return conn

    def _migrate_schema(self, conn: sqlite3.Connection) -> None:
        # device_logs was introduced with ON DELETE CASCADE from the start, so only
        # snapshots needs a migration for databases created before this change.
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='snapshots'"
        ).fetchone()
        if row is not None and "ON DELETE CASCADE" not in row["sql"].upper():
            with conn:
                conn.execute(
                    """
                    CREATE TABLE snapshots_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        filename TEXT NOT NULL UNIQUE,
                        relative_path TEXT NOT NULL UNIQUE,
                        size INTEGER NOT NULL,
                        camera_id TEXT,
                        captured_at TEXT,
                        stored_at TEXT NOT NULL,
                        inference_status TEXT NOT NULL,
                        inference_error TEXT,
                        FOREIGN KEY(camera_id) REFERENCES cameras(camera_id) ON DELETE CASCADE
                    )
                    """
                )
                conn.execute("INSERT INTO snapshots_new SELECT * FROM snapshots")
                conn.execute("DROP TABLE snapshots")
                conn.execute("ALTER TABLE snapshots_new RENAME TO snapshots")

        detection_columns = {
            column["name"]
            for column in conn.execute("PRAGMA table_info(detections)").fetchall()
        }
        if "track_id" not in detection_columns:
            with conn:
                conn.execute("ALTER TABLE detections ADD COLUMN track_id INTEGER")

        # idx_detections_snapshot_score was never used by any query (nothing orders
        # or filters detections by score) and its leftmost column duplicates
        # idx_detections_snapshot_id, so it was pure write overhead on every
        # detection insert. Drop it for databases created before its removal.
        with conn:
            conn.execute("DROP INDEX IF EXISTS idx_detections_snapshot_score")

        # camera_ids_with_recent_errors() -- run on every "/" dashboard load
        # (script/routes.py's index()) -- filters/orders by (level,
        # logged_at) and selects only camera_id. The original 2-column
        # idx_device_logs_level_logged_at index can answer the WHERE/ORDER BY
        # from the index itself, but SQLite still had to fetch each matching
        # row from the table just to read camera_id (a non-covering "SEARCH
        # ... USING INDEX"). Extending the index with a trailing camera_id
        # column makes it covering ("SEARCH ... USING COVERING INDEX"), so
        # the whole query is answered from the index B-tree with no per-row
        # table lookups. Existing databases keep the old 2-column index
        # (CREATE INDEX IF NOT EXISTS is a no-op once an index with that name
        # exists, regardless of its columns), so it must be rebuilt here.
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' "
            "AND name='idx_device_logs_level_logged_at'"
        ).fetchone()
        if row is not None and row["sql"] is not None and "camera_id" not in row["sql"]:
            with conn:
                conn.execute("DROP INDEX idx_device_logs_level_logged_at")
                conn.execute(
                    "CREATE INDEX idx_device_logs_level_logged_at "
                    "ON device_logs(level, logged_at DESC, camera_id)"
                )

    def _initialize_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
                CREATE TABLE IF NOT EXISTS cameras (
                    camera_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    expected_interval_seconds INTEGER NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    filename TEXT NOT NULL UNIQUE,
                    relative_path TEXT NOT NULL UNIQUE,
                    size INTEGER NOT NULL,
                    camera_id TEXT,
                    captured_at TEXT,
                    stored_at TEXT NOT NULL,
                    inference_status TEXT NOT NULL,
                    inference_error TEXT,
                    FOREIGN KEY(camera_id) REFERENCES cameras(camera_id) ON DELETE CASCADE
                );



                -- Files of deleted cameras may stay on disk (delete_files=false);
                -- the startup index sync must not import them again (#672).
                CREATE TABLE IF NOT EXISTS deleted_snapshot_files (
                    filename TEXT PRIMARY KEY
                );

                CREATE TABLE IF NOT EXISTS videos (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    filename TEXT NOT NULL UNIQUE,
                    relative_path TEXT NOT NULL UNIQUE,
                    size INTEGER NOT NULL,
                    camera_id TEXT NOT NULL,
                    captured_at TEXT,
                    stored_at TEXT NOT NULL,
                    duration_ms INTEGER,
                    content_type TEXT NOT NULL,
                    sha256 TEXT,
                    processing_status TEXT NOT NULL DEFAULT 'skipped',
                    processing_error TEXT,
                    FOREIGN KEY(camera_id) REFERENCES cameras(camera_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_videos_camera_stored_at
                    ON videos(camera_id, stored_at DESC);
                CREATE INDEX IF NOT EXISTS idx_videos_stored_at
                    ON videos(stored_at DESC);

                CREATE TABLE IF NOT EXISTS detections (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    snapshot_id INTEGER NOT NULL,
                    label TEXT NOT NULL,
                    score REAL NOT NULL,
                    x1 REAL NOT NULL,
                    y1 REAL NOT NULL,
                    x2 REAL NOT NULL,
                    y2 REAL NOT NULL,
                    track_id INTEGER,
                    FOREIGN KEY(snapshot_id) REFERENCES snapshots(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS device_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    camera_id TEXT NOT NULL,
                    level TEXT NOT NULL,
                    message TEXT NOT NULL,
                    logged_at TEXT NOT NULL,
                    FOREIGN KEY(camera_id) REFERENCES cameras(camera_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_snapshots_camera_stored_at
                    ON snapshots(camera_id, stored_at DESC);
                CREATE INDEX IF NOT EXISTS idx_snapshots_stored_at
                    ON snapshots(stored_at DESC);
                CREATE INDEX IF NOT EXISTS idx_snapshots_inference_status
                    ON snapshots(inference_status);

                CREATE INDEX IF NOT EXISTS idx_detections_snapshot_id
                    ON detections(snapshot_id);

                CREATE INDEX IF NOT EXISTS idx_device_logs_camera_logged_at
                    ON device_logs(camera_id, logged_at DESC);
                CREATE INDEX IF NOT EXISTS idx_device_logs_logged_at
                    ON device_logs(logged_at);

                CREATE INDEX IF NOT EXISTS idx_device_logs_level_logged_at
                    ON device_logs(level, logged_at DESC, camera_id);

                CREATE INDEX IF NOT EXISTS idx_snapshots_inference_pending
                    ON snapshots(stored_at ASC)
                    WHERE inference_status = 'pending';

                CREATE TABLE IF NOT EXISTS camera_desired_configs (
                    camera_id TEXT PRIMARY KEY,
                    version INTEGER NOT NULL DEFAULT 1,
                    config_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    updated_by TEXT NOT NULL DEFAULT 'admin',
                    last_acknowledged_version INTEGER,
                    last_acknowledged_at TEXT,
                    last_acknowledged_message TEXT,
                    last_acknowledged_success INTEGER,
                    last_firmware_version TEXT,
                    last_free_heap INTEGER,
                    FOREIGN KEY(camera_id) REFERENCES cameras(camera_id) ON DELETE CASCADE
                );
                """
        )

    def _snapshot_from_row(
        self, row: sqlite3.Row, detections: tuple[DetectionRecord, ...] = ()
    ) -> SnapshotRecord:
        return SnapshotRecord(
            id=row["id"],
            filename=row["filename"],
            relative_path=row["relative_path"],
            size=row["size"],
            camera_id=row["camera_id"],
            captured_at=_parse_datetime(row["captured_at"]),
            stored_at=_parse_datetime(row["stored_at"]) or datetime.now(tz=timezone.utc),
            inference_status=row["inference_status"],
            inference_error=row["inference_error"],
            detections=detections,
        )

    def _video_from_row(self, row: sqlite3.Row) -> VideoRecord:
        return VideoRecord(
            id=row["id"],
            filename=row["filename"],
            relative_path=row["relative_path"],
            size=row["size"],
            camera_id=row["camera_id"],
            captured_at=_parse_datetime(row["captured_at"]),
            stored_at=_parse_datetime(row["stored_at"]) or datetime.now(tz=timezone.utc),
            duration_ms=row["duration_ms"],
            content_type=row["content_type"],
            sha256=row["sha256"],
            processing_status=row["processing_status"],
            processing_error=row["processing_error"],
        )

    def _camera_from_row(self, row: sqlite3.Row) -> CameraRecord:
        return CameraRecord(
            camera_id=row["camera_id"],
            display_name=row["display_name"],
            expected_interval_seconds=row["expected_interval_seconds"],
            first_seen_at=_parse_datetime(row["first_seen_at"]) or datetime.now(tz=timezone.utc),
            last_seen_at=_parse_datetime(row["last_seen_at"]) or datetime.now(tz=timezone.utc),
            is_active=bool(row["is_active"]),
        )

    def _upsert_camera_row(
        self, conn: sqlite3.Connection, camera_id: str, seen_at: datetime | None
    ) -> sqlite3.Row:
        """Upsert a camera row without opening its own transaction.

        Callers that need to write a related row (a snapshot, video, or
        device log) in the same commit should call this directly inside
        their own ``with conn:`` block instead of going through
        `ensure_camera`, which commits on its own and would otherwise turn
        one logical write into two separate SQLite transactions.
        """
        effective_seen_at = (seen_at or datetime.now(tz=timezone.utc)).astimezone(timezone.utc)
        seen_iso = effective_seen_at.isoformat()
        return conn.execute(
            """
            INSERT INTO cameras (
                camera_id, display_name, expected_interval_seconds, first_seen_at, last_seen_at, is_active
            ) VALUES (?, ?, ?, ?, ?, 1)
            ON CONFLICT(camera_id) DO UPDATE SET
                first_seen_at=CASE
                    WHEN excluded.first_seen_at < cameras.first_seen_at THEN excluded.first_seen_at
                    ELSE cameras.first_seen_at
                END,
                last_seen_at=CASE
                    WHEN excluded.last_seen_at > cameras.last_seen_at THEN excluded.last_seen_at
                    ELSE cameras.last_seen_at
                END,
                is_active=1
            RETURNING *
            """,
            (
                camera_id,
                camera_id,
                self._default_expected_interval_seconds,
                seen_iso,
                seen_iso,
            ),
        ).fetchone()

    def ensure_camera(self, camera_id: str, *, seen_at: datetime | None = None) -> CameraRecord:
        conn = self._get_connection()
        with conn:
            row = self._upsert_camera_row(conn, camera_id, seen_at)
        return self._camera_from_row(row)

    def record_snapshot(
        self, stored: StoredImage, *, default_pending: bool = True
    ) -> SnapshotRecord:
        inference_status = "pending" if default_pending and stored.device_id else "succeeded"
        conn = self._get_connection()
        with conn:
            if stored.device_id is not None:
                self._upsert_camera_row(conn, stored.device_id, stored.created_at)
            row = conn.execute(
                """
                INSERT INTO snapshots (
                    filename, relative_path, size, camera_id, captured_at, stored_at, inference_status, inference_error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT(filename) DO UPDATE SET
                    relative_path=excluded.relative_path,
                    size=excluded.size,
                    camera_id=excluded.camera_id,
                    captured_at=excluded.captured_at,
                    stored_at=excluded.stored_at
                RETURNING *
                """,
                (
                    stored.name,
                    stored.relative_path,
                    stored.size,
                    stored.device_id,
                    stored.captured_at.isoformat() if stored.captured_at else None,
                    stored.created_at.isoformat(),
                    inference_status,
                ),
            ).fetchone()
        return self._snapshot_from_row(row)

    def record_completed_snapshot(self, stored: StoredImage,
                                  detections: tuple[Detection, ...]) -> SnapshotRecord:
        """Atomically index an already-inferred representative; never requeue it.

        stored must be a newly owned UUID filename. Failure rolls back camera,
        snapshot, and detections together; the caller removes its new file.
        """
        if len(detections) > 300:
            raise ValueError("Too many representative detections")
        conn = self._get_connection()
        with conn:
            if stored.device_id is not None:
                self._upsert_camera_row(conn, stored.device_id, stored.created_at)
            row = conn.execute(
                """INSERT INTO snapshots
                (filename, relative_path, size, camera_id, captured_at, stored_at,
                 inference_status, inference_error)
                VALUES (?, ?, ?, ?, ?, ?, 'succeeded', NULL) RETURNING *""",
                (stored.name, stored.relative_path, stored.size, stored.device_id,
                 stored.captured_at.isoformat() if stored.captured_at else None,
                 stored.created_at.isoformat()),
            ).fetchone()
            conn.executemany(
                """INSERT INTO detections (snapshot_id, label, score, x1, y1, x2, y2, track_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                [(row["id"], d.label, d.score, d.x1, d.y1, d.x2, d.y2, d.track_id)
                 for d in detections],
            )
        return self._snapshot_from_row(row)

    def record_video(self, stored: StoredVideo) -> VideoRecord:
        conn = self._get_connection()
        with conn:
            self._upsert_camera_row(conn, stored.camera_id, stored.stored_at)
            row = conn.execute(
                """
                INSERT INTO videos (
                    filename, relative_path, size, camera_id, captured_at, stored_at,
                    duration_ms, content_type, sha256, processing_status, processing_error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'skipped', NULL)
                ON CONFLICT(filename) DO UPDATE SET
                    relative_path=excluded.relative_path,
                    size=excluded.size,
                    camera_id=excluded.camera_id,
                    captured_at=excluded.captured_at,
                    stored_at=excluded.stored_at,
                    duration_ms=excluded.duration_ms,
                    content_type=excluded.content_type,
                    sha256=excluded.sha256
                RETURNING *
                """,
                (
                    stored.name,
                    stored.relative_path,
                    stored.size,
                    stored.camera_id,
                    stored.captured_at.isoformat() if stored.captured_at else None,
                    stored.stored_at.isoformat(),
                    stored.duration_ms,
                    stored.content_type,
                    stored.sha256,
                ),
            ).fetchone()
        return self._video_from_row(row)

    def get_video(self, video_id: int, *, camera_id: str | None = None) -> VideoRecord | None:
        query = "SELECT * FROM videos WHERE id = ?"
        params: list[object] = [video_id]
        if camera_id is not None:
            query += " AND camera_id = ?"
            params.append(camera_id)
        conn = self._get_connection()
        row = conn.execute(query, tuple(params)).fetchone()
        if row is None:
            return None
        return self._video_from_row(row)

    def list_camera_videos(
        self,
        camera_id: str,
        *,
        limit: int = 20,
        offset: int = 0,
        before: int | None = None,
    ) -> list[VideoRecord]:
        query = "SELECT * FROM videos WHERE camera_id = ?"
        params: list[object] = [camera_id]
        if before is not None:
            query += " AND id < ?"
            params.append(before)
        query += " ORDER BY stored_at DESC, id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        conn = self._get_connection()
        rows = conn.execute(query, tuple(params)).fetchall()
        return [self._video_from_row(row) for row in rows]

    def list_videos(
        self,
        *,
        camera_id: str | None = None,
        limit: int = 50,
        before: int | None = None,
    ) -> list[VideoRecord]:
        query = "SELECT * FROM videos WHERE 1=1"
        params: list[object] = []
        if camera_id is not None:
            query += " AND camera_id = ?"
            params.append(camera_id)
        if before is not None:
            query += " AND id < ?"
            params.append(before)
        query += " ORDER BY stored_at DESC, id DESC LIMIT ?"
        params.append(limit)
        conn = self._get_connection()
        rows = conn.execute(query, tuple(params)).fetchall()
        return [self._video_from_row(row) for row in rows]

    def delete_videos_by_relative_paths(self, relative_paths: list[str]) -> int:
        if not relative_paths:
            return 0
        conn = self._get_connection()
        deleted = 0
        with conn:
            for chunk in _chunked(relative_paths, _SQLITE_IN_CLAUSE_CHUNK_SIZE):
                placeholders = ",".join("?" for _ in chunk)
                cursor = conn.execute(
                    f"DELETE FROM videos WHERE relative_path IN ({placeholders})",
                    tuple(chunk),
                )
                deleted += cursor.rowcount
        return deleted

    def _total_retention_bytes(self, table: str) -> int:
        conn = self._get_connection()
        total_row = conn.execute(
            f"SELECT COALESCE(SUM(size), 0) AS total FROM {table}"
        ).fetchone()
        return int(total_row["total"])

    def _iter_retention_candidates(
        self,
        table: str,
        *,
        exclude_relative_paths: set[str] | None = None,
        older_than: datetime | None = None,
        batch_size: int = _RETENTION_LOOKUP_BATCH_SIZE,
    ) -> Iterator[tuple[str, int, datetime]]:
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")

        conn = self._get_connection()
        exclude = exclude_relative_paths or set()
        cursor_stored_at: str | None = None
        cursor_id = 0

        while True:
            conditions: list[str] = []
            params: list[object] = []
            if older_than is not None:
                conditions.append("stored_at < ?")
                params.append(older_than.isoformat())
            if cursor_stored_at is not None:
                # Row value, not `stored_at > ? OR ...`: SQLite can only seek
                # the stored_at index with this form; the OR form rescans from
                # the oldest row on every batch.
                conditions.append("(stored_at, id) > (?, ?)")
                params.extend([cursor_stored_at, cursor_id])

            query = f"SELECT id, relative_path, size, stored_at FROM {table}"
            if conditions:
                query += " WHERE " + " AND ".join(conditions)
            query += " ORDER BY stored_at ASC, id ASC LIMIT ?"
            params.append(batch_size)
            rows = conn.execute(query, tuple(params)).fetchall()
            if not rows:
                return

            for row in rows:
                if row["relative_path"] in exclude:
                    continue
                yield (
                    row["relative_path"],
                    row["size"],
                    _parse_datetime(row["stored_at"]) or datetime.now(tz=timezone.utc),
                )

            last_row = rows[-1]
            cursor_stored_at = last_row["stored_at"]
            cursor_id = last_row["id"]
            if len(rows) < batch_size:
                return

    def iter_snapshot_retention_candidates(
        self,
        *,
        exclude_relative_paths: set[str] | None = None,
        older_than: datetime | None = None,
        batch_size: int = _RETENTION_LOOKUP_BATCH_SIZE,
    ) -> Iterator[tuple[str, int, datetime]]:
        return self._iter_retention_candidates(
            "snapshots",
            exclude_relative_paths=exclude_relative_paths,
            older_than=older_than,
            batch_size=batch_size,
        )

    def iter_video_retention_candidates(
        self,
        *,
        exclude_relative_paths: set[str] | None = None,
        older_than: datetime | None = None,
        batch_size: int = _RETENTION_LOOKUP_BATCH_SIZE,
    ) -> Iterator[tuple[str, int, datetime]]:
        return self._iter_retention_candidates(
            "videos",
            exclude_relative_paths=exclude_relative_paths,
            older_than=older_than,
            batch_size=batch_size,
        )

    def list_snapshot_retention_candidates(
        self, *, exclude_relative_paths: set[str] | None = None
    ) -> tuple[list[tuple[str, int, datetime]], int]:
        """Snapshot rows for retention decisions, sourced from the index
        instead of a filesystem walk (#200 / #225 / #246 / #260).

        Returns ``(candidates, total_bytes)``: ``candidates`` is
        ``(relative_path, size, stored_at)`` for every indexed snapshot
        except ``exclude_relative_paths`` (the file that just triggered the
        scan, which retention must never evict on its own upload), ordered
        oldest-first by ``stored_at`` so callers can evict from the front
        until they're back under quota/age limits. ``total_bytes`` sums
        *every* indexed snapshot's size, including excluded ones, matching
        what a full `list_images()` walk would have summed.
        """
        candidates = list(
            self.iter_snapshot_retention_candidates(
                exclude_relative_paths=exclude_relative_paths,
            )
        )
        return candidates, self._total_retention_bytes("snapshots")

    def list_video_retention_candidates(
        self, *, exclude_relative_paths: set[str] | None = None
    ) -> tuple[list[tuple[str, int, datetime]], int]:
        """Video counterpart of list_snapshot_retention_candidates()."""
        candidates = list(
            self.iter_video_retention_candidates(
                exclude_relative_paths=exclude_relative_paths,
            )
        )
        return candidates, self._total_retention_bytes("videos")

    def filter_new_filenames(self, names: list[str]) -> set[str]:
        """Return the subset of `names` neither present in the snapshots
        table nor left behind by a deleted camera.

        Only checks whether *these* on-disk filenames already exist in the
        index, instead of materializing the entire (potentially huge)
        snapshots table into a Python set. `filename` is UNIQUE/indexed, so
        each chunked lookup is an indexed query, not a table scan, and the
        memory/row count is bounded by the on-disk listing rather than the
        historical size of the snapshots table.

        Callers such as `sync_storage_index()` use this to decide which
        images are genuinely new; `app.py`'s startup path also calls this
        directly (with cheap filename-only listing) so it can skip
        `stat()`-ing files that are already indexed (see #383).
        """
        if not names:
            return set()
        conn = self._get_connection()
        existing: set[str] = set()
        for chunk in _chunked(names, _SQLITE_IN_CLAUSE_CHUNK_SIZE):
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT filename FROM snapshots WHERE filename IN ({placeholders}) "
                "UNION ALL "
                f"SELECT filename FROM deleted_snapshot_files WHERE filename IN ({placeholders})",
                tuple(chunk) * 2,
            ).fetchall()
            existing.update(row[0] for row in rows)
        return {name for name in names if name not in existing}

    def sync_storage_index(
        self,
        images: list[StoredImage],
        *,
        hydrate_metadata: Callable[[str], tuple[str | None, datetime | None]] | None = None,
    ) -> None:
        if not images:
            return
        new_names = self.filter_new_filenames([img.name for img in images])
        new_images = [img for img in images if img.name in new_names]
        if not new_images:
            return
        # `images` may have been listed with include_metadata=False (the
        # caller only needs `name` for the existence check above) — hydrate
        # device_id/captured_at here, one metadata-sidecar read per image,
        # but only for the handful that turn out to actually be new instead
        # of every image on disk.
        if hydrate_metadata is not None:
            hydrated = []
            for img in new_images:
                device_id, captured_at = hydrate_metadata(img.relative_path)
                hydrated.append(replace(img, device_id=device_id, captured_at=captured_at))
            new_images = hydrated
        for img in new_images:
            if img.device_id is not None:
                self.ensure_camera(img.device_id, seen_at=img.created_at)
        rows = [
            (
                img.name,
                img.relative_path,
                img.size,
                img.device_id,
                img.captured_at.isoformat() if img.captured_at else None,
                img.created_at.isoformat(),
                "succeeded",
            )
            for img in new_images
        ]
        conn = self._get_connection()
        with conn:
            conn.executemany(
                """
                INSERT OR IGNORE INTO snapshots
                    (filename, relative_path, size, camera_id, captured_at, stored_at, inference_status, inference_error)
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                rows,
            )

    def delete_snapshots_by_relative_paths(self, relative_paths: list[str]) -> int:
        if not relative_paths:
            return 0
        conn = self._get_connection()
        deleted = 0
        with conn:
            for chunk in _chunked(relative_paths, _SQLITE_IN_CLAUSE_CHUNK_SIZE):
                placeholders = ",".join("?" for _ in chunk)
                cursor = conn.execute(
                    f"DELETE FROM snapshots WHERE relative_path IN ({placeholders})",
                    tuple(chunk),
                )
                deleted += cursor.rowcount
        return deleted

    def ping(self) -> None:
        conn = self._get_connection()
        conn.execute("SELECT 1")

    def total_snapshot_count(self) -> int:
        conn = self._get_connection()
        row = conn.execute("SELECT COUNT(*) AS count FROM snapshots").fetchone()
        return int(row["count"])

    def count_snapshots(
        self,
        *,
        camera_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> int:
        query = "SELECT COUNT(*) AS count FROM snapshots WHERE 1 = 1"
        params: list[object] = []
        if camera_id is not None:
            query += " AND camera_id = ?"
            params.append(camera_id)
        if since is not None:
            query += " AND stored_at >= ?"
            params.append(since.astimezone(timezone.utc).isoformat())
        if until is not None:
            query += " AND stored_at <= ?"
            params.append(until.astimezone(timezone.utc).isoformat())
        conn = self._get_connection()
        row = conn.execute(query, tuple(params)).fetchone()
        return int(row["count"])

    def list_recent_snapshots(
        self,
        *,
        limit: int | None = None,
        offset: int = 0,
        before: tuple[str, int] | None = None,
        camera_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        include_detections: bool = True,
    ) -> list[SnapshotRecord]:
        query = "SELECT * FROM snapshots WHERE 1 = 1"
        params: list[object] = []
        if camera_id is not None:
            query += " AND camera_id = ?"
            params.append(camera_id)
        if since is not None:
            query += " AND stored_at >= ?"
            params.append(since.astimezone(timezone.utc).isoformat())
        if until is not None:
            query += " AND stored_at <= ?"
            params.append(until.astimezone(timezone.utc).isoformat())
        if before is not None:
            before_stored_at, before_id = before
            query += " AND (stored_at < ? OR (stored_at = ? AND id < ?))"
            params.extend([before_stored_at, before_stored_at, before_id])
        query += " ORDER BY stored_at DESC, id DESC"
        if limit is not None:
            query += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        conn = self._get_connection()
        rows = conn.execute(query, tuple(params)).fetchall()
        detections = (
            self._detections_by_snapshot_id([row["id"] for row in rows])
            if include_detections
            else {}
        )
        return [self._snapshot_from_row(row, detections.get(row["id"], ())) for row in rows]

    def list_recent_snapshots_page(
        self,
        *,
        limit: int,
        offset: int = 0,
        before: tuple[str, int] | None = None,
        camera_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        include_detections: bool = True,
    ) -> tuple[list[SnapshotRecord], int]:
        """Like list_recent_snapshots(), but also returns the total number
        of matching rows without a separate COUNT(*) round trip (#342).

        Uses SQLite's ``COUNT(*) OVER()`` window function so the total is
        computed by the same query that fetches the page. When the page
        itself comes back empty (e.g. an out-of-range offset) the window
        function has no row to attach the total to, so this falls back to
        a plain count_snapshots() call for that edge case only.
        """
        query = "SELECT *, COUNT(*) OVER() AS total_count FROM snapshots WHERE 1 = 1"
        params: list[object] = []
        if camera_id is not None:
            query += " AND camera_id = ?"
            params.append(camera_id)
        if since is not None:
            query += " AND stored_at >= ?"
            params.append(since.astimezone(timezone.utc).isoformat())
        if until is not None:
            query += " AND stored_at <= ?"
            params.append(until.astimezone(timezone.utc).isoformat())
        if before is not None:
            before_stored_at, before_id = before
            query += " AND (stored_at < ? OR (stored_at = ? AND id < ?))"
            params.extend([before_stored_at, before_stored_at, before_id])
        query += " ORDER BY stored_at DESC, id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        conn = self._get_connection()
        rows = conn.execute(query, tuple(params)).fetchall()
        if rows:
            total = int(rows[0]["total_count"])
        else:
            total = self.count_snapshots(camera_id=camera_id, since=since, until=until)

        detections = (
            self._detections_by_snapshot_id([row["id"] for row in rows])
            if include_detections
            else {}
        )
        snapshots = [self._snapshot_from_row(row, detections.get(row["id"], ())) for row in rows]
        return snapshots, total

    def get_camera(self, camera_id: str) -> CameraRecord | None:
        conn = self._get_connection()
        row = conn.execute(
            "SELECT * FROM cameras WHERE camera_id = ?",
            (camera_id,),
        ).fetchone()
        if row is None:
            return None
        return self._camera_from_row(row)

    def update_camera(
        self,
        camera_id: str,
        *,
        display_name: str | None = None,
        expected_interval_seconds: int | None = None,
    ) -> CameraRecord | None:
        """Apply a partial update (None fields left unchanged) to a camera row.

        Previously did a SELECT to read current values (to fill in the
        unchanged fields) + UPDATE + a second SELECT to return the new state
        -- three round trips for what `PATCH /api/cameras/<id>` (routes.py)
        does on every call, including the common all-fields-None no-op path
        (see test_patch_camera_with_no_fields_is_idempotent). SQLite's
        COALESCE(?, column) lets the UPDATE itself decide which columns to
        keep, and RETURNING * (already used elsewhere in this module, e.g.
        _upsert_camera_row/record_snapshot/record_device_log) hands back the
        post-update row in the same statement, so a missing camera_id (no
        row updated) and the new state are both determined by one query.
        """
        conn = self._get_connection()
        with conn:
            row = conn.execute(
                """
                UPDATE cameras
                SET display_name = COALESCE(?, display_name),
                    expected_interval_seconds = COALESCE(?, expected_interval_seconds)
                WHERE camera_id = ?
                RETURNING *
                """,
                (display_name, expected_interval_seconds, camera_id),
            ).fetchone()
        if row is None:
            return None
        return self._camera_from_row(row)

    def delete_camera(self, camera_id: str) -> bool:
        conn = self._get_connection()
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO deleted_snapshot_files (filename) "
                "SELECT filename FROM snapshots WHERE camera_id = ?",
                (camera_id,),
            )
            cursor = conn.execute(
                "DELETE FROM cameras WHERE camera_id = ?",
                (camera_id,),
            )
        return cursor.rowcount > 0

    def list_camera_last_seen(self) -> list[tuple[str, datetime | None]]:
        """Lightweight camera_id/last_seen_at listing for /metrics.

        Unlike list_camera_summaries(), this skips the per-camera latest
        snapshot and detection lookups (window function + join scans) that
        callers who only need the last-seen timestamp don't use.
        """
        conn = self._get_connection()
        rows = conn.execute("SELECT camera_id, last_seen_at FROM cameras").fetchall()
        return [(row["camera_id"], _parse_datetime(row["last_seen_at"])) for row in rows]

    def count_cameras(self) -> int:
        conn = self._get_connection()
        row = conn.execute("SELECT COUNT(*) AS count FROM cameras").fetchone()
        return int(row["count"])

    def list_camera_summaries(
        self,
        *,
        limit: int | None = None,
        offset: int = 0,
        include_detections: bool = True,
        include_latest_detection_at: bool = True,
    ) -> list[CameraSummary]:
        """List camera summaries, one latest-snapshot row per camera.

        `include_detections` and `include_latest_detection_at` gate the two
        extra per-camera lookups below independently, mirroring the
        `include_detections` flag other listing methods already support
        (e.g. `get_snapshot()`, `list_recent_snapshots_page()`). Callers that
        don't render one of these fields should opt out instead of paying for
        it on every call:

        - `GET /` (`index()` in routes.py) renders neither
          `latest_snapshot.detections` nor `latest_detection_at` --
          `templates/index.html` has no reference to either field -- so it
          passes both flags `False` and skips both extra lookups entirely.
        - `GET /cameras` (`list_cameras()`) renders `latest_snapshot.
          detections` (a per-card detection count) but not
          `latest_detection_at`, so it only opts out of the latter.
        - `GET /api/cameras` (`api_cameras()`) serializes both fields in its
          JSON response and keeps the defaults.
        """
        conn = self._get_connection()
        query = "SELECT * FROM cameras ORDER BY last_seen_at DESC, camera_id ASC"
        params: list[int] = []
        if limit is not None:
            query += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        camera_rows = conn.execute(query, tuple(params)).fetchall()

        if not camera_rows:
            return []

        camera_ids = [row["camera_id"] for row in camera_rows]

        # camera_ids can grow past SQLite's bound-parameter limit for a
        # larger camera fleet, so both lookups below are chunked
        # (_SQLITE_IN_CLAUSE_CHUNK_SIZE) and their results merged, instead of
        # binding every camera_id into a single IN (...) clause.
        snapshot_rows = []
        detection_rows = []
        for chunk in _chunked(camera_ids, _SQLITE_IN_CLAUSE_CHUNK_SIZE):
            placeholders = ",".join("?" for _ in chunk)
            # A ROW_NUMBER() OVER (PARTITION BY camera_id ...) here would force
            # SQLite to materialize every row of each camera's partition before
            # it can filter rn = 1, so it can't use idx_snapshots_camera_stored_at
            # as anything but a non-covering per-camera search. Grouping by
            # MAX(stored_at) first lets SQLite answer that aggregate straight
            # from the index (one seek per camera_id), then the join back onto
            # snapshots is an indexed equality lookup for just the winning rows.
            snapshot_rows.extend(
                conn.execute(
                    f"""
                    SELECT s.*
                    FROM snapshots s
                    JOIN (
                        SELECT camera_id, MAX(stored_at) AS latest_stored_at
                        FROM snapshots
                        WHERE camera_id IN ({placeholders})
                        GROUP BY camera_id
                    ) latest
                      ON latest.camera_id = s.camera_id
                     AND latest.latest_stored_at = s.stored_at
                    """,
                    chunk,
                ).fetchall()
            )
            if include_latest_detection_at:
                detection_rows.extend(
                    conn.execute(
                        f"""
                        SELECT snapshots.camera_id, MAX(snapshots.stored_at) AS latest_detection_at
                        FROM detections
                        JOIN snapshots ON snapshots.id = detections.snapshot_id
                        WHERE snapshots.camera_id IN ({placeholders})
                        GROUP BY snapshots.camera_id
                        """,
                        chunk,
                    ).fetchall()
                )

        detections_by_id = (
            self._detections_by_snapshot_id([row["id"] for row in snapshot_rows])
            if include_detections
            else {}
        )
        latest_snapshot_by_camera: dict[str, SnapshotRecord] = {
            row["camera_id"]: self._snapshot_from_row(row, detections_by_id.get(row["id"], ()))
            for row in snapshot_rows
        }
        latest_detection_by_camera: dict[str, datetime] = {
            row["camera_id"]: dt
            for row in detection_rows
            if (dt := _parse_datetime(row["latest_detection_at"])) is not None
        }

        summaries: list[CameraSummary] = []
        for row in camera_rows:
            camera = self._camera_from_row(row)
            summaries.append(
                CameraSummary(
                    camera=camera,
                    latest_snapshot=latest_snapshot_by_camera.get(camera.camera_id),
                    latest_detection_at=latest_detection_by_camera.get(camera.camera_id),
                    status=_camera_status(camera.last_seen_at, camera.expected_interval_seconds),
                )
            )
        return summaries

    def count_camera_snapshots(
        self,
        camera_id: str,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> int:
        return self.count_snapshots(camera_id=camera_id, since=since, until=until)

    def list_camera_snapshots(
        self,
        camera_id: str,
        *,
        limit: int = 20,
        offset: int = 0,
        before: tuple[str, int] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[SnapshotRecord]:
        query = "SELECT * FROM snapshots WHERE camera_id = ?"
        params: list[object] = [camera_id]
        if since is not None:
            query += " AND stored_at >= ?"
            params.append(since.astimezone(timezone.utc).isoformat())
        if until is not None:
            query += " AND stored_at <= ?"
            params.append(until.astimezone(timezone.utc).isoformat())
        if before is not None:
            before_stored_at, before_id = before
            query += " AND (stored_at < ? OR (stored_at = ? AND id < ?))"
            params.extend([before_stored_at, before_stored_at, before_id])
        query += " ORDER BY stored_at DESC, id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        conn = self._get_connection()
        rows = conn.execute(query, tuple(params)).fetchall()
        detections = self._detections_by_snapshot_id([row["id"] for row in rows])
        return [self._snapshot_from_row(row, detections.get(row["id"], ())) for row in rows]

    def list_camera_snapshots_page(
        self,
        camera_id: str,
        *,
        limit: int,
        offset: int = 0,
        before: tuple[str, int] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        include_detections: bool = True,
    ) -> tuple[list[SnapshotRecord], int]:
        """Like list_camera_snapshots(), but also returns the total number
        of matching rows without a separate COUNT(*) round trip (#342).

        `GET /api/cameras/<camera_id>/snapshots` previously called
        count_camera_snapshots() and list_camera_snapshots() back to back on
        every request, so every page load paid for two full scans of the
        camera_id index instead of one. See list_recent_snapshots_page() for
        why COUNT(*) OVER() is used and when it falls back to a plain
        count_camera_snapshots() call (an out-of-range offset leaves the
        window with no row to attach the total to).
        """
        query = "SELECT *, COUNT(*) OVER() AS total_count FROM snapshots WHERE camera_id = ?"
        params: list[object] = [camera_id]
        if since is not None:
            query += " AND stored_at >= ?"
            params.append(since.astimezone(timezone.utc).isoformat())
        if until is not None:
            query += " AND stored_at <= ?"
            params.append(until.astimezone(timezone.utc).isoformat())
        if before is not None:
            before_stored_at, before_id = before
            query += " AND (stored_at < ? OR (stored_at = ? AND id < ?))"
            params.extend([before_stored_at, before_stored_at, before_id])
        query += " ORDER BY stored_at DESC, id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        conn = self._get_connection()
        rows = conn.execute(query, tuple(params)).fetchall()
        if rows:
            total = int(rows[0]["total_count"])
        else:
            total = self.count_camera_snapshots(camera_id, since=since, until=until)

        detections = (
            self._detections_by_snapshot_id([row["id"] for row in rows])
            if include_detections
            else {}
        )
        snapshots = [self._snapshot_from_row(row, detections.get(row["id"], ())) for row in rows]
        return snapshots, total

    def _detection_where_clause(
        self,
        *,
        camera_id: str | None = None,
        since: datetime | None = None,
        confidence_min: float | None = None,
        before: tuple[str, int, int] | None = None,
    ) -> tuple[str, list[object]]:
        where = "WHERE 1 = 1"
        params: list[object] = []
        if camera_id is not None:
            where += " AND snapshots.camera_id = ?"
            params.append(camera_id)
        if since is not None:
            where += " AND snapshots.stored_at >= ?"
            params.append(since.astimezone(timezone.utc).isoformat())
        if confidence_min is not None:
            where += " AND detections.score >= ?"
            params.append(confidence_min)
        if before is not None:
            before_stored_at, before_snapshot_id, before_detection_id = before
            where += """
                AND (
                    snapshots.stored_at < ?
                    OR (
                        snapshots.stored_at = ?
                        AND (
                            snapshots.id < ?
                            OR (snapshots.id = ? AND detections.id < ?)
                        )
                    )
                )
            """
            params.extend(
                [
                    before_stored_at,
                    before_stored_at,
                    before_snapshot_id,
                    before_snapshot_id,
                    before_detection_id,
                ]
            )
        return where, params

    def count_detections(
        self,
        *,
        camera_id: str | None = None,
        since: datetime | None = None,
        confidence_min: float | None = None,
    ) -> int:
        where, params = self._detection_where_clause(
            camera_id=camera_id, since=since, confidence_min=confidence_min
        )
        query = f"""
            SELECT COUNT(*) AS count
            FROM detections
            JOIN snapshots ON snapshots.id = detections.snapshot_id
            {where}
        """
        conn = self._get_connection()
        row = conn.execute(query, tuple(params)).fetchone()
        return int(row["count"])

    def list_detections(
        self,
        *,
        camera_id: str | None = None,
        since: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
        before: tuple[str, int, int] | None = None,
        confidence_min: float | None = None,
    ) -> list[dict[str, object]]:
        where, params = self._detection_where_clause(
            camera_id=camera_id,
            since=since,
            confidence_min=confidence_min,
            before=before,
        )
        query = f"""
            SELECT
                detections.id AS detection_id,
                snapshots.id AS snapshot_id,
                detections.label,
                detections.score,
                detections.x1,
                detections.y1,
                detections.x2,
                detections.y2,
                detections.track_id,
                snapshots.filename,
                snapshots.camera_id,
                snapshots.captured_at,
                snapshots.stored_at
            FROM detections
            JOIN snapshots ON snapshots.id = detections.snapshot_id
            {where}
            ORDER BY snapshots.stored_at DESC, snapshots.id DESC, detections.id DESC
            LIMIT ? OFFSET ?
        """
        params.extend([limit, offset])

        conn = self._get_connection()
        rows = conn.execute(query, tuple(params)).fetchall()

        return [
            {
                "detection_id": row["detection_id"],
                "snapshot_id": row["snapshot_id"],
                "label": row["label"],
                "score": row["score"],
                "bbox": [row["x1"], row["y1"], row["x2"], row["y2"]],
                "track_id": row["track_id"],
                "filename": row["filename"],
                "camera_id": row["camera_id"],
                "captured_at": row["captured_at"],
                "stored_at": row["stored_at"],
            }
            for row in rows
        ]

    def list_detections_page(
        self,
        *,
        camera_id: str | None = None,
        since: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
        before: tuple[str, int, int] | None = None,
        confidence_min: float | None = None,
    ) -> tuple[list[dict[str, object]], int]:
        """Like list_detections(), but also returns the total number of
        matching rows without a separate COUNT(*) round trip (#342).

        See list_recent_snapshots_page() for why COUNT(*) OVER() is used
        and when it falls back to a plain count_detections() call.
        """
        where, params = self._detection_where_clause(
            camera_id=camera_id,
            since=since,
            confidence_min=confidence_min,
            before=before,
        )
        query = f"""
            SELECT
                detections.id AS detection_id,
                snapshots.id AS snapshot_id,
                detections.label,
                detections.score,
                detections.x1,
                detections.y1,
                detections.x2,
                detections.y2,
                detections.track_id,
                snapshots.filename,
                snapshots.camera_id,
                snapshots.captured_at,
                snapshots.stored_at,
                COUNT(*) OVER() AS total_count
            FROM detections
            JOIN snapshots ON snapshots.id = detections.snapshot_id
            {where}
            ORDER BY snapshots.stored_at DESC, snapshots.id DESC, detections.id DESC
            LIMIT ? OFFSET ?
        """
        params.extend([limit, offset])

        conn = self._get_connection()
        rows = conn.execute(query, tuple(params)).fetchall()
        if rows:
            total = int(rows[0]["total_count"])
        else:
            total = self.count_detections(
                camera_id=camera_id, since=since, confidence_min=confidence_min
            )

        detections = [
            {
                "detection_id": row["detection_id"],
                "snapshot_id": row["snapshot_id"],
                "label": row["label"],
                "score": row["score"],
                "bbox": [row["x1"], row["y1"], row["x2"], row["y2"]],
                "track_id": row["track_id"],
                "filename": row["filename"],
                "camera_id": row["camera_id"],
                "captured_at": row["captured_at"],
                "stored_at": row["stored_at"],
            }
            for row in rows
        ]
        return detections, total

    def list_pending_snapshot_ids(self, *, limit: int | None = None) -> list[int]:
        conn = self._get_connection()
        query = """
            SELECT id
            FROM snapshots
            WHERE inference_status = 'pending'
            ORDER BY stored_at ASC
        """
        params: tuple[object, ...] = ()
        if limit is not None:
            query += " LIMIT ?"
            params = (limit,)
        rows = conn.execute(query, params).fetchall()
        return [int(row["id"]) for row in rows]

    def iter_pending_snapshot_ids(
        self, *, batch_size: int = _PENDING_SNAPSHOT_BATCH_SIZE
    ) -> Iterator[int]:
        """Yield every pending snapshot id, oldest-first, keyset-paginated in
        batches of at most `batch_size` (mirrors `_iter_retention_candidates`).

        Unlike `list_pending_snapshot_ids(limit=None)`, this never holds more
        than one batch's worth of rows in memory at a time, so
        `InferenceService.start()`'s startup recovery sweep has a bounded
        memory footprint regardless of how large the pending/processing
        backlog has grown (#407).
        """
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")

        conn = self._get_connection()
        cursor_stored_at: str | None = None
        cursor_id = 0

        while True:
            conditions = ["inference_status = 'pending'"]
            params: list[object] = []
            if cursor_stored_at is not None:
                conditions.append("(stored_at, id) > (?, ?)")
                params.extend([cursor_stored_at, cursor_id])

            # Without the hint SQLite picks idx_snapshots_inference_status and
            # sorts the whole pending backlog for every batch.
            query = (
                "SELECT id, stored_at FROM snapshots "
                "INDEXED BY idx_snapshots_inference_pending WHERE " + " AND ".join(conditions)
            )
            query += " ORDER BY stored_at ASC, id ASC LIMIT ?"
            params.append(batch_size)
            rows = conn.execute(query, tuple(params)).fetchall()
            if not rows:
                return

            for row in rows:
                yield int(row["id"])

            last_row = rows[-1]
            cursor_stored_at = last_row["stored_at"]
            cursor_id = last_row["id"]
            if len(rows) < batch_size:
                return

    def reset_processing_snapshots(self) -> None:
        conn = self._get_connection()
        with conn:
            conn.execute(
                """
                UPDATE snapshots
                SET inference_status = 'pending', inference_error = NULL
                WHERE inference_status = 'processing'
                """
            )

    def get_snapshot(
        self, snapshot_id: int, *, include_detections: bool = True
    ) -> SnapshotRecord | None:
        conn = self._get_connection()
        row = conn.execute(
            "SELECT * FROM snapshots WHERE id = ?",
            (snapshot_id,),
        ).fetchone()
        if row is None:
            return None
        if not include_detections:
            # InferenceService.process_snapshot() (script/inference.py) is the
            # hot-path caller: it looks up a snapshot right after it was
            # recorded, before any detection has run, purely to read
            # relative_path/camera_id -- detections on the returned record are
            # never used there. A snapshot in that state can never have
            # detection rows yet (mark_snapshot_result()/mark_snapshot_skipped()
            # are the only writers, and both run strictly after this lookup),
            # so the chunked detections query below was a guaranteed-empty
            # round trip on every single inference run (analogous to #286's
            # list_recent_snapshots() fix). Callers that do need detections
            # (get_snapshot() call sites in routes.py/tests) keep the default.
            return self._snapshot_from_row(row)
        detections = self._detections_by_snapshot_id([snapshot_id])
        return self._snapshot_from_row(row, detections.get(snapshot_id, ()))

    def get_snapshot_by_filename(self, filename: str) -> SnapshotRecord | None:
        conn = self._get_connection()
        row = conn.execute(
            "SELECT * FROM snapshots WHERE filename = ?",
            (filename,),
        ).fetchone()
        if row is None:
            return None
        return self._snapshot_from_row(row)

    def mark_snapshot_processing(self, snapshot_id: int) -> None:
        conn = self._get_connection()
        with conn:
            conn.execute(
                """
                UPDATE snapshots
                SET inference_status = 'processing', inference_error = NULL
                WHERE id = ?
                """,
                (snapshot_id,),
            )

    def mark_snapshot_skipped(self, snapshot_id: int, *, reason: str | None = None) -> None:
        conn = self._get_connection()
        with conn:
            conn.execute(
                """
                UPDATE snapshots
                SET inference_status = 'skipped', inference_error = ?
                WHERE id = ?
                """,
                (reason, snapshot_id),
            )
            conn.execute(
                "DELETE FROM detections WHERE snapshot_id = ?",
                (snapshot_id,),
            )

    def mark_snapshot_result(
        self,
        snapshot_id: int,
        *,
        detections: list[Detection],
        error: str | None = None,
    ) -> None:
        status = "failed" if error else "succeeded"
        conn = self._get_connection()
        with conn:
            conn.execute(
                """
                UPDATE snapshots
                SET inference_status = ?, inference_error = ?
                WHERE id = ?
                """,
                (status, error, snapshot_id),
            )
            conn.execute(
                "DELETE FROM detections WHERE snapshot_id = ?",
                (snapshot_id,),
            )
            if detections:
                conn.executemany(
                    """
                    INSERT INTO detections (
                        snapshot_id, label, score, x1, y1, x2, y2, track_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            snapshot_id,
                            detection.label,
                            detection.score,
                            detection.x1,
                            detection.y1,
                            detection.x2,
                            detection.y2,
                            detection.track_id,
                        )
                        for detection in detections
                    ],
                )

    def _detections_by_snapshot_id(
        self,
        snapshot_ids: list[int],
    ) -> dict[int, tuple[DetectionRecord, ...]]:
        if not snapshot_ids:
            return {}

        conn = self._get_connection()
        rows = []
        for chunk in _chunked(snapshot_ids, _SQLITE_IN_CLAUSE_CHUNK_SIZE):
            placeholders = ",".join("?" for _ in chunk)
            query = f"""
                SELECT snapshot_id, label, score, x1, y1, x2, y2, track_id
                FROM detections
                WHERE snapshot_id IN ({placeholders})
                ORDER BY id ASC
            """
            rows.extend(conn.execute(query, tuple(chunk)).fetchall())

        grouped: dict[int, list[DetectionRecord]] = {
            snapshot_id: [] for snapshot_id in snapshot_ids
        }
        for row in rows:
            grouped[row["snapshot_id"]].append(
                DetectionRecord(
                    label=row["label"],
                    score=row["score"],
                    x1=row["x1"],
                    y1=row["y1"],
                    x2=row["x2"],
                    y2=row["y2"],
                    track_id=row["track_id"],
                )
            )
        return {snapshot_id: tuple(records) for snapshot_id, records in grouped.items()}

    def _desired_config_from_row(self, row: sqlite3.Row) -> DesiredConfigRecord:
        success_raw = row["last_acknowledged_success"]
        return DesiredConfigRecord(
            camera_id=row["camera_id"],
            version=int(row["version"]),
            config=json.loads(row["config_json"]),
            updated_at=_parse_datetime(row["updated_at"]) or datetime.now(tz=timezone.utc),
            updated_by=row["updated_by"],
            last_acknowledged_version=row["last_acknowledged_version"],
            last_acknowledged_at=_parse_datetime(row["last_acknowledged_at"]),
            last_acknowledged_message=row["last_acknowledged_message"],
            last_acknowledged_success=None if success_raw is None else bool(success_raw),
            last_firmware_version=row["last_firmware_version"],
            last_free_heap=row["last_free_heap"],
        )

    def get_desired_config(self, camera_id: str) -> DesiredConfigRecord | None:
        conn = self._get_connection()
        row = conn.execute(
            "SELECT * FROM camera_desired_configs WHERE camera_id = ?",
            (camera_id,),
        ).fetchone()
        if row is None:
            return None
        return self._desired_config_from_row(row)

    def upsert_desired_config(
        self,
        camera_id: str,
        config: dict[str, object],
        *,
        expected_version: int | None = None,
        updated_by: str = "admin",
    ) -> DesiredConfigRecord:
        now = datetime.now(tz=timezone.utc).isoformat()
        config_json = json.dumps(config, sort_keys=True, separators=(",", ":"))
        self.ensure_camera(camera_id)
        conn = self._get_connection()
        with conn:
            current = conn.execute(
                "SELECT version FROM camera_desired_configs WHERE camera_id = ?",
                (camera_id,),
            ).fetchone()
            if current is None:
                if expected_version is not None and expected_version != 0:
                    raise DesiredConfigVersionConflict(0, expected_version)
                version = 1
                conn.execute(
                    """
                    INSERT INTO camera_desired_configs (
                        camera_id, version, config_json, updated_at, updated_by
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (camera_id, version, config_json, now, updated_by),
                )
            else:
                current_version = int(current["version"])
                if expected_version is not None and expected_version != current_version:
                    raise DesiredConfigVersionConflict(current_version, expected_version)
                version = current_version + 1
                conn.execute(
                    """
                    UPDATE camera_desired_configs
                    SET version = ?, config_json = ?, updated_at = ?, updated_by = ?
                    WHERE camera_id = ?
                    """,
                    (version, config_json, now, updated_by, camera_id),
                )
        record = self.get_desired_config(camera_id)
        if record is None:  # pragma: no cover
            raise RuntimeError("desired config upsert failed")
        return record

    def record_desired_config_ack(
        self,
        camera_id: str,
        *,
        version: int,
        applied: bool,
        message: str | None = None,
        firmware_version: str | None = None,
        free_heap: int | None = None,
        clear_one_shot_requests: bool = True,
    ) -> DesiredConfigRecord | None:
        now = datetime.now(tz=timezone.utc).isoformat()
        conn = self._get_connection()
        with conn:
            row = conn.execute(
                "SELECT * FROM camera_desired_configs WHERE camera_id = ?",
                (camera_id,),
            ).fetchone()
            if row is None:
                return None
            current_version = int(row["version"])
            if current_version != version:
                raise DesiredConfigVersionConflict(current_version, version)
            config = json.loads(row["config_json"])
            if clear_one_shot_requests and applied:
                config["restart_requested"] = False
                config["ota_update_requested"] = False
            config_json = json.dumps(config, sort_keys=True, separators=(",", ":"))
            cursor = conn.execute(
                """
                UPDATE camera_desired_configs
                SET config_json = ?,
                    last_acknowledged_version = ?,
                    last_acknowledged_at = ?,
                    last_acknowledged_message = ?,
                    last_acknowledged_success = ?,
                    last_firmware_version = ?,
                    last_free_heap = ?
                WHERE camera_id = ? AND version = ?
                """,
                (
                    config_json,
                    version,
                    now,
                    message,
                    1 if applied else 0,
                    firmware_version,
                    free_heap,
                    camera_id,
                    version,
                ),
            )
            if cursor.rowcount == 0:  # pragma: no cover - defensive against concurrent writers
                latest = conn.execute(
                    "SELECT version FROM camera_desired_configs WHERE camera_id = ?",
                    (camera_id,),
                ).fetchone()
                latest_version = int(latest["version"]) if latest is not None else 0
                raise DesiredConfigVersionConflict(latest_version, version)
        return self.get_desired_config(camera_id)

    def record_heartbeat(self, camera_id: str, *, seen_at: datetime | None = None) -> CameraRecord:
        return self.ensure_camera(camera_id, seen_at=seen_at)

    def record_device_log(
        self,
        camera_id: str,
        *,
        level: str,
        message: str,
        logged_at: datetime | None = None,
    ) -> DeviceLogRecord:
        if level not in ALLOWED_LOG_LEVELS:
            raise ValueError(
                f"Invalid log level: {level!r}. Must be one of {sorted(ALLOWED_LOG_LEVELS)}"
            )
        effective_logged_at = (logged_at or datetime.now(tz=timezone.utc)).astimezone(timezone.utc)
        conn = self._get_connection()
        with conn:
            self._upsert_camera_row(conn, camera_id, None)
            row = conn.execute(
                """
                INSERT INTO device_logs (camera_id, level, message, logged_at)
                VALUES (?, ?, ?, ?)
                RETURNING *
                """,
                (camera_id, level, message, effective_logged_at.isoformat()),
            ).fetchone()
            # INSERT and pruning share the write transaction: concurrent writers
            # cannot commit a state above the configured all-camera row cap.
            self._prune_device_logs(conn)
        return DeviceLogRecord(
            id=row["id"],
            camera_id=row["camera_id"],
            level=row["level"],
            message=row["message"],
            logged_at=_parse_datetime(row["logged_at"]) or effective_logged_at,
        )

    def _prune_device_logs(self, conn: sqlite3.Connection) -> int:
        deleted = 0
        if self._device_log_max_age_seconds:
            cutoff = datetime.now(timezone.utc) - timedelta(seconds=self._device_log_max_age_seconds)
            deleted += conn.execute("DELETE FROM device_logs WHERE logged_at < ?",
                                    (cutoff.isoformat(),)).rowcount
        if self._device_log_max_rows:
            # Receipt ID, rather than a potentially skewed logged_at timestamp,
            # determines the newest N records across all cameras. PK lookup
            # avoids materializing every retained ID in Python or a NOT IN list.
            deleted += conn.execute(
                "DELETE FROM device_logs WHERE id <= "
                "(SELECT id FROM device_logs ORDER BY id DESC LIMIT 1 OFFSET ?)",
                (self._device_log_max_rows,),
            ).rowcount
        return deleted

    def prune_device_logs(self) -> int:
        """Apply the opted-in startup policy without waiting for another log."""
        conn = self._get_connection()
        with conn:
            return self._prune_device_logs(conn)

    def camera_ids_with_recent_errors(self, *, since: datetime) -> set[str]:
        conn = self._get_connection()
        rows = conn.execute(
            """
            SELECT DISTINCT camera_id FROM device_logs
            WHERE level IN ('error', 'critical') AND logged_at >= ?
            """,
            (since.astimezone(timezone.utc).isoformat(),),
        ).fetchall()
        return {row["camera_id"] for row in rows}

    def list_device_logs(self, camera_id: str, *, limit: int = 50) -> list[DeviceLogRecord]:
        conn = self._get_connection()
        rows = conn.execute(
            "SELECT * FROM device_logs WHERE camera_id = ? ORDER BY logged_at DESC LIMIT ?",
            (camera_id, limit),
        ).fetchall()
        return [
            DeviceLogRecord(
                id=row["id"],
                camera_id=row["camera_id"],
                level=row["level"],
                message=row["message"],
                logged_at=_parse_datetime(row["logged_at"]) or datetime.now(tz=timezone.utc),
            )
            for row in rows
        ]

    def delete_device_logs_older_than(self, cutoff: datetime) -> int:
        """Delete device_logs rows older than ``cutoff``.

        Unlike snapshots/videos, device_logs rows have no backing file on
        disk and no byte budget, so pruning is a single age-based DELETE
        rather than a candidate-list + file-eviction scan (#357).
        """
        conn = self._get_connection()
        with conn:
            cursor = conn.execute(
                "DELETE FROM device_logs WHERE logged_at < ?",
                (cutoff.astimezone(timezone.utc).isoformat(),),
            )
        return cursor.rowcount
