import re
import asyncio
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright
import requests

HOME_URL = "https://watchwrestling.ae/"
UA = (
    "Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
)


async def diag():
    r = requests.get(HOME_URL, headers={"User-Agent": UA, "Referer": HOME_URL}, timeout=10)
    soup = BeautifulSoup(r.text, "html.parser")
    posts = []
    seen = set()
    for item in soup.select(".loop-content .item"):
        a = item.select_one("h2.entry-title a") or item.select_one("a.clip-link")
        if a and a.has_attr("href"):
            u = urljoin(HOME_URL, a["href"].strip())
            if u not in seen:
                seen.add(u)
                posts.append((a.get("title") or a.get_text(" ", strip=True)).strip()[:45])
                posts[-1] = ((a.get("title") or a.get_text(" ", strip=True)).strip(), u)

    print(f"Total posts: {len(posts)}")
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = await browser.new_context(user_agent=UA, ignore_https_errors=True)
        page = await ctx.new_page()

        for title, url in posts[:15]:
            raw_html = requests.get(url, headers={"User-Agent": UA, "Referer": HOME_URL}, timeout=8).text.lower()
            raw_ls1 = "livestream 1" in raw_html or "watch.php" in raw_html or "sawlive" in raw_html

            await page.goto(url, referer=HOME_URL, wait_until="domcontentloaded", timeout=10000)
            await page.wait_for_timeout(1200)
            rendered_text = (await page.inner_text("body")).lower()
            rendered_html = (await page.content()).lower()
            ren_ls1 = "livestream 1" in rendered_text or "watch.php" in rendered_html or "sawlive" in rendered_html

            if raw_ls1 or ren_ls1:
                print(f"[MATCH] raw={raw_ls1} | rendered={ren_ls1} | {title[:50]} | {url}")

        await browser.close()


if __name__ == "__main__":
    asyncio.run(diag())
