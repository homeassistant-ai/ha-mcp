#!/usr/bin/env bash
# Prepare the latest published stable release for hamcp-demo.service.
set -euo pipefail

root=${1:?usage: deploy-demo-release.sh RELEASE_DIRECTORY}
tag=$(curl -fsS --retry 3 --max-time 30 \
    https://api.github.com/repos/homeassistant-ai/ha-mcp/releases/latest |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["tag_name"])')
[[ "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || {
    echo "Unexpected stable release tag: $tag" >&2
    exit 1
}

mkdir -p "$root"
if [[ "$(readlink "$root/current" || true)" == "$tag" ]]; then
    echo "Demo already follows $tag"
    exit 0
fi

stage=$(mktemp -d "$root/.stage.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
if [[ ! -d "$root/$tag" ]]; then
    curl -fsS --retry 3 --max-time 180 \
        "https://codeload.github.com/homeassistant-ai/ha-mcp/tar.gz/refs/tags/$tag" \
        -o "$stage/release.tar.gz"
    mkdir "$stage/release"
    tar -xzf "$stage/release.tar.gz" -C "$stage/release" --strip-components=1 \
        "ha-mcp-${tag#v}/tests/test_env_manager.py" \
        "ha-mcp-${tag#v}/tests/test_constants.py" \
        "ha-mcp-${tag#v}/tests/initial_test_state" \
        "ha-mcp-${tag#v}/custom_components/ha_mcp_tools"
    if ! grep -qF -- '--demo-component' "$stage/release/tests/test_env_manager.py"; then
        echo "$tag predates the embedded demo setup" >&2
        exit 1
    fi
    if [[ ! -f "$stage/release/custom_components/ha_mcp_tools/embedded_read_only.py" ]]; then
        echo "$tag lacks enforced embedded read-only mode" >&2
        exit 1
    fi
    mv -T -- "$stage/release" "$root/$tag"
fi
ln -s -- "$tag" "$stage/current"
mv -Tf -- "$stage/current" "$root/current"
echo "Selected stable demo release $tag"
