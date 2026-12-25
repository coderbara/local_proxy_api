"""Multi-modem HTTP/HTTPS proxy.

For every modem in modems.json a separate TCP listener is started on its
proxy_port. Every outgoing connection is bound to the local IP address that
belongs to that modem's LAN subnet, so traffic leaves through the right modem.

Usage:
    python proxy_server.py [--config modems.json] [--ids m01,m02]
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hmac
import ipaddress
import logging
import select
import socket
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from modem_common import (
    BASE_DIR,
    ConfigError,
    add_common_args,
    force_socket_to_interface,
    load_config,
    resolve_source_ip,
    selected_modems,
)
from modem_logs import setup_file_logging

BUFFER_SIZE = 8192
MAX_HEADER_SIZE = 64 * 1024
MAX_BODY_SIZE = 64 * 1024 * 1024  # 64 MB for plain HTTP request bodies

LOGGER_NAME = "proxy_server"
logger = logging.getLogger(LOGGER_NAME)


def modem_label(modem: dict[str, Any]) -> str:
    number = modem.get("number")
    return f"{modem['id']}/#{number}" if number is not None else str(modem["id"])


def setup_logging(max_bytes: int = 10 * 1024 * 1024, backup_count: int = 5) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(threadName)s - %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    setup_file_logging("proxy_server.log", max_bytes=max_bytes, backup_count=backup_count)


class UnsupportedRequest(ValueError):
    """Raised when the client request cannot be proxied by this server."""

    def __init__(self, message: str, status: str = "400 Bad Request"):
        super().__init__(message)
        self.status = status


class SourceBindError(RuntimeError):
    pass


def send_error(
    client_socket: socket.socket,
    status: str,
    message: str,
    extra_headers: list[str] | None = None,
) -> None:
    body = f"{message}\n".encode("utf-8", errors="replace")
    lines = [
        f"HTTP/1.1 {status}",
        "Content-Type: text/plain; charset=utf-8",
        f"Content-Length: {len(body)}",
        "Connection: close",
    ]
    if extra_headers:
        lines.extend(extra_headers)
    response = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + body
    try:
        client_socket.sendall(response)
    except OSError:
        pass


def _auth_user_candidates(modem: dict[str, Any]) -> list[str]:
    """Valid proxy logins for a modem: configured username and sticker number."""
    username = str(modem.get("username") or "")
    candidates: list[str] = []
    if username:
        candidates.append(username)
    number = modem.get("number")
    if number is not None:
        sticker = str(number)
        if sticker and sticker not in candidates:
            candidates.append(sticker)
    return candidates


def check_proxy_auth(header_lines: list[bytes], modem: dict[str, Any]) -> bool:
    """Validate Proxy-Authorization: Basic user:password for this modem."""
    username = str(modem.get("username") or "")
    password = str(modem.get("password") or "")
    if not username and not password:
        return True
    raw_value = find_header(header_lines, b"Proxy-Authorization")
    if not raw_value:
        return False
    try:
        scheme, encoded = raw_value.decode("latin-1").split(None, 1)
    except ValueError:
        return False
    if scheme.lower() != "basic":
        return False
    try:
        decoded = base64.b64decode(encoded.strip(), validate=True)
    except (binascii.Error, ValueError):
        return False
    candidates = _auth_user_candidates(modem)
    return any(
        hmac.compare_digest(decoded, f"{login}:{password}".encode("utf-8"))
        for login in candidates
    )


def send_auth_required(client_socket: socket.socket, modem: dict[str, Any]) -> None:
    send_error(
        client_socket,
        "407 Proxy Authentication Required",
        "Proxy authentication required",
        [f'Proxy-Authenticate: Basic realm="modem-proxy-{modem["id"]}"'],
    )


def recv_exact(sock: socket.socket, length: int) -> bytes:
    data = b""
    while len(data) < length:
        chunk = sock.recv(length - len(data))
        if not chunk:
            raise ConnectionError("Connection closed by peer")
        data += chunk
    return data


def recv_socks5_address(
    client_socket: socket.socket, atyp: int
) -> tuple[str, int, int]:
    """Read ATYP + DST.ADDR + DST.PORT (ATYP already consumed)."""
    if atyp == 0x01:
        host = socket.inet_ntoa(recv_exact(client_socket, 4))
        family = socket.AF_INET
    elif atyp == 0x03:
        length = recv_exact(client_socket, 1)[0]
        host = recv_exact(client_socket, length).decode("ascii", errors="ignore")
        family = socket.AF_INET
    elif atyp == 0x04:
        host = socket.inet_ntop(socket.AF_INET6, recv_exact(client_socket, 16))
        family = socket.AF_INET6
    else:
        raise UnsupportedRequest(f"Unsupported SOCKS5 address type: {atyp}")
    port = struct.unpack("!H", recv_exact(client_socket, 2))[0]
    return host, port, family


def send_socks5_reply(
    client_socket: socket.socket,
    rep: int,
    bind_host: str = "0.0.0.0",
    bind_port: int = 0,
) -> None:
    try:
        packed_ip = socket.inet_aton(bind_host)
    except OSError:
        packed_ip = socket.inet_aton("0.0.0.0")
    try:
        client_socket.sendall(
            b"\x05" + bytes([rep]) + b"\x00\x01" + packed_ip + struct.pack("!H", bind_port)
        )
    except OSError:
        pass


def socks5_error_code(exc: Exception) -> int:
    if isinstance(exc, SourceBindError):
        return 0x03  # network unreachable
    if isinstance(exc, socket.gaierror):
        return 0x04  # host unreachable
    if isinstance(exc, ConnectionRefusedError):
        return 0x05  # connection refused
    if isinstance(exc, socket.timeout):
        return 0x04  # host unreachable (timeout)
    code = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
    if code in (10061, 111):
        return 0x05
    if code in (10051, 10065, 101):
        return 0x03
    if code in (10060, 110):
        return 0x04
    return 0x01  # general failure


def is_lan_client(address: str | None) -> bool:
    """True for loopback/RFC1918 clients that can reach the local LAN address."""
    if not address:
        return False
    try:
        ip_obj = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip_obj.version != 4:
        return ip_obj.is_loopback
    if ip_obj.is_loopback:
        return True
    return any(
        ip_obj in ipaddress.ip_network(net)
        for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    )


def connect_via_modem(
    modem: dict[str, Any],
    host: str,
    port: int,
    settings: dict[str, Any],
) -> socket.socket:
    source_ip = resolve_source_ip(modem)
    if not source_ip:
        raise SourceBindError(
            f"No local IPv4 in {modem['modem_ip']}/"
            f"{modem.get('subnet_prefix', 24)} for {modem['id']} "
            f"(is the modem adapter connected?)"
        )
    timeout = float(settings.get("proxy_connect_timeout", 30.0))
    remote_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    remote_socket.settimeout(timeout)
    try:
        remote_socket.bind((source_ip, 0))
        # Pin outgoing packets to the modem interface even if a VPN changes the
        # system default route (Outline TAP, etc.).
        force_socket_to_interface(remote_socket, source_ip)
        remote_socket.connect((host, port))
    except Exception:
        remote_socket.close()
        raise
    return remote_socket


def parse_host_port(target: str, default_port: int) -> tuple[str, int]:
    target = target.strip()
    if not target:
        raise UnsupportedRequest("Empty target host")
    if target.startswith("["):  # [ipv6]:port
        end = target.find("]")
        if end == -1:
            raise UnsupportedRequest(f"Invalid target: {target}")
        host = target[1:end]
        rest = target[end + 1 :]
        port = int(rest[1:]) if rest.startswith(":") and rest[1:] else default_port
    elif ":" in target:
        host, port_str = target.rsplit(":", 1)
        port = int(port_str) if port_str else default_port
    else:
        host, port = target, default_port
    if not host or not (1 <= port <= 65535):
        raise UnsupportedRequest(f"Invalid target: {target}")
    return host, port


def parse_header_lines(header_bytes: bytes) -> list[bytes]:
    return [line for line in header_bytes.split(b"\r\n")[1:] if line]


def find_header(header_lines: list[bytes], name: bytes) -> bytes | None:
    lower_name = name.lower() + b":"
    for line in header_lines:
        if line.split(b":", 1)[0].strip().lower() + b":" == lower_name:
            return line.split(b":", 1)[1].strip()
    return None


def read_http_request(
    client_socket: socket.socket,
) -> tuple[bytes, bytes, list[bytes]] | None:
    """Read headers and (if present) request body from the client socket."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = client_socket.recv(BUFFER_SIZE)
        if not chunk:
            if not data:
                return None
            raise UnsupportedRequest("Incomplete request headers")
        data += chunk
        if len(data) > MAX_HEADER_SIZE and b"\r\n\r\n" not in data:
            raise UnsupportedRequest("Request headers too large", "431 Request Header Fields Too Large")

    header_end = data.index(b"\r\n\r\n")
    header_bytes = data[:header_end]
    body = data[header_end + 4 :]
    header_lines = parse_header_lines(header_bytes)

    transfer_encoding = find_header(header_lines, b"Transfer-Encoding")
    if transfer_encoding and b"chunked" in transfer_encoding.lower():
        raise UnsupportedRequest(
            "Chunked request bodies are not supported by this proxy",
            "501 Not Implemented",
        )

    expect = find_header(header_lines, b"Expect")
    if expect and b"100-continue" in expect.lower():
        try:
            client_socket.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
        except OSError:
            raise UnsupportedRequest("Client closed connection while waiting for 100 Continue")

    content_length_raw = find_header(header_lines, b"Content-Length")
    if content_length_raw:
        try:
            content_length = int(content_length_raw)
        except ValueError as exc:
            raise UnsupportedRequest("Invalid Content-Length header") from exc
        if content_length < 0 or content_length > MAX_BODY_SIZE:
            raise UnsupportedRequest("Request body too large", "413 Payload Too Large")
        while len(body) < content_length:
            chunk = client_socket.recv(min(BUFFER_SIZE, content_length - len(body)))
            if not chunk:
                raise UnsupportedRequest("Client closed connection while sending body")
            body += chunk
        body = body[:content_length]

    return header_bytes, body, header_lines


class UdpAssociation:
    __slots__ = (
        "id",
        "modem",
        "control_socket",
        "peer_ip",
        "client_udp",
        "out_sock",
        "allowed_targets",
        "closed",
    )

    def __init__(
        self,
        assoc_id: int,
        modem: dict[str, Any],
        control_socket: socket.socket,
        peer_ip: str,
        out_sock: socket.socket,
    ):
        self.id = assoc_id
        self.modem = modem
        self.control_socket = control_socket
        self.peer_ip = peer_ip
        self.client_udp: tuple[str, int] | None = None
        self.out_sock = out_sock
        self.allowed_targets: set[tuple[str, int]] = set()
        self.closed = False


class UdpRelay:
    """Per-modem UDP relay for SOCKS5 UDP ASSOCIATE on the modem's port."""

    def __init__(self, modem: dict[str, Any], settings: dict[str, Any]):
        self.modem = modem
        self.settings = settings
        self.port = int(modem["proxy_port"])
        self.lock = threading.Lock()
        self.associations: dict[int, UdpAssociation] = {}
        self.client_map: dict[tuple[str, int], int] = {}
        self.next_id = 1
        bind_host = str(settings.get("proxy_bind_host", "0.0.0.0"))
        self.relay_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.relay_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.relay_socket.bind((bind_host, self.port))
        except OSError:
            self.relay_socket.close()
            raise
        self.relay_socket.setblocking(False)
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name=f"udp-{self.modem['id']}", daemon=True
        )
        self._thread.start()

    def add_association(
        self,
        control_socket: socket.socket,
        peer_ip: str,
        requested_hint: tuple[str, int] | None = None,
    ) -> UdpAssociation:
        source_ip = resolve_source_ip(self.modem)
        if not source_ip:
            raise SourceBindError(
                f"No local IPv4 in {self.modem['modem_ip']}/"
                f"{self.modem.get('subnet_prefix', 24)} for {self.modem['id']}"
            )
        out_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            out_sock.bind((source_ip, 0))
            force_socket_to_interface(out_sock, source_ip)
            out_sock.setblocking(False)
        except OSError:
            out_sock.close()
            raise
        with self.lock:
            assoc_id = self.next_id
            self.next_id += 1
            assoc = UdpAssociation(
                assoc_id, self.modem, control_socket, peer_ip, out_sock
            )
            self.associations[assoc_id] = assoc
            if requested_hint:
                hint_ip, hint_port = requested_hint
                if (
                    hint_port
                    and 1 <= hint_port <= 65535
                    and hint_ip in ("0.0.0.0", "::", "", peer_ip)
                ):
                    self.client_map[(peer_ip, hint_port)] = assoc_id
            return assoc

    def remove_association(self, assoc_id: int) -> None:
        with self.lock:
            assoc = self.associations.get(assoc_id)
            if assoc is not None:
                assoc.closed = True

    def _drop_locked(self, assoc: UdpAssociation) -> None:
        self.associations.pop(assoc.id, None)
        for key in [k for k, v in self.client_map.items() if v == assoc.id]:
            self.client_map.pop(key, None)
        try:
            assoc.out_sock.close()
        except OSError:
            pass

    def _run(self) -> None:
        while True:
            with self.lock:
                for assoc in list(self.associations.values()):
                    if assoc.closed:
                        self._drop_locked(assoc)
                assocs = [a for a in self.associations.values() if not a.closed]
            watched = [self.relay_socket] + [a.out_sock for a in assocs]
            try:
                readable, _, _ = select.select(watched, [], [], 0.5)
            except (OSError, ValueError):
                time.sleep(0.05)
                continue
            for sock in readable:
                try:
                    if sock is self.relay_socket:
                        self._handle_client_datagram()
                    else:
                        self._handle_target_datagram(sock, assocs)
                except Exception as exc:  # noqa: BLE001
                    logger.error("[%s] UDP relay error: %s", self.modem["id"], exc)

    @staticmethod
    def _parse_udp_request(data: bytes) -> tuple[str, int, int, bytes] | None:
        if len(data) < 4 or data[0:2] != b"\x00\x00" or data[2] != 0:
            return None
        atyp = data[3]
        if atyp == 0x01:
            if len(data) < 10:
                return None
            host = socket.inet_ntoa(data[4:8])
            port = struct.unpack("!H", data[8:10])[0]
            offset = 10
        elif atyp == 0x03:
            if len(data) < 5:
                return None
            length = data[4]
            if len(data) < 5 + length + 2:
                return None
            host = data[5 : 5 + length].decode("ascii", errors="ignore")
            port = struct.unpack("!H", data[5 + length : 7 + length])[0]
            offset = 7 + length
        elif atyp == 0x04:
            if len(data) < 22:
                return None
            host = socket.inet_ntop(socket.AF_INET6, data[4:20])
            port = struct.unpack("!H", data[20:22])[0]
            offset = 22
        else:
            return None
        return host, port, atyp, data[offset:]

    def _handle_client_datagram(self) -> None:
        try:
            data, addr = self.relay_socket.recvfrom(65535)
        except OSError:
            return
        parsed = self._parse_udp_request(data)
        if parsed is None:
            return
        host, port, atyp, payload = parsed
        if not (1 <= port <= 65535):
            return
        with self.lock:
            assoc_id = self.client_map.get(addr)
            assoc = self.associations.get(assoc_id) if assoc_id is not None else None
            if assoc is not None and assoc.closed:
                assoc = None
            if assoc is None:
                candidates = [
                    a
                    for a in self.associations.values()
                    if not a.closed and a.client_udp is None and a.peer_ip == addr[0]
                ]
                if not candidates:
                    return
                assoc = sorted(candidates, key=lambda a: a.id)[0]
            if assoc.client_udp is None:
                assoc.client_udp = addr
                self.client_map[addr] = assoc.id
        if atyp == 0x04:
            return  # outgoing UDP sockets are IPv4 only
        if atyp == 0x03:
            try:
                target_host = socket.gethostbyname(host)
            except OSError:
                return
        else:
            target_host = host
        target = (target_host, port)
        try:
            assoc.out_sock.sendto(payload, target)
            assoc.allowed_targets.add(target)
        except OSError:
            return

    def _handle_target_datagram(
        self, sock: socket.socket, assocs: list[UdpAssociation]
    ) -> None:
        assoc = next((a for a in assocs if a.out_sock is sock), None)
        if assoc is None or assoc.closed:
            return
        try:
            data, source = sock.recvfrom(65535)
        except OSError:
            return
        if source not in assoc.allowed_targets or assoc.client_udp is None:
            return
        try:
            header = (
                b"\x00\x00\x00\x01"
                + socket.inet_aton(source[0])
                + struct.pack("!H", source[1])
            )
            self.relay_socket.sendto(header + data, assoc.client_udp)
        except OSError:
            pass


class ProxyServer:
    def __init__(self, config: dict[str, Any], ids: list[str] | None = None):
        self.settings = config["settings"]
        self.modems = selected_modems(config, ids)
        self._connections: list[threading.Thread] = []
        self.udp_relays: dict[str, UdpRelay] = {}

    def start(self) -> None:
        bind_host = str(self.settings.get("proxy_bind_host", "0.0.0.0"))
        listeners: list[tuple[socket.socket, dict[str, Any]]] = []

        for modem in self.modems:
            server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                server_socket.bind((bind_host, int(modem["proxy_port"])))
                server_socket.listen(128)
            except OSError as exc:
                logger.error(
                    "[%s] Cannot listen on %s:%s: %s",
                    modem["id"],
                    bind_host,
                    modem["proxy_port"],
                    exc,
                )
                server_socket.close()
                continue
            listeners.append((server_socket, modem))

        if not listeners:
            raise RuntimeError("No proxy listeners could be started")

        for server_socket, modem in listeners:
            thread = threading.Thread(
                target=self._accept_loop,
                args=(server_socket, modem),
                name=f"listen-{modem['id']}",
                daemon=True,
            )
            thread.start()
            logger.info(
                "[%s] Proxy listening on %s:%s (modem %s, sticker #%s)",
                modem_label(modem),
                bind_host,
                modem["proxy_port"],
                modem["modem_ip"],
                modem.get("number"),
            )

        for _server_socket, modem in listeners:
            try:
                relay = UdpRelay(modem, self.settings)
                relay.start()
                self.udp_relays[modem["id"]] = relay
                logger.info(
                    "[%s] SOCKS5 UDP relay listening on %s:%s/udp",
                    modem_label(modem),
                    bind_host,
                    modem["proxy_port"],
                )
            except OSError as exc:
                logger.error(
                    "[%s] Cannot bind UDP relay on %s:%s: %s",
                    modem["id"],
                    bind_host,
                    modem["proxy_port"],
                    exc,
                )

        logger.info(
            "Started %d proxy listener(s) (HTTP + SOCKS5 TCP/UDP), %d UDP relay(s)",
            len(listeners),
            len(self.udp_relays),
        )
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            logger.info("Proxy server stopped")
        finally:
            for server_socket, _ in listeners:
                try:
                    server_socket.close()
                except OSError:
                    pass
            for relay in self.udp_relays.values():
                try:
                    relay.relay_socket.close()
                except OSError:
                    pass

    def _accept_loop(self, server_socket: socket.socket, modem: dict[str, Any]) -> None:
        while True:
            try:
                client_socket, addr = server_socket.accept()
            except OSError as exc:
                logger.error("[%s] Accept failed: %s", modem["id"], exc)
                return
            logger.info(
                "[%s] New connection from %s:%s", modem["id"], addr[0], addr[1]
            )
            thread = threading.Thread(
                target=self.handle_client,
                args=(client_socket, modem),
                name=str(modem["id"]),
                daemon=True,
            )
            thread.start()

    def handle_client(self, client_socket: socket.socket, modem: dict[str, Any]) -> None:
        try:
            client_socket.settimeout(30.0)
            try:
                first_byte = client_socket.recv(1, socket.MSG_PEEK)
            except socket.timeout:
                return
            if not first_byte:
                return
            if first_byte[0] == 0x05:
                self.handle_socks5(client_socket, modem)
                return
            request = read_http_request(client_socket)
            if request is None:
                return
            header_bytes, body, header_lines = request
            first_line = header_bytes.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
            # Stop using the short header timeout from here on.
            client_socket.settimeout(None)

            if not check_proxy_auth(header_lines, modem):
                logger.warning(
                    "[%s] Proxy authentication required or failed", modem["id"]
                )
                send_auth_required(client_socket, modem)
                return

            if first_line.startswith("CONNECT "):
                self.handle_connect(client_socket, first_line, modem)
            else:
                self.handle_http(client_socket, header_bytes, body, first_line, modem)
        except UnsupportedRequest as exc:
            logger.warning("[%s] Bad request: %s", modem["id"], exc)
            send_error(client_socket, exc.status, str(exc))
        except socket.timeout:
            logger.warning("[%s] Client timed out while sending request", modem["id"])
        except Exception as exc:  # noqa: BLE001 - keep proxy alive for any client error
            logger.error("[%s] Error handling client: %s", modem["id"], exc)
        finally:
            try:
                client_socket.close()
            except OSError:
                pass

    def handle_socks5(self, client_socket: socket.socket, modem: dict[str, Any]) -> None:
        """SOCKS5 (RFC 1928) with username/password auth (RFC 1929).

        Supported commands: CONNECT (0x01) and UDP ASSOCIATE (0x03).
        BIND (0x02) is not supported.
        """
        try:
            client_socket.settimeout(30.0)
            header = recv_exact(client_socket, 2)
            if header[0] != 0x05:
                return
            nmethods = header[1]
            methods = recv_exact(client_socket, nmethods)

            username = str(modem.get("username") or "")
            password = str(modem.get("password") or "")
            if username or password:
                if 0x02 not in methods:
                    client_socket.sendall(b"\x05\xff")
                    logger.warning("[%s] SOCKS5 client did not offer username/password auth", modem["id"])
                    return
                client_socket.sendall(b"\x05\x02")
                auth_ver = recv_exact(client_socket, 1)
                if auth_ver != b"\x01":
                    client_socket.sendall(b"\x01\x01")
                    return
                ulen = recv_exact(client_socket, 1)[0]
                uname = recv_exact(client_socket, ulen)
                plen = recv_exact(client_socket, 1)[0]
                passwd = recv_exact(client_socket, plen)
                user_bytes = [login.encode("utf-8") for login in _auth_user_candidates(modem)]
                if not (
                    any(hmac.compare_digest(uname, candidate) for candidate in user_bytes)
                    and hmac.compare_digest(passwd, password.encode("utf-8"))
                ):
                    client_socket.sendall(b"\x01\x01")
                    logger.warning("[%s] SOCKS5 authentication failed", modem["id"])
                    return
                client_socket.sendall(b"\x01\x00")
            else:
                if 0x00 not in methods:
                    client_socket.sendall(b"\x05\xff")
                    return
                client_socket.sendall(b"\x05\x00")

            request_header = recv_exact(client_socket, 4)
            if request_header[0] != 0x05:
                return
            command = request_header[1]
            atyp = request_header[3]
            host, port, family = recv_socks5_address(client_socket, atyp)

            if command == 0x01:
                self._socks5_connect(client_socket, modem, host, port, family)
            elif command == 0x03:
                self._socks5_udp_associate(client_socket, modem, host, port)
            elif command == 0x02:
                send_socks5_reply(client_socket, 0x07)  # command not supported
            else:
                send_socks5_reply(client_socket, 0x07)
        except UnsupportedRequest as exc:
            logger.warning("[%s] SOCKS5 bad request: %s", modem["id"], exc)
            send_socks5_reply(client_socket, 0x08)  # address type not supported
        except (OSError, ConnectionError, ValueError):
            logger.info("[%s] SOCKS5 handshake closed/error", modem["id"])

    def _socks5_connect(
        self,
        client_socket: socket.socket,
        modem: dict[str, Any],
        host: str,
        port: int,
        family: int,
    ) -> None:
        remote_socket: socket.socket | None = None
        established = False
        try:
            if family == socket.AF_INET6:
                send_socks5_reply(client_socket, 0x08)
                return
            remote_socket = connect_via_modem(modem, host, port, self.settings)
            try:
                local_ip, local_port = remote_socket.getsockname()[:2]
            except OSError:
                local_ip, local_port = "0.0.0.0", 0
            send_socks5_reply(client_socket, 0x00, str(local_ip), int(local_port))
            established = True
            client_socket.settimeout(None)
            remote_socket.settimeout(None)
            idle_timeout = float(self.settings.get("proxy_idle_timeout", 300.0))
            self.relay_data(client_socket, remote_socket, idle_timeout, modem)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "[%s] SOCKS5 CONNECT failed to %s:%s (source %s) - %s",
                modem_label(modem),
                host,
                port,
                resolve_source_ip(modem),
                exc,
            )
            if not established:
                send_socks5_reply(client_socket, socks5_error_code(exc))
        finally:
            if remote_socket is not None:
                try:
                    remote_socket.close()
                except OSError:
                    pass

    def _socks5_udp_associate(
        self,
        client_socket: socket.socket,
        modem: dict[str, Any],
        host: str,
        port: int,
    ) -> None:
        relay = self.udp_relays.get(modem["id"])
        if relay is None:
            send_socks5_reply(client_socket, 0x01)
            logger.error("[%s] SOCKS5 UDP ASSOCIATE failed: UDP relay is not running", modem["id"])
            return
        try:
            peer_ip = client_socket.getpeername()[0]
            local_ip = client_socket.getsockname()[0]
        except OSError:
            send_socks5_reply(client_socket, 0x01)
            return
        try:
            assoc = relay.add_association(client_socket, peer_ip, (host, port))
        except Exception as exc:  # noqa: BLE001
            logger.error("[%s] SOCKS5 UDP ASSOCIATE failed: %s", modem["id"], exc)
            send_socks5_reply(client_socket, socks5_error_code(exc))
            return

        try:
            if is_lan_client(peer_ip):
                advertise_host = local_ip
            else:
                advertise_host = str(self.settings.get("public_ip") or "").strip() or local_ip
            send_socks5_reply(client_socket, 0x00, advertise_host, relay.port)
            logger.info(
                "[%s] SOCKS5 UDP ASSOCIATE from %s -> relay %s:%s/udp",
                modem["id"],
                peer_ip,
                advertise_host,
                relay.port,
            )
            client_socket.settimeout(None)
            # Keep TCP control connection open until the client closes it.
            while True:
                data = client_socket.recv(1024)
                if not data:
                    break
        finally:
            relay.remove_association(assoc.id)

    def handle_connect(
        self, client_socket: socket.socket, first_line: str, modem: dict[str, Any]
    ) -> None:
        """HTTPS tunnel via HTTP CONNECT."""
        parts = first_line.split(" ")
        if len(parts) < 2:
            send_error(client_socket, "400 Bad Request", "Malformed CONNECT request")
            return
        try:
            host, port = parse_host_port(parts[1], 443)
        except (UnsupportedRequest, ValueError) as exc:
            send_error(client_socket, "400 Bad Request", f"Invalid CONNECT target: {exc}")
            return

        remote_socket: socket.socket | None = None
        established = False
        try:
            remote_socket = connect_via_modem(modem, host, port, self.settings)
            client_socket.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            established = True
            client_socket.settimeout(None)
            remote_socket.settimeout(None)
            idle_timeout = float(self.settings.get("proxy_idle_timeout", 300.0))
            self.relay_data(client_socket, remote_socket, idle_timeout, modem)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "[%s] CONNECT failed to %s:%s (source %s) - %s",
                modem_label(modem),
                host,
                port,
                resolve_source_ip(modem),
                exc,
            )
            if not established:
                send_error(client_socket, "502 Bad Gateway", f"CONNECT failed: {exc}")
        finally:
            if remote_socket is not None:
                try:
                    remote_socket.close()
                except OSError:
                    pass

    def handle_http(
        self,
        client_socket: socket.socket,
        header_bytes: bytes,
        body: bytes,
        first_line: str,
        modem: dict[str, Any],
    ) -> None:
        """Plain HTTP proxy request (absolute-form http:// URL)."""
        parts = first_line.split(" ", 2)
        if len(parts) < 3:
            send_error(client_socket, "400 Bad Request", "Malformed HTTP request line")
            return
        method, url, version = parts
        header_lines = parse_header_lines(header_bytes)

        host_header: str | None = None
        if url.startswith("http://"):
            parsed = urlsplit(url)
            host = parsed.hostname
            try:
                port = parsed.port or 80
            except ValueError:
                send_error(client_socket, "400 Bad Request", "Invalid URL port")
                return
            path = urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
            host_header = parsed.netloc.rsplit("@", 1)[-1]
        elif url.startswith("/"):
            raw_host = find_header(header_lines, b"Host")
            if not raw_host:
                send_error(client_socket, "400 Bad Request", "Relative URL without Host header")
                return
            host_header = raw_host.decode("latin-1")
            try:
                host, port = parse_host_port(host_header, 80)
            except (UnsupportedRequest, ValueError) as exc:
                send_error(client_socket, "400 Bad Request", f"Invalid Host header: {exc}")
                return
            path = url
        else:
            logger.warning("[%s] Unsupported URL: %s", modem["id"], url)
            send_error(
                client_socket,
                "400 Bad Request",
                "Only http:// URLs are supported; use CONNECT for HTTPS",
            )
            return

        if not host:
            send_error(client_socket, "400 Bad Request", "Empty target host")
            return
        if not (1 <= port <= 65535):
            send_error(client_socket, "400 Bad Request", "Invalid target port")
            return

        hop_by_hop = {
            b"connection",
            b"proxy-connection",
            b"keep-alive",
            b"proxy-authenticate",
            b"proxy-authorization",
            b"upgrade",
            b"te",
            b"trailer",
            b"expect",
        }
        out_lines: list[bytes] = [
            f"{method} {path} {version}".encode("latin-1", errors="replace")
        ]
        has_host = False
        for line in header_lines:
            name = line.split(b":", 1)[0].strip().lower()
            if name in hop_by_hop:
                continue
            if name == b"host":
                has_host = True
            out_lines.append(line)
        if not has_host and host_header:
            out_lines.append(f"Host: {host_header}".encode("latin-1", errors="replace"))
        out_lines.append(b"Connection: close")
        new_request = b"\r\n".join(out_lines) + b"\r\n\r\n" + body

        remote_socket: socket.socket | None = None
        bytes_sent = 0
        try:
            remote_socket = connect_via_modem(modem, host, port, self.settings)
            remote_socket.sendall(new_request)
            remote_socket.settimeout(float(self.settings.get("http_read_timeout", 120.0)))
            while True:
                data = remote_socket.recv(BUFFER_SIZE)
                if not data:
                    break
                client_socket.sendall(data)
                bytes_sent += len(data)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "[%s] HTTP request failed to %s:%s (source %s) - %s",
                modem_label(modem),
                host,
                port,
                resolve_source_ip(modem),
                exc,
            )
            if bytes_sent == 0:
                send_error(client_socket, "502 Bad Gateway", f"HTTP request failed: {exc}")
        finally:
            if remote_socket is not None:
                try:
                    remote_socket.close()
                except OSError:
                    pass

    @staticmethod
    def relay_data(
        client_socket: socket.socket,
        remote_socket: socket.socket,
        idle_timeout: float,
        modem: dict[str, Any],
    ) -> None:
        """Bidirectional data relay for HTTPS CONNECT tunnels."""
        sockets = [client_socket, remote_socket]
        try:
            while True:
                readable, _, exceptional = select.select(
                    sockets, [], sockets, idle_timeout
                )
                if not readable and not exceptional:
                    logger.info("[%s] Tunnel idle timeout", modem["id"])
                    return
                if exceptional:
                    return
                for sock in readable:
                    data = sock.recv(BUFFER_SIZE)
                    if not data:
                        return
                    target = remote_socket if sock is client_socket else client_socket
                    target.sendall(data)
        except (OSError, ValueError):
            return


def main() -> int:
    parser = argparse.ArgumentParser(description="Multi-modem HTTP/HTTPS proxy")
    add_common_args(parser)
    parser.add_argument(
        "--ids",
        default="",
        help="Optional comma-separated modem ids to start (default: all enabled)",
    )
    args = parser.parse_args()

    try:
        config = load_config(args.config)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2

    settings = config["settings"]
    setup_logging(
        int(settings.get("log_max_bytes", 10485760)),
        int(settings.get("log_backup_count", 5)),
    )
    ids = [item for item in args.ids.split(",") if item.strip()] or None
    try:
        server = ProxyServer(config, ids)
        server.start()
    except (ConfigError, RuntimeError) as exc:
        logger.error("Fatal error: %s", exc)
        return 1
    except Exception as exc:  # noqa: BLE001
        logger.error("Fatal error: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
