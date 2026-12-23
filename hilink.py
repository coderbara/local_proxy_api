"""Minimal Huawei HiLink web API client used by API/provision/diagnose scripts."""

from __future__ import annotations

import re
import xml.sax.saxutils as saxutils
from typing import Any

import requests

NETWORK_MODE_MAP = {
    "4g": "02",
    "3g": "01",
    "auto": "03",
}

# CurrentNetworkType values that belong to 3G family on HiLink devices.
THREE_G_TYPES = {"3", "4", "5", "6", "7", "8"}


class HiLinkError(RuntimeError):
    pass


def xml_value(text: str, tag: str, default: str = "") -> str:
    match = re.search(rf"<{re.escape(tag)}>(.*?)</{re.escape(tag)}>", text, re.DOTALL)
    if not match:
        return default
    return match.group(1).strip()


def xml_escape(value: Any) -> str:
    return saxutils.escape(str(value))


class HiLinkClient:
    """Stateless-ish client: fetches a fresh session/token for each call.

    Each instance is meant to be used by a single thread only. A fresh token is
    requested per API call, matching the behaviour of the original single-modem
    script and avoiding stale-token problems on different firmware versions.
    """

    def __init__(self, host: str, timeout: float = 10.0):
        self.host = host
        self.timeout = float(timeout)
        self._http = requests.Session()
        self._http.trust_env = False  # never route local modem calls via a system proxy

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "HiLinkClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _base_url(self) -> str:
        return f"http://{self.host}"

    def get_token(self) -> tuple[str, str]:
        url = f"{self._base_url()}/api/webserver/SesTokInfo"
        try:
            response = self._http.get(url, timeout=self.timeout)
            response.raise_for_status()
        except requests.RequestException as exc:
            raise HiLinkError(f"Failed to get token from {self.host}: {exc}") from exc
        text = response.text
        session_id = xml_value(text, "SesInfo")
        token = xml_value(text, "TokInfo")
        if not session_id or not token:
            raise HiLinkError(f"Failed to parse token/session from {self.host}")
        return session_id, token

    def request(self, endpoint: str, method: str = "GET", data: str | None = None) -> str:
        session_id, token = self.get_token()
        headers = {
            "Cookie": session_id,
            "__RequestVerificationToken": token,
            "Content-Type": "text/xml; charset=UTF-8",
        }
        url = f"{self._base_url()}{endpoint}"
        try:
            kwargs: dict[str, Any] = {"headers": headers, "timeout": self.timeout}
            if data is not None:
                kwargs["data"] = data.encode("utf-8")
            response = self._http.request(method, url, **kwargs)
            response.raise_for_status()
        except requests.RequestException as exc:
            raise HiLinkError(f"Request to {endpoint} on {self.host} failed: {exc}") from exc
        return response.text

    def get_xml(self, endpoint: str) -> str:
        return self.request(endpoint, "GET")

    def post_xml(self, endpoint: str, xml_body: str) -> str:
        return self.request(endpoint, "POST", xml_body)

    def get_device_information(self) -> dict[str, str]:
        text = self.get_xml("/api/device/information")
        keys = (
            "DeviceName",
            "DeviceType",
            "Imei",
            "Imsi",
            "SoftwareVersion",
            "WebUIVersion",
            "HardwareVersion",
            "SimIccid",
            "Msisdn",
        )
        return {key: xml_value(text, key) for key in keys}

    def get_network_type(self) -> str:
        text = self.get_xml("/api/monitoring/status")
        value = xml_value(text, "CurrentNetworkType")
        if not value:
            raise HiLinkError("CurrentNetworkType not found in modem response")
        return value

    def set_network_mode(self, mode: str) -> None:
        if mode not in NETWORK_MODE_MAP:
            raise HiLinkError(f"Invalid network mode: {mode}")
        data = f"""<?xml version="1.0" encoding="UTF-8"?>
<request>
    <NetworkMode>{NETWORK_MODE_MAP[mode]}</NetworkMode>
    <NetworkBand>3FFFFFFF</NetworkBand>
    <LTEBand>7FFFFFFFFFFFFFFF</LTEBand>
</request>"""
        self.post_xml("/api/net/net-mode", data)

    def get_dhcp_settings(self) -> str:
        return self.get_xml("/api/dhcp/settings")

    def set_dhcp_settings(self, dhcp_xml: str) -> str:
        return self.post_xml("/api/dhcp/settings", dhcp_xml)

    def build_dhcp_settings(
        self,
        gateway_ip: str,
        netmask: str = "255.255.255.0",
        dhcp_start: str | None = None,
        dhcp_end: str | None = None,
        lease_time: str | None = None,
    ) -> str:
        prefix = gateway_ip.rsplit(".", 1)[0]
        start = dhcp_start or f"{prefix}.100"
        end = dhcp_end or f"{prefix}.200"
        lease = lease_time or "86400"
        return f"""<?xml version="1.0" encoding="UTF-8"?>
<request>
    <DhcpIPAddress>{xml_escape(gateway_ip)}</DhcpIPAddress>
    <DhcpLanNetmask>{xml_escape(netmask)}</DhcpLanNetmask>
    <DhcpStatus>1</DhcpStatus>
    <DhcpStartIPAddress>{xml_escape(start)}</DhcpStartIPAddress>
    <DhcpEndIPAddress>{xml_escape(end)}</DhcpEndIPAddress>
    <DhcpLeaseTime>{xml_escape(lease)}</DhcpLeaseTime>
    <DnsStatus>1</DnsStatus>
    <PrimaryDns>{xml_escape(gateway_ip)}</PrimaryDns>
    <SecondaryDns>{xml_escape(gateway_ip)}</SecondaryDns>
</request>"""
