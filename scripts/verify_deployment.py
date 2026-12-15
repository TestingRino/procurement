#!/usr/bin/env python3
"""Verify a deployed Procurement Tracker and produce evidence.

Run it from any pipeline stage (or the jump box) AFTER a deployment, and again whenever something about
the environment changes. It uses only the Python standard library, so it needs nothing installed.

    python scripts/verify_deployment.py --url https://procurement.example.internal --profile production \
        --require-evidence --json evidence.json \
        --log-check-cmd  './siem-query.sh "$MARKER"' \
        --monitor-check-cmd './monitoring-status.sh procurement' \
        --backup-dir /backup

What it checks
  Application   health and deep health, sign-in required, no dev login, no API docs, security headers,
                cookie flags, clean error handling, a request id on every response
  Transport     (https) certificate expiry and verification, HSTS
  Logging       sends a request carrying a unique marker, then runs --log-check-cmd, which must find the
                marker WHERE YOUR LOGS END UP (your SIEM or log host). This proves the whole path:
                app -> container log -> forwarder -> central store.
  Monitoring    runs --monitor-check-cmd, which must exit 0 when your monitoring system sees the service
                as up and being checked.
  Backups       (with --backup-dir, run on the VM) a successful backup in the last 26 hours, newer than
                any failure.

The two hook commands are yours: the script cannot know your SIEM or monitoring product. They receive the
unique marker in $MARKER and the target URL in $TARGET_URL, and must exit 0 for "found / healthy".

--require-evidence turns a skipped evidence check (no hook given) into a FAILURE. Use it in the production
pipeline so a deployment can't go ahead without proof that logging and monitoring work.

Exit codes: 0 all required checks passed, 1 at least one failed, 2 the target could not be reached.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

PASS, FAIL, WARN, SKIP = "PASS", "FAIL", "WARN", "SKIP"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # type: ignore[no-untyped-def]
        return None


class Target:
    def __init__(self, url: str, cafile: str | None, timeout: float):
        self.url = url.rstrip("/")
        if urlparse(self.url).scheme not in ("http", "https"):
            raise SystemExit(f"--url must start with http:// or https:// (got {url!r})")
        self.timeout = timeout
        self.cafile = cafile
        ctx = ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()
        self.opener = urllib.request.build_opener(NoRedirect, urllib.request.HTTPSHandler(context=ctx))
        self.parsed = urlparse(self.url)
        self.https = self.parsed.scheme == "https"

    def request(self, method: str, path: str, data: bytes | None = None, headers: dict[str, str] | None = None):
        # the scheme was checked in __init__: only http(s) can be opened here
        req = urllib.request.Request(self.url + path, data=data, method=method, headers=headers or {})  # noqa: S310
        try:
            with self.opener.open(req, timeout=self.timeout) as r:
                return r.status, r.headers, r.read(200_000)
        except urllib.error.HTTPError as e:  # 3xx (not followed), 4xx, 5xx still carry headers and a body
            return e.code, e.headers, e.read(200_000)


class Report:
    def __init__(self, require_evidence: bool):
        self.items: list[dict[str, str]] = []
        self.require_evidence = require_evidence

    def add(self, cid: str, name: str, status: str, detail: str = "", evidence: bool = False) -> None:
        if evidence and status == SKIP and self.require_evidence:
            status, detail = FAIL, f"{detail} (--require-evidence: this proof is mandatory)"
        self.items.append({"id": cid, "name": name, "status": status, "detail": detail})
        marks = {PASS: "PASS", FAIL: "FAIL", WARN: "WARN", SKIP: "SKIP"}
        print(f"  {marks[status]}  {name}" + (f"\n        {detail}" if detail and status != PASS else ""))

    @property
    def failed(self) -> bool:
        return any(i["status"] == FAIL for i in self.items)


def header(h, name: str) -> str:
    return h.get(name, "") or ""


# --------------------------------------------------------------------------------------- checks


def check_application(t: Target, rep: Report, profile: str) -> None:
    code, _h, body = t.request("GET", "/health")
    rep.add(
        "health", "Liveness: GET /health answers ok", PASS if code == 200 and b'"ok"' in body else FAIL, f"HTTP {code}"
    )

    code, _h, body = t.request("GET", "/health/deep")
    try:
        deep = json.loads(body or b"{}")
    except ValueError:
        deep = {}
    bad = [k for k, v in deep.get("checks", {}).items() if v != "ok"]
    rep.add(
        "health_deep",
        "Readiness: GET /health/deep (database, migrations, mail queue, upload volume)",
        PASS if code == 200 and deep.get("status") == "ok" else FAIL,
        f"HTTP {code}; failing checks: {', '.join(bad) or 'unknown'} (see Admin > Status)",
    )

    code, h, _ = t.request("GET", "/")
    loc = header(h, "Location")
    rep.add(
        "auth_required",
        "Anonymous visitors are sent to sign in (no data without authentication)",
        PASS if code in (302, 303, 307) and "login" in loc else FAIL,
        f"HTTP {code} Location={loc or '-'}",
    )

    code, _h, _ = t.request("GET", "/dev-login")
    rep.add(
        "no_dev_login",
        "The passwordless development login does not exist",
        PASS if code == 404 else FAIL,
        f"GET /dev-login returned HTTP {code}; it must be 404 outside development",
    )

    exposed = [p for p in ("/docs", "/redoc", "/openapi.json") if t.request("GET", p)[0] != 404]
    rep.add("no_api_docs", "API documentation is not exposed", PASS if not exposed else FAIL, f"reachable: {exposed}")

    _c, h, _ = t.request("GET", "/login")
    csp = header(h, "Content-Security-Policy")
    problems = []
    if "default-src 'self'" not in csp or "unsafe-inline" in csp or "unsafe-eval" in csp:
        problems.append("Content-Security-Policy missing or weak")
    if header(h, "X-Content-Type-Options").lower() != "nosniff":
        problems.append("X-Content-Type-Options")
    if header(h, "X-Frame-Options").upper() != "DENY":
        problems.append("X-Frame-Options")
    for name in ("Referrer-Policy", "Permissions-Policy"):
        if not header(h, name):
            problems.append(name)
    if "no-store" not in header(h, "Cache-Control"):
        problems.append("Cache-Control: no-store")
    rep.add(
        "headers",
        "Security headers (CSP, nosniff, frame, referrer, permissions, no-store)",
        PASS if not problems else FAIL,
        "missing or weak: " + ", ".join(problems),
    )

    server = header(h, "Server")
    leaks = bool(re.search(r"\d+\.\d+", server)) or "uvicorn" in server.lower()
    rep.add(
        "server_header",
        "The Server header does not reveal software or versions",
        WARN if leaks else PASS,
        f"Server: {server}",
    )

    cookies = h.get_all("Set-Cookie") or []
    session = next((c for c in cookies if c.startswith("pt_session=")), "")
    if not session:
        rep.add(
            "cookie", "Session cookie flags", WARN, "no session cookie was set on /login, so its flags were not checked"
        )
    else:
        low = session.lower()
        missing = [
            f
            for f, ok in (
                ("HttpOnly", "httponly" in low),
                ("SameSite=Lax", "samesite=lax" in low),
                ("Secure", "secure" in low or not t.https),
            )
            if not ok
        ]
        rep.add(
            "cookie",
            "Session cookie is HttpOnly, SameSite=Lax" + (" and Secure" if t.https else ""),
            PASS if not missing else FAIL,
            f"missing: {', '.join(missing)}",
        )

    if t.https:
        hsts = header(h, "Strict-Transport-Security")
        m = re.search(r"max-age=(\d+)", hsts)
        rep.add(
            "hsts",
            "HTTP Strict Transport Security (at least one year)",
            PASS if m and int(m.group(1)) >= 31_536_000 else FAIL,
            f"Strict-Transport-Security: {hsts or '-'}",
        )

    code, h, _ = t.request("GET", "/static/app.css")
    rep.add(
        "static",
        "Static files are served with the same security headers",
        PASS if code == 200 and header(h, "Content-Security-Policy") else FAIL,
        f"HTTP {code}",
    )

    c1, _h, b1 = t.request("GET", "/requests/99999999999999999999")
    c2, _h, _ = t.request("POST", "/login", data=b"email=a&password=b")  # no CSRF token
    c3, _h, b3 = t.request("GET", "/no-such-page-" + uuid.uuid4().hex[:6])
    clean = (
        c1 < 500
        and c2 in (400, 401, 403)
        and c3 in (303, 404)
        and b"Traceback" not in b1 + b3
        and b"sqlalchemy" not in (b1 + b3).lower()
    )
    rep.add(
        "errors",
        "Bad input gives clean errors (no 500s, no stack traces, CSRF enforced)",
        PASS if clean else FAIL,
        f"out-of-range id: HTTP {c1}; POST without CSRF: HTTP {c2}; unknown page: HTTP {c3}",
    )

    _c, h, _ = t.request("GET", "/health")
    rep.add(
        "request_id",
        "Every response carries an X-Request-ID (the access log is active)",
        PASS if re.fullmatch(r"[0-9a-f]{16}", header(h, "X-Request-ID")) else FAIL,
        f"X-Request-ID: {header(h, 'X-Request-ID') or '-'}",
    )


def check_tls(t: Target, rep: Report, profile: str) -> None:
    if not t.https:
        rep.add(
            "tls",
            "TLS certificate",
            FAIL if profile == "production" else SKIP,
            "the target is not https; production must be served over HTTPS",
        )
        return
    host, port = t.parsed.hostname, t.parsed.port or 443
    try:
        ctx = ssl.create_default_context(cafile=t.cafile or os.environ.get("SSL_CERT_FILE"))
        with (
            socket.create_connection((host, port), timeout=t.timeout) as sock,
            ctx.wrap_socket(sock, server_hostname=host) as s,
        ):
            cert, version = s.getpeercert(), s.version()
    except (ssl.SSLError, OSError) as e:
        rep.add(
            "tls",
            "TLS certificate is valid for this hostname and trusted",
            FAIL,
            f"{type(e).__name__}: {e}. If you use an internal CA, pass its certificate with --cafile.",
        )
        return
    expires = datetime.strptime(cert["notAfter"], "%b %d %H:%M:%S %Y %Z").replace(tzinfo=UTC)
    days = (expires - datetime.now(UTC)).days
    status = FAIL if days < 7 else WARN if days < 30 else PASS
    rep.add(
        "tls_expiry",
        f"Certificate valid and not expiring soon ({days} days left, {version})",
        status,
        f"expires {expires:%Y-%m-%d}; renew it and replace deploy/tls/server.crt",
    )
    rep.add("tls_version", "TLS 1.2 or newer", PASS if version in ("TLSv1.2", "TLSv1.3") else FAIL, str(version))


def run_hook(cmd: str, env_extra: dict[str, str], timeout: float, retry_seconds: float = 0) -> tuple[bool, str]:
    """Run the operator's hook program (no shell). The command is split like a shell would split it,
    but variables are NOT expanded: the hook reads MARKER and TARGET_URL from its environment.
    To use pipes or redirects, put them in a script and give the script's path here."""
    try:
        argv = shlex.split(cmd)
    except ValueError as e:
        return False, f"cannot parse the hook command ({e}). Quote it like a shell command, without pipes."
    if not argv:
        return False, "the hook command is empty"
    env = {**os.environ, **env_extra}
    waiter = threading.Event()
    deadline = time.monotonic() + retry_seconds
    while True:
        try:
            r = subprocess.run(["/usr/bin/env", "--", *argv], env=env, capture_output=True, text=True, timeout=timeout)  # noqa: S603  the operator's own hook, run without a shell
        except subprocess.TimeoutExpired:
            return False, f"timed out after {timeout:.0f}s"
        except OSError as e:
            return False, f"could not start the hook: {e}"
        if r.returncode == 0:
            return True, (r.stdout.strip().splitlines() or [""])[-1][:200]
        if time.monotonic() >= deadline:
            return False, f"exit {r.returncode}: {(r.stderr or r.stdout).strip()[:200]}"
        waiter.wait(5)  # poll interval while the log store catches up


def check_logging(t: Target, rep: Report, args: argparse.Namespace) -> None:
    marker = "PTCHK-" + uuid.uuid4().hex[:12]
    t.request("GET", f"/_probe/{marker}")  # a 404 on a unique path: logged at WARNING with the path
    if not args.log_check_cmd:
        rep.add(
            "log_pipeline",
            "Logs reach the central log store (end to end)",
            SKIP,
            f"no --log-check-cmd given. Probe marker sent: {marker}. Search your SIEM for it.",
            evidence=True,
        )
        return
    ok, detail = run_hook(
        args.log_check_cmd, {"MARKER": marker, "TARGET_URL": t.url}, args.hook_timeout, retry_seconds=args.log_wait
    )
    rep.add(
        "log_pipeline",
        f"Logs reach the central log store: marker {marker} found",
        PASS if ok else FAIL,
        detail + " -- the container is logging, but the marker did not arrive where your "
        "logs are kept. Check the log forwarder.",
    )


def check_monitoring(t: Target, rep: Report, args: argparse.Namespace) -> None:
    if not args.monitor_check_cmd:
        rep.add(
            "monitoring",
            "The monitoring system sees this service as up",
            SKIP,
            "no --monitor-check-cmd given.",
            evidence=True,
        )
        return
    ok, detail = run_hook(args.monitor_check_cmd, {"TARGET_URL": t.url, "MARKER": ""}, args.hook_timeout)
    rep.add("monitoring", "The monitoring system sees this service as up and checked", PASS if ok else FAIL, detail)


def check_backups(rep: Report, backup_dir: str | None) -> None:
    if not backup_dir:
        rep.add(
            "backups",
            "A recent successful backup exists",
            SKIP,
            "no --backup-dir given (run on the VM).",
            evidence=True,
        )
        return
    d = Path(backup_dir)
    last = d / "LAST_SUCCESS"
    if not last.is_file():
        rep.add(
            "backups", "A recent successful backup exists", FAIL, f"{last} does not exist: no backup has completed."
        )
        return
    age_h = (time.time() - last.stat().st_mtime) / 3600
    failure = d / "LAST_FAILURE"
    newer_failure = failure.is_file() and failure.stat().st_mtime > last.stat().st_mtime
    rep.add(
        "backups",
        f"A successful backup in the last 26 hours (last was {age_h:.1f} h ago)",
        PASS if age_h <= 26 and not newer_failure else FAIL,
        "a backup failed after the last success" if newer_failure else "the last good backup is too old",
    )


# --------------------------------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", required=True, help="base URL of the deployment, e.g. https://procurement.example.internal")
    p.add_argument("--profile", choices=["staging", "production"], default="production")
    p.add_argument("--require-evidence", action="store_true", help="a skipped evidence check counts as a failure")
    p.add_argument("--log-check-cmd", help='command that exits 0 when "$MARKER" is found in the central log store')
    p.add_argument("--log-wait", type=float, default=90, help="seconds to keep retrying the log check (forwarders lag)")
    p.add_argument("--monitor-check-cmd", help="command that exits 0 when monitoring reports the service up")
    p.add_argument("--hook-timeout", type=float, default=60)
    p.add_argument("--backup-dir", help="backup folder on this machine (checks LAST_SUCCESS)")
    p.add_argument("--cafile", help="CA certificate for an internal CA")
    p.add_argument("--timeout", type=float, default=15)
    p.add_argument("--json", dest="json_path", help="write the evidence report to this file")
    args = p.parse_args(argv)

    t = Target(args.url, args.cafile, args.timeout)
    print(f"Verifying {t.url} (profile: {args.profile}) at {datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ}")
    try:
        t.request("GET", "/health")
    except (urllib.error.URLError, OSError, ssl.SSLError) as e:
        print(f"Cannot reach {t.url}: {e}", file=sys.stderr)
        return 2
    rep = Report(args.require_evidence)
    print("\nApplication")
    check_application(t, rep, args.profile)
    print("\nTransport")
    check_tls(t, rep, args.profile)
    print("\nLogging and monitoring evidence")
    check_logging(t, rep, args)
    check_monitoring(t, rep, args)
    print("\nBackups")
    check_backups(rep, args.backup_dir)

    counts = {s: sum(1 for i in rep.items if i["status"] == s) for s in (PASS, FAIL, WARN, SKIP)}
    print(f"\n{counts[PASS]} passed, {counts[FAIL]} failed, {counts[WARN]} warnings, {counts[SKIP]} skipped")
    if args.json_path:
        commit = os.environ.get("GIT_COMMIT") or os.environ.get("CI_COMMIT_SHA") or os.environ.get("GITHUB_SHA") or ""
        Path(args.json_path).write_text(
            json.dumps(
                {
                    "generated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "url": t.url,
                    "profile": args.profile,
                    "commit": commit,
                    "require_evidence": args.require_evidence,
                    "passed": not rep.failed,
                    "summary": counts,
                    "results": rep.items,
                },
                indent=2,
            )
            + "\n"
        )
        print(f"evidence written to {args.json_path}")
    return 1 if rep.failed else 0


if __name__ == "__main__":
    sys.exit(main())
