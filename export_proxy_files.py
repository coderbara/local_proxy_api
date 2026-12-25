"""Generate proxy credential lists and sticker-based switch links.

Creates in the output directory (default: project directory):
  proxies_http.txt          - client HTTP proxy URLs with credentials
  proxies_socks5.txt        - client SOCKS5 proxy URLs with credentials
  proxies_http_local.txt    - same HTTP URLs via 127.0.0.1
  proxies_socks5_local.txt  - same SOCKS5 URLs via 127.0.0.1
  proxies_by_sticker.csv    - full table: sticker, id, login, password, URLs, links
  switch_links.txt          - switch/status links using sticker number

All URLs use the sticker number (number field) for API calls when available.
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path
from urllib.parse import quote

from modem_common import BASE_DIR, ConfigError, add_common_args, load_config


def _with_key(url: str, api_key: str) -> str:
    if not api_key:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}key={quote(api_key, safe='')}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate proxy lists and sticker switch links")
    add_common_args(parser)
    parser.add_argument("--public-ip", default="", help="Override settings.public_ip")
    parser.add_argument("--api-base", default="", help="Override API base URL, e.g. http://1.2.3.4:5000")
    parser.add_argument("--output-dir", default="", help="Output directory (default: config directory)")
    args = parser.parse_args()

    try:
        config = load_config(args.config)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2

    settings = config["settings"]
    public_ip = str(args.public_ip or settings.get("public_ip") or "").strip()
    if not args.api_base and not public_ip:
        print("ERROR: public_ip is empty; pass --public-ip or set settings.public_ip", file=sys.stderr)
        return 2
    api_port = int(settings.get("api_port", 5000))
    api_base = args.api_base.strip().rstrip("/") or f"http://{public_ip}:{api_port}"
    api_key = str(settings.get("api_key") or "").strip()
    out_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else Path(config["path"]).resolve().parent
    out_dir.mkdir(parents=True, exist_ok=True)

    modems = [m for m in config["modems"] if m.get("enabled", True)]
    modems.sort(key=lambda m: (m.get("number") is None, m.get("number") or 0, m["id"]))

    http_lines: list[str] = []
    socks_lines: list[str] = []
    http_local_lines: list[str] = []
    socks_local_lines: list[str] = []
    csv_rows: list[list[str]] = []
    switch_blocks: list[str] = []

    for modem in modems:
        number = modem.get("number")
        sticker = str(number) if number is not None else modem["id"]
        ref = quote(sticker, safe="")
        username = str(modem.get("username") or "")
        password = str(modem.get("password") or "")
        auth = ""
        if username or password:
            auth = f"{quote(username, safe='')}:{quote(password, safe='')}@"
        port = modem["proxy_port"]

        http_url = f"http://{auth}{public_ip}:{port}"
        socks_url = f"socks5://{auth}{public_ip}:{port}"
        http_local = f"http://{auth}127.0.0.1:{port}"
        socks_local = f"socks5://{auth}127.0.0.1:{port}"
        http_lines.append(http_url)
        socks_lines.append(socks_url)
        http_local_lines.append(http_local)
        socks_local_lines.append(socks_local)

        switch_url = _with_key(f"{api_base}/modems/{ref}/switch_network", api_key)
        status_url = _with_key(f"{api_base}/modems/{ref}/status", api_key)
        events_url = _with_key(f"{api_base}/modems/{ref}/events?limit=50", api_key)
        legacy_url = _with_key(f"{api_base}/switch_network?id={ref}", api_key)

        csv_rows.append(
            [
                sticker,
                modem["id"],
                username,
                password,
                str(port),
                modem["modem_ip"],
                http_url,
                socks_url,
                http_local,
                socks_local,
                status_url,
                switch_url,
                legacy_url,
                events_url,
            ]
        )
        switch_blocks.append(
            f"#{sticker} ({modem['id']}) port {port}, modem {modem['modem_ip']}\n"
            f"  STATUS: {status_url}\n"
            f"  SWITCH: {switch_url}\n"
            f"  LEGACY: {legacy_url}\n"
            f"  EVENTS: {events_url}"
        )

    (out_dir / "proxies_http.txt").write_text("\n".join(http_lines) + "\n", encoding="utf-8")
    (out_dir / "proxies_socks5.txt").write_text("\n".join(socks_lines) + "\n", encoding="utf-8")
    (out_dir / "proxies_http_local.txt").write_text("\n".join(http_local_lines) + "\n", encoding="utf-8")
    (out_dir / "proxies_socks5_local.txt").write_text("\n".join(socks_local_lines) + "\n", encoding="utf-8")

    with (out_dir / "proxies_by_sticker.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh, delimiter=";")
        writer.writerow(
            [
                "sticker",
                "id",
                "username",
                "password",
                "proxy_port",
                "modem_ip",
                "http_url",
                "socks5_url",
                "http_url_local",
                "socks5_url_local",
                "status_url",
                "switch_url",
                "legacy_switch_url",
                "events_url",
            ]
        )
        writer.writerows(csv_rows)

    switch_text = (
        f"Generated for {len(modems)} enabled modems; API {api_base}\n"
        f"Switch URLs use sticker number (modem number), not the mNN id.\n\n"
        + "\n\n".join(switch_blocks)
        + "\n"
    )
    (out_dir / "switch_links.txt").write_text(switch_text, encoding="utf-8")

    print(f"Generated files in {out_dir}:")
    print(f"  proxies_http.txt          ({len(http_lines)} URLs)")
    print(f"  proxies_socks5.txt        ({len(socks_lines)} URLs)")
    print(f"  proxies_http_local.txt    ({len(http_local_lines)} URLs)")
    print(f"  proxies_socks5_local.txt  ({len(socks_local_lines)} URLs)")
    print(f"  proxies_by_sticker.csv    ({len(csv_rows)} rows, includes logins/passwords/links)")
    print(f"  switch_links.txt          ({len(switch_blocks)} modem blocks)")
    print("NOTE: these files contain secrets - do not publish them.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
