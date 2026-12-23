"""Run an actual browser offline; an external subresource must be blocked by routing."""

import asyncio

from playwright.async_api import async_playwright

from tgtagger.content import caption_route


async def main():
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True, chromium_sandbox=True)
        try:
            context = await browser.new_context(service_workers="block")
            await context.route("**/*", caption_route)
            page = await context.new_page()
            await page.set_content("<title>TGtagger Python browser smoke</title>")
            assert await page.title() == "TGtagger Python browser smoke"
            # This reserved .invalid hostname must be aborted before any request.
            blocked = await page.evaluate("fetch('https://outside.invalid').then(()=>false,()=>true)")
            assert blocked is True
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
