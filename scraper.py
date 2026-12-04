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


def extract_post_logo(html: str, base_url: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    selectors = [
        ".entry-content img",
        ".post img",
        ".thumb img",
        "meta[property='og:image']",
        "img",
    ]
    for sel in selectors:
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
            print("  -> Not live (skip)")
            return None

        logo = extract_post_logo(html, post_url) or fallback_logo
        print("  -> LIVE!")
        stream_urls = extract_stream_links(html, post_url)
        print(f"  -> Embed links: {len(stream_urls)}")

        for target_url in stream_urls:
            if captured:
                for item in reversed(captured):
                    if is_m3u8_working(item):
                        item["logo"] = logo
                        return item

            print(f"  -> Trying: {target_url}")
            el = page.locator(f'a[href="{target_url}"], iframe[src="{target_url}"], iframe[data-src="{target_url}"]').first

            try:
                if await el.count() > 0:
                    try:
                        async with context.expect_page(timeout=2000) as pop_info:
                            await el.click(timeout=1500)
                        pop = await pop_info.value
                        await pop.wait_for_timeout(2500)
                        for sel in ("button", ".jw-icon-display", ".vjs-big-play-button", "video"):
                            try:
                                b = pop.locator(sel).first
                                if await b.count() > 0:
                                    await b.click(timeout=800)
                                    break
                            except Exception:
                                pass
                        for _ in range(5):
                            if captured:
                                break
                            await pop.wait_for_timeout(600)
                        try:
                            await pop.close()
                        except Exception:
                            pass
                    except Exception:
                        await el.click(timeout=1500)
                        for _ in range(5):
                            if captured:
                                break
                            await page.wait_for_timeout(600)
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
                    print(f"  -> GOT M3U8: {item['url']}")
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
