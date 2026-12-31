from __future__ import annotations

import re
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"


def _dependency_audit_job() -> str:
    lines = WORKFLOW.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line == "  dependency-audit:")
    end = next(
        i for i in range(start + 1, len(lines))
        if lines[i].startswith("  ") and not lines[i].startswith("    ")
    )
    return "\n".join(lines[start:end])


def test_dependency_audit_temporarily_ignores_unfixed_pillow_advisory() -> None:
    job = _dependency_audit_job()
    normalized = " ".join(job.replace("# ", " ").split())

    assert "pip-audit --desc on --ignore-vuln CVE-2026-137940" in job
    assert "Pillow 13.0.0" in normalized
    assert "no fixed release" in normalized
    assert "ImageMath" in normalized
    assert "remove --ignore-vuln" in normalized
    assert "lockfiles" in normalized

    match = re.search(r"advisory until (\d{4}-\d{2}-\d{2})", normalized)
    assert match, "the temporary ignore must document its expiry date"
    assert date.fromisoformat(match.group(1)) > date(2026, 12, 22)
