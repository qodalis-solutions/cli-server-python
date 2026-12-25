"""The event catalog: the event types the core and the plugins publish."""

from .catalog import EVENTS_CATALOG_SERVICE, CliCatalogEntry, CliEventCatalog, CliEventCatalogReader
from .core_declarations import CORE_EVENT_DECLARATIONS
from .subscribers import CliEventSubscribersRegistry

__all__ = ["CORE_EVENT_DECLARATIONS", "EVENTS_CATALOG_SERVICE", "CliCatalogEntry", "CliEventCatalog", "CliEventCatalogReader", "CliEventSubscribersRegistry"]
