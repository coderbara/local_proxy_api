"""Generate one combined file with switch links and proxy URLs per sticker.

Creates/overwrites switch_links.txt in the output directory (default: project dir):

  #9
  SWITCH: http://PUBLIC_IP:5000/modems/9/switch_network?key=API_KEY
  HTTP: http://9:PROXY_PASSWORD@PUBLIC_IP:8080
  SOCKS5: socks5://9:PROXY_PASSWORD@PUBLIC_IP:8080

Only enabled modems are included. Proxy login is the sticker number; old
configured usernames (m01...m20) remain accepted by the proxy as aliases.
Legacy generated files (proxies_http.txt, proxies_socks5.txt,
proxies_*_local.txt, proxies_by_sticker.csv) are removed if present.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from urllib.parse import quote

from modem_common import ConfigError, add_common_args, load_config

OBSOLETE_FILES = (
    "proxies_http.txt",
    "proxies_socks5.txt",
    "proxies_http_local.txt",
    "proxies_socks5_local.txt",
    "proxies_by_sticker.csv",
)


def _with_key(url: str, api_key: str) -> str:
    if not api_key:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}key={quote(api_key, safe='')}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate single switch_links.txt file per sticker")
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

    # Remove obsolete multi-file outputs from previous script versions.
    removed: list[str] = []
    for name in OBSOLETE_FILES:
        old_path = out_dir / name
        if old_path.exists():
            try:
                old_path.unlink()
                removed.append(name)
            except OSError as exc:
                print(f"WARNING: cannot remove old file {old_path}: {exc}", file=sys.stderr)

    modems = [m for m in config["modems"] if m.get("enabled", True)]
    modems.sort(key=lambda m: (m.get("number") is None, m.get("number") or 0, m["id"]))

    blocks: list[str] = []
    for modem in modems:
        number = modem.get("number")
        sticker = str(number) if number is not None else modem["id"]
        ref = quote(sticker, safe="")
        login = quote(sticker, safe="")
        password = quote(str(modem.get("password") or ""), safe="")
        auth = f"{login}:{password}@" if (login or password) else ""
        port = modem["proxy_port"]

        switch_url = _with_key(f"{api_base}/modems/{ref}/switch_network", api_key)
        http_url = f"http://{auth}{public_ip}:{port}"
        socks_url = f"socks5://{auth}{public_ip}:{port}"
        blocks.append(
            f"#{sticker}\n"
            f"SWITCH: {switch_url}\n"
            f"HTTP: {http_url}\n"
            f"SOCKS5: {socks_url}"
        )

    target = out_dir / "switch_links.txt"
    target.write_text("\n\n".join(blocks) + "\n", encoding="utf-8")

    print(f"Generated {target} ({len(blocks)} modem blocks)")
    if removed:
        print("Removed obsolete files:", ", ".join(removed))
    print("NOTE: this file contains proxy passwords and API key - do not publish it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
