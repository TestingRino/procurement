"""scripts/verify_deployment.py against a real HTTP server started by the test."""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import socket
import threading
import time
import urllib.request
from pathlib import Path

import pytest
import uvicorn
from sqlalchemy import text

from app import health
from app.config import get_settings
from app.main import create_app

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("verify_deployment", ROOT / "scripts" / "verify_deployment.py")
vd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vd)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def serve(db, monkeypatch):
    """Start the app on a real port. serve(env) -> base URL. The test database is migrated-looking."""
    db.execute(text("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL)"))
    db.execute(text("DELETE FROM alembic_version"))
    db.execute(text("INSERT INTO alembic_version (version_num) VALUES (:v)"), {"v": health._migration_head()})
    db.commit()
    servers: list[uvicorn.Server] = []

    def start(**env: str) -> str:
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        get_settings.cache_clear()
        port = free_port()
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(), host="127.0.0.1", port=port, log_level="error", access_log=False, server_header=False
            )
        )
        threading.Thread(target=server.run, daemon=True).start()
        servers.append(server)
        for _ in range(100):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1)
                return f"http://127.0.0.1:{port}"
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    yield start
    for s in servers:
        s.should_exit = True
    get_settings.cache_clear()


STAGING = {"PT_ENV": "staging", "PT_SESSION_SECRET": "s" * 48, "PT_LOCAL_AUTH": "true"}


def run(url, *args):
    return vd.main(["--url", url, "--profile", "staging", "--timeout", "10", *args])


def statuses(path):
    return {r["id"]: r["status"] for r in json.loads(Path(path).read_text())["results"]}


def test_a_correctly_configured_deployment_passes(serve, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("PT_AUTH_MODE", raising=False)
    url = serve(**STAGING)
    out = tmp_path / "evidence.json"
    assert run(url, "--json", str(out)) == 0
    s = statuses(out)
    for check in (
        "health",
        "health_deep",
        "auth_required",
        "no_dev_login",
        "no_api_docs",
        "headers",
        "server_header",
        "cookie",
        "static",
        "errors",
        "request_id",
    ):
        assert s[check] == "PASS", (check, capsys.readouterr().out)
    assert s["log_pipeline"] == s["monitoring"] == s["backups"] == "SKIP", "evidence is skipped when no hook is given"
    report = json.loads(out.read_text())
    assert report["passed"] is True and report["profile"] == "staging" and report["url"] == url
    assert report["generated_utc"].endswith("Z") and report["summary"]["FAIL"] == 0


def test_strict_mode_fails_when_the_logging_and_monitoring_proof_is_missing(serve, monkeypatch):
    monkeypatch.delenv("PT_AUTH_MODE", raising=False)
    url = serve(**STAGING)
    assert run(url) == 0
    assert run(url, "--require-evidence") == 1


def test_the_log_check_hook_gets_the_marker_and_must_find_it(serve, tmp_path, monkeypatch):
    """Proves the end-to-end idea with a local log file standing in for the SIEM."""
    monkeypatch.delenv("PT_AUTH_MODE", raising=False)
    log_file = tmp_path / "central.log"
    handler = logging.FileHandler(log_file)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logging.getLogger("procurement.access").addHandler(handler)
    logging.getLogger("procurement.access").setLevel(logging.INFO)
    try:
        url = serve(**STAGING)
        out = tmp_path / "ev.json"

        # hooks are programs (no shell); they read MARKER and TARGET_URL from their environment
        def hook(name: str, body: str) -> str:
            path = tmp_path / name
            path.write_text("#!/bin/sh\n" + body + "\n")
            path.chmod(0o755)
            return str(path)

        find_in_log = hook("find.sh", f'grep -q "$MARKER" {log_file}')
        find_in_empty = hook("find_empty.sh", f'grep -q "$MARKER" {tmp_path / "empty.log"}')
        monitor_ok = hook("mon_ok.sh", 'test -n "$TARGET_URL"')
        monitor_down = hook("mon_down.sh", "exit 3")
        # the marker was really written to the access log, so this hook passes
        assert (
            run(
                url,
                "--log-check-cmd",
                find_in_log,
                "--log-wait",
                "5",
                "--monitor-check-cmd",
                monitor_ok,
                "--json",
                str(out),
            )
            == 0
        )
        assert statuses(out)["log_pipeline"] == "PASS" and statuses(out)["monitoring"] == "PASS"
        # a log store that never receives the marker fails the gate
        assert run(url, "--log-check-cmd", find_in_empty, "--log-wait", "0", "--json", str(out)) == 1
        assert statuses(out)["log_pipeline"] == "FAIL"
        assert run(url, "--monitor-check-cmd", monitor_down, "--json", str(out)) == 1
        assert statuses(out)["monitoring"] == "FAIL"
    finally:
        logging.getLogger("procurement.access").removeHandler(handler)


def test_a_development_server_fails_the_gate(serve, tmp_path, monkeypatch):
    """The passwordless login must never exist outside development; the verifier catches it."""
    monkeypatch.setenv("PT_AUTH_MODE", "dev")
    url = serve(PT_ENV="development")
    out = tmp_path / "ev.json"
    assert run(url, "--json", str(out)) == 1
    assert statuses(out)["no_dev_login"] == "FAIL"


def test_a_failing_deep_health_check_fails_the_gate(serve, db, tmp_path, monkeypatch):
    monkeypatch.delenv("PT_AUTH_MODE", raising=False)
    url = serve(**STAGING)
    db.execute(text("UPDATE alembic_version SET version_num = '0001'"))
    db.commit()
    out = tmp_path / "ev.json"
    assert run(url, "--json", str(out)) == 1
    assert statuses(out)["health_deep"] == "FAIL"


def test_unreachable_target_is_exit_code_2():
    assert vd.main(["--url", f"http://127.0.0.1:{free_port()}", "--timeout", "2"]) == 2


def test_production_requires_https(serve, tmp_path, monkeypatch):
    monkeypatch.delenv("PT_AUTH_MODE", raising=False)
    url = serve(**STAGING)
    out = tmp_path / "ev.json"
    assert vd.main(["--url", url, "--profile", "production", "--json", str(out)]) == 1
    assert statuses(out)["tls"] == "FAIL"


def test_backup_evidence(tmp_path):
    rep = vd.Report(require_evidence=False)
    vd.check_backups(rep, str(tmp_path))
    assert rep.items[-1]["status"] == "FAIL", "no backup has ever completed"
    (tmp_path / "LAST_SUCCESS").write_text("x")
    vd.check_backups(rep, str(tmp_path))
    assert rep.items[-1]["status"] == "PASS"
    old = time.time() - 30 * 3600
    os.utime(tmp_path / "LAST_SUCCESS", (old, old))
    vd.check_backups(rep, str(tmp_path))
    assert rep.items[-1]["status"] == "FAIL", "older than 26 hours"
    (tmp_path / "LAST_SUCCESS").touch()
    (tmp_path / "LAST_FAILURE").write_text("x")
    os.utime(tmp_path / "LAST_FAILURE", (time.time() + 5, time.time() + 5))
    vd.check_backups(rep, str(tmp_path))
    assert rep.items[-1]["status"] == "FAIL", "a failure after the last success"
    strict = vd.Report(require_evidence=True)
    vd.check_backups(strict, None)
    assert strict.items[-1]["status"] == "FAIL"


def test_REQ_012_certificate_check_trusts_the_ca_given_with_cafile(monkeypatch):
    """Requirement REQ-012: the certificate check trusts the internal CA passed with --cafile, like every other
    request the verifier makes; before, it read only SSL_CERT_FILE and failed an internal-CA deployment."""
    seen = []
    real = vd.ssl.create_default_context

    def spy(*args, cafile=None, **kwargs):
        seen.append(cafile)
        return real()

    monkeypatch.setattr(vd.ssl, "create_default_context", spy)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    t = vd.Target(f"https://127.0.0.1:{free_port()}", "/srv/internal-ca.pem", 2)
    vd.check_tls(t, vd.Report(False), "production")
    assert len(seen) == 2 and set(seen) == {"/srv/internal-ca.pem"}
