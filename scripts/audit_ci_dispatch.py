"""Audit exported GitHub Actions records for the runner_id-0 dispatch signature.

The tool is offline and never calls the GitHub API.  It accepts either a JSON
list of workflow runs or an object with a ``runs`` / ``workflow_runs`` list.
Each run needs a workflow label (``workflow``, ``workflow_name``,
``workflow_path``, ``path`` or ``name``), its ``created_at`` timestamp, and a
``jobs`` list.  Optional job fields mirror the issue's evidence: ``status``,
``conclusion``, ``runner_id``, ``steps``, ``started_at``, ``completed_at``,
``output_summary``, ``output_text`` and ``job_logs_http_status``.

A job has the dispatch-failure signature when it is completed with conclusion
``failure``, has ``runner_id`` 0 and no steps, and does not contradict the
optional evidence (duration within the threshold, empty output, unavailable
logs).  A run matches when it has at least one non-skipped job and every
non-skipped job matches.  The summary groups matches by workflow so recurring
dispatch failures, including pr-agent, can be compared over the reviewed period.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys

DEFAULT_MAX_DURATION_SECONDS = 10.0
_LOG_STATUS_KEYS = ("job_logs_http_status", "logs_http_status")
_LOG_AVAILABLE_KEYS = ("job_logs_available", "has_job_logs")


def _parse_time(value: object, context: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{context} must be an ISO-8601 timestamp")
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{context} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{context} must include a timezone")
    return parsed.astimezone(timezone.utc)


def _format_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _workflow_label(run: dict[str, object]) -> str:
    for key in ("workflow", "workflow_name", "workflow_path", "path", "name"):
        value = run.get(key)
        if isinstance(value, str) and value:
            return value
    raise ValueError("run workflow name is required")


def _job_name(job: dict[str, object]) -> str:
    value = job.get("name")
    if not isinstance(value, str) or not value:
        raise ValueError("job name is required")
    return value


def _is_skipped_job(job: dict[str, object]) -> bool:
    return (
        job.get("skipped") is True
        or job.get("status") == "skipped"
        or job.get("conclusion") == "skipped"
    )


def _validate_steps(job: dict[str, object]) -> list[object]:
    steps = job.get("steps", [])
    if not isinstance(steps, list):
        raise ValueError("job steps must be a list")
    return steps


def _duration_seconds(job: dict[str, object], context: str) -> float | None:
    started_at = job.get("started_at")
    completed_at = job.get("completed_at")
    if started_at is None or completed_at is None:
        return None
    start = _parse_time(started_at, f"{context}.started_at")
    end = _parse_time(completed_at, f"{context}.completed_at")
    duration = (end - start).total_seconds()
    if duration < 0:
        raise ValueError(f"{context} completed before it started")
    return duration


def _has_dispatch_signature(
    job: dict[str, object], *, max_duration_seconds: float, context: str
) -> bool:
    status = job.get("status", "completed")
    runner_id = job.get("runner_id")
    if (
        status != "completed"
        or job.get("conclusion") != "failure"
        or type(runner_id) is not int
        or runner_id != 0
    ):
        return False
    if _validate_steps(job):
        return False

    for key in _LOG_STATUS_KEYS:
        logs_status = job.get(key)
        if logs_status is not None and logs_status != 404:
            return False
    for key in _LOG_AVAILABLE_KEYS:
        if job.get(key) is True:
            return False

    for key in ("output_summary", "output_text"):
        value = job.get(key)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{context}.{key} must be a string")
        if isinstance(value, str) and value.strip():
            return False

    duration = _duration_seconds(job, context)
    return duration is None or duration <= max_duration_seconds


def audit_records(
    data: object, *, max_duration_seconds: float = DEFAULT_MAX_DURATION_SECONDS
) -> dict[str, object]:
    if (
        type(max_duration_seconds) not in (int, float)
        or not math.isfinite(max_duration_seconds)
        or max_duration_seconds <= 0
    ):
        raise ValueError("max_duration_seconds must be a positive finite number")

    if isinstance(data, dict):
        runs = data.get("runs", data.get("workflow_runs"))
    elif isinstance(data, list):
        runs = data
    else:
        raise ValueError("records must be a JSON object or list")
    if not isinstance(runs, list) or not runs:
        raise ValueError("records must contain at least one workflow run")

    workflows: dict[str, dict[str, object]] = {}
    recurrence_runs: list[dict[str, object]] = []
    period_start: datetime | None = None
    period_end: datetime | None = None

    for index, run in enumerate(runs):
        if not isinstance(run, dict):
            raise ValueError(f"run {index} must be an object")
        context = f"run[{index}]"
        workflow = _workflow_label(run)
        created_at = _parse_time(run.get("created_at"), f"{context}.created_at")
        jobs = run.get("jobs")
        if not isinstance(jobs, list):
            raise ValueError(f"{context}.jobs must be a list")

        period_start = created_at if period_start is None else min(period_start, created_at)
        period_end = created_at if period_end is None else max(period_end, created_at)
        entry = workflows.setdefault(
            workflow,
            {
                "runs": 0,
                "signature_matches": 0,
                "recurrence": False,
                "first_run_at": _format_time(created_at),
                "last_run_at": _format_time(created_at),
                "last_success_at": None,
                "matched_jobs": [],
                "matched_runs": [],
            },
        )
        entry["runs"] = int(entry["runs"]) + 1
        if created_at < _parse_time(entry["first_run_at"], "first_run_at"):
            entry["first_run_at"] = _format_time(created_at)
        if created_at > _parse_time(entry["last_run_at"], "last_run_at"):
            entry["last_run_at"] = _format_time(created_at)

        active_jobs: list[dict[str, object]] = []
        for job_index, job in enumerate(jobs):
            if not isinstance(job, dict):
                raise ValueError(f"{context}.jobs[{job_index}] must be an object")
            if not _is_skipped_job(job):
                active_jobs.append(job)

        matched_job_names: list[str] = []
        run_matches = bool(active_jobs) and run.get("conclusion") in (None, "failure")
        for job_index, job in enumerate(active_jobs):
            job_name = _job_name(job)
            if run_matches and _has_dispatch_signature(
                job,
                max_duration_seconds=max_duration_seconds,
                context=f"{context}.jobs[{job_index}]",
            ):
                matched_job_names.append(job_name)
            else:
                run_matches = False

        if run.get("conclusion") == "success":
            previous = entry["last_success_at"]
            if previous is None or created_at > _parse_time(previous, "last_success_at"):
                entry["last_success_at"] = _format_time(created_at)

        if run_matches:
            run_id = run.get("id", run.get("run_id"))
            run_number = run.get("run_number")
            head_sha = run.get("head_sha")
            matched_run = {
                "workflow": workflow,
                "run_id": run_id,
                "run_number": run_number,
                "head_sha": head_sha,
                "created_at": _format_time(created_at),
                "jobs": matched_job_names,
            }
            entry["signature_matches"] = int(entry["signature_matches"]) + 1
            entry["recurrence"] = True
            entry["matched_runs"].append(matched_run)  # type: ignore[union-attr]
            matched_jobs = set(entry["matched_jobs"])  # type: ignore[arg-type]
            matched_jobs.update(matched_job_names)
            entry["matched_jobs"] = sorted(matched_jobs)
            recurrence_runs.append(matched_run)

    recurrence_runs.sort(key=lambda item: (str(item["created_at"]), str(item["workflow"])))
    ordered_workflows = {name: workflows[name] for name in sorted(workflows)}
    return {
        "schema_version": 1,
        "reviewed_period": {
            "start": _format_time(period_start) if period_start is not None else None,
            "end": _format_time(period_end) if period_end is not None else None,
            "runs": len(runs),
        },
        "recurrence": bool(recurrence_runs),
        "recurrence_runs": recurrence_runs,
        "workflows": ordered_workflows,
        "dispatch_jobs": sorted(
            {
                f"{item['workflow']}: {job_name}"
                for item in recurrence_runs
                for job_name in item["jobs"]
            }
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("records", type=Path, help="JSON export of workflow runs and jobs")
    parser.add_argument("--output", type=Path, help="Write the JSON summary to a file")
    parser.add_argument(
        "--max-duration-seconds",
        type=float,
        default=DEFAULT_MAX_DURATION_SECONDS,
        help="Maximum matching job duration when timestamps are present",
    )
    args = parser.parse_args(argv)
    try:
        data = json.loads(args.records.read_text(encoding="utf-8"))
        summary = audit_records(data, max_duration_seconds=args.max_duration_seconds)
    except (OSError, ValueError, json.JSONDecodeError):
        print("CI dispatch audit could not be produced", file=sys.stderr)
        return 2

    rendered = json.dumps(summary, indent=2, sort_keys=True) + "\n"
    if args.output is not None:
        try:
            args.output.write_text(rendered, encoding="utf-8")
        except OSError:
            print("CI dispatch audit could not be written", file=sys.stderr)
            return 2
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
