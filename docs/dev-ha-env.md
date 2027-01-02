# Live dev environment

`.github/workflows/dev-ha-env.yml` runs a throwaway Home Assistant on a GitHub
runner and exposes it, plus your branch's ha-mcp server, through temporary
Cloudflare tunnels. Use it to drive a branch against a real HA without Docker
and without touching your own instance. It boots HA with the E2E suite's own
bring-up and config (user `mcp` / `mcp`, token `TEST_TOKEN` in
`tests/test_constants.py`). The E2E seed gives `mcp` a French interface; after
logging in, change it under your profile (your name at the bottom of the
sidebar) → **Localisation** → **Language**. It is separate from the test suite:
nothing in CI runs it, and its runner script (`.github/dev-ha-env/hold.py`) is
copied into the tracked branch's E2E directory only for the run.

| `platform` | `server` | What runs |
|---|---|---|
| `docker` | `standalone` | HA container; your branch's server runs on the runner |
| `docker` | `embedded` | HA container; the server runs inside the component |
| `haos` | `standalone` | HAOS VM; your branch's server runs on the runner |
| `haos` | `embedded` | HAOS VM; the server runs inside the component |
| `haos` | `app` | HAOS VM; the server runs as the app (add-on) |
| `docker` | `oauth` | HA container; your branch's server runs on the runner as `ha-mcp-oauth`, with the `MCP:` URL's origin as its public URL |

Test on `server=embedded` with the File & YAML Tools entry in place first (the
defaults): the server running in-process inside the component, with the
filesystem tools beside it, is ha-mcp's main install. Use `standalone` or `app`
for a change specific to that mode. `oauth` runs the standalone server through
the `ha-mcp-oauth` entrypoint: `MCP:` answers 401 until a client completes the
consent flow against that URL's origin, so drive the flow first and pass the
access token as a Bearer. The server keeps the origin it started with, so if
the `MCP:` tunnel dies the run reports it as `down` rather than publishing a
new URL; start a new run.

`no_component=true` removes the component's File & YAML Tools entry, like the
no-tools E2E lanes. `strict_bps` (default on, as agents meet it) sets strict
best-practices mode for the standalone and embedded servers. `ha_image`
overrides the Docker image (default: the current stable release, or the branch's
`hacs.json` minimum while that is a newer beta). Pass an explicit version tag to test an older Core release, or `:beta` to test
the current beta. This dev default is independent of the branch's E2E pin. `minutes`
defaults to and is capped at 330. On HAOS, `cpu_max` caps the VM's CPU once Home
Assistant is up (cgroup `cpu.max`, e.g. `25000 100000` for a quarter of a host
core), to reproduce a report from a slow board. A HAOS run builds the HAOS image the first
time the image build files, the test config or the proxy app change, and saves
it to the fork's cache for later runs. A branch whose component differs from
every cached image reuses one with the same base and applies its own component
at boot with a Core restart.

Run it **from your fork only**. The job refuses to run in
`homeassistant-ai/ha-mcp`, whose runners are shared CI capacity.

1. Enable Actions on your fork and sync its `master`, since GitHub only
   dispatches workflows that exist on the default branch. Keep that `master` a
   plain fast-forward of upstream: the post-merge workflows that commit to
   `master` skip every repository but `homeassistant-ai/ha-mcp`, and a branch
   for a pull request is cut from upstream's `master`, never from a fork
   `master` that carries commits of its own.
2. Make a throwaway key pair for this run. The tunnel URLs are published
   only encrypted to its public key, so nothing secret goes to GitHub and
   any machine can start a run:
   ```bash
   openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:4096 -out devenv-key.pem
   ```
3. Start it against any branch of your fork, passing the public key:
   ```bash
   gh workflow run dev-ha-env.yml -R <you>/ha-mcp -f track_ref=<branch> \
     -f platform=docker -f server=embedded \
     -f public_key="$(openssl pkey -in devenv-key.pem -pubout | openssl base64 -A)"
   ```
4. Once the run reaches "Keep running", download and decrypt the URLs. The first
   command lists your latest runs; use the ID of the one you started. The second
   one shows the step it is at:
   ```bash
   gh run list -R <you>/ha-mcp --workflow dev-ha-env.yml --limit 5
   gh run view <run-id> -R <you>/ha-mcp --json jobs --jq '.jobs[].steps[] | select(.status=="in_progress").name'
   gh run download <run-id> -R <you>/ha-mcp -n dev-ha-env-urls
   openssl pkeyutl -decrypt -inkey devenv-key.pem -pkeyopt rsa_padding_mode:oaep -in dev-ha-env-urls.enc -out dev-ha-env-urls.txt
   cat dev-ha-env-urls.txt
   ```
   `HA:` is the HA UI and API. `MCP:` is your branch's server (streamable
   HTTP, path included).

   A new tunnel shows as `down` until the runner can resolve its name. The
   **Keep running** step retries DNS every minute. It restarts a tunnel if
   its process exits, except for OAuth's fixed issuer. When either address
   changes, download `dev-ha-env-urls` into an empty directory and decrypt
   it again. If DNS stays unavailable,
   [run the client on the runner](#using-the-client-on-the-runner).
   After three updates, newer URLs are only in the job log, as a
   `DEVENV_URLS` line holding the same encrypted file in base64. The API
   serves a job's log only once the run ends, so copy the latest value from
   the live log in the browser and decode it before decrypting as above:
   ```bash
   printf '%s' '<value>' | openssl base64 -d -A -out dev-ha-env-urls.enc
   ```

   Test through `MCP:`, the way an agent uses the server: add it to your
   client as a regular MCP server, or, when the agent's client cannot load a
   new server mid-session, drive it one call at a time through a shim.
   [`.github/dev-ha-env/mcpshim.py`](../.github/dev-ha-env/mcpshim.py) is an
   example built on the vendored FastMCP client, so it negotiates protocol
   versions, follows pagination and prints whole results (structured content
   and errors included) as a real client receives them; agents can modify it
   as needed. It runs from a clone of this repository and needs `uv` and a C++
   compiler (`g++` on Debian and Ubuntu, the Xcode command-line tools on macOS),
   because a development dependency builds from source:
   ```bash
   uv run python .github/dev-ha-env/mcpshim.py dev-ha-env-urls.txt tools
   uv run python .github/dev-ha-env/mcpshim.py dev-ha-env-urls.txt describe ha_search
   uv run python .github/dev-ha-env/mcpshim.py dev-ha-env-urls.txt call ha_search '{"query": "kitchen"}'
   ```
   To run BAT scenarios or stories against the environment, pass the
   decrypted file to the BAT runners' `--dev-env` option
   ([`tests/uat/README.md`](../tests/uat/README.md#dev-environment)).
   For a change to the tools, do its setup and its checks with the tools as
   well: creating or verifying state through `HA:`'s REST API routes around
   the tools under test, so a gap in them goes unnoticed. That says what
   counts as a test of the tools; it does not limit how you reach the
   instance. Read or change anything else directly: log in to `HA:` as
   `mcp` / `mcp` in a headless browser to see what a page or dialog shows
   and compare it with a tool's answer, call `HA:`'s REST or WebSocket API
   with `TEST_TOKEN`, or, on HAOS, use the Advanced SSH app's terminal.
5. The run starts on `track_ref`'s commit. For a **standalone or embedded
   server**, push the next commit to the run's switch ref on your fork.
   Only push code you trust to run on the runner.

   ```bash
   git push -f <fork-remote> <commit>:refs/dev-ha-env/<run-id>
   ```

   The runner checks this ref every ten seconds. Both servers run in
   developer mode and keep the same MCP URL. Reconnect if a call fails
   during the switch.

   - **Embedded** on Docker or HAOS builds the bundle on the runner,
     replaces the entire component, restarts Core and waits for the
     embedded webhook. On HAOS the runner waits for Supervisor to finish
     the previous Core job before replacing the files, even if the webhook
     already answers. Home Assistant keeps its configuration. Check
     `ha_dev_manage_mcp_server(action="info")` after the restart. Both
     `running_server_source` and `installed_server_source` should match
     `git rev-parse <commit>:src/ha_mcp`. These IDs describe the server
     source, so a component-only change can leave them unchanged.
   - **Standalone** (`standalone` or `oauth`) syncs dependencies and
     restarts only the server. Home Assistant stays up. Use the Marketplace
     steps below for a component change on this kind of run.

   Read the outcome with
   `ha_get_logs(source="error_log", search="dev-ha-env")`. A successful
   switch names the running commit. If an embedded build fails before
   installation, Core stays up when the runner verifies that the previous
   component is still installed. If you replaced it through the Marketplace
   or the new server fails to start, the runner tries to reinstall the
   previous commit and logs whether it recovered. The runner waits up to
   ten minutes for Core's API and then up to five minutes for the webhook.
   If Core's WebSocket is unreachable on HAOS, the runner uses the HA CLI
   to check Supervisor's jobs and restart Core after restoring the files.
   The runner tries each new ref value once. Push a different commit to
   try again, including the starting commit to go back. If the server is
   unavailable, the job log's `STATUS` lines show the switch and any errors.

   For install and update testing, use the same route as a live installation.

   - **Marketplace** exercises component installation, updates and bundle
     loading. No workflow publishes a branch's build. Push a snapshot of
     the commit to your fork and download that.
     1. On the commit to load (for someone else's pull request, run
        `gh pr checkout <number>` first), build the bundle and push it with
        the commit as a snapshot branch:
        ```bash
        git switch --detach
        uv run --locked python scripts/bundle_component.py --check --archives build
        jq 'del(.zip_release, .filename, .hide_default_branch)' hacs.json > hacs.json.tmp && mv hacs.json.tmp hacs.json
        git add -f hacs.json custom_components/ha_mcp_tools/bundle
        git commit -m "Marketplace snapshot"
        git push -f <fork-remote> HEAD:refs/heads/marketplace/<name>
        git reset HEAD^ && git restore hacs.json && git switch -
        ```
        Git ignores the built bundle, hence `git add -f`. Without the three
        `hacs.json` keys the Marketplace installs the branch's files; with
        them it looks for a release ZIP under the branch's name, finds none
        and refuses the install, which is why a source branch cannot be
        downloaded. The last line returns to your branch and keeps the
        built bundle for the next build. Delete the snapshot branch when
        you are done.
     2. In Settings > Marketplace, add your fork as a custom integration repository and download `marketplace/<name>`. With the MCP tools, use `ha_manage_hacs(action="add_repository", repository="<you>/ha-mcp", category="integration")`, then `ha_manage_hacs(action="download", repository_id=<id>, version="marketplace/<name>")`. On a new run, read and accept the Marketplace warning first.
     3. Restart Core from the Marketplace Repairs card, then confirm the change through the server: `ha_dev_manage_mcp_server(action="info")` reports `running_server_source`, which equals `git rev-parse <sha>:src/ha_mcp` for the commit the running server was built from. `installed_server_source` is the archive on disk, and differs from it between a download and the restart. For each later commit, repeat step 1 with the same branch name, download the branch again and restart Core: the running server stays the old one until the restart.
   - App: install your branch's build as a second app and update it like
     any app. Stage the checkout as an app repository and push it to a
     branch of your fork:
     ```bash
     python3 .github/dev-ha-env/stage_app_repo.py /tmp/app-repo 9.1.0-test.1
     cd /tmp/app-repo && git init -q -b devenv/app && git add -A \
       && git commit -qm app && git push -f git@github.com:<you>/ha-mcp devenv/app
     ```
     Then, in the running instance:
     `ha_manage_app(action="add_repository", repository="https://github.com/<you>/ha-mcp#devenv/app")`,
     `ha_manage_app(slug="<hash>_ha_mcp_branch", action="install")` (the slug
     is in `ha_get_app(source="available")`), and copy the image's app
     options to it, `secret_path` included so the `MCP:` URL keeps working.
     Stop `local_ha_mcp_dev` and start the new app (both use port 9583); do
     both from Settings → Apps, since the `MCP:` URL drops while the apps
     swap. Supervisor builds the app on the instance from your checkout.
     For each later commit, stage again with a higher version (commit in
     the same `/tmp/app-repo`), push, run
     `ha_manage_app(action="check_updates")`, then use `ha_manage_updates`
     to list and install the app's update by entity ID, or use Settings → Apps.
     Reconnect after the server restarts and check the installed version.

   If the embedded server fails at boot, push a working commit to the
   switch ref. You can also log in to `HA:` as `mcp` / `mcp` and open
   **Settings → System → Repairs** for the startup error. Redownload the
   installed version from the Marketplace and restart Home Assistant if
   the bundle cannot be imported.

   The instance is a normal HA you can change. On HAOS, change the Core
   version from Settings → System → Updates, or run
   `ha core update --version <version>` in the Advanced SSH app's terminal;
   apps, integrations and the component install and uninstall as usual. IPv6
   is under Settings → System → Network; the HAOS VM's LAN address is in
   `fec0::/64`. Docker
   HA has no update mechanism, so start the same run again with another
   `ha_image`; the new run replaces the old one.
6. **Cancel the run when you're done.** It does not stop on its own until
   `minutes` runs out, and it holds a runner the whole time:
   ```bash
   gh run cancel <run-id> -R <you>/ha-mcp
   ```
   If you used the switch ref, delete it with
   `git push <fork-remote> :refs/dev-ha-env/<run-id>`.

Anyone who has a tunnel URL has admin on that instance through the public test
credentials. Don't share the URLs, and don't put anything real in it.

## Using the client on the runner

If Cloudflare registers a tunnel but its name returns `NXDOMAIN`, the
embedded server can still be healthy. To use the same MCP client on the
Docker runner, add this step to a branch of your fork's `dev-ha-env.yml`
before the first **Keep running** step. Dispatch with `--ref <workflow-branch>`
and keep `track_ref` set to the revision you want to exercise.

```yaml
      - name: Check MCP from the runner
        working-directory: src
        run: |
          umask 077
          urls="$RUNNER_TEMP/runner-urls.txt"
          printf 'MCP: %s%s\n' "$(cat ../tunnel-mcp.target)" "$(cat ../mcp-path)" > "$urls"
          uv run --no-sync python .github/dev-ha-env/mcpshim.py "$urls" call ha_get_skill_guide '{}' > "$RUNNER_TEMP/guide.json"
```

Use `"$urls"` for further shim calls in that step. The target and webhook
path are the ones the tunnel forwards to. A headless browser on the same
runner can open the address in `../tunnel-ha.target` and sign in as above.
These addresses work inside the job. Keep the URLs and tool output out of
public logs and artifacts. Testing the public tunnel or OAuth still needs
a working public URL.

## Radios without hardware

The runner has no radio. That is not a reason to leave a radio change
untested: emulators stand in below Home Assistant's own integrations, each the
way its upstream tests emulate it. They are optional and start nothing unless
asked for.

On a HAOS run they are apps. `.github/dev-ha-env/stage_emulators_repo.py`
stages them as an app repository:

```bash
python3 .github/dev-ha-env/stage_emulators_repo.py /tmp/emulators
cd /tmp/emulators && git init -q -b devenv/emulators && git add -A \
  && git commit -qm emulators && git push -f git@github.com:<you>/ha-mcp devenv/emulators
```

Then, in the running instance,
`ha_manage_app(action="add_repository", repository="https://github.com/<you>/ha-mcp#devenv/emulators")`,
and install and start the apps you need; `ha_get_app(source="available")`
lists their slugs.

| App | What it runs | Set up Home Assistant |
|---|---|---|
| `zwave_mock` | A Z-Wave JS server on zwave-js's mock controller with one switch node. When inclusion starts, a device joins and runs the S2 key exchange; its DSK and PIN are in the app log. Left unanswered, it is included without security after four minutes. An exclusion removes the device that joined last. | `ha_set_integration(domain="zwave_js")`, answered with `intent_custom`, `use_addon: false` and `ws://127.0.0.1:3000` |
| `zwave_mock_b` | The plain mock in `tests/zwave_mock` (one switch node, no joining device), as a second controller. | The same, with `ws://127.0.0.1:3001` |
| `matter_device`, `matter_device_b` | matter.js virtual on/off lights, commissionable over IP. The pairing code is in the app log. | Install the Matter Server app, set its `enable_test_net_dcl` option, add `matter`, then send `matter/commission` with the code and `network_only: true` |
| `otbr_fake` | The OpenThread Border Router's REST API, with a network it keeps in memory. | `ha_set_integration(domain="otbr")` with `http://127.0.0.1:8081` |
| `zha_emulated` | Started once, it copies the `zha_emulated` integration into the config directory and exits. The integration runs Core's `zha` on an in-memory zigpy radio with a coordinator, two lights and a switch. | `ha_restart`, then `ha_set_integration(domain="zha_emulated")` |

To load a change to an emulator, stage again with a higher version as the
second argument, push, run `ha_manage_app(action="check_updates")` and update
the app.

A Docker run has no apps. Start it with `-f emulators=true` and, once the URLs
are published, the runner builds the same emulators in the background and runs
them as containers, with the Matter Server (`enable_test_net_dcl` set) beside
them; they answer about a minute after the URLs arrive. Home Assistant reaches
them at Docker's bridge gateway, so the set-up column changes only in its
addresses: `ws://172.17.0.1:3000` and `ws://172.17.0.1:3001` for Z-Wave (the
flow asks for the URL at once), `ws://172.17.0.1:5580/ws` for `matter`,
`http://172.17.0.1:8081` for `otbr`. The `zha_emulated` integration is copied
into the config directory first; `ha_restart` and add it as above. The lights'
pairing codes are `34970112332` and `33331812334`, and the joining Z-Wave
device's PIN is the first five digits of its DSK, `45264`. The job log's last
step prints the emulators' own log.
