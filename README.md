# Control4 Monitor

A Home Assistant add-on for watching Control4 controllers and touchscreens and
preserving evidence when something drops out. Configure your own device IPs in
Home Assistant. This repository contains generic code only.

**Experimental v0.9.1.** Network monitoring, live Zigbee service checks, Control4 management log streams,
syslog receiving and optional SFTP collection are implemented. Live Zigbee checks
use the Director API; radio logs provide additional fault evidence.
CPU/memory statistics are not measured. Network monitoring requires no Control4 credentials; SFTP requires
a valid account, readable log files and an available SFTP subsystem.

## Features

- Live Zigbee service checks every 30 seconds, with explicit disabled and unknown
  states and a two-minute confirmation period for failures. Running means the
  Director reports the server and access point running, not that every remote
  has been tested end to end. Recent radio transport errors remain visible.
- Separate network and Zigbee status for controllers. Without live access, recent successful radio
  messages verify activity for five minutes; quiet logs show unknown. Error-only
  controller logging may provide no success messages, even when Zigbee works.
- Save Zigbee evidence at the first fault. Notify the configured phone only for
  repeated faults spanning at least two minutes, with gaps no longer than 90
  seconds. A single fault followed by silence never proves a prolonged outage.
- A newer successful radio message clears the fault observation and marks its
  incident recovered. Restarting the add-on resets health observation windows.
- Add, edit and remove devices in the dashboard. No YAML required.
- Find Control4 controllers and screens through local SDDP discovery, and review
  results before adding them. Device names/rooms can be changed in the form.
- Configurable ICMP checks and optional TCP service checks for each device.
- Dashboard inside Home Assistant, with response times and last received log time.
- A rolling 60-minute buffer of probe results, transitions and received syslog.
- Confirmed outages save the preceding buffer for **all** devices, helping compare
  a controller failure with network equipment and other controllers/screens.
- Ten-minute capture after failure, and another ten-minute capture on recovery.
- Error-level syslog (RFC priority severity 0–3) automatically saves an incident,
  even if network checks remain healthy. Repeated errors in the same device's
  active capture window are grouped together.
- **Save incident** button for a remote/Zigbee malfunction even while IP checks
  remain healthy. It preserves the existing buffer and the following ten minutes.
- Up to 20 saved incidents by default, surviving add-on restarts.
- Optional MQTT discovery for status and connection-problem entities in HA.
- JSON evidence downloads. No cloud log upload, analytics or telemetry.

## Install and update

Requires Home Assistant OS or another installation with Supervisor/add-on support.
In **Settings → Add-ons → Add-on store → ⋮ → Repositories**, add:

```text
https://github.com/OneScuzzie2k/control4-monitor
```

Install **Control4 Monitor**, enable **Start on boot**, and start it. Open its
web interface, click **Find devices** or **Add device**, and review/save each device.
Supervisor builds the container locally on amd64 or aarch64. The first installation
requires internet access for the Python base image and package downloads.

Future releases increment the add-on version. Refresh the store to see the update,
then update from the add-on page. Local options and `/data` persist across updates;
include the add-on in your HA backups. The app does not install its own updates.

## Configuration

Use **Add device** in the dashboard for the name/room, IP, device type, optional
service ports and ping setting. **Edit** and **Remove** are under **View details**.
Changes take effect without a restart and remain local. Removing a device stops
monitoring it while keeping existing evidence and saved incidents.

**Find devices** sends Control4 SDDP discovery on the local network and to configured
IPv4 targets. Results include responding controller/screen IPs, hostnames and
models where advertised. It does not add devices until you review and save them.
VLAN or multicast filtering may prevent discovery; manual entry remains
available. The search does not log in, retrieve internal logs or scan an IP range.

Updating from v0.1.0 carries forward the existing device list. Once the dashboard
has been used to save a change, its local `/data/devices.json` list takes precedence
over the initial `devices` option in HA's advanced Configuration tab. Other options
such as retention still come from the HA Configuration tab. Back up the add-on's
data to preserve both device settings and evidence.

### Advanced initial options (optional)

For advanced users, HA's configuration form can also seed the initial list. The
default is deliberately empty. Add one entry per controller,
touchscreen and optional router/switch reference device. **These example IPs are
documentation placeholders; replace them with your actual addresses.**

```yaml
devices:
  - name: Example controller
    host: 192.0.2.10
    kind: controller
    tcp_ports: ""
    ping: true
  - name: Example touchscreen
    host: 192.0.2.20
    kind: screen
    tcp_ports: ""
    ping: true
  - name: Example network reference
    host: 192.0.2.1
    kind: network
    tcp_ports: ""
    ping: true
interval_seconds: 10
timeout_seconds: 2
failure_threshold: 3
recovery_threshold: 2
retention_minutes: 60
incident_post_minutes: 10
max_incidents: 20
max_buffer_mb: 32
mqtt_enabled: true
syslog_enabled: true
```

Use reserved/static numeric IPs. IPv4 and IPv6 targets are accepted for monitoring;
discovery currently uses IPv4. Device names and roles can be edited in the form.
Entering an IP starts checks but does not retrieve the controller's configuration
or internal logs. Use **Find devices** to discover responding hardware separately.

`tcp_ports` is a quoted comma-separated string such as `"443,5021"`. Start empty,
then add only ports you have verified should accept connections on that particular
device and firmware. Closed optional services otherwise create false incidents.
TCP checks connect and immediately close without login or commands. ICMP can be
disabled if a device blocks it, provided at least one TCP port is configured.

### Interpreting health

- **Unknown:** not enough observations since the monitor started.
- **Healthy:** all configured checks pass, after the recovery threshold.
- **Degraded:** some configured checks pass and others fail, after the failure threshold.
- **Unreachable:** all configured checks fail, after the failure threshold. This
  means unreachable from this monitor; it does not establish loss of device power.

Default confirmation takes about 20–30 seconds for failure and 10–20 seconds for
recovery. One dropped packet does not trigger an incident. Restarting the add-on
resets probe state to unknown and records an observation gap. An open incident is
only marked recovered after healthy observations; a restart does not imply recovery.

**Healthy IP checks do not prove Director, Zigbee, a remote or a touchscreen UI
is functioning.** For that symptom, press **Save incident** on the relevant device
before restarting it, and obtain Control4 diagnostics if available.

## Live Zigbee connection

Open **Live Zigbee**, choose the main Director, and enter your normal Control4 app
account. Confirm storage of its renewable account token on HA, then connect.
The password is used for sign-in and is not saved. The account token stays in
`/data/zigbee_credentials.json` (mode 0600), outside status responses and evidence
exports. HA backups may contain it. Director tokens stay in memory and are renewed
through Control4's cloud service. If account access expires or is revoked, reconnect
in the form. **Disconnect account** clears the saved token.

Controller certificates are pinned on first contact. Changed certificates are
rejected before sending authorization. The Director is restricted to a configured
controller IP. The add-on only sends bounded GET requests to its Zigbee and network
inventory endpoints; it does not reset counters, change channels or restart services.

Every 30 seconds the app maps Director IDs to configured controllers using exact IP
addresses. Review missing mappings in the form using Composer IDs; duplicate model
names are never used to guess. Disabled Zigbee services show **Disabled**, not failed.
Stopped enabled services save evidence immediately and must remain stopped across
fresh checks for at least two minutes before a phone alert. API or cloud failures
mean **Unknown** and break the confirmation period. Readings expire after 75 seconds.

**Running** means the Director reports its Zigbee server and access point running.
It does not verify every remote, RF path, or button press. Fresh radio error logs
can still show a fault while those processes run. The dashboard is a controller
service monitor, not a reproduction of Composer's per-node signal/health grading.

## Mobile outage notifications

Create a HA automation with a POST webhook trigger (`local_only: true`) and a
single `notify.mobile_app_<your_phone>` action. Use `trigger.json.message` as
the message, a controller-specific notification tag, and a relative URL opening
this add-on. The automation determines the recipient; choose the individual
phone service rather than a group or all-device notification action.

In the add-on's **Notifications** form, enable alerts and enter the local HA
webhook URL. Only local IP addresses/localhost and `/api/webhook/<id>` paths are
accepted. Save, then use **Send test alert** and verify it on the chosen phone.
The URL remains in private add-on data, outside status and evidence exports.

Events are handed to HA only after evidence has been committed. Network alerts
require fresh checks showing the controller unreachable for a further 60 seconds
after probe debounce. Zigbee alerts require repeated fresh radio faults spanning
two minutes, without a successful radio message or gaps over 90 seconds.
Unknown Zigbee status and single errors never produce a prolonged-fault alert. Brief recovered outages,
log-stream-only interruptions, partial-service failures, screens, manual captures,
ordinary log events and incidents predating notification enablement are excluded.
Related incidents within two minutes are grouped per controller and fault type. Failed handoffs
retry after 30 seconds, including after restart. Successful handoff state persists.
HA accepting a webhook does not prove the automation or phone delivered it;
check HA traces and phone permissions. A crash after handoff but before local
state is saved can repeat an alert; notification tags can replace duplicates.

Payload fields: `event` (`controller_incident_saved` or `test`), `device_id`,
`name`, `incident_id`, `message`; outage events also include `trigger` and
`reason`. No raw log contents are sent. The test message does not create a fake
controller incident. MQTT is not required for this notification path.

## Collecting device logs

### Control4 management connection (no SSH account)

Open **View details → Connect device logs → Start Control4 logs**. Compatible
Control4 3.x devices expose their System Manager logging service over TLS on
port 5810. The app verifies the logger-list response, then reads six fixed log
paths for ZAP, zserver2, network, kernel, watchdog and temperature records.
It sends only `log` and `tail <fixed path>` commands. It does not change logging
levels, destinations, networking or controller services. Compatibility varies;
each stream has its own connection status. This method was verified on OS 3.4.0.

No SSH account or password is needed. Controllers use self-signed certificates;
the first connection trusts the selected LAN device and pins its SHA256 TLS
certificate. Later mismatches are rejected. To replace a device/certificate,
stop the connection and reconnect only after verifying the device identity.
Connection settings remain in private add-on data, not this repository.

Streams stay open when logs are quiet and reconnect every five minutes to refresh
rotated paths. Connection failures retry after one minute. Initial/reconnected
streams replay the server's recent tail; bounded in-memory deduplication reduces
duplicates. Restart, rotation and stream outages can cause duplicates or gaps.
Lines are capped at 8 KiB and 40 lines/second per stream. Counters expose dropped
lines. Existing error-level logging may be quiet; this app does not enable DEBUG.

Fresh critical/Zigbee fault messages and Ethernet link events automatically preserve
an incident, even if ping checks pass. Routine error-level text remains in the
rolling logs without filling saved-incident history. Old replayed messages do not create new
incidents. Collection time and the original timestamp in each message are kept.
Use **Stop Control4 logs** to disconnect. Optional SFTP remains under Advanced.

Loss of an established log stream also preserves the preceding buffer, even if
ping continues working. Failed streams are grouped into an open management
incident. After reconnection, another ten minutes are captured. Initial missing
log files, intentional five-minute renewals and add-on shutdown do not trigger
these incidents. Saved incidents survive rolling-buffer cleanup and restarts;
the newest 20 incidents are kept by default, subject to configured size limits.

Avoid raw TCP probes against the TLS management port: opening and closing it
without a TLS handshake can generate controller errors. Use this logging
connection to inspect management-service availability instead.

### Optional authenticated SFTP collection

Open **View details → Connect device logs** for the controller. Use **Check SSH
identity** and verify its SHA256 host-key fingerprint using a trusted connection.
Enter an existing dedicated SSH username/password in this local HA form, confirm
local storage, and choose **Test & save connection**. The connection is saved only
after SFTP can read supported logs. The app does not create controller accounts.
An open SSH port alone does not guarantee SFTP support or permission to read logs.

The reader polls every 30 seconds, backing off five minutes after failures. It
never executes remote commands or writes controller files. It reads regular files
named zap, zserver2, ioserver, director, c4faultd, messages, syslog or kern, with an
optional `.log` suffix, under `/var/log` and `/var/log/debug`. Connection state and
readable paths appear in device details. Other file names are not collected.

Reads are limited to 16 KiB per file and 64 KiB per poll. Initial connection and
restart capture recent tails, which can duplicate previous records. Truncation or
changed file prefixes reset the offset; rapid rotation, same-prefix replacements
and high-volume output may lose data. Collection time is recorded separately from
original timestamps in the text. Network/manual incidents retain these messages;
SFTP text alone does not trigger error-level syslog incidents.

Credentials are stored in `/data/log_credentials.json` with restrictive file
permissions. They are excluded from API responses, evidence downloads and this
repository, but HA backups may contain them. Use **Disconnect logs** to remove the
saved connection. Use an account with only the permissions it needs; the app's
read-only operations do not themselves restrict what that account can do elsewhere.

### Forwarded syslog

The add-on continuously produces its own timestamped diagnostic records. It also
listens for **forwarded syslog on UDP 5514**, accepting packets only from configured
device IPs. The dashboard shows **Last device log: Never** until a message arrives.
Receipt time is recorded in UTC; original device timestamps are kept in the message.

Configuring a device IP in this add-on does **not** enable logging on that device.
Control4 exposes diagnostic logging through its own tooling; this app does not
assume those interfaces are syslog or implement their proprietary protocols. Verify
whether your model/OS can forward syslog using supported settings. If it cannot,
use authenticated SFTP where available or collect logs using Composer/System Manager.
Do not assume all
Director or Zigbee log messages are being captured just because probes work.

For a source with supported syslog forwarding, set the destination to your HA
machine's LAN IP and UDP port **5514**. The add-on uses host networking for LAN
discovery; port 5514 must be free on the host and custom container port mappings
do not apply. Sources limited to port 514 need a separately configured relay.
A relay can alter source addresses; this release only accepts configured
source IPs, so direct forwarding is preferred. IPv6 receiving also depends on the
HA host/container network supporting it.

Syslog is plaintext UDP: delivery is not guaranteed and source IPs are not
authentication. Keep the listener on a trusted LAN. Messages are capped at 8 KiB
and 20 messages/second per source; dropped message counts are visible. Floods or
storage limits can shorten retained history. No message-text filter discards an
unexpected error: received logs from the configured devices are kept together.

Control4 reference: [diagnostic logging in Composer](https://docs.control4.com/help/c4/software/cpro/dealer-composer-help/content/composerpro_userguide/logging_diagnostics_information.htm).

## Evidence retention and privacy

All options, probe history, device logs and incident captures live in the add-on's
local `/data` directory. No home-specific configuration is included in this repo.
MQTT, if enabled, publishes device names, addresses and status only to the MQTT
broker registered with your HA Supervisor. Raw syslog is not published to MQTT.

The rolling buffer is pruned by time and size every 30 seconds. The default payload
budget is approximately 32 MiB for the live buffer and 32 MiB per incident, with 20
incidents. SQLite indexes/WAL/free pages and short maintenance bursts add overhead;
these are payload budgets rather than exact filesystem quotas. Oldest incident
evidence is removed if its size budget is exceeded, and the incident is marked
**truncated**. Deleted rows are reused; a SQLite database file may retain its high
water size. Reduce `max_incidents` or `max_buffer_mb` on small storage devices.

An incident protects evidence from the rolling time expiry, until superseded by
the configured number of newer incidents or its own size limit. It cannot recover
logs from before installation, while the app was stopped, or after evidence was
discarded. During long outages, capture pauses after the post-failure window and
resumes around recovery; it does not record the whole outage in the incident copy.
Normal rolling probes continue throughout.

Downloads include local IPs, names and potentially sensitive log content. Review
and redact before sharing. Do not commit exports, credentials, databases or actual
`options.json` files. Standard `.gitignore` exclusions are included.

## Home Assistant alerts

Install/configure an MQTT broker such as the Mosquitto add-on and the MQTT
integration. With `mqtt_enabled: true`, Control4 Monitor reads the broker service
details from Supervisor and creates two entities per configured device: **Monitor
status** and **Connection problem**. Local monitoring works without MQTT.

Use a Home Assistant automation with the relevant **Connection problem** entity
changing to `on`, then a notification action to your phone. A second automation
can notify on recovery. Entity IDs depend on your configured names; select them
from HA's automation editor. MQTT entities expire when updates stop, so stale
health should not appear healthy indefinitely. Removed devices' retained discovery
entities can be deleted through HA/MQTT tools; this version does not automatically
remove old discovery topics after configuration changes.

## Development

Python 3.13, standard library for monitoring/UI; paho-mqtt 2.1.0 for optional MQTT.

```sh
python -m unittest discover -s tests -v
docker build -t control4-monitor:test control4_monitor
```

For local development, set `OPTIONS_PATH` to an untracked JSON configuration and
`DATA_PATH` to an untracked data folder, then run
`python control4_monitor/app/main.py`. Without `SUPERVISOR_TOKEN`, the web interface
binds to loopback only on port 8099. Ping uses Linux iputils and must be tested in
Linux/the container. Syslog defaults to UDP 5514; disable it when not needed.
In HA, the app uses the host network for discovery, binding HTTP 8099 and syslog
UDP 5514. Dashboard requests from peers other than the HA ingress gateway are
rejected. Do not forward these ports to the internet. Another service using either
port will need to be resolved before starting this app.

CI tests the health logic, evidence retention, outage/recovery, real TCP probes,
Linux ICMP, HTTP endpoints and ingress restriction, and builds/smoke-tests the
container. Passing CI is not a substitute for validating on a real HA installation
and your actual Control4 firmware.

This is an independent project, not an official Control4/Snap One product.
