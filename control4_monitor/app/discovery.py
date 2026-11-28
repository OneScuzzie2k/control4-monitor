"""Bounded SDDP search; announcements are untrusted device metadata only."""
import ipaddress
import json
import re
import socket
import time

GROUP = ("239.255.255.250", 1902)
SEARCH = 'SEARCH * SDDP/1.0\r\nHost: "{host}:{port}"\r\n\r\n'


def parse_response(packet, source):
    if len(packet) > 16384:
        return None
    lines = packet.decode("utf-8", errors="replace").splitlines()
    if not lines or not (lines[0].startswith("SDDP/1.0 200") or
                         lines[0].startswith("NOTIFY ALIVE SDDP/1.0")):
        return None
    headers = {}
    for line in lines[1:]:
        key, sep, value = line.partition(":")
        if not sep:
            continue
        value = value.strip()
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            pass
        headers[key.lower().strip()] = str(value)[:200]
    dtype = headers.get("type", "")
    desc = (dtype + " " + headers.get("model", "")).lower()
    if any(x in desc for x in ("touchscreen", "glassedge")):
        kind = "screen"
    elif re.search(r"control4_(ea|core|ca|hc)\w*", desc):
        kind = "controller"
    else:
        return None  # Do not turn unrelated SDDP TVs/receivers into controllers.
    address = ipaddress.ip_address(source)
    if not address.is_private or address.is_loopback or address.is_multicast or address.is_unspecified:
        return None
    return dict(host=str(address), name=headers.get("host") or headers.get("model") or dtype,
                kind=kind, model=headers.get("model", ""), device_type=dtype,
                firmware=headers.get("software-version", headers.get("version", "")),
                tcp_ports="", ping=True)


def discover(seeds=(), wait_seconds=4):
    """Search multicast plus configured IPs; never scan arbitrary subnets."""
    results = {}
    errors = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        ipv4_seeds = [host for host in seeds if ipaddress.ip_address(host).version == 4]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
            route.connect((ipv4_seeds[0], 1902) if ipv4_seeds else GROUP)
            local_ip = route.getsockname()[0]
        sock.bind((local_ip, 0))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(local_ip))
        sock.settimeout(0.25)
        destinations = [GROUP]
        destinations += [(host, 1902) for host in ipv4_seeds]
        packet = SEARCH.format(host=local_ip, port=sock.getsockname()[1]).encode()
        for destination in destinations:
            try:
                sock.sendto(packet, destination)
            except OSError:
                errors.append("A discovery request could not be sent")
        deadline = time.monotonic() + wait_seconds
        packets = 0
        while time.monotonic() < deadline and packets < 1000:
            try:
                packet, source = sock.recvfrom(16385)
            except socket.timeout:
                continue
            except ConnectionResetError:
                continue  # Windows reports an ICMP rejection for unicast seeds.
            packets += 1
            result = parse_response(packet, source[0])
            if result:
                results[result["host"]] = result
    return dict(devices=sorted(results.values(), key=lambda d: d["host"]),
                notice="Discovery finds responding controllers/screens on reachable networks. VLANs or container multicast filtering can hide devices; you can always add an IP manually.",
                errors=errors)
