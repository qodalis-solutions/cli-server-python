from __future__ import annotations

import logging


def remove_handler_copy_on_write(handler: logging.Handler, logger: logging.Logger | None = None) -> None:
    """Take *handler* off *logger* (default: the root logger) without mutating its handler list.

    ``Logger.callHandlers`` iterates ``logger.handlers`` directly. A handler that removes itself from inside ``emit`` through
    ``Logger.removeHandler`` mutates that list in place on Python before the fix of gh-79366 (3.10 to 3.12), so the handler that
    comes next never sees the record. This swaps in a new list under the logging lock, as newer Pythons do."""
    target = logger if logger is not None else logging.getLogger()
    with logging._lock:  # type: ignore[attr-defined]  # an RLock in every supported Python (3.10 to 3.14)
        if handler in target.handlers:
            handlers = list(target.handlers)
            handlers.remove(handler)
            target.handlers = handlers
