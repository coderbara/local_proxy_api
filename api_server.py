"""Multi-modem control API.

One Flask process serves a HuaweiModemController-like object per modem from
modems.json. Every modem has its own lock, so switches of different modems can
run in parallel while a second switch request for the same modem returns 409.

Usage:
    python api_server.py [--config modems.json]

Endpoints:
    GET  /modems                              - summary for all modems
    GET  /modems/<id>/status                  - live status of one modem
    GET|POST /modems/<id>/switch_network      - switch one modem (3G -> Auto)
    POST /modems/switch_network               - switch many modems in parallel
    GET  /switch_network[?id=<id>]            - legacy endpoint (first modem)
"""

from __future__ import annotations

import argparse
import hmac
import ipaddress
import logging
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

from flask import Flask, jsonify, request

from hilink import HiLinkClient, HiLinkError, THREE_G_TYPES
from modem_common import (
    ConfigError,
    add_common_args,
    get_local_ipv4_addresses,
    load_config,
    resolve_source_ip,
)
from modem_logs import EVENT_LOG, setup_file_logging
from monitor import ModemMonitor

app = Flask(__name__)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("api_server")

CONTROLLERS: dict[str, "ModemController"] = {}
API_SETTINGS: dict[str, Any] = {}
MONITOR: ModemMonitor | None = None


def _is_loopback_address(address: str | None) -> bool:
    if not address:
        return False
    try:
        ip_obj = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip_obj.is_loopback:
        return True
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped:
        return ip_obj.ipv4_mapped.is_loopback
    return False


def _request_api_key() -> str:
    header_key = request.headers.get("X-API-Key")
    if header_key:
        return header_key.strip()
    auth_header = request.headers.get("Authorization") or ""
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    query_key = request.args.get("key") or request.args.get("api_key")
    return (query_key or "").strip()


@app.before_request
def _check_api_access():
    """Require an API key for non-loopback clients; localhost stays convenient."""
    if not API_SETTINGS.get("api_require_key", True):
        return None
    if API_SETTINGS.get("api_allow_local_without_key", True) and _is_loopback_address(
        request.remote_addr
    ):
        return None
    expected = str(API_SETTINGS.get("api_key") or "").strip()
    provided = _request_api_key()
    if not expected or not provided or not hmac.compare_digest(provided, expected):
        logger.warning(
            "Unauthorized API request from %s to %s %s",
            request.remote_addr,
            request.method,
            request.path,
        )
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "Unauthorized: invalid or missing API key "
                    "(send X-API-Key header or ?key=...)",
                }
            ),
            401,
        )
    return None


class ModemController:
    def __init__(self, modem: dict[str, Any], settings: dict[str, Any]):
        self.id = str(modem["id"])
        self.number = modem.get("number")
        self.modem_ip = str(modem["modem_ip"])
        self.proxy_port = int(modem["proxy_port"])
        self.source_ip = str(modem.get("source_ip") or "")
        self.subnet_prefix = int(modem.get("subnet_prefix", 24))
        self.expected_imei = str(modem.get("expected_imei") or "")
        self.settings = settings
        self._switch_lock = threading.Lock()
        self._last_lock = threading.Lock()
        self._last_result: dict[str, Any] | None = None

    @property
    def busy(self) -> bool:
        return self._switch_lock.locked()

    def _as_modem_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "modem_ip": self.modem_ip,
            "source_ip": self.source_ip,
            "subnet_prefix": self.subnet_prefix,
        }

    def get_last_result(self) -> dict[str, Any] | None:
        with self._last_lock:
            return dict(self._last_result) if self._last_result else None

    def get_status(
        self,
        timeout: float | None = None,
        local_ips: list[str] | None = None,
    ) -> dict[str, Any]:
        if timeout is None:
            timeout = float(self.settings.get("status_timeout", 2.0))
        source_ip = resolve_source_ip(self._as_modem_dict(), local_ips)
        network_type: str | None = None
        error: str | None = None
        started = time.monotonic()
        try:
            with HiLinkClient(self.modem_ip, timeout=float(timeout)) as client:
                network_type = client.get_network_type()
        except Exception as exc:  # noqa: BLE001 - status must never raise
            error = str(exc)
        return {
            "id": self.id,
            "number": self.number,
            "modem_ip": self.modem_ip,
            "proxy_port": self.proxy_port,
            "source_ip": source_ip,
            "reachable": error is None,
            "network_type": network_type,
            "busy": self.busy,
            "error": error,
            "last_switch": self.get_last_result(),
            "check_duration_seconds": round(time.monotonic() - started, 3),
        }

    def switch_network(self) -> dict[str, Any]:
        if not self._switch_lock.acquire(blocking=False):
            result = {
                "id": self.id,
                "number": self.number,
                "success": False,
                "busy": True,
                "message": "Switch already in progress for this modem",
                "before_type": None,
                "after_type": None,
                "duration_seconds": 0.0,
            }
            EVENT_LOG.log("switch_rejected_busy", self.id, number=self.number)
            return result

        started = time.monotonic()
        result: dict[str, Any] = {
            "id": self.id,
            "number": self.number,
            "success": False,
            "busy": False,
            "message": "",
            "before_type": None,
            "after_type": None,
        }
        EVENT_LOG.log(
            "switch_start",
            self.id,
            number=self.number,
            modem_ip=self.modem_ip,
            proxy_port=self.proxy_port,
        )
        try:
            self._run_switch(result)
        except Exception as exc:  # noqa: BLE001 - report unexpected errors as JSON
            result["success"] = False
            result["after_type"] = result.get("after_type")
            result["message"] = f"Unexpected error: {exc}"
            logger.exception("[%s] Unexpected switch error", self.id)
        finally:
            duration = time.monotonic() - started
            result["duration_seconds"] = round(duration, 2)
            result["finished_at"] = datetime.now().isoformat(timespec="seconds")
            if not result.get("message"):
                result["message"] = "Unknown error"
            with self._last_lock:
                self._last_result = dict(result)
            logger.info(
                "[%s] Switch finished: success=%s duration=%.1fs message=%s",
                self.id,
                result["success"],
                duration,
                result["message"],
            )
            EVENT_LOG.log(
                "switch_finish",
                self.id,
                number=self.number,
                success=result["success"],
                message=result["message"],
                before_type=result.get("before_type"),
                after_type=result.get("after_type"),
                three_g_type=result.get("three_g_type"),
                duration_seconds=result["duration_seconds"],
                auto_mode_set=result.get("auto_mode_set"),
            )
            self._switch_lock.release()
        return result

    def _set_network_mode_with_retry(
        self, client: HiLinkClient, mode: str, poll: float, attempts: int = 3
    ) -> None:
        last_error: HiLinkError | None = None
        for attempt in range(1, attempts + 1):
            try:
                client.set_network_mode(mode)
                if attempt > 1:
                    logger.info(
                        "[%s] Set network mode to %s succeeded on attempt %d",
                        self.id,
                        mode,
                        attempt,
                    )
                return
            except HiLinkError as exc:
                last_error = exc
                logger.warning(
                    "[%s] Set network mode to %s failed (attempt %d/%d): %s",
                    self.id,
                    mode,
                    attempt,
                    attempts,
                    exc,
                )
                if attempt < attempts:
                    time.sleep(poll)
        raise HiLinkError(str(last_error) if last_error else "unknown error")

    def _run_switch(self, result: dict[str, Any]) -> None:
        switch_started = time.monotonic()
        settings = self.settings
        http_timeout = float(settings.get("http_timeout", 10.0))
        wait_3g = max(0.0, float(settings.get("switch_wait_3g_seconds", 60.0)))
        wait_auto = max(0.0, float(settings.get("switch_wait_auto_seconds", 90.0)))
        poll = max(0.05, float(settings.get("switch_poll_interval", 2.0)))

        with HiLinkClient(self.modem_ip, timeout=http_timeout) as client:
            try:
                result["before_type"] = client.get_network_type()
            except HiLinkError as exc:
                logger.warning("[%s] Could not read network type before switch: %s", self.id, exc)

            logger.info("[%s] Starting network switch sequence", self.id)

            # Step 1: switch to 3G.
            try:
                self._set_network_mode_with_retry(client, "3g", poll)
                logger.info("[%s] Set network mode to 3g", self.id)
            except HiLinkError as exc:
                result["message"] = f"Failed to switch to 3G: {exc}"
                logger.error("[%s] %s", self.id, result["message"])
                return

            observed_3g: str | None = None
            deadline = time.monotonic() + wait_3g
            attempt = 0
            while True:
                attempt += 1
                if poll:
                    time.sleep(poll)
                try:
                    current_type = client.get_network_type()
                except HiLinkError as exc:
                    current_type = None
                    logger.warning("[%s] Status request failed: %s", self.id, exc)
                logger.info(
                    "[%s] Waiting for 3G, attempt %d, current type: %s",
                    self.id,
                    attempt,
                    current_type,
                )
                if current_type in THREE_G_TYPES:
                    observed_3g = current_type
                    break
                if time.monotonic() >= deadline:
                    break
            if observed_3g is None:
                result["message"] = "Timeout waiting for 3G"
                logger.error("[%s] %s", self.id, result["message"])
                return
            result["three_g_type"] = observed_3g
            logger.info("[%s] Switched to 3G network (type %s)", self.id, observed_3g)

            # Step 2: switch back to Auto (4G/3G/2G). The modem web UI often
            # freezes for a while after switching to 3G, so keep retrying the
            # Auto request until the overall deadline and also detect the case
            # when a timed-out request was actually applied.
            deadline = time.monotonic() + wait_auto
            attempt = 0
            after_type: str | None = None
            auto_mode_set = False
            auto_retry_at = 0.0
            last_auto_error: str | None = None
            retry_delay = max(3.0, poll)
            while True:
                now = time.monotonic()
                if not auto_mode_set and now >= auto_retry_at and now < deadline:
                    try:
                        client.set_network_mode("auto")
                        auto_mode_set = True
                        result["auto_mode_set"] = True
                        logger.info("[%s] Set network mode to auto", self.id)
                    except HiLinkError as exc:
                        last_auto_error = str(exc)
                        auto_retry_at = time.monotonic() + retry_delay
                        logger.warning(
                            "[%s] Set network mode to auto failed (will retry in %.1fs): %s",
                            self.id,
                            retry_delay,
                            exc,
                        )
                attempt += 1
                if poll:
                    time.sleep(poll)
                try:
                    current_type = client.get_network_type()
                except HiLinkError as exc:
                    current_type = None
                    logger.warning("[%s] Status request failed: %s", self.id, exc)
                logger.info(
                    "[%s] Waiting for 4G/auto, attempt %d, current type: %s",
                    self.id,
                    attempt,
                    current_type,
                )
                # None means the modem is still reconnecting - never treat it
                # as a successful switch.
                if current_type is not None and current_type not in THREE_G_TYPES:
                    after_type = current_type
                    break
                if time.monotonic() >= deadline:
                    break

            result["auto_mode_set"] = auto_mode_set
            if after_type is None:
                if not auto_mode_set and last_auto_error:
                    result["message"] = (
                        "Timeout waiting for network change "
                        f"(failed to set Auto mode: {last_auto_error})"
                    )
                else:
                    result["message"] = "Timeout waiting for network change"
                logger.error("[%s] %s", self.id, result["message"])
                return

            result["success"] = True
            result["after_type"] = after_type
            duration_text = f"{time.monotonic() - switch_started:.1f}s"
            result["message"] = f"Network switched to type {after_type} in {duration_text}"
            logger.info("[%s] %s", self.id, result["message"])


def _normalize_modem_ref(value: str) -> str:
    return str(value).strip().lstrip("#№").strip()


def _get_controller(modem_id: str) -> ModemController | None:
    """Find modem by canonical id (m08) or by sticker number (16 / #16)."""
    if modem_id in CONTROLLERS:
        return CONTROLLERS[modem_id]
    key = _normalize_modem_ref(modem_id)
    if key in CONTROLLERS:
        return CONTROLLERS[key]
    for controller in CONTROLLERS.values():
        if controller.number is not None and str(controller.number) == key:
            return controller
    return None


def _available_modems() -> list[str]:
    labels = []
    for controller in CONTROLLERS.values():
        if controller.number is not None:
            labels.append(f"{controller.id} (#{controller.number})")
        else:
            labels.append(controller.id)
    return labels


def _single_switch_response(modem_id: str):
    controller = _get_controller(modem_id)
    if controller is None:
        return (
            jsonify(
                {
                    "status": "error",
                    "message": f"Unknown modem id: {modem_id}",
                    "available": _available_modems(),
                }
            ),
            404,
        )
    result = controller.switch_network()
    payload = {"status": "success" if result["success"] else "error", **result}
    if result.get("busy"):
        return jsonify(payload), 409
    return jsonify(payload), 200 if result["success"] else 500


@app.route("/", methods=["GET"])
def index():
    return jsonify(
        {
            "service": "modem-api",
            "modems": list(CONTROLLERS.keys()),
            "endpoints": [
                "GET /modems",
                "GET /modems/<id>/status",
                "GET|POST /modems/<id>/switch_network",
                "POST /modems/switch_network",
                "GET /switch_network?id=<id>",
                "GET /modems/<id>/events?limit=200",
                "GET /events?limit=200[&id=<id>&event=<type>]",
            ],
        }
    )


@app.route("/modems", methods=["GET"])
def list_modems():
    if not CONTROLLERS:
        return jsonify({"modems": [], "count": 0})
    first = next(iter(CONTROLLERS.values()))
    timeout = float(first.settings.get("status_timeout", 2.0))
    local_ips = get_local_ipv4_addresses()
    controllers = list(CONTROLLERS.values())
    workers = max(1, min(32, len(controllers)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        statuses = list(
            pool.map(
                lambda controller: controller.get_status(
                    timeout=timeout, local_ips=local_ips
                ),
                controllers,
            )
        )
    return jsonify(
        {
            "modems": statuses,
            "count": len(statuses),
            "reachable": sum(1 for item in statuses if item["reachable"]),
        }
    )


@app.route("/modems/<modem_id>/status", methods=["GET"])
def modem_status(modem_id: str):
    controller = _get_controller(modem_id)
    if controller is None:
        return (
            jsonify(
                {
                    "status": "error",
                    "message": f"Unknown modem id: {modem_id}",
                    "available": _available_modems(),
                }
            ),
            404,
        )
    return jsonify(controller.get_status())


@app.route("/modems/<modem_id>/switch_network", methods=["GET", "POST"])
def modem_switch(modem_id: str):
    return _single_switch_response(modem_id)


@app.route("/modems/<modem_id>/events", methods=["GET"])
def modem_events(modem_id: str):
    controller = _get_controller(modem_id)
    if controller is None:
        return (
            jsonify(
                {
                    "status": "error",
                    "message": f"Unknown modem id: {modem_id}",
                    "available": _available_modems(),
                }
            ),
            404,
        )
    limit = request.args.get("limit", default=200, type=int)
    events = EVENT_LOG.read_events(limit=limit, modem_id=controller.id)
    return jsonify({"id": controller.id, "number": controller.number, "count": len(events), "events": events})


@app.route("/events", methods=["GET"])
def all_events():
    limit = request.args.get("limit", default=200, type=int)
    modem_id = request.args.get("id") or None
    event = request.args.get("event") or None
    events = EVENT_LOG.read_events(limit=limit, modem_id=modem_id, event=event)
    return jsonify({"count": len(events), "events": events})


@app.route("/modems/switch_network", methods=["POST"])
def batch_switch():
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"status": "error", "message": "JSON object expected"}), 400

    mode = str(data.get("mode") or "parallel").lower()
    if mode not in {"parallel", "sequential"}:
        return jsonify({"status": "error", "message": "mode must be parallel or sequential"}), 400

    if data.get("all") is True:
        ids = list(CONTROLLERS.keys())
    else:
        ids = data.get("ids", data.get("modems"))
        if ids is None:
            ids = list(CONTROLLERS.keys())
        if isinstance(ids, str):
            ids = [ids]
        if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
            return jsonify({"status": "error", "message": "ids must be a list of strings"}), 400
        # Preserve order, drop duplicates.
        ids = list(dict.fromkeys(ids))

    resolved_ids: list[str] = []
    unknown: list[str] = []
    for raw_id in ids:
        controller = _get_controller(raw_id)
        if controller is None:
            unknown.append(raw_id)
        elif controller.id not in resolved_ids:
            resolved_ids.append(controller.id)
    if unknown:
        return (
            jsonify(
                {
                    "status": "error",
                    "message": f"Unknown modem id(s): {', '.join(unknown)}",
                    "available": _available_modems(),
                }
            ),
            400,
        )
    ids = resolved_ids
    if not ids:
        return jsonify({"status": "error", "message": "No modems to switch"}), 400

    if mode == "parallel":
        with ThreadPoolExecutor(max_workers=len(ids)) as pool:
            results = list(pool.map(lambda item: CONTROLLERS[item].switch_network(), ids))
    else:
        results = [CONTROLLERS[item].switch_network() for item in ids]

    all_ok = all(item["success"] for item in results)
    return jsonify(
        {
            "status": "success" if all_ok else "error",
            "mode": mode,
            "count": len(results),
            "switched": sum(1 for item in results if item["success"]),
            "results": results,
        }
    )


@app.route("/switch_network", methods=["GET"])
def legacy_switch_network():
    modem_id = request.args.get("id")
    if not modem_id:
        if not CONTROLLERS:
            return jsonify({"status": "error", "message": "No modems configured"}), 500
        modem_id = next(iter(CONTROLLERS.keys()))
    controller = _get_controller(modem_id)
    if controller is None:
        return jsonify({"status": "error", "message": f"Unknown modem id: {modem_id}", "available": _available_modems()}), 404
    modem_id = controller.id
    result = controller.switch_network()
    if result.get("busy"):
        return jsonify({"status": "error", "message": result["message"], "id": modem_id, "busy": True}), 409
    if result["success"]:
        return (
            jsonify(
                {
                    "status": "success",
                    "message": result["message"],
                    "id": modem_id,
                    "number": result.get("number"),
                    "network_type": result.get("after_type"),
                    "duration_seconds": result.get("duration_seconds"),
                }
            ),
            200,
        )
    return (
        jsonify(
            {
                "status": "error",
                "message": result["message"],
                "id": modem_id,
                "number": result.get("number"),
                "network_type": result.get("after_type"),
            }
        ),
        500,
    )


def init_app(config: dict[str, Any]) -> None:
    CONTROLLERS.clear()
    API_SETTINGS.clear()
    API_SETTINGS.update(config["settings"])
    for modem in config["modems"]:
        if not modem.get("enabled", True):
            continue
        controller = ModemController(modem, config["settings"])
        CONTROLLERS[controller.id] = controller


def main() -> int:
    parser = argparse.ArgumentParser(description="Multi-modem control API")
    add_common_args(parser)
    args = parser.parse_args()

    try:
        config = load_config(args.config)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2

    init_app(config)
    if not CONTROLLERS:
        print("Config error: no enabled modems configured", file=sys.stderr)
        return 2

    settings = config["settings"]
    setup_file_logging(
        "api_server.log",
        int(settings.get("log_max_bytes", 10485760)),
        int(settings.get("log_backup_count", 5)),
    )
    host = str(settings.get("api_host", "127.0.0.1"))
    port = int(settings.get("api_port", 5000))
    logger.info("Loaded %d modem(s) from %s", len(CONTROLLERS), config["path"])
    logger.info("Starting API on %s:%s", host, port)
    if not _is_loopback_address(host) and not str(settings.get("api_key") or "").strip():
        logger.warning(
            "API is listening on non-loopback %s but settings.api_key is empty; "
            "external requests will be rejected with 401",
            host,
        )
    EVENT_LOG.log(
        "service_start",
        modems=len(CONTROLLERS),
        api_host=host,
        api_port=port,
        monitor_enabled=bool(settings.get("monitor_enabled", True)),
    )
    global MONITOR
    if settings.get("monitor_enabled", True):
        MONITOR = ModemMonitor(config, EVENT_LOG)
        MONITOR.start()
        logger.info("Health monitor started (interval %.0fs)", float(settings.get("monitor_interval_seconds", 60.0)))
    app.run(host=host, port=port, threaded=True, use_reloader=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
