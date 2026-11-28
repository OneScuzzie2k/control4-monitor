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

LOG = logging.getLogger("control4_monitor")


async def ping(host, timeout):
    started = time.monotonic()
    proc = None
    try:
        # Targets have already been validated as numeric IP addresses.
        proc = await asyncio.create_subprocess_exec(
            "ping", "-n", "-c", "1", "-W", str(timeout), host,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        code = await asyncio.wait_for(proc.wait(), timeout + 1)
        return {"ok": code == 0, "ms": round((time.monotonic() - started) * 1000, 1),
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

    def snapshot(self):
        with self.lock:
            return dict(devices=list(self.status.values()), mqtt=self.mqtt_state,
                        syslog=self.syslog_state, started_at=self.started_at,
                        last_cycle=self.last_cycle, dropped_logs=self.dropped_logs,
                        retention_minutes=self.cfg["retention_minutes"],
                        notice="Reachability and TCP checks do not measure Zigbee or prove Director is functioning.")

    async def sample(self, device):
        tests = ([ping(device.host, self.cfg["timeout_seconds"])] if device.ping else [])
        tests += [tcp_probe(device.host, p, self.cfg["timeout_seconds"]) for p in device.ports]
        results = await asyncio.gather(*tests)
        sample = dict(ping=results[0] if device.ping else None,
                      tcp={str(p): r for p, r in zip(device.ports, results[1:] if device.ping else results)})
        old, state = self.health[device.id].update(sample)
        now = time.time()
        sample.update(state=state, host=device.host, name=device.name)
        self.store.add(device.id, "probe", sample, now)
        with self.lock:
            self.status[device.id] = self.status[device.id] | dict(
                state=state, last_sample=now, checks=sample,
                consecutive_failures=self.health[device.id].bad)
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
            await asyncio.gather(*(self.sample(d) for d in self.devices))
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
            state = dict(self.status[device.id])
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

                def connected(c, userdata, flags, reason_code, properties):
                    if reason_code != 0:
                        self.mqtt_state = "connection_rejected"
                        return
                    self.mqtt_state = "connected"
                    c.publish(f"{base}/availability", "online", retain=True)
                    for d in self.devices:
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
                while not self.stop.wait(1):
                    pass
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
        allowed = {d.host: d for d in self.devices}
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
                    if source not in allowed:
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
                    device = allowed[source]
                    now = time.time()
                    self.store.add(device.id, "syslog", {"source": source, "message": text,
                                                        "possibly_truncated": len(data) == 8192}, now)
                    priority = re.match(r"^<(\d{1,3})>", text)
                    if priority and 0 <= int(priority[1]) <= 191 and int(priority[1]) % 8 <= 3:
                        self.store.incident(device.id,
                            "Error-level syslog received; inspect captured messages",
                            now, trigger="syslog")
                    with self.lock:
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

        def do_POST(self):
            if supervisor_mode and self.client_address[0] != "172.30.32.2":
                self.send_error(403)
                return
            # A cross-origin page cannot send this header without a CORS preflight.
            if self.headers.get("X-Control4-Monitor") != "1" or self.path != "/api/capture":
                self.send_error(403)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 1024:
                    raise ValueError("Invalid request length")
                payload = json.loads(self.rfile.read(length))
                device_id = payload["device"]
                if device_id not in monitor.status:
                    raise ValueError("Unknown device")
                incident = monitor.store.incident(device_id,
                    "Manual capture: device malfunction reported", manual=True)
                body = json.dumps({"incident": incident}).encode()
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (ValueError, KeyError, TypeError):
                self.send_error(400)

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
                elif path.path == "/api/status":
                    body = json.dumps(monitor.snapshot()).encode()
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
                    result["limitations"] = "Probe checks do not measure Zigbee health. Syslog contains only messages explicitly forwarded to this receiver."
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
                self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'self'")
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
    workers = [threading.Thread(target=server.serve_forever, daemon=True)]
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
