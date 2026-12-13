#!/bin/sh
set -e

# The bind-mounted ./data/browser_states is normally created by the Docker
# daemon as root. Start as root, fix ownership once, then run the worker as
# the unprivileged Playwright user so persistent profiles remain readable.
target="${BROWSER_WORKER_DATA:-/app/data/browser_states}"

if [ "$(id -u)" = "0" ]; then
    mkdir -p "$target"
    # Profiles can hold tens of thousands of files. A recursive chown on every
    # restart delays uvicorn long enough for the healthcheck to fail, so only
    # recurse when the top-level directory is not already owned by pwuser.
    if [ "$(stat -c '%u' "$target")" != "$(id -u pwuser)" ]; then
        chown -R pwuser:pwuser "$target" 2>/dev/null || true
    fi
    chown pwuser:pwuser "$target" 2>/dev/null || true
    export HOME=/home/pwuser
    exec gosu pwuser "$@"
fi

exec "$@"
