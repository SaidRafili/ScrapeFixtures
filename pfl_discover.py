"""
Find protocol PDF links on the PFL calendar. The page is built by JavaScript, so a real browser (Playwright) opens it, and links are
collected from the page itself, from the data it downloads, and from the pages it links to (match pages).
Everything seen is saved in ./pfl_debug/ so that, if nothing is found, the page's real structure can be checked.
"""
import json, os, re
from urllib.parse import quote, urldefrag, urljoin, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
CALENDAR = os.environ.get("PFL_CALENDAR", "https://pfl.az/t%C9%99qvim")
MAX_PAGES = int(os.environ.get("PFL_MAX_PAGES", "300"))
PDF = re.compile(r"""[^\s"'<>()=]+\.pdf""", re.I)


def clean(base, link):
    return quote(urljoin(base, link), safe=":/?&=%#+,;@-._~")


def discover(start=CALENDAR):
    from playwright.sync_api import sync_playwright
    debug = os.path.join(HERE, "pfl_debug")
    os.makedirs(debug, exist_ok=True)
    pdfs, seen_data, host = {}, [], urlparse(start).netloc

    def scan(base, text):
        for m in PDF.findall(text.replace("\\/", "/")):
            pdfs[clean(base, m)] = True

    def on_response(r):
        if r.request.resource_type not in ("xhr", "fetch", "document"):
            return
        try:
            body = r.text()
        except Exception:                                    # redirects, cancelled requests
            return
        scan(start, body)
        seen_data.append({"url": r.url, "status": r.status, "body": body[:20000]})

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.on("response", on_response)

        def visit(url):
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            try:
                page.wait_for_load_state("networkidle", timeout=10000)
            except Exception:
                pass
            scan(url, page.content())
            return page.eval_on_selector_all("a[href]", "a => a.map(x => x.href)")

        links = visit(start)
        with open(os.path.join(debug, "calendar.html"), "w", encoding="utf-8") as fh:
            fh.write(page.content())
        page.screenshot(path=os.path.join(debug, "calendar.png"), full_page=True)
        todo = list(dict.fromkeys(
            u for u in (urldefrag(l)[0] for l in links)
            if urlparse(u).netloc == host and u != start and not re.search(r"\.(pdf|jpe?g|png|mp4)$", u, re.I)
            and not re.search(r"/(x%C9%99b%C9%99rl%C9%99r|xəbərlər|news|video|foto)", u, re.I)))
        print(f"calendar: {len(links)} links, {len(pdfs)} PDFs; opening {min(len(todo), MAX_PAGES)} linked pages", flush=True)
        for url in todo[:MAX_PAGES]:
            try:
                visit(url)
            except Exception as e:
                print(f"  could not open {url}: {e}")
        browser.close()
    with open(os.path.join(debug, "data.json"), "w", encoding="utf-8") as fh:
        json.dump(seen_data[:60], fh, ensure_ascii=False, indent=1)
    print(f"found {len(pdfs)} PDF links")
    return list(pdfs)
