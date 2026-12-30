# SPDX-License-Identifier: LGPL-3.0-or-later
"""Request-level network source filtering for the framework's Flask services.

The services (Orakle, PyBridge, Bureau) are local-first but may
legitimately bind to non-loopback interfaces (e.g. so a Tailscale peer —
the user's own phone — can reach them). Bindings are therefore kept broad,
and access is controlled at the request layer: every incoming request's
TCP peer address (``request.remote_addr``) must belong to one of the
allowed source networks, else the request is rejected with 403. The peer
address is the actual TCP endpoint, not a spoofable header, and it is not
affected by CORS.

Allowed networks come from the shared ``security.allowed_source_networks``
config key and accept preset names or raw CIDR strings:

- ``loopback``: 127.0.0.0/8, ::1/128 — the machine itself. Local reverse
  proxies (nginx, ``tailscale serve``, ...) also appear as loopback peers.
- ``tailscale``: 100.64.0.0/10 (CGNAT range) and fd7a:115c:a1e0::/48
  (Tailscale IPv6 ULA) — the user's tailnet.
- ``intranet``: RFC 1918 private networks (10/8, 172.16/12, 192.168/16).

Default: ``["loopback", "tailscale"]`` — reachable by the machine and by
networks the user has deliberately joined, closed to the wider LAN and to
direct internet peers.
"""

import logging
from ipaddress import ip_address, ip_network

from flask import jsonify, request

from ainara.framework.config import config

logger = logging.getLogger(__name__)

PRESET_NETWORKS = {
    "loopback": ["127.0.0.0/8", "::1/128"],
    "tailscale": ["100.64.0.0/10", "fd7a:115c:a1e0::/48"],
    "intranet": ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"],
}

DEFAULT_ALLOWED_SOURCE_NETWORKS = ["loopback", "tailscale"]


def resolve_allowed_networks(specs):
    """Resolve a list of preset names / CIDR strings to network objects.

    Invalid entries are logged and skipped rather than raising, so a
    config typo cannot keep the services from starting.
    """
    if specs is None:
        specs = DEFAULT_ALLOWED_SOURCE_NETWORKS
    networks = []
    for spec in specs:
        if spec in PRESET_NETWORKS:
            networks.extend(ip_network(c) for c in PRESET_NETWORKS[spec])
            continue
        try:
            networks.append(ip_network(spec, strict=False))
        except ValueError:
            logger.warning(
                "network guard: ignoring invalid source network %r",
                spec,
            )
    return networks


def register_network_guard(app):
    """Attach the source-network guard to a Flask app (all requests).

    Reads ``security.allowed_source_networks`` and returns the resolved
    network list, so callers can log the effective policy at startup.
    """
    specs = config.get(
        "security.allowed_source_networks",
        DEFAULT_ALLOWED_SOURCE_NETWORKS,
    )
    allowed = resolve_allowed_networks(specs)

    @app.before_request
    def _enforce_allowed_source_networks():
        remote = request.remote_addr
        if remote is None:
            # No TCP peer (in-process clients, unix sockets): treat as
            # loopback-equivalent local access.
            return None
        try:
            peer = ip_address(remote)
        except ValueError:
            return jsonify({"error": "forbidden source network"}), 403
        if any(peer in net for net in allowed):
            return None
        return jsonify({"error": "forbidden source network"}), 403

    return allowed
