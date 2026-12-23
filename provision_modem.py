"""Provision LAN subnet of a single Huawei HiLink USB modem.

Connect ONLY the modem being provisioned, then run:
    python provision_modem.py --id m02

The script changes the modem's LAN/DHCP address to modem_ip from modems.json
(for example 192.168.101.1), waits until the new address responds, verifies the
IMEI and stores it into modems.json (expected_imei).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from hilink import HiLinkClient, HiLinkError, xml_value
from modem_common import ConfigError, add_common_args, load_config


def update_config_imei(config_path: str | Path, modem_id: str, imei: str) -> bool:
    path = Path(config_path)
    with path.open("r", encoding="utf-8-sig") as fh:
        raw = json.load(fh)
    changed = False
    for item in raw.get("modems", []):
        if str(item.get("id")) == modem_id:
            if str(item.get("expected_imei") or "") != imei:
                item["expected_imei"] = imei
                changed = True
            break
    if not changed:
        return False
    tmp_path = path.with_name(path.name + ".tmp")
    with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(raw, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    tmp_path.replace(path)
    return True


def format_device(info: dict[str, str]) -> str:
    parts = []
    for key, label in (
        ("DeviceName", "model"),
        ("Imei", "IMEI"),
        ("SoftwareVersion", "firmware"),
        ("WebUIVersion", "webui"),
        ("Imsi", "IMSI"),
    ):
        if info.get(key):
            parts.append(f"{label}={info[key]}")
    return ", ".join(parts) if parts else "no device information"


def main() -> int:
    parser = argparse.ArgumentParser(description="Provision HiLink modem LAN subnet")
    add_common_args(parser)
    parser.add_argument("--id", required=True, help="Modem id from modems.json (e.g. m02)")
    parser.add_argument(
        "--from-ip",
        default="192.168.8.1",
        help="Current modem admin IP before provisioning (default 192.168.8.1)",
    )
    parser.add_argument("--netmask", default="255.255.255.0")
    parser.add_argument(
        "--timeout",
        type=float,
        default=90.0,
        help="Seconds to wait for the new modem IP (default 90)",
    )
    parser.add_argument(
        "--no-save-imei",
        action="store_true",
        help="Do not write expected_imei into modems.json",
    )
    args = parser.parse_args()

    try:
        config = load_config(args.config)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2

    target = next((item for item in config["modems"] if item["id"] == args.id), None)
    if target is None:
        print(f"Modem id {args.id!r} not found in {config['path']}", file=sys.stderr)
        return 2

    new_ip = str(target["modem_ip"])
    current_ip = str(args.from_ip).strip()

    print("=" * 60)
    print(f"Provisioning {args.id}: {current_ip} -> {new_ip}")
    print(f"Config: {config['path']}")
    print("=" * 60)

    if current_ip == new_ip:
        print(f"Modem is already configured for {new_ip}; verifying...")
        old_info: dict[str, str] = {}
    else:
        print(f"1. Reading device information from {current_ip}...")
        try:
            with HiLinkClient(current_ip, timeout=5.0) as client:
                old_info = client.get_device_information()
                print(f"   Device: {format_device(old_info)}")
                try:
                    dhcp_text = client.get_dhcp_settings()
                    print(
                        "   Current DHCP: address={} start={} end={} lease={}".format(
                            xml_value(dhcp_text, "DhcpIPAddress", "?"),
                            xml_value(dhcp_text, "DhcpStartIPAddress", "?"),
                            xml_value(dhcp_text, "DhcpEndIPAddress", "?"),
                            xml_value(dhcp_text, "DhcpLeaseTime", "?"),
                        )
                    )
                except HiLinkError as exc:
                    print(f"   Warning: could not read DHCP settings: {exc}")
                    dhcp_text = ""

                lease = xml_value(dhcp_text, "DhcpLeaseTime") or None
                payload = client.build_dhcp_settings(
                    new_ip,
                    netmask=args.netmask,
                    lease_time=lease,
                )
                print(f"2. Sending new DHCP/LAN settings (gateway {new_ip})...")
                try:
                    response = client.set_dhcp_settings(payload)
                    print(f"   Modem response: {response.strip() or '<empty>'}")
                except HiLinkError as exc:
                    # Connection may drop because the modem reinitializes itself.
                    print(
                        "   Request ended with an error, modem may be rebooting: "
                        f"{exc}"
                    )
        except HiLinkError as exc:
            print(f"ERROR: cannot reach modem at {current_ip}: {exc}", file=sys.stderr)
            print(
                "Make sure only the target modem is connected and its current IP is "
                f"{current_ip} (use --from-ip if it is different).",
                file=sys.stderr,
            )
            return 1

    print(f"3. Waiting up to {args.timeout:.0f}s for {new_ip} to respond...")
    deadline = time.monotonic() + max(0.0, args.timeout)
    new_info: dict[str, str] | None = None
    attempt = 0
    while True:
        attempt += 1
        time.sleep(2.0)
        try:
            with HiLinkClient(new_ip, timeout=3.0) as new_client:
                new_info = new_client.get_device_information()
            break
        except HiLinkError as exc:
            if attempt % 5 == 0:
                print(f"   Still waiting ({attempt} attempts): {exc}")
        if time.monotonic() >= deadline:
            break

    if new_info is None:
        print(f"ERROR: {new_ip} did not respond within {args.timeout:.0f}s.", file=sys.stderr)
        print(
            "Possible reasons:\n"
            "  - firmware rejected /api/dhcp/settings (check web UI or bookmark helper);\n"
            "  - Windows adapter has not renewed its DHCP lease: unplug and replug USB,\n"
            "    or run 'ipconfig /renew' and check the new IP;\n"
            f"  - after replug run: python provision_modem.py --id {args.id} --from-ip {new_ip}",
            file=sys.stderr,
        )
        return 1

    print(f"   {new_ip} responded. Device: {format_device(new_info)}")
    old_imei = (old_info or {}).get("Imei", "").strip()
    new_imei = (new_info or {}).get("Imei", "").strip()
    if old_imei and new_imei and old_imei != new_imei:
        print(
            f"ERROR: IMEI changed ({old_imei} -> {new_imei}). Another modem may be "
            f"using {new_ip}. Disconnect other modems and check manually.",
            file=sys.stderr,
        )
        return 1

    if new_imei and not args.no_save_imei:
        try:
            # config["path"] points to the loaded file (or --config path).
            changed = update_config_imei(config["path"], args.id, new_imei)
            if changed:
                print(f"4. Saved expected_imei={new_imei} for {args.id} into modems.json")
            else:
                print(f"4. expected_imei for {args.id} is already {new_imei}")
        except (OSError, ValueError) as exc:
            print(f"   Warning: could not update modems.json: {exc}", file=sys.stderr)

    print("=" * 60)
    print(f"SUCCESS: {args.id} is configured on {new_ip} (PC should get {new_ip.rsplit('.', 1)[0]}.100)")
    print("=" * 60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
