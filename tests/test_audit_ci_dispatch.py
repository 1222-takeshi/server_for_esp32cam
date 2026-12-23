import json

import pytest

from scripts import audit_ci_dispatch as audit


def failed_job(name="test (3.12)", **overrides):
    job = {
        "name": name,
        "status": "completed",
        "conclusion": "failure",
        "runner_id": 0,
        "steps": [],
        "started_at": "2026-09-13T14:11:00Z",
        "completed_at": "2026-09-13T14:11:02Z",
        "output_summary": "",
        "output_text": "",
        "job_logs_http_status": 404,
    }
    job.update(overrides)
    return job


def skipped_job(name="compile-esp32-example"):
    return {"name": name, "status": "completed", "conclusion": "skipped"}


def run(workflow, created_at, jobs, *, run_id=1, conclusion="failure", **overrides):
    record = {
        "id": run_id,
        "workflow": workflow,
        "head_sha": "a" * 40,
        "run_number": run_id,
        "created_at": created_at,
        "conclusion": conclusion,
        "jobs": jobs,
    }
    record.update(overrides)
    return record


def test_groups_recurrence_by_workflow_including_pr_agent():
    records = [
        run(
            "CI",
            "2026-09-13T14:11:00Z",
            [failed_job("test (3.11)"), failed_job(), skipped_job()],
            run_id=665,
        ),
        run(
            "CI",
            "2026-09-13T09:15:00Z",
            [{"name": "test (3.12)", "status": "completed", "conclusion": "success",
              "runner_id": 42, "steps": [{"name": "Run tests"}]}],
            run_id=664,
            conclusion="success",
        ),
        run(
            "pr-agent",
            "2026-09-14T09:08:00Z",
            [failed_job("Run pr agent on every pull request, respond to user comments")],
            run_id=666,
        ),
        run(
            "Rust PoC",
            "2026-09-14T10:00:00Z",
            [failed_job("rust", runner_id=7, steps=[{"name": "cargo test"}])],
            run_id=667,
        ),
    ]

    summary = audit.audit_records(records)

    assert summary["reviewed_period"] == {
        "start": "2026-09-13T09:15:00Z",
        "end": "2026-09-14T10:00:00Z",
        "runs": 4,
    }
    assert summary["recurrence"] is True
    ci = summary["workflows"]["CI"]
    assert (ci["runs"], ci["signature_matches"], ci["recurrence"]) == (2, 1, True)
    assert ci["last_success_at"] == "2026-09-13T09:15:00Z"
    assert ci["matched_jobs"] == ["test (3.11)", "test (3.12)"]
    assert ci["matched_runs"][0]["run_id"] == 665
    assert ci["matched_runs"][0]["jobs"] == ["test (3.11)", "test (3.12)"]
    pr_agent = summary["workflows"]["pr-agent"]
    assert (pr_agent["runs"], pr_agent["signature_matches"], pr_agent["recurrence"]) == (
        1,
        1,
        True,
    )
    assert pr_agent["matched_runs"][0]["run_id"] == 666
    rust = summary["workflows"]["Rust PoC"]
    assert (rust["runs"], rust["signature_matches"], rust["recurrence"]) == (1, 0, False)
    assert len(summary["recurrence_runs"]) == 2
    assert summary["dispatch_jobs"] == [
        "CI: test (3.11)",
        "CI: test (3.12)",
        "pr-agent: Run pr agent on every pull request, respond to user comments",
    ]


def test_code_failure_without_dispatch_signature_has_no_recurrence():
    records = [
        run(
            "CI",
            "2026-09-14T10:00:00Z",
            [failed_job(runner_id=12, steps=[{"name": "Pytest"}])],
            conclusion="failure",
        )
    ]

    summary = audit.audit_records(records)

    assert summary["recurrence"] is False
    assert summary["recurrence_runs"] == []
    assert summary["workflows"]["CI"]["signature_matches"] == 0
    assert summary["workflows"]["CI"]["recurrence"] is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"runner_id": 1},
        {"runner_id": None},
        {"steps": [{"name": "Set up Python"}]},
        {"status": "in_progress"},
        {"conclusion": "cancelled"},
        {"output_summary": "billing failure"},
        {"output_text": "payment failed"},
        {"job_logs_http_status": 200},
        {"job_logs_available": True},
        {"has_job_logs": True},
        {"completed_at": "2026-09-13T14:11:11Z"},
    ],
)
def test_contradicting_evidence_breaks_the_signature(overrides):
    records = [
        run("CI", "2026-09-13T14:11:00Z", [failed_job(**overrides)]),
    ]
    assert audit.audit_records(records)["recurrence"] is False


def test_missing_optional_evidence_works_with_minimal_jobs():
    records = [
        run(
            "CI",
            "2026-09-13T14:11:00Z",
            [{"name": "changes", "conclusion": "failure", "runner_id": 0}],
        )
    ]
    summary = audit.audit_records(records)
    assert summary["recurrence"] is True
    assert summary["workflows"]["CI"]["matched_jobs"] == ["changes"]


def test_successful_run_never_matches():
    records = [
        run("CI", "2026-09-13T14:11:00Z", [failed_job()], conclusion="success"),
        run("CI", "2026-09-13T14:12:00Z", [skipped_job()], conclusion="failure"),
    ]
    summary = audit.audit_records(records)
    assert summary["recurrence"] is False
    assert summary["workflows"]["CI"]["signature_matches"] == 0


def test_accepts_github_style_workflow_runs_and_list_inputs():
    job = {"name": "test (3.11)", "conclusion": "failure", "runner_id": 0, "steps": []}
    run_record = {
        "id": 10,
        "path": ".github/workflows/ci.yml",
        "created_at": "2026-09-13T14:11:00Z",
        "jobs": [job],
    }
    summary = audit.audit_records({"workflow_runs": [run_record]})
    assert summary["workflows"][".github/workflows/ci.yml"]["signature_matches"] == 1
    assert audit.audit_records([run_record]) == summary


@pytest.mark.parametrize(
    "payload",
    [
        {},
        [],
        {"runs": "not-a-list"},
        {"runs": [{"workflow": "CI", "jobs": []}]},
        {"runs": [{"workflow": "CI", "created_at": "2026-09-13T14:11:00Z"}]},
        {"runs": [{"created_at": "2026-09-13T14:11:00Z", "jobs": []}]},
        {"runs": [{"workflow": "CI", "created_at": "yesterday", "jobs": []}]},
        {"runs": [{"workflow": "CI", "created_at": "2026-09-13T14:11:00", "jobs": []}]},
        {"runs": [{"workflow": "CI", "created_at": "2026-09-13T14:11:00Z",
                   "jobs": [{"conclusion": "failure", "runner_id": 0}]}]},
        {"runs": [{"workflow": "CI", "created_at": "2026-09-13T14:11:00Z",
                   "jobs": [{"name": "test", "conclusion": "failure", "runner_id": 0,
                             "steps": "not-a-list"}]}]},
    ],
)
def test_invalid_inputs_are_rejected(payload):
    with pytest.raises(ValueError):
        audit.audit_records(payload)


def test_cli_writes_summary_and_rejects_invalid_json(tmp_path):
    source = tmp_path / "records.json"
    output = tmp_path / "summary.json"
    source.write_text(json.dumps([
        run("CI", "2026-09-13T14:11:00Z", [failed_job()])
    ]), encoding="utf-8")

    assert audit.main([str(source), "--output", str(output)]) == 0
    summary = json.loads(output.read_text(encoding="utf-8"))
    assert summary["recurrence"] is True
    assert summary["reviewed_period"]["start"] == "2026-09-13T14:11:00Z"

    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    missing_output = tmp_path / "missing.json"
    assert audit.main([str(broken), "--output", str(missing_output)]) == 2
    assert not missing_output.exists()
