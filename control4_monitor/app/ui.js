'use strict';
const $ = id => document.getElementById(id);
const time = ts => ts ? new Date(ts * 1000).toLocaleString() : 'Never';
let paused = false, refreshing = false, names = {}, devices = [], editing = null, removing = null;
function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}
async function request(path, payload) {
  const options = payload === undefined ? {cache: 'no-store'} : {
    method: 'POST', headers: {'Content-Type': 'application/json', 'X-Control4-Monitor': '1'},
    body: JSON.stringify(payload)
  };
  const response = await fetch(path, options);
  const value = await response.json();
  if (!response.ok) throw Error(value.error || 'Request failed: HTTP ' + response.status);
  return value;
}
function pair(dl, label, value) { dl.append(el('dt', label), el('dd', value)); }
function button(text, action, cls = 'secondary') {
  const node = el('button', text, cls); node.addEventListener('click', action); return node;
}
function editDevice(device = null) {
  editing = device?.id || null;
  $('deviceDialogTitle').textContent = editing ? 'Edit device' : 'Add device';
  $('deviceName').value = device?.name || '';
  $('deviceHost').value = device?.host || '';
  $('deviceKind').value = device?.kind || 'controller';
  $('devicePorts').value = device?.tcp_ports || '';
  $('devicePing').checked = device?.ping ?? true;
  $('deviceError').textContent = '';
  $('deviceDialog').showModal();
}
async function saveIncident(id) {
  try { await request('api/capture', {device: id}); await refresh(); }
  catch (error) { $('error').textContent = error.message; }
}
async function refresh() {
  if (paused || refreshing) return;
  refreshing = true;
  try {
    const [status, config, incidents] = await Promise.all([
      request('api/status'), request('api/devices'), request('api/incidents')
    ]);
    devices = config.devices;
    names = Object.fromEntries(devices.map(d => [d.id, d.name]));
    $('service').textContent = `Buffer: ${status.retention_minutes} minutes · Syslog: ${status.syslog} · MQTT: ${status.mqtt} · Last check: ${time(status.last_cycle)}`;
    $('deviceHeading').textContent = `Monitored devices (${status.devices.length})`;
    $('healthSummary').textContent = `${status.devices.filter(d => d.state === 'healthy').length} healthy · ${status.devices.filter(d => ['degraded','unreachable'].includes(d.state)).length} with connection problems`;
    $('devices').replaceChildren();
    if (!status.devices.length) $('devices').append(el('p', 'Use “Find devices” or “Add device” to get started.', 'muted'));
    for (const d of status.devices) {
      const card = el('article', undefined, 'card');
      card.append(el('h3', d.name), el('small', `${d.host} · ${d.kind}`), el('br'), el('span', d.state, 'badge ' + d.state));
      const dl = el('dl');
      pair(dl, 'Last check', time(d.last_sample)); pair(dl, 'Last device log', time(d.last_syslog));
      if (d.checks?.ping) pair(dl, 'Ping', d.checks.ping.ok ? d.checks.ping.ms + ' ms' : d.checks.ping.error);
      for (const [port, result] of Object.entries(d.checks?.tcp || {})) pair(dl, 'TCP ' + port, result.ok ? `Open (${result.ms} ms)` : result.error);
      card.append(dl);
      const actions = el('div', undefined, 'actions');
      actions.append(button('Save incident', () => saveIncident(d.id)), button('Edit', () => editDevice(devices.find(x => x.id === d.id))), button('Remove', () => {
        removing = d.id; $('removeText').textContent = `Stop monitoring ${d.name}?`; $('removeDialog').showModal();
      }, 'secondary danger'));
      card.append(actions); $('devices').append(card);
    }
    const selected = $('filter').value;
    $('filter').replaceChildren(el('option', 'All devices'));
    $('filter').firstChild.value = '';
    for (const d of devices) { const option = el('option', d.name); option.value = d.id; $('filter').append(option); }
    if (devices.some(d => d.id === selected)) $('filter').value = selected;
    $('incidents').replaceChildren();
    if (!incidents.length) $('incidents').append(el('p', 'No incidents recorded.', 'muted'));
    for (const incident of incidents) {
      const row = el('div', undefined, 'card'); row.style.marginBottom = '10px';
      const outcome = incident.trigger === 'manual' ? 'Manual capture' : incident.trigger === 'syslog' ? 'Error log capture' : incident.recovered_at ? 'Recovered ' + time(incident.recovered_at) : 'Recovery not yet observed';
      const capture = incident.capture_until > Date.now()/1000 ? 'Capture active' : 'Capture saved';
      row.append(el('strong', (names[incident.device] || incident.device) + ' · ' + time(incident.ts)),
        el('p', `${incident.reason} · ${outcome} · ${capture}${incident.truncated ? ' · Size limit reached; oldest evidence removed' : ''}`));
      const link = el('a', 'Download incident'); link.href = 'api/export?incident=' + incident.id;
      row.append(link); $('incidents').append(row);
    }
    const records = await request('api/records?device=' + encodeURIComponent($('filter').value));
    $('records').replaceChildren();
    for (const r of records) {
      const tr = el('tr'); tr.append(el('td', time(r.ts)), el('td', names[r.device] || r.device), el('td', r.kind),
        el('td', r.kind === 'syslog' ? r.payload.message : JSON.stringify(r.payload), 'message'));
      $('records').append(tr);
    }
    $('error').textContent = '';
  } catch (error) { $('error').textContent = error.message + ' — displayed measurements may be stale.'; }
  finally { refreshing = false; }
}
$('addDevice').addEventListener('click', () => editDevice());
$('cancelDevice').addEventListener('click', () => $('deviceDialog').close());
$('deviceForm').addEventListener('submit', async event => {
  event.preventDefault(); $('saveDevice').disabled = true; $('deviceError').textContent = '';
  const device = {name: $('deviceName').value.trim(), host: $('deviceHost').value.trim(),
    kind: $('deviceKind').value, tcp_ports: $('devicePorts').value, ping: $('devicePing').checked};
  try {
    await request('api/devices', {action: editing ? 'edit' : 'add', id: editing, device});
    $('deviceDialog').close(); paused = false; $('pause').textContent = 'Pause updates'; await refresh();
  } catch (error) { $('deviceError').textContent = error.message; }
  finally { $('saveDevice').disabled = false; }
});
$('cancelRemove').addEventListener('click', () => $('removeDialog').close());
$('confirmRemove').addEventListener('click', async () => {
  try { await request('api/devices', {action: 'remove', id: removing}); $('removeDialog').close(); paused = false; $('pause').textContent = 'Pause updates'; await refresh(); }
  catch (error) { $('error').textContent = error.message; }
});
$('discover').addEventListener('click', async () => {
  $('discover').disabled = true; $('discoveryPanel').hidden = false;
  $('discoveryResults').replaceChildren(); $('discoveryNotice').textContent = 'Searching your network for Control4 controllers and screens…';
  try {
    const result = await request('api/discover', {});
    $('discoveryNotice').textContent = `${result.devices.length} devices found. ${result.notice}`;
    for (const d of result.devices) {
      const row = el('div', undefined, 'card'); row.append(el('strong', d.model || d.name), el('p', `${d.host} · ${d.kind} · ${d.name}`));
      if (d.already_added) row.append(el('small', 'Already monitored'));
      else row.append(button('Add this device', () => editDevice(d)));
      $('discoveryResults').append(row);
    }
  } catch (error) { $('discoveryNotice').textContent = error.message; }
  finally { $('discover').disabled = false; }
});
$('filter').addEventListener('change', refresh);
$('pause').addEventListener('click', () => { paused = !paused; $('pause').textContent = paused ? 'Resume updates' : 'Pause updates'; if (!paused) refresh(); });
refresh(); setInterval(refresh, 10000);
