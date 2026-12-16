"""Plugins: optional add-ons that react to what the station hears and can send messages.

A plugin is a subclass of :class:`Plugin`.  The ones in this package ship with the app; others
are loaded from the ``plugins/`` folder.  See ``docs/plugins.md``.
"""

from app.plugins.base import Plugin, PluginContext, PluginError

__all__ = ["Plugin", "PluginContext", "PluginError"]
