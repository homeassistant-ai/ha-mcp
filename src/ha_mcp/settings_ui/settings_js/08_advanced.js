// ===== Advanced settings =====
let _advancedFields = [];
let _advancedDirty = {};  // {field: newValue} for unsaved edits

// Redrawing the rows would discard text that has not fired `change` yet.
function editingAdvancedField() {
  return !!document.activeElement?.closest('[data-adv-field]');
}

// Returns {data}, or {errorHtml} saying what went wrong.
async function fetchAdvancedSettings() {
  let resp;
  try {
    resp = await fetch('./api/settings/advanced');
  } catch (err) {
    console.error('loadAdvancedSettings fetch failed:', err);
    return {errorHtml: tHtml('advanced.errors.network', {}, 'Advanced settings unavailable (network error reaching <code>/api/settings/advanced</code>).')};
  }
  if (!resp.ok) {
    console.error('loadAdvancedSettings failed: HTTP', resp.status);
    return {errorHtml: escapeHtml(t('advanced.errors.http', {status: resp.status}, `Advanced settings unavailable (HTTP ${resp.status}).`))};
  }
  try {
    return {data: await resp.json()};
  } catch (err) {
    console.error('loadAdvancedSettings JSON parse failed:', err);
    return {errorHtml: escapeHtml(t('advanced.errors.json', {}, 'Advanced settings response was not valid JSON.'))};
  }
}

async function loadAdvancedSettings() {
  const {data, errorHtml} = await fetchAdvancedSettings();
  if (editingAdvancedField()) return;
  if (errorHtml) {
    // Shown in the first section, so the user can see what went wrong.
    const errSlot = document.getElementById('advSearch');
    if (errSlot) errSlot.innerHTML = `<div class="adv-row"><div class="adv-help">${errorHtml}</div></div>`;
    return;
  }
  _advancedFields = data.fields || [];
  if (typeof data.is_addon === 'boolean') {
    IS_ADDON_MODE = data.is_addon;
  }
  // Do NOT clear _advancedDirty here. This runs on the post-save reload;
  // clearing it would wipe edits the user made to OTHER fields while the save
  // was in flight and reset their inputs to the server value — silent data
  // loss. Pending edits are re-stamped onto the freshly-rendered inputs at the
  // end of this function.
  const bySection = {};
  _advancedFields.forEach(f => {
    (bySection[f.section] ||= []).push(f);
  });
  // Each section has its own container, except those renderAdvancedSubRows
  // draws below their toggles and "connection", which the page does not show.
  renderAdvancedSection('advSearch', bySection.search || []);
  renderAdvancedSection('advOperations', bySection.operations || []);
  renderAdvancedSection('advToolsSurface', bySection.tools_surface || []);
  renderAdvancedSection('advDiagnostics', bySection.diagnostics || []);
  renderAdvancedSection('advSidecar', bySection.sidecar || []);
  renderAdvancedSection('advDeveloper', bySection.developer || []);
  applySidecarAvailability(data.is_stdio !== false);
  renderAdvancedSubRows();
  // Re-apply still-pending edits on top of the freshly-rendered (server-valued)
  // inputs so an edit made during an in-flight save isn't visually reverted.
  Object.entries(_advancedDirty).forEach(([fname, val]) => showAdvancedValue(fname, val));
}

function showAdvancedValue(field, value) {
  const input = document.querySelector(`[data-adv-field="${field}"]`);
  if (!input) return;
  if (input.type === 'checkbox') input.checked = !!value;
  else if (input.type === 'fieldset') tickTools(input, value);
  else input.value = advancedText(field, value);
}

function advancedText(field, value) {
  return LIST_EDITOR_FIELDS.has(field) ? listEditorText(value) : String(value ?? '');
}

// The text a row shows. A dropdown lists every choice and a textarea holds the
// text it was drawn with, so neither counts.
function shownText(row) {
  const shown = row.cloneNode(true);
  shown.querySelectorAll('.hidden, select, textarea').forEach(el => el.remove());
  return shown.textContent.toLowerCase();
}

// Filters the Server Settings tab by the text each setting shows.
function applyServerSearch() {
  const q = document.getElementById('serverSearch').value.trim().toLowerCase();
  document.querySelectorAll(
    '#panel-server :is(.feature-row, .adv-row, #settingsTransfer, #sidecarStopRow)'
  ).forEach(row => {
    // A row without a setting name reports a failed load; it always shows.
    if (row.matches('.feature-row, .adv-row') && !row.querySelector('.feature-name, .adv-name')) return;
    // So does a named row whose own list failed to load.
    const match = row.matches('.load-error:not(.dimmed)') || shownText(row).includes(q);
    row.classList.toggle('hidden', !match);
    // A match keeps the toggles it is nested under in view.
    if (match) row.dataset.gates?.split(' ').forEach(gate =>
      document.getElementsByName('feature:' + gate)[0]?.closest('.feature-row').classList.remove('hidden'));
  });
  document.querySelectorAll('#featuresBody, #betaBody, #panel-server .adv-section').forEach(section => {
    const empty = q !== '' && !section.querySelector(':scope > :not(.hidden)');
    section.classList.toggle('hidden', empty);
    let el = section.previousElementSibling;
    while (el && el.matches('.adv-section-title, .adv-section-note')) {
      el.classList.toggle('hidden', empty);
      el = el.previousElementSibling;
    }
  });
}

document.getElementById('serverSearch').addEventListener('input', applyServerSearch);
// Typing scrolls either search field back into view, but leaves it under the tabs.
document.querySelectorAll('.search').forEach(field =>
  field.addEventListener('input', () => field.scrollIntoView({block: 'nearest'})));
// Loads and saves rebuild rows, so the filter is applied to the new ones.
new MutationObserver(applyServerSearch)
  .observe(document.getElementById('panel-server'), {childList: true, subtree: true});

function applySidecarAvailability(isStdio) {
  // The sidecar-port setting only applies when this settings page is served
  // by the stdio settings-UI sidecar. In HTTP/OAuth/addon deployments
  // there is no sidecar, so dim + disable the section and explain why, rather
  // than letting a user save a value that does nothing.
  // Remove any note from a prior load first, so the <h2> title is once again
  // the section's previousElementSibling (an injected note would otherwise
  // shadow it on a re-render).
  const prevNote = document.getElementById('advSidecarNote');
  if (prevNote) prevNote.remove();
  const section = document.getElementById('advSidecar');
  if (!section) return;
  const title = section.previousElementSibling;
  if (isStdio) {
    section.classList.remove('dimmed');
    if (title) title.classList.remove('dimmed');
    return;
  }
  section.classList.add('dimmed');
  if (title) title.classList.add('dimmed');
  section.querySelectorAll('input, select').forEach((el) => { el.disabled = true; });
  const note = document.createElement('div');
  note.id = 'advSidecarNote';
  note.className = 'adv-section-note';
  note.textContent = t(
    'advanced.sidecar.stdio_only',
    {},
    'Available in stdio mode only. This server runs over HTTP, which has no settings-UI sidecar to pin.'
  );
  section.parentNode.insertBefore(note, section);
}

function renderAdvancedSection(containerId, fields) {
  const el = document.getElementById(containerId);
  if (!el) return;
  el.innerHTML = '';
  fields.forEach(f => {
    const row = document.createElement('div');
    row.className = 'adv-row' + (f.editable ? '' : ' locked');
    const meta = localizeMeta('advanced', f.field, {});
    let controlHtml;
    if (f.choices) {
      controlHtml = `<select name="adv:${escapeHtml(f.field)}" data-adv-field="${escapeHtml(f.field)}" aria-labelledby="label-adv-${escapeHtml(f.field)}" ${f.editable ? '' : 'disabled'}>` +
        f.choices.map(c =>
          `<option value="${escapeHtml(c)}" ${String(f.value) === c ? 'selected' : ''}>${escapeHtml(t(`advanced.${f.field}.choices.${c}`, {}, c))}</option>`
        ).join('') +
        '</select>';
    } else if (f.type === 'bool') {
      controlHtml = `<label class="switch"><input type="checkbox" name="adv:${escapeHtml(f.field)}" data-adv-field="${escapeHtml(f.field)}" aria-labelledby="label-adv-${escapeHtml(f.field)}" ${f.value ? 'checked' : ''} ${f.editable ? '' : 'disabled'}><span class="slider"></span></label>`;
    } else if (f.type === 'int' || f.type === 'float') {
      controlHtml = `<input type="number" name="adv:${escapeHtml(f.field)}" data-adv-field="${escapeHtml(f.field)}" aria-labelledby="label-adv-${escapeHtml(f.field)}" value="${Number(f.value)}" ` +
        (f.min !== undefined ? `min="${f.off_value ?? f.min}" ` : '') +
        (f.max !== undefined ? `max="${f.max}" ` : '') +
        (f.type === 'float' ? 'step="0.1" ' : '') +
        (f.editable ? '' : 'disabled') + '>';
    } else if (f.multiline) {
      controlHtml = `<textarea rows="4" name="adv:${escapeHtml(f.field)}" data-adv-field="${escapeHtml(f.field)}" aria-labelledby="label-adv-${escapeHtml(f.field)}" ${f.editable ? '' : 'disabled'}>${escapeHtml(String(f.value ?? ''))}</textarea>`;
    } else {
      // str
      controlHtml = `<input type="text" name="adv:${escapeHtml(f.field)}" data-adv-field="${escapeHtml(f.field)}" aria-labelledby="label-adv-${escapeHtml(f.field)}" value="${escapeHtml(String(f.value ?? ''))}" ${f.editable ? '' : 'disabled'}>`;
    }
    let originMsg = '';
    if (f.origin === 'env') {
      originMsg = envLockedNoteHtml(f.env_var, f.field);
    } else if (!f.editable) {
      originMsg = escapeHtml(t('origins.display_only', {}, 'Display only. Modify via env var or App (add-on) settings.'));
    }
    row.innerHTML =
      `<div class="adv-info">` +
        `<div class="adv-name" id="label-adv-${escapeHtml(f.field)}">${escapeHtml(meta.label)}</div>` +
        `<div class="adv-help">${escapeHtml(helpWithFacts(meta.help, f))}</div>` +
        (originMsg ? `<div class="adv-locked-note">${originMsg}</div>` : '') +
      `</div>` +
      `<div class="adv-control">${controlHtml}</div>`;
    el.appendChild(row);
  });
  // Auto-save on change: toggles fire immediately, number/text/select
  // fields fire when the user leaves the field (the native 'change'
  // event). scheduleAdvancedSave() debounces so editing several fields
  // in a row coalesces into one save + one toast.
  el.querySelectorAll('[data-adv-field]').forEach(input => {
    input.addEventListener('change', () => {
      const fname = input.dataset.advField;
      const f = _advancedFields.find(x => x.field === fname);
      if (!f) return;
      // Dev mode arms a tool that can rewrite server settings and
      // restart the server — confirm before enabling, matching the
      // stopSidecar / restart danger-action convention.
      if (fname === 'enable_dev_mode' && input.checked && !confirm(
        t(
          'advanced.enable_dev_mode.confirm',
          {},
          '⚠ Enable developer mode?\n\nAfter restart, a hidden developer tool will be exposed to connected AI agents. It can change server settings and restart the server. Enable only for development and testing.'
        )
      )) {
        input.checked = false;
        return;
      }
      // Policy access hands the same agents the security policies that
      // gate them (and the approval queue) — its own confirm, since it
      // is stored independently of the dev-mode toggle above (it only
      // takes effect while dev mode is on).
      if (fname === 'dev_tools_security_policy_access' && input.checked && !confirm(
        t(
          'advanced.dev_tools_security_policy_access.confirm',
          {},
          '⚠ Let the developer tool change security policies?\n\nWhile developer mode is on, connected AI agents will be able to rewrite tool security policies, add or remove per-tool approval gates, and approve or deny pending approvals — including their own gated calls. Enable only while testing policies.'
        )
      )) {
        input.checked = false;
        return;
      }
      let v;
      if (input.type === 'checkbox') v = input.checked;
      else if (input.type === 'number') v = (f.type === 'float') ? parseFloat(input.value) : parseInt(input.value, 10);
      else v = input.value;
      commitAdvancedEdit(fname, v);
    });
  });
}

// Stamp a parsed advanced-field value into the pending set and arm the
// debounced save. Shared by both renderers that wire up advanced inputs
// (the Server Settings panel and the code-mode sub-rows). A NaN value (an
// empty/garbage number field committing on blur) is dropped, and any prior
// pending value for the field is cleared so a stale earlier edit can't be
// persisted by the already-armed debounce. A number field then shows the number
// that is sent, or the last saved one when it was emptied.
function commitAdvancedEdit(field, value) {
  if (typeof value === 'number') {
    const input = document.querySelector(`[data-adv-field="${field}"]`);
    if (Number.isNaN(value)) {
      input.value = _advancedFields.find(f => f.field === field).value;
      delete _advancedDirty[field];
      return;
    }
    input.value = value;
  }
  _advancedDirty[field] = value;
  scheduleAdvancedSave();
}

// Advanced fields auto-save (Server Settings tab). scheduleAdvancedSave()
// debounces edits the same way the Tools tab debounces toggle saves
// (scheduleSave), so tabbing through several fields coalesces into one save
// cycle and one toast.
let advancedSaveTimer = null;
let _advSaving = false;
function scheduleAdvancedSave() {
  clearTimeout(advancedSaveTimer);
  advancedSaveTimer = setTimeout(saveAdvancedSettings, 800);
}

async function saveAdvancedSettings() {
  // Re-entrancy guard: if a save is already in flight, don't run a second
  // one concurrently (it would race the post-save reload's input refresh).
  // Re-arm the debounce so any edit made during the in-flight save still
  // gets saved once it completes.
  if (_advSaving) { scheduleAdvancedSave(); return; }
  if (Object.keys(_advancedDirty).length === 0) return;
  _advSaving = true;
  const failures = [];
  let anySaved = false;
  let needsRestart = false;
  try {
    // One request per setting: the server refuses a request as a whole, so a bad
    // value would take the others down with it. It also refuses to save app
    // options and other settings in one request.
    for (const [name, value] of Object.entries(_advancedDirty)) {
      // Changed or emptied again while the settings before it were saved.
      if (_advancedDirty[name] !== value) continue;
      const failure = await postAdvancedSetting(name, value);
      if (failure) {
        failures.push(failure);
        continue;
      }
      anySaved = true;
      const field = _advancedFields.find(f => f.field === name);
      if (field.restart_required) needsRestart = true;
      const input = document.querySelector(`[data-adv-field="${name}"]`);
      if (_advancedDirty[name] === value) {
        delete _advancedDirty[name];
      } else if (!(name in _advancedDirty) && input.value === String(field.value)) {
        // Emptied during the save, which put the value before it back.
        input.value = value;
      }
      field.value = value;
    }
  } catch (err) {
    failures.push(t('errors.network', {message: String(err)}, 'Network error: ' + String(err)));
  }
  try {
    if (needsRestart) markRestartRequired();
    if (failures.length) {
      showToast(failures.join(' '), {isError: true});
    } else {
      // The toast names the restart too, so the requirement is never silent.
      showToast(needsRestart
        ? t('status.saved_restart', {}, 'Saved. Restart required.')
        : t('status.saved', {}, 'Saved.'));
    }
    // Refresh display so origins update (default -> file, etc.) — but ONLY
    // when it is safe to rebuild the panel. Skip the reload while either (a) an
    // edit is still pending in _advancedDirty (e.g. arrived during the
    // in-flight POST — its re-armed save reloads later), or (b) the user is in
    // an advanced field. A later save reloads once safe.
    if (anySaved && Object.keys(_advancedDirty).length === 0 && !editingAdvancedField()) {
      // A failed load shows its error in the first section; this toast is for an
      // error while drawing.
      try {
        await loadAdvancedSettings();
      } catch (reloadErr) {
        console.error('post-save reload failed:', reloadErr);
        showToast(t('status.saved_reload_failed', {}, 'Saved (reload failed; refresh to verify).'));
      }
    }
  } finally {
    _advSaving = false;
  }
}

// Returns the message of a failed save, or null when it worked. A refused value
// is dropped and the field shows what the server holds. A save that may have
// landed stays pending, so the next one sends it again.
async function postAdvancedSetting(name, value) {
  const resp = await fetch('./api/settings/advanced', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({[name]: value}),
  });
  if (resp.ok) return null;
  let error;
  try {
    ({error} = await resp.json());
  } catch (parseErr) {
    console.error('saveAdvancedSettings JSON parse failed:', parseErr);
    return t(
      'errors.save_failed_non_json',
      {status: resp.status},
      `Save failed (HTTP ${resp.status}, non-JSON body)`
    );
  }
  // CONNECTION_FAILED also covers a lost answer from the Supervisor.
  if (error?.code !== 'CONNECTION_FAILED' && _advancedDirty[name] === value) {
    delete _advancedDirty[name];
    await showHeldValue(name, value);
  }
  return error?.message || (typeof error === 'string' && error)
    || t('errors.save_failed', {}, 'Save failed');
}

// Puts the server's value back into a field after ``refused`` was, unless the
// user has changed the field again. An earlier save whose answer was lost may have
// landed, so the server is asked; if that fails, the last known value stands in.
async function showHeldValue(name, refused) {
  const {data} = await fetchAdvancedSettings();
  const field = _advancedFields.find(f => f.field === name);
  // With warnings, app options are the ones from the last start.
  const held = !data?.warnings && data?.fields?.find(f => f.field === name);
  if (held) field.value = held.value;
  const input = document.querySelector(`[data-adv-field="${name}"]`);
  const retyping = input === document.activeElement
    && input.type !== 'checkbox' && input.value !== advancedText(name, refused);
  if (!(name in _advancedDirty) && !retyping) showAdvancedValue(name, field.value);
}

loadFeatureFlags();
loadAdvancedSettings();
loadTools();
loadFsCustomPaths();

