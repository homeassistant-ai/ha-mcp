# Settings UI

The web-based settings page served at **`/mcp/settings`** (under the MCP path prefix, NOT `/settings`). Lets users enable/disable/pin MCP tools, edit server settings, manage backups, configure tool-security policies, and pick accessibility/theme options. Works across all install methods: app (add-on), Docker, standalone.

## Design goal: mimic the Home Assistant frontend

The page should look like it belongs **inside Home Assistant**, NOT like the ha-mcp docs site. Match HA's design language: the `#03a9f4` primary, the dark blue-grey app toolbar, Roboto, Material cards, and — critically — HA's own component shapes. Switches replicate `ha-switch` (a 48×24 track with an 18px thumb; tokens `--switch-*` in `settings.css`); radios/checkboxes are restyled with `appearance: none` to Material circles/boxes rather than browser defaults. When unsure of a component's exact geometry/tokens, read the real source in `home-assistant/frontend` (e.g. `src/components/ha-switch.ts`) — the upstream HA frontend is the source of truth, so don't replicate from memory.

This is unrelated to the anti-FOUC parity constraint below: that couples only the theme-*preference-resolution JavaScript* to the docs site, not the visual design. Restyling components freely is fine and does not break that test.

## Running it locally (to see the UI)

Use the **`ha-mcp-web`** entrypoint (HTTP mode). Do NOT use plain `ha-mcp` — that defaults to **stdio** transport and exits immediately with "Stdin Not Available" when there's no interactive stdin. The settings routes are only registered on the HTTP server.

```bash
HOMEASSISTANT_URL=http://<your-ha>:8123 \
HOMEASSISTANT_TOKEN=$HA_TOKEN \
MCP_PORT=8086 \
uv run ha-mcp-web
```

Then open **`http://localhost:8086/mcp/settings`**.

Two URL gotchas that cost time:

- **The path is `/mcp/settings`, not `/settings`.** The settings routes live under the MCP path prefix (`MCP_SECRET_PATH`, default `/mcp`). A bare `/settings` returns 404.
- **The port is `8086` by default** (`_get_http_runtime` default; override with `MCP_PORT`).

Any reachable HA instance works for `HOMEASSISTANT_URL` / `HOMEASSISTANT_TOKEN`. For a throwaway HA with the seeded test token, run `uv run hamcp-test-env` (see [`tests/README.md`](../../../tests/README.md)). After any edit to `__init__.py`, `settings.html`, `settings_js/*.js`, or `settings.css`, **restart the process** (assets are cached at import — see Gotchas).

## Files

- `__init__.py` — loads the three assets below at import, renders the page (`render_settings_html`), assembles the handler dict (`build_settings_handlers`), and registers routes (`register_settings_routes` / `_ingress_only` / `get_http_settings_prefix`). Re-exports the leaf/handler-module public names so `from ha_mcp.settings_ui import X` works.
- **Leaf modules** (no imports from the `settings_ui` package, so handler modules and `__init__` depend on them without cycles): `_persistence.py` (tool-config / metadata-cache / backup-override file I/O + `_atomic_write_json`), `_supervisor.py` (app options merge/post + self-restart), `_theme.py` (theme-prefs load/sanitize + `theme_prefs_path()`), `_tools_meta.py` (`ToolStub` / `MANDATORY_TOOLS` / `FEATURE_GATED_TOOLS` / `_get_tool_metadata` / `apply_tool_visibility`), `locale_policy.py` (best-effort locale set, imported by `i18n.py`).
- **Handler-family modules**, each exposing a `build_*_handlers(server, ...)` factory that `build_settings_handlers` merges into the handler dict: `_handlers_theme.py`, `_handlers_fs.py` (filesystem custom paths), `_handlers_oauth_callbacks.py` (the embedded server's OAuth callback allowlist), `_handlers_tools.py`, `_handlers_backups.py` (snapshots + auto-backup config), `_handlers_server.py` (restart / settings-info / feature flags; also owns the `_PROCESS_*` identity globals and `write_settings_overrides`, the override-file writer that `_handlers_advanced.py`, `hacs_auto_refresh.py` and `tools/tools_dev.py` use too), `_handlers_advanced.py`, `_handlers_transfer.py` (settings export/import; the component's sidebar proxy answers the same two routes itself so it can also move its config entries). **The factory sums the C901 complexity of every nested handler**, so handlers are module-level `async def _h(server, request)` functions (each with its own C901 budget) and the factory returns thin request-only wrappers that bind `server`.
- **Test boundaries:** exercise settings through `build_settings_handlers` or registered HTTP routes, with real Core and Supervisor transports where applicable. Replace only public collaborators allowed by [`tests/AGENTS.md`](../../../tests/AGENTS.md#unit-tests-run-on-real-home-assistant-core); private module/name strings are subject to the same rule as private imports and member access. Reset mounted-route state with `reset_http_settings_state()`.
- `settings.html` — the page markup. `__HA_MCP_CSS__` and `__HA_MCP_JS__` are filled once at import. `__HA_MCP_THEME_PREFS__`, `__HA_MCP_I18N__`, `__HA_MCP_LANG__`, and `__HA_MCP_DIR__` are filled per request by `render_settings_html()`.
- `settings_js/*.js` — the client script, split at top-level statement boundaries into numbered parts. `__init__.py` joins them in file-name order and injects the result into `<script>__HA_MCP_JS__</script>`. Not served as a separate asset. A new part needs a number that puts it where its code must run, because the parts share one script scope and run top to bottom.
- `settings.css` — the stylesheet, injected into `<style>__HA_MCP_CSS__</style>`.
- `i18n.py` and `locales/*.json` — auto-discovered translation catalogs. [`locales/README.md`](locales/README.md) owns the procedure for a new language, the writing rules, references between messages, generated projections, CI gates, and the best-effort `tlh` exception.
- Packaging declarations include locale files by pattern; keep those patterns intact, but a new catalog needs no separate packaging registration.

## Gotchas (read before editing)

- **Assets are read once, at import time** into module globals (`_SETTINGS_HTML_PATH` / `_SETTINGS_JS_DIR` / `_SETTINGS_CSS_PATH` via `Path(__file__).parent`). A change to `settings.html`, `settings_js/*.js`, or `settings.css` does **not** hot-reload — **restart the server** to see it. (Editing API/handler Python is the same: restart.)
- **Assets must sit beside `__init__.py`.** The loader resolves them relative to `__file__`. Every file under `src/ha_mcp` ships in the wheel unless `[tool.uv.build-backend]` in `pyproject.toml` excludes it. If you move them, update `Path(__file__).parent / ...`. `tests/src/unit/test_resources.py` builds the wheel and checks that the assets are in it.
- **Relative imports are double-dot.** This is a subpackage of `ha_mcp`, so siblings are `from ..config import ...`, `from ..tools.X import ...`, etc. A single dot resolves inside `settings_ui/` and will `ModuleNotFoundError`.
- **Python ↔ JS sentinel sync.** `__init__.py` substitutes `__HA_MCP_DEFAULT_PINNED__` and `__HA_MCP_MANDATORY__` into the joined `settings_js/` text at load. The presence of both sentinels is asserted at import — a rename in one place that isn't mirrored in the other fails fast (not silently).
- **Anti-FOUC parity with the docs site (JS logic only, NOT visual design).** The theme/accessibility resolver core in `settings_js/` (PREFS / PRESETS / apply functions / custom-color layering) must stay logically identical to `site/src/layouts/Layout.astro`. Enforced by `tests/src/unit/test_anti_fouc_parity.py`. Mirror any change in both, or that test fails. This is about *how a saved theme preference is applied before paint*, not about what the page looks like — the visual target is HA (see "Design goal").
- **Theme prefs persist server-side** (`theme_prefs.json`) because the stdio sidecar's port — the browser origin — can change (stable by default since #2131, but fresh on first spawn, a lost `ui.state`, a pin change, or a taken remembered port), and a new origin starts with empty `localStorage`. The page seeds only *missing* `localStorage` keys from the server payload; the browser's own latest choice wins.
- **Locale selection order is explicit cookie → Home Assistant `ha_lang` hint → `Accept-Language` → English.** Keep the selector cookie name synchronized with `i18n.py`, and preserve English fallback for incomplete community translations.
- **Two scrolling modes.** Where touch is the primary pointer (`pointer: coarse`: phones, tablets) only `.content` scrolls and `.page-top`, the toolbar and tabs, sits outside it. Everywhere else, touchscreen laptops included, the page itself scrolls at any width and `.page-top` is sticky. Code that reads or sets a scroll position has to handle both, and content that should scroll goes inside `.content`.
- **Setting order.** At 640 px and below every setting reads name, control, notes, explanation, and stacked ones do at any width. A wider screen, a phone in landscape included, shows the other rows with the control beside the name and explanation. Rendered rows get this from `settings.css`; in an `.a11y-section` the explanation comes after its control in the markup. In Server Settings and Backups an on/off setting is a `.switch`; Entity Visibility and Accessibility keep checkboxes and radios.
- **Callouts use the `ha-alert` style.** Notice bars (`.ha-alert`, `.readonly-notice`, `.pin-notice`, `.restart-notice`) replicate HA's `ha-alert`: full type-tint background, rounded, leading mdi icon (`--icon-info` / `--icon-warning` masks), icon in an absolute left gutter so text flows full-width. Use this for new callouts, not a left-border bar.

## Tool capability badges

Each tool row shows a capability tier badge: **read-only → writes → deletes**. The tier comes from `categorize_capability()` in `../transforms/categorized_search.py` — the same classifier that routes `ha_call_read_tool` / `ha_call_write_tool` / `ha_call_delete_tool`, so the badge and the proxy routing never disagree. It derives from the MCP `readOnlyHint` / `destructiveHint` annotations, then splits the destructive set into write-vs-delete by name (`_remove_` / `_delete_`). The settings API emits a `category` field per tool; the JS just renders it.

## Tests

- `tests/src/unit/test_settings_ui_*.py` — one file per subject, named after it (`routes`, `page`, `features`, `policy_and_conditions`, ...). The entries below are the ones with something to know before running them.
- `tests/src/unit/test_settings_ui_page.py`, `test_settings_ui_server_search_layout.py` — the served page; the viewport tests need Chromium (`uv run playwright install chromium`; skipped otherwise, but run in CI).
- `tests/src/unit/test_settings_ui_i18n.py` — catalog validation, fallback, locale priority, and safe inline serialization.
- `tests/src/unit/test_settings_ui*_js_behavior.py` — JS behavior, one file per subject (needs jsdom: `npm install` in `tests/js/`; skipped otherwise, but runs in CI).
- `tests/src/unit/test_settings_ui_handler_selection.py` — full-server vs sidecar handler dispatch.
- `tests/src/unit/test_anti_fouc_parity.py`, `test_theme_toggle_behavior.py` — read the served page's script through `render_settings_html`; keep them pointed at it.
