#!/usr/bin/env bash
# Runs as the demo service user. Only manage this instance and its own releases.
set -euo pipefail
name=hamcp-public-demo
root=${2:?missing release directory}
if [[ ${1:-} == prepare ]]; then
    # The unit runs inside the release selected when the reset began.
    pwd -P > "$root/.starting"
    # A crashed testcontainers process can leave its container holding the port.
    # Docker may still be removing it after the launcher was interrupted.
    for attempt in {1..30}; do
        container=$(docker ps -aq --filter "name=^/${name}$")
        [[ -n "$container" ]] || exit 0
        docker rm -f "$container" && exit 0
        sleep 2
    done
    echo "Timed out removing $name" >&2
    exit 1
fi

lock_selection() {
    exec 9>"$root/.selection.lock"
    flock 9
    if [[ "$(cat "$root/.starting")" != "$(readlink -f "$root/current")" ]]; then
        echo "A newer release was selected during this start; leaving its restart pending"
        exit 0
    fi
}
if [[ ${1:-} == recover ]]; then
    # A unit that already passed readiness may be stopping for a new deployment.
    [[ -f "$root/.starting" ]] || exit 0
    lock_selection
    if [[ ${SERVICE_RESULT:-success} != success && -f "$root/restart-required" && -d "$root/previous" ]]; then
        # The failed start stays visible to the caller. Restart=on-failure
        # boots the last working version instead of looping on a bad upgrade.
        ln -sfn -- "$(readlink "$root/previous")" "$root/.rollback"
        mv -Tf -- "$root/.rollback" "$root/current"
        rm -f -- "$root/restart-required"
        echo "Demo upgrade failed, reverting to $(readlink "$root/current")" >&2
    fi
    exit 0
fi
[[ ${1:-} == ready ]] || exit 2
url="http://127.0.0.1:${HA_TEST_PORT:?}/api/webhook/mcp_public_demo"
until response=$(curl -fsS --max-time 8 -H 'Content-Type: application/json' \
    -H 'Accept: application/json, text/event-stream' \
    --data '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"demo-health","version":"1"}}}' \
    "$url" 2>/dev/null) && grep -q '"serverInfo"' <<< "$response"; do
    sleep 5
done

lock_selection
active=$(readlink "$root/current")
previous=$(readlink "$root/previous" || true)
image=$(docker inspect --format '{{.Config.Image}}' "$name")
[[ "$image" == ghcr.io/home-assistant/home-assistant:* ]] || exit 1
printf '%s\n' "$image" > "$root/current/.demo-image"
rm -f -- "$root/restart-required" "$root/.starting"

# Never prune the Docker host globally. Only remove images recorded by this service.
# A selector may be staging a cached release. Defer cleanup without blocking it.
exec 8>"$root/.deploy.lock"
flock -n 8 || exit 0
for release in "$root"/v* "$root"/pilot-*; do
    [[ -d "$release" && ! -L "$release" && -f "$release/.demo-image" ]] || continue
    tag=${release##*/}
    [[ "$tag" =~ ^(v[0-9]+\.[0-9]+\.[0-9]+|pilot-[a-f0-9]+)$ ]] || continue
    [[ "$tag" != "$active" && "$tag" != "$previous" ]] || continue
    old=$(cat "$release/.demo-image")
    if [[ "$old" == ghcr.io/home-assistant/home-assistant:* && "$old" != "$image" ]] &&
        ! grep -Fxq -- "$old" "$root/previous/.demo-image" 2>/dev/null &&
        docker image inspect "$old" >/dev/null 2>&1; then
        # Slow disks can spend minutes reclaiming layers. Retry at next reset.
        timeout 60 docker image rm "$old" || continue
    fi
    rm -rf -- "$release"
done
