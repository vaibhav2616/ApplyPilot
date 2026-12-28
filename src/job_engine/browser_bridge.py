"""Module A: Async Playwright Chrome CDP Connector & Blocker Detection."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from job_engine.config import AppConfig, HumanInterventionRules, SourceConfig

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class BlockerDetection:
    blocked: bool
    blocker_type: str | None = None
    reason: str = ""


@dataclass(slots=True)
class MatchedTab:
    source: SourceConfig
    page: Any
    url: str
    title: str


def detect_human_blocker_from_signals(
    url: str,
    title: str,
    body_text: str,
    matched_selectors: list[str],
    rules: HumanInterventionRules,
) -> BlockerDetection:
    """Detect login walls, OTP prompts, or CAPTCHA/Cloudflare challenges.

    Strictly passive detection: never attempts to bypass or solve any anti-bot gate.
    """
    lower_url = (url or "").lower()
    lower_text = f"{title or ''}\n{body_text or ''}".lower()

    if matched_selectors:
        return BlockerDetection(
            blocked=True,
            blocker_type="CAPTCHA",
            reason=f"Detected anti-bot/CAPTCHA selector(s): {', '.join(matched_selectors)}",
        )

    for pat in rules.captcha_text_patterns:
        if pat.lower() in lower_text:
            return BlockerDetection(
                blocked=True,
                blocker_type="CAPTCHA",
                reason=f"Detected CAPTCHA/anti-bot prompt matching {pat!r}",
            )

    for pat in rules.otp_text_patterns:
        if pat.lower() in lower_text:
            return BlockerDetection(
                blocked=True,
                blocker_type="OTP_REQUIRED",
                reason=f"Detected OTP/2FA prompt matching {pat!r}",
            )

    for pat in rules.login_url_patterns:
        if pat.lower() in lower_url:
            return BlockerDetection(
                blocked=True,
                blocker_type="LOGIN_REQUIRED",
                reason=f"Redirected to login URL matching {pat!r}",
            )

    for pat in rules.login_text_patterns:
        if pat.lower() in lower_text:
            return BlockerDetection(
                blocked=True,
                blocker_type="LOGIN_REQUIRED",
                reason=f"Detected logged-out prompt matching {pat!r}",
            )

    return BlockerDetection(blocked=False)


async def check_cdp_endpoint(cdp_url: str, timeout_s: float = 3.0) -> dict[str, Any]:
    """Check whether Chrome remote debugging endpoint is reachable."""
    base = cdp_url.rstrip("/")
    if base.startswith("ws://"):
        base = "http://" + base[len("ws://") :].split("/")[0]
    elif base.startswith("wss://"):
        base = "https://" + base[len("wss://") :].split("/")[0]

    version_url = f"{base}/json/version"
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.get(version_url)
            resp.raise_for_status()
            payload = resp.json()
            return {
                "reachable": True,
                "url": version_url,
                "browser": payload.get("Browser", "Chrome"),
                "protocol_version": payload.get("Protocol-Version", ""),
            }
    except Exception as exc:
        return {
            "reachable": False,
            "url": version_url,
            "error": str(exc),
        }


class ChromeBridge:
    """Manages async Playwright attachment to the user's running Chrome session via CDP."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._playwright: Any = None
        self._browser: Any = None

    async def __aenter__(self) -> "ChromeBridge":
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def connect(self) -> None:
        from playwright.async_api import async_playwright

        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.connect_over_cdp(
            self.config.env.chrome_cdp_url
        )
        logger.info("Connected to Chrome CDP at %s", self.config.env.chrome_cdp_url)

    async def close(self) -> None:
        # Disconnect cleanly without closing the user's running Chrome browser
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None

    def _ensure_connected(self) -> Any:
        if self._browser is None:
            raise RuntimeError("ChromeBridge is not connected. Call connect() first.")
        return self._browser

    def all_pages(self) -> list[Any]:
        browser = self._ensure_connected()
        pages: list[Any] = []
        for ctx in browser.contexts:
            pages.extend(ctx.pages)
        return pages

    def match_source_for_url(self, url: str) -> SourceConfig | None:
        lower = (url or "").lower()
        for src in self.config.sources.sources:
            if not src.enabled:
                continue
            for pat in src.url_patterns:
                if pat.lower() in lower:
                    return src
        return None

    async def get_matching_open_tabs(self) -> list[MatchedTab]:
        matched: list[MatchedTab] = []
        for page in self.all_pages():
            url = page.url or ""
            src = self.match_source_for_url(url)
            if src is None:
                continue
            try:
                title = await page.title()
            except Exception:
                title = ""
            matched.append(MatchedTab(source=src, page=page, url=url, title=title))
        return matched

    async def open_url(self, url: str) -> Any:
        browser = self._ensure_connected()
        if browser.contexts:
            ctx = browser.contexts[0]
        else:
            ctx = await browser.new_context()
        page = await ctx.new_page()
        timeout_ms = self.config.sources.discovery.page_load_timeout_ms
        await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        return page

    async def detect_human_blocker(self, page: Any) -> BlockerDetection:
        rules = self.config.rules.human_intervention
        url = page.url or ""
        try:
            title = await page.title()
        except Exception:
            title = ""
        try:
            body_text = await page.evaluate(
                "() => document.body ? document.body.innerText.slice(0, 6000) : ''"
            )
        except Exception:
            body_text = ""

        matched_selectors: list[str] = []
        for sel in rules.captcha_selector_patterns:
            try:
                if await page.locator(sel).count() > 0:
                    matched_selectors.append(sel)
            except Exception:
                continue

        return detect_human_blocker_from_signals(
            url=url,
            title=title,
            body_text=body_text,
            matched_selectors=matched_selectors,
            rules=rules,
        )

    async def capture_screenshot(self, page: Any, stem: str) -> str:
        screenshots_dir: Path = self.config.screenshots_dir
        screenshots_dir.mkdir(parents=True, exist_ok=True)
        safe_stem = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in stem)[:80]
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        target = screenshots_dir / f"{safe_stem}_{ts}.png"
        await page.screenshot(path=str(target), full_page=False)
        return str(target)
