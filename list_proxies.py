"""Print proxy endpoints with credentials from modems.json.

Examples:
    python list_proxies.py
    python list_proxies.py --public-ip YOUR_PUBLIC_IP
    python list_proxies.py --urls-only --public-ip YOUR_PUBLIC_IP > proxies.txt
    python list_proxies.py --local
"""

from __future__ import annotations

import argparse
import sys
from urllib.parse import quote

from modem_common import ConfigError, add_common_args, load_config


def main() -> int:
    parser = argparse.ArgumentParser(description="List proxy endpoints from modems.json")
    add_common_args(parser)
    parser.add_argument(
        "--public-ip",
        default="",
        help="External/public IP of the proxy host (default: settings.public_ip)",
    )
    parser.add_argument("--local", action="store_true", help="Use 127.0.0.1 instead of public IP")
    parser.add_argument("--urls-only", action="store_true", help="Print only proxy URLs")
    parser.add_argument(
        "--protocol",
        choices=("http", "socks5"),
        default="http",
        help="URL scheme to print: http (default) or socks5",
    )
    args = parser.parse_args()

    try:
        config = load_config(args.config)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2

    settings = config["settings"]
    host = "127.0.0.1" if args.local else (args.public_ip or str(settings.get("public_ip") or ""))
    if not host:
        print("ERROR: public IP is unknown; pass --public-ip or set settings.public_ip", file=sys.stderr)
        return 2

    if not args.urls_only:
        print(f"{'ID':<5} {'NUM':<4} {'PROTO':<7} {'HOST':<16} {'PORT':<6} {'USERNAME':<12} {'PASSWORD':<24} URL")
    scheme = "socks5" if args.protocol == "socks5" else "http"

    for modem in config["modems"]:
        if not modem.get("enabled", True):
            continue
        username = str(modem.get("username") or "")
        password = str(modem.get("password") or "")
        auth = ""
        if username or password:
            auth = f"{quote(username, safe='')}:{quote(password, safe='')}@"
        url = f"{scheme}://{auth}{host}:{modem['proxy_port']}"
        if args.urls_only:
            print(url)
        else:
            number_text = "-" if modem.get("number") is None else str(modem.get("number"))
            print(
                f"{modem['id']:<5} {number_text:<4} {scheme:<7} {host:<16} {modem['proxy_port']:<6} "
                f"{username:<12} {password:<24} {url}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
