# Settings UI translations

The settings page discovers every `*.json` catalog in this directory. No Python
or JavaScript registration is required, and no packaging file needs editing:
the wheel and sdist ship every file under `src/ha_mcp`.

**This directory is the canonical translation store.** Besides the settings
UI's own strings, each catalog carries the add-on option strings under
`addon.<key>.*` (a nested group's under `addon.<group>.*` and
`addon.<group>.<option>.*`, projected as the group's `fields`). An option the
settings UI also shows has no `addon.<key>.*`
entry: it uses the UI's own `features.<key>.*`, `advanced.<key>.*` or
`backup.fields.<key>.*` text, and `addon_stable.<key>.*` holds flavor-specific
wording. Both add-on
flavors' `translations/*.yaml` and the `FEATURE_META` block in
`settings_js/05_feature_flags.js` are generated from these catalogs by
`scripts/generate_locales.py` — never edit those by hand. Wherever one
English string reaches the reader from more than one surface, the translation
is stored once here and projected, so cross-surface wording cannot drift.

## Adding a language

You write two files. Everything else is generated, or filled in after the merge;
no Python, JavaScript, test or baseline change is needed.

1. Take the language code from Home Assistant's own list
   (`homeassistant/generated/languages.py`), spelled exactly as there.
2. Translate `en.json` into the two authored catalogs:
   - `src/ha_mcp/settings_ui/locales/<code>.json` (this directory)
   - `custom_components/ha_mcp_tools/translations/<code>.json`

   The settings catalog's `tool_groups` and `tools` have no English in
   `en.json`. Leave both out; the sync fills them from the tool definitions.
3. Run `python scripts/generate_locales.py`. It writes
   `homeassistant-addon/translations/<code>.yaml` and
   `homeassistant-addon-dev/translations/<code>.yaml`.
4. Run the checks:

   ```bash
   uv run pytest tests/src/unit/ci/test_locale_parity.py \
     tests/src/unit/ci/test_translate_locales_shipped_samples.py \
     tests/src/unit/test_settings_ui_i18n.py \
     tests/src/unit/test_settings_ui_i18n_references.py
   ```

Leave out what you cannot translate well instead of pasting the English: the
daily `locale-sync.yml` workflow machine-fills missing strings and does not
replace yours while their English stays the same. The component catalog may start
as `{}`. The smallest settings catalog CI accepts has:

- `meta`
- every `policies.operators.*` message, the word for every decided outcome, and
  `policies.pending.already_decided`, the sentence that word appears in
- two strings whose English addresses the reader with “you” or “your”; a
  component catalog with text needs two of its own. The sync takes them as
  examples of how this catalog addresses the reader.

### Writing the text

- **Names on our own pages are references.** `[%key:actions.restart_addon%]`
  stands for the text of that message. The page fills it in, so the name in the
  sentence always equals the button. Copy the token unchanged, and word the
  sentence so that the label fits uninflected (“on the tab “…””). When you write
  English, use a token wherever you would quote a label. The component catalog
  uses `{placeholders}` for this, because hassfest allows no reference inside a
  sentence.
- **Names on Home Assistant's pages** (Settings → People, Add entry, Local
  access only) use the words Home Assistant shows in that language, not your own
  translation. The `hass_frontend` package has them under `static/translations/`,
  in the files that start with the language code. Where Home Assistant shows
  English, write English. A name you cannot find there stays English too.
- **Do not translate** what a reader types, copies or finds on disk: tool names,
  option keys, file paths, URLs, `<code>` contents, product names, and the entry
  titles `HA-MCP Server` and `HA-MCP File & YAML Tools`.
- **Keep the strength of a statement.** “Never”, “only”, “must”, “by default”
  and every warning are security information. Keep numbers, in Western digits,
  and the percent sign after the number (`90%` or `90 %`); only Turkish may put
  it first.
- **Right to left:** set `meta.dir` to `rtl`; the page mirrors itself. An arrow
  in a menu path points in reading direction (`←`). Between two `{placeholders}`
  it stays `→`, because entity IDs always read left to right. Put a path that
  is not in `<code>` between U+2066 and U+2069, or its first slash jumps to the
  other end. Other bare tokens that mix letters or digits with punctuation can
  reorder too: `https://` shows as `//:https`, `[::1]` as `[1::]`, `:8123` as
  `8123:`. The sync isolates such tokens, a phrase of left-to-right words as
  one, in what it writes, and CI names any left bare in a settings or
  component catalog. Numbers and ranges such as
  `5-600` are left to the language's own reading order.

### Languages Home Assistant does not offer

The settings page has its own language menu and accepts any code. The component
and the apps follow Home Assistant's language, so such a language has a catalog
for the settings page only, as `az` and `tlh` do. CI rejects a component or app
catalog for it.

Klingon (`tlh`) is also the one best-effort locale: the sync never queues it,
its missing strings show English, and an invalid or stale catalog warns instead
of failing.

## Catalog sections

- `meta.native_name`: language name shown in the selector. It must be
  non-empty, must not repeat English's own name, and must differ from every
  other catalog's — a copied catalog that keeps the name it was copied from
  fails `test_native_names_name_their_own_language`, because the picker would
  then offer one label twice.
- `meta.dir`: `ltr` or `rtl`. Omitting it means `ltr`; any other value is
  rejected when the catalog loads.
- `messages`: interface labels, help text, notices, and runtime messages. Keys
  may be omitted — English is the per-key fallback at runtime — but see the
  share limit below before leaving a catalog half-finished. A key that is
  present but blank is rejected when the catalog loads, because the runtime
  resolves by key presence, so an empty value would win over English and render as nothing.
- `tool_groups`: one entry per renderable MCP tool tag, keyed by the English
  tag. Blank is rejected here too.
- `tools`: `title` and `description` per tool, keyed by the stable MCP tool
  name. Either field on its own may be left out, but a missing one counts
  as untranslated against the
  share limit below. Blank is rejected here too, for the same reason.

Keep the keys and `{placeholders}` unchanged in every section. References work in
`messages` only. Omitting is
the only way to say "not translated yet": the sync fills missing keys and
retranslates a present value only when its English changes. A new catalog
may omit `tool_groups` or `tools`, or leave out entries it has not translated;
the exact key sets are checked after the sync, not in PR CI.

`messages` values carry two further rules, both enforced when the catalog
loads rather than by a named test — breaking one raises a `ValueError` at
import, so the failure names the file but arrives as a broken test module:

- The only inline markup the page can restore is `<code>`, `<strong>`, `</a>`
  and `<a href="#" data-panel-link="...">`, spelled exactly that way. Any other
  tag — `<b>`, `<CODE>`, `<code >` — is rejected.
- A `data-panel-link` target must be a tab the settings page declares, and a
  translated message must link to the same tabs as its English source, with
  the same multiplicity. The order may differ, so a translation is free to
  reorder two links to suit its grammar.

## What CI checks

In PR CI (ungated — `tests/src/unit/ci/test_locale_parity.py` unless another file
is named):

- Every surface carries the same language codes, as far as Home Assistant
  offers them.
- Every decided `Decision` outcome (all but `pending`) and every
  `PredicateOp` operator has a word in every catalog, non-blank — and in every
  catalog but `en.json` not still spelled the way the backend does
  (`test_every_decided_outcome_has_a_catalog_word`,
  `test_every_predicate_operator_has_a_catalog_word` in
  `tests/src/unit/test_settings_ui_i18n.py`). These words render inside
  otherwise translated sentences, and the page payload merges English
  underneath, so a missing key shows English's own word rather than reading as
  a gap — and the bare enum literal where English lacks the key too. That is
  why they are owed at once rather than left to the sync.
- `policies.pending.already_decided`, the sentence one of those `Decision`
  words is interpolated into. `TestAlreadyDecidedCopy` in
  `tests/src/unit/test_settings_ui_js_behavior.py` drives the real 409 handler
  under every non-English catalog and compares the whole rendered alert, so
  carrying the word without its host sentence fails on the missing key. Whole
  sentence rather than containment is deliberate: a host that falls back to
  English still reads as an English clause around a translated word.
  **These JS behaviour tests skip unless `tests/js/` has its npm dependencies
  installed** (`npm install` there) — locally they are silent, in CI they are
  not.
- Each authored catalog with translated text must supply at least two
  examples whose English addresses the reader. The
  [shipped-catalog tests](../../../../tests/src/unit/ci/test_translate_locales_shipped_samples.py)
  check that the sync finds examples and still has one when it queues any
  single example for retranslation.
- The generated files (both add-on YAMLs, `FEATURE_META`) are byte-exact
  generator output (`test_derived_catalogs_match_the_canonical_store`); run
  `python scripts/generate_locales.py` after touching any `addon.*`,
  `addon_stable.*`, `features.*`, `advanced.*` or `backup.fields.*` key.
- A translation carries the same `{placeholders}` and `[%key:…%]` references as
  its English, every reference names an existing message, and no message,
  English included, keeps a damaged `[%` token. All three are checked when the
  settings catalogs load.
- English references a label in quotes or tags, and a tab name in front of the
  word “tab”, instead of copying it
  (`test_english_references_a_label_instead_of_copying_it`). It does not find a
  label written without quotes.
- Component-catalog `{placeholder}` parity, for keys whose English still
  matches the baseline — a hand edit that drops a placeholder fails the PR
  that makes it; a translation awaiting a machine rewrite is excluded.

In the post-merge `locale-sync.yml` workflow only (the same files, gated behind
`LOCALE_COMPLETENESS_CHECKS=1` — a PR that changes English merges without
these, and the daily sync owes them afterwards):

- Settings UI `messages` may not carry a key absent from `en.json`: nothing
  can render it.
- `tool_groups` and `tools` name exactly the renderable groups and tools.
  The check parses the registered tool set from source rather than trusting
  generated `tools.json`, so a broken generator cannot validate its own stale
  output.
- At most 5% of this catalog's `messages`, and 5% of its `tools` texts, may be
  byte-identical to English or missing outright. The 5% ceiling also applies
  independently to each generated app projection computed from the canonical
  store. Component catalogs allow 15%, because they carry product names as
  keys of their own. A single tool
  whose `title` *and* `description` are both still English fails by name
  however small the share.
- The English each translation was written against is hashed in
  `tests/src/unit/locale_source_baseline.json`, so a later edit to an English
  string reads as stale rather than silently keeping the old meaning —
  `scripts/translate_locales.py` retranslates exactly those keys and repins
  the baseline. Adding a language does not change any English source, so no
  baseline regeneration is needed for it.
`test_locale_sync_gate_shape.py` pins this gated workflow wiring. A successful
`locale-sync.yml` run pushes the regenerated catalogs straight to `master`
with the release App credential and can include everything merged since the
previous run.

## English changes and retranslation

An English change is a one-place edit, with one exception: a settings message
that gains, loses or renames a `{placeholder}` or a reference no longer loads
next to its old translations. Make the same change in the other catalogs, or
delete the key there, and the sync translates it again.

- Settings messages: `en.json` `messages`.
- Tool title or summary: the tool definition; English `tools` is intentionally
  empty in `en.json`.
- Component config flow: `strings.json` plus component `en.json`.

After a canonical app-option or feature string changes, run
`python scripts/generate_locales.py` so the generated projections match. A
pull request does not owe machine translations. The daily post-merge
`locale-sync.yml` compares English-source hashes in
`tests/src/unit/locale_source_baseline.json`, translates changed or missing
keys through the configured Gemini-compatible endpoint, validates placeholders
and markup, regenerates projections, and repins the baseline.

To supply a human translation in the same pull request, edit the authored
catalogs and run `python scripts/update_locale_baseline.py`. The baseline is
what tells the next sync that the translation covers the current English;
without that repin, the sync will correctly treat the value as stale and
replace it. Running `scripts/translate_locales.py` locally also repins after
its machine-generated pass.

A locale pull request that remained open while its English source changed needs
special review. Compare its affected values with that surface's current English
before merging. An old translated value can still have the right key and a
translated-looking value, so ordinary parity and untranslated-share checks
cannot detect the stale meaning. Repinning is not a repair because it blesses
the stale value; delete or update the value so the planner queues the correct
work. Issue #1993 is the precedent: an English policy changed from ALL-match
to ANY-match while one locale still asserted the opposite. Numbers and
code-like identifiers are the cheap signal because rewording often moves one;
`test_translations_keep_english_numbers_and_identifiers` checks them across
all three authored surfaces, but cannot replace semantic review.

Tool docstring summaries are English translation sources. Editing a summary
queues its translated title/description in every locale. `Field(description=)`
text is not in this baseline. For a feature-gated tool, the user-facing
`FEATURE_GATED_TOOLS` stub is the translation source; changing only the
parsed docstring holds that key stale until a human confirms the stub remains
accurate and runs `python scripts/update_locale_baseline.py`.

## Sync failures and recovery

The translation workflow uses conservative pacing and retries transient 429,
5xx, and timeout failures with backoff, and treats a 200 whose body is not a
parseable JSON object (a cut-off or malformed answer) the same way; only a
prompt-level block is reported without a retry. A repeatedly failing request
records its strings as failed and continues; two dead batches stop the run
before it burns the remaining quota.

A partial run commits completed translations plus
`tests/src/unit/locale_sync_progress.json`. Rerun the workflow or wait for the
next daily run; it resumes from that file. Only a fully successful run repins
the baseline and removes progress, so incomplete translation work remains
visible as a red sync.

When the engine is unavailable, a human may translate the dry-run list, run
`python scripts/generate_locales.py` and
`python scripts/update_locale_baseline.py`, and open a normal pull request.
Human edits win because the machine touches only missing or stale strings. The
provider boundary is `_call_gemini`, configured by `GEMINI_API_URL`,
`GEMINI_MODEL`, and `GEMINI_API_KEY`.

The Webhook Proxy app and its bundled integration remain English-only by
decision. Their tests intentionally reject an accidental partial catalog.
Any other new catalog directory fails until it is translated across every
required surface or explicitly added to the English-only decision.
