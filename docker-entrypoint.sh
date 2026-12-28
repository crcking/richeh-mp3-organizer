#!/usr/bin/env bash
set -euo pipefail

CONFIG_DIR="${CONFIG_DIR:-/config}"
DATA_DIR="${DATA_DIR:-/data}"
WATCH_ROOT="${WATCH_ROOT:-/watch}"
PUID="${PUID:-999}"
PGID="${PGID:-1000}"

mkdir -p \
  "${CONFIG_DIR}" \
  "${CONFIG_DIR}/cache" \
  "${CONFIG_DIR}/py_packages" \
  "${DATA_DIR}/inbox" \
  "${DATA_DIR}/processing/_staging" \
  "${DATA_DIR}/done" \
  "${DATA_DIR}/review" \
  "${DATA_DIR}/duplicates" \
  "${WATCH_ROOT}" || true

export HOME="${CONFIG_DIR}"
export XDG_CACHE_HOME="${CONFIG_DIR}/cache"
export PYTHONPATH="${CONFIG_DIR}/py_packages:/app:${PYTHONPATH:-}"

if [ "$(id -u)" = "0" ]; then
  if ! getent group "${PGID}" >/dev/null 2>&1; then
    groupadd -g "${PGID}" appgroup >/dev/null 2>&1 || true
  fi
  if ! getent passwd "${PUID}" >/dev/null 2>&1; then
    useradd -u "${PUID}" -g "${PGID}" -M -s /usr/sbin/nologin appuser >/dev/null 2>&1 || true
  fi

  # Only chown app-owned directories (never chown external /watch mounts blindly)
  chown -R "${PUID}:${PGID}" "${CONFIG_DIR}" "${DATA_DIR}" 2>/dev/null || true

  exec gosu "${PUID}:${PGID}" "$@"
fi

exec "$@"
