# Pinned tooling

| Item | Version | Pin / checksum | Verified | Pinned in |
|---|---|---|---|---|
| Python base image | python:3.12.16-alpine3.24 | sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89 | 2026-11-19, Docker Hub index digest (published 2026-11-05) | Dockerfile |
| nginx image | 1.28.0-bookworm | sha256:552e7481ca93ffccd046aa658dbbed22caefbc09c66fa7cd247cbb90b8a5c609 | 2026-11-09, Docker Hub index digest | deploy/compose.yml |
| PostgreSQL image | 16.10-bookworm | sha256:38471f330eb885e04de130b768d6db4e10469e2311879c7e5c699f6d2d8a1c74 | 2026-11-10, Docker Hub index digest | deploy/.env.example (`PT_POSTGRES_IMAGE`) |
| htmx | 2.0.10 | npm integrity sha512-kdeJe7ZVwaS6QMz/ebBIVtZdpwen6L0OQ5GOhPV9MKBb196TCZeZu4yA7ZIQsaLKv7EpXz+So7KSXNuHXhj7Cw==; file sha256 71ea67185bfa8c98c39d31717c6fce5d852370fcdfd129db4543774d3145c0de | 2026-11-09, npm registry | app/static/htmx-2.0.10.min.js |
| actions/checkout | v7.0.1 | 3d3c42e5aac5ba805825da76410c181273ba90b1 | 2026-11-05 (ATO repo) | .github/workflows/ci.yml |
| actions/setup-python | v7.1.0 | 6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 | 2026-11-05 (ATO repo) | .github/workflows/ci.yml |

## Python packages

All Python packages are hash-pinned in `requirements/base.txt` (runtime) and
`requirements/dev.txt` (pytest, ruff) and installed with `--require-hashes`. They were
resolved for Python 3.12 with a **cool-down**: no release newer than 2026-10-26 is used, so
anything freshly published (and possibly compromised) is skipped.

To recompile, keep the cool-down date about two weeks behind the day you compile:

```bash
uv pip compile requirements/base.in --generate-hashes --python-version 3.12 --exclude-newer <YYYY-MM-DD> -o requirements/base.txt
```

```bash
uv pip compile requirements/dev.in --generate-hashes --python-version 3.12 --exclude-newer <YYYY-MM-DD> -o requirements/dev.txt
```

Main pins: fastapi 0.162.0, starlette 1.10.0, uvicorn 0.54.0, sqlalchemy 2.1.6, alembic 1.20.1,
psycopg 3.3.6, authlib 1.9.1, openpyxl 3.1.5 (reads Deltek .xlsx exports, PR forms and PR Logs), defusedxml 0.7.1 (safe XML parsing of uploaded .xlsx files; openpyxl uses it automatically), jinja2 3.1.6, pydantic-settings 2.16.1, python-multipart 0.0.32,
pytest 9.1.1, ruff 0.17.2.

## Known gaps

- The image build and the full compose stack were verified in a test environment on
  2026-11-10 (see the run sheet). Builds behind a TLS-inspecting proxy need the corporate CA
  passed as the `extra_ca` build secret.
- CI runs the tests on SQLite **and** on PostgreSQL 16 (a service container with the same pinned
  digest as `deploy/.env.example`), and checks the migrations on both (upgrade, `alembic check`,
  downgrade one step, upgrade again). To run the suite on PostgreSQL locally, point
  `PT_TEST_DATABASE_URL` at an empty throwaway database; each test drops and rebuilds its
  tables. The two concurrency tests only run on PostgreSQL.
- `scripts/reset_test_database.py` empties a local throwaway PostgreSQL database (CI only; it
  refuses any host other than localhost).
- **OS package updates in the Dockerfile (2026-12-03):** three HIGH advisories were published against the pinned
  base image's Alpine packages: busybox 1.37.0-r31 (CVE-2026-140044), and OpenSSL 3.5.9-r0 (CVE-2026-107494 and
  CVE-2026-124709, QUIC denial of service). `python:3.12-alpine3.24` had not been republished, so the Dockerfile
  raises exactly those packages to their fixed versions (busybox r32, OpenSSL 3.5.10-r0) as **minimum versions**.
  The build fails if the mirror can't supply them. **Remove that step** when the base image digest is bumped to
  one that already contains them, and record the new digest here. smoke-landing blocks every HIGH, fixed or not,
  so don't add an ignore file; an expiring exception in smoke-landing is the only sanctioned alternative.
- The image removes libnsl/libtirpc/krb5-libs (only Python's unused `nis` module linked them;
  krb5-libs 1.22.2-r1 had HIGH CVEs). `psycopg-binary` vendors its own libpq and Kerberos client
  libraries inside the wheel; image scanners don't see those, and they only matter when
  connecting to PostgreSQL with Kerberos/GSSAPI, which this app doesn't use.
