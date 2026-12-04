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
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ", strip=True).lower()
    hlow = html.lower()

    has_live_ui = (
        "watch live streaming" in text
        or "livestream 1" in text
        or "livestream 2" in text
        or "livestream 3" in text
        or "live now" in text
        or "watch.php" in hlow
        or "sawlive" in hlow
    )

    is_replay_ui = (
        ("full show" in text or "part 1" in text)
        and any(h in text for h in ("tophd", "dailymotion", "ok video"))
        and not has_live_ui
    )

    if is_replay_ui:
        return False
    return has_live_ui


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


def extract_post_logo(html: str, base_url: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for sel in (".entry-content img", ".post img", ".thumb img", "meta[property='og:image']", "img"):
        el = soup.select_one(sel)
        if not el:
            continue
        for attr in ("content", "src", "data-src", "data-lazy-src"):
            val = el.get(attr)
            if val and not val.startswith("data:"):
                return urljoin(base_url, val.strip())
    return ""


def is_m3u8_working(item: dict) -> bool:
    headers = {
        "User-Agent": item.get("user_agent") or UA,
        "Referer": item.get("referer") or HOME_URL,
    }
    if item.get("origin"):
        headers["Origin"] = item["origin"]
    try:
        r = requests.get(item["url"], headers=headers, timeout=8)
        if r.status_code != 200:
            return False
        body = r.text.strip()
        return "#EXTM3U" in body or "#EXT-X-STREAM-INF" in body or "#EXTINF" in body
    except Exception:
        return False


async def auto_close_ads_and_play(target_page, captured: list):
    """
    Automatically click 'Close Ad', then 'Close X', then the central Play button
    across main page and any child frames, stopping early once .m3u8 arrives.
    """
    scopes = [target_page] + list(target_page.frames)

    # Step A: Click 'Close Ad' if visible
    for sc in scopes:
        if captured:
            return
        try:
            loc = sc.get_by_text(re.compile(r"close\s*ad", re.I)).first
            if await loc.count() > 0:
                await loc.click(timeout=1200)
                await target_page.wait_for_timeout(700)
        except Exception:
            pass

    if captured:
        return

    # Step B: Click 'Close X' or 'Close' button if visible
    for sc in scopes:
        if captured:
            return
        try:
            loc = sc.locator("button, a, div, span").filter(has_text=re.compile(r"^\s*close(\s*x)?\s*$", re.I)).first
            if await loc.count() > 0:
                await loc.click(timeout=1200)
                await target_page.wait_for_timeout(700)
        except Exception:
            pass

    if captured:
        return

    # Step C: Click Play button / video element
    play_selectors = [
        "button[aria-label*='play' i]",
        ".jw-icon-display",
        ".vjs-big-play-button",
        ".plyr__control--overlaid",
        "video",
        "svg",
        "canvas",
    ]
    for sc in scopes:
        if captured:
            return
        for sel in play_selectors:
            try:
                loc = sc.locator(sel).first
                if await loc.count() > 0:
                    await loc.click(timeout=1200)
                    for _ in range(4):
                        if captured:
                            return
                        await target_page.wait_for_timeout(500)
                    break
            except Exception:
                continue


async def check_and_play_live_post(context, post_url: str, fallback_logo: str = ""):
    page = await context.new_page()
    captured = []

    def attach_listener(p_obj):
        def on_req(req):
            if ".m3u8" in req.url.lower():
                captured.append({
                    "url": req.url,
                    "referer": req.headers.get("referer") or post_url,
                    "origin": req.headers.get("origin") or f"{urlparse(post_url).scheme}://{urlparse(post_url).netloc}",
                    "user_agent": req.headers.get("user-agent") or UA,
                })
        p_obj.on("request", on_req)

    attach_listener(page)
    context.on("page", attach_listener)

    try:
        await page.goto(post_url, referer=HOME_URL, wait_until="domcontentloaded", timeout=15000)
        await page.wait_for_timeout(1500)
        html = await page.content()

        if not is_live_page(html):
            print("  -> Not live / Replay only (skip)")
            return None

        logo = extract_post_logo(html, post_url) or fallback_logo
        print("  -> LIVE!")
        stream_urls = extract_stream_links(html, post_url)
        print(f"  -> Live stream links: {len(stream_urls)}")

        for target_url in stream_urls:
            # If we already captured a working .m3u8, stop immediately
            for item in reversed(captured):
                if is_m3u8_working(item):
                    item["logo"] = logo
                    print(f"  -> WORKING M3U8: {item['url']}")
                    return item

            print(f"  -> Opening from post page: {target_url}")
            el = page.locator(f'a[href="{target_url}"], iframe[src="{target_url}"], iframe[data-src="{target_url}"]').first

            try:
                if await el.count() > 0:
                    try:
                        async with context.expect_page(timeout=2000) as pop_info:
                            await el.click(timeout=1500)
                        pop = await pop_info.value
                        await pop.wait_for_load_state("domcontentloaded", timeout=10000)
                        await pop.wait_for_timeout(1200)
                        await auto_close_ads_and_play(pop, captured)
                        try:
                            await pop.close()
                        except Exception:
                            pass
                    except Exception:
                        await el.click(timeout=1500)
                        await page.wait_for_timeout(1200)
                        await auto_close_ads_and_play(page, captured)
                        if page.url != post_url:
                            await page.goto(post_url, referer=HOME_URL, wait_until="domcontentloaded", timeout=12000)
                            await page.wait_for_timeout(1000)
                else:
                    await page.evaluate("(u) => { fetch(u, { mode: 'no-cors' }).catch(() => {}); }", target_url)
                    await page.wait_for_timeout(1200)
            except Exception:
                pass

            for item in reversed(captured):
                if is_m3u8_working(item):
                    item["logo"] = logo
                    print(f"  -> WORKING M3U8: {item['url']}")
                    return item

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
        hp = await ctx.new_page()

        print("[1] Fetching homepage...")
        await hp.goto(HOME_URL, wait_until="domcontentloaded", timeout=15000)
        await hp.wait_for_timeout(1200)
        home_html = await hp.content()
        await hp.close()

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
                    img = item.select_one(".thumb img") or item.select_one("img")
                    logo_url = ""
                    if img:
                        for attr in ("src", "data-src", "data-lazy-src"):
                            if img.get(attr) and not img[attr].startswith("data:"):
                                logo_url = urljoin(HOME_URL, img[attr].strip())
                                break
                    posts.append({"title": title, "url": href, "logo": logo_url})

        print(f"[2] Posts: {len(posts)}")
        playlist = []

        for post in posts:
            print(f"[POST] {post['title']}")
            picked = await check_and_play_live_post(ctx, post["url"], fallback_logo=post.get("logo", ""))
            if picked:
                playlist.append({"title": post["title"], "stream": picked})

        await browser.close()

    if not playlist:
        print("[DONE] No working live .m3u8 found.")
        return

    lines = ["#EXTM3U"]
    for i, entry in enumerate(playlist, 1):
        s = entry["stream"]
        logo_attr = f' tvg-logo="{s["logo"]}"' if s.get("logo") else ""
        lines.append(f'#EXTINF:-1 tvg-id="wrestling_{i}"{logo_attr} group-title="Wrestling Live",{entry["title"]}')
        lines.append(f'#EXTVLCOPT:http-referrer={s["referer"]}')
        lines.append(f'#EXTVLCOPT:http-user-agent={s["user_agent"]}')
        lines.append(s["url"])

    with open(OUT_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    print(f"[SAVED] {OUT_FILE} ({len(playlist)} channel(s))")


if __name__ == "__main__":
    asyncio.run(run())
