# Webhook Proxy App (add-on) (stable + dev)

## What it is
A thin app that does NOT run an MCP server. It discovers a running ha-mcp server
app (stable `ha_mcp`, then dev `ha_mcp_dev`), installs a custom component into HA
Core, registers a webhook (`/api/webhook/<id>`) plus optional OAuth 2.1 views, and
proxies remote MCP traffic to the server app's local port. Built locally by
Supervisor from the Dockerfile (no prebuilt image) — a "release" is a `version` bump in
`config.yaml` on the branch the app store points at.

## Two flavors
- Stable: dir `homeassistant-addon-webhook-proxy/`, slug `ha_mcp_webhook_proxy`,
  component domain `mcp_proxy`, `boot: auto`.
- Dev: dir `homeassistant-addon-webhook-proxy-dev/`, slug `ha_mcp_webhook_proxy_dev`,
  component domain `mcp_proxy_dev`, `boot: manual`, `stage: experimental`.

They are a **hand-maintained duplicate** — no codegen. The dev tree is the stable tree
with every `mcp_proxy` token rewritten to `mcp_proxy_dev` (this also renames the
`/config/.mcp_proxy_*` state files, `/opt/mcp_proxy`, the `/api/mcp_proxy/oauth` base,
the HA config-entry domain, and `/config/custom_components/mcp_proxy`). `/data/*` files
(webhook id, OAuth creds) are already isolated per app. CI test
`tests/src/unit/webhook_proxy/test_webhook_proxy_dev_isolation.py` fails if any bare `mcp_proxy` token
leaks into the dev tree. `homeassistant-addon-webhook-proxy-dev/mcp_proxy_dev/oauth_redirect_allowlist.py`
is a byte-identical copy of `custom_components/ha_mcp_tools/oauth_redirect_allowlist.py`,
kept equal by `tests/src/unit/oauth/test_oauth_redirect_allowlist.py`: edit the source and
copy it over. The promote workflow brings the stable copy level. `oauth_core_handler.py`
beside it is a copy of the component's file on the same terms, kept equal by
`tests/src/unit/oauth/test_oauth_autoapprove_ha_auth_token.py`.
`homeassistant-addon-webhook-proxy-dev/supervisor_transport.py` is likewise a
byte-identical copy of `homeassistant-addon/supervisor_transport.py`, kept equal by
`tests/addon/test_addon_startup.py`: edit the main app's file and copy it over.

## Dev-first, promote-only
**A PR never edits the stable tree directly in regular operation.** The
`webhook-proxy-stable-guard` workflow blocks any PR touching
`homeassistant-addon-webhook-proxy/` unless it comes from a `promote-webhook-proxy/*`
branch or carries the `allow-stable-edit` label for an exceptional direct repair. Every change
(code *and* docs) lands on the dev flavor first — with the version bump
`webhook-proxy-dev-version-guard` enforces — gets tested on the dev channel, and
reaches stable through the promote workflow (see Promotion below).

The only exception is this file (and its `CLAUDE.md` symlink): it is the contributor
doc for both flavors (the dev tree carries only a pointer stub to it), the promote
transform never touches it, and the guard exempts it — edit it directly in a normal
PR. The exemption is pinned to exactly these two paths in their doc shape (regular
file + symlink to it); anything else at or under those names stays guarded. `DOCS.md`
is part of the transform (token rename + flavor-banner swap) and follows the dev-first
flow like code; `CHANGELOG.md` stays per-flavor and gets a manual entry on each
promote PR.

## Mutual exclusion
Both flavors install a webhook + OAuth views; the OAuth provider owns the root
`/authorize` and `/token` routes, which two live integrations cannot share. (The scoped
`/api/mcp_proxy{,_dev}/oauth/*` routes carry the domain, so those do not collide — the
bare root pair is what forces the exclusion.) So only one
flavor may run at a time. Each `start.py` checks the Supervisor `/addons` list on
startup and refuses (logs + a self-clearing HA notification, then exits) if its sibling
is `started`. `start.py:_sibling_is_running` matches the sibling by exact slug or
`_<base>` suffix (Supervisor hash-prefixes third-party slugs).

## Versioning
- Dev: the version is BASED ON THE CURRENT STABLE version — the next stable
  patch with a `.devN` suffix (stable `2.0.2` → `2.0.3.dev1`, `2.0.3.dev2`, …),
  so dev always sorts ahead of the stable it will promote into. Bump
  `homeassistant-addon-webhook-proxy-dev/config.yaml` `version` AND
  `mcp_proxy_dev/manifest.json` `version` together (they must stay equal). The
  `webhook-proxy-dev-version-guard` workflow fails any PR that touches the dev app
  without an increase. Use the `Webhook Proxy Dev — Bump Version` workflow
  (`workflow_dispatch`, never scheduled) to do the bump and open a draft PR, or run
  `python3 scripts/webhook_proxy_sync.py --direction bump --bump dev`. Dev CHANGELOG
  entries below `2.0.3.dev1` follow an older, independent numbering.
- Renovate keeps the dev flavor's Python base digest current; its update runs that
  bump with `--base-image-refresh`, which also adds the release-notes entry. Stable's
  base moves only through promotion. Supervisor builds this app on each install, so
  its Dockerfile takes no `apt-get upgrade`: one version must give the same image
  everywhere, and Debian's fixes arrive with the digest updates.
- Stable keeps its own version line and never inherits a `.devN` label; the promote
  workflow assigns the stable number.
- Each `CHANGELOG.md` heading is the bare version (`## 3.0.7.dev2`) with a
  `_Released <date>_` line below it: Home Assistant shows an app update's release
  notes from the line that is exactly the new version up to the first line that
  starts with the installed one (installed `3.0.7.dev1` stops at `## 3.0.7.dev10`
  too), and the whole file when no line is the new version (#3301).

## Promotion (dev -> stable)
When the dev flavor is ready to become stable, run the `Webhook Proxy — Promote Dev to
Stable` workflow (`workflow_dispatch`): it runs `scripts/webhook_proxy_sync.py
--direction promote`, verifies the result with the drift guards
(`tests/src/unit/ci/test_webhook_proxy_sync.py`), bumps stable's own version, and opens a
draft promote PR. The transform also carries `DOCS.md` across (component-token
rename plus the flavor-banner swap; the canonical banners live in `DOCS_BANNERS`
in the sync script, kept honest by `test_docs_banners_match_canonical`).
`AGENTS.md` and `CHANGELOG.md` are left untouched — review them by hand on that
PR (`test_stable_docs_free_of_dev_identity` backstops the banner swap so dev
framing can never ship to stable users). What the transform does (also the
manual fallback):
1. Copy the changed dev files onto the stable dir.
2. Reverse-rename `mcp_proxy_dev` -> `mcp_proxy` everywhere (the inverse of the dev
   transform): component dir `mcp_proxy_dev/` -> `mcp_proxy/`, `DOMAIN`, `/opt` path,
   `/config/.mcp_proxy_dev_*` state files, `/api/mcp_proxy_dev/oauth` base, config-entry
   domain, and the app slug `ha_mcp_webhook_proxy_dev` -> `ha_mcp_webhook_proxy`.
3. In `start.py`, the stable mutual-exclusion constants are `SIBLING_SLUG_BASE =
   "ha_mcp_webhook_proxy_dev"`, `MUTEX_NOTIFICATION_ID = "mcp_proxy_mutex"`,
   `SIBLING_LABEL = "Webhook Proxy (Dev)"` (do not copy the dev-side values).
4. Set `boot: auto`, drop `stage: experimental`, remove the `(Dev)` display-name
   suffixes.
5. Bump stable's own `config.yaml` + `manifest.json` version (its independent line).
6. Rebase the dev flavor's version line onto the new stable in the SAME promote PR
   (next stable patch + `.dev1`, per the Versioning rule above — the transform's
   `rebase_dev_version` does this; only dev `config.yaml` + `manifest.json` change).
   Right after a promote the trees are code-identical, so no separate reset PR is
   needed; `Reset Dev from Stable` remains a manual tool after an exceptional
   direct stable repair.

## Testing
The tests in `tests/addon/webhook_proxy/` run on real Home Assistant Core and are
parametrized over BOTH flavors: the autouse `variant` fixture in its `conftest.py` runs
every test once as `[stable]` and once as `[dev]`, and the `component` fixture loads the
flavor's component as a custom integration that Core sets up. CI runs `tests/addon/`, so
the dev code is exercised on every PR — that is what makes it safe to develop on the dev
flavor before promoting. When you add a variant-specific VALUE — a path, slug, domain, or
route base — add it to `Variant` in `_variants.py` rather than hard-coding it in a test.
A variant-specific CAPABILITY is the opposite: feature-detect it from the flavor's own
source, the way `ha_auth_supported`, `none_autoapprove_supported`, and
`rfc9207_iss_supported` in `_variants.py` already do. The promote transform copies code
but never edits these tests, so a capability recorded as a table boolean stays `False` for stable
after the code arrives, and the promote PR then asserts the old surface against the new
one. `tests/src/unit/webhook_proxy/test_webhook_proxy_dev_isolation.py`
separately guards the rename (no bare `mcp_proxy` token in the dev tree) and the dev
flavor's slug and domain; `tests/addon/webhook_proxy/test_start_mutex.py` tests that
neither flavor starts beside the other.
