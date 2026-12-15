"""GTK4 + Libadwaita views for the ``watchgui`` desktop application."""

from __future__ import annotations

from .dashboard import DashboardView
from .studio import StudioView
from .tools import ToolsView

__all__ = [
    "DashboardView",
    "StudioView",
    "ToolsView",
]
