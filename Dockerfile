# Procurement Tracker application image.
# Alpine base (Debian-based images often carry unfixed HIGH CVEs in OS packages), pinned by tag
# AND digest. Verified 2026-11-19 (image published 2026-11-05). Recorded in docs/TOOLING.md.
FROM python:3.12.16-alpine3.24@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
# Fail a RUN step if any command in a pipe fails, not just the last one.
SHELL ["/bin/ash", "-eo", "pipefail", "-c"]

# Remove Kerberos/RPC libraries the app never uses. In this base image only Python's deprecated
# `nis` module links libnsl -> libtirpc -> krb5-libs, and krb5-libs 1.22.2-r1 carries HIGH CVEs.
# Re-declaring Python's runtime-dependency list without libnsl/libtirpc (offline: everything it
# needs is already installed) makes apk remove those packages and krb5-libs, which nothing else
# needs. Then delete the nis extension and prove the libraries are gone.
RUN deps="$(apk info -R .python-rundeps 2>/dev/null | grep '^so:' | grep -vE 'libnsl|libtirpc')" \
    && apk add --no-cache --no-network --virtual .python-rundeps $deps \
    && rm -f /usr/local/lib/python3.12/lib-dynload/nis.cpython-312-*.so \
    && if apk info -e libnsl libtirpc krb5-libs >/dev/null 2>&1; then echo "Kerberos/RPC libraries still installed" >&2; exit 1; fi

# OS package fixes that are newer than the pinned base image. smoke-landing blocks on every HIGH CVE
# whether or not a fix exists, and this base (published 2026-11-05) predates fixes for busybox
# (CVE-2026-140044) and OpenSSL (CVE-2026-107494, CVE-2026-124709; QUIC denial of service).
# These are minimum versions, not pins: the build FAILS if the Alpine mirror can't supply them, and
# takes anything newer. Remove this step when the base image digest above is bumped to one that
# already contains these versions (docs/TOOLING.md).
RUN apk add --no-cache --upgrade 'busybox>=1.37.0-r32' 'busybox-binsh>=1.37.0-r32' 'ssl_client>=1.37.0-r32' \
        'libcrypto3>=3.5.10-r0' 'libssl3>=3.5.10-r0' \
    && if apk info -e libnsl libtirpc krb5-libs >/dev/null 2>&1; then echo "Kerberos/RPC libraries came back" >&2; exit 1; fi

WORKDIR /srv/app
COPY requirements/base.txt requirements/base.txt
# Production dependencies only, from the hash-locked file (--require-hashes refuses anything else).
# If your network inspects TLS, pass the corporate CA bundle as a build secret (it is not kept in
# the image): docker build --secret id=extra_ca,src=/path/to/corporate-ca.pem ...
# pip is removed afterwards: the app doesn't install anything at runtime.
RUN --mount=type=secret,id=extra_ca,required=false \
    if [ -s /run/secrets/extra_ca ]; then export PIP_CERT=/run/secrets/extra_ca; fi; \
    pip install --no-cache-dir --require-hashes --no-deps -r requirements/base.txt \
    && pip uninstall -y pip \
    && rm -rf /root/.cache

COPY alembic.ini ./
COPY migrations ./migrations
COPY app ./app
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh

# Run as an unprivileged user. Uploads live on a volume (on-prem) or the container's own disk
# (staging, throwaway); either way this user owns them.
RUN adduser -D -u 10001 -h /srv/app pt \
    && mkdir -p /data/uploads && chown pt /data/uploads \
    && chmod 0555 /usr/local/bin/entrypoint.sh
USER pt

# Safe defaults: production rules unless the deployment says otherwise (see app/config.py).
ENV PT_ENV=production PT_UPLOAD_DIR=/data/uploads PORT=8080
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import os,sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8080') + '/health').status == 200 else 1)"
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
