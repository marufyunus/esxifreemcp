"""Everything that can be done on one ESXi host."""

from __future__ import annotations

from esxifreemcp.host.deploy import Deploy
from esxifreemcp.host.network import Network
from esxifreemcp.host.system import LOGS, System

__all__ = ["LOGS", "Host"]


class Host(Deploy, System, Network):
    """One ESXi host. The parent classes each cover one area."""
