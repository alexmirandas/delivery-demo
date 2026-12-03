import threading

import pytest

from app.server import Settings, build_server


@pytest.fixture
def run_server():
    """Start the real HTTP server on a free port in a background thread."""
    servers = []

    def _start(**overrides):
        settings = Settings(port=0, version="1.2.3", git_sha="abc123def456", log_level="WARNING")
        for k, v in overrides.items():
            setattr(settings, k, v)
        httpd, state, _ = build_server(settings, host="127.0.0.1")
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}", state

    yield _start
    for s in servers:
        s.shutdown()
        s.server_close()
