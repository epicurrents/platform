"""No shipped log records a query string: ``?share_token=`` is a credential.

The formats live in deployment files no Python code reads, so a change to one would put tokens back in the logs with
nothing failing. The gunicorn format is rendered by the logger the compose file names; the Caddy filters are pinned by
their text.
"""

import json
import logging
import re
from base64 import b64encode
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.conf import settings

ROOT = Path(settings.BASE_DIR)


def _access_line(path, decoded, **headers):
    pytest.importorskip("gunicorn.glogging")
    from gunicorn.config import Config
    from gunicorn.util import load_class

    compose = (ROOT / "docker-compose.prod.yml").read_text()
    log_format = re.search(r"'--access-logformat=(.*)'", compose)
    logger_class = re.search(r"--logger-class=(\S+)", compose)
    assert log_format, "docker-compose.prod.yml sets no access log format, so gunicorn logs the whole request line"
    assert logger_class, "docker-compose.prod.yml names no logger class, so gunicorn logs the decoded path"
    url = f"{path}?share_token=SECRET"
    request = SimpleNamespace(headers=[("REFERER", f"https://host{url}"), ("USER-AGENT", "probe")])
    environ = {
        "REQUEST_METHOD": "GET",
        "RAW_URI": url,
        "PATH_INFO": decoded,
        "QUERY_STRING": "share_token=SECRET",
        "SERVER_PROTOCOL": "HTTP/1.1",
        "HTTP_REFERER": f"https://host{url}",
        "HTTP_USER_AGENT": "probe",
        "REMOTE_ADDR": "192.0.2.1",
        **headers,
    }
    response = SimpleNamespace(status="200 OK", sent=12, headers=[])
    logger = load_class(logger_class.group(1))(Config())
    atoms = logger.atoms_wrapper_class(logger.atoms(response, request, environ, timedelta(milliseconds=5)))
    return log_format.group(1) % atoms


def test_the_web_log_leaves_out_the_query_and_the_referer():
    line = _access_line("/api/v1/library/datasets/", "/api/v1/library/datasets/")
    assert "SECRET" not in line
    assert '"GET /api/v1/library/datasets/ HTTP/1.1" 200' in line


def test_a_url_cannot_forge_a_line_of_the_web_log():
    line = _access_line('/x%0A192.0.2.9 "GET', '/x\n192.0.2.9 "GET')
    assert "\n" not in line
    assert "/x%0A192.0.2.9" in line


def test_a_basic_auth_user_name_cannot_forge_a_line_of_the_web_log():
    credentials = b64encode(b'bob\n192.0.2.9 - admin "GET:pw').decode()
    line = _access_line("/x", "/x", HTTP_AUTHORIZATION=f"Basic {credentials}")
    assert line.startswith("192.0.2.1 - - [")
    assert "\n" not in line
    assert "192.0.2.9" not in line


def test_the_web_error_log_names_a_failed_request_without_its_query(caplog):
    pytest.importorskip("gunicorn.glogging")
    from gunicorn.config import Config

    from epicurrents.gunicorn_logger import Logger

    logger = Logger(Config())
    logger.error_log.addHandler(caplog.handler)
    try:
        logger.exception("Error handling request %s", "/x?share_token=SECRET")
    finally:
        logger.error_log.removeHandler(caplog.handler)
    assert "Error handling request /x" in caplog.text
    assert "SECRET" not in caplog.text


def test_djangos_own_error_record_leaves_out_the_query(rf):
    from epicurrents.log_formatters import JSONLogFormatter

    record = logging.LogRecord("django.request", logging.ERROR, __file__, 1, "Internal Server Error: %s", ("/x",), None)
    record.request = rf.get("/x", {"share_token": "SECRET"})
    record.status_code = 500
    payload = json.loads(JSONLogFormatter().format(record))
    assert payload["request"] == "GET /x"
    assert "SECRET" not in json.dumps(payload)


def test_the_proxys_logs_leave_out_the_query_and_the_referer():
    """The site's access log, and Caddy's own log, which names the request of an error it answers itself."""
    text = (ROOT / "caddy" / "Caddyfile").read_text()
    for opening in ("log {", "log default {"):
        block = re.search(rf"\n\t{re.escape(opening)}\n(.*?)\n\t\}}\n", text, re.DOTALL)
        assert block, f"the Caddyfile has no `{opening}` block"
        lines = {line.strip() for line in block.group(1).splitlines()}
        assert {
            r'request>uri regexp "\?.*" ""',
            "request>headers>Referer delete",
            r'resp_headers>Location regexp "\?.*" ""',
        } <= lines
