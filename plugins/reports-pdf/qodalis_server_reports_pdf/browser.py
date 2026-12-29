"""One headless Chromium per process (launched lazily, reused, closed on shutdown) and a semaphore that limits the pages open
at once.  The browser comes from the ``chromiumPath`` setting, else from Playwright's managed Chromium."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Optional, TypeVar

from qodalis_server_reports import ReportError

T = TypeVar("T")

PAGE_SIZES = ("A4", "Letter", "A3", "Legal")

INSTALL_HELP = (
    'install Chromium with "playwright install chromium" (in Docker: "playwright install --with-deps chromium", '
    "or install the distribution's chromium package and set the chromiumPath setting)"
)


@dataclass
class PdfSettings:
    chromium_path: str = ""
    page_size: str = "A4"
    landscape: bool = False
    max_concurrent: int = 2


DEFAULT_SETTINGS = PdfSettings()


def unavailable(reason: str) -> ReportError:
    return ReportError.of("format_unavailable", f"PDF and PNG export need a Chromium browser, which could not be started ({reason}): {INSTALL_HELP}")


class BrowserPool:
    """The shared browser of the plugin; ``settings`` is read on every export (a changed ``chromium_path`` starts a new browser)."""

    def __init__(self, settings: Callable[[], PdfSettings] = lambda: DEFAULT_SETTINGS) -> None:
        self._settings = settings
        self._playwright: Any = None
        self._browser: Any = None
        self._launched_with: Optional[str] = None
        self._launch_lock: Optional[asyncio.Lock] = None
        self._active = 0
        self._waiting: "list[asyncio.Future[None]]" = []
        self._closed = False

    async def _launch(self, path: str) -> Any:
        if path and not os.path.exists(path):
            raise unavailable(f'chromiumPath "{path}" does not exist')
        try:
            from playwright.async_api import async_playwright
        except ImportError as e:  # pragma: no cover - playwright is a dependency
            raise unavailable(str(e)) from e
        try:
            if self._playwright is None:
                self._playwright = await async_playwright().start()
            kwargs: Dict[str, Any] = {"headless": True, "args": ["--disable-dev-shm-usage"]}
            if path:
                kwargs["executable_path"] = path
            return await self._playwright.chromium.launch(**kwargs)
        except Exception as e:
            raise unavailable(str(e).strip().split("\n")[0]) from e

    async def _get_browser(self) -> Any:
        if self._closed:
            raise ReportError.of("format_unavailable", "the reports PDF plugin is shut down")
        if self._launch_lock is None:
            self._launch_lock = asyncio.Lock()
        path = (self._settings().chromium_path or "").strip()
        async with self._launch_lock:
            if self._browser is not None and (self._launched_with != path or not self._browser.is_connected()):
                # The setting changed or the browser died: the next one is a new launch
                old, self._browser = self._browser, None
                try:
                    await old.close()
                except Exception:
                    pass
            if self._browser is None:
                self._browser = await self._launch(path)
                self._launched_with = path
            return self._browser

    async def _acquire(self) -> None:
        while self._active >= max(1, self._settings().max_concurrent):
            fut: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()
            self._waiting.append(fut)
            try:
                await fut
            except BaseException:
                if fut in self._waiting:
                    self._waiting.remove(fut)
                raise
        self._active += 1

    def _release(self) -> None:
        self._active -= 1
        while self._waiting:
            fut = self._waiting.pop(0)
            if not fut.done():
                fut.set_result(None)
                break

    async def with_page(self, work: Callable[[Any], Awaitable[T]], viewport: Optional[Dict[str, int]] = None, device_scale_factor: float = 1) -> T:
        """Runs ``work(page)`` on a new page of a context with JavaScript off and every network request blocked (the report HTML
        is self-contained), then closes it.  At most ``max_concurrent`` pages are open at once."""
        await self._acquire()
        context = None
        try:
            browser = await self._get_browser()
            kwargs: Dict[str, Any] = {"java_script_enabled": False, "device_scale_factor": device_scale_factor}
            if viewport:
                kwargs["viewport"] = viewport
            context = await browser.new_context(**kwargs)

            async def block(route: Any) -> None:
                await route.abort("blockedbyclient")

            await context.route("**/*", block)
            page = await context.new_page()
            try:
                return await work(page)
            finally:
                try:
                    await page.close()
                except Exception:
                    pass
        except ReportError:
            raise
        except Exception as e:
            if self._browser is not None and not self._browser.is_connected():
                raise unavailable(f"the browser stopped: {str(e).strip().splitlines()[0] if str(e).strip() else e}") from e
            raise
        finally:
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            self._release()

    async def close(self) -> None:
        """Closes the browser (on shutdown); a later export fails with ``format_unavailable``."""
        self._closed = True
        browser, self._browser = self._browser, None
        playwright, self._playwright = self._playwright, None
        if browser is not None:
            try:
                await browser.close()
            except Exception:
                pass
        if playwright is not None:
            try:
                await playwright.stop()
            except Exception:
                pass
