"""Common configuration and network helpers for the multi-modem proxy setup."""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import socket
import struct
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "modems.json"

DEFAULT_SETTINGS: dict[str, Any] = {
    # HTTP API (Flask)
    "api_host": "127.0.0.1",
    "api_port": 5000,
    "api_key": "",
    "api_require_key": True,
    "api_allow_local_without_key": True,
    "status_timeout": 2.0,
    "http_timeout": 10.0,
    # Proxy listeners
    "proxy_bind_host": "0.0.0.0",
    "proxy_auth_required": True,
    "public_ip": "",
    "proxy_connect_timeout": 30.0,
    "proxy_idle_timeout": 300.0,
    "http_read_timeout": 120.0,
    # Network switch timing (seconds)
    "switch_wait_3g_seconds": 60.0,
    "switch_wait_auto_seconds": 90.0,
    "switch_poll_interval": 2.0,
    # Background health monitor and persistent event logs
    "monitor_enabled": True,
    "monitor_interval_seconds": 60.0,
    "monitor_status_timeout": 2.0,
    "monitor_proxy_check": True,
    "monitor_proxy_check_interval_seconds": 300.0,
    "monitor_proxy_timeout_seconds": 8.0,
    "monitor_heartbeat_seconds": 1800.0,
    "log_max_bytes": 10485760,
    "log_backup_count": 5,
}


class ConfigError(ValueError):
    pass


def get_config_path(explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_path = os.environ.get("MODEMS_CONFIG")
    if env_path:
        return Path(env_path).expanduser().resolve()
    return DEFAULT_CONFIG_PATH


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    """Load modems.json, merge default settings and validate entries."""
    cfg_path = Path(path) if path is not None else get_config_path()
    if not cfg_path.exists():
        raise ConfigError(f"Config file not found: {cfg_path}")
    with cfg_path.open("r", encoding="utf-8-sig") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict):
        raise ConfigError("Config root must be a JSON object")

    settings = dict(DEFAULT_SETTINGS)
    user_settings = raw.get("settings") or {}
    if not isinstance(user_settings, dict):
        raise ConfigError("'settings' must be a JSON object")
    settings.update(user_settings)

    modems_raw = raw.get("modems")
    if not isinstance(modems_raw, list) or not modems_raw:
        raise ConfigError("'modems' must be a non-empty list")

    seen_ids: set[str] = set()
    seen_ports: set[int] = set()
    seen_ips: set[str] = set()
    seen_numbers: set[int] = set()
    modems: list[dict[str, Any]] = []
    for index, item in enumerate(modems_raw):
        if not isinstance(item, dict):
            raise ConfigError(f"modems[{index}] must be an object")
        modem_id = str(item.get("id", "")).strip()
        if not modem_id:
            raise ConfigError(f"modems[{index}].id is required")
        if modem_id in seen_ids:
            raise ConfigError(f"Duplicate modem id: {modem_id}")
        seen_ids.add(modem_id)

        modem_ip = str(item.get("modem_ip", "")).strip()
        try:
            ip_obj = ipaddress.ip_address(modem_ip)
        except ValueError as exc:
            raise ConfigError(f"{modem_id}: invalid modem_ip {modem_ip!r}") from exc
        if ip_obj.version != 4:
            raise ConfigError(f"{modem_id}: only IPv4 is supported for modem_ip")
        if modem_ip in seen_ips:
            raise ConfigError(f"Duplicate modem_ip: {modem_ip}")
        seen_ips.add(modem_ip)

        try:
            proxy_port = int(item.get("proxy_port"))
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"{modem_id}: invalid proxy_port") from exc
        if not (1 <= proxy_port <= 65535):
            raise ConfigError(f"{modem_id}: proxy_port out of range")
        if proxy_port in seen_ports:
            raise ConfigError(f"Duplicate proxy_port: {proxy_port}")
        seen_ports.add(proxy_port)

        source_ip = str(item.get("source_ip") or "").strip()
        if source_ip:
            try:
                if ipaddress.ip_address(source_ip).version != 4:
                    raise ValueError
            except ValueError as exc:
                raise ConfigError(f"{modem_id}: invalid source_ip {source_ip!r}") from exc

        subnet_prefix = int(item.get("subnet_prefix", 24))
        if not (8 <= subnet_prefix <= 30):
            raise ConfigError(f"{modem_id}: subnet_prefix must be between 8 and 30")

        number_raw = item.get("number")
        if number_raw is None or str(number_raw).strip() == "":
            parts = modem_ip.split(".")
            number = int(parts[2]) if parts[0] == "192" and parts[1] == "168" else None
        else:
            try:
                number = int(number_raw)
            except (TypeError, ValueError) as exc:
                raise ConfigError(f"{modem_id}: invalid number {number_raw!r}") from exc
            if not (1 <= number <= 2540):
                raise ConfigError(f"{modem_id}: number must be a positive integer")
        if number is not None:
            if number in seen_numbers:
                raise ConfigError(f"Duplicate modem number: {number}")
            seen_numbers.add(number)

        username = str(item.get("username") or "").strip()
        password = str(item.get("password") or "")
        if ":" in username:
            raise ConfigError(f"{modem_id}: username must not contain ':'")
        if "\r" in username or "\n" in username or "\r" in password or "\n" in password:
            raise ConfigError(f"{modem_id}: invalid characters in proxy credentials")

        modems.append(
            {
                "id": modem_id,
                "number": number,
                "modem_ip": modem_ip,
                "proxy_port": proxy_port,
                "source_ip": source_ip,
                "subnet_prefix": subnet_prefix,
                "expected_imei": str(item.get("expected_imei") or "").strip(),
                "username": username,
                "password": password,
                "enabled": bool(item.get("enabled", True)),
            }
        )

    if settings.get("proxy_auth_required", True):
        for modem in modems:
            if not modem.get("enabled", True):
                continue
            if not modem["username"] or not modem["password"]:
                raise ConfigError(
                    f"{modem['id']}: username and password are required "
                    "(set proxy_auth_required=false to disable proxy auth)"
                )

    return {"settings": settings, "modems": modems, "path": str(cfg_path)}


def get_local_ipv4_addresses() -> list[str]:
    """Return active IPv4 addresses of this machine (best effort, stdlib only)."""
    found: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = info[4][0]
            if addr and not addr.startswith("127."):
                found.add(addr)
    except OSError:
        pass
    try:
        for addr in socket.gethostbyname_ex(socket.gethostname())[2]:
            if addr and not addr.startswith("127."):
                found.add(addr)
    except OSError:
        pass
    return sorted(found, key=lambda x: ipaddress.ip_address(x))


def resolve_source_ip(modem: dict[str, Any], local_ips: list[str] | None = None) -> str | None:
    """Return local interface IPv4 that belongs to the modem's LAN subnet."""
    explicit = str(modem.get("source_ip") or "").strip()
    if explicit:
        return explicit
    modem_ip = str(modem["modem_ip"])
    prefix = int(modem.get("subnet_prefix", 24))
    try:
        network = ipaddress.ip_network(f"{modem_ip}/{prefix}", strict=False)
    except ValueError:
        return None
    candidates = []
    for addr in local_ips if local_ips is not None else get_local_ipv4_addresses():
        try:
            ip_obj = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if ip_obj.version == 4 and ip_obj in network and str(ip_obj) != modem_ip:
            candidates.append(str(ip_obj))
    if not candidates:
        return None
    return sorted(candidates, key=lambda x: ipaddress.ip_address(x))[0]


def get_ipv4_interface_index(source_ip: str) -> int | None:
    """Return Windows interface index owning source_ip (via iphlpapi GetIpAddrTable)."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _MibIpAddrRow(ctypes.Structure):
            _fields_ = [
                ("dwAddr", wintypes.DWORD),
                ("dwIndex", wintypes.DWORD),
                ("dwMask", wintypes.DWORD),
                ("dwBCastAddr", wintypes.DWORD),
                ("dwReasmSize", wintypes.DWORD),
                ("unused1", wintypes.USHORT),
                ("wType", wintypes.USHORT),
            ]

        iphlpapi = ctypes.windll.iphlpapi
        size = wintypes.DWORD(0)
        iphlpapi.GetIpAddrTable(None, ctypes.byref(size), 0)
        if size.value <= 0:
            return None
        buf = ctypes.create_string_buffer(size.value)
        if iphlpapi.GetIpAddrTable(buf, ctypes.byref(size), 0) != 0:
            return None
        count = struct.unpack_from("<I", buf.raw, 0)[0]
        row_size = ctypes.sizeof(_MibIpAddrRow)
        for index in range(count):
            offset = 4 + index * row_size
            if offset + row_size > len(buf.raw):
                break
            row = _MibIpAddrRow.from_buffer_copy(buf.raw, offset)
            addr = socket.inet_ntoa(struct.pack("<I", row.dwAddr))
            if addr == source_ip:
                return int(row.dwIndex)
    except Exception:  # noqa: BLE001 - optional OS-specific optimization
        return None
    return None


def force_socket_to_interface(sock: socket.socket, source_ip: str) -> bool:
    """Force outgoing packets of a bound socket to the interface owning source_ip.

    On Windows this sets IP_UNICAST_IF (option 31). It keeps modem proxies
    working even when another VPN client (e.g. Outline TAP) changes the default
    route. Returns True when the option was applied.
    """
    if os.name != "nt":
        return False
    if_index = get_ipv4_interface_index(source_ip)
    if not if_index:
        return False
    try:
        # Winsock IP_UNICAST_IF = 31, interface index is passed in network byte order.
        sock.setsockopt(socket.IPPROTO_IP, 31, struct.pack("!I", if_index))
        return True
    except OSError:
        return False


def selected_modems(config: dict[str, Any], ids: list[str] | None = None) -> list[dict[str, Any]]:
    modems = [m for m in config["modems"] if m.get("enabled", True)]
    if ids:
        wanted = [i.strip() for i in ids if i.strip()]
        by_id = {m["id"]: m for m in modems}
        unknown = [i for i in wanted if i not in by_id]
        if unknown:
            raise ConfigError(f"Unknown modem id(s): {', '.join(unknown)}")
        modems = [by_id[i] for i in wanted]
    return modems


def add_common_args(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument(
        "--config",
        default=None,
        help="Path to modems.json (default: next to script or MODEMS_CONFIG env)",
    )
    return parser
