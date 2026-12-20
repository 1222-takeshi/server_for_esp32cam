"""Characterization tests for #657: what LogBudget does to a managed directory
that is tampered with *after* start-up.

Existing tests only cover start-up rejection.  These pin the per-append
behaviour of the current code (`_append` -> `_prepare` on every record) so any
future optimisation of the hot path can be compared against it.  Every
assertion describes the expected *rejection result*; no test inspects
`_prepare` calls.
"""

import os
import shutil

import pytest

from script.diagnostic_logs import _DiagnosticBudget
from script.log_runner import LogBudget


def started(tmp_path, **kw):
    kw.setdefault("line_bytes", 256)
    kw.setdefault("records_per_minute", 1000)
    budget = LogBudget(tmp_path / "logs", **kw)
    budget.line("first")
    assert budget.write_errors == 0
    return budget


def log_bytes(budget):
    return (budget.directory / "runtime.log").read_bytes()


def assert_rejected(budget, before, tag="second"):
    budget.line(tag)
    assert budget.write_errors == 1, "record must be dropped and counted"
    assert log_bytes(budget) == before, "rejected record must not reach runtime.log"


# --- unknown / unmanaged entries -------------------------------------------------

def test_unknown_file_added_after_start_rejects_next_append(tmp_path):
    budget = started(tmp_path)
    before = log_bytes(budget)
    raw = budget.directory / "raw.txt"
    raw.write_text("immutable")
    assert_rejected(budget, before)
    assert raw.read_text() == "immutable"


def test_rejection_is_not_sticky_after_unknown_file_is_removed(tmp_path):
    budget = started(tmp_path)
    raw = budget.directory / "raw.txt"
    raw.write_text("x")
    budget.line("rejected")
    raw.unlink()
    budget.line("accepted")
    assert budget.write_errors == 1
    assert b"accepted" in log_bytes(budget) and b"rejected" not in log_bytes(budget)


def test_symlinked_generation_added_after_start_rejects_next_append(tmp_path):
    budget = started(tmp_path)
    before = log_bytes(budget)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    (budget.directory / "runtime.log.1").symlink_to(outside)
    assert_rejected(budget, before)
    assert outside.read_text() == "outside"


@pytest.mark.parametrize("kind", ["fifo", "directory"])
def test_non_regular_generation_added_after_start_rejects_next_append(tmp_path, kind):
    budget = started(tmp_path)
    before = log_bytes(budget)
    target = budget.directory / "runtime.log.1"
    os.mkfifo(target) if kind == "fifo" else target.mkdir()
    assert_rejected(budget, before)


def test_runtime_log_swapped_for_symlink_is_rejected_by_nofollow(tmp_path):
    budget = started(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    (budget.directory / "runtime.log").unlink()
    (budget.directory / "runtime.log").symlink_to(outside)
    budget.line("second")
    assert budget.write_errors == 1
    assert outside.read_text() == "outside"


# --- directory identity / ownership ----------------------------------------------

def test_directory_swapped_for_symlink_after_start_rejects_next_append(tmp_path):
    budget = started(tmp_path)
    moved = tmp_path / "moved"
    os.rename(budget.directory, moved)
    budget.directory.symlink_to(moved)
    before = (moved / "runtime.log").read_bytes()
    budget.line("second")
    assert budget.write_errors == 1
    assert (moved / "runtime.log").read_bytes() == before


def test_group_other_permissions_added_after_start_reject_next_append(tmp_path):
    budget = started(tmp_path)
    before = log_bytes(budget)
    os.chmod(budget.directory, 0o755)
    assert_rejected(budget, before)


# --- marker ----------------------------------------------------------------------

def test_marker_removed_after_start_rejects_next_append(tmp_path):
    budget = started(tmp_path)
    before = log_bytes(budget)
    (budget.directory / budget.marker_name).unlink()
    assert_rejected(budget, before)


@pytest.mark.parametrize("content", ["esp32cam-runtime-logs-v9\n", "short"])
def test_marker_content_changed_after_start_rejects_next_append(tmp_path, content):
    budget = started(tmp_path)
    before = log_bytes(budget)
    (budget.directory / budget.marker_name).write_text(content)
    assert_rejected(budget, before)


# --- diagnostic budget shares the same path ---------------------------------------

def test_diagnostic_budget_write_fails_when_unmanaged_file_appears(tmp_path):
    clock = lambda: 0.0  # noqa: E731
    budget = _DiagnosticBudget(tmp_path / "diag", 1000.0, 1024 * 1024, clock)
    try:
        budget.write(b'{"a":1}\n')
        (budget.directory / "raw.txt").write_text("immutable")
        with pytest.raises(ValueError):
            budget.write(b'{"a":2}\n')
        assert (budget.directory / "runtime.log").read_bytes() == b'{"a":1}\n'
    finally:
        budget.close()


# --- self-healing and size accounting (behaviour the optimisation could change) ---

def test_removed_log_directory_is_recreated_for_the_same_record(tmp_path):
    budget = started(tmp_path)
    shutil.rmtree(budget.directory)
    budget.line("after removal")
    assert budget.write_errors == 0
    assert b"after removal" in log_bytes(budget)


def test_externally_grown_log_is_bounded_by_next_append(tmp_path):
    budget = started(tmp_path, max_bytes=2048)
    (budget.directory / "runtime.log").write_bytes(b"z" * 5000)  # other writer / manual edit
    budget.line("second")
    sizes = [p.stat().st_size for p in budget.directory.glob("runtime.log*")]
    assert sizes and max(sizes) <= 2048


def test_externally_removed_log_does_not_cause_premature_rotation(tmp_path):
    budget = LogBudget(tmp_path / "logs", max_bytes=4096, line_bytes=256, records_per_minute=1000)
    path, i = budget.directory / "runtime.log", 0
    while i == 0 or path.stat().st_size < 4096 - 300:  # fill to just below the limit
        budget.line(f"{i}:" + "x" * 150)
        i += 1
    assert not (budget.directory / "runtime.log.1").exists()
    (budget.directory / "runtime.log").unlink()
    budget.line("fresh")
    budget.line("fresh2")
    assert not (budget.directory / "runtime.log.1").exists()


def test_failed_partial_write_does_not_break_size_bound(tmp_path, monkeypatch):
    budget = LogBudget(tmp_path / "logs", max_bytes=2048, line_bytes=256, records_per_minute=1000)
    real = os.fdopen
    state = {"armed": True}

    def flaky(fd, mode="r", *a, **k):
        handle = real(fd, mode, *a, **k)
        if mode == "ab" and state["armed"]:
            state["armed"] = False
            original = handle.write

            def torn(data):
                original(data[: len(data) // 2])
                handle.flush()
                raise OSError("torn write")
            handle.write = torn
        return handle

    monkeypatch.setattr(os, "fdopen", flaky)
    budget.line("torn")
    assert budget.write_errors == 1
    for i in range(60):
        budget.line(f"{i}:" + "x" * 120)
    files = list(budget.directory.glob("runtime.log*"))
    assert len(files) == 3 and all(p.stat().st_size <= 2048 for p in files)
    assert budget.write_errors == 1


def test_rotation_keeps_every_generation_within_the_byte_bound(tmp_path):
    budget = LogBudget(tmp_path / "logs", max_bytes=1024, backups=2, line_bytes=256,
                       records_per_minute=1000)
    for i in range(200):
        budget.line(f"{i}:" + "x" * 80)
        assert all(p.stat().st_size <= 1024 for p in budget.directory.glob("runtime.log*"))
    assert budget.write_errors == 0
