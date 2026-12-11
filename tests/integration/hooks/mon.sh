#!/bin/sh
# Monitoring hook for verify_deployment.py: Docker's health status of the app and the mailer.
for c in ptinteg-app-1 ptinteg-mailer-1; do
  [ "$(docker inspect -f '{{.State.Health.Status}}' "$c")" = healthy ] || exit 1
done
