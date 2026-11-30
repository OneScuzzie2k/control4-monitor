"""Control4 Monitor: read-only probes, syslog, local evidence and HA ingress."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import socket
import subprocess
import threading
import time
import urllib.request
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from core import Health, Store, load_options
from discovery import discover
from logreader import LogReader
from control4logs import Control4Logs
from notifications import Notifications
from zigbee import ZigbeeHealth
from zigbee_api import ZigbeeAPI, AccessFailure


def device_options(device):
    return dict(name=device.name, host=device.host, kind=device.kind,
                tcp_ports=",".join(map(str, device.ports)), ping=device.ping)

LOG = logging.getLogger("control4_monitor")


async def ping(host, timeout):
    started = time.monotonic()
    proc = None
    try:
        # Targets have already been validated as numeric IP addresses.
        proc = await asyncio.create_subprocess_exec(
            "ping", "-n", "-c", "1", "-W", str(timeout), host,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        output, _ = await asyncio.wait_for(proc.communicate(), timeout + 1)
        code = proc.returncode
        measured = re.search(rb"time[=<]([\d.]+)\s*ms", output)
        # Subprocess startup/scheduling time is not network round-trip latency.
        latency = float(measured[1]) if code == 0 and measured else None
        return {"ok": code == 0, "ms": latency,
                "error": None if code == 0 else "no_echo_reply"}
    except FileNotFoundError:
        return {"ok": False, "ms": None, "error": "ping_not_installed"}
    except (OSError, asyncio.TimeoutError):
        return {"ok": False, "ms": None, "error": "ping_failed_or_timed_out"}
    finally:
        if proc and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()


async def tcp_probe(host, port, timeout):
    started = time.monotonic()
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass
        return {"ok": True, "ms": round((time.monotonic() - started) * 1000, 1), "error": None}
    except ConnectionRefusedError:
        return {"ok": False, "ms": None, "error": "connection_refused"}
    except asyncio.TimeoutError:
        return {"ok": False, "ms": None, "error": "timeout"}
    except OSError:
        return {"ok": False, "ms": None, "error": "network_error"}


class Monitor:
    def __init__(self, cfg, devices, data_dir):
        self.cfg, self.devices = cfg, devices
        data_dir.mkdir(parents=True, exist_ok=True)
        self.devices_path = data_dir / "devices.json"
        if self.devices_path.exists():
            _, devices = load_options(cfg | {"devices": json.loads(self.devices_path.read_text(encoding="utf-8"))})
            self.devices = devices
        self.store = Store(data_dir / "monitor.db", cfg)
        self.stop = threading.Event()
        self.lock = threading.RLock()
        self.status = {d.id: dict(id=d.id, name=d.name, host=d.host, kind=d.kind,
                                 state="unknown", last_sample=None, last_syslog=None,
                                 zigbee_status="not_measured") for d in devices}
        self.health = {d.id: Health(cfg["failure_threshold"], cfg["recovery_threshold"]) for d in devices}
        self.mqtt = None
        self.mqtt_state = "disabled" if not cfg["mqtt_enabled"] else "connecting"
        self.syslog_state = "disabled" if not cfg["syslog_enabled"] else "starting"
        self.started_at = time.time()
        self.last_cycle = None
        self.dropped_logs = 0
        self.mqtt_base = "control4_monitor"
        self.device_revision = 0
        self.discovery_lock = threading.Lock()
        self.log_reader = LogReader(self, data_dir)
        self.control4_logs = Control4Logs(self, data_dir)
        self.zigbee = ZigbeeHealth()
        self.zigbee_api = ZigbeeAPI(self, data_dir)
        self.notifications = Notifications(self, data_dir)

    def device_config(self):
        with self.lock:
            return [device_options(d) | {"id": d.id} for d in self.devices]

    def change_device(self, action, payload):
        """Atomically persist UI-owned device list; existing evidence is retained."""
        with self.lock:
            current = [device_options(d) for d in self.devices]
            device_id = payload.get("id")
            if action in ("edit", "remove"):
                matching = [n for n, d in enumerate(self.devices) if d.id == device_id]
                if not matching:
                    raise ValueError("Device no longer exists; refresh the page")
                index = matching[0]
                if action == "remove":
                    current.pop(index)
                else:
                    current[index] = payload["device"]
            elif action == "add":
                current.append(payload["device"])
            else:
                raise ValueError("Invalid device action")
            _, devices = load_options(self.cfg | {"devices": current})
            temporary = self.devices_path.with_suffix(".tmp")
            with temporary.open("w", encoding="utf-8") as stream:
                json.dump([device_options(d) for d in devices], stream, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(self.devices_path)
            previous = {d.id: d for d in self.devices}
            new_status, new_health = {}, {}
            for d in devices:
                unchanged = previous.get(d.id) == d
                new_status[d.id] = self.status[d.id] if unchanged else dict(
                    id=d.id, name=d.name, host=d.host, kind=d.kind, state="unknown",
                    last_sample=None, last_syslog=self.status.get(d.id, {}).get("last_syslog"),
                    zigbee_status="not_measured")
                new_health[d.id] = self.health[d.id] if unchanged else Health(
                    self.cfg["failure_threshold"], self.cfg["recovery_threshold"])
            self.devices, self.status, self.health = devices, new_status, new_health
            self.device_revision += 1
            self.store.add("monitor", "configuration", {"action": action, "device_count": len(devices)})
            return self.device_config()

    def snapshot(self):
        zigbee_api = self.zigbee_api.status()
        log_states = {d.id: self.log_reader.status(d.id) for d in list(self.devices)}
        control4_states = {d.id: self.control4_logs.status(d.id) for d in list(self.devices)}
        zigbee_states = {d.id: self.zigbee.status(d.id) for d in list(self.devices) if d.kind == 'controller'}
        with self.lock:
            return dict(devices=[dict(s, zigbee=zigbee_states.get(s['id']), log_reader=log_states.get(s['id']), control4_logs=control4_states.get(s['id'])) for s in self.status.values()], mqtt=self.mqtt_state,
                        syslog=self.syslog_state, started_at=self.started_at,
                        last_cycle=self.last_cycle, dropped_logs=self.dropped_logs,
                        retention_minutes=self.cfg["retention_minutes"],
                        interval_seconds=self.cfg["interval_seconds"],
                        notifications=self.notifications.status(),
                        zigbee_api=zigbee_api,
                        notice="Reachability and TCP checks do not measure Zigbee or prove Director is functioning.")

    async def sample(self, device):
        with self.lock:
            health = self.health.get(device.id)
        if health is None:
            return
        tests = ([ping(device.host, self.cfg["timeout_seconds"])] if device.ping else [])
        tests += [tcp_probe(device.host, p, self.cfg["timeout_seconds"]) for p in device.ports]
        results = await asyncio.gather(*tests)
        sample = dict(ping=results[0] if device.ping else None,
                      tcp={str(p): r for p, r in zip(device.ports, results[1:] if device.ping else results)})
        with self.lock:
            if health is not self.health.get(device.id):
                return  # A UI edit/remove superseded this in-flight probe.
            old, state = health.update(sample)
        now = time.time()
        sample.update(state=state, host=device.host, name=device.name)
        self.store.add(device.id, "probe", sample, now)
        with self.lock:
            if health is not self.health.get(device.id):
                return
            self.status[device.id] = self.status[device.id] | dict(
                state=state, last_sample=now, checks=sample,
                unreachable_since=(self.status[device.id].get('unreachable_since') or now) if state == 'unreachable' else None,
                consecutive_failures=health.bad)
        if old != state:
            self.store.add(device.id, "transition", {"from": old, "to": state}, now)
            if state in ("degraded", "unreachable"):
                self.store.incident(device.id, f"Confirmed {state}: configured checks failed", now)
            elif state == "healthy":
                self.store.recover(device.id, now)
            LOG.info("Device %s changed from %s to %s", device.id, old, state)
        self.publish(device)

    async def run(self):
        self.store.add("monitor", "lifecycle", {"event": "started", "observation_gap_before": True})
        prune_at = 0
        while not self.stop.is_set():
            started = time.monotonic()
            with self.lock:
                devices = list(self.devices)
            await asyncio.gather(*(self.sample(d) for d in devices))
            self.last_cycle = time.time()
            if time.monotonic() >= prune_at:
                self.store.prune()
                prune_at = time.monotonic() + 30
            delay = max(0.1, self.cfg["interval_seconds"] - (time.monotonic() - started))
            # Short sleeps let shutdown complete promptly without a blocked worker.
            until = time.monotonic() + delay
            while not self.stop.is_set() and time.monotonic() < until:
                await asyncio.sleep(min(0.5, max(0, until - time.monotonic())))

    def publish(self, device):
        if not self.mqtt or self.mqtt_state != "connected":
            return
        with self.lock:
            state = dict(self.status.get(device.id, {}))
        if not state:
            return
        self.mqtt.publish(f"{self.mqtt_base}/{device.id}/state", json.dumps(state), retain=True)

    def mqtt_worker(self):
        """Reconnect and reannounce discovery; no credentials in logs or exports."""
        try:
            import paho.mqtt.client as mqtt
        except ImportError:
            self.mqtt_state = "unavailable: paho-mqtt missing"
            return
        while not self.stop.is_set():
            client = None
            try:
                token = os.environ.get("SUPERVISOR_TOKEN")
                if not token:
                    self.mqtt_state = "unavailable: no Supervisor service access"
                    return
                req = urllib.request.Request("http://supervisor/services/mqtt",
                                             headers={"Authorization": f"Bearer {token}"})
                with urllib.request.urlopen(req, timeout=5) as response:
                    service = json.load(response)["data"]
                # Hostname-scoped identity avoids client conflicts between HA installs.
                import hashlib
                instance = hashlib.sha256(socket.gethostname().encode()).hexdigest()[:12]
                base = f"control4_monitor/{instance}"
                self.mqtt_base = base
                client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"c4mon_{instance}")
                if service.get("username"):
                    client.username_pw_set(service["username"], service.get("password"))
                if service.get("ssl"):
                    client.tls_set()
                client.will_set(f"{base}/availability", "offline", retain=True)

                advertised = set()

                def connected(c, userdata, flags, reason_code, properties):
                    if reason_code != 0:
                        self.mqtt_state = "connection_rejected"
                        return
                    self.mqtt_state = "connected"
                    c.publish(f"{base}/availability", "online", retain=True)
                    with self.lock:
                        current_devices = list(self.devices)
                    current_ids = {d.id for d in current_devices}
                    for removed in advertised - current_ids:
                        for key, component in (("status", "sensor"), ("problem", "binary_sensor")):
                            c.publish(f"homeassistant/{component}/c4mon_{instance}_{removed}/{key}/config", "", retain=True)
                        c.publish(f"{base}/{removed}/state", "", retain=True)
                    advertised.clear()
                    advertised.update(current_ids)
                    for d in current_devices:
                        common = dict(state_topic=f"{base}/{d.id}/state",
                                      availability_topic=f"{base}/availability",
                                      device=dict(identifiers=[f"c4mon_{instance}_{d.id}"], name=d.name,
                                                  manufacturer="Control4" if d.kind != "network" else "Network"))
                        for key, template, name, component in (
                            ("status", "{{ value_json.state }}", "Monitor status", "sensor"),
                            ("problem", "{{ 'ON' if value_json.state in ['degraded', 'unreachable'] else ('OFF' if value_json.state == 'healthy' else 'None') }}", "Connection problem", "binary_sensor")):
                            config = common | dict(name=name, unique_id=f"c4mon_{instance}_{d.id}_{key}",
                                                   value_template=template,
                                                   expire_after=max(60, self.cfg["interval_seconds"] * 4))
                            if key == "problem":
                                config["device_class"] = "problem"
                            c.publish(f"homeassistant/{component}/c4mon_{instance}_{d.id}/{key}/config",
                                      json.dumps(config), retain=True)
                        self.publish(d)

                def disconnected(c, userdata, flags, reason_code, properties):
                    self.mqtt_state = "disconnected"

                client.on_connect, client.on_disconnect = connected, disconnected
                self.mqtt = client
                client.connect(service["host"], service.get("port", 1883), keepalive=30)
                client.loop_start()
                revision = self.device_revision
                while not self.stop.wait(1):
                    if revision != self.device_revision and self.mqtt_state == "connected":
                        connected(client, None, None, 0, None)
                        revision = self.device_revision
            except Exception:
                # Exceptions can contain service credentials; expose only a safe status.
                self.mqtt_state = "unavailable: check MQTT service"
                LOG.warning("MQTT unavailable; local monitoring continues")
            finally:
                if client:
                    try:
                        if self.stop.is_set():
                            info = client.publish(f"{base}/availability", "offline", retain=True)
                            info.wait_for_publish(timeout=2)
                        client.disconnect()
                        client.loop_stop()
                    except Exception:
                        pass
            if self.stop.wait(30):
                break

    def syslog_worker(self):
        """Source-IP allowlist, bounded datagrams, and per-source rate limits."""
        counts = defaultdict(lambda: (0, 0))
        sockets = []
        try:
            for family, bind in ((socket.AF_INET, ("0.0.0.0", 5514)),
                                 (socket.AF_INET6, ("::", 5514))):
                try:
                    sock = socket.socket(family, socket.SOCK_DGRAM)
                    if family == socket.AF_INET6:
                        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                    sock.bind(bind)
                    sock.setblocking(False)
                    sockets.append(sock)
                except OSError:
                    sock.close()
            if not sockets:
                self.syslog_state = "unavailable: cannot bind UDP 5514"
                return
            self.syslog_state = "listening; awaiting forwarded logs"
            import select
            while not self.stop.is_set():
                ready, _, _ = select.select(sockets, [], [], 0.5)
                for sock in ready:
                    data, addr = sock.recvfrom(8192)
                    source = addr[0]
                    with self.lock:
                        device = next((d for d in self.devices if d.host == source), None)
                    if device is None:
                        continue
                    second = int(time.monotonic())
                    prev, count = counts[source]
                    count = count + 1 if prev == second else 1
                    counts[source] = (second, count)
                    if count > 20:
                        self.dropped_logs += 1
                        continue
                    text = data.decode("utf-8", errors="replace").strip()
                    # Remove control characters; HTML always uses textContent.
                    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text)
                    now = time.time()
                    self.store.add(device.id, "syslog", {"source": source, "message": text,
                                                        "possibly_truncated": len(data) == 8192}, now)
                    priority = re.match(r"^<(\d{1,3})>", text)
                    if priority and 0 <= int(priority[1]) <= 191 and int(priority[1]) % 8 <= 3:
                        self.store.incident(device.id,
                            "Error-level syslog received; inspect captured messages",
                            now, trigger="syslog")
                    with self.lock:
                        if device.id in self.status:
                            self.status[device.id] = self.status[device.id] | {"last_syslog": now}
        except Exception:
            self.syslog_state = "receiver_failed"
            LOG.exception("Syslog receiver stopped")
        finally:
            for sock in sockets:
                sock.close()


def make_handler(monitor, supervisor_mode=True):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def json_response(self, value, status=200):
            body = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if supervisor_mode and self.client_address[0] != "172.30.32.2":
                self.send_error(403)
                return
            # A cross-origin page cannot send this header without a CORS preflight.
            if self.headers.get("X-Control4-Monitor") != "1" or self.path not in (
                    "/api/capture", "/api/devices", "/api/discover", "/api/log-connection", "/api/control4-logs", "/api/notifications", "/api/zigbee", "/api/incidents/clear"):
                self.send_error(403)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 4096:
                    raise ValueError("Invalid request length")
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError("Expected a JSON object")
                if self.path == "/api/incidents/clear":
                    if payload.get('confirm') is not True:
                        raise ValueError("Confirm clearing the saved incidents")
                    self.json_response({'cleared': monitor.store.clear_incidents(payload.get('ids'))})
                    return
                if self.path == "/api/zigbee":
                    try:
                        self.json_response(monitor.zigbee_api.configure(payload))
                    except (ValueError, AccessFailure) as error:
                        self.json_response({'error':str(error)},400)
                    except Exception:
                        self.json_response({'error':'Live Zigbee connection failed; check Director availability and Control4 sign-in.'},400)
                    return
                if self.path == "/api/notifications":
                    try:
                        value = monitor.notifications.test() if payload.get('action') == 'test' else monitor.notifications.configure(payload)
                        self.json_response(value)
                    except ValueError as error:
                        self.json_response({'error': str(error)}, 400)
                    except Exception:
                        self.json_response({'error': 'Could not hand the event to HA. Check the webhook URL and automation.'}, 400)
                    return
                if self.path == "/api/control4-logs":
                    try:
                        self.json_response(monitor.control4_logs.configure(payload))
                    except ValueError as error:
                        self.json_response({"error": str(error)}, 400)
                    except Exception:
                        self.json_response({"error": "Control4 log connection failed. Check management-service availability and device compatibility."}, 400)
                    return
                if self.path == "/api/log-connection":
                    try:
                        self.json_response(monitor.log_reader.configure(payload))
                    except ValueError as error:
                        self.json_response({"error": str(error)}, 400)
                    except Exception:
                        self.json_response({"error": "Connection failed. Check the SSH account, controller identity, log permissions and SFTP support."}, 400)
                    return
                if self.path == "/api/devices":
                    self.json_response({"devices": monitor.change_device(payload.get("action"), payload)})
                    return
                if self.path == "/api/discover":
                    if not monitor.discovery_lock.acquire(blocking=False):
                        self.json_response({"error": "A discovery search is already running"}, 409)
                        return
                    try:
                        with monitor.lock:
                            seeds = [d.host for d in monitor.devices]
                        result = discover(seeds)
                        current = {d["host"] for d in monitor.device_config()}
                        for device in result["devices"]:
                            device["already_added"] = device["host"] in current
                        self.json_response(result)
                    finally:
                        monitor.discovery_lock.release()
                    return
                device_id = payload["device"]
                if device_id not in monitor.status:
                    raise ValueError("Unknown device")
                incident = monitor.store.incident(device_id,
                    "Manual capture: device malfunction reported", manual=True)
                self.json_response({"incident": incident}, 201)
            except (ValueError, KeyError, TypeError, AttributeError) as error:
                self.json_response({"error": str(error)}, 400)
            except OSError:
                LOG.exception("Unable to save settings or run discovery")
                self.json_response({"error": "Unable to save settings or run discovery; check the add-on log"}, 500)

        def do_GET(self):
            # HA ingress connects from its fixed gateway address. Never trust a
            # spoofable X-Ingress header from an arbitrary peer.
            if supervisor_mode and self.client_address[0] != "172.30.32.2":
                self.send_error(403, "Use Home Assistant ingress")
                return
            path = urlsplit(self.path)
            query = parse_qs(path.query)
            try:
                download = False
                if path.path in ("/", "/index.html"):
                    body = Path(__file__).with_name("index.html").read_bytes()
                    content_type = "text/html; charset=utf-8"
                elif path.path == "/ui.js":
                    body = Path(__file__).with_name("ui.js").read_bytes()
                    content_type = "text/javascript; charset=utf-8"
                elif path.path == "/api/status":
                    body = json.dumps(monitor.snapshot()).encode()
                    content_type = "application/json"
                elif path.path == "/api/devices":
                    body = json.dumps({"devices": monitor.device_config()}).encode()
                    content_type = "application/json"
                elif path.path == "/api/records":
                    body = json.dumps(monitor.store.records(query.get("device", [None])[0])).encode()
                    content_type = "application/json"
                elif path.path == "/api/incidents":
                    body = json.dumps(monitor.store.incidents()).encode()
                    content_type = "application/json"
                elif path.path == "/api/export":
                    value = query.get("incident", [None])[0]
                    result = monitor.store.export(int(value) if value else None)
                    result["devices"] = [dict(id=d.id, name=d.name, host=d.host, kind=d.kind) for d in monitor.devices]
                    result["limitations"] = "Probe checks do not measure Zigbee health. Logs require configured forwarding or authenticated SFTP. Device log timestamps are collection times; original timestamps remain in messages."
                    body = json.dumps(result, indent=2).encode()
                    content_type, download = "application/json", True
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'self'")
                if download:
                    self.send_header("Content-Disposition", 'attachment; filename="control4-monitor-evidence.json"')
                self.end_headers()
                self.wfile.write(body)
            except (ValueError, KeyError):
                self.send_error(404)
            except (BrokenPipeError, ConnectionResetError):
                pass
    return Handler


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    options_path = Path(os.environ.get("OPTIONS_PATH", "/data/options.json"))
    cfg, devices = load_options(json.loads(options_path.read_text(encoding="utf-8")))
    monitor = Monitor(cfg, devices, Path(os.environ.get("DATA_PATH", "/data")))
    supervisor_mode = bool(os.environ.get("SUPERVISOR_TOKEN"))
    server = ThreadingHTTPServer(("0.0.0.0" if supervisor_mode else "127.0.0.1", 8099),
                                make_handler(monitor, supervisor_mode))
    workers = [threading.Thread(target=server.serve_forever, daemon=True),
               threading.Thread(target=monitor.log_reader.worker, daemon=True),
               threading.Thread(target=monitor.control4_logs.worker, daemon=True),
               threading.Thread(target=monitor.zigbee_api.worker, daemon=True),
               threading.Thread(target=monitor.notifications.worker, daemon=True)]
    if cfg["syslog_enabled"]:
        workers.append(threading.Thread(target=monitor.syslog_worker, daemon=True))
    if cfg["mqtt_enabled"]:
        workers.append(threading.Thread(target=monitor.mqtt_worker, daemon=True))
    for worker in workers:
        worker.start()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: monitor.stop.set())
    LOG.info("Monitoring %d configured devices; web interface on port 8099", len(devices))
    try:
        asyncio.run(monitor.run())
    finally:
        monitor.stop.set()
        server.shutdown()
        server.server_close()
        for worker in workers:
            worker.join(timeout=6)
        monitor.store.prune()
        monitor.store.close()


if __name__ == "__main__":
    main()
