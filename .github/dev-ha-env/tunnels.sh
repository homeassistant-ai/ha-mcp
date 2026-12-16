# Quick tunnels for dev-ha-env.yml, sourced by its boot and keep-running steps.
#
# A quick tunnel gets a new URL every time it starts, so a tunnel that fails
# to start is retried and one that dies is restarted; either way the URLs are
# encrypted to the run's public key again: the workflow uploads them as the
# dev-ha-env-urls artifact, and each publish also prints a DEVENV_URLS line.
# State lives in tunnel-<name>.{target,pid,url,published,log} beside the workflow.

# Start the <name> tunnel to <target>, retrying; return 1 if every attempt failed.
start_tunnel() {
  local name=$1 target=$2 log="tunnel-$1.log" pid url attempt i
  echo "$target" > "tunnel-$name.target"
  rm -f "tunnel-$name.url"
  for attempt in 1 2 3 4 5; do
    nohup ./cloudflared tunnel --no-autoupdate --url "$target" > "$log" 2>&1 &
    pid=$!
    echo "$pid" > "tunnel-$name.pid"
    url=""
    for i in $(seq 1 30); do
      # cloudflared names api.trycloudflare.com when it fails to get a quick
      # tunnel; that host is never ours.
      url=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$log" \
        | grep -v '^https://api\.' | head -1)
      [ -n "$url" ] && break
      kill -0 "$pid" 2>/dev/null || break
      sleep 2
    done
    if [ -n "$url" ]; then
      echo "::add-mask::$url"
      echo "::add-mask::${url#https://}"
      echo "$url" > "tunnel-$name.url"
      return 0
    fi
    kill "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
    echo "::warning::The $name tunnel did not start (attempt $attempt); retrying."
    # A URL printed after the last poll was never masked: keep it out of the
    # public log. api.trycloudflare.com, the failing endpoint, stays readable.
    tail -5 "$log" | sed -E 's#https://[a-z0-9-]{5,}\.trycloudflare\.com#<tunnel url>#g'
    sleep $((attempt * 20))
  done
  return 1
}

# cloudflared can register a tunnel while its public name still returns
# NXDOMAIN. Keep the original URL (also the OAuth issuer) and retry DNS on
# the next pass. Only a change a client can use needs a new artifact.
publish_urls() {
  local ha mcp name url previous
  URLS_CHANGED=""
  for name in ha mcp; do
    url=down
    if [ -s "tunnel-$name.url" ]; then
      url=$(cat "tunnel-$name.url")
    fi
    previous=$(cat "tunnel-$name.published" 2>/dev/null || true)
    [ "$url" != "$previous" ] || continue
    if [ "$url" != down ] && ! timeout 5 getent ahosts "${url#https://}" >/dev/null 2>&1; then
      [ "$previous" != down ] || continue
      echo "::warning::The $name tunnel is waiting for DNS. Keep running will check again."
      url=down
    fi
    echo "$url" > "tunnel-$name.published"
    URLS_CHANGED=1
  done
  [ -n "$URLS_CHANGED" ] || return 0
  ha=$(cat tunnel-ha.published)
  mcp=$(cat tunnel-mcp.published)
  [ "$mcp" = down ] || mcp="$mcp$(cat mcp-path)"
  mkdir -p out
  printf 'HA:  %s\nMCP: %s\n' "$ha" "$mcp" \
    | openssl pkeyutl -encrypt -pubin -inkey "$RUNNER_TEMP/url-key.pem" \
      -pkeyopt rsa_padding_mode:oaep -out out/dev-ha-env-urls.enc
  echo "DEVENV_URLS $(openssl base64 -A -in out/dev-ha-env-urls.enc)"
}

# Restart exited processes and recheck any names still waiting for DNS.
revive_tunnels() {
  local name
  for name in ha mcp; do
    if ! kill -0 "$(cat "tunnel-$name.pid" 2>/dev/null)" 2>/dev/null \
      || [ ! -s "tunnel-$name.url" ]; then
      if [ "$name" = mcp ] && [ "${DEVENV_OAUTH:-}" = 1 ]; then
        # ha-mcp-oauth advertises the URL it started with as its issuer; a
        # new quick-tunnel URL would publish an endpoint whose OAuth flows
        # all fail. Report the MCP URL as down instead.
        echo "::error::The mcp tunnel is down; the OAuth server still advertises its old URL. Start a new run."
        rm -f "tunnel-$name.url"
        continue
      fi
      echo "::warning::The $name tunnel is down; restarting it, so its URL changes."
      start_tunnel "$name" "$(cat "tunnel-$name.target")" || true
    fi
  done
  publish_urls
}

# Watch the holder and revive tunnels. When the URLs change, return with
# urls_changed=true so the workflow uploads the URLs artifact again; with
# "last", keep going and leave the new URLs in the job log only.
keep_running() {
  while kill -0 "$(cat hold.pid)" 2>/dev/null; do
    sleep 60
    grep -E "STATUS|Traceback|Error" env.log | tail -3 || true
    revive_tunnels
    if [ -n "$URLS_CHANGED" ] && [ "${1:-}" != last ]; then
      echo "urls_changed=true" >> "$GITHUB_OUTPUT"
      return 0
    fi
  done
  tail -80 env.log
}
