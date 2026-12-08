/* ConnectionDoctor admin console.
 *
 * No cookies, no server session, no third-party origins. The admin token lives in sessionStorage and
 * is sent as a Bearer header, which is the only reason this file exists: the CSP forbids inline
 * script, so the page can carry no behaviour of its own.
 *
 * Two rules the UI follows, because the instrument must not overstate:
 *   - a value the server did not report renders as `unobserved`, never as 0 or "ok";
 *   - a refusal shows the server's own `code`, so a 403 and a 409 are not collapsed into "error".
 */
'use strict';

const TOKEN_KEY = 'cd_admin_token';
const el = (id) => document.getElementById(id);

function token() {
  return sessionStorage.getItem(TOKEN_KEY) || '';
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

function setStatus(message, isError) {
  const node = el('status');
  node.textContent = message || '';
  node.className = isError ? 'status error' : 'status';
}

function cell(row, value) {
  const td = document.createElement('td');
  /* A value may be a node. It never carries HTML: everything is built with createElement and
     textContent, so a device label cannot become markup. */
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

function table(container, columns, rows, emptyText) {
  container.textContent = '';
  if (!rows.length) {
    const p = document.createElement('p');
    p.className = 'empty';
    p.textContent = emptyText;
    container.appendChild(p);
    return;
  }
  const table_ = document.createElement('table');
  const head = document.createElement('tr');
  columns.forEach((name) => {
    const th = document.createElement('th');
    th.textContent = name;
    head.appendChild(th);
  });
  table_.appendChild(head);
  rows.forEach((values) => {
    const tr = document.createElement('tr');
    values.forEach((value) => cell(tr, value));
    table_.appendChild(tr);
  });
  container.appendChild(table_);
}

/* -- overview ------------------------------------------------------------- */
async function loadOverview() {
  const [status, grants] = await Promise.all([api('/api/admin/status'), api('/api/admin/grants')]);
  el('admission-state').textContent = status.state || 'unobserved';
  el('admission-grant').textContent = status.grant
    ? status.grant.grant_id + ' (' + status.grant.remaining_s + ' s left)'
    : 'no grant';
  el('admission-sessions').textContent = String(status.active_sessions);
  el('admission-pending').textContent = String(status.pending_requests);
  const history = grants.history || [];
  table(
    el('grant-history'),
    ['grant', 'sessions', 'first', 'last'],
    history.map((g) => [g.grant_id, g.sessions, g.first_started_at, g.last_started_at]),
    'No grant has produced a session yet.'
  );
}

/* -- arming ---------------------------------------------------------------
 * The window is the only thing that lets the instrument measure, and it must be openable from here:
 * the CLI route needs a bootstrap token the server keeps as a hash, so a page is the difference between
 * working and not working.
 */
async function loadModes() {
  const body = await api('/api/admin/modes');
  const host = el('arm-modes');
  host.textContent = '';
  (body.modes || []).forEach((mode) => {
    const label = document.createElement('label');
    label.className = mode.implemented ? 'mode' : 'mode unimplemented';

    const box = document.createElement('input');
    box.type = 'checkbox';
    box.value = mode.name;
    box.id = 'mode-' + mode.name;
    box.checked = mode.implemented;
    /* An unimplemented mode stays selectable but is not selected by default, and it says what it is. */
    label.appendChild(box);

    const text = document.createElement('span');
    text.textContent = mode.name;
    label.appendChild(text);

    if (!mode.implemented) {
      const why = document.createElement('span');
      why.className = 'reason';
      why.textContent = mode.note;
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

async function arm() {
  const modes = selectedModes();
  if (!modes.length) {
    setArm('select at least one mode; a window with no modes cannot measure anything', true);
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
    setArm('armed ' + body.grant.grant_id + ' for ' + body.grant.ttl_s + ' s, modes ' +
      (modes.join(', ')), false);
  } catch (err) {
    setArm('arm refused: ' + err.code + ' (' + err.message + ')', true);
  }
  await loadOverview();
}

async function disarmConfirm() {
  try {
    await api('/api/admin/disarm', { method: 'POST', body: {} });
    setArm('disarmed: no window is open, so nothing will be measured', false);
  } catch (err) {
    setArm('disarm refused: ' + err.code + ' (' + err.message + ')', true);
  }
  await loadOverview();
}

function setArm(message, isError) {
  const node = el('arm-result');
  node.textContent = message || '';
  node.className = isError ? 'status error' : 'status';
}

/* -- requests ------------------------------------------------------------- */
async function loadRequests() {
  const body = await api('/api/admin/requests');
  const rows = body.requests || [];
  table(
    el('requests'),
    ['id', 'device', 'modes', 'duration', 'bytes', 'state', ''],
    rows.map((r) => [r.request_id, r.device_label, (r.modes || []).join(','), r.duration_s,
      r.bytes_estimate, r.state,
      actions([
        button('approve', { 'data-request': r.request_id, 'data-action': 'approve',
          'aria-label': 'approve request ' + r.request_id }),
        button('deny', { 'data-request': r.request_id, 'data-action': 'deny',
          'aria-label': 'deny request ' + r.request_id }),
      ])]),
    'No session requests are pending.'
  );
}

async function decide(requestId, action) {
  try {
    await api('/api/admin/requests/' + encodeURIComponent(requestId) + '/' + action,
      { method: 'POST', body: {} });
    setStatus(action + ' accepted for ' + requestId, false);
  } catch (err) {
    setStatus(action + ' refused: ' + err.code + ' (' + err.message + ')', true);
  }
  await refresh();
}

/* -- clients -------------------------------------------------------------- */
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
    'No client tokens exist.'
  );
}

async function createClient() {
  const label = el('new-label').value.trim();
  const scope = el('new-scope').value;
  if (!label) {
    setStatus('a label is required', true);
    return;
  }
  try {
    const body = await api('/api/admin/clients', { method: 'POST', body: { label, scope } });
    /* Shown once, and only here: the server stores a hash, so it cannot be recovered later. */
    el('new-token').textContent = body.token;
    el('new-token-wrap').hidden = false;
    setStatus('created ' + label + ' — copy the token now, it is not recoverable', false);
  } catch (err) {
    setStatus('create refused: ' + err.code + ' (' + err.message + ')', true);
  }
  await loadClients();
}

async function clientAction(clientId, action) {
  try {
    if (action === 'delete') {
      await api('/api/admin/clients/' + clientId, { method: 'DELETE' });
    } else {
      await api('/api/admin/clients/' + clientId + '/' + action, { method: 'POST', body: {} });
    }
    setStatus(action + ' applied to client ' + clientId, false);
  } catch (err) {
    setStatus(action + ' refused: ' + err.code + ' (' + err.message + ')', true);
  }
  await loadClients();
}

/* -- sessions + per-mode dashboard ---------------------------------------- */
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
    'No sessions have been recorded.'
  );
}

async function loadDashboard(sessionId) {
  const body = await api('/api/admin/sessions/' + sessionId + '/dashboard');
  const host = el('dashboard');
  host.textContent = '';

  const summary = document.createElement('p');
  summary.className = 'muted';
  summary.textContent = 'measured: ' + (body.modes_measured.join(', ') || 'none') +
    ' | not measured: ' + (body.modes_not_measured.map((m) => m.mode).join(', ') || 'none');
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
      line.className = 'family';
      line.textContent = family + ': rx ' + show(row.rx) +
        ' | not arrived ' + show(row.not_arrived) +
        ' | jitter ' + show(row.jitter_p50_ms) +
        ' | max gap ' + show(row.max_gap_ms);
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
  const host = el('report');
  host.textContent = 'loading…';
  el('report-csv').hidden = true;
  try {
    /* Plain fetch, not api(): this endpoint returns markdown with a download disposition, and a JSON
       helper would call that "not JSON" and lose the document. */
    const headers = {};
    if (token()) headers.Authorization = 'Bearer ' + token();
    const response = await fetch('/api/admin/sessions/' + sessionId + '/stall-timeline', { headers });
    if (!response.ok) {
      host.textContent = 'report unavailable: HTTP ' + response.status;
      return;
    }
    host.textContent = await response.text();
    el('report-csv').hidden = false;
    el('report-csv').setAttribute('data-session', sessionId);
    el('report-caption').textContent = 'session ' + sessionId;
  } catch (err) {
    host.textContent = 'report unavailable: ' + err.message;
  }
}

async function downloadCsv(sessionId) {
  const headers = {};
  if (token()) headers.Authorization = 'Bearer ' + token();
  const response = await fetch('/api/admin/sessions/' + sessionId + '/export.csv', { headers });
  if (!response.ok) {
    setStatus('csv unavailable: HTTP ' + response.status, true);
    return;
  }
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = 'session-' + sessionId + '.csv';
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  URL.revokeObjectURL(url);
}

function show(value) {
  return value === null || value === undefined ? 'unobserved' : String(value);
}

/* -- retention ------------------------------------------------------------ */
function bytes(value) {
  if (value === null || value === undefined) return 'unobserved';
  const units = ['B', 'KiB', 'MiB', 'GiB'];
  let index = 0;
  let size = Number(value);
  while (size >= 1024 && index < units.length - 1) {
    size /= 1024;
    index += 1;
  }
  return size.toFixed(index === 0 ? 0 : 1) + ' ' + units[index];
}

async function loadRetention() {
  const body = await api('/api/admin/retention');
  el('ret-live').textContent = bytes(body.size.live_bytes);
  el('ret-cap').textContent = bytes(body.size.cap_bytes);
  el('ret-over').textContent = body.size.over_by_bytes
    ? bytes(body.size.over_by_bytes)
    : 'not over';
  el('ret-age').textContent = String(body.age.sessions);
  const usage = body.usage || {};
  el('ret-result').textContent =
    'stored: ' + (usage.sessions || 0) + ' session(s), ' + (usage.buckets || 0) + ' bucket row(s), ' +
    (usage.gaps || 0) + ' gap(s), ' + (usage.audit_rows || 0) + ' audit row(s). ' +
    'This preview deleted nothing.';
}

async function prune() {
  const confirm = el('ret-confirm').value.trim();
  try {
    const body = await api('/api/admin/retention/prune', {
      method: 'POST',
      body: { confirm },
    });
    el('ret-result').textContent =
      'pruned ' + body.deleted_sessions + ' session(s) (' + body.deleted_by_age + ' by age, ' +
      body.deleted_by_size + ' by size); live data now ' + bytes(body.live_bytes_after) +
      (body.under_cap ? '' : ' — still over the cap, because active sessions cannot be pruned');
  } catch (err) {
    el('ret-result').textContent = 'prune refused: ' + err.code + ' (' + err.message + ')';
  }
  await loadRetention();
}

/* -- audit ---------------------------------------------------------------- */
async function loadAudit() {
  const body = await api('/api/admin/audit?limit=200');
  const rows = body.audit || [];
  table(
    el('audit'),
    ['when', 'actor', 'action', 'target', 'outcome'],
    rows.map((r) => [r.ts_iso, r.actor, r.action, r.target, r.outcome]),
    'The audit trail is empty.'
  );
}

/* -- wiring --------------------------------------------------------------- */
async function refresh() {
  if (!token()) {
    setStatus('Enter an admin token to load anything. This page holds no data on its own.', true);
    return;
  }
  try {
    await loadOverview();
    await loadModes();
    await loadRequests();
    await loadClients();
    await loadSessions();
    await loadRetention();
    await loadAudit();
    setStatus('loaded', false);
  } catch (err) {
    setStatus('refused: ' + err.code + ' (' + err.message + ')', true);
  }
}

function saveToken() {
  const value = el('token').value.trim();
  if (value) sessionStorage.setItem(TOKEN_KEY, value);
  else sessionStorage.removeItem(TOKEN_KEY);
  refresh();
}

document.addEventListener('DOMContentLoaded', () => {
  el('token').value = token();
  el('save-token').addEventListener('click', saveToken);
  el('forget-token').addEventListener('click', () => {
    sessionStorage.removeItem(TOKEN_KEY);
    el('token').value = '';
    el('new-token-wrap').hidden = true;
    setStatus('token forgotten', false);
  });
  el('refresh').addEventListener('click', refresh);
  el('create-client').addEventListener('click', createClient);
  el('ret-prune').addEventListener('click', prune);
  el('sessions').addEventListener('click', (event) => {
    const id = event.target.getAttribute('data-session');
    const action = event.target.getAttribute('data-action');
    if (action === 'report' && id) loadReport(id);
    else if (id) loadDashboard(id);
  });
  el('arm').addEventListener('click', arm);
  el('disarm').addEventListener('click', disarmConfirm);
  el('report-csv').addEventListener('click', (event) => {
    const id = event.target.getAttribute('data-session');
    if (id) downloadCsv(id);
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
  refresh();
});
