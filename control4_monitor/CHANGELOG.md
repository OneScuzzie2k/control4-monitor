# Changelog

## 0.9.2

- Add Clear incidents to the Incidents view, with explicit deletion confirmation.
  Remove the selected history and captured evidence while keeping rolling logs,
  settings and incidents that arrive after the confirmation was opened.
- Keep incident IDs unique after clearing so future phone alerts are not suppressed.

## 0.9.1

- Retry ordinary live API failures after 30 seconds without discarding valid
  authorization. Keep the original last-reading timestamp and expire it normally.
- Report safe error types so a transport error is distinguishable from an expired
  login. Certificate changes still reject access and show unknown immediately.
- Verify manual controller mappings persist when network inventory is unavailable.

## 0.9.0

- Add read-only live Zigbee service checks through the Director API every 30 seconds.
- Connect with a normal Control4 account; save only its renewable token privately
  on HA with consent. Passwords and Director tokens are not persisted or exported.
- Match controllers by exact IP, with a UI for reviewing missing mappings.
- Distinguish running, disabled, unknown and prolonged service failures. Require
  two minutes of fresh failing observations before a phone alert; save logs first.
- Preserve recent radio transport faults even if services still report Running.
- Treat cloud/API failures and stale readings as unknown, never as radio failures.

## 0.8.0

- Show separate network and Zigbee evidence on controller cards and details.
- Verify recent Zigbee activity using successful radio log messages. Show unknown
  when evidence is old or quiet; never infer recovery from silence or a TCP check.
- Preserve Zigbee fault evidence immediately, but notify only when fresh repeated
  faults span at least two minutes, with no gap over 90 seconds or observed recovery.
- Keep the existing phone destination and distinguish Zigbee fault messages from
  confirmed controller network outages. Observation windows reset after restart.

## 0.7.1

- Notify phones only for confirmed network unreachability sustained for a further
  60 seconds with fresh probe results. Suppress recovered, partial-service and
  log-reader-only failures while preserving their evidence.
- Label management incidents as log collection interruptions, separate from
  controller network outages, and record safe disconnect reason codes.
- Keep routine error-level text in rolling logs instead of creating repeated
  incidents; retain automatic captures for Ethernet, critical and Zigbee faults.

## 0.7.0

- Add local HA webhook notifications after controller outage evidence is committed.
- Exclude screens, historical incidents, manual captures and ordinary log-error
  captures from mobile outage alerts.
- Group related outage alerts per controller, retry failed HA handoffs, and
  retain successful handoff state across restarts.
- Add a notification settings form and a clearly labelled test alert.

## 0.6.1

- Preserve the preceding hour when an established Control4 log stream disconnects,
  including service failures while network checks remain healthy.
- Group failed streams into an open management incident and capture another ten
  minutes when the failed streams reconnect. Retain incidents across restarts.
- Ignore unavailable initial log paths and intentional stream renewal/shutdown
  when deciding whether to open an incident.

## 0.6.0

- Stream Control4 logs through the existing System Manager TLS service on compatible
  controllers, without SSH accounts or passwords.
- Pin the device certificate and expose the status of each read-only log stream.
- Capture fresh Ethernet link events and error messages in automatic incidents.
- Keep optional SFTP settings under Advanced and remove the management-port example
  from raw TCP probe configuration.

## 0.5.0

- Add a local connection form for opt-in SSH/SFTP device log collection.
- Pin SSH host identity, test readable logs before saving credentials, and keep
  credentials outside status, evidence and exports.
- Read bounded tails of supported logs without remote commands or file writes;
  preserve collected messages in rolling buffers and incident captures.
- Show connection status and readable log paths in device details.

## 0.4.0

- Compact, grouped controller and touchscreen cards with equal-width actions aligned at the bottom.
- Separate Devices, Incidents and Evidence views; move detailed checks and management into a device panel.
- Add an at-a-glance summary and a dismissible discovery results list.
- Report the measured ICMP round-trip time without process startup overhead.

## 0.3.0

- Run on the HA host network so Control4 multicast discovery can receive LAN replies.
- Keep dashboard access restricted to the Home Assistant ingress gateway.
- Syslog now listens directly on the HA host's UDP 5514; custom port mappings no longer apply.

## 0.2.1

- Allow the locally served dashboard script through the content security policy.

## 0.2.0

- Add, edit and remove devices directly in the monitor dashboard, without YAML or restart.
- Find controllers and screens using local Control4 SDDP discovery, with review before adding.
- Preserve dashboard device settings across restarts and updates; keep existing evidence when devices change.
- Refresh syslog source filtering and MQTT discovery when the monitored device list changes.

## 0.1.0

- Initial experimental release with configurable controller/screen monitoring.
- Rolling diagnostic buffer and preserved automatic/manual incident captures.
- Optional source-allowlisted syslog receiver and MQTT discovery.
- HA ingress dashboard and local evidence downloads.
