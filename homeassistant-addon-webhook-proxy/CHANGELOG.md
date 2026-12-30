# CHANGELOG

<!-- version list -->

## 3.0.7

_Released 2026-12-28_

### Maintenance

- The app builds on a newer Python base image, which brings Python 3.14.11,
  OpenSSL 3.5.10 and Debian's updated `libc6`, `libzstd1` and `zlib1g`
  packages. The proxy itself behaves as before.
- Home Assistant now shows only the pending releases' notes for an update of
  this app, instead of the whole changelog (#3301).

## 3.0.6

_Released 2026-11-27_

### Breaking change for connections with OAuth turned off

- The proxy now sends sign-in redirects only to allowed callback URLs. The
  built-in list covers Claude, Claude Code, the standard ChatGPT connector, and
  Gemini Enterprise. If your connector stops on a page showing its callback URL,
  add that URL under **Allowed OAuth callback URLs** and restart the app.
  A custom list replaces the defaults, so include every callback you use.
  ChatGPT connectors with an app-specific URL and Copilot Studio connectors
  need their own entries. [Callback configuration](DOCS.md#oauth-callbacks-in-none-mode)

### Maintenance

- The proxy uses the app's Unix socket for Supervisor API calls when Supervisor
  provides one (2026.11.1 or later). These calls no longer send the Supervisor
  token. Installations without the socket continue to use TCP.
- The app uses the supported `homeassistant_config` mount at the existing
  `/config` path and builds its image on Python 3.14.

## 3.0.5

_Released 2026-11-09_

### Features

- Serve `/catalog/full` and `/catalog/search` on the webhook URL, alone or
  after `/readonly` (`/readonly/catalog/search`), to give a client a fixed tool
  catalog: the full tool list, or ha-mcp's search tools. Uses the same webhook
  secret and OAuth sign-in. Requires an MCP server that serves those endpoints.

### Bug Fixes

- `ha_auth` sign-in works when Home Assistant serves HTTPS itself: token and
  revocation requests go to Core's own listener (its configured listen address,
  or `127.0.0.1`) without verifying a certificate issued for Home Assistant's
  hostname, instead of answering 503.

### Documentation

- Update the Claude.ai connector steps for its current form: **Settings** →
  **Customize** (or **Plugins**) → **Add** → **Add custom connector**, then
  **Continue** and keep the sign-in settings Claude detects. Add the Team or
  Enterprise path through **Organization settings** → **Connectors**, and warn
  that with OAuth off or in `legacy` mode every member who connects it gets the
  server's Home Assistant access without signing in.
- Add **Per-URL tool catalog** to the app documentation.

### Maintenance

- Take the Python base image through a `PYTHON_BASE` build argument (default
  unchanged), so CI can build from Docker Hub when ECR Public rate-limits the
  pull.
- Match Home Assistant Core 2026.11's type annotations for the repairs flow,
  the webhook handler and the protected-resource view. No behavior change.

## 3.0.4

_Released 2026-10-10_

### Features

- Add `/api/webhook/<id>/readonly` connections using the existing
  authentication, with matching OAuth protected-resource metadata. Requires an
  MCP server with read-only endpoint support.
- Relay Nabu Casa cloudhooks (Settings → Home Assistant Cloud → Webhooks): read
  the body the relay provides and return SSE replies buffered, since the relay
  cannot stream. A reply that does not finish within 60 s is answered with 504,
  and an unauthenticated request to an OAuth-gated cloudhook is refused with 400,
  because the relay drops the `WWW-Authenticate` challenge so OAuth sign-in cannot
  start there.

### Documentation

- Add **Read-only agent connections** to the app documentation: append
  `/readonly` to the webhook URL to hide write tools and block write calls for
  that connection.

### Maintenance

- Pull the Python base image from the ECR Public mirror of the Docker Hub
  official image (same pinned digest), so building the app no longer depends on
  Docker Hub's anonymous pull rate limit.
- Move the OAuth discovery views' provider contract into its own module
  (`oauth_metadata.py`), without changing behavior.

## 3.0.3

_Released 2026-09-13_

### Security

- Remove the fixed-path OAuth protected-resource document, which exposed the
  webhook URL to unauthenticated callers while `ha_auth` or `legacy` mode was
  enabled. Discovery now serves this document only at the path containing the
  webhook ID, and the webhook's `401` response points clients there.
- After webhook ID rotation, the old ID's discovery URL returns `404` as soon
  as the app starts with the new ID, instead of revealing the new URL until
  Home Assistant restarts. A Repair prompts for the Home Assistant restart
  needed to register the new discovery URL, including when OAuth is off.
- **Upgrade guidance:** if this installation ran `ha_auth` or `legacy` mode
  reachable from the internet before this release, treat its webhook ID as
  public and rotate it once. Follow **Rotating the webhook URL** in the app
  documentation, complete the Home Assistant restart Repair, and update your
  MCP clients with the new URL.

### Bug Fixes

- Percent-encode `ha_auth` authorization query parameters so native clients'
  loopback callbacks work behind reverse proxies using Nginx Proxy Manager's
  **Block Common Exploits** filter.

### Documentation

- Update Claude.ai setup instructions and startup hints for its connector
  wizard: keep hosted client metadata for `ha_auth`, or choose **Use your own
  OAuth client** and supply the app's credentials for `legacy` mode.

### Maintenance

- Remove an unused OAuth helper and reuse the existing PKCE challenge-length
  constant in validation and error messages, without changing their behavior.


## 3.0.2

_Released 2026-08-24_

### Bug Fixes

- In `ha_auth` mode, loopback-callback and multi-origin registered clients no
  longer have to sign in again whenever Home Assistant's 30-minute access token
  expires. Refresh tokens now retain the exact client identity used during
  authorization; sessions created before this update may need one final
  reauthorization.

- Revoking one of these refresh tokens now revokes the underlying Home
  Assistant grant instead of returning success while leaving it active. OAuth
  discovery advertises a scoped revocation endpoint for `ha_auth`, and
  temporary forwarding failures return `503` with retry guidance.



## 3.0.1

_Released 2026-08-18_

### Documentation

- Home Assistant 2026.2 renamed add-ons to apps, so the setup, OAuth and
  troubleshooting instructions now call the product an app (add-on) on first
  mention and an app after it. Navigation paths carry Home Assistant's current
  labels — `Settings > Apps > Install app` — with the pre-2026.2 path in a
  compatibility note, since on those versions the panel really is *Add-ons*.
  Slugs, `/addons` Supervisor routes, directory names and the add-on store
  identity are unchanged.

### Fixed

- Disabling OAuth protection documented an app restart, which is not enough:
  the OAuth HTTP views are registered with Home Assistant and only drop on a
  full Home Assistant restart, so following the old instruction could leave
  the previous OAuth behaviour in force. The instruction now says so.

## 3.0.0

_Released 2026-08-16_

### Changed

- A stopped add-on no longer serves OAuth metadata. The bundled integration's
  `hass.data` survives an add-on stop (and the persisted proxy config
  re-populates it at Home Assistant boot), so the OAuth views used to keep
  advertising a live authorization server indefinitely after the add-on was
  stopped. `start.py` now touches a heartbeat file every keep-alive iteration
  and removes it on shutdown, and every OAuth view serves only while that file
  is fresh; a crash that skips cleanup lets it go stale instead. Clients
  probing a stopped install now get `404`s, which is what a never-installed
  proxy already returned — the reason for the major version.

### Features

- Unified, mode-dispatched OAuth endpoints under `/api/mcp_proxy/oauth`
  (`authorize`, `token`, and `register`). Each request dispatches on the
  currently live mode — legacy, `ha_auth`, or none-mode auto-approve — so
  switching modes no longer strands a client on endpoints it cached under the
  previous one. The host-root `/authorize` and `/token` routes stay bound as
  legacy compatibility aliases for clients that build those URLs from the
  resource host instead of reading the metadata document.

- `ha_auth` mode validates Client ID Metadata Documents in the add-on and hands
  Home Assistant core a client identity its same-origin rule accepts, so
  cross-origin connectors sign in without waiting on the core-side CIMD fix.
  Fetches are HTTPS-only, redirect-free, size- and time-bounded, and pinned to
  pre-validated globally routable addresses, on a connector pool of their own so
  they never compete with relayed MCP traffic.

- A stateless RFC 7591 registration endpoint for `ha_auth` and none modes. The
  minted `client_id` is an HMAC-signed blob embedding the registered redirect
  URIs, so verification needs no registration database and survives restarts.
  Registrations covering several web origins are accepted, translating from the
  redirect the client actually presents.

- Turning on **Log inbound requests** additionally surfaces Home Assistant's own
  webhook log lines. A request that arrives for an unregistered webhook id gets
  an empty `200` from Home Assistant and never reaches this add-on, and the
  reason was previously invisible — leaving "no inbound lines" ambiguous between
  "the request never arrived" and "it arrived for an id nothing is registered
  under" (#2220).

### Bug Fixes

- The redirect-less refresh grant now reproduces the exact identity the
  authorize leg presented, or answers `invalid_grant` locally rather than
  guessing. Home Assistant core compares the refresh `client_id` byte-exactly
  while its authorize leg lowercases the host, so a mismatch produced a failed
  exchange that counted against core's login-attempt accounting; a clean
  re-authorization is the honest outcome when the original identity cannot be
  reconstructed.

- Anonymous OAuth endpoints answer OAuth errors instead of `500`s for malformed
  input: unknown `Content-Type` charsets (which raise `LookupError`, not
  `ValueError`), malformed `client_id` URLs, authorities that Home Assistant's
  URL builder rejects, non-string multipart form values, deeply nested or
  oversized registration bodies, and fragmented request bodies.

- Basic-auth client credentials are accepted both form-decoded (RFC 6749
  §2.3.1) and raw, so a configured credential containing a literal `+` or `%XX`
  authenticates whether or not the client encodes it.

### Documentation

- Warn Tailscale Funnel users that Claude.ai connectors require the standard
  HTTPS port 443 (#2080).


## 2.1.0

_Released 2026-07-26_

### Features

- Authorization responses from the add-on's own OAuth servers (the legacy
  `/authorize` view and the none-mode auto-approve `/authorize` view) now carry
  the RFC 9207 `iss` parameter naming the issuer that produced them, on both the
  success redirect and the error redirects. The value is the same issuer the
  add-on's RFC 8414 metadata document advertises — and the metadata documents
  now declare `authorization_response_iss_parameter_supported` accordingly.
  Clients that do not implement RFC 9207 ignore the extra query parameter, so
  existing connectors are unaffected.

### Bug Fixes

- Drop the 5-minute wall-clock `total` timeout from the relay's HTTP client so a
  long-lived MCP response stream (the upcoming spec's `subscriptions/listen`) is
  no longer cut every 300 s, forcing the client to re-subscribe. The `sock_read`
  idle timeout still bounds a dead stream, and a new finite `connect` bound
  keeps connection-pool acquisition from hanging new requests when long-lived
  streams occupy the pool.


## 2.0.5

_Released 2026-07-20_

### Bug Fixes

- When OAuth is off, serve the add-on's own corrected OAuth discovery documents
  plus an invisible auto-approve authorization server, so an MCP connector
  (claude.ai) that intermittently front-loads OAuth discovery resolves against
  the add-on instead of falling through to Home Assistant core's origin-root
  `/.well-known/oauth-authorization-server` — which omits
  `token_endpoint_auth_methods_supported: ["none"]` and has no
  `registration_endpoint`, so the connector reports "Automatic client
  registration isn't supported" and cannot connect (issue #1969). The webhook
  itself stays unauthenticated (URL-only clients are unaffected) and the OAuth
  flow completes with no Home Assistant login. Switching between OAuth-off and
  `ha_auth` needs no Home Assistant restart.
- Follow-up to the above (issue #1978): the none-mode auto-approve OAuth error
  responses now carry `Cache-Control: no-store` / `Pragma: no-cache`, matching
  the token responses and the custom-component twin.


## 2.0.4

_Released 2026-07-18_

### Refactoring

- Reduce cyclomatic complexity in `start.py` and `mcp_proxy/__init__.py`
  below the C901 threshold by extracting private helpers (issue #925),
  synced from the dev flavor's 2.0.3.dev2. No behavior change.


## 2.0.3

_Released 2026-07-18_

### Bug Fixes

- Write the proxy-config handoff file with restricted (0600) permissions like
  the OAuth creds file, falling back to a plain write with a logged warning
  when the filesystem cannot honor the mode.


## 2.0.2

_Released 2026-07-13_

### Changed

- External URL help text now spells out that the URL must point directly at
  Home Assistant (its base address should reach your HA login page) and must
  not contain a port such as `:8123` — remote MCP clients can't reach a URL
  that carries a port. Clarifies the most common remote-connection failure
  (issue #1864).
- DOCS now note that users of the HA-MCP custom component (in-process server)
  don't need this add-on — the component ships its own webhook for remote
  access.


## 2.0.1

_Released 2026-07-04_

### Added

- ha_auth debug observability: with debug logging enabled, a 401 on the webhook
  now logs WHY the bearer was rejected — no usable bearer, token rejected by
  Home Assistant's validator, or the validator raised — so provider-specific
  login issues (issue #1714's OIDC leg) are diagnosable from the add-on log
  alone. The token itself is never logged.


## 2.0.0

_Released 2026-07-03_

> **POTENTIAL BREAKING CHANGE (OAuth users).** This release changes the default
> OAuth mode for *new* enables. Upgrades are engineered to be safe — existing
> OAuth setups are auto-detected and kept on the old (legacy) mode — but if you
> use OAuth, read the notes below. `enable_oauth` stays OFF by default; nothing
> changes for anyone not using OAuth.

### Added

- New default OAuth mode `ha_auth` that delegates authorization to Home
  Assistant's built-in OAuth: you sign in with your Home Assistant account and
  the connector's OAuth fields stay blank (the add-on advertises Client ID
  Metadata Documents, so no client id/secret is needed). It works with any
  hostname regardless of Home Assistant's external URL, and needs no Home
  Assistant restart to enable or disable. Validated live against claude.ai; also
  enables ChatGPT (#1725). Follow-up to #1714.
- Serve the OAuth metadata at the RFC 8414 / RFC 9728 / OIDC well-known
  locations (issue #1714): the authorization-server document at
  `/.well-known/oauth-authorization-server/api/mcp_proxy/oauth` (plus the
  `openid-configuration` variants), and the protected-resource document at the
  path-scoped `/.well-known/oauth-protected-resource/api/webhook/<id>`. The
  path-scoped document is claude.ai's first fallback probe when the 401's
  `WWW-Authenticate` pointer is missing, and a valid authorization-server
  document at the well-known path overrides a previously mis-cached per-URL
  client config — healing a broken connector with no client-side action.
- Click-to-restart Repair (HACS-style) now appears the moment a restart is
  needed, not only at the next HA boot: the integration registers a
  `refresh_repairs` service the add-on calls when the integration files were
  updated on disk or OAuth was enabled against stale loaded code. The stale
  "integration updated" notification is auto-dismissed once the new code
  actually loads.

### Changed

- OAuth's default for a first-time enable is now `ha_auth`. What this means for
  OAuth users:
  - OAuth setups from before this update keep working unchanged — legacy mode is
    auto-detected (from a configured or stored Client ID/Secret) and kept.
  - New / first-time OAuth enables default to the new `ha_auth` mode.
  - Anyone switching modes must delete and re-add their MCP connector: set
    `oauth_mode: ha_auth` (blank credentials) to move to the new mode, or
    `oauth_mode: legacy` to pin the previous client-id/secret flow.
  The legacy flow is unchanged and still available (deprecated).
- The add-on now refuses to start when its options file is present but
  unreadable or corrupt, instead of silently starting with OAuth defaulted off.
  A restart normally recovers on its own (the Supervisor rewrites the file from
  the saved configuration on every start).

### Fixed

- Repair cards now render with proper text: custom integrations load runtime
  translations from `translations/en.json`, which was missing.
- A bearer token containing non-ASCII characters now receives the standard 401
  discovery challenge in legacy OAuth mode, instead of an unhandled error that
  surfaced as an empty 200 response.

### Documentation

- Add a "Cloudflare users" troubleshooting section to DOCS.md: disable
  "Block AI training bots" and don't geo-block your AI provider's US IP
  ranges (Claude.ai connects from Anthropic's network, `160.79.104.0/21`).


## 1.2.3

_Released 2026-07-01_

### Added

- Refuse to start when the other Webhook Proxy flavor is already running (stable refuses
  if the dev add-on `ha_mcp_webhook_proxy_dev` is running, and vice versa). Both flavors
  register the same root OAuth `/authorize` and `/token` routes, so only one may run at a
  time; the add-on now logs a clear error and raises a notification instead of colliding.
- Fail the OAuth integration setup loudly (a clear `ConfigEntryError`) if the other flavor
  already owns the root `/authorize` and `/token` views in this Home Assistant instance,
  instead of silently shadowing them — Home Assistant keeps those views bound until it
  restarts, even after the other add-on is stopped.
- Prompt for a Home Assistant restart when OAuth is enabled. Enabling OAuth needs a full
  HA restart to bind the root `/authorize`/`/token` views (restarting the add-on is not
  enough), so the integration now raises a Repair with a click-to-restart button and the
  option text says so. Disabling OAuth needs no restart.

### Fixed

- Correct the inbound-request debug-logging startup message: it claimed requests are
  logged to Home Assistant's log "NOT this addon log", but they are now mirrored into the
  add-on log too.
- Harden OAuth setup: create the signing-key and credential files with `0600` in the
  `open()` syscall (closing a brief chmod-after-write race), unregister the webhook if
  OAuth setup fails so no dangling registration is left behind, and defensively reject a
  non-object JWT payload instead of raising `AttributeError`.


## 1.2.2

_Released 2026-06-29_

### Fixed

- Remove the `/` from the add-on name ("Nabu Casa / Webhook Proxy for HA MCP" ->
  "Nabu Casa - Webhook Proxy for HA MCP"). Home Assistant Supervisor builds the
  pre-update backup filename from the add-on name and validates it against
  `^[^/]+\.tar$`, so the slash made "Update" with "Create backup before update"
  enabled fail with `does not match regular expression` (issue #1707).

### Documentation

- Correct the "Log inbound requests" option description. It still said requests
  are logged to the Home Assistant log "NOT this addon log", which contradicts
  the v1.2.1 mirroring — the lines now appear in this addon's own log as well
  (issue #1708).


## 1.2.1

_Released 2026-06-28_

### Added

- Mirror inbound-request debug lines into the addon's own log. When "Log
  inbound requests" is on, the lines that were previously only visible in the
  Home Assistant log (Settings → System → Logs) now also appear on the addon's
  Log tab, so you can confirm a client is reaching the server without leaving
  the addon page.

### Fixed

- Log a shutdown reason and run cleanup on a Supervisor stop. The addon now
  handles `SIGTERM`/`SIGINT`, so stopping it unregisters the webhook (as the
  docs describe) and records why it exited, instead of being killed mid-loop
  with no log line and the webhook left registered.

- Append a "fully restart Home Assistant" hint to the OAuth stale-registration
  errors (`invalid_client` and the browser "Invalid client id" page). The OAuth
  HTTP views only refresh on a full HA restart, so a regenerate / OAuth toggle /
  reinstall can otherwise leave a stale error with no obvious fix. (Client-side
  protocol errors and the upstream 502/500 paths don't get the hint — a restart
  isn't the fix there.)

### Documentation

- Warn that the Claude.ai connector must be deleted and re-created when OAuth
  is toggled on/off or the webhook URL changes — Claude.ai caches the
  authentication mode and URL per connector, so reusing the old one fails (for
  example `invalid client id` on the consent page).


## 1.2.0

_Released 2026-06-15_

### Added

- Add a "Log inbound requests" debug toggle. When enabled, every request that
  reaches the webhook proxy is logged to the Home Assistant log (method, masked
  path, source address, whether an `Authorization` header was present, and the
  upstream response status) — making it easy to confirm whether an MCP client
  such as Claude.ai is actually reaching the server.

### Documentation

- Document the Claude.ai web custom-connector flow end to end (add the
  connector, click **Connect**, then **Allow** on the authorization page) and
  add a quick public-reachability check for diagnosing "Couldn't reach MCP
  server".

## 1.1.0

_Released 2026-05-09_

### Added

- Optional OAuth 2.1 authentication mode for the webhook proxy (beta)
  ([#1184](https://github.com/homeassistant-ai/ha-mcp/pull/1184))

## 1.0.2

_Released 2026-05-03_

### Fixed

- Surface webhook registration failures instead of silently loading
  ([#1101](https://github.com/homeassistant-ai/ha-mcp/pull/1101))

## 1.0.1

_Released 2026-03-07_

### Fixed

- Correct webhook proxy Dockerfile COPY paths for Supervisor builds
  ([#725](https://github.com/homeassistant-ai/ha-mcp/pull/725))

## 1.0.0

_Released 2026-03-06_

### Added

- Nabu Casa and other generic remote access via the webhook proxy
  ([#554](https://github.com/homeassistant-ai/ha-mcp/pull/554))
