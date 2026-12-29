"""Browser status display must agree with the server's status rules (#680)."""
import hashlib
import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from script.metadata import _camera_status

_SHARED_JS = Path(__file__).resolve().parents[1] / "static" / "dashboard-shared.js"


@pytest.mark.parametrize("interval", [0, 1, 5, 300])
def test_browser_status_thresholds_match_server(interval):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for browser status checks")
    base = max(interval, 1)
    ages = [0, base * 2, base * 2 + 0.001, base * 6, base * 6 + 0.001]
    now = datetime.now(timezone.utc)
    expected = [_camera_status(now - timedelta(seconds=a), interval, now=now) for a in ages]
    script = (
        "const window={};\n" + _SHARED_JS.read_text(encoding="utf-8")
        + f"\nconsole.log(JSON.stringify({json.dumps(ages)}.map("
        + f"a=>window.CameraShared.statusForAge(a*1000,'{interval}'))));"
    )
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == expected


def test_detail_page_shows_server_status_with_matching_ids(client, app):
    store = app.extensions["metadata_store"]
    store.ensure_camera("cam")
    store.update_camera("cam", expected_interval_seconds=300)
    page = client.get("/cameras/cam").get_data(as_text=True)
    assert 'id="cam-status-badge" class="badge healthy"' in page
    assert 'data-status="healthy"' in page
    assert 'data-expected-interval="300"' in page
    assert "getElementById('cam-status-badge')" in page
    assert "getElementById('camera-status-badge')" not in page


@pytest.mark.parametrize("name", ["dashboard-shared.js", "camera_connection.js"])
def test_script_url_matches_content_version(app, client, name):
    """Static files are cached as immutable, so the URL must change with them."""
    app.extensions["metadata_store"].ensure_camera("cam")
    content = (_SHARED_JS.parent / name).read_bytes()
    version = hashlib.sha256(content).hexdigest()[:12]
    assert f"/static/{name}?v={version}" in client.get("/cameras/cam").get_data(as_text=True)
