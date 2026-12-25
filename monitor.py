"""Background health monitor: keeps state snapshots and change events."""

from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any
from urllib.parse import quote

import requests

from hilink import HiLinkClient, xml_value
from modem_common import get_local_ipv4_addresses, resolve_source_ip
from modem_logs import EVENT_LOG, LOG_DIR, ensure_log_dir

logger = logging.getLogger("modem_monitor")

WATCH_FIELDS = (
    "source_ip",
    "admin_ok",
    "network_type",
    "connection_status",
    "signal_icon",
    "sim_status",
    "proxy_ok",
)

STATE_FIELDS = (
    "id",
    "number",
    "modem_ip",
    "proxy_port",
    "source_ip",
    "admin_ok",
    "admin_error",
    "network_type",
    "connection_status",
    "signal_icon",
    "signal_strength",
    "service_domain",
    "sim_status",
    "admin_check_ms",
    "proxy_ok",
    "proxy_ip",
    "proxy_error",
    "proxy_checked_at",
)


def _short_error(exc: Any, limit: int = 240) -> str:
    text = str(exc)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def check_proxy_egress(modem: dict[str, Any], timeout: float) -> tuple[bool, str | None, str | None]:
    """Fetch external IP through the local HTTP proxy port (returns ok, ip, error)."""
    username = str(modem.get("username") or "")
    password = str(modem.get("password") or "")
    auth = ""
    if username or password:
        auth = f"{quote(username, safe='')}:{quote(password, safe='')}@"
    proxy_url = f"http://{auth}127.0.0.1:{modem['proxy_port']}"
    session = requests.Session()
    session.trust_env = False
    try:
        response = session.get(
            "https://api.ipify.org",
            proxies={"http": proxy_url, "https": proxy_url},
            timeout=float(timeout),
        )
        response.raise_for_status()
        ip = response.text.strip()
        if not ip:
            return False, None, "empty response from api.ipify.org"
        return True, ip, None
    except Exception as exc:  # noqa: BLE001
        return False, None, _short_error(exc)
    finally:
        session.close()


def check_modem_state(
    modem: dict[str, Any],
    settings: dict[str, Any],
    local_ips: list[str],
    check_proxy: bool,
    proxy_timeout: float,
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "id": modem["id"],
        "number": modem.get("number"),
        "modem_ip": modem["modem_ip"],
        "proxy_port": modem["proxy_port"],
        "source_ip": resolve_source_ip(modem, local_ips),
        "admin_ok": False,
        "admin_error": None,
        "network_type": None,
        "connection_status": None,
        "signal_icon": None,
        "signal_strength": None,
        "service_domain": None,
        "sim_status": None,
        "admin_check_ms": None,
        "proxy_ok": None,
        "proxy_ip": None,
        "proxy_error": None,
        "proxy_checked_at": None,
    }
    admin_timeout = float(
        settings.get("monitor_status_timeout", settings.get("status_timeout", 2.0))
    )
    started = time.monotonic()
    try:
        with HiLinkClient(modem["modem_ip"], timeout=admin_timeout) as client:
            status_text = client.get_xml("/api/monitoring/status")
        state["admin_ok"] = True
        state["network_type"] = xml_value(status_text, "CurrentNetworkType") or None
        state["connection_status"] = xml_value(status_text, "ConnectionStatus") or None
        state["signal_icon"] = xml_value(status_text, "SignalIcon") or None
        state["signal_strength"] = xml_value(status_text, "SignalStrength") or None
        state["service_domain"] = xml_value(status_text, "CurrentServiceDomain") or None
        state["sim_status"] = xml_value(status_text, "SimStatus") or None
    except Exception as exc:  # noqa: BLE001
        state["admin_error"] = _short_error(exc)
    state["admin_check_ms"] = round((time.monotonic() - started) * 1000, 1)

    if check_proxy:
        ok, ip, error = check_proxy_egress(modem, proxy_timeout)
        state["proxy_ok"] = ok
        state["proxy_ip"] = ip
        state["proxy_error"] = error
        state["proxy_checked_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    return state


class ModemMonitor(threading.Thread):
    def __init__(self, config: dict[str, Any], event_log=EVENT_LOG):
        super().__init__(name="modem-monitor", daemon=True)
        self.settings = config["settings"]
        self.modems = [m for m in config["modems"] if m.get("enabled", True)]
        self.event_log = event_log
        self.stop_event = threading.Event()
        self.previous: dict[str, dict[str, Any]] = {}
        self.last_proxy_check: dict[str, float] = {}
        self.last_heartbeat: float | None = None
        self.latest_path = LOG_DIR / "modem_health_latest.json"

    def stop(self) -> None:
        self.stop_event.set()

    def run(self) -> None:
        interval = max(5.0, float(self.settings.get("monitor_interval_seconds", 60.0)))
        self.event_log.log(
            "monitor_started", interval_seconds=interval, modems=len(self.modems)
        )
        while not self.stop_event.is_set():
            try:
                self.cycle()
            except Exception as exc:  # noqa: BLE001
                logger.exception("Monitor cycle failed")
                self.event_log.log("monitor_error", error=_short_error(exc))
            self.stop_event.wait(interval)

    def cycle(self) -> None:
        timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
        if not self.modems:
            return
        now_mono = time.monotonic()
        local_ips = get_local_ipv4_addresses()
        proxy_enabled = bool(self.settings.get("monitor_proxy_check", True))
        proxy_interval = max(
            30.0, float(self.settings.get("monitor_proxy_check_interval_seconds", 300.0))
        )
        proxy_timeout = float(self.settings.get("monitor_proxy_timeout_seconds", 8.0))

        tasks: list[tuple[dict[str, Any], bool]] = []
        for modem in self.modems:
            last = self.last_proxy_check.get(modem["id"])
            due = proxy_enabled and (last is None or now_mono - last >= proxy_interval)
            if due:
                self.last_proxy_check[modem["id"]] = now_mono
            tasks.append((modem, due))

        workers = max(1, min(20, len(tasks)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(
                    check_modem_state,
                    modem,
                    self.settings,
                    local_ips,
                    due,
                    proxy_timeout,
                )
                for modem, due in tasks
            ]
            states = [future.result() for future in futures]

        for state in states:
            if state.get("proxy_ok") is None and state["id"] in self.previous:
                prev = self.previous[state["id"]]
                for key in ("proxy_ok", "proxy_ip", "proxy_error", "proxy_checked_at"):
                    state[key] = prev.get(key)

        payload = {"timestamp": timestamp, "local_ipv4": local_ips, "modems": states}
        try:
            ensure_log_dir()
            tmp_path = self.latest_path.with_suffix(".json.tmp")
            tmp_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            tmp_path.replace(self.latest_path)
        except OSError as exc:
            logger.warning("Cannot write %s: %s", self.latest_path, exc)

        for state in states:
            self._log_changes(state, timestamp)

        heartbeat = float(self.settings.get("monitor_heartbeat_seconds", 1800.0))
        if self.last_heartbeat is None or now_mono - self.last_heartbeat >= heartbeat:
            self.last_heartbeat = now_mono
            self.event_log.log(
                "monitor_heartbeat",
                timestamp=timestamp,
                modems=len(states),
                admin_ok=sum(1 for s in states if s.get("admin_ok")),
                proxy_ok=sum(1 for s in states if s.get("proxy_ok")),
            )
        self.previous = {state["id"]: state for state in states}

    def _log_changes(self, state: dict[str, Any], timestamp: str) -> None:
        modem_id = str(state["id"])
        current_full = {key: state.get(key) for key in STATE_FIELDS}
        prev = self.previous.get(modem_id)
        if prev is None:
            self.event_log.log(
                "modem_baseline",
                modem_id,
                number=state.get("number"),
                timestamp=timestamp,
                state=current_full,
            )
            return
        changes: dict[str, dict[str, Any]] = {}
        for key in WATCH_FIELDS:
            if prev.get(key) != state.get(key):
                changes[key] = {"from": prev.get(key), "to": state.get(key)}
        if changes:
            self.event_log.log(
                "modem_state_change",
                modem_id,
                number=state.get("number"),
                timestamp=timestamp,
                changes=changes,
                state=current_full,
            )
