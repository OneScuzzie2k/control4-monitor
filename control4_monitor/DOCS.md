# Control4 Monitor setup

1. Add each controller and touchscreen in the **Configuration** tab using its
   name, numeric IP and role. Enable ping; leave `tcp_ports` empty initially.
2. Start the add-on and open its web interface. Confirm that the device checks
   settle to healthy. Add a router or reliable wired device as a network reference.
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
