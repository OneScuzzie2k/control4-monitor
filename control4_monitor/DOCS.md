# Control4 Monitor setup

1. Start the add-on and open **Control4 Monitor** from the sidebar.
2. Click **Find devices**, then review a discovered device and click **Add this
   device**. Alternatively use **Add device** to enter its name, IP and type.
   **Edit** and **Remove** are available on each device card; no YAML is needed.
   Changes take effect without restarting. Existing settings are carried forward
   when updating from v0.1.0.
3. Add only verified TCP service ports to detect partial service outages.
4. If supported by your device, forward syslog to the HA machine's IP, UDP 5514.
   Confirm **Last device log** changes; otherwise internal logs are not arriving.
5. Enable MQTT for HA entities and use HA automations for phone alerts.
6. If a remote fails while checks remain healthy, press **Save incident** for its
   controller before restarting it. Download the incident after the capture window.

The default buffer is one hour; each saved incident includes evidence across all
configured devices, with ten minutes following the failure and recovery.

**Limits:** This version does not directly measure Zigbee status or retrieve
internal Control4 logs. A successful ping/TCP connection does not prove the
controller application is working. Logs must be forwarded separately using a
supported method. Evidence stays local; exports contain addresses and log text.

See the [full configuration and retention guide](https://github.com/OneScuzzie2k/control4-monitor#configuration).
