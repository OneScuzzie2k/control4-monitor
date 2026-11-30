"""Configuration, bounded evidence store, and debounced device health.

Stores probe results, explicitly forwarded logs and opt-in SFTP log reads.
Credentials are managed separately and never written to the evidence store.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Device:
    name: str
    host: str
    kind: str
    ports: tuple[int, ...]
    ping: bool

    @property
    def id(self):
        return hashlib.sha256(self.host.encode()).hexdigest()[:16]


def load_options(raw):
    """Reject malformed targets instead of passing arbitrary input to ping."""
    defaults = dict(interval_seconds=10, timeout_seconds=2, failure_threshold=3,
                    recovery_threshold=2, retention_minutes=60,
                    incident_post_minutes=10, max_incidents=20,
                    max_buffer_mb=32, mqtt_enabled=True, syslog_enabled=True)
    limits = dict(interval_seconds=(5, 300), timeout_seconds=(1, 10),
                  failure_threshold=(1, 12), recovery_threshold=(1, 12),
                  retention_minutes=(15, 240), incident_post_minutes=(1, 60),
                  max_incidents=(1, 100), max_buffer_mb=(8, 128))
    cfg = {**defaults, **raw}
    for key, (low, high) in limits.items():
        if type(cfg[key]) is not int or not low <= cfg[key] <= high:
            raise ValueError(f"{key} must be an integer between {low} and {high}")
    for key in ("mqtt_enabled", "syslog_enabled"):
        if type(cfg[key]) is not bool:
            raise ValueError(f"{key} must be a boolean")
    devices, seen = [], set()
    for item in raw.get("devices", []):
        host = str(ipaddress.ip_address(item["host"].strip()))
        if host in seen:
            raise ValueError("Device IPs must be unique")
        seen.add(host)
        address = ipaddress.ip_address(host)
        if address.is_multicast or address.is_unspecified or address.is_loopback:
            raise ValueError("Device IP must be a unicast address on your network")
        name = item.get("name", "").strip()
        if not name or len(name) > 100:
            raise ValueError("Every device needs a name of 1–100 characters")
        kind = item.get("kind", "controller")
        if kind not in ("controller", "screen", "network"):
            raise ValueError("kind must be controller, screen or network")
        ports_raw = item.get("tcp_ports", "")
        if not isinstance(ports_raw, str) or not re.fullmatch(r"[\d,\s]*", ports_raw):
            raise ValueError("tcp_ports must be comma-separated port numbers or empty")
        ports = tuple(sorted(set(int(p.strip()) for p in ports_raw.split(",") if p.strip())))
        if any(not 1 <= p <= 65535 for p in ports) or len(ports) > 8:
            raise ValueError("Use up to eight TCP ports, each between 1 and 65535")
        ping = item.get("ping", True)
        if type(ping) is not bool or not (ping or ports):
            raise ValueError("Enable ping or configure at least one TCP port")
        devices.append(Device(name, host, kind, ports, ping))
    if len(devices) > 100:
        raise ValueError("Maximum 100 devices")
    return cfg, devices


class Health:
    """Confirm failures/recovery without claiming that TCP proves Zigbee health."""
    def __init__(self, failures=3, recoveries=2):
        self.failures, self.recoveries = failures, recoveries
        self.state = "unknown"
        self.bad = self.good = 0

    def update(self, sample):
        checks = ([sample["ping"]["ok"]] if sample.get("ping") else [])
        checks += [p["ok"] for p in sample.get("tcp", {}).values()]
        healthy = bool(checks) and all(checks)
        candidate = "healthy" if healthy else (
            "unreachable" if checks and not any(checks) else "degraded")
        old = self.state
        if healthy:
            self.good += 1
            self.bad = 0
            if self.good >= self.recoveries:
                self.state = "healthy"
        else:
            self.bad += 1
            self.good = 0
            if self.bad >= self.failures:
                self.state = candidate
        return old, self.state


class Store:
    """SQLite ring buffer plus bounded per-incident copies of correlated evidence."""
    def __init__(self, path: Path, cfg):
        self.cfg = cfg
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA auto_vacuum=INCREMENTAL;
            CREATE TABLE IF NOT EXISTS records (
                id INTEGER PRIMARY KEY, ts REAL NOT NULL, device TEXT NOT NULL,
                kind TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS records_ts ON records(ts);
            CREATE TABLE IF NOT EXISTS incidents (
                id INTEGER PRIMARY KEY, ts REAL NOT NULL, device TEXT NOT NULL,
                reason TEXT NOT NULL, capture_until REAL NOT NULL,
                trigger TEXT NOT NULL DEFAULT 'network',
                recovered_at REAL, truncated INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS evidence (
                id INTEGER PRIMARY KEY, incident INTEGER NOT NULL, ts REAL NOT NULL,
                device TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS evidence_incident ON evidence(incident);
            CREATE TABLE IF NOT EXISTS store_state (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
        """)
        # A restart is an observation gap, not proof that an open outage recovered.
        self.prune()

    @property
    def limit(self):
        return self.cfg["max_buffer_mb"] * 1024 * 1024

    def _trim(self, table, condition="", args=(), budget=None):
        """Bound UTF-8 payload + conservative row overhead, including copied data."""
        budget = self.limit if budget is None else budget
        rows = self.db.execute(
            f"SELECT id, length(CAST(payload AS BLOB)) + 128 AS size FROM {table} "
            f"{condition} ORDER BY id DESC", args)
        total, cutoff = 0, None
        for row in rows:
            total += row["size"]
            if total > budget:
                cutoff = row["id"]
                break
        if cutoff is not None:
            clause = condition + (" AND " if condition else " WHERE ") + "id <= ?"
            self.db.execute(f"DELETE FROM {table} {clause}", (*args, cutoff))
            return True
        return False

    def add(self, device, kind, payload, ts=None):
        now = time.time() if ts is None else ts
        encoded = json.dumps(payload, ensure_ascii=False)
        if len(encoded.encode()) > 32768:
            raise ValueError("Record exceeds maximum size")
        with self.lock, self.db:
            self.db.execute("INSERT INTO records(ts,device,kind,payload) VALUES(?,?,?,?)",
                            (now, device, kind, encoded))
            active = self.db.execute(
                "SELECT id FROM incidents WHERE capture_until >= ?", (now,)).fetchall()
            for incident in active:
                self.db.execute(
                    "INSERT INTO evidence(incident,ts,device,kind,payload) VALUES(?,?,?,?,?)",
                    (incident["id"], now, device, kind, encoded))

    def incident(self, device, reason, ts=None, manual=False, trigger="network"):
        now = time.time() if ts is None else ts
        trigger = "manual" if manual else trigger
        with self.lock, self.db:
            # Keep one open incident per host, even if the process restarts.
            existing = None if manual else self.db.execute(
                "SELECT id FROM incidents WHERE device=? AND recovered_at IS NULL AND trigger=? "
                "AND (trigger IN ('network','management','zigbee') OR capture_until>=?) ORDER BY id DESC LIMIT 1",
                (device, trigger, now)).fetchone()
            if existing:
                return existing["id"]
            # Never reuse IDs after clearing: notification deduplication retains them.
            previous = self.db.execute("SELECT value FROM store_state WHERE key='incident_id'").fetchone()
            latest = self.db.execute("SELECT COALESCE(MAX(id),0) FROM incidents").fetchone()[0]
            incident_id = max(previous[0] if previous else 0, latest) + 1
            self.db.execute("INSERT OR REPLACE INTO store_state(key,value) VALUES('incident_id',?)", (incident_id,))
            self.db.execute(
                "INSERT INTO incidents(id,ts,device,reason,capture_until,trigger) VALUES(?,?,?,?,?,?)",
                (incident_id, now, device, reason, now + self.cfg["incident_post_minutes"] * 60,
                 trigger))
            self.db.execute("""INSERT INTO evidence(incident,ts,device,kind,payload)
                SELECT ?,ts,device,kind,payload FROM records WHERE ts>=? AND ts<=? ORDER BY id""",
                (incident_id, now - self.cfg["retention_minutes"] * 60, now))
            self._prune_incidents()
            return incident_id

    def recover(self, device, ts=None, trigger='network'):
        now = time.time() if ts is None else ts
        with self.lock, self.db:
            # Start a new post-recovery capture, even after a lengthy outage.
            active = self.db.execute(
                "SELECT id FROM incidents WHERE device=? AND recovered_at IS NULL AND trigger=?", (device, trigger)).fetchall()
            for row in active:
                self.db.execute("UPDATE incidents SET recovered_at=?,capture_until=? WHERE id=?",
                                (now, now + self.cfg["incident_post_minutes"] * 60, row["id"]))
                self.db.execute("""INSERT INTO evidence(incident,ts,device,kind,payload)
                    SELECT ?,ts,device,kind,payload FROM records r WHERE ts>=? AND ts<=?
                    AND NOT EXISTS (SELECT 1 FROM evidence e WHERE e.incident=? AND
                        e.ts=r.ts AND e.device=r.device AND e.kind=r.kind AND e.payload=r.payload)""",
                    (row["id"], now - 60, now, row["id"]))

    def _prune_incidents(self):
        keep = self.cfg["max_incidents"]
        self.db.execute("DELETE FROM incidents WHERE id NOT IN (SELECT id FROM incidents ORDER BY id DESC LIMIT ?)", (keep,))
        self.db.execute("DELETE FROM evidence WHERE incident NOT IN (SELECT id FROM incidents)")
        for row in self.db.execute("SELECT id FROM incidents").fetchall():
            if self._trim("evidence", "WHERE incident=?", (row["id"],)):
                self.db.execute("UPDATE incidents SET truncated=1 WHERE id=?", (row["id"],))

    def prune(self, ts=None):
        now = time.time() if ts is None else ts
        with self.lock, self.db:
            self.db.execute("DELETE FROM records WHERE ts<?", (now - self.cfg["retention_minutes"] * 60,))
            self._trim("records")
            self._prune_incidents()
            self.db.execute("PRAGMA incremental_vacuum(256)")
        with self.lock:
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def records(self, device=None, limit=500):
        with self.lock:
            sql, args = "SELECT ts,device,kind,payload FROM records", []
            if device:
                sql += " WHERE device=?"
                args.append(device)
            rows = self.db.execute(sql + " ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
            return [dict(r) | {"payload": json.loads(r["payload"])} for r in rows]

    def incidents(self):
        with self.lock:
            return [dict(r) for r in self.db.execute("SELECT * FROM incidents ORDER BY id DESC")]

    def clear_incidents(self, ids):
        if not isinstance(ids, list) or not 1 <= len(ids) <= 100 or any(type(i) is not int or i < 1 for i in ids):
            raise ValueError("Choose the saved incidents to clear")
        with self.lock, self.db:
            # Preserve the high-water mark for databases created before this feature.
            latest = self.db.execute("SELECT COALESCE(MAX(id),0) FROM incidents").fetchone()[0]
            self.db.execute("INSERT INTO store_state(key,value) VALUES('incident_id',?) "
                            "ON CONFLICT(key) DO UPDATE SET value=MAX(value,excluded.value)", (latest,))
            placeholders = ','.join('?' for _ in ids)
            self.db.execute(f"DELETE FROM evidence WHERE incident IN ({placeholders})", ids)
            result = self.db.execute(f"DELETE FROM incidents WHERE id IN ({placeholders})", ids)
            return result.rowcount

    def export(self, incident_id=None):
        with self.lock:
            if incident_id is None:
                rows = self.db.execute("SELECT ts,device,kind,payload FROM records ORDER BY id").fetchall()
                meta = {"type": "rolling_buffer", "retention_minutes": self.cfg["retention_minutes"]}
            else:
                incident = self.db.execute("SELECT * FROM incidents WHERE id=?", (incident_id,)).fetchone()
                if incident is None:
                    raise KeyError(incident_id)
                rows = self.db.execute(
                    "SELECT ts,device,kind,payload FROM evidence WHERE incident=? ORDER BY ts,id", (incident_id,)).fetchall()
                meta = dict(incident)
            data = [dict(r) | {"payload": json.loads(r["payload"])} for r in rows]
            return {"metadata": meta, "records": data}

    def close(self):
        with self.lock:
            self.db.close()
