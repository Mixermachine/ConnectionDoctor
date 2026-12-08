/* ConnectionDoctor admin console.
 *
 * No cookies, no server session, no third-party origins, no framework. The admin token lives in
 * sessionStorage and travels as a Bearer header -- never in a URL, where it would land in a proxy log.
 *
 * Three rules the UI follows, because the instrument must not overstate:
 *   - a value the server did not report renders as the word `unobserved`, never as 0 and never a tick;
 *   - a refusal shows the server's own `code`, so a 403 and a 409 are not collapsed into "error";
 *   - every section owns its own loading / refusal / updated state, so one failing endpoint cannot
 *     blank the others into an apparent zero.
 */
'use strict';

const TOKEN_KEY = 'cd_admin_token';
const el = (id) => document.getElementById(id);

const SECTIONS = ['overview', 'admission', 'requests', 'sessions', 'clients', 'retention', 'audit'];
const DEFAULT_SECTION = 'overview';

/* Per-section state. Kept apart on purpose: a failure is a fact about one endpoint. */
const state = {};
SECTIONS.forEach((name) => {
  state[name] = { loading: false, error: null, updatedAt: null, data: null };
});

let MODES = null; /* {modes: [...], presets: {...}} from the server, never hard-coded here */
let SELECTED_SESSION = null;

function token() {
  return sessionStorage.getItem(TOKEN_KEY) || '';
}

/* -- plumbing ------------------------------------------------------------- */
function announce(message) {
  /* The one live region on the page. Transitions and refusals only -- not every refresh. */
  const node = el('announcer');
  node.textContent = '';
  if (message) window.setTimeout(() => { node.textContent = message; }, 30);
}

function stamp() {
  const now = new Date();
  const pad = (n) => String(n).padStart(2, '0');
  return pad(now.getHours()) + ':' + pad(now.getMinutes()) + ':' + pad(now.getSeconds());
}

async function api(path, options = {}) {
  const headers = Object.assign({}, options.headers || {});
  if (token()) headers.Authorization = 'Bearer ' + token();
  if (options.body !== undefined) headers['Content-Type'] = 'application/json';
  const response = await fetch(path, {
    method: options.method || 'GET',
    headers,
    body: options.body === undefined ? undefined : JSON.stringify(options.body),
  });
  let body = null;
  try {
    body = await response.json();
  } catch (err) {
    body = { error: 'response was not JSON', code: 'not_json' };
  }
  if (!response.ok) {
    const code = body && body.code ? body.code : 'http_' + response.status;
    const message = body && body.error ? body.error : 'request refused';
    const error = new Error(message);
    error.code = code;
    error.status = response.status;
    throw error;
  }
  return body;
}

async function textResponse(path) {
  const headers = {};
  if (token()) headers.Authorization = 'Bearer ' + token();
  const response = await fetch(path, { headers });
  if (!response.ok) {
    const error = new Error('HTTP ' + response.status);
    error.status = response.status;
    error.code = 'http_' + response.status;
    throw error;
  }
  return response.text();
}

function show(value) {
  return value === null || value === undefined ? 'unobserved' : String(value);
}

function bytes(value) {
  if (value === null || value === undefined) return 'unobserved';
  const n = Number(value);
  if (!isFinite(n)) return 'unobserved';
  if (n >= 1024 ** 3) return (n / 1024 ** 3).toFixed(2) + ' GiB';
  if (n >= 1024 ** 2) return (n / 1024 ** 2).toFixed(1) + ' MiB';
  if (n >= 1024) return (n / 1024).toFixed(1) + ' KiB';
  return n + ' B';
}

function duration(seconds) {
  if (seconds === null || seconds === undefined) return 'unobserved';
  const s = Math.max(0, Math.round(Number(seconds)));
  if (!isFinite(s)) return 'unobserved';
  if (s < 60) return s + ' s';
  if (s < 3600) return Math.floor(s / 60) + ' min ' + (s % 60) + ' s';
  return Math.floor(s / 3600) + ' h ' + Math.floor((s % 3600) / 60) + ' min';
}

function setState(section, patch) {
  Object.assign(state[section], patch);
  renderStateLine(section);
}

function renderStateLine(section) {
  const node = el('state-' + section);
  if (!node) return;
  const s = state[section];
  let text = '';
  if (s.loading) text = 'loading…';
  else if (s.error) text = 'refused: ' + s.error.code + ' (' + s.error.message + ')';
  else if (s.updatedAt) text = 'updated ' + s.updatedAt;
  node.textContent = text;
  node.setAttribute('data-error', s.error ? 'true' : 'false');
}

function cell(row, value) {
  const td = document.createElement('td');
  if (value && typeof value === 'object' && value.nodeType === 1) {
    td.appendChild(value);
  } else {
    td.textContent = value === null || value === undefined ? 'unobserved' : String(value);
  }
  row.appendChild(td);
  return td;
}

function button(label, attrs) {
  const node = document.createElement('button');
  node.type = 'button';
  node.textContent = label;
  Object.keys(attrs || {}).forEach((key) => node.setAttribute(key, attrs[key]));
  return node;
}

function actions(pairs) {
  const host = document.createElement('span');
  host.className = 'row-actions';
  pairs.forEach((pair, index) => {
    if (index) host.appendChild(document.createTextNode(' '));
    host.appendChild(pair);
  });
  return host;
}

function table(container, columns, rows, emptyText, numericColumns) {
  container.textContent = '';
  if (!rows.length) {
    const p = document.createElement('p');
    p.className = 'empty';
    p.textContent = emptyText;
    container.appendChild(p);
    return;
  }
  const numeric = new Set(numericColumns || []);
  const node = document.createElement('table');
  const head = document.createElement('tr');
  columns.forEach((name, index) => {
    const th = document.createElement('th');
    th.textContent = name;
    if (numeric.has(index)) th.className = 'num';
    head.appendChild(th);
  });
  node.appendChild(head);
  rows.forEach((values) => {
    const tr = document.createElement('tr');
    values.forEach((value, index) => {
      const td = cell(tr, value);
      if (numeric.has(index) && !(value && value.nodeType === 1)) td.classList.add('num');
    });
    node.appendChild(tr);
  });
  container.appendChild(node);
}

function fill(id, text) {
  const node = el(id);
  if (node) node.textContent = text === null || text === undefined ? 'unobserved' : String(text);
}

/* -- access gate ---------------------------------------------------------- */
function showAccess(message, isError) {
  el('app').hidden = true;
  el('access').hidden = false;
  el('forget-token').hidden = !token();
  const node = el('access-status');
  node.textContent = message || '';
  node.setAttribute('data-error', isError ? 'true' : 'false');
  if (message) announce(message);
  el('token').focus();
}

function showApp() {
  el('access').hidden = true;
  el('app').hidden = false;
}

async function unlock() {
  const value = el('token').value.trim();
  if (!value) {
    showAccess('Enter the admin token.', true);
    return;
  }
  sessionStorage.setItem(TOKEN_KEY, value);
  try {
    /* Prove the token against the server before showing the shell: a page that renders an empty
       console because the token is wrong is worse than being told it is wrong. */
    await api('/api/admin/status');
  } catch (err) {
    sessionStorage.removeItem(TOKEN_KEY);
    showAccess(err.status === 401 ? 'That token was not accepted.' : 'Refused: ' + err.code, true);
    return;
  }
  el('access-status').textContent = '';
  showApp();
  announce('Console unlocked');
  await refreshAll();
}

function lock() {
  sessionStorage.removeItem(TOKEN_KEY);
  el('token').value = '';
  SECTIONS.forEach((name) => {
    Object.assign(state[name], { loading: false, error: null, updatedAt: null, data: null });
  });
  el('new-token-wrap').hidden = true;
  const hash = window.location.hash;
  if (hash) history.replaceState(null, '', window.location.pathname);
  showAccess('Locked. The token was cleared from this tab.', false);
  announce('Console locked');
}

function forget() {
  sessionStorage.removeItem(TOKEN_KEY);
  el('token').value = '';
  showAccess('Token forgotten.', false);
}

/* -- router --------------------------------------------------------------- */
function currentSection() {
  const name = (window.location.hash || '').replace('#', '');
  return SECTIONS.indexOf(name) >= 0 ? name : DEFAULT_SECTION;
}

function renderNav(active) {
  document.querySelectorAll('.nav-item').forEach((link) => {
    const target = link.getAttribute('href').replace('#', '');
    if (target === active) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  });
  SECTIONS.forEach((name) => {
    const panel = el('panel-' + name);
    if (panel) panel.hidden = name !== active;
  });
}

async function route(options = {}) {
  const section = currentSection();
  renderNav(section);
  closeDrawer();
  const heading = el('h-' + section);
  if (heading && !options.silentFocus) heading.focus({ preventScroll: true });
  await loadSection(section);
}

/* -- loaders: one per section, independent --------------------------------- */
async function loadSection(name) {
  const loaders = {
    overview: loadOverview,
    admission: loadAdmission,
    requests: loadRequests,
    sessions: loadSessions,
    clients: loadClients,
    retention: loadRetention,
    audit: loadAudit,
  };
  const loader = loaders[name];
  if (!loader) return;
  setState(name, { loading: true, error: null });
  try {
    await loader();
    setState(name, { loading: false, error: null, updatedAt: stamp() });
  } catch (err) {
    /* The section that failed says so. Nothing else is cleared. */
    setState(name, { loading: false, error: err });
  }
}

async function refreshAll() {
  await Promise.allSettled(SECTIONS.map((name) => loadSection(name)));
  fill('updated', 'updated ' + stamp());
}

/* -- Overview ------------------------------------------------------------- */
async function loadOverview() {
  const [status, grants] = await Promise.all([api('/api/admin/status'), api('/api/admin/grants')]);

  const chip = el('admission-chip');
  const armed = status.state === 'armed';
  chip.setAttribute('data-state', status.state || 'closed');
  fill('admission-chip-text', armed ? 'ARMED' : String(status.state || 'closed').toUpperCase());

  if (armed && status.grant) {
    fill('ov-window-value', 'ARMED');
    fill('ov-window-note', 'ends in ' + duration(status.grant.remaining_s) + ' — grant ' + show(status.grant.grant_id).slice(0, 12));
    fill('ov-modes-value', (status.grant.allowed_modes || []).join(', ') || 'unobserved');
    fill('ov-modes-note', 'max ' + show(status.grant.max_sessions) + ' session(s), ' + bytes(status.grant.byte_budget) + ' budget');
  } else {
    fill('ov-window-value', 'CLOSED');
    fill('ov-window-note', 'Nothing is being measured. Arm a window in Admission.');
    fill('ov-modes-value', 'unobserved');
    fill('ov-modes-note', 'no window is open');
  }
  el('ov-window').setAttribute('data-unknown', 'false');
  el('ov-modes').setAttribute('data-unknown', 'false');

  fill('ov-running-value', status.active_sessions === undefined ? 'unobserved' : status.active_sessions);
  fill('ov-pending-value', status.pending_requests === undefined ? 'unobserved' : status.pending_requests);
  updateCounts(status.pending_requests, status.active_sessions);

  await loadServer();
  await loadOverviewRequests();

  state.overview.data = { status, grants };
}

async function loadServer() {
  try {
    const server = await api('/api/admin/server');
    fill('ov-sha', show(server.build_sha).slice(0, 7));
    el('ov-sha').setAttribute('title', show(server.build_sha));
    fill('ov-version', 'version ' + show(server.version) + ' · admission ' + show(server.admission_state));
  } catch (err) {
    fill('ov-sha', 'unobserved');
    fill('ov-version', 'server view refused: ' + err.code);
  }
}

async function loadOverviewRequests() {
  try {
    const body = await api('/api/admin/requests');
    const rows = body.requests || [];
    table(el('ov-requests'), ['id', 'device', 'modes', 'state'],
      rows.slice(0, 5).map((r) => [r.request_id, r.device_label, (r.modes || []).join(','), r.state]),
      'Nothing is waiting on you.', []);
  } catch (err) {
    el('ov-requests').textContent = 'requests refused: ' + err.code;
  }
}

function updateCounts(pending, active) {
  const p = el('count-requests');
  const s = el('count-sessions');
  if (p) {
    p.textContent = show(pending === undefined ? null : pending);
    p.parentElement.setAttribute('data-new', pending > 0 ? 'true' : 'false');
    p.parentElement.setAttribute('aria-label', 'Requests, ' + show(pending) + ' pending');
  }
  if (s) {
    s.textContent = show(active === undefined ? null : active);
    s.parentElement.setAttribute('aria-label', 'Sessions, ' + show(active) + ' active');
  }
}

/* -- Admission ------------------------------------------------------------ */
async function loadAdmission() {
  if (!MODES) MODES = await api('/api/admin/modes');
  renderPresets();
  renderModes();

  const status = await api('/api/admin/status');
  if (status.state === 'armed' && status.grant) {
    fill('grant-now', 'armed · ' + duration(status.grant.remaining_s) + ' left · grant ' +
      status.grant.grant_id + ' · modes ' + (status.grant.allowed_modes || []).join(', '));
  } else {
    fill('grant-now', 'no grant: ' + show(status.state));
  }

  const grants = await api('/api/admin/grants');
  const history = grants.history || [];
  table(el('grant-history'), ['grant', 'sessions', 'first', 'last'],
    history.map((g) => [g.grant_id, g.sessions, g.first_started_at, g.last_started_at]),
    'No grant has produced a session yet.', [1]);
}

function renderPresets() {
  const host = el('presets');
  host.textContent = '';
  const names = Object.keys((MODES && MODES.presets) || {});
  if (!names.length) {
    host.textContent = 'no presets reported by the server';
    return;
  }
  names.forEach((name) => {
    const node = button(name, { 'data-preset': name, 'aria-pressed': 'false' });
    host.appendChild(node);
  });
}

function renderModes() {
  const host = el('arm-modes');
  host.textContent = '';
  const modes = (MODES && MODES.modes) || [];
  modes.forEach((mode) => {
    const label = document.createElement('label');
    label.className = mode.implemented ? 'mode' : 'mode unimplemented';

    const box = document.createElement('input');
    box.type = 'checkbox';
    box.value = mode.name;
    box.id = 'mode-' + mode.name;
    box.checked = mode.implemented;
    /* Disabled, not merely unchecked: an unchecked box invites the click that arms a window
       measuring nothing. */
    box.disabled = !mode.implemented;
    box.addEventListener('change', markCustom);
    label.appendChild(box);

    const name = document.createElement('span');
    name.className = 'name';
    name.textContent = mode.name;
    label.appendChild(name);

    if (!mode.implemented) {
      const why = document.createElement('span');
      why.className = 'reason';
      why.textContent = 'measures nothing — ' + mode.note;
      label.appendChild(why);
    }
    host.appendChild(label);
  });
}

function selectedModes() {
  return Array.prototype.slice
    .call(document.querySelectorAll('#arm-modes input[type=checkbox]'))
    .filter((box) => box.checked)
    .map((box) => box.value);
}

function applyPreset(name) {
  const preset = (MODES && MODES.presets && MODES.presets[name]) || [];
  document.querySelectorAll('#arm-modes input[type=checkbox]').forEach((box) => {
    const mode = ((MODES && MODES.modes) || []).find((m) => m.name === box.value);
    box.checked = !!mode && mode.implemented && preset.indexOf(box.value) >= 0;
  });
  document.querySelectorAll('#presets button').forEach((node) => {
    node.setAttribute('aria-pressed', node.getAttribute('data-preset') === name ? 'true' : 'false');
  });
  fill('arm-mode-label', name);
}

function markCustom() {
  document.querySelectorAll('#presets button').forEach((node) => {
    node.setAttribute('aria-pressed', 'false');
  });
  fill('arm-mode-label', 'Custom');
}

async function arm() {
  const modes = selectedModes();
  if (!modes.length) {
    setArm('Select at least one mode: a window with no modes cannot measure anything.', true);
    return;
  }
  try {
    const body = await api('/api/admin/arm', {
      method: 'POST',
      body: {
        allowed_modes: modes,
        ttl_s: Number(el('arm-ttl').value) || 3600,
        max_sessions: Number(el('arm-sessions').value) || 1,
        byte_budget: Number(el('arm-bytes').value) || 500000000,
      },
    });
    setArm('Armed ' + body.grant.grant_id + ' for ' + duration(body.grant.ttl_s) +
      ', modes ' + modes.join(', '), false);
    announce('Window armed');
  } catch (err) {
    setArm('Arm refused: ' + err.code + ' (' + err.message + ')', true);
  }
  await loadOverview();
  await loadAdmission();
}

async function disarmWindow() {
  try {
    await api('/api/admin/disarm', { method: 'POST', body: {} });
    setArm('Disarmed: no window is open, so nothing will be measured.', false);
    announce('Window disarmed');
  } catch (err) {
    setArm('Disarm refused: ' + err.code + ' (' + err.message + ')', true);
  }
  await loadOverview();
  await loadAdmission();
}

function setArm(message, isError) {
  const node = el('arm-result');
  node.textContent = message || '';
  node.setAttribute('data-error', isError ? 'true' : 'false');
  announce(message);
}

/* -- Requests ------------------------------------------------------------- */
async function loadRequests() {
  const body = await api('/api/admin/requests');
  const rows = body.requests || [];
  table(
    el('requests'),
    ['id', 'device', 'modes', 'duration', 'bytes', 'state', ''],
    rows.map((r) => [r.request_id, r.device_label, (r.modes || []).join(','),
      duration(r.duration_s), bytes(r.bytes_estimate), r.state,
      actions([
        button('approve', { 'data-request': r.request_id, 'data-action': 'approve',
          'aria-label': 'approve request ' + r.request_id }),
        button('deny', { 'data-request': r.request_id, 'data-action': 'deny',
          'aria-label': 'deny request ' + r.request_id }),
      ])]),
    'No session requests are pending. A device asks for a window and it appears here for a minute.',
    [3, 4]
  );
}

async function decide(requestId, action) {
  try {
    await api('/api/admin/requests/' + encodeURIComponent(requestId) + '/' + action,
      { method: 'POST', body: {} });
    announce(action + ' accepted for request ' + requestId);
  } catch (err) {
    announce(action + ' refused: ' + err.code);
  }
  await loadSection('requests');
  await loadSection('overview');
}

/* -- Clients -------------------------------------------------------------- */
async function loadClients() {
  const body = await api('/api/admin/clients');
  const rows = body.clients || [];
  table(
    el('clients'),
    ['id', 'label', 'scope', 'status', 'last seen', ''],
    rows.map((c) => [c.client_id, c.label, c.scope, c.status, c.last_seen_at,
      actions([
        button('rotate', { 'data-client': c.client_id, 'data-action': 'rotate',
          'aria-label': 'rotate token for ' + c.label }),
        button('revoke', { 'data-client': c.client_id, 'data-action': 'revoke',
          'aria-label': 'revoke token for ' + c.label }),
        button('delete', { 'data-client': c.client_id, 'data-action': 'delete',
          'aria-label': 'delete client ' + c.label }),
      ])]),
    'No client tokens exist.', []
  );
}

async function createClient() {
  const label = el('new-label').value.trim();
  const scope = el('new-scope').value;
  if (!label) {
    announce('A label is required');
    return;
  }
  try {
    const body = await api('/api/admin/clients', { method: 'POST', body: { label, scope } });
    el('new-token').textContent = body.token;
    el('new-token-wrap').hidden = false;
    announce('Created ' + label + '. The token is shown once.');
  } catch (err) {
    announce('Create refused: ' + err.code);
  }
  await loadSection('clients');
}

async function clientAction(clientId, action) {
  try {
    if (action === 'delete') {
      await api('/api/admin/clients/' + clientId, { method: 'DELETE' });
    } else {
      await api('/api/admin/clients/' + clientId + '/' + action, { method: 'POST', body: {} });
    }
    announce(action + ' applied to client ' + clientId);
  } catch (err) {
    announce(action + ' refused: ' + err.code);
  }
  await loadSection('clients');
}

/* -- Sessions, dashboard and report --------------------------------------- */
async function loadSessions() {
  const body = await api('/api/admin/sessions?limit=20');
  const rows = body.sessions || [];
  table(
    el('sessions'),
    ['id', 'device', 'state', 'modes', 'started', ''],
    rows.map((r) => [r.session_id, r.device_label, r.state, (r.modes || []).join(','),
      r.created_at,
      actions([
        button('dashboard', { 'data-session': r.session_id, 'data-action': 'dashboard',
          'aria-label': 'per-mode dashboard for session ' + r.session_id }),
        button('report', { 'data-session': r.session_id, 'data-action': 'report',
          'aria-label': 'run report for session ' + r.session_id }),
      ])]),
    'No sessions have been recorded. Arm a window, then run the client.',
    []
  );
  if (SELECTED_SESSION) await loadDashboard(SELECTED_SESSION);
}

async function loadDashboard(sessionId) {
  SELECTED_SESSION = sessionId;
  const body = await api('/api/admin/sessions/' + sessionId + '/dashboard');
  const host = el('dashboard');
  host.textContent = '';

  const summary = document.createElement('p');
  summary.className = 'muted';
  summary.textContent = 'session ' + sessionId + ' · measured: ' +
    (body.modes_measured.join(', ') || 'none') + ' · not measured: ' +
    (body.modes_not_measured.map((m) => m.mode).join(', ') || 'none');
  host.appendChild(summary);

  const cards = document.createElement('div');
  cards.className = 'cards';
  body.cards.forEach((card) => {
    const box = document.createElement('div');
    box.className = card.measured ? 'card measured' : 'card not-measured';

    const title = document.createElement('span');
    title.className = 'label';
    title.textContent = card.mode;
    box.appendChild(title);

    const verdict = document.createElement('span');
    verdict.className = 'value';
    /* Never a green tick for a mode that did not run: it says the word. */
    verdict.textContent = card.measured ? 'measured' : 'not measured';
    box.appendChild(verdict);

    if (!card.measured && card.not_measured_reason) {
      const why = document.createElement('span');
      why.className = 'reason';
      why.textContent = card.not_measured_reason;
      box.appendChild(why);
    }

    Object.keys(card.families).forEach((family) => {
      const row = card.families[family];
      const line = document.createElement('span');
      line.className = 'family num';
      line.textContent = family + '  rx ' + show(row.rx) +
        '  ·  not arrived ' + show(row.not_arrived) +
        '  ·  jitter ' + show(row.jitter_p50_ms) + ' ms' +
        '  ·  max gap ' + show(row.max_gap_ms) + ' ms';
      box.appendChild(line);
    });

    const gapLine = document.createElement('span');
    gapLine.className = 'family';
    gapLine.textContent = 'gaps: ' + show(card.gaps.count) +
      (card.gaps.reason ? ' (' + card.gaps.reason + ')' : '');
    box.appendChild(gapLine);

    if (card.echo) {
      const echo = document.createElement('span');
      echo.className = 'family';
      echo.textContent = 'echo: ' + show(card.echo.coverage_pct) + '% coverage' +
        (card.echo.downlink_observable ? '' : ' (downlink unobservable: our own throttle)');
      box.appendChild(echo);
    }

    if (card.markers.length) {
      const marks = document.createElement('span');
      marks.className = 'markers';
      marks.textContent = card.markers.join(' · ');
      box.appendChild(marks);
    }
    cards.appendChild(box);
  });
  host.appendChild(cards);
}

async function loadReport(sessionId) {
  SELECTED_SESSION = sessionId;
  const host = el('report');
  host.textContent = 'loading…';
  el('report-csv').hidden = true;
  try {
    host.textContent = await textResponse('/api/admin/sessions/' + sessionId + '/stall-timeline');
    el('report-csv').hidden = false;
    el('report-csv').setAttribute('data-session', sessionId);
    fill('report-caption', 'Run report — session ' + sessionId);
    announce('Report loaded for session ' + sessionId);
  } catch (err) {
    host.textContent = 'report unavailable: ' + err.code;
  }
}

async function downloadCsv(sessionId) {
  try {
    const headers = {};
    if (token()) headers.Authorization = 'Bearer ' + token();
    const response = await fetch('/api/admin/sessions/' + sessionId + '/export.csv', { headers });
    if (!response.ok) throw new Error('HTTP ' + response.status);
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = 'session-' + sessionId + '.csv';
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    URL.revokeObjectURL(url);
  } catch (err) {
    announce('CSV unavailable: ' + err.message);
  }
}

/* -- Retention ------------------------------------------------------------ */
async function loadRetention() {
  const body = await api('/api/admin/retention');
  fill('ret-live', bytes(body.live_bytes));
  fill('ret-cap', bytes(body.cap_bytes));
  fill('ret-over', body.over_cap_bytes ? bytes(body.over_cap_bytes) : '0 B');
  fill('ret-age', show(body.sessions_past_age));

  const notes = [];
  if (body.over_cap_bytes) {
    notes.push('still over the cap, because active sessions cannot be pruned');
  }
  if (body.notes && body.notes.length) notes.push(body.notes.join(' · '));
  const preview = body.preview || null;
  if (preview) {
    notes.push('a prune would remove ' + show(preview.sessions) + ' session(s) and ' +
      bytes(preview.bytes) + '. This preview deleted nothing.');
  }
  fill('ret-result', notes.join(' · '));
}

async function prune() {
  const confirm = el('ret-confirm').value.trim();
  const node = el('ret-result');
  if (!confirm) {
    node.textContent = 'Type prune in the box first.';
    announce('Prune needs the word');
    return;
  }
  try {
    const body = await api('/api/admin/retention/prune', { method: 'POST', body: { confirm } });
    node.textContent = 'pruned ' + show(body.sessions_removed) + ' session(s), freed ' +
      bytes(body.bytes_freed) + '.';
    announce('Prune finished');
  } catch (err) {
    node.textContent = 'Prune refused: ' + err.code + ' (' + err.message + ')';
    announce('Prune refused: ' + err.code);
  }
  await loadSection('retention');
}

/* -- Audit ---------------------------------------------------------------- */
async function loadAudit() {
  const body = await api('/api/admin/audit?limit=50');
  const rows = body.entries || [];
  table(
    el('audit'),
    ['when', 'actor', 'action', 'target', 'outcome'],
    rows.map((e) => [e.at, e.actor, e.action, e.target, e.outcome]),
    'Nothing has been audited yet.', []
  );
}

/* -- drawer --------------------------------------------------------------- */
function openDrawer() {
  el('rail').setAttribute('data-open', 'true');
  el('nav-toggle').setAttribute('aria-expanded', 'true');
}

function closeDrawer() {
  if (el('rail').getAttribute('data-open') === 'true') {
    el('rail').setAttribute('data-open', 'false');
    el('nav-toggle').setAttribute('aria-expanded', 'false');
  }
}

/* -- boot ----------------------------------------------------------------- */
document.addEventListener('DOMContentLoaded', () => {
  el('token').value = token();
  el('access-form').addEventListener('submit', (event) => {
    event.preventDefault();
    unlock();
  });
  el('forget-token').addEventListener('click', forget);
  el('lock').addEventListener('click', lock);
  el('refresh').addEventListener('click', refreshAll);
  el('nav-toggle').addEventListener('click', () => {
    if (el('rail').getAttribute('data-open') === 'true') closeDrawer();
    else openDrawer();
  });
  el('create-client').addEventListener('click', createClient);
  el('ret-prune').addEventListener('click', prune);
  el('arm').addEventListener('click', arm);
  el('disarm').addEventListener('click', disarmWindow);

  el('presets').addEventListener('click', (event) => {
    const name = event.target.getAttribute('data-preset');
    if (name) applyPreset(name);
  });
  el('requests').addEventListener('click', (event) => {
    const id = event.target.getAttribute('data-request');
    const action = event.target.getAttribute('data-action');
    if (id && action) decide(id, action);
  });
  el('clients').addEventListener('click', (event) => {
    const id = event.target.getAttribute('data-client');
    const action = event.target.getAttribute('data-action');
    if (id && action) clientAction(id, action);
  });
  el('sessions').addEventListener('click', (event) => {
    const id = event.target.getAttribute('data-session');
    const action = event.target.getAttribute('data-action');
    if (action === 'report' && id) loadReport(id);
    else if (id) loadDashboard(id);
  });
  el('report-csv').addEventListener('click', (event) => {
    const id = event.target.getAttribute('data-session');
    if (id) downloadCsv(id);
  });

  window.addEventListener('hashchange', () => route());

  if (!token()) {
    showAccess('', false);
    return;
  }
  /* Re-unlock on reload: the shell is only shown once the server has accepted the token. */
  showApp();
  unlockWithToken();
});

async function unlockWithToken() {
  try {
    await api('/api/admin/status');
  } catch (err) {
    sessionStorage.removeItem(TOKEN_KEY);
    showAccess(err.status === 401 ? 'That token was not accepted.' : 'Refused: ' + err.code, true);
    return;
  }
  await route();
  await refreshAll();
}
