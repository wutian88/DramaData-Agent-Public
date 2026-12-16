#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")/.."
compose() { docker compose --env-file /dev/null -p dramadata-demo9 -f infra/docker-compose.demo.yml "$@"; }
case "${1:-up}" in
  up|start|serve)
    docker info --format '{{.ServerVersion}}'
    if [[ "${1:-up}" != start ]] || ! docker image inspect dramadata-local:stage25 >/dev/null 2>&1; then
      .venv/bin/python -m scripts.package_demo
    fi
    compose up --wait --wait-timeout 150 -d --no-build --pull never
    echo 'http://127.0.0.1:18501'
    if [[ "${1:-up}" != up ]]; then
      echo 'Keep this window open. Ctrl+C stops the local demo and preserves its volume.'
      trap 'compose down; exit 0' INT TERM
      docker wait "$(compose ps -q ui)"
    fi
    ;;
  check) compose ps -a ;;
  down) compose down ;;
  *) echo "Usage: bash scripts/demo.sh [up|start|serve|check|down]" >&2; exit 2 ;;
esac
