from __future__ import annotations


class EsxiError(Exception):
    """A problem worth telling the model about, in words it can act on."""


class HostTimeout(EsxiError):
    """The command was sent, but the host did not finish in time."""
