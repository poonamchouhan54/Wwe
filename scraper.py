import re
import asyncio
from urllib.parse import urljoin, urlparse
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright
import requests

HOME_URL = "https://watchwrestling.ae/"
OUT_FILE = "wrestling_live.m3u"
UA = (
    "Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
)


def is_live_page(html: str) -> bool:
    text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True).lower()
    hlow = html.lower()

    has_live = (
        "live now" in text
        or "watch live streaming" in text
        or "livestream 1" in text
        or "watch.php" in hlow
        or "sawlive" in hlow
    )
    replay_only = (
        "full show" in text
        and any(x in text for x in ("tophd", "dailymotion", "ok video"))
        and not has_live
    )
    return bool(has_live and not replay_only)


def extract_stream_links(html: str, base_url: str) -> list[str]:
    links = []
    soup = BeautifulSoup(html, "html.parser")

    for tag in soup.find_all(["a", "iframe", "source"]):
        for attr in ("href", "src", "data-src"):
            val = tag.get(attr)
            if val:
                u = urljoin(base_url, val.strip())
                low = u.lower()
                if any(k in low for k in ("watch.php", "/embed/", "sawlive", "afiyukent", ".m3u8")):
                    links.append(u)

    raw = re.findall(
        r"""https?://[^\s"'<>\\()]+(?:watch\.php[^\s"'<>\\()]*|/embed/[^\s"'<>\\()]*|\.m3u8[^\s"'<>\\()]*)""",
        html.replace("\\/", "/"),
        flags=re.I,
    )
    links.extend(x.strip().rstrip("&quot;") for x in raw)

    out, seen = [], set()
    for u in links:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def is_m3u8_working(item: dict) -> bool:
    headers = {
        "User-Agent": item.get("user_agent") or UA,
        "Referer": item.get("referer") or HOME_URL,
    }
    if item.get("origin"):
        headers["Origin"] = item["origin"]

    try:
        r = requests.get(item["url"], headers=headers, timeout=12)
        if r.status_code != 200:
            return False
        body = r.text.strip()
        return "#EXTM3U" in body or "#EXT-X-STREAM-INF" in body or "#EXTINF" in body
    except Exception:
        return False


async def play_from_post_page(context, post_url: str):
    """
    Open the live post page itself, find stream/embed links on it,
    and trigger/play them from inside the post page to capture a working .m3u8.
    """
    page = await context.new_page()
    captured = []

    def attach_listener(target_page):
        def on_request(req):
            if ".m3u8" in req.url.lower():
                captured.append({
                    "url": req.url,
                    "referer": req.headers.get("referer") or post_url,
                    "origin": req.headers.get("origin") or f"{urlparse(post_url).scheme}://{urlparse(post_url).netloc}",
                    "user_agent": req.headers.get("user-agent") or UA,
                })
                print(f"    [CAPTURED] {req.url} | Referer={captured[-1]['referer']}")
        target_page.on("request", on_request)

    attach_listener(page)
    context.on("page", lambda new_p: attach_listener(new_p))

    try:
        await page.goto(post_url, referer=HOME_URL, wait_until="domcontentloaded", timeout=25000)
        await page.wait_for_timeout(3500)

        html = await page.content()
        if not is_live_page(html):
            print("  -> Not live (skip)")
            return None

        print("  -> LIVE post open!")
        stream_urls = extract_stream_links(html, post_url)
        print(f"  -> Stream/embed links in post: {len(stream_urls)}")

        locators = page.locator("a, button, iframe")
        count = await locators.count()

        for target_url in stream_urls:
            print(f"  -> Triggering from post page: {target_url}")

            clicked = False
            for i in range(min(count, 120)):
                el = locators.nth(i)
                try:
                    href = await el.get_attribute("href")
                    src = await el.get_attribute("src")
                    data_src = await el.get_attribute("data-src")
                    vals = [v for v in (href, src, data_src) if v]
                    if any(urljoin(post_url, v.strip()) == target_url for v in vals):
                        try:
                            async with context.expect_page(timeout=3000) as popup_info:
                                await el.click(timeout=2000)
                            popup = await popup_info.value
                            await popup.wait_for_timeout(5000)
                            for sel in ("button", ".jw-icon-display", ".vjs-big-play-button", "video", "body"):
                                try:
                                    pl = popup.locator(sel).first
                                    if await pl.count() > 0:
                                        await pl.click(timeout=1000)
                                        break
                                except Exception:
                                    pass
                            await popup.wait_for_timeout(4000)
                            try:
                                await popup.close()
                            except Exception:
                                pass
                        except Exception:
                            await el.click(timeout=2000)
                            await page.wait_for_timeout(5000)
                            for sel in ("button", ".jw-icon-display", ".vjs-big-play-button", "video", "body"):
                                try:
                                    pl = page.locator(sel).first
                                    if await pl.count() > 0:
                                        await pl.click(timeout=1000)
                                        break
                                except Exception:
                                    pass
                            await page.wait_for_timeout(4000)
                            if page.url != post_url:
                                await page.goto(post_url, referer=HOME_URL, wait_until="domcontentloaded", timeout=20000)
                                await page.wait_for_timeout(2500)
                                locators = page.locator("a, button, iframe")
                                count = await locators.count()
                        clicked = True
                        break
                except Exception:
                    continue

            if not clicked:
                try:
                    await page.evaluate(
                        """async (u) => {
                            try { await fetch(u, { mode: 'no-cors' }); } catch (e) {}
                        }""",
                        target_url,
                    )
                    await page.wait_for_timeout(2500)
                except Exception:
                    pass

            for item in reversed(captured):
                if is_m3u8_working(item):
                    print(f"  -> WORKING M3U8: {item['url']}")
                    return item

        return None
    except Exception as e:
        print(f"  [WARN] Error on post {post_url}: {e}")
        return None
    finally:
        try:
            await page.close()
        except Exception:
            pass


async def run():
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = await browser.new_context(user_agent=UA, ignore_https_errors=True)
        home_page = await ctx.new_page()

        print("[1] Opening homepage...")
        await home_page.goto(HOME_URL, wait_until="domcontentloaded", timeout=25000)
        await home_page.wait_for_timeout(2000)
        home_html = await home_page.content()
        await home_page.close()

        soup = BeautifulSoup(home_html, "html.parser")
        posts = []
        seen = set()
        for item in soup.select(".loop-content .item"):
            a = item.select_one("h2.entry-title a") or item.select_one("a.clip-link")
            if a and a.has_attr("href"):
                href = urljoin(HOME_URL, a["href"].strip())
                if href not in seen:
                    seen.add(href)
                    title = (a.get("title") or a.get_text(" ", strip=True)).strip()
                    posts.append({"title": title, "url": href})

        print(f"[2] Total posts found: {len(posts)}")
        playlist = []

        for post in posts:
            print(f"[POST] {post['title']}")
            picked = await play_from_post_page(ctx, post["url"])
            if picked:
                playlist.append({"title": post["title"], "stream": picked})

        await browser.close()

    if not playlist:
        print("[DONE] No working live .m3u8 captured.")
        return

    lines = ["#EXTM3U"]
    for i, entry in enumerate(playlist, 1):
        s = entry["stream"]
        lines.append(f'#EXTINF:-1 tvg-id="wrestling_{i}" group-title="Wrestling Live",{entry["title"]}')
        lines.append(f'#EXTVLCOPT:http-referrer={s["referer"]}')
        lines.append(f'#EXTVLCOPT:http-user-agent={s["user_agent"]}')
        lines.append(s["url"])

    with open(OUT_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    print(f"[SAVED] {OUT_FILE} with {len(playlist)} channel(s).")


if __name__ == "__main__":
    asyncio.run(run())
