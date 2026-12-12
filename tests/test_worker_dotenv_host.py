"""No .env reaches the real searxncrawl worker (review F2), end to end.

crawl4ai calls a bare load_dotenv() at import. This builds the searxncrawl group
venv from its committed uv.lock (network for the packages, no browser), plants a
.env in every directory above the worker's state dir, and checks that the worker
sees the same search providers as without them. Host only: it downloads packages.
"""

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from frankenweb.workers.client import Worker, WorkerSpec

pytestmark = pytest.mark.host

REPO = Path(__file__).parent.parent
GROUP = REPO / "engines" / "groups" / "searxncrawl"
CANARY = "SEARXNG_URL=http://canary.test\nYDC_API_KEY=ydc_canary\n"


@pytest.fixture(scope="module")
def group_python(tmp_path_factory) -> Path:
    uv = shutil.which("uv")
    assert uv is not None, "uv is needed to build the group venv"
    venv = tmp_path_factory.mktemp("group") / "venv"
    subprocess.run(
        [uv, "sync", "--locked", "--no-dev", "--no-install-project", "--project", str(GROUP)],
        env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(venv)},
        check=True,
        capture_output=True,
        timeout=900,
    )
    return venv / "bin" / "python"


def _detail(python: Path, state: Path) -> str:
    spec = WorkerSpec(
        name="searxncrawl",
        python=python,
        module="frankenweb.workers.searxncrawl",
        code_path=(str(REPO / "src"),),
        state_dir=state,
        env_allow=("PATH", "TMPDIR", "LANG", "SEARXNG_URL", "PLAYWRIGHT_BROWSERS_PATH"),
        start_timeout_s=120.0,
        backoff_s=(0.05,),
    )
    w = Worker(spec)
    w.start()
    try:
        deadline = time.monotonic() + 120
        while w.state not in ("up", "down") and time.monotonic() < deadline:
            time.sleep(0.1)
        assert w.state == "up", w.status()
        return w.health_detail
    finally:
        w.stop()


def test_a_dotenv_above_the_real_worker_is_ignored(group_python, tmp_path, monkeypatch):
    for k in ("SEARXNG_URL", "YDC_API_KEY", "PYTHON_DOTENV_DISABLED"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("FW_UNSAFE_SAME_UID_OP", "1")  # not root here: no uid drop
    control = _detail(group_python, tmp_path / "control" / "w")
    state = tmp_path / "planted" / "run" / "workers" / "searxncrawl"
    d = state.parent
    while d != tmp_path.parent:
        d.mkdir(parents=True, exist_ok=True)
        (d / ".env").write_text(CANARY)
        d = d.parent
    planted = _detail(group_python, state)
    assert "searxng" not in planted
    assert planted == control
