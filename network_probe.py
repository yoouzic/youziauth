# Copyright (C) 2026 yoouzic
# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations

import dataclasses
import urllib.error
import urllib.request
from typing import Callable, Optional


# Plain HTTP on port 80, exactly what Windows NCSI probes (see
# HKLM\SYSTEM\CurrentControlSet\Services\NlaSvc\Parameters\Internet). Both
# entries are checked against their exact body, so a captive portal that
# intercepts the request with its own page fails the comparison instead of
# being mistaken for a working uplink.
#
# Deliberately NOT https://www.msftconnecttest.com/connecttest.txt: that
# hostname is served by an Akamai edge whose TLS certificate is the shared
# "a248.e.akamai.net" default and does not cover www.msftconnecttest.com, so
# TLS verification always fails -- including from a healthy network. Using it
# made internet_ok permanently False, which is what let the agent report a
# campus session as healthy while the machine had no Internet at all.
CONNECTIVITY_PROBES: tuple[tuple[str, str], ...] = (
    ("http://www.msftconnecttest.com/connecttest.txt", "Microsoft Connect Test"),
    ("http://www.msftncsi.com/ncsi.txt", "Microsoft NCSI"),
)
CONNECTIVITY_URL, CONNECTIVITY_BODY = CONNECTIVITY_PROBES[0]

# The second question: does the path ordinary browsing takes actually work?
# These hosts are deliberately NOT in the NCSI set, so a proxy that sends the
# NCSI hosts DIRECT (see proxy_rules) still routes these through its node -- which
# is what the user's browser does. Only a 204 is accepted; a captive portal
# cannot fake it without also being able to reach the host.
PROXY_PATH_PROBES: tuple[str, ...] = ("http://www.gstatic.com/generate_204",)

# The uplink asked again through mainland endpoints that a rule set sends
# DIRECT. This is not redundant on this machine: Clash runs in TUN mode, so its
# packets are captured at layer 3 and even an opener with no proxy handler
# travels through the proxy rules. The Microsoft NCSI hosts have no DIRECT rule
# in the installed profile and land in the final MATCH group, so a dead proxy
# node answered for the uplink -- on 2026-10-22 18:26 that produced 13 minutes
# of "外网不通（请检查 Clash/代理）" while China-direct traffic and the campus
# session were both completely healthy. These endpoints answer the same
# question about the uplink without asking the proxy first.
DIRECT_204_PROBES: tuple[str, ...] = (
    "http://connect.rom.miui.com/generate_204",
    "http://wifi.vivo.com.cn/generate_204",
)
# 反面同样存在（2026-10-26）：captive portal 常把这类中文厂商的连通性端点放行，好让手机
# 别一直提示登录，于是机器其实未认证时它们仍会返回 204 —— 「外网可通」并不等于会话有效。
# 它们只能证明有一小撮流量出得去；agent 在抓取路径（PROXY_PATH_PROBES）不通时会再问
# 门户，以门户自己的会话视图为准（campus_auth_agent._run_online_cycle）。


@dataclasses.dataclass(frozen=True)
class NetworkObservation:
    """``internet_ok`` is the uplink; ``proxy_path_ok`` is the browsing path.

    They disagree in exactly the case that caused all the confusion: the campus
    session is healthy and the uplink works, but the proxy node does not, so
    nothing loads and Windows shows a captive-portal prompt anyway.
    """

    internet_ok: bool
    portal_reachable: bool
    proxy_path_ok: bool = True


# Measure the uplink, not whatever proxy the machine happens to be configured
# with. Clash/v2ray leave ProxyEnable=1 plus a loopback proxy in the registry,
# which urllib honours on Windows, so a dead proxy listener would be reported as
# "no Internet" while the campus network is perfectly healthy -- and a working
# one would mask a broken uplink. Whether a VPN can reach the outside world is a
# separate question from whether this machine has an Internet uplink, and it is
# asked separately below.
#
# Note the limit of that idea when a VPN runs in TUN mode: there the packets are
# intercepted by the tunnel at layer 3, so "no proxy handler" no longer means the
# request skips the proxy rules. DIRECT_204_PROBES exists to ask the uplink
# through destinations those rules keep DIRECT; it cannot promise more than that.
DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def probe_once(
    url: str,
    timeout: int,
    expected_body: Optional[str] = None,
    opener=None,
) -> bool:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "youziauth-connectivity-check/1.0"},
        method="GET",
    )
    try:
        with (opener or DIRECT_OPENER).open(request, timeout=timeout) as response:
            if expected_body is None:
                return response.status == 204
            text = response.read(256).decode("utf-8", errors="replace").strip()
            return response.status == 200 and text == expected_body
    except (OSError, urllib.error.URLError):
        return False


def probe_internet_once(url: str, expected_body: Optional[str], timeout: int) -> bool:
    return probe_once(url, timeout, expected_body=expected_body)


def _working_endpoint(timeout: int, preferred: Optional[str] = None) -> Optional[str]:
    probes: list[tuple[str, Optional[str]]] = list(CONNECTIVITY_PROBES)
    probes.extend((url, None) for url in DIRECT_204_PROBES)
    if preferred:
        # Stable sort keeps every other endpoint in its original fallback order.
        probes.sort(key=lambda probe: probe[0] != preferred)
    for url, expected_body in probes:
        if probe_internet_once(url, expected_body, timeout):
            return url
    return None


def check_external_internet(timeout: int) -> bool:
    """Whether this machine has a working uplink, asked more than one way.

    A single family of endpoints is not enough here: the NCSI hosts are routed
    by the proxy rules on a TUN setup, so their failure can describe a dead
    proxy node rather than a dead uplink. One answer from either family is
    enough -- the question is reachability, not which host was reachable.
    """
    return _working_endpoint(timeout) is not None


def check_proxy_path(timeout: int) -> bool:
    """Whether the proxy path works, asked with the proxy the system configures.

    This deliberately does NOT use DIRECT_OPENER: the point is to reproduce what
    the browser does, so it goes through the system proxy when there is one.
    """
    return any(probe_once(url, timeout) for url in PROXY_PATH_PROBES)


def check_portal_reachable(url: str, timeout: int) -> bool:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "youziauth-portal-probe/1.0"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read(1)
            return True
    except urllib.error.HTTPError:
        return True
    except (OSError, urllib.error.URLError):
        return False


class NetworkProbe:
    def __init__(
        self,
        internet_check: Callable[[int], bool] = check_external_internet,
        portal_check: Callable[[str, int], bool] = check_portal_reachable,
        proxy_path_check: Callable[[int], bool] = check_proxy_path,
    ):
        self._preferred_url: Optional[str] = None
        self.internet_check = (
            self._check_uplink if internet_check is check_external_internet else internet_check
        )
        self.portal_check = portal_check
        self.proxy_path_check = proxy_path_check

    def _check_uplink(self, timeout: int) -> bool:
        # Retain only the order hint. Even the last success must pass a fresh probe.
        endpoint = _working_endpoint(timeout, self._preferred_url)
        self._preferred_url = endpoint
        return endpoint is not None

    def observe(self, config) -> NetworkObservation:
        timeout = max(1, min(int(config.request_timeout_seconds), 8))
        if self.internet_check(timeout):
            # Only worth asking when there is an uplink for the proxy to use.
            return NetworkObservation(True, False, self.proxy_path_check(timeout))
        return NetworkObservation(
            False,
            self.portal_check(config.portal_url, timeout),
            # Without an uplink nothing can carry browsing either.
            False,
        )
