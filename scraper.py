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


def get_dom_sync(url: str) -> str:
    r = requests.get(url, headers=HEADERS, timeout=8)
    r.raise_for_status()
    return r.text


def is_live_dom(dom_html: str) -> bool:
    soup = BeautifulSoup(dom_html, "html.parser")
    text = soup.get_text(" ", strip=True).lower()
    hlow = dom_html.lower()

    has_live = (
        "watch live streaming" in text
        or "livestream 1" in text
        or "livestream 2" in text
        or "livestream 3" in text
        or "live now" in text
        or "watch.php" in hlow
        or "sawlive" in hlow
    )

    is_replay = (
        ("full show" in text or "part 1" in text)
        and any(h in text for h in ("tophd", "dailymotion", "ok video"))
        and not has_live
    )

    return bool(has_live and not is_replay)


def extract_links_from_dom(dom_html: str, base_url: str) -> list[str]:
    links = []
    soup = BeautifulSoup(dom_html, "html.parser")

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
        dom_html.replace("\\/", "/"),
        flags=re.I,
    )
    links.extend(x.strip().rstrip("&quot;") for x in raw)

    out, seen = [], set()
    for u in links:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def extract_logo_from_dom(dom_html: str, base_url: str) -> str:
    soup = BeautifulSoup(dom_html, "html.parser")
    for sel in (".entry-content img", ".post img", ".thumb img", "meta[property='og:image']", "img"):
        el = soup.select_one(sel)
        if not el:
            continue
        for attr in ("content", "src", "data-src", "data-lazy-src"):
            val = el.get(attr)
            if val and not val.startswith("data:"):
                return urljoin(base_url, val.strip())
    return ""


async def scan_href_live_only(post: dict):
    try:
        dom = await asyncio.wait_for(asyncio.to_thread(get_dom_sync, post["url"]), timeout=9)
        if not is_live_dom(dom):
            return None
        return {
            **post,
            "dom": dom,
            "logo": extract_logo_from_dom(dom, post["url"]) or post.get("logo", ""),
            "embeds": extract_links_from_dom(dom, post["url"]),
        }
    except Exception:
        return None


def verify_m3u8_sync(item: dict) -> bool:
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


async def is_m3u8_ok(item: dict) -> bool:
    try:
        return await asyncio.wait_for(asyncio.to_thread(verify_m3u8_sync, item), timeout=6)
    except Exception:
        return False


async def click_ads_and_play(target_page, captured: list):
    scopes = [target_page] + list(target_page.frames)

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

    for sc in scopes:
        if captured:
            return
        for sel in ("button[aria-label*='play' i]", ".jw-icon-display", ".vjs-big-play-button", ".plyr__control--overlaid", "video", "svg", "canvas"):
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


async def _play_live_post(context, post: dict):
    post_url = post["url"]
    logo = post.get("logo", "")
    embeds = post.get("embeds", [])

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
        p_obj.on("request", on_req)

    attach(page)
    context.on("page", attach)

    try:
        await page.goto(post_url, referer=HOME_URL, wait_until="domcontentloaded", timeout=9000)
        await page.wait_for_timeout(600)
        if not embeds:
            embeds = extract_links_from_dom(await page.content(), post_url)

        for emb_url in embeds[:4]:
            for item in reversed(captured):
                if await is_m3u8_ok(item):
                    item["logo"] = logo
                    return item

            el = page.locator(f'a[href="{emb_url}"], iframe[src="{emb_url}"], iframe[data-src="{emb_url}"]').first
            try:
                if await el.count() > 0:
                    try:
                        async with context.expect_page(timeout=1200) as pop_info:
                            await el.click(timeout=800)
                        pop = await pop_info.value
                        await pop.wait_for_timeout(600)
                        await click_ads_and_play(pop, captured)
                        try:
                            await pop.close()
                        except Exception:
                            pass
                    except Exception:
                        try:
                            await el.click(timeout=800)
                        except Exception:
                            pass
                        await page.wait_for_timeout(600)
                        await click_ads_and_play(page, captured)
                        if page.url != post_url:
                            try:
                                await page.goto(post_url, referer=HOME_URL, wait_until="domcontentloaded", timeout=7000)
                            except Exception:
                                pass
                else:
                    await page.evaluate("(u) => { fetch(u, { mode: 'no-cors' }).catch(() => {}); }", emb_url)
                    await page.wait_for_timeout(500)
            except Exception:
                pass

            for item in reversed(captured):
                if await is_m3u8_ok(item):
                    item["logo"] = logo
                    return item

        return None
    finally:
        try:
            await page.close()
        except Exception:
            pass


async def play_live_post_capped(context, post: dict):
    try:
        return await asyncio.wait_for(_play_live_post(context, post), timeout=25)
    except Exception:
        return None


def save_m3u(playlist: list):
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
    print("[1] Fetching main page DOM...")
    home_dom = await asyncio.wait_for(asyncio.to_thread(get_dom_sync, HOME_URL), timeout=10)
    soup = BeautifulSoup(home_dom, "html.parser")

    hrefs = []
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
                hrefs.append({"title": title, "url": u, "logo": logo})

    print(f"[2] Checking {len(hrefs)} href DOMs in background...")
    results = await asyncio.gather(*(scan_href_live_only(h) for h in hrefs))
    live_posts = [r for r in results if r is not None]
    print(f"[3] LIVE only: {len(live_posts)} (ignored {len(hrefs) - len(live_posts)})")

    if not live_posts:
        save_m3u([])
        print(f"[DONE] No live posts. Empty {OUT_FILE} written.")
        return

    playlist = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = await browser.new_context(user_agent=UA, ignore_https_errors=True)
        try:
            for lp in live_posts:
                print(f"[LIVE] {lp['title']}")
                picked = await play_live_post_capped(ctx, lp)
                if picked:
                    playlist.append({"title": lp["title"], "stream": picked})
        finally:
            try:
                await asyncio.wait_for(browser.close(), timeout=5)
            except Exception:
                pass

    save_m3u(playlist)
    print(f"[SAVED] {OUT_FILE} ({len(playlist)} channel(s))")


if __name__ == "__main__":
    try:
        asyncio.run(asyncio.wait_for(run(), timeout=120))
    except asyncio.TimeoutError:
        print("[EXIT] Finished within cap.")
