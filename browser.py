# =============================================================================
#  Project:   City of Ottawa Drop-in Activity Scraper
#  File:      browser.py
#  Author:    Emrah Kinay
#  Created:   2025-09-12
#  License:   MIT
#
#  Description:
#      Playwright browser sessions for the Ottawa schedule scraper.
# =============================================================================

import asyncio
import random
import platform
from urllib.parse import urlsplit
from typing import Optional, List
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
from playwright.async_api import async_playwright, Browser, BrowserContext, Page, PlaywrightContextManager


class AccessDeniedError(RuntimeError):
    """The server refused the browser's request."""


@dataclass
class BrowserConfig:
    headless: bool = False
    timeout: int = 30000  # 30 seconds in milliseconds
    max_retries: int = 3
    retry_delay: float = 1.0
    session_lifetime: int = 3600  # 1 hour
    rate_limit_delay: tuple = (1, 2)  # Random delay between requests
    
    # Browser configuration
    browser_type: str = "chromium"  # chromium, firefox, webkit
    user_data_dir: Optional[str] = None
    proxy: Optional[str] = None
    locale: str = "en-CA"
    timezone: str = "America/New_York"
    
    extra_args: List[str] = field(default_factory=list)


class BrowserManager:
    def __init__(self, config: Optional[BrowserConfig] = None):
        self.config = config or BrowserConfig()
        self.playwright: Optional[PlaywrightContextManager] = None
        self.browser: Optional[Browser] = None
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None
        self.session_created_at: Optional[datetime] = None
        self.request_count: int = 0
        self.last_request_time: Optional[datetime] = None
        self.logger = logging.getLogger(__name__)
    
    async def __aenter__(self):
        await self.initialize()
        return self
    
    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.cleanup()
    
    async def initialize(self):
        if self.playwright is None:
            await self._create_new_session()
    
    async def cleanup(self):
        try:
            if self.page:
                await self.page.close()
            if self.context:
                await self.context.close()
            if self.browser:
                await self.browser.close()
            if self.playwright:
                await self.playwright.stop()
        except Exception as e:
            self.logger.warning(f"Error during cleanup: {e}")
        finally:
            self.playwright = None
            self.browser = None
            self.context = None
            self.page = None
    
    async def _create_new_session(self):
        self.playwright = await async_playwright().start()
        
        # Get browser engine
        browser_engine = getattr(self.playwright, self.config.browser_type)

        # Launch browser with configuration
        launch_options = {
            "headless": self.config.headless,
            "args": self.config.extra_args,
        }
        
        # Add proxy if configured
        if self.config.proxy:
            launch_options["proxy"] = {"server": self.config.proxy}
        
        context_options = {
            "locale": self.config.locale,
            "timezone_id": self.config.timezone,
        }

        if self.config.user_data_dir:
            self.context = await browser_engine.launch_persistent_context(
                self.config.user_data_dir, **launch_options, **context_options
            )
        else:
            self.browser = await browser_engine.launch(**launch_options)
            self.context = await self.browser.new_context(**context_options)
        
        # Create page
        self.page = await self.context.new_page()
        self.page.on("response", self._log_document_response)
        
        # Set default timeout
        self.page.set_default_timeout(self.config.timeout)
        
        self.session_created_at = datetime.now()
        self.request_count = 0
        
        browser = self.context.browser
        self.logger.info(
            "Started %s %s on %s (%s), headless=%s, locale=%s",
            self.config.browser_type, browser.version if browser else "unknown",
            platform.system(), platform.machine(), self.config.headless, self.config.locale,
        )

    def _log_document_response(self, response):
        if response.request.resource_type != "document" or response.frame != self.page.main_frame:
            return
        url = urlsplit(response.url)
        self.logger.info(
            "Document response: %s %s %s%s",
            response.request.method, response.status, url.hostname, url.path,
        )

    async def _ensure_session(self):
        if self.page is None:
            await self._create_new_session()
    
    async def _apply_rate_limit(self):
        if self.last_request_time:
            delay = random.uniform(*self.config.rate_limit_delay)
            await asyncio.sleep(delay)
    
    async def goto(self, url: str, wait_until: str = "domcontentloaded", **kwargs):
        await self._ensure_session()
        
        # Apply rate limiting
        await self._apply_rate_limit()
        
        for attempt in range(self.config.max_retries):
            try:
                self.logger.debug(f"Navigating to: {url} (attempt {attempt + 1})")
                
                response = await self.page.goto(url, wait_until=wait_until, **kwargs)
                self.request_count += 1
                self.last_request_time = datetime.now()
            except Exception as e:
                self.logger.error(f"Navigation failed on attempt {attempt + 1}: {e}")
                if attempt < self.config.max_retries - 1:
                    await asyncio.sleep(self.config.retry_delay * (attempt + 1))
                    continue
                raise

            status = response.status if response else None
            if status is not None and status < 400:
                return response
            if status in (403, 406):
                details = [f"HTTP {status}", f"UTC {datetime.now(timezone.utc).isoformat()}"]
                for name in ("x-request-id", "x-iinfo", "cf-ray"):
                    value = response.headers.get(name)
                    if value:
                        details.append(f"{name}={value}")
                raise AccessDeniedError(f"Server refused request to {response.url} ({', '.join(details)})")
            if status == 429:
                await self._handle_rate_limit(attempt)
                continue
            if attempt < self.config.max_retries - 1:
                delay = self.config.retry_delay * (2 ** attempt)
                self.logger.warning(f"Request failed with status {status}, retrying in {delay}s")
                await asyncio.sleep(delay)
                continue
            return response

        raise Exception(f"All {self.config.max_retries} attempts failed for {url}")
    
    async def get_content(self, url: str, **kwargs) -> str:
        await self.goto(url, **kwargs)
        # If Imperva challenge page loaded, wait for it to resolve and reload
        # Imperva serves actual content inside an iframe — try child frame first
        try:
            iframe_el = await self.page.wait_for_selector('iframe', timeout=8000)
            frame = await iframe_el.content_frame()
            if frame:
                await frame.wait_for_load_state('domcontentloaded', timeout=10000)
                content = await frame.content()
                self.logger.debug(f"Got content from iframe: {len(content)} bytes")
                if len(content) > 1000:
                    return content
        except Exception as e:
            self.logger.debug(f"Iframe approach failed: {e}")

        return await self.page.content()
    
    async def get_text(self, selector: str = None) -> str:
        await self._ensure_session()
        if selector:
            try:
                element = await self.page.wait_for_selector(selector, timeout=10000)
                return await element.text_content() if element else ""
            except:
                return ""
        return await self.page.text_content("body")
    
    async def _handle_rate_limit(self, attempt: int):
        delay = self.config.retry_delay * (2 ** attempt)
        self.logger.warning(f"Rate limited, waiting {delay}s before retry")
        await asyncio.sleep(delay)
