"""A live cloudflared process can announce a name before DNS serves it."""

import subprocess
from pathlib import Path

_TUNNELS = Path(__file__).resolve().parents[4] / ".github" / "dev-ha-env" / "tunnels.sh"


def test_an_unresolvable_mcp_tunnel_is_published_only_once_reachable(
    tmp_path: Path,
) -> None:
    resolver = tmp_path / "getent"
    resolver.write_text(
        '#!/bin/sh\n[ "$2" = ha.test ] || [ -e mcp-ready ]\n', encoding="utf-8"
    )
    resolver.chmod(0o755)
    run = subprocess.run(
        ["bash", "-e", "-c", _SESSION, "session", str(_TUNNELS)],
        cwd=tmp_path,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "RUNNER_TEMP": str(tmp_path)},
        text=True,
        capture_output=True,
        check=True,
    )

    assert (tmp_path / "first").read_text().splitlines() == [
        "HA:  https://ha.test",
        "MCP: down",
    ]
    assert "https://mcp.test/webhook" in (tmp_path / "ready").read_text()
    assert run.stdout.count("DEVENV_URLS ") == 2
    assert "mcp.test" not in run.stdout + run.stderr


_SESSION = r"""
source "$1"
openssl genpkey -quiet -algorithm RSA -out key.pem
openssl pkey -in key.pem -pubout -out url-key.pem
decrypt() {
    openssl pkeyutl -decrypt -inkey key.pem -pkeyopt rsa_padding_mode:oaep \
        -in out/dev-ha-env-urls.enc
}
for name in ha mcp; do
    echo $$ > "tunnel-$name.pid"
    echo "https://$name.test" > "tunnel-$name.url"
done
echo /webhook > mcp-path
publish_urls
decrypt > first
revive_tunnels
[ -z "$URLS_CHANGED" ]
touch mcp-ready
revive_tunnels
[ -n "$URLS_CHANGED" ]
decrypt > ready
revive_tunnels
[ -z "$URLS_CHANGED" ]
"""
