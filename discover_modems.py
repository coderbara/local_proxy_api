"""Discover Huawei HiLink modems on all local IPv4 /24 subnets.

Useful when some USB sticks already have non-default LAN subnets
(e.g. 192.168.22.1). For every local IPv4 address the script probes the
corresponding .1 gateway as a HiLink admin interface and prints reachable
modems with model, IMEI and current network type.

Usage:
    python discover_modems.py
    python discover_modems.py --timeout 2 --json
"""

from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from hilink import HiLinkClient
from modem_common import add_common_args, get_local_ipv4_addresses, load_config


def probe(local_ip: str, timeout: float) -> dict[str, Any] | None:
    gateway = ".".join(local_ip.split(".")[:3] + ["1"])
    if gateway == local_ip:
        return None
    result: dict[str, Any] = {"local_ip": local_ip, "gateway": gateway}
    try:
        with HiLinkClient(gateway, timeout=timeout) as client:
            info = client.get_device_information()
            result["network_type"] = client.get_network_type()
        if not info.get("DeviceName") and not info.get("Imei"):
            return None
        result.update(
            {
                "model": info.get("DeviceName") or "-",
                "imei": info.get("Imei") or "-",
                "firmware": info.get("SoftwareVersion") or "-",
                "imsi": info.get("Imsi") or "-",
            }
        )
        return result
    except Exception:
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Discover HiLink modems on local subnets")
    add_common_args(parser)
    parser.add_argument("--timeout", type=float, default=2.0)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    config = None
    try:
        config = load_config(args.config)
    except Exception:
        config = None

    local_ips = get_local_ipv4_addresses()
    print(f"Local IPv4 addresses: {', '.join(local_ips) or 'none'}")
    if not local_ips:
        print("No local IPv4 addresses found.")
        return 1

    with ThreadPoolExecutor(max_workers=min(32, len(local_ips))) as pool:
        results = [item for item in pool.map(lambda ip: probe(ip, args.timeout), local_ips) if item]

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0

    if not results:
        print("No HiLink modems found on local subnets.")
        return 0

    print()
    header = f"{'GATEWAY':<15} {'LOCAL_IP':<15} {'NET':<4} {'MODEL':<16} {'IMEI':<17} {'FIRMWARE':<18} {'IMSI'}"
    print(header)
    print("-" * len(header))
    for row in results:
        print(
            f"{row['gateway']:<15} {row['local_ip']:<15} {row['network_type']:<4} "
            f"{row['model']:<16} {row['imei']:<17} {str(row['firmware'])[:18]:<18} {row['imsi']}"
        )
    print()
    print(f"Found {len(results)} modem(s).")
    if config is not None:
        configured = {m["id"]: m for m in config["modems"]}
        print("Configured modems in modems.json:")
        for gateway in sorted({row["gateway"] for row in results}):
            matches = [mid for mid, m in configured.items() if m["modem_ip"] == gateway]
            if matches:
                labels = []
                for mid in matches:
                    number = configured[mid].get("number")
                    labels.append(f"{mid} (sticker #{number})" if number is not None else mid)
                print(f"  {gateway} -> {', '.join(labels)}")
            else:
                print(f"  {gateway} -> NOT in modems.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
