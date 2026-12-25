"""Diagnostics for all configured modems.

Run on the proxy machine:
    python diagnose.py

For every modem in modems.json prints: detected source IP, whether the modem
admin interface responds (model/IMEI/network type) and which external IP is
seen when connecting through that modem's proxy port.
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import quote

import requests

from hilink import HiLinkClient, HiLinkError, xml_value
from modem_common import (
    ConfigError,
    add_common_args,
    get_local_ipv4_addresses,
    load_config,
    resolve_source_ip,
)

IP_CHECK_URL = "https://api.ipify.org"


def shorten(text: Any, limit: int = 90) -> str:
    value = str(text)
    if len(value) <= limit:
        return value
    return value[: limit - 3] + "..."


def check_modem(
    modem: dict[str, Any],
    settings: dict[str, Any],
    local_ips: list[str],
    check_proxy: bool,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "id": modem["id"],
        "number": modem.get("number"),
        "modem_ip": modem["modem_ip"],
        "proxy_port": modem["proxy_port"],
        "source_ip": resolve_source_ip(modem, local_ips) or "-",
        "admin": "unreachable",
        "model": "-",
        "imei": "-",
        "network_type": "-",
        "connection_status": "-",
        "signal_icon": "-",
        "signal_strength": "-",
        "service_domain": "-",
        "sim_status": "-",
        "imei_match": "",
        "expected_imei": str(modem.get("expected_imei") or "").strip(),
        "proxy_ip": "-",
    }
    admin_timeout = float(settings.get("status_timeout", 2.0))
    try:
        with HiLinkClient(modem["modem_ip"], timeout=admin_timeout) as client:
            info = client.get_device_information()
            status_text = client.get_xml("/api/monitoring/status")
        result["admin"] = "OK"
        result["model"] = info.get("DeviceName") or "-"
        result["imei"] = info.get("Imei") or "-"
        result["network_type"] = xml_value(status_text, "CurrentNetworkType") or "-"
        result["connection_status"] = xml_value(status_text, "ConnectionStatus") or "-"
        result["signal_icon"] = xml_value(status_text, "SignalIcon") or "-"
        result["signal_strength"] = xml_value(status_text, "SignalStrength") or "-"
        result["service_domain"] = xml_value(status_text, "CurrentServiceDomain") or "-"
        result["sim_status"] = xml_value(status_text, "SimStatus") or "-"
        expected = str(modem.get("expected_imei") or "").strip()
        if expected and result["imei"] != "-":
            result["imei_match"] = "OK" if expected == result["imei"] else "MISMATCH"
    except Exception as exc:  # noqa: BLE001 - diagnostics must continue
        result["admin"] = f"unreachable: {exc}"

    if check_proxy:
        username = str(modem.get("username") or "")
        password = str(modem.get("password") or "")
        auth_prefix = ""
        if username or password:
            auth_prefix = f"{quote(username, safe='')}:{quote(password, safe='')}@"
        proxy_url = f"http://{auth_prefix}127.0.0.1:{modem['proxy_port']}"
        try:
            response = requests.get(
                IP_CHECK_URL,
                proxies={"http": proxy_url, "https": proxy_url},
                timeout=8.0,
            )
            response.raise_for_status()
            result["proxy_ip"] = response.text.strip() or "empty response"
        except Exception as exc:  # noqa: BLE001
            result["proxy_ip"] = f"error: {exc}"
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Diagnose all configured modems")
    add_common_args(parser)
    parser.add_argument(
        "--no-proxy-check",
        action="store_true",
        help="Do not request external IP through every proxy port",
    )
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    parser.add_argument(
        "--ids",
        default="",
        help="Comma-separated modem ids to check (default: all enabled)",
    )
    args = parser.parse_args()

    try:
        config = load_config(args.config)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2

    settings = config["settings"]
    local_ips = get_local_ipv4_addresses()
    print(f"Config: {config['path']}")
    print(f"Python: {sys.version.split()[0]} | Local IPv4: {', '.join(local_ips) or 'none'}")
    print()

    modems = [item for item in config["modems"] if item.get("enabled", True)]
    wanted = [item.strip() for item in args.ids.split(",") if item.strip()]
    if wanted:
        def find_modem(ref: str) -> dict[str, Any] | None:
            key = ref.strip().lstrip("#№").strip()
            for item in modems:
                if item["id"] == ref or item["id"] == key:
                    return item
                if item.get("number") is not None and str(item["number"]) == key:
                    return item
            return None

        selected_modems: list[dict[str, Any]] = []
        unknown: list[str] = []
        for ref in wanted:
            found = find_modem(ref)
            if found is None:
                unknown.append(ref)
            else:
                selected_modems.append(found)
        if unknown:
            print(f"Unknown modem id(s): {', '.join(unknown)}", file=sys.stderr)
            return 2
        modems = selected_modems
    workers = max(1, min(20, len(modems)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        rows = list(
            pool.map(
                lambda modem: check_modem(modem, settings, local_ips, not args.no_proxy_check),
                modems,
            )
        )

    if args.json:
        import json

        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0

    header = (
        f"{'STICKER':<8} {'ID':<5} {'PORT':<5} {'MODEM_IP':<15} {'SOURCE_IP':<15} "
        f"{'NET':<4} {'ADMIN':<14} {'MODEL':<14} {'IMEI':<17} {'MATCH':<8} "
        f"{'PROXY_EXTERNAL_IP'}"
    )
    print(header)
    print("-" * len(header))
    for row in rows:
        admin_short = "OK" if row["admin"] == "OK" else "DOWN"
        sticker = f"#{row['number']}" if row.get("number") is not None else "-"
        print(
            f"{sticker:<8} {row['id']:<5} {row['proxy_port']:<5} {row['modem_ip']:<15} "
            f"{row['source_ip']:<15} {row['network_type']:<4} {admin_short:<14} "
            f"{shorten(row['model'], 14):<14} {shorten(row['imei'], 17):<17} "
            f"{row['imei_match']:<8} {shorten(row['proxy_ip'], 100)}"
        )
    print()
    reachable = sum(1 for row in rows if row["admin"] == "OK")
    print(f"Modems reachable: {reachable}/{len(rows)}")

    attention: list[str] = []
    for row in rows:
        sticker = f"#{row['number']}" if row.get("number") is not None else "?"
        issues: list[str] = []
        admin_ok = row["admin"] == "OK"
        proxy_failed = bool(
            not args.no_proxy_check
            and (str(row["proxy_ip"]).startswith("error") or row["proxy_ip"] == "-")
        )
        if not admin_ok:
            issues.append("ADMIN DOWN - modem does not answer (check USB/power/replug)")
        elif proxy_failed:
            issues.append("ADMIN OK but no internet via proxy (SIM/balance/network)")
        if row.get("imei_match") == "MISMATCH":
            issues.append(
                f"IMEI MISMATCH: installed {row['imei']}, expected {row['expected_imei']}"
            )
        if issues:
            attention.append(
                f"  STICKER {sticker} ({row['id']}, port {row['proxy_port']}): "
                + "; ".join(issues)
            )
    if attention:
        print()
        print("ATTENTION - non-working modems (use sticker number on the device):")
        print("\n".join(attention))
    else:
        print("All checked modems are OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
