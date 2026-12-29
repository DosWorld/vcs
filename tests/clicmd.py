"""
Test helper: the client and the offline exporter under
test. VCS_BIN and VCS_EXP_BIN name other binaries than
those of bin/, relative to the project root.
"""
from fixlib import binary


def client() -> list:
    """argv prefix of the client."""
    return [binary("VCS_BIN", "vcs")]


def exporter() -> list:
    """argv prefix of the exporter."""
    return [binary("VCS_EXP_BIN", "vcs-export")]
