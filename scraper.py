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


def get_html_sync(url: str) -> str:
    r = requests.get(url, headers=HEADERS, timeout=8)
    r.raise_for_status()
    return r.text


def is_actual_live_post(html: str) -> bool:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.select("script, style, nav, footer, header, aside, .sidebar, #sidebar"):
        tag.decompose()
    main = soup.select_one("article") or soup.select_one(".entry-content") or soup.select_one("#main") or soup.body
    text = (main.get_text(" ", strip=True) if main else soup.get_text(" ", strip=True)).lower()

    has_live_ui = (
        "livestream 1" in text
        or "watch live streaming" in text
        or "live now" in text
    )
    has_replay_ui = (
        "part 1" in text
        or "full show" in text
        or "tophd" in text
        or "dailymotion" in text
        or "ok video" in text
    )

    if has_replay_ui and "live now" not in text:
        return False
    return has_live_ui


def extract_logo(html: str, base_url: str) -> str:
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


async def check_post_worker(post: dict):
    try:
        html = await asyncio.wait_for(asyncio.to_thread(get_html_sync, post["url"]), timeout=8)
        if not is_actual_live_post(html):
            return None
        return {
            **post,
            "logo": extract_logo(html, post["url"]) or post.get("logo", ""),
        }
    except Exception:
        return None


def check_m3u8_sync(item: dict) -> bool:
    headers = {
        "User-Agent": item.get("user_agent") or UA,
        "Referer": item.get("referer") or HOME_URL,
    }
    if item.get("origin"):
        headers["Origin"] = item["origin"]
    try:
        r = requests.get(item["url"], headers=headers, timeout=5)
        if r.status_code != 200:
            return False
        body = r.text.strip()
        return "#EXTM3U" in body or "#EXT-X-STREAM-INF" in body or "#EXTINF" in body
    except Exception:
        return False


async def is_m3u8_working(item: dict) -> bool:
    try:
        return await asyncio.wait_for(asyncio.to_thread(check_m3u8_sync, item), timeout=6)
    except Exception:
        return False


async def click_ads_and_play(target_page, captured: list):
    scopes = [target_page] + list(target_page.frames)

    # 1. Close Ad
    for sc in scopes:
        if captured:
            return
        try:
            loc = sc.get_by_text(re.compile(r"close\s*ad", re.I)).first
            if await loc.count() > 0:
                await loc.click(timeout=700)
                await target_page.wait_for_timeout(350)
        except Exception:
            pass

    if captured:
        return

    # 2. Close X
    for sc in scopes:
        if captured:
            return
        try:
            loc = sc.locator("button, a, div, span").filter(has_text=re.compile(r"^\s*close(\s*x)?\s*$", re.I)).first
            if await loc.count() > 0:
                await loc.click(timeout=700)
                await target_page.wait_for_timeout(350)
        except Exception:
            pass

    if captured:
        return

    # 3. Play
    for sc in scopes:
        if captured:
            return
        for sel in (
            "button[aria-label*='play' i]",
            ".jw-icon-display",
            ".vjs-big-play-button",
            ".plyr__control--overlaid",
            "video",
            "svg",
            "canvas",
        ):
            try:
                loc = sc.locator(sel).first
                if await loc.count() > 0:
                    await loc.click(timeout=700)
                    for _ in range(3):
                        if captured:
                            return
                        await target_page.wait_for_timeout(350)
                    break
            except Exception:
                continue


async def _capture_from_post(context, post: dict):
    post_url = post["url"]
    logo = post.get("logo", "")
    page = await context.new_page()
    captured = []

    def attach(p_obj):
        def on_req(req):
            if ".m3u8" in req.url.lower():
                captured.append({
                    "url": req.url,
                    "referer": req.headers.get("referer") or post_url,
                    "origin": req.headers.get("origin") or f"{urlparse(post_url).scheme}://{urlparse(post_url).netloc}",
                    "user_agent": req.headers.get("user-agent") or UA,
                })
                print(f"    [CAPTURED] {req.url}")
        p_obj.on("request", on_req)

    attach(page)
    context.on("page", attach)

    try:
        await page.goto(post_url, referer=HOME_URL, wait_until="domcontentloaded", timeout=9000)
        await page.wait_for_timeout(700)

        ls1_loc = page.locator("a").filter(has_text=re.compile(r"livestream\s*1", re.I))
        cnt = await ls1_loc.count()
        print(f"  -> Livestream 1 links: {cnt}")

        for i in range(min(cnt, 3)):
            for item in reversed(captured):
                if await is_m3u8_working(item):
                    item["logo"] = logo
                    return item

            btn = ls1_loc.nth(i)
            try:
                async with context.expect_page(timeout=1200) as pop_info:
                    await btn.click(timeout=800)
                pop = await pop_info.value
                await pop.wait_for_timeout(600)
                await click_ads_and_play(pop, captured)
                try:
                    await pop.close()
                except Exception:
                    pass
            except Exception:
                try:
                    await btn.click(timeout=800)
                except Exception:
                    pass
                await page.wait_for_timeout(600)
                await click_ads_and_play(page, captured)
                if page.url != post_url:
                    try:
                        await page.goto(post_url, referer=HOME_URL, wait_until="domcontentloaded", timeout=7000)
                    except Exception:
                        pass

            for item in reversed(captured):
                if await is_m3u8_working(item):
                    item["logo"] = logo
                    print(f"  -> WORKING M3U8: {item['url']}")
                    return item

        return None
    finally:
        try:
            await page.close()
        except Exception:
            pass


async def capture_post_capped(context, post: dict):
    try:
        return await asyncio.wait_for(_capture_from_post(context, post), timeout=25)
    except Exception:
        return None


def write_m3u(playlist: list):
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
    print("[1] Fetching homepage...")
    home_html = await asyncio.wait_for(asyncio.to_thread(get_html_sync, HOME_URL), timeout=10)
    soup = BeautifulSoup(home_html, "html.parser")

    posts = []
    seen = set()
    for item in soup.select(".loop-content .item"):
        a = item.select_one("h2.entry-title a") or item.select_one("a.clip-link")
        if a and a.has_attr("href"):
            u = urljoin(HOME_URL, a["href"].strip())
            if u not in seen:
                seen.add(u)
                title = (a.get("title") or a.get_text(" ", strip=True)).strip()
                img = item.select_one(".thumb img") or item.select_one("img")
                logo = ""
                if img:
                    for attr in ("src", "data-src", "data-lazy-src"):
                        if img.get(attr) and not img[attr].startswith("data:"):
                            logo = urljoin(HOME_URL, img[attr].strip())
                            break
                posts.append({"title": title, "url": u, "logo": logo})

    print(f"[2] Checking {len(posts)} posts in parallel...")
    checked = await asyncio.gather(*(check_post_worker(p) for p in posts))
    live_posts = [c for c in checked if c is not None]
    print(f"[3] Live posts matched: {len(live_posts)}")

    if not live_posts:
        write_m3u([])
        print(f"[DONE] No live posts. Empty {OUT_FILE} written.")
        return

    playlist = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = await browser.new_context(user_agent=UA, ignore_https_errors=True)
        try:
            for lp in live_posts:
                print(f"[LIVE] {lp['title']}")
                picked = await capture_post_capped(ctx, lp)
                if picked:
                    playlist.append({"title": lp["title"], "stream": picked})
        finally:
            try:
                await asyncio.wait_for(browser.close(), timeout=5)
            except Exception:
                pass

    write_m3u(playlist)
    print(f"[SAVED] {OUT_FILE} ({len(playlist)} channel(s))")


if __name__ == "__main__":
    try:
        asyncio.run(asyncio.wait_for(run(), timeout=120))
    except asyncio.TimeoutError:
        print("[EXIT] Finished within cap.")
