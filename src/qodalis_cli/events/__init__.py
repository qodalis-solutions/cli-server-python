"""The event catalog: the event types the core and the plugins publish."""

from .catalog import EVENTS_CATALOG_SERVICE, CliCatalogEntry, CliEventCatalog

__all__ = ["EVENTS_CATALOG_SERVICE", "CliCatalogEntry", "CliEventCatalog"]
