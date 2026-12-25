import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

# Isolated SQLite DB per test session (set before twiggy is imported). CI can point this at Postgres.
_tmp = Path(tempfile.mkdtemp()) / "test.db"
os.environ.setdefault("TEST_DATABASE_URL", f"sqlite:///{_tmp.as_posix()}")
os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"]
os.environ["LLM_API_KEY"] = ""
os.environ["SIM_SECONDS_PER_MINUTE"] = "0.05"
with socket.socket() as _s:
    _s.bind(("127.0.0.1", 0))
    PORT = _s.getsockname()[1]
os.environ["PUBLIC_URL"] = f"http://127.0.0.1:{PORT}"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402

from twiggy.main import app  # noqa: E402
from twiggy.seed import init_db  # noqa: E402

init_db()


@pytest.fixture(scope="session")
def client(live_server):
    # One real server for everything: the MCP session manager can start only once per process.
    with httpx.Client(base_url=live_server, timeout=30) as c:
        yield c


def make_user(client, **profile):
    body = {"diet": "nonveg", "allergens": [], "city": "Bengaluru", "budget": 500, **profile}
    r = client.post("/api/eval/token", json=body)
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}, r.json()["token"]


@pytest.fixture(scope="session")
def live_server():
    """A real uvicorn server, for MCP-over-HTTP tests."""
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.1)
    yield f"http://127.0.0.1:{PORT}"
    server.should_exit = True
    t.join(timeout=5)
