"""Neither shipped access log records a query string: ``?share_token=`` is a credential.

The two formats live in deployment files no Python code reads, so a change to either would put tokens back in the logs
with nothing failing. The gunicorn format is rendered by gunicorn itself; the Caddy filter is pinned by its text.
"""

import re
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.conf import settings

ROOT = Path(settings.BASE_DIR)


def test_the_web_log_leaves_out_the_query_and_the_referer():
    glogging = pytest.importorskip("gunicorn.glogging")
    from gunicorn.config import Config

    match = re.search(r"'--access-logformat=(.*)'", (ROOT / "docker-compose.prod.yml").read_text())
    assert match, "docker-compose.prod.yml sets no access log format, so gunicorn logs the whole request line"
    url = "/api/v1/library/datasets/?share_token=SECRET"
    request = SimpleNamespace(headers=[("REFERER", f"https://host{url}"), ("USER-AGENT", "probe")])
    environ = {
        "REQUEST_METHOD": "GET",
        "RAW_URI": url,
        "PATH_INFO": "/api/v1/library/datasets/",
        "QUERY_STRING": "share_token=SECRET",
        "SERVER_PROTOCOL": "HTTP/1.1",
        "HTTP_REFERER": f"https://host{url}",
        "HTTP_USER_AGENT": "probe",
        "REMOTE_ADDR": "192.0.2.1",
    }
    response = SimpleNamespace(status="200 OK", sent=12, headers=[])
    logger = glogging.Logger(Config())
    atoms = logger.atoms_wrapper_class(logger.atoms(response, request, environ, timedelta(milliseconds=5)))
    line = match.group(1) % atoms
    assert "SECRET" not in line
    assert '"GET /api/v1/library/datasets/ HTTP/1.1" 200' in line


def test_the_proxy_log_leaves_out_the_query_and_the_referer():
    text = (ROOT / "caddy" / "Caddyfile").read_text()
    block = re.search(r"\n\tlog \{\n(.*?)\n\t\}\n", text, re.DOTALL)
    assert block, "the site block no longer configures its access log"
    lines = {line.strip() for line in block.group(1).splitlines()}
    assert {
        r'request>uri regexp "\?.*" ""',
        "request>headers>Referer delete",
        r'resp_headers>Location regexp "\?.*" ""',
    } <= lines
