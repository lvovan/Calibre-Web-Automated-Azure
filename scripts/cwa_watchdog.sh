#!/usr/bin/env bash
# Calibre-Web Automated – fork of Calibre-Web
# Copyright (C) 2024-2026 Calibre-Web Automated contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# See CONTRIBUTORS for full list of authors.
#
# Restarts the web server when it stops answering. A hung server keeps its process alive, so
# s6 alone never restarts it. Any HTTP answer counts as alive: a 503 from /health means a
# dependency is down, which a restart wouldn't fix.

SERVICE="${CWA_WATCHDOG_SERVICE:-/run/service/svc-calibre-web-automated}"
INTERVAL="${CWA_WATCHDOG_INTERVAL:-30}"
TIMEOUT="${CWA_WATCHDOG_TIMEOUT:-10}"
FAILURES="${CWA_WATCHDOG_FAILURES:-4}"
# Extra failed checks tolerated while a restarted server is still starting.
STARTUP_CHECKS="${CWA_WATCHDOG_STARTUP_CHECKS:-20}"
PORT="${CWA_PORT_OVERRIDE:-8083}"

log() { echo "[cwa-watchdog] $*"; }

responds() {
    curl -s -o /dev/null --max-time "$TIMEOUT" "http://127.0.0.1:$PORT/health" ||
        curl -sk -o /dev/null --max-time "$TIMEOUT" "https://127.0.0.1:$PORT/health"
}

log "watching port $PORT every ${INTERVAL}s; restart after $FAILURES failed checks"
armed=0
failed=0
limit=$FAILURES
while sleep "$INTERVAL"; do
    if responds; then
        armed=1
        failed=0
        limit=$FAILURES
        continue
    fi
    # The first start can take many minutes; only watch a server that has answered once.
    [ "$armed" = 1 ] || continue
    [ "$(s6-svstat -o up "$SERVICE")" = true ] || continue
    failed=$((failed + 1))
    log "no answer from /health ($failed/$limit)"
    [ "$failed" -ge "$limit" ] || continue

    pid="$(s6-svstat -o pid "$SERVICE")"
    log "web server unresponsive; dumping thread stacks of pid $pid and restarting it"
    if [ "${pid:-0}" -gt 1 ]; then
        kill -USR1 "$pid"
        sleep 5
    fi
    # SIGKILL: a blocked server never runs its Python SIGTERM handler.
    s6-svc -k "$SERVICE"
    failed=0
    limit=$((FAILURES + STARTUP_CHECKS))
done
