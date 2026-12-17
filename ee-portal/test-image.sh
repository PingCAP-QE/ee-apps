#!/usr/bin/env bash
# Run the shipped Nginx server with the same filesystem restrictions as the chart.
set -euo pipefail
docker build -t ee-portal:smoke .
id=$(docker run -d --rm --read-only --tmpfs /var/cache/nginx:uid=101 --tmpfs /tmp \
  --cap-drop ALL -p 127.0.0.1::8080 ee-portal:smoke)
trap 'docker stop "$id" >/dev/null' EXIT
export PORTAL_URL="http://$(docker port "$id" 8080/tcp)/"
curl -fsS --retry 10 --retry-all-errors --retry-delay 1 --max-time 2 "${PORTAL_URL}healthz" -o /dev/null
npm run test:e2e -- --workers=2
