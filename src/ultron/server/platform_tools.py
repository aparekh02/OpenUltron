"""Pick the computer-control tool modules for this operating system.

pc_control / desktop_control drive Windows; mac_control / mac_desktop_control
offer the same tool names on macOS, so the brain's prompt is unchanged.
"""

from __future__ import annotations

import sys
from types import ModuleType


def pc_module() -> ModuleType:
    """Apps, websites, system status, cleanup and startup items."""
    if sys.platform == "darwin":
        from ultron.server import mac_control

        return mac_control
    from ultron.server import pc_control

    return pc_control


def desktop_module() -> ModuleType:
    """Real clicks, typing and key presses in other apps."""
    if sys.platform == "darwin":
        from ultron.server import mac_desktop_control

        return mac_desktop_control
    from ultron.server import desktop_control

    return desktop_control


__all__ = ["desktop_module", "pc_module"]
