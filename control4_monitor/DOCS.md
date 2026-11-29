# Control4 Monitor setup

1. Start the add-on and open **Control4 Monitor** from the sidebar.
2. Click **Find devices**, then review a discovered device and click **Add this
   device**. Alternatively use **Add device** to enter its name, IP and type.
   **Edit** and **Remove** are under **View details**; no YAML is needed.
   Changes take effect without restarting. Existing settings are carried forward
   when updating from v0.1.0.
3. Add only verified TCP service ports to detect partial service outages.
4. Under **View details → Connect device logs**, choose **Start Control4 logs**.
   Compatible devices stream their logs through the existing TLS management
   service without SSH accounts. The first connection pins its TLS certificate.
   Individual stream status appears in device details. No logging levels change.
   Under **Advanced**, optional SFTP can instead use an existing dedicated SSH account
   with readable logs and SFTP support. Check the host fingerprint against a trusted
   connection, enter credentials locally, then **Test & save connection**.
   Alternatively, if supported, forward syslog to the HA machine's IP, UDP 5514.
   Confirm **Last device log** changes; otherwise internal logs are not arriving.
5. Enable MQTT for HA entities and use HA automations for phone alerts.
6. If a remote fails while checks remain healthy, press **Save incident** for its
   controller before restarting it. Download the incident after the capture window.

The default buffer is one hour; each saved incident includes evidence across all
configured devices, with ten minutes following the failure and recovery.

**Limits:** This version does not directly measure Zigbee status. A successful
ping/TCP connection does not prove the controller application is working. Control4
management log streaming depends on OS compatibility and available log files. SFTP
access and file permissions must be verified on your controller; open SSH alone
does not establish compatibility. Evidence stays local; exports contain addresses
and log text. Credentials stay in private add-on data and may be included in HA
backups. SFTP polls every 30 seconds, backs off five minutes after failures, and
reads bounded tails. It may miss rotation between polls or high-volume output.

See the [full configuration and retention guide](https://github.com/OneScuzzie2k/control4-monitor#configuration).

For mobile outage alerts, create a local HA webhook automation targeting your
individual phone's `notify.mobile_app_...` action. Configure its webhook URL under
**Notifications** in the monitor and send a test alert. Outage events are sent only
after incident evidence is saved and fresh network checks still show the controller
unreachable for another 60 seconds. Log-reader interruptions and recovered outages
keep their evidence without a phone alert. Related controller events within two minutes
are grouped. HA and the phone handle actual notification delivery.
