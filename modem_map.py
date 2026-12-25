"""Print sticker number <-> modem id mapping from modems.json.

Examples:
    python modem_map.py
    python modem_map.py --csv
    python modem_map.py --markdown
    python modem_map.py --enabled-only
"""

from __future__ import annotations

import argparse
import sys
from typing import Any

from modem_common import ConfigError, add_common_args, load_config


def main() -> int:
    parser = argparse.ArgumentParser(description="Show sticker number to modem id mapping")
    add_common_args(parser)
    parser.add_argument("--csv", action="store_true", help="CSV output (semicolon separated)")
    parser.add_argument("--markdown", action="store_true", help="Markdown table")
    parser.add_argument("--enabled-only", action="store_true")
    args = parser.parse_args()

    try:
        config = load_config(args.config)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2

    modems = [m for m in config["modems"] if not args.enabled_only or m.get("enabled", True)]
    modems.sort(key=lambda m: (m.get("number") is None, m.get("number") or 0, m["id"]))

    if args.csv:
        print("sticker;id;modem_ip;proxy_port;imei;enabled;username")
        for m in modems:
            sticker = "" if m.get("number") is None else str(m["number"])
            print(
                ";".join(
                    [
                        sticker,
                        m["id"],
                        m["modem_ip"],
                        str(m["proxy_port"]),
                        str(m.get("expected_imei") or ""),
                        "yes" if m.get("enabled", True) else "no",
                        str(m.get("username") or ""),
                    ]
                )
            )
        return 0

    if args.markdown:
        print("| # наклейки | id | modem_ip | порт | IMEI | enabled |")
        print("|---:|---|---|---:|---|---|")
        for m in modems:
            sticker = "-" if m.get("number") is None else str(m["number"])
            print(
                f"| {sticker} | {m['id']} | {m['modem_ip']} | {m['proxy_port']} | "
                f"{m.get('expected_imei') or ''} | {'yes' if m.get('enabled', True) else 'no'} |"
            )
        return 0

    header = f"{'STICKER':<8} {'ID':<5} {'MODEM_IP':<15} {'PORT':<5} {'IMEI':<17} {'ENABLED':<8} USERNAME"
    print(header)
    print("-" * len(header))
    for m in modems:
        sticker = "-" if m.get("number") is None else f"#{m['number']}"
        print(
            f"{sticker:<8} {m['id']:<5} {m['modem_ip']:<15} {m['proxy_port']:<5} "
            f"{str(m.get('expected_imei') or '-'):<17} "
            f"{'yes' if m.get('enabled', True) else 'no':<8} {m.get('username') or '-'}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
