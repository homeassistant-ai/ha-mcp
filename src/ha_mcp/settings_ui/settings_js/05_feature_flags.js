// FEATURE_META:BEGIN GENERATED (scripts/generate_locales.py)
// English fallback + row order for the feature toggles. Do not edit:
// the strings and their order come from the features.* keys in
// locales/en.json — edit that file, then run
// scripts/generate_locales.py.
// The master/sub-flag gating these rows describe is enforced by
// config.py:_apply_feature_flag_overrides; the UI dims sub-rows
// live when the master toggle flips.
const FEATURE_META = {
  enable_tool_search: {
    label: "Enable tool search",
    help: "Replace the full tool catalog with search-based discovery. Reduces idle context by roughly 90%, to about 5K tokens. ⚠️ Do NOT enable this in clients with their own built-in tool search / deferred tools (claude.ai, Claude Desktop, Claude Code) — the two search layers conflict, and the client's built-in tool search is the better choice there; leave this off. Whether tools are deferred depends on your client and model combination: use this when your setup loads the full catalog up front — models without native deferred tools (e.g. Gemini, OpenAI-compatible local models, Claude Haiku), clients that inline all tool schemas regardless of model (e.g. GitHub Copilot CLI), or smaller context windows. Some Codex models and ChatGPT include deferred tools too — check your client/model directly to confirm its features so you don't leave this enabled unnecessarily. Tools are found via ha_search_tools and executed via categorized proxies (read/write/delete). Requires restart to take effect.",
  },
  tool_search_max_results: {
    label: "Tool search max results",
    help: "Maximum number of hidden tools returned per ha_search_tools call when tool search is enabled; a pinned tool that ranks inside that top count is added as a short name-only entry on top of it. Lower values (2-3) save context tokens but may miss relevant tools. Requires restart.",
  },
  enable_tool_security_policies: {
    label: "Enable Tool Security Policies (advanced)",
    help: "Gate high-stakes tool calls (lock/alarm control, automation writes, etc.) behind user approval. When a guarded tool is called, the agent tells the user to open the Tool Security Policies tab in the web UI and click Approve before the call proceeds. Per-tool rules with optional argument conditions are configured in the Tool Security Policies tab. Off by default.",
  },
  read_only_mode: {
    label: "Read Only Mode",
    help: "Toggles all write tools off, and removes ability for tools to make any write or destructive calls. A tool that both reads and writes, and whose reads no other tool offers, stays available with its write operations blocked. Same toggle as the web UI Tools tab. Off by default. Requires restart to take effect.",
  },
  redact_secrets: {
    label: "Redact Secrets",
    help: "Redacts secrets from tool responses before they reach the AI assistant. These are replaced with a set/empty marker (so \"is this credential configured?\" stays answerable): app (add-on) options and integration fields marked as passwords, private keys in app options, the names listed below, webhook ids and the default code of a lock or alarm panel. HA-MCP always hides the backup encryption key in Home Assistant's backup settings, whatever this is set to; a copy of it elsewhere, such as in a file, is hidden only while this is on. When Supervisor refuses an app's options, its message quotes all of them; they are replaced as a whole, options that are not secret included. No other secret is detected. These are always redacted while this setting is on; the list below only adds to them. Integration options that are no secrets can be replaced as well, with a warning in the response, when the form that marks the password fields cannot be read in advance. A password or key redacted this way, though not a webhook id or a code, is also removed from every later tool response (values shorter than 6 characters are skipped, since replacing tiny fragments would corrupt unrelated output). Direct file access tools may not honor \"Redact Secrets\" or entity visibility consistently, as they are considered escape-hatch style tools. A file read returns file text as stored, webhook ids included, minus the passwords and keys the server has already redacted. Off by default.",
  },
  legacy_component_fallback: {
    label: "Legacy component fallback",
    help: "Use the limited features available without ha_mcp_tools if the component is not the server's version or a command fails. Enable this to keep the previous behavior or while you cannot update. During startup, tools still ask you to retry. Off by default. Applies only to external servers.",
  },
  enable_mandatory_bps: {
    label: "Attach best-practice skills on writes",
    help: "Master switch for the write-tool skill content delivery feature (issue #1182). When enabled (default), the six config write tools (automations, scripts, scenes, helpers, dashboards, raw YAML) attach the canonical Home Assistant best-practice reference files under `skill_content` on every successful write, plus auto-embed any reference sections cited by best-practice warnings. Each tool also exposes a per-call `MandatoryBPS` parameter the agent can set to false on subsequent calls once it has the content. When this master switch is off, NO skill_content goes out regardless of the per-call parameter or BP warnings. Recommended ON as the first choice; disable only for models with very small context windows. Turning this off may degrade write accuracy. Requires restart to take effect.",
  },
  enable_strict_mandatory_bps: {
    label: "Strict best-practices mode",
    help: "Strict mode: prevents the client from using the tool until it can prove that it read the best practices. While on, the tools it covers (automations, scripts, scenes, helpers, dashboards, raw YAML, service calls, Assist management and the LLM API tools of ha_call_assist, except the ones taken out below) are blocked and return an error directing the client to read the best-practices skill via ha_get_skill_guide and pass back the acknowledgment key it obtains there. While on, the ha_get_skill_guide tool is locked enabled — it is the only publisher of the acknowledgment key. Child of the \"Attach best-practice skills on writes\" option above and inert while that parent is off. Requires restart to take effect.",
  },
  enable_beta_features: {
    label: "Enable beta features (master)",
    help: "⚠ DANGER — these tools can PERMANENTLY DAMAGE your Home Assistant installation. They write to your YAML config, your filesystem, install custom components, run arbitrary sandboxed Python, and edit tool docstrings the AI sees. There is no warranty and no support guarantee — you enable them at your OWN RISK. Take a Home Assistant backup before turning this on, and never enable in production without one. Master gate for the experimental sub-flags below; sub-flags are ignored at runtime while this master is off, even when explicitly set to true. The same toggle is also surfaced in the web settings UI under \"Beta features (dangerous)\" — either surface reflects the other on restart.",
  },
  enable_yaml_config_editing: {
    label: "Enable YAML config editing (beta)",
    help: "Beta feature. Allows AI assistants to add, replace, or remove top-level keys in configuration.yaml and package files. Only whitelisted keys are allowed (e.g., template, sensor, command_line, mqtt, knx); core keys like homeassistant and http are blocked. Each edit validates YAML syntax, runs a config check, and creates an automatic backup. Each write runs the reloads Home Assistant has for the key; a key without one needs a full HA restart. See docs/beta.md for known limitations. Dedicated tools (automations, scripts, scenes, helpers, template sensors) should be preferred when available. Direct file access tools may not honor \"Redact Secrets\" or entity visibility consistently, as they are considered escape-hatch style tools. REQUIRES the master \"Enable beta features (master)\" toggle above (and in the web UI) to be on — otherwise this sub-flag is ignored at runtime regardless of its value here.",
  },
  enable_yaml_edit_confirm: {
    label: "Require confirmation for YAML edits (diff preview)",
    help: "Sub-toggle of YAML config editing, ON by default (recommended). The first ha_config_set_yaml call returns a unified diff of exactly what would change on disk plus a confirm token and writes nothing; the edit only lands when the call is repeated with that token. Exists so unintended changes outside the requested edit are caught before they reach disk (issue #1720). Turn off only to save one round-trip per edit.",
  },
  enable_yaml_packages_automation: {
    label: "Allow automation in package files",
    help: "Sub-toggle of YAML config editing. When on, ha_config_set_yaml accepts yaml_path='automation' inside package files. When off, the call is rejected. The storage-mode tool (ha_config_set_automation) is unaffected. Default OFF; only takes effect when \"Enable YAML config editing (beta)\" above is also on.",
  },
  enable_yaml_packages_script: {
    label: "Allow script in package files",
    help: "Sub-toggle of YAML config editing. When on, ha_config_set_yaml accepts yaml_path='script' inside package files. When off, the call is rejected. The storage-mode tool (ha_config_set_script) is unaffected. Default OFF; only takes effect when \"Enable YAML config editing (beta)\" above is also on.",
  },
  enable_yaml_packages_scene: {
    label: "Allow scene in package files",
    help: "Sub-toggle of YAML config editing. When on, ha_config_set_yaml accepts yaml_path='scene' inside package files. When off, the call is rejected. The storage-mode tool (ha_config_set_scene) is unaffected. Default OFF; only takes effect when \"Enable YAML config editing (beta)\" above is also on.",
  },
  enable_filesystem_tools: {
    label: "Enable filesystem tools (beta)",
    help: "Sets HAMCP_ENABLE_FILESYSTEM_TOOLS=true. Enables direct file read/write access to your Home Assistant filesystem. WARNING: This gives the MCP server sensitive direct file access to your system. Only enable if you trust the AI assistant with file operations. Direct file access tools may not honor \"Redact Secrets\" or entity visibility consistently, as they are considered escape-hatch style tools. Requires restart to take effect. REQUIRES the master \"Enable beta features (master)\" toggle above (and in the web UI) to be on — otherwise this sub-flag is ignored at runtime regardless of its value here.",
  },
  enable_code_mode: {
    label: "Enable custom tool sandbox (beta)",
    help: "Beta feature: requires the master \"Enable beta features (master)\" toggle to be on, and a restart to take effect. Enables the ha_manage_custom_tool tool, which lets AI assistants create, run, save, and delete custom Python tools when no built-in tool can handle the request. The code runs in a limited, secure sandbox with no filesystem or network access of its own. The tools themselves have the same access that HA-MCP itself has to the HA REST API (api_get/api_post), WebSocket commands (ws_send) and existing MCP tools (call_tool), and can remove a saved tool (delete_saved_tool). Saved tools persist by default (to /data/saved_tools.json in the app, and to .ha_mcp/saved_tools.json in the Home Assistant config directory for the in-process server) and are visible to any client that can connect. WARNING: This tool is deliberately broad, intended to work as an escape hatch. It can do almost anything an administrator can do in the Home Assistant UI, including changing HA-MCP settings. It is not intended to be used unattended. See docs/beta.md for known limitations.",
  },
  enable_lite_docstrings: {
    label: "Enable lite tool docstrings (beta)",
    help: "Beta feature. Replaces the docstrings on 15 heavy ha-mcp tools (ha_config_get_automation, ha_config_set_automation, ha_config_get_script, ha_config_set_script, ha_config_get_scene, ha_config_set_scene, ha_config_list_helpers, ha_config_set_helper, ha_config_get_dashboard, ha_config_set_dashboard, ha_call_service, ha_config_set_yaml, ha_search, ha_manage_backup, ha_report_issue) with shorter variants that defer schema and example detail to the ha_get_skill_guide tool (or its skill:// resource). One exception: ha_report_issue defers to the instructions field of its own response instead. WARNING: this reduces idle token usage, but may degrade LLM performance — the trimmed descriptions rely on the LLM actually calling the skill tool or reading the skill resource for detail, which is not guaranteed (some models will skip the extra tool call and end up with less guidance than they had before). Best paired with a client that supports MCP resources or with enable_tool_search. Requires restart to take effect. REQUIRES the master \"Enable beta features (master)\" toggle above (and in the web UI) to be on — otherwise this sub-flag is ignored at runtime regardless of its value here.",
  },
  enable_dashboard_screenshot: {
    label: "Enable dashboard screenshot mode (beta)",
    help: "Beta feature — disabled by default. Adds the ha_get_dashboard_screenshot tool plus include_screenshot / return_screenshot options on the dashboard get/set tools, so AI assistants can inspect responsive Lovelace images. Supports stable named views, mobile/tablet/desktop batches, and PNG/JPEG/WebP/BMP output. Rendering runs in a separate app: balloob's Puppet or WPE Screenshot Engine. Install and configure one engine with its own Home Assistant long-lived access token. HA OS / Supervised discovers a started engine through Supervisor; Docker/Container deployments run it as a sidecar and set HAMCP_DASHBOARD_SCREENSHOT_ENGINE_URL. Nothing heavy is installed unless you enable this and install an engine. Requires restart to take effect. REQUIRES the master \"Enable beta features (master)\" toggle above (and in the web UI) to be on — otherwise this sub-flag is ignored at runtime regardless of its value here.",
  },
};
// FEATURE_META:END GENERATED

// The beta sub-flag fields gated by the master beta toggle. Populated
// from the ``beta_sub_flags`` array in the /api/settings/features
// response so the JS stays in sync with Python's
// ``config.BETA_FEATURE_FIELDS`` without duplicating the name list here.
let BETA_SUB_FLAGS = new Set();

// Sub-flags of ``enable_yaml_config_editing`` (confirm-flow toggle +
// per-key packages gates). They ARE in BETA_SUB_FLAGS (it mirrors
// config.BETA_FEATURE_FIELDS verbatim), but the main render pass skips
// them via the includes() guard below, and renderSubFlagRows
// re-renders them nested beneath their parent — so they never appear
// as standalone beta-sub rows.
const YAML_PACKAGES_SUB_FLAGS = [
  'enable_yaml_edit_confirm',
  'enable_yaml_packages_automation',
  'enable_yaml_packages_script',
  'enable_yaml_packages_scene',
];

// Sub-flag of ``enable_mandatory_bps`` (strict best-practices mode).
// Unlike YAML_PACKAGES_SUB_FLAGS this is NON-beta — it is NOT in
// BETA_SUB_FLAGS and its only gate is the parent toggle. The main
// render pass skips it via the includes() guard below, and
// renderSubFlagRows re-renders it nested beneath its parent so
// it never appears as a standalone top-level row.
const MANDATORY_BPS_SUB_FLAGS = [
  'enable_strict_mandatory_bps',
];

// Advanced text settings edited as a one-per-line list and saved
// comma-joined.
const LIST_EDITOR_FIELDS = new Set(['extra_yaml_write_keys', 'redact_app_option_keys']);

// Cached add-on flag. Each settings endpoint (/api/settings/features,
// /api/settings/advanced, /api/settings/backup-config) returns
// ``is_addon`` so the env-locked banner copy can adapt — the addon
// Configuration UI cannot "unset env vars," so the standalone-mode
// "unset env var" copy is actively misleading there.
let IS_ADDON_MODE = false;

const ORIGIN_LOCKED_NOTE = {
  env: t('origins.env_locked', {}, 'Set via environment variable; unset it to edit here.'),
  // addon-origin fields are editable: save POSTs through Supervisor
  // /addons/self/options and triggers a restart so both surfaces stay
  // in sync. No locked note needed.
};

const ORIGIN_INFO_NOTE = {
  addon: t('origins.addon_synced', {}, 'Synced to the App (add-on) Configuration tab. Restart required after save.'),
};

// Compose the env-locked banner text for one field. Addon-mode copy
// avoids the misleading "unset it to edit here" — operators in HA
// addon mode have no env-var surface to unset; the var was set
// either by start.py from /data/options.json or by Supervisor itself
// (and in either case the addon Configuration tab is the place to
// change it). The master `enable_beta_features` row uses different
// copy because it's now schema-bound on dev — origin='env' there
// only fires on the legacy-bridge path (an older install whose
// options.json doesn't carry the master key yet, where start.py's
// truthy-sub-flag fallback wrote ENABLE_BETA_FEATURES=true).
function envLockedNoteHtml(envVar, fieldName) {
  const envVarTag = `<code>${escapeHtml(envVar)}</code>`;
  if (!IS_ADDON_MODE) {
    return tHtml('origins.env_var_unset', {variable: envVarTag}, 'Set via env var {variable}; unset it to edit here.');
  }
  if (fieldName === 'enable_beta_features') {
    return tHtml(
      'origins.beta_legacy_bridge',
      {variable: envVarTag},
      'Auto-enabled in App (add-on) mode (legacy bridge; your options.json predates the master toggle schema entry). Set <code>enable_beta_features</code> explicitly in the App (add-on) Configuration tab to take direct control. (env: {variable})'
    );
  }
  return tHtml(
    'origins.addon_runtime',
    {variable: envVarTag},
    'Set by the App (add-on) runtime environment, managed by Home Assistant Supervisor; cannot be changed from this web UI. (env: {variable})'
  );
}

async function loadFeatureFlags() {
  const asked = performance.now();
  let resp;
  try {
    resp = await fetch('./api/settings/features');
  } catch (err) {
    console.error('loadFeatureFlags fetch failed:', err);
    // Surface as a row inside the panel rather than the page status —
    // the panel is collapsible and the user can ignore this if they
    // do not care about feature flags right now.
    document.getElementById('featuresBody').innerHTML =
      '<div class="feature-row"><div class="feature-help">' +
      tHtml('features.errors.network', {}, 'Feature flags unavailable (network error reaching <code>/api/settings/features</code>).') +
      '</div></div>';
    return;
  }
  if (!resp.ok) {
    document.getElementById('featuresBody').innerHTML =
      `<div class="feature-row"><div class="feature-help">` +
      `${escapeHtml(t('features.errors.http', {status: resp.status}, `Feature flags unavailable (HTTP ${resp.status}).`))}</div></div>`;
    return;
  }
  let data;
  try {
    data = await resp.json();
  } catch (err) {
    console.error('loadFeatureFlags JSON parse failed:', err);
    document.getElementById('featuresBody').innerHTML =
      '<div class="feature-row"><div class="feature-help">' +
      escapeHtml(t('features.errors.json', {}, 'Feature flags response was not valid JSON.')) + '</div></div>';
    return;
  }
  // A later read was answered first. Only this one draws the rows, so ask again.
  if (asked < _latestFlagsRead) return loadFeatureFlags();
  if (Array.isArray(data.beta_sub_flags)) {
    BETA_SUB_FLAGS = new Set(data.beta_sub_flags);
  }
  noteFeaturesAnswer(data);
  renderFeatureFlags(data.flags || {});
}

// For the reads of /api/settings/features that draw the page. While the app's
// saved options cannot be read, the ones from its last start stand in for them:
// those are not known.
function noteFeaturesAnswer(data) {
  if (typeof data.is_addon === 'boolean') IS_ADDON_MODE = data.is_addon;
  if (data.warnings) {
    console.warn('[ha-mcp] saved options not read:', data.warnings);
    Object.values(data.flags || {}).forEach(flag => {
      if (flag.origin === 'addon') flag.unknown = true;
    });
  }
  paintSettingsNotice(data);
}

// The flags as the server last confirmed them: what a failed save goes back to.
let _lastFeatureFlags = {};

// Records what the server holds for one flag and shows it, unless a save made in
// this panel is still pending: commitFeatureFlag shows its outcome.
function showFeatureFlag(fieldName, state) {
  const last = _lastFeatureFlags[fieldName];
  if (!last) return;
  const control = document.getElementsByName('feature:' + fieldName)[0];
  if (control && !(fieldName in _flagSaves)) {
    const {value, unknown} = {...last, ...state};
    if (control.type === 'checkbox') {
      control.checked = value;
      control.indeterminate = !!unknown;
    } else if (control.value === String(last.value)) {
      // Only then: other text is still being typed.
      control.value = value;
    }
  }
  Object.assign(last, state);
  applyNestedLocks();
}

// Shows a later read in the rows already drawn. A save that was answered after
// ``asked``, the time of the request, is newer than the read. A value that is not
// known does not replace the last one that was.
function updateFeatureFlags(flags, asked) {
  Object.entries(flags).forEach(([fieldName, {value, unknown = false}]) => {
    const last = _lastFeatureFlags[fieldName];
    if (!last || fieldName in _flagSaves || last.savedAt > asked) return;
    if (value !== last.value || unknown !== !!last.unknown) {
      showFeatureFlag(fieldName, unknown ? {unknown} : {value, unknown});
    }
  });
}

// Dims and disables the rows nested under a switched-off toggle. It works on the
// rows in place, so their values, typed text and messages stay. The server
// refuses only some of these settings while their parent is off.
function applyNestedLocks() {
  document.querySelectorAll('[data-gates]').forEach(row => {
    const locked = row.dataset.gates.split(' ')
      .map(gate => document.getElementsByName('feature:' + gate)[0])
      .some(toggle => !toggle?.checked || toggle.indeterminate);
    row.classList.toggle('dimmed', locked);
    row.querySelectorAll('input, textarea').forEach(el => {
      el.disabled = locked || 'readonly' in el.dataset;
    });
  });
  const note = document.getElementById('fsCustomPathsLock');
  if (note) {
    const locked = note.parentElement.classList.contains('dimmed');
    note.previousElementSibling.classList.toggle('hidden', locked);
    note.classList.toggle('hidden', !locked);
  }
  // What a row shows, and so what a search finds, depends on its lock.
  applyServerSearch();
}

// Draws the panel once, when the flags arrive. Later loads redraw only their own
// rows, so a toggle or number keeps its state while it is edited or saved.
function renderFeatureFlags(flags) {
  _lastFeatureFlags = flags;
  const body = document.getElementById('featuresBody');
  const betaBody = document.getElementById('betaBody');
  // Render in the order FEATURE_META declares — gives consistent
  // grouping (Tool Search rows together, master then beta sub-rows
  // together) regardless of dict iteration order returned by the
  // server.
  Object.keys(FEATURE_META).forEach(fieldName => {
    const f = flags[fieldName];
    if (!f) return;
    // Skip yaml-packages sub-rows in the main pass — they're rendered
    // by renderSubFlagRows below right after their parent so
    // the nesting reads in source order.
    if (YAML_PACKAGES_SUB_FLAGS.includes(fieldName)) return;
    // Same for the strict-mode sub-row — rendered by
    // renderSubFlagRows right after its enable_mandatory_bps parent.
    if (MANDATORY_BPS_SUB_FLAGS.includes(fieldName)) return;
    const meta = localizeMeta('features', fieldName, FEATURE_META[fieldName]);
    const isMaster = fieldName === 'enable_beta_features';
    const isBetaSub = BETA_SUB_FLAGS.has(fieldName);
    // Beta rows render into the dedicated bottom-of-panel betaBody
    // container so the dangerous block sits below the safer
    // settings. Fallback to the main body if the dedicated container
    // is missing (tests that don't include it in MIN_DOM).
    const targetBody = (isMaster || isBetaSub) && betaBody ? betaBody : body;
    const row = document.createElement('div');
    let cls = 'feature-row' + (f.editable ? '' : ' locked');
    if (isMaster) cls += ' beta-master-row';
    if (isBetaSub) {
      cls += ' beta-sub';
      row.dataset.gates = 'enable_beta_features';
    }
    row.className = cls;

    const info = document.createElement('div');
    info.className = 'feature-info';
    const lockedNote = !f.editable
      ? `<div class="feature-locked-note">` +
        (f.origin === 'env'
          ? envLockedNoteHtml(f.env_var, fieldName)
          : escapeHtml(ORIGIN_LOCKED_NOTE[f.origin] || '')) +
        `</div>`
      : '';
    const infoNote = f.editable && ORIGIN_INFO_NOTE[f.origin]
      ? `<div class="feature-locked-note">` +
        `${escapeHtml(ORIGIN_INFO_NOTE[f.origin])}</div>`
      : '';
    info.innerHTML =
      `<div class="feature-name" id="label-feature-${escapeHtml(fieldName)}">${escapeHtml(meta.label)}</div>` +
      `<div class="feature-help">${escapeHtml(helpWithFacts(meta.help, f))}</div>` +
      lockedNote + infoNote;

    const control = document.createElement('div');
    control.className = 'feature-control';
    if (f.type === 'bool') {
      const label = document.createElement('label');
      label.className = 'switch';
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.name = 'feature:' + fieldName;
      input.checked = !!f.value;
      input.indeterminate = !!f.unknown;
      input.disabled = !f.editable;
      if (!f.editable) input.dataset.readonly = '';
      input.setAttribute('aria-labelledby', 'label-feature-' + fieldName);
      input.addEventListener('change', () => {
        commitFeatureFlag(input, fieldName, input.checked).then(saved => {
          if (!saved) return;
          const betaOn = isMaster && input.checked;
          // The policies apply right away, so the other tabs have to follow. With
          // the master off, the flags below it read as off outside the app.
          if (betaOn || fieldName === 'enable_tool_security_policies') loadPolicyState();
          // The paths could not be read before; an editor keeps its text.
          if ((betaOn || (fieldName === 'enable_filesystem_tools' && input.checked))
              && !_fsCustomPathsData?.available) loadFsCustomPaths();
        });
      });
      const slider = document.createElement('span');
      slider.className = 'slider';
      label.appendChild(input);
      label.appendChild(slider);
      control.appendChild(label);
    } else if (f.type === 'int') {
      const input = document.createElement('input');
      input.type = 'number';
      input.name = 'feature:' + fieldName;
      input.value = f.value;
      if (typeof f.min === 'number') input.min = f.min;
      if (typeof f.max === 'number') input.max = f.max;
      input.disabled = !f.editable;
      input.setAttribute('aria-labelledby', 'label-feature-' + fieldName);
      input.addEventListener('change', () => {
        const parsed = parseInt(input.value, 10);
        if (Number.isFinite(parsed)) {
          commitFeatureFlag(input, fieldName, parsed);
          return;
        }
        // Emptied: back to the value the server holds once a pending save is done.
        Promise.resolve(_flagSaves[fieldName]).then(() => {
          if (input.value === '') input.value = _lastFeatureFlags[fieldName].value;
        });
      });
      control.appendChild(input);
    }

    row.appendChild(info);
    row.appendChild(control);
    targetBody.appendChild(row);

    // Second-level rows follow their parent toggle in the same target body.
    if (fieldName === 'enable_yaml_config_editing') {
      renderSubFlagRows(flags, targetBody, YAML_PACKAGES_SUB_FLAGS, {
        cssClass: 'yaml-packages-sub',
        gates: 'enable_beta_features enable_yaml_config_editing',
      });
    }
    // This group is non-beta, so the only gate is the parent toggle.
    if (fieldName === 'enable_mandatory_bps') {
      renderSubFlagRows(flags, targetBody, MANDATORY_BPS_SUB_FLAGS, {
        cssClass: 'mandatory-bps-sub', gates: 'enable_mandatory_bps',
      });
    }
  });
  // These rows have their own loads, which may have finished first.
  renderAdvancedSubRows();
  renderFsCustomPathsSubForm();
}

// Shared renderer for bool sub-flag rows nested under a parent toggle
// (yaml-packages under enable_yaml_config_editing, strict mode under
// enable_mandatory_bps). Each row is a checkbox+slider whose change
// handler saves via commitFeatureFlag. ``gates`` names the toggles that must
// all be on for the row to be editable (see applyNestedLocks), ``cssClass``
// carries the group's indent/guide-bar depth. The number/text
// code-mode sub-numerics are NOT rendered here — they save through
// commitAdvancedEdit and live in renderAdvancedSubRows.
function renderSubFlagRows(flags, parentEl, subFieldNames, { cssClass, gates }) {
  subFieldNames.forEach(fieldName => {
    const f = flags[fieldName];
    if (!f) return;
    const meta = localizeMeta(
      'features',
      fieldName,
      FEATURE_META[fieldName] || { label: fieldName, help: '' }
    );
    const row = document.createElement('div');
    row.className = 'feature-row ' + cssClass;
    row.dataset.gates = gates;

    const info = document.createElement('div');
    info.className = 'feature-info';
    const lockedNote = !f.editable
      ? `<div class="feature-locked-note">` +
        (f.origin === 'env'
          ? envLockedNoteHtml(f.env_var, fieldName)
          : escapeHtml(ORIGIN_LOCKED_NOTE[f.origin] || '')) +
        `</div>`
      : '';
    const infoNote = f.editable && ORIGIN_INFO_NOTE[f.origin]
      ? `<div class="feature-locked-note">` +
        `${escapeHtml(ORIGIN_INFO_NOTE[f.origin])}</div>`
      : '';
    info.innerHTML =
      `<div class="feature-name" id="label-feature-${escapeHtml(fieldName)}">${escapeHtml(meta.label)}</div>` +
      `<div class="feature-help">${escapeHtml(helpWithFacts(meta.help, f))}</div>` +
      lockedNote + infoNote;

    const control = document.createElement('div');
    control.className = 'feature-control';
    const label = document.createElement('label');
    label.className = 'switch';
    const input = document.createElement('input');
    input.type = 'checkbox';
    input.name = 'feature:' + fieldName;
    input.checked = !!f.value;
    input.indeterminate = !!f.unknown;
    if (!f.editable) input.dataset.readonly = '';
    input.setAttribute('aria-labelledby', 'label-feature-' + fieldName);
    input.addEventListener('change', () => commitFeatureFlag(input, fieldName, input.checked));
    const slider = document.createElement('span');
    slider.className = 'slider';
    label.appendChild(input);
    label.appendChild(slider);
    control.appendChild(label);

    row.appendChild(info);
    row.appendChild(control);
    parentEl.appendChild(row);
  });
}

// A ticked box per tool in ``f.options``. The setting holds the unticked ones,
// comma-joined, so a tool added to the list later starts ticked. A reload
// rebuilds the list, and an unsaved edit wins over the loaded value.
function toolChecklist(f, legendText) {
  const group = document.createElement('fieldset');
  group.className = 'tool-checklist';
  group.dataset.advField = f.field;
  const legend = document.createElement('legend');
  legend.className = 'visually-hidden';
  legend.textContent = legendText;
  group.appendChild(legend);
  f.options.forEach(name => {
    const label = document.createElement('label');
    const input = document.createElement('input');
    input.type = 'checkbox';
    input.name = `adv:${f.field}:${name}`;
    input.value = name;
    if (!f.editable) input.dataset.readonly = '';
    input.addEventListener('change', () => commitAdvancedEdit(
      f.field, [...group.elements].filter(box => !box.checked).map(box => box.value).join(',')));
    const code = document.createElement('code');
    code.textContent = name;
    label.append(input, code);
    group.appendChild(label);
  });
  tickTools(group, _advancedDirty[f.field] ?? f.value);
  return group;
}

function tickTools(group, value) {
  const unticked = new Set(String(value ?? '').split(/[,\n]/).map(s => s.trim()).filter(Boolean));
  [...group.elements].forEach(box => { box.checked = !unticked.has(box.value); });
}

function listEditorText(value) {
  return String(value ?? '').split(',').map(s => s.trim()).filter(Boolean).join('\n');
}

// Shared renderer for non-bool sub-rows that live in ADVANCED_SETTINGS_FIELDS
// but render nested under a feature toggle (code-mode numerics under
// enable_code_mode, extra YAML write keys under enable_yaml_config_editing,
// extra redacted app option keys under redact_secrets, the gated tools under
// strict best-practices mode).
// They save through commitAdvancedEdit rather than saveFeatureFlag, which is
// why renderSubFlagRows (checkbox-only) cannot serve them.
function renderAdvancedSubRows() {
  renderAdvancedSubSection('beta_codemode', 'codemode-sub', 'enable_beta_features enable_code_mode');
  // Extra write keys (#1887) follow the per-key toggles of the same depth.
  renderAdvancedSubSection('beta_yamlkeys', 'yaml-packages-sub', 'enable_beta_features enable_yaml_config_editing');
  // Extra app option keys to redact (#2843).
  renderAdvancedSubSection('redact_keys', 'redact-sub', 'redact_secrets');
  // The tools strict mode covers (#3517), nested one level deeper.
  renderAdvancedSubSection('strict_bps', 'strict-tools-sub', 'enable_mandatory_bps enable_strict_mandatory_bps');
  applyNestedLocks();
}

// Redraws one section below its parent toggle, the last of ``gates``.
function renderAdvancedSubSection(section, cssClass, gates) {
  document.querySelectorAll(`[data-section="${section}"]`).forEach(row => row.remove());
  const parent = document.getElementsByName('feature:' + gates.split(' ').pop())[0];
  if (!parent) return;
  let last = parent.closest('.feature-row');
  while (last.nextElementSibling?.classList.contains(cssClass)) last = last.nextElementSibling;
  const cmRows = _advancedFields.filter(x => x.section === section);
  cmRows.forEach(f => {
    const meta = localizeMeta('advanced', f.field, {});
    const row = document.createElement('div');
    row.className = 'feature-row ' + cssClass;
    row.dataset.gates = gates;
    row.dataset.section = section;
    const multiline = LIST_EDITOR_FIELDS.has(f.field);
    if (multiline || f.options) row.classList.add('list-editor');

    const info = document.createElement('div');
    info.className = 'feature-info';
    // code_mode_saved_tools_path needs honest, field-specific copy:
    //  - add-on mode: hardcoded by start.py (setdefault to /data); not
    //    Supervisor-managed and absent from the addon schema, so it
    //    genuinely can't be changed — don't imply a lever exists.
    //  - standalone with the env var set: the "unset it" hint IS
    //    actionable (the operator controls the env var), so keep it.
    //  - standalone with no path: a blank path disables persistence —
    //    warn that saved tools live in memory only.
    // Other env-locked code-mode sub-fields keep the shared helper.
    let lockedNote = '';
    if (f.field === 'code_mode_saved_tools_path') {
      if (IS_ADDON_MODE) {
        lockedNote = `<div class="feature-locked-note">${tHtml(
          'advanced.code_mode_saved_tools_path.addon_locked',
          {},
          'Hardcoded to <code>/data/saved_tools.json</code> in App (add-on) mode and cannot be changed (fixed here so saved tools survive App (add-on) updates).'
        )}</div>`;
      } else if (f.origin === 'env') {
        lockedNote =
          `<div class="feature-locked-note">${envLockedNoteHtml(f.env_var, f.field)}</div>`;
      } else if (!f.value) {
        lockedNote = `<div class="feature-locked-note">${escapeHtml(t(
          'advanced.code_mode_saved_tools_path.blank_warning',
          {},
          'If blank, custom tools are kept in memory only and lost on restart. Set a path on persistent storage to keep them.'
        ))}</div>`;
      }
    } else if (f.origin === 'env') {
      lockedNote =
        `<div class="feature-locked-note">${envLockedNoteHtml(f.env_var, f.field)}</div>`;
    }
    info.innerHTML =
      `<div class="feature-name" id="label-feature-${escapeHtml(f.field)}">${escapeHtml(meta.label)}</div>` +
      `<div class="feature-help">${escapeHtml(helpWithFacts(meta.help, f))}</div>` +
      lockedNote;

    const control = document.createElement('div');
    control.className = 'feature-control';
    row.appendChild(info);
    row.appendChild(control);
    last.after(row);
    last = row;
    if (f.options) {
      control.appendChild(toolChecklist(f, meta.label));
      return;
    }
    let inputEl;
    if (multiline) {
      inputEl = document.createElement('textarea');
      inputEl.rows = 4;
      inputEl.value = listEditorText(f.value);
    } else if (f.type === 'int' || f.type === 'float') {
      inputEl = document.createElement('input');
      inputEl.type = 'number';
      inputEl.value = f.value;
      if (typeof f.min === 'number') inputEl.min = f.off_value ?? f.min;
      if (typeof f.max === 'number') inputEl.max = f.max;
      if (f.type === 'float') inputEl.step = '0.1';
    } else {
      inputEl = document.createElement('input');
      inputEl.type = 'text';
      inputEl.value = String(f.value ?? '');
    }
    if (!f.editable) inputEl.dataset.readonly = '';
    inputEl.dataset.advField = f.field;
    inputEl.name = 'adv:' + f.field;
    inputEl.setAttribute('aria-labelledby', 'label-feature-' + f.field);
    inputEl.addEventListener('change', () => {
      let v;
      if (f.type === 'int') v = parseInt(inputEl.value, 10);
      else if (f.type === 'float') v = parseFloat(inputEl.value);
      else if (multiline) {
        v = inputEl.value.split(/[,\r\n]+/).map(s => s.trim()).filter(Boolean).join(',');
        inputEl.value = listEditorText(v);
      } else v = inputEl.value;
      commitAdvancedEdit(f.field, v);
    });
    control.appendChild(inputEl);
  });
}

// The latest save per field, while it is pending.
const _flagSaves = {};

// Saves a change made in this panel. A save of the same field first waits until
// the one before it has settled, so answers cannot overtake each other. Then the
// control shows what the server holds, unless the user has changed it again. A
// toggle whose saved value is not known shows that until a save or a re-read works.
async function commitFeatureFlag(control, fieldName, value) {
  // A click clears the dash before the server has confirmed anything.
  control.indeterminate = !!_lastFeatureFlags[fieldName].unknown;
  applyNestedLocks();
  const prop = control.type === 'checkbox' ? 'checked' : 'value';
  const committed = control[prop];
  const save = Promise.resolve(_flagSaves[fieldName]).then(async () =>
    await saveFeatureFlag(fieldName, value) ?? confirmFeatureFlag(fieldName, value));
  _flagSaves[fieldName] = save;
  const saved = await save;
  if (save === _flagSaves[fieldName]) {
    delete _flagSaves[fieldName];
    if (control[prop] === committed) control[prop] = _lastFeatureFlags[fieldName].value;
  }
  // Also while a later save is still pending.
  control.indeterminate = !!_lastFeatureFlags[fieldName].unknown;
  applyNestedLocks();
  if (saved && ['enable_mandatory_bps', ...MANDATORY_BPS_SUB_FLAGS].includes(fieldName)) refreshBpsLock();
  return saved;
}

// Asks the server after a save without a usable answer. Returns like
// saveFeatureFlag; null means the outcome is still unknown.
async function confirmFeatureFlag(fieldName, value) {
  const asked = performance.now();
  let held;
  try {
    const resp = await fetch('./api/settings/features');
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    // Values from the app's last start or defaults, not the saved ones.
    const unread = data.settings_file_error || data.warnings;
    if (unread) throw new Error(unread);
    held = data.flags[fieldName].value;
  } catch (err) {
    console.error('confirmFeatureFlag failed:', err);
    updateStatus(t('errors.save_outcome_unknown', {},
      'Could not confirm the change. It may or may not have been applied — ' +
      'reload to see what the server has.'), false, true);
    return null;
  }
  // Another tab may have saved it since.
  if (_lastFeatureFlags[fieldName].savedAt <= asked) {
    showFeatureFlag(fieldName, {value: held, unknown: false, savedAt: performance.now()});
  }
  if (held !== value) return false;
  // The write landed; only its answer was lost.
  reportFlagSaved(fieldName !== 'enable_tool_security_policies');
  return {};
}

function reportFlagSaved(needsRestart) {
  if (needsRestart) {
    updateStatus(t('status.saved_restart', {}, 'Saved. Restart required.'), true);
    markRestartRequired();
  } else {
    updateStatus(t('status.saved', {}, 'Saved.'), true);
  }
}

// Three-valued, because "did not succeed" and "did not happen" are not the
// same thing and the toggle handlers have to tell them apart:
//
//   parsed body (truthy) - the server confirmed the save. Carries `applied`
//                          (what it persisted) and `restart_required`.
//   false                - the server answered and refused. Nothing was
//                          written; reverting the UI is correct.
//   null                 - AMBIGUOUS. No usable answer came back, so the
//                          write may or may not have landed. Callers must
//                          re-read before asserting which value the server
//                          holds.
//
// `!saved` still covers both failure cases for callers that only care
// whether it succeeded.
async function saveFeatureFlag(fieldName, value) {
  updateStatus(t('status.saving_server_setting', {}, 'Saving server setting...'));
  let resp;
  try {
    resp = await fetch('./api/settings/features', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({flags: {[fieldName]: value}}),
    });
  } catch (e) {
    updateStatus(t('errors.save_failed_detail', {message: e.message}, 'Save failed: ' + e.message), false, true);
    // The request was never answered, so it may have landed.
    showFeatureFlag(fieldName, {unknown: true, savedAt: performance.now()});
    return null;
  }
  let data = null;
  try { data = await resp.json(); } catch (_e) {
    // On a 200 OK with truncated / non-JSON body, default to the
    // "restart needed" state so the user gets the banner — silently
    // skipping it would let them think the change took effect live
    // and they'd never restart. Only do this on resp.ok; for an
    // error response we want the HTTP status to drive the message.
    if (resp.ok) data = {restart_required: true};
  }
  if (!resp.ok) {
    let msg = t('errors.save_failed_http', {status: resp.status}, `Save failed (HTTP ${resp.status})`);
    if (data?.error?.message) msg = t('errors.save_failed_detail', {message: data.error.message}, 'Save failed: ' + data.error.message);
    updateStatus(msg, false, true);
    // Not every error response means the write didn't happen. In app
    // (add-on) mode the save goes through the supervisor, and
    // _supervisor.py catches EVERY httpx.HTTPError - read timeouts
    // included - into _SupervisorOptionsError.transport(), which hardcodes
    // 502 and maps to CONNECTION_FAILED. A read timeout means the POST
    // reached the supervisor and the RESPONSE was lost, so
    // /addons/self/options can be written while we answer 502. A bodyless
    // 502/504 is ingress doing the same in front of us: `data` stays null,
    // because the `resp.ok` guard above only supplies the fallback body on
    // success. Both are ambiguous in exactly the way a rejected fetch is.
    //
    // File mode stays unambiguous - every failure path in
    // write_settings_overrides returns before or from the atomic
    // write - and a supervisor validation refusal keeps its real status
    // code, so it lands as `false` and still reverts.
    if (data?.error?.code === 'CONNECTION_FAILED'
        || (!data && (resp.status === 502 || resp.status === 504))) {
      showFeatureFlag(fieldName, {unknown: true, savedAt: performance.now()});
      return null;
    }
    return false;
  }
  // Unified restart flow — save persists the change but does NOT fire
  // the addon restart. The user picks when to restart by clicking the
  // global Restart Add-on button in the cross-tab restart-required
  // banner. Same UX as the Tools tab. In standalone modes the restart
  // button is hidden (no supervisor to drive it) but the banner still
  // surfaces "restart required" as guidance.
  reportFlagSaved(data?.restart_required);
  // The other tabs save flags too, so this panel follows them here.
  showFeatureFlag(fieldName, {value, unknown: false, savedAt: performance.now()});
  // The parsed body (truthy, so `if (!ok)` call sites are unaffected), not
  // a bare true: both save paths echo `applied` — the server stating what
  // it persisted — which a caller can fall back on when the follow-up
  // re-read fails.
  return data || {};
}

// The value the server echoed back for one field of a saveFeatureFlag
// response, or undefined when the body carried no usable echo (a 200 with
// a truncated body, or a future response shape without `applied`).
function appliedFlagValue(saved, fieldName) {
  const applied = saved && saved.applied;
  const value = applied ? applied[fieldName] : undefined;
  return typeof value === 'boolean' ? value : undefined;
}

