#!/bin/sh
# BusyBox tools already present in the Nginx image; one owner, one log volume.
set -eu
log=/var/log/velorian/proxy.jsonl
limit=${ALPHA_PROXY_LOG_MAX_BYTES:-10485760}
case "$limit" in ''|*[!0-9]*) exit 1 ;; esac
[ "$limit" -gt 0 ] || exit 1
mkdir -p /var/log/velorian
rotate() {
    [ -f "$log" ] || return 0
    size=$(stat -c %s "$log") || return 1
    [ "$size" -ge "$limit" ] || return 0
    # Nginx continues writing the renamed descriptor until reopen completes.
    # Never truncate an active descriptor or remove the current file first.
    rm -f "$log.5" || return 1
    for i in 4 3 2 1; do
        if [ -f "$log.$i" ]; then mv "$log.$i" "$log.$((i+1))" || return 1; fi
    done
    mv "$log" "$log.1" || return 1
    nginx -s reopen || return 1
}
if [ "${1:-}" = --once ]; then
    rotate
    exit
fi
(
    while sleep 5; do
        # Unexpected rotation failure terminates the container so a writable
        # but unbounded log does not silently consume the server disk.
        if ! rotate; then kill -TERM 1; exit 1; fi
    done
) &
