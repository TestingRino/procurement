"""Production-readiness contract: properties that must stay true as the app grows.

These run on every change (they are part of the normal test suite). They fail when someone adds a route
without authentication or CSRF protection, a container without a health check, a log stream or health
check the monitoring runbook doesn't describe, or an unpinned image. The checks that need a real
environment (log forwarding, monitoring, TLS, backups) are in scripts/verify_deployment.py.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
from fastapi.routing import APIRoute

from app.main import create_app
from app.security import verify_csrf
from tests.conftest import csrf_of, login

ROOT = Path(__file__).resolve().parents[1]
# The only routes an anonymous visitor may use.
ANONYMOUS_OK = {
    "/health",
    "/healthz",
    "/health/deep",
    "/login",
    "/login/microsoft",
    "/auth/callback",
    "/dev-login",
    "/signed-out",
    "/logout",
}
STATE_CHANGING = {"POST", "PUT", "PATCH", "DELETE"}


def api_routes():
    """Every route of the application, read from the routers themselves (the app wraps included routers
    in private objects, and an empty list would make the inventory tests below pass without checking)."""
    from app import auth, main
    from app.web import admin, requests

    routes = [
        r
        for router in (main.misc, auth.router, admin.router, requests.router)
        for r in router.routes
        if isinstance(r, APIRoute)
    ]
    assert len(routes) > 80, f"found only {len(routes)} routes: the inventory is not seeing the application"
    return routes


def concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "1", path)


def test_the_inventory_sees_every_route_the_app_serves(client):
    mine = {(m, r.path) for r in api_routes() for m in r.methods}
    served = {(m, r.path) for r in create_app().routes if isinstance(r, APIRoute) for m in r.methods}
    assert served <= mine, "routes served directly by the app are missing from the inventory"


def test_every_state_changing_route_enforces_csrf():
    missing = [
        f"{sorted(r.methods)} {r.path}"
        for r in api_routes()
        if r.methods & STATE_CHANGING and not any(d.dependency is verify_csrf for d in r.dependencies)
    ]
    assert not missing, f"These routes change state without the CSRF check: {missing}"


def test_anonymous_visitors_get_nothing_but_the_allowlisted_pages(client):
    leaked = []
    for r in api_routes():
        if r.path in ANONYMOUS_OK:
            continue
        for method in sorted(r.methods - {"HEAD", "OPTIONS"}):
            resp = client.request(method, concrete(r.path), follow_redirects=False)
            if resp.status_code == 200 or resp.status_code >= 500:
                leaked.append((method, r.path, resp.status_code))
    assert not leaked, f"Reachable without signing in, or crashing: {leaked}"


def test_every_admin_route_refuses_ordinary_users(client, users):
    csrf = login(client, users["requestor"])
    leaked = []
    for r in api_routes():
        if not r.path.startswith("/admin"):
            continue
        for method in sorted(r.methods - {"HEAD", "OPTIONS"}):
            data = {"csrf_token": csrf} if method in STATE_CHANGING else None
            resp = client.request(method, concrete(r.path), data=data, follow_redirects=False)
            if resp.status_code != 403:
                leaked.append((method, r.path, resp.status_code))
    assert not leaked, f"Admin routes an ordinary user can reach: {leaked}"


def test_security_headers_are_on_every_kind_of_response(client, users):
    csrf = csrf_of(client.get("/dev-login").text)
    samples = [
        client.get("/health"),
        client.get("/dev-login"),
        client.get("/"),
        client.get("/no-such-page"),
        client.post("/login", data={}),
        client.post("/health"),
        client.get("/static/app.css"),
    ]
    login(client, users["requestor"])
    samples += [
        client.get("/"),
        client.get("/admin"),
        client.get("/requests/99999999999999999999"),
        client.post("/requests/new", data={"csrf_token": csrf}),
    ]
    for r in samples:
        assert "default-src 'self'" in r.headers["content-security-policy"], r.request.url
        assert r.headers["x-content-type-options"] == "nosniff" and r.headers["x-frame-options"] == "DENY"
        assert r.headers["x-request-id"], "every response carries a request id"
        if not r.request.url.path.startswith("/static"):
            assert r.headers["cache-control"] == "no-store"


def test_errors_never_show_stack_traces_or_internals(client, users):
    login(client, users["requestor"])
    for path in ("/requests/99999999999999999999", "/no-such-page", "/admin"):
        body = client.get(path).text
        for leak in ("Traceback", "sqlalchemy", "psycopg", 'File "/', "sqlite3"):
            assert leak not in body, (path, leak)


# ---------------------------------------------------------------- the deployment files


def compose_services() -> dict[str, str]:
    """service name -> its block of compose.yml (the file is simple enough to read by indentation)."""
    lines = (ROOT / "deploy" / "compose.yml").read_text().splitlines()
    services: dict[str, list[str]] = {}
    current = None
    in_services = False
    for line in lines:
        if re.match(r"^services:\s*$", line):
            in_services = True
        elif re.match(r"^\S", line):
            in_services = False
        elif in_services and (m := re.match(r"^  ([a-z][a-z0-9_-]*):\s*$", line)):
            current = m.group(1)
            services[current] = []
        elif in_services and current:
            services[current].append(line)
    return {k: "\n".join(v) for k, v in services.items()}


def test_every_container_reports_its_health():
    services = compose_services()
    assert {"db", "app", "mailer", "proxy"} <= set(services)
    # the app's check is the image's own HEALTHCHECK; the proxy is checked from outside by verify_deployment.py
    for name in ("db", "mailer"):
        assert "healthcheck:" in services[name] and "disable: true" not in services[name], name
    assert "HEALTHCHECK" in (ROOT / "Dockerfile").read_text()
    assert "app.cli health" in services["mailer"], "the mailer reports queue health"


def test_only_the_proxy_is_published_and_third_party_images_are_pinned_by_digest():
    services = compose_services()
    for name, block in services.items():
        has_ports = re.search(r"^\s+ports:", block, re.M) is not None
        assert has_ports == (name == "proxy"), f"{name}: only the TLS proxy may publish a port"
    assert "restart: unless-stopped" in services["app"] and "restart: unless-stopped" in services["mailer"]
    text = (ROOT / "deploy" / "compose.yml").read_text()
    assert "@sha256:" in text  # nginx pinned in the file; postgres pinned through PT_POSTGRES_IMAGE
    assert re.search(
        r"^PT_POSTGRES_IMAGE=\S+@sha256:[0-9a-f]{64}$", (ROOT / "deploy" / "env.example").read_text(), re.M
    )


def test_the_environment_example_turns_on_production_logging():
    env = (ROOT / "deploy" / "env.example").read_text()
    assert re.search(r"^PT_LOG_FORMAT=json$", env, re.M)
    assert "PT_MAIL_FROM=" in env and not re.search(r"(PASSWORD|SECRET|TOKEN)=\S+", env), (
        "no secret values in the example"
    )


# ---------------------------------------------------------------- the docs describe what the code does

MONITORING = ROOT / "docs" / "runbooks" / "monitoring.md"


def test_the_monitoring_runbook_covers_every_health_check_and_log_stream():
    doc = MONITORING.read_text()
    for check in ("database", "mail", "uploads"):
        assert f"`{check}`" in doc, f"monitoring.md must say what a failing '{check}' check means"
    loggers = set()
    for f in (ROOT / "app").rglob("*.py"):
        loggers |= set(re.findall(r'getLogger\("(procurement\.[a-z_.]+)"\)', f.read_text()))
    assert {"procurement.access", "procurement.audit", "procurement.auth", "procurement.mail"} <= loggers
    for name in sorted(loggers):
        assert f"`{name}`" in doc, f"monitoring.md does not describe the {name} log stream"
    for term in ("/health/deep", "LAST_SUCCESS", "verify_deployment.py", "X-Request-ID"):
        assert term in doc, term


def test_the_production_checklist_references_real_files():
    checklist = (ROOT / "docs" / "PRODUCTION-CHECKLIST.md").read_text()
    for path in re.findall(r"`((?:deploy|scripts|docs|app|tests)/[A-Za-z0-9_./-]+\.[a-z]+)`", checklist):
        assert (ROOT / path).exists(), f"PRODUCTION-CHECKLIST.md mentions {path}, which does not exist"


@pytest.mark.parametrize("script", ["deploy/backup.sh", "deploy/restore-drill.sh", "scripts/verify_deployment.py"])
def test_operational_scripts_are_executable(script):
    assert (ROOT / script).stat().st_mode & 0o111


def test_REQ_011_proxy_looks_the_app_up_again_after_it_restarts():
    """Requirement REQ-011: nginx resolves `app` through Docker's DNS on each use (a variable upstream), so a
    restarted or recreated app container (an upgrade) is reachable without restarting the proxy. A literal
    upstream is resolved once at start, and the proxy answers 502 once the app's address changes."""
    conf = (ROOT / "deploy" / "nginx.conf").read_text()
    assert re.search(r"^\s*resolver 127\.0\.0\.11\b", conf, re.M)
    assert re.search(r"^\s*set \$app_upstream http://app:8080;", conf, re.M)
    assert re.search(r"^\s*proxy_pass \$app_upstream;", conf, re.M)
    assert not re.search(r"proxy_pass http://app", conf)


def test_REQ_013_mailer_health_check_loads_the_mailers_settings():
    """Requirement REQ-013: Docker runs a health check as a new process with only the container's environment,
    not the entrypoint's exports, so the mailer's check sources the secrets file and sets the app role's
    database URL itself. Without them the settings refuse to load and the mailer is always unhealthy."""
    mailer = compose_services()["mailer"]
    check = mailer[mailer.index("healthcheck:") : mailer.index("interval:")]
    assert "CMD-SHELL" in check
    assert ". /run/secrets/app_secrets" in check
    assert 'PT_DATABASE_URL="postgresql+psycopg://pt_app:$$(cat /run/secrets/db_password)@db/procurement"' in check
    assert "python -m app.cli health --only database,mail" in check


def test_REQ_014_database_is_healthy_only_once_it_takes_network_connections():
    """Requirement REQ-014: on first start the postgres image runs its init scripts on a temporary server that
    listens only on the local socket, then stops it. The health check probes over TCP, so `migrate` waits for
    the real server instead of starting against the temporary one and losing its connection."""
    db = compose_services()["db"]
    check = db[db.index("healthcheck:") : db.index("interval:")]
    assert re.search(r"pg_isready -h 127\.0\.0\.1 ", check)


def run_preflight(tmp_path: Path, settings: str, app_secrets: str) -> str:
    """deploy/preflight.sh in a scratch deploy folder. Docker, TLS and DNS checks fail there; the caller
    looks only at the sign-in lines."""
    deploy = tmp_path / "deploy"
    (deploy / "secrets").mkdir(parents=True, mode=0o700)
    (deploy / "compose.yml").write_text("services: {}\n")
    (deploy / ".env").write_text("PT_BASE_URL=https://localhost\n" + settings)
    (deploy / ".env").chmod(0o600)
    (deploy / "secrets" / "app_secrets.sh").write_text(f"export PT_SESSION_SECRET='{'s' * 48}'\n" + app_secrets)
    run = subprocess.run(
        ["bash", str(ROOT / "deploy" / "preflight.sh")], cwd=deploy, capture_output=True, text=True, timeout=120
    )
    return run.stdout


def test_REQ_041_preflight_checks_local_accounts_instead_of_entra_when_entra_is_not_required(tmp_path):
    """Requirement REQ-041: the preflight applies REQ-040's rule, so it neither fails a deployment that
    leaves Entra out on purpose nor passes one that can't sign anybody in."""
    out = run_preflight(
        tmp_path,
        # The authority line is env.example's placeholder, left in place.
        "PT_OIDC_AUTHORITY=https://login.microsoftonline.us/<tenant-id>/v2.0\n"
        "PT_REQUIRE_ENTRA=false\nPT_LOCAL_AUTH=true\nPT_LOCAL_ADMIN_EMAIL=admin@example.com\n",
        "export PT_LOCAL_ADMIN_PASSWORD='" + "-".join(["harbor", "lantern", "quiet", "river"]) + "'\n",
    )
    for line in ("PT_LOCAL_AUTH is true", "PT_LOCAL_ADMIN_EMAIL is set", "PT_LOCAL_ADMIN_PASSWORD is set"):
        assert f"PASS  {line}" in out
    assert "WARN  Entra sign-in is not required" in out
    assert not re.search(r"FAIL .*(OIDC|Entra)", out)

    out = run_preflight(tmp_path / "missing", "PT_REQUIRE_ENTRA=false\nPT_OIDC_CLIENT_ID=abc\n", "")
    for line in ("PT_LOCAL_AUTH is true", "PT_LOCAL_ADMIN_EMAIL is set", "PT_LOCAL_ADMIN_PASSWORD is set"):
        assert f"FAIL  {line}" in out
    assert "FAIL  PT_OIDC_CLIENT_ID is empty" in out  # Entra or local accounts, never both


def test_REQ_041_preflight_still_requires_entra_by_default(tmp_path):
    out = run_preflight(tmp_path, "", "")
    for line in ("PT_OIDC_AUTHORITY is set", "PT_OIDC_CLIENT_ID is set", "PT_OIDC_CLIENT_SECRET is set"):
        assert f"FAIL  {line}" in out
    assert "LOCAL" not in out


def test_REQ_015_every_deployment_names_the_business_timezone():
    """Requirement REQ-015: on-prem (overridable from deploy/.env), Cloud Run staging and the CI staging start."""
    compose = (ROOT / "deploy" / "compose.yml").read_text()
    assert re.search(r"^\s+PT_TIMEZONE: \$\{PT_TIMEZONE:-America/Chicago\}$", compose, re.M)
    assert re.search(r"^\s+PT_TIMEZONE: America/Chicago\b", (ROOT / ".smoke.yml").read_text(), re.M)
    assert "-e PT_TIMEZONE=America/Chicago" in (ROOT / ".github" / "workflows" / "ci.yml").read_text()
