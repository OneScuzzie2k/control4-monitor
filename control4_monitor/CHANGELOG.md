# Changelog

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
