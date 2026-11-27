"""Read-only server checks with bounded, content-free results."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import http.client
import ipaddress
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import time
from urllib.parse import urljoin, urlsplit

from . import __version__

SERVICES = ("codex-hub", "codex-hub-notifications", "nginx")
TIMERS = ("certbot-ip-renew", "codex-hub-maintenance", "codex-hub-database-backup")


def read_snapshot(path: Path, *, max_age: float = 900) -> dict:
    try:
        with path.open("rb") as handle:
            data = json.loads(handle.read(12001))
        collected = datetime.fromisoformat(data["collected_at"])
        if collected.tzinfo is None:
            raise ValueError("timestamp")
        age = (datetime.now(timezone.utc) - collected).total_seconds()
        if not -300 <= age <= max_age:
            return {"available": False, "category": "stale"}
        return data
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {"available": False, "category": "unavailable"}


def _origin(url: str) -> tuple:
    value = urlsplit(url)
    if value.scheme != "https" or not value.hostname or value.username or value.password:
        raise ValueError("HTTPS origin required")
    return value.hostname, value.port or 443


def _https_response(url: str, timeout: float) -> tuple:
    value = urlsplit(url)
    connection = http.client.HTTPSConnection(
        value.hostname, value.port or 443, timeout=timeout,
        context=ssl.create_default_context(),
    )
    try:
        connection.connect()
        expires = ssl.cert_time_to_seconds(connection.sock.getpeercert()["notAfter"])
        path = value.path or "/"
        if value.query:
            path += "?" + value.query
        connection.request("GET", path, headers={"User-Agent": "HubServerHealth/1"})
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read(4096), expires
    finally:
        connection.close()


def probe_entry(base: str, path: str, *, health: bool = False) -> dict:
    """Check every redirect before connecting, including scheme, host and port."""
    start = time.monotonic()
    try:
        origin = _origin(base)
        mount = urlsplit(base).path.rstrip("/")
        url = urljoin(base, path)
        minimum_hours = 168
        try:
            ipaddress.ip_address(origin[0])
            minimum_hours = 48
        except ValueError:
            pass
        visited = set()
        expires = float("inf")
        for _ in range(7):
            if urlsplit(url).scheme != "https" or _origin(url) != origin:
                return {"ok": False, "category": "redirect_origin"}
            if url in visited:
                return {"ok": False, "category": "redirect_loop"}
            visited.add(url)
            remaining = 25 - (time.monotonic() - start)
            if remaining <= 0:
                raise TimeoutError()
            status, headers, body, expiry = _https_response(url, min(6, remaining))
            headers = {key.lower(): value for key, value in headers.items()}
            expires = min(expires, expiry)
            if status in (301, 302, 303, 307, 308) and headers.get("location"):
                url = urljoin(url, headers["location"])
                continue
            if status != 200:
                return {"ok": False, "category": "http_status", "status": status}
            if health:
                value = json.loads(body)
                valid = urlsplit(url).path == mount + "/healthz" and isinstance(value, dict) and value.get("ok") is True
            else:
                valid = urlsplit(url).path == mount + "/login" and headers.get("x-hub-page") == __version__
            if not valid:
                return {"ok": False, "category": "unexpected_page"}
            hours = round((expires - time.time()) / 3600, 1)
            return {
                "ok": hours >= minimum_hours,
                "category": "ok" if hours >= minimum_hours else "certificate_expiring",
                "certificate_hours": hours,
                "seconds": round(time.monotonic() - start, 3),
                "redirects": len(visited) - 1,
            }
        return {"ok": False, "category": "redirect_limit"}
    except ssl.SSLCertVerificationError:
        return {"ok": False, "category": "certificate_invalid"}
    except (OSError, http.client.HTTPException):
        return {"ok": False, "category": "connection_failed"}
    except (ValueError, KeyError, TypeError):
        return {"ok": False, "category": "invalid_response"}


def unit_check(unit: str, *, timer: bool = False) -> dict:
    try:
        result = subprocess.run(
            ["systemctl", "show", unit, "--property=LoadState,ActiveState,Result"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        state = values.get("ActiveState", "unknown")
        if state not in {"active", "inactive", "failed", "activating", "deactivating"}:
            state = "unknown"
        ok = result.returncode == 0 and values.get("LoadState") == "loaded"
        ok = ok and values.get("Result", "success") == "success"
        ok = ok and (state == "active" if timer or unit.removesuffix(".service") in SERVICES else state in {"inactive", "active"})
        return {"ok": ok, "category": "ok" if ok else "unit_unhealthy", "state": state}
    except (OSError, subprocess.TimeoutExpired):
        return {"ok": False, "category": "unavailable"}


def collect_health(base: str, compatibility_base: str, data_dir: Path) -> dict:
    probes = {
        "public_home": (base, "/"),
        "public_mount": (base, urlsplit(base).path.rstrip("/")),
        "public_health": (base, urlsplit(base).path.rstrip("/") + "/healthz"),
    }
    if compatibility_base:
        probes["compatibility_mount"] = (compatibility_base, urlsplit(compatibility_base).path.rstrip("/"))
    with ThreadPoolExecutor(max_workers=4) as pool:
        pending = {name: pool.submit(probe_entry, target, path, health=name == "public_health")
                   for name, (target, path) in probes.items()}
        checks = {name: future.result() for name, future in pending.items()}
    for name in SERVICES:
        checks[name] = unit_check(name + ".service")
    for name in TIMERS:
        checks[name + ".timer"] = unit_check(name + ".timer", timer=True)
        checks[name + ".service"] = unit_check(name + ".service")
    try:
        disk = shutil.disk_usage(data_dir)
        checks["disk"] = {"ok": disk.free >= 2 * 1024 ** 3 and disk.free / disk.total > 0.1,
                          "free_gib": round(disk.free / 1024 ** 3, 2),
                          "used_percent": round(100 * disk.used / disk.total, 1)}
        stats = os.statvfs(data_dir)
        checks["inodes"] = {"ok": stats.f_favail / stats.f_files > 0.1}
        memory = {line.split(":")[0]: int(line.split()[1])
                  for line in Path("/proc/meminfo").read_text().splitlines() if ":" in line}
        checks["memory"] = {"ok": memory["MemAvailable"] / memory["MemTotal"] > 0.1,
                            "available_mib": round(memory["MemAvailable"] / 1024)}
    except (OSError, ValueError, KeyError, AttributeError, ZeroDivisionError):
        checks["resources"] = {"ok": False, "category": "unavailable"}
    backup = read_snapshot(data_dir / "server-backup.json", max_age=30 * 3600)
    checks["database_backup"] = {"ok": backup.get("verified") is True,
                                 "category": "ok" if backup.get("verified") is True else "missing_or_stale"}
    failures = sorted(name for name, value in checks.items() if not value["ok"])
    return {"collected_at": datetime.now(timezone.utc).isoformat(),
            "available": True, "ok": not failures, "failures": failures, "checks": checks}


def record_health(path: Path, report: dict) -> bool:
    previous = read_snapshot(path)
    old_counts = previous.get("failure_counts", {})
    counts = {name: min(int(old_counts.get(name, 0)) + 1, 1000) for name in report["failures"]}
    report["failure_counts"] = counts
    report["confirmed_failures"] = sorted(name for name, count in counts.items() if count >= 2)
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(report, separators=(",", ":")), encoding="utf-8")
    pending.replace(path)
    changed = report["confirmed_failures"] != previous.get("confirmed_failures")
    if changed:
        print(json.dumps({"server_health": "degraded" if report["confirmed_failures"] else "healthy",
                          "failures": report["confirmed_failures"]}))
    return not report["confirmed_failures"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    base = os.environ.get("CODEX_HUB_PUBLIC_URL", "")
    compatibility = os.environ.get("CODEX_HUB_COMPATIBILITY_URL", "")
    data_dir = Path(os.environ.get("CODEX_HUB_DATA_DIR", "/var/lib/codex-hub"))
    return int(not record_health(args.output, collect_health(base, compatibility, data_dir)))


if __name__ == "__main__":
    raise SystemExit(main())
