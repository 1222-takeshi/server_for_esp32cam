"""Files the application reads at runtime must be part of the Docker image."""

from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _lines(name: str) -> list[str]:
    return (REPO / name).read_text(encoding="utf-8").splitlines()


def test_dockerfile_copies_the_openapi_spec():
    assert "COPY docs/openapi.yaml ./docs/openapi.yaml" in _lines("Dockerfile")


def test_dockerignore_keeps_the_openapi_spec_in_the_build_context():
    lines = _lines(".dockerignore")
    assert lines.index("!docs/openapi.yaml") > lines.index("docs/*")
