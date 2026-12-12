#!/usr/bin/env bash
# Prepare the latest published stable release for hamcp-demo.service.
set -euo pipefail

root=${1:?usage: deploy-demo-release.sh RELEASE_DIRECTORY}
mkdir -p "$root"
# Setup and the update service can both stage a release.
exec 8>"$root/.deploy.lock"
flock 8
tag=$(curl -fsS --retry 3 --max-time 30 \
    https://api.github.com/repos/homeassistant-ai/ha-mcp/releases/latest |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["tag_name"])')
[[ "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || {
    echo "Unexpected stable release tag: $tag" >&2
    exit 1
}

stage=$(mktemp -d "$root/.stage.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
candidate="$root/$tag"
if [[ ! -d "$candidate" ]]; then
    curl -fsS --retry 3 --max-time 180 \
        "https://codeload.github.com/homeassistant-ai/ha-mcp/tar.gz/refs/tags/$tag" \
        -o "$stage/release.tar.gz"
    mkdir "$stage/release"
    tar -xzf "$stage/release.tar.gz" -C "$stage/release" --strip-components=1 \
        "ha-mcp-${tag#v}/hacs.json" \
        "ha-mcp-${tag#v}/tests/test_constants.py" \
        "ha-mcp-${tag#v}/tests/initial_test_state" \
        "ha-mcp-${tag#v}/custom_components/ha_mcp_tools"
    if python3 -c 'import json,sys; sys.exit(not json.load(open(sys.argv[1])).get("zip_release"))' "$stage/release/hacs.json"; then
        # Marketplace bundles contain generated dependencies absent from Git tags.
        curl -fsS --retry 3 --max-time 180 \
            "https://github.com/homeassistant-ai/ha-mcp/releases/download/$tag/ha_mcp_tools.zip" \
            -o "$stage/component.zip"
        python3 -m zipfile -e "$stage/component.zip" "$stage/component"
        test -f "$stage/component/manifest.json"
        rm -rf -- "$stage/release/custom_components/ha_mcp_tools"
        mv -- "$stage/component" "$stage/release/custom_components/ha_mcp_tools"
    fi
    if [[ ! -f "$stage/release/custom_components/ha_mcp_tools/embedded_read_only.py" ]]; then
        echo "$tag lacks enforced embedded read-only mode" >&2
        exit 1
    fi
    candidate="$stage/release"
fi

# Release Publish runs in parallel with the demo workflow. A bundled server
# has no ha-mcp pin and needs no PyPI lookup.
if [[ "$(readlink "$root/current" || true)" != "$tag" ]]; then
    pin=$(python3 - "$candidate/custom_components/ha_mcp_tools/manifest.json" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as manifest:
    requirements = json.load(manifest).get("requirements", [])
for requirement in requirements:
    if requirement.startswith("ha-mcp=="):
        print(requirement.split("==", 1)[1])
PY
    )
    if [[ -n "$pin" ]]; then
        [[ "$pin" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || exit 1
        for attempt in {1..10}; do
            if curl -fsS --max-time 10 -o /dev/null "https://pypi.org/pypi/ha-mcp/$pin/json"; then
                echo "PyPI serves ha-mcp $pin"
                break
            fi
            if (( attempt == 10 )); then
                echo "PyPI does not serve ha-mcp $pin yet; keeping current release" >&2
                exit 1
            fi
            sleep 20
        done
    fi
fi
if [[ "$candidate" == "$stage/release" ]]; then
    mv -T -- "$candidate" "$root/$tag"
fi
# Pull before switching. On small hosts unpacking Core can take several minutes.
image=$(sed -n 's/^_DEFAULT_HA_TEST_IMAGE = "\(.*\)"$/\1/p' "$root/$tag/tests/test_constants.py")
[[ "$image" =~ ^ghcr\.io/home-assistant/home-assistant:[0-9]+\.[0-9]+\.[0-9]+$ ]] || {
    echo "Missing stable Home Assistant image pin in $tag" >&2
    exit 1
}
docker image inspect "$image" >/dev/null 2>&1 || docker pull "$image"

# Serialize the switch with the reset's readiness acknowledgement.
exec 9>"$root/.selection.lock"
flock 9
# Track failed starts too, so the next healthy reset can reclaim their images.
printf '%s\n' "$image" > "$stage/image"
mv -Tf -- "$stage/image" "$root/$tag/.demo-image"
# Refresh host lifecycle code even when reusing a cached release.
for release in "$root/$tag" "$root/current" "$root/previous"; do
    [[ -d "$release/tests" ]] || continue
    cp -- "$(dirname "$0")/../test_env_manager.py" "$stage/launcher"
    mv -Tf -- "$stage/launcher" "$release/tests/test_env_manager.py"
done
if [[ "$(readlink "$root/current" || true)" == "$tag" ]]; then
    echo "Demo already follows $tag"
    exit 0
fi
# A pending release has not proved it can serve requests yet.
if [[ -L "$root/current" && ! -e "$root/restart-required" ]]; then
    ln -s -- "$(readlink "$root/current")" "$stage/previous"
    mv -Tf -- "$stage/previous" "$root/previous"
fi
touch "$root/restart-required"
ln -s -- "$tag" "$stage/current"
mv -Tf -- "$stage/current" "$root/current"
echo "Selected stable demo release $tag"
