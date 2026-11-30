'use strict';
const $ = id => document.getElementById(id);
const time = ts => ts ? new Date(ts * 1000).toLocaleString() : 'Never';
let paused = false, refreshing = false, names = {}, devices = [], editing = null, removing = null, detailId = null, deviceStatus = [], notificationStatus = {}, zigbeeStatus = {};
let incidentIds = [], clearingIncidentIds = [];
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
function zigbeeBadge(d) {
  const state = d.zigbee?.state || 'unknown';
  const labels = {working: d.zigbee?.source === 'control4_api' ? 'Running' : 'Activity verified', disabled:'Disabled', brief_fault: 'Checking fault', fault: 'Prolonged fault', unknown: 'Unknown'};
  return el('span', 'Zigbee: ' + labels[state], 'badge ' + ({working:'healthy',fault:'unreachable',brief_fault:'degraded'}[state] || 'unknown'));
}
function button(text, action, cls = 'secondary') {
  const node = el('button', text, cls); node.addEventListener('click', action); return node;
}
function editDevice(device = null) {
  if ($('detailDialog').open) $('detailDialog').close();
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
function showDetails(id) {
  detailId = id;
  renderDetails();
  if (!$('detailDialog').open) $('detailDialog').showModal();
}
function renderDetails() {
  const d = deviceStatus.find(item => item.id === detailId);
  if (!d) { if ($('detailDialog').open) $('detailDialog').close(); return; }
  $('detailTitle').textContent = d.name;
  $('detailAddress').textContent = `${d.host} · ${d.kind === 'screen' ? 'Touchscreen' : d.kind === 'network' ? 'Network reference' : 'Controller'}`;
  $('detailStatus').replaceChildren(el('span', 'Network: ' + d.state, 'badge ' + d.state));
  if (d.kind === 'controller') $('detailStatus').append(zigbeeBadge(d));
  $('detailData').replaceChildren();
  pair($('detailData'), 'Last check', time(d.last_sample));
  if (d.zigbee) {
    pair($('detailData'), 'Zigbee evidence', d.zigbee.description);
    if (d.zigbee.checked_at) pair($('detailData'), 'Live Zigbee check', time(d.zigbee.checked_at));
    if (d.zigbee.channel > 0) pair($('detailData'), 'Zigbee channel', d.zigbee.channel);
    pair($('detailData'), 'Last Zigbee success', time(d.zigbee.last_success));
    pair($('detailData'), 'Last Zigbee fault', time(d.zigbee.last_fault));
  }
  pair($('detailData'), 'Last device log', d.last_syslog ? time(d.last_syslog) : 'No logs received');
  pair($('detailData'), 'SFTP log reader', d.log_reader?.state || 'Not configured');
  pair($('detailData'), 'Control4 logs', d.control4_logs?.state || 'Not connected');
  for (const [path, state] of Object.entries(d.control4_logs?.streams || {}))
    pair($('detailData'), path.split('/').pop(), state.state + (state.last_message ? ' · ' + time(state.last_message) : ''));
  if (d.log_reader?.last_poll) pair($('detailData'), 'Last log poll', time(d.log_reader.last_poll));
  if (d.log_reader?.paths?.length) pair($('detailData'), 'Readable files', d.log_reader.paths.join(', '));
  if (d.checks?.ping) pair($('detailData'), 'Ping', d.checks.ping.ok ? d.checks.ping.ms + ' ms' : d.checks.ping.error);
  for (const [port, result] of Object.entries(d.checks?.tcp || {})) pair($('detailData'), 'TCP ' + port, result.ok ? `Open (${result.ms} ms)` : result.error);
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
    incidentIds = incidents.map(incident => incident.id);
    $('clearIncidents').disabled = !incidentIds.length;
    deviceStatus = status.devices;
    notificationStatus = status.notifications || {};
    zigbeeStatus = status.zigbee_api || {};
    names = Object.fromEntries(devices.map(d => [d.id, d.name]));
    $('service').textContent = `Buffer: ${status.retention_minutes} minutes · Syslog: ${status.syslog} · MQTT: ${status.mqtt} · Last check: ${time(status.last_cycle)}`;
    $('statTotal').textContent = status.devices.length;
    $('statHealthy').textContent = status.devices.filter(d => d.state === 'healthy').length;
    $('statProblems').textContent = status.devices.filter(d => ['degraded','unreachable'].includes(d.state) || d.zigbee?.state === 'fault').length;
    $('statIncidents').textContent = incidents.length;
    $('deviceHeading').textContent = 'Your devices';
    $('healthSummary').textContent = `Checking every ${status.interval_seconds} seconds`;
    $('lastUpdated').textContent = 'Last check ' + time(status.last_cycle);
    $('devices').replaceChildren();
    if (!status.devices.length) $('devices').append(el('p', 'Use “Find devices” or “Add device” to get started.', 'empty-state'));
    for (const [kind, label] of [['controller', 'Controllers'], ['screen', 'Touchscreens'], ['network', 'Network references']]) {
      const groupDevices = status.devices.filter(d => d.kind === kind);
      if (!groupDevices.length) continue;
      const group = el('section', undefined, 'device-group');
      group.append(el('h3', `${label} · ${groupDevices.length}`, 'group-title'));
      const grid = el('div', undefined, 'device-grid');
      for (const d of groupDevices) {
        const card = el('article', undefined, 'device-card');
        const top = el('div', undefined, 'device-top'), title = el('div');
        title.append(el('h3', d.name, 'device-title'), el('span', d.host, 'device-address'));
        top.append(title, el('span', 'Network: ' + d.state, 'badge ' + d.state));
        const metrics = el('div', undefined, 'compact-metrics');
        const latency = el('div'), services = el('div');
        latency.append(el('span', 'PING', 'metric-label'), el('span', d.checks?.ping ? (d.checks.ping.ok ? d.checks.ping.ms + ' ms' : 'No reply') : '—', 'metric-value'));
        const checks = Object.values(d.checks?.tcp || {});
        services.append(el('span', 'SERVICE CHECKS', 'metric-label'), el('span', checks.length ? `${checks.filter(c => c.ok).length} / ${checks.length} open` : 'Ping only', 'metric-value'));
        metrics.append(latency, services);
        const actions = el('div', undefined, 'card-actions');
        actions.append(button('View details', () => showDetails(d.id)), button('Save incident', () => saveIncident(d.id)));
        card.append(top, metrics);
        if (d.kind === 'controller') {
          const radio = el('div', undefined, 'zigbee-summary');
          radio.append(zigbeeBadge(d), el('small', d.zigbee?.description || 'No recent verified Zigbee activity'));
          card.append(radio);
        }
        card.append(actions); grid.append(card);
      }
      group.append(grid); $('devices').append(group);
    }
    if ($('detailDialog').open) renderDetails();
    const selected = $('filter').value;
    $('filter').replaceChildren(el('option', 'All devices'));
    $('filter').firstChild.value = '';
    for (const d of devices) { const option = el('option', d.name); option.value = d.id; $('filter').append(option); }
    if (devices.some(d => d.id === selected)) $('filter').value = selected;
    $('incidents').replaceChildren();
    if (!incidents.length) $('incidents').append(el('p', 'No incidents recorded. Confirmed connection failures will appear here automatically.', 'empty-state'));
    for (const incident of incidents) {
      const row = el('div', undefined, 'card'); row.style.marginBottom = '10px';
      const outcome = incident.trigger === 'zigbee' ? 'Zigbee evidence · ' + (incident.recovered_at ? 'Activity resumed ' + time(incident.recovered_at) : 'Recovery unverified; silence does not prove an ongoing fault') : incident.trigger === 'manual' ? 'Manual capture' : ['syslog', 'device_log'].includes(incident.trigger) ? 'Device log capture' : incident.trigger === 'management' ? 'Log collection interrupted · ' + (incident.recovered_at ? 'Reconnected ' + time(incident.recovered_at) : 'Awaiting reconnection') : incident.recovered_at ? 'Recovered ' + time(incident.recovered_at) : 'Recovery not yet observed';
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
        el('td', r.kind === 'syslog' || r.kind === 'device_log' ? (r.payload.path ? r.payload.path + '\n' : '') + r.payload.message : JSON.stringify(r.payload), 'message'));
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
$('clearIncidents').addEventListener('click', () => {
  clearingIncidentIds = [...incidentIds];
  $('clearIncidentsText').textContent = `Permanently delete these ${clearingIncidentIds.length} saved incidents and their captured evidence? Download anything you want to keep first. Active captures in this list will also be removed.`;
  $('clearIncidentsError').textContent = '';
  $('clearIncidentsDialog').showModal();
});
$('cancelClearIncidents').addEventListener('click', () => $('clearIncidentsDialog').close());
$('confirmClearIncidents').addEventListener('click', async () => {
  $('confirmClearIncidents').disabled = true;
  try {
    await request('api/incidents/clear', {confirm: true, ids: clearingIncidentIds});
    $('clearIncidentsDialog').close();
    paused = false; $('pause').textContent = 'Pause updates'; await refresh();
  } catch (error) { $('clearIncidentsError').textContent = error.message; }
  finally { $('confirmClearIncidents').disabled = false; }
});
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
      const row = el('div', undefined, 'discovery-row'), information = el('div'); information.append(el('strong', d.model || d.name), el('p', `${d.host} · ${d.kind} · ${d.name}`)); row.append(information);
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
$('closeDiscovery').addEventListener('click', () => $('discoveryPanel').hidden = true);
$('closeDetail').addEventListener('click', () => $('detailDialog').close());
$('detailEdit').addEventListener('click', () => editDevice(devices.find(d => d.id === detailId)));
$('detailCapture').addEventListener('click', () => saveIncident(detailId));
$('detailRemove').addEventListener('click', () => {
  removing = detailId; $('removeText').textContent = `Stop monitoring ${names[detailId] || 'this device'}?`;
  $('detailDialog').close(); $('removeDialog').showModal();
});
for (const tab of document.querySelectorAll('.tab')) tab.addEventListener('click', () => {
  for (const panel of document.querySelectorAll('.view-panel')) panel.hidden = panel.id !== tab.dataset.panel;
  for (const item of document.querySelectorAll('.tab')) item.classList.toggle('active', item === tab);
});
let logDeviceId = null, logPin = null;
$('detailLogs').addEventListener('click', () => {
  logDeviceId = detailId; logPin = null;
  $('logTarget').textContent = names[logDeviceId];
  $('logFingerprint').textContent = 'Check the identity before connecting.';
  $('logUsername').value = ''; $('logPassword').value = ''; $('logConsent').checked = false;
  $('logError').textContent = ''; $('detailDialog').close(); $('logDialog').showModal();
  $('control4LogState').textContent = deviceStatus.find(d => d.id === logDeviceId)?.control4_logs?.state || 'Not connected';
  $('control4LogError').textContent = '';
});
$('cancelLogs').addEventListener('click', () => $('logDialog').close());
$('logDialog').addEventListener('close', () => { $('logPassword').value = ''; logPin = null; });
$('inspectLogHost').addEventListener('click', async () => {
  $('inspectLogHost').disabled = true; $('logError').textContent = '';
  try {
    const result = await request('api/log-connection', {device: logDeviceId, action: 'inspect'});
    logPin = result.fingerprint; $('logFingerprint').textContent = 'SSH host key: ' + logPin + ' — verify against a trusted connection to this controller.';
    $('logConsent').checked = false;
  } catch (error) { logPin = null; $('logError').textContent = error.message; }
  finally { $('inspectLogHost').disabled = false; }
});
$('logForm').addEventListener('submit', async event => {
  event.preventDefault();
  if (!logPin) { $('logError').textContent = 'Check and verify the SSH identity first.'; return; }
  $('connectLogs').disabled = true;
  try {
    await request('api/log-connection', {device: logDeviceId, action: 'connect', username: $('logUsername').value,
      password: $('logPassword').value, fingerprint: logPin, confirmed: $('logConsent').checked});
    $('logDialog').close(); await refresh(); showDetails(logDeviceId);
  } catch (error) { $('logError').textContent = error.message; }
  finally { $('connectLogs').disabled = false; }
});
$('disconnectLogs').addEventListener('click', async () => {
  try { await request('api/log-connection', {device: logDeviceId, action: 'disconnect'}); $('logDialog').close(); await refresh(); showDetails(logDeviceId); }
  catch (error) { $('logError').textContent = error.message; }
});
$('closeControl4Logs').addEventListener('click', () => $('logDialog').close());
for (const [id, action] of [['connectControl4Logs', 'connect'], ['disconnectControl4Logs', 'disconnect']]) {
  $(id).addEventListener('click', async () => {
    $(id).disabled = true; $('control4LogError').textContent = '';
    try {
      const result = await request('api/control4-logs', {device: logDeviceId, action});
      $('control4LogState').textContent = result.state;
      await refresh();
    } catch (error) { $('control4LogError').textContent = error.message; }
    finally { $(id).disabled = false; }
  });
}
$('notificationSettings').addEventListener('click', () => {
  $('notificationEnabled').checked = !!notificationStatus.enabled;
  $('notificationUrl').value = '';
  $('notificationState').textContent = notificationStatus.state || 'Disabled';
  $('notificationError').textContent = ''; $('notificationDialog').showModal();
});
$('closeNotifications').addEventListener('click', () => $('notificationDialog').close());
$('notificationDialog').addEventListener('close', () => $('notificationUrl').value = '');
$('notificationForm').addEventListener('submit', async event => {
  event.preventDefault(); $('saveNotifications').disabled = true;
  try {
    const result = await request('api/notifications', {action:'configure', enabled:$('notificationEnabled').checked, url:$('notificationUrl').value.trim()});
    $('notificationUrl').value = ''; $('notificationState').textContent = result.state;
    $('notificationError').textContent = ''; await refresh();
  } catch (error) { $('notificationError').textContent = error.message; }
  finally { $('saveNotifications').disabled = false; }
});
$('testNotifications').addEventListener('click', async () => {
  $('testNotifications').disabled = true;
  try {
    const result = await request('api/notifications', {action:'test'});
    $('notificationState').textContent = result.state; $('notificationError').textContent = '';
  } catch (error) { $('notificationError').textContent = error.message; }
  finally { $('testNotifications').disabled = false; }
});

function renderZigbeeMappings() {
  $('zigbeeMappingRows').replaceChildren();
  $('zigbeeMappings').hidden = !zigbeeStatus.enabled;
  $('zigbeeConnectionState').textContent = zigbeeStatus.state || 'Not connected';
  if (!zigbeeStatus.enabled) return;
  for (const d of devices.filter(item => item.kind === 'controller')) {
    const label = el('label', undefined, 'field');
    label.append(el('span', d.name + ' · ' + d.host));
    const select = el('select'); select.dataset.device = d.id;
    const empty = el('option', 'Not mapped'); empty.value = ''; select.append(empty);
    for (const server of zigbeeStatus.servers || []) {
      const option = el('option', `${server.id} · ${server.name} · ${server.state}${server.channel > 0 ? ' · channel ' + server.channel : ''}`);
      option.value = server.id; select.append(option);
    }
    select.value = zigbeeStatus.mappings?.[d.id] || '';
    label.append(select); $('zigbeeMappingRows').append(label);
  }
}
$('zigbeeSettings').addEventListener('click', () => {
  $('zigbeeDirector').replaceChildren();
  const empty = el('option', 'Choose your main Director'); empty.value = ''; $('zigbeeDirector').append(empty);
  for (const d of devices.filter(item => item.kind === 'controller')) {
    const option = el('option', d.name + ' · ' + d.host); option.value = d.id; $('zigbeeDirector').append(option);
  }
  $('zigbeeDirector').value = zigbeeStatus.director || '';
  $('zigbeePassword').value = ''; $('zigbeeConsent').checked = false;
  $('zigbeeError').textContent = ''; renderZigbeeMappings(); $('zigbeeDialog').showModal();
});
$('closeZigbee').addEventListener('click', () => $('zigbeeDialog').close());
$('zigbeeDialog').addEventListener('close', () => { $('zigbeePassword').value = ''; });
$('zigbeeForm').addEventListener('submit', async event => {
  event.preventDefault(); $('connectZigbee').disabled = true; $('zigbeeError').textContent = '';
  const payload = {action:'connect', director:$('zigbeeDirector').value, email:$('zigbeeEmail').value.trim(),
    password:$('zigbeePassword').value, consent:$('zigbeeConsent').checked};
  $('zigbeePassword').value = ''; $('zigbeeConnectionState').textContent = 'Checking account and live Zigbee access…';
  try {
    zigbeeStatus = await request('api/zigbee', payload);
    await refresh(); renderZigbeeMappings();
  } catch (error) { $('zigbeeError').textContent = error.message; $('zigbeeConnectionState').textContent = 'Connection not saved'; }
  finally { payload.password = ''; $('connectZigbee').disabled = false; }
});
$('saveZigbeeMappings').addEventListener('click', async () => {
  const mappings = {};
  for (const select of $('zigbeeMappingRows').querySelectorAll('select'))
    if (select.value) mappings[select.dataset.device] = Number(select.value);
  try { zigbeeStatus = await request('api/zigbee', {action:'map',mappings}); await refresh(); renderZigbeeMappings(); }
  catch (error) { $('zigbeeError').textContent = error.message; }
});
$('disconnectZigbee').addEventListener('click', async () => {
  try { zigbeeStatus = await request('api/zigbee', {action:'disconnect'}); await refresh(); renderZigbeeMappings(); }
  catch (error) { $('zigbeeError').textContent = error.message; }
});
