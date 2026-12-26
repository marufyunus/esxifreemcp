"""Who is asking. Over HTTP each token has a name and an access level of its own."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass

from esxifreemcp.config import ACCESS


@dataclass(frozen=True)
class Caller:
    name: str = "local"
    access: str = "full"

    def allows(self, level: str) -> bool:
        return ACCESS.index(self.access) >= ACCESS.index(level)


# Over stdio there is one caller, who started this program and is limited only per host.
LOCAL = Caller()
caller: ContextVar[Caller] = ContextVar("caller", default=LOCAL)
