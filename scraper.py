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
HEADERS = {"User-Agent": UA, "Referer": HOME_URL}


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


def fetch_sync(url: str) -> str:
    r = requests.get(url, headers=HEADERS, timeout=10)
    r.raise_for_status()
    return r.text


async def check_single_post_fast(post: dict):
    try:
        html = await asyncio.to_thread(fetch_sync, post["url"])
        live = is_live_page(html)
        return {**post, "html": html, "live": live}
    except Exception as e:
        print(f"[WARN] Fetch failed {post['url']}: {e}")
        return {**post, "html": "", "live": False}


def is_m3u8_working(item: dict) -> bool:
    headers = {
        "User-Agent": item.get("user_agent") or UA,
        "Referer": item.get("referer") or HOME_URL,
    }
    if item.get("origin"):
        headers["Origin"] = item["origin"]
    try:
        r = requests.get(item["url"], headers=headers, timeout=6)
        if r.status_code != 200:
            return False
        body = r.text.strip()
        return "#EXTM3U" in body or "#EXT-X-STREAM-INF" in body or "#EXTINF" in body
    except Exception:
        return False


async def auto_close_ads_and_play(target_page, captured: list):
    scopes = [target_page] + list(target_page.frames)

    for sc in scopes:
        if captured:
            return
        try:
            loc = sc.get_by_text(re.compile(r"close\s*ad", re.I)).first
            if await loc.count() > 0:
                await loc.click(timeout=1000)
                await target_page.wait_for_timeout(500)
        except Exception:
            pass

    if captured:
        return

    for sc in scopes:
        if captured:
            return
        try:
            loc = sc.locator("button, a, div, span").filter(has_text=re.compile(r"^\s*close(\s*x)?\s*$", re.I)).first
            if await loc.count() > 0:
                await loc.click(timeout=1000)
                await target_page.wait_for_timeout(500)
        except Exception:
            pass

    if captured:
        return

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
                    await loc.click(timeout=1000)
                    for _ in range(4):
                        if captured:
                            return
                        await target_page.wait_for_timeout(400)
                    break
            except Exception:
                continue


async def extract_m3u8_for_live_post(context, post: dict):
    post_url = post["url"]
    logo = extract_post_logo(post["html"], post_url) or post.get("logo", "")
    stream_urls = extract_stream_links(post["html"], post_url)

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
        await page.goto(post_url, referer=HOME_URL, wait_until="domcontentloaded", timeout=12000)
        await page.wait_for_timeout(1000)

        if not stream_urls:
            stream_urls = extract_stream_links(await page.content(), post_url)

        print(f"  -> Stream links: {len(stream_urls)}")

        for target_url in stream_urls:
            for item in reversed(captured):
                if is_m3u8_working(item):
                    item["logo"] = logo
                    return item

            print(f"  -> Trying: {target_url}")
            el = page.locator(f'a[href="{target_url}"], iframe[src="{target_url}"], iframe[data-src="{target_url}"]').first

            try:
                if await el.count() > 0:
                    try:
                        async with context.expect_page(timeout=1800) as pop_info:
                            await el.click(timeout=1200)
                        pop = await pop_info.value
                        await pop.wait_for_load_state("domcontentloaded", timeout=8000)
                        await pop.wait_for_timeout(800)
                        await auto_close_ads_and_play(pop, captured)
                        try:
                            await pop.close()
                        except Exception:
                            pass
                    except Exception:
                        await el.click(timeout=1200)
                        await page.wait_for_timeout(800)
                        await auto_close_ads_and_play(page, captured)
                        if page.url != post_url:
                            await page.goto(post_url, referer=HOME_URL, wait_until="domcontentloaded", timeout=10000)
                else:
                    await page.evaluate("(u) => { fetch(u, { mode: 'no-cors' }).catch(() => {}); }", target_url)
                    await page.wait_for_timeout(800)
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


def write_playlist(playlist: list):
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


async def run():
    print("[1] Fetching homepage & checking all posts in parallel...")
    home_html = await asyncio.to_thread(fetch_sync, HOME_URL)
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

    # Check ALL posts simultaneously in background
    checked = await asyncio.gather(*(check_single_post_fast(p) for p in posts))
    live_posts = [c for c in checked if c["live"]]
    print(f"[2] Total posts: {len(posts)} | LIVE posts: {len(live_posts)}")

    # If no live posts, write empty playlist immediately without launching browser
    if not live_posts:
        write_playlist([])
        print(f"[DONE] No live posts. Wrote empty {OUT_FILE}.")
        return

    playlist = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = await browser.new_context(user_agent=UA, ignore_https_errors=True)
        try:
            for lp in live_posts:
                print(f"[LIVE POST] {lp['title']}")
                picked = await extract_m3u8_for_live_post(ctx, lp)
                if picked:
                    playlist.append({"title": lp["title"], "stream": picked})
        finally:
            await browser.close()

    write_playlist(playlist)
    print(f"[SAVED] {OUT_FILE} with {len(playlist)} channel(s).")


if __name__ == "__main__":
    asyncio.run(run())
