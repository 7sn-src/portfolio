"""Download an export through YOUR logged-in browser session (Playwright).

Strategy per page: (1) explicit `steps` from data/stocktrak_export.json if provided (Playwright selectors clicked in order; the LAST one must
trigger the download), else (2) heuristics: a control whose text mentions Export / Excel / CSV / Download, trying a menu entry if the first click
opens a menu. It never types credentials and never bypasses MFA/CAPTCHA (log in yourself with `python bot.py --stocktrak-login`).
`python -m stocktrak scan` shows what each page actually offers so the steps can be set precisely.
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from stocktrak.base import AdapterError, AuthRequired
from stocktrak.browser import looks_like_login

EXPORT_RX = re.compile(r"export|excel|csv|download", re.I)
SUBMENU_RX = re.compile(r"excel|xlsx|csv", re.I)


async def download_from_page(page, url: str, dest_dir: Path, prefix: str, steps: list[str] | None = None) -> Path:
    from playwright.async_api import TimeoutError as PWTimeout

    dest_dir.mkdir(parents=True, exist_ok=True)
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    except Exception as e:  # noqa: BLE001
        raise AdapterError(f"could not load {url.split('?')[0]} ({type(e).__name__})") from e
    if looks_like_login(page.url, await page.content()):
        raise AuthRequired("StockTrak session expired or not logged in. Run: python bot.py --stocktrak-login")

    async def attempt(locator):
        try:
            async with page.expect_download(timeout=8000) as info:
                await locator.first.click()
            return await info.value
        except PWTimeout:
            return None

    download = None
    if steps:
        for i, step in enumerate(steps):
            loc = page.locator(step)
            if await loc.count() == 0:
                raise AdapterError(f"export step {i + 1} ({step!r}) matched nothing on the page: run `python -m stocktrak scan` and update data/stocktrak_export.json")
            if i < len(steps) - 1:
                await loc.first.click()
                await page.wait_for_timeout(600)
            else:
                download = await attempt(loc)
    else:
        for loc in (page.get_by_role("button", name=EXPORT_RX), page.get_by_role("link", name=EXPORT_RX), page.get_by_text(EXPORT_RX)):
            if await loc.count() == 0:
                continue
            download = await attempt(loc)
            if download is None:  # the control may open a menu (Export -> Excel / CSV)
                for sub in (page.get_by_role("menuitem", name=SUBMENU_RX), page.get_by_role("link", name=SUBMENU_RX), page.get_by_text(SUBMENU_RX)):
                    if await sub.count():
                        download = await attempt(sub)
                        if download:
                            break
            if download:
                break
    if download is None:
        raise AdapterError("no export/download control produced a file (run `python -m stocktrak scan` to inspect the page, or export the file manually)")
    target = dest_dir / f"{prefix}_{datetime.now():%Y%m%d-%H%M%S}_{download.suggested_filename}"
    await download.save_as(target)
    return target


async def download_export(cfg, url: str, dest_dir: Path, prefix: str, steps: list[str] | None = None) -> Path:
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(str(cfg.stocktrak_profile_dir), headless=cfg.stocktrak_headless, accept_downloads=True)
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            return await download_from_page(page, url, dest_dir, prefix, steps)
        finally:
            await ctx.close()
