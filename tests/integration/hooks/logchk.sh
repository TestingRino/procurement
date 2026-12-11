#!/bin/sh
# Log-store hook for verify_deployment.py: the container log is this stack's log store.
docker logs ptinteg-app-1 2>&1 | grep -qF "$MARKER"
