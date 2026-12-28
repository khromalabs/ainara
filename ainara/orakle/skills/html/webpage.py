# Ainara AI Companion Framework Project
# Copyright (C) 2025 Rubén Gómez - khromalabs.org
#
# This file is dual-licensed under:
# 1. GNU Lesser General Public License v3.0 (LGPL-3.0)
#    (See the included LICENSE_LGPL3.txt file or look into
#    <https://www.gnu.org/licenses/lgpl-3.0.html> for details)
# 2. Commercial license
#    (Contact: rgomez@khromalabs.org for licensing options)
#
# You may use, distribute and modify this code under the terms of either license.
# This notice must be preserved in all copies or substantial portions of the code.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU
# Lesser General Public License for more details.


import asyncio
import logging
from typing import Annotated, Any, Dict, Literal

import trafilatura
import validators
from ainara.framework.config import config
from ainara.framework.skill import Skill
from playwright.async_api import async_playwright

logger = logging.getLogger(__name__)


class HtmlWebpage(Skill):
    """Download the content of a web page from its URL."""

    matcher_info = (
        " Downloads, fetchs, gets or retrieves the content of a web page or"
        " website. DO NOT use this skill if the user only asks for the URL"
        " itself (e.g., 'What is the Google's website?'). Use it only, and"
        " particularly if the intention is to retrieve or access the content"
        " of an specific website.\n\n Keywords: download webpage, get website"
        " text, fetch URL content, extract text from page, summarize website,"
        " analyze page content, read page content."
    )

    def __init__(self):
        super().__init__()
        # One headless Chromium reused across fetches: launching a fresh
        # browser per request would make the default rendering path pay
        # the startup cost every time.
        self._playwright = None
        self._browser = None

    async def _get_browser(self):
        """Lazily launch and reuse one headless Chromium, or None when
        the browser binaries are missing (launch fails).

        Lifecycle: the driver and browser processes persist for the
        lifetime of this skill instance (one per Orakle process); only a
        page is opened per fetch and closed after it, giving each request
        a clean tab. A crashed/removed browser is detected via
        ``is_connected()`` and relaunched on the next call. If a very
        long session ever shows memory bloat from accumulated browser
        state, the cheap remedy is a max-age or max-fetches recycle here.
        """
        if self._browser is not None and self._browser.is_connected():
            return self._browser
        if self._playwright is None:
            self._playwright = await async_playwright().start()
        try:
            self._browser = await self._playwright.chromium.launch(
                headless=True
            )
        except Exception as e:
            await self._playwright.stop()
            self._playwright = None
            if "Executable doesn't exist" in str(e):
                return None
            raise
        return self._browser

    async def run(
        self,
        url: Annotated[str, "URL of the webpage to download and process"],
        format: Annotated[
            Literal["text", "html"],
            "The format of the returned output: html or text",
        ] = "html",
    ) -> Dict[str, Any]:
        """Downloads the text of a website or webpage represented by a URL"""
        # Try adding https:// prefix if no protocol specified
        original_url = url
        if not url.startswith(("http://", "https://")):
            # First try https://
            https_url = f"https://{url}"
            if validators.url(https_url):
                url = https_url
            else:
                # If https validation fails, try http://
                http_url = f"http://{url}"
                if validators.url(http_url):
                    url = http_url
                else:
                    return {"error": f"Invalid URL: {original_url}"}

        # Validate URL
        if not validators.url(url):
            return {"error": f"The provided address is not a valid URL: {url}"}

        # Rendering is the default path: static fetches increasingly fail
        # on JavaScript-heavy or bot-hostile sites. Static extraction is a
        # config-level downgrade (html.webpage.render_js: false), not a
        # per-request decision.
        render_js = bool(config.get("html.webpage.render_js", True))

        # Download and extract content
        try:
            if render_js:
                browser = await self._get_browser()
                if browser is None:
                    return {
                        "error": (
                            "The bundled Chromium browser is not"
                            " installed; JavaScript rendering is"
                            " unavailable. Run 'playwright install"
                            " chromium' to enable it."
                        )
                    }
                page = await browser.new_page()
                try:
                    await page.goto(
                        url, wait_until="networkidle", timeout=20000
                    )
                    if format == "html":
                        output = await page.content()
                    else:
                        output = await page.inner_text("body")
                finally:
                    await page.close()
                if format == "text" and (not output or not output.strip()):
                    return {
                        "error": (
                            "Failed to extract readable text from the"
                            f" rendered page {url}"
                        )
                    }
            else:
                # Static downgrade (html.webpage.render_js: false);
                # both calls block, so keep them out of the event loop
                downloaded = await asyncio.to_thread(trafilatura.fetch_url, url)
                if not downloaded:
                    return {"error": f"Failed to download content from {url}"}

                if format == "html":
                    output = downloaded
                else:
                    output = await asyncio.to_thread(
                        trafilatura.extract,
                        downloaded,
                        include_comments=False,
                        include_tables=True,
                    )
                    if not output:
                        return {
                            "error": (
                                "Failed to extract text from the downloaded"
                                " content"
                            )
                        }

            return {"url": url, "output": output}

        except Exception as e:
            return {"error": f"Error processing {url}: {str(e)}"}
