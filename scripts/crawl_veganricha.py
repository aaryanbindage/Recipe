#!/usr/bin/env python3
"""Collect the recipes on veganricha.com. Standard library only.

Recipes and photos are copyright Richa Hingle and are used with permission. See
https://www.veganricha.com/copyright-and-disclaimers/ before reusing them.
Photos are linked, not downloaded.

Pages come from the sitemap, and pages whose lastmod has not changed since the
last run are skipped, so only the first run is long.

    python3 scripts/crawl_veganricha.py [--limit N] [--delay SECONDS]
"""
import argparse
import gzip
import html
import json
import re
import sys
import time
import urllib.error
import urllib.request
import urllib.robotparser
import xml.etree.ElementTree as ET
from pathlib import Path

SITE = "https://www.veganricha.com"
AGENT = "veggie-recipe-finder-crawler/1.0"
DATA = Path(__file__).resolve().parent.parent / "data"
INDEX = DATA / "veganricha.json"        # everything but the method; loaded with the page
STEPS = DATA / "veganricha-steps.json"  # url -> method; loaded when a recipe is opened
STATE = DATA / "veganricha-state.json"  # url -> lastmod of every page seen
NS = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
LD_JSON = re.compile(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", re.S | re.I)


class Blocked(Exception):
    """The site asked us to stop (403 or 429)."""


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": AGENT, "Accept-Encoding": "gzip"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
    except urllib.error.HTTPError as e:
        if e.code in (403, 429):
            wait = e.headers.get("Retry-After")
            raise Blocked(f"HTTP {e.code} for {url}" + (f", retry after {wait}" if wait else "")) from e
        raise
    return body.decode("utf-8", "replace")


def sitemap_pages():
    """Return {url: lastmod} for every post in the sitemap."""
    pages = {}
    for loc in ET.fromstring(fetch(SITE + "/sitemap_index.xml")).iterfind(".//s:loc", NS):
        if not re.search(r"/post-sitemap\d*\.xml$", loc.text.strip()):
            continue
        for u in ET.fromstring(fetch(loc.text.strip())).iterfind("s:url", NS):
            pages[u.findtext("s:loc", "", NS).strip()] = u.findtext("s:lastmod", "", NS).strip()
    pages.pop(SITE + "/blog/", None)
    return pages


def clean(value):
    """Flatten a JSON-LD string or list into one line of plain text."""
    if isinstance(value, list):
        value = ", ".join(str(v) for v in value)
    text = re.sub(r"</?[a-zA-Z][^>]*>", "", html.unescape(str(value or "")))
    return re.sub(r"\s+", " ", text).strip()


def minutes(duration):
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:\d+S)?)?", str(duration or ""))
    return sum(int(n or 0) * k for n, k in zip(m.groups(), (1440, 60, 1))) if m else 0


def photos(image):
    """Return (card photo, large photo) from a JSON-LD image value."""
    items = image if isinstance(image, list) else [image]
    urls = [i.get("url") if isinstance(i, dict) else i for i in items]
    urls = [u for u in urls if isinstance(u, str) and u.startswith("https://")]
    if not urls:
        return "", ""
    return next((u for u in urls if "-500x375." in u), urls[0]), urls[0]


def method(node):
    """Flatten recipeInstructions (strings, steps or sections) into a list of lines."""
    if isinstance(node, list):
        return [line for item in node for line in method(item)]
    if isinstance(node, dict):
        if "itemListElement" in node:
            heading = clean(node.get("name"))
            return ([heading.rstrip(":") + ":"] if heading else []) + method(node["itemListElement"])
        node = node.get("text") or node.get("name")
    line = clean(node)
    return [line] if line else []


def parse_recipe(page, url):
    """Return (index entry, method) for a page, or None if it holds no recipe."""
    for block in LD_JSON.findall(page):
        try:
            data = json.loads(block, strict=False)
        except ValueError:
            continue
        for top in data if isinstance(data, list) else [data]:
            if not isinstance(top, dict):
                continue
            for node in top.get("@graph", [top]):
                kind = node.get("@type") if isinstance(node, dict) else None
                if "Recipe" in (kind if isinstance(kind, list) else [kind]) and node.get("name"):
                    image, big_image = photos(node.get("image"))
                    ingredients = node.get("recipeIngredient") or []
                    if isinstance(ingredients, str):
                        ingredients = [ingredients]
                    entry = {
                        "title": clean(node["name"]),
                        "url": url,
                        "cuisine": clean(node.get("recipeCuisine")),
                        "course": clean(node.get("recipeCategory")),
                        "keywords": clean(node.get("keywords")),
                        "minutes": minutes(node.get("totalTime")),
                        "image": image,
                        "bigImage": big_image,
                        "ingredients": [i for i in map(clean, ingredients) if i],
                    }
                    return {k: v for k, v in entry.items() if v}, method(node.get("recipeInstructions"))
    return None


def load(path, default):
    return json.loads(path.read_text("utf-8")) if path.exists() else default


def write(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=0) + "\n", "utf-8")
    tmp.replace(path)


def main():
    ap = argparse.ArgumentParser(description="Collect the recipes on veganricha.com.")
    ap.add_argument("--limit", type=int, help="fetch at most this many pages")
    ap.add_argument("--delay", type=float, default=4.0, help="seconds between requests (default 4)")
    args = ap.parse_args()

    robots = urllib.robotparser.RobotFileParser()
    robots.parse(fetch(SITE + "/robots.txt").splitlines())
    pages = sitemap_pages()
    if not pages:
        sys.exit("The sitemap listed no posts; leaving the index unchanged.")

    DATA.mkdir(exist_ok=True)
    # Forget pages that have left the sitemap.
    state = {u: m for u, m in load(STATE, {}).items() if u in pages}
    recipes = {r["url"]: r for r in load(INDEX, []) if r["url"] in pages}
    steps = {u: s for u, s in load(STEPS, {}).items() if u in recipes}

    def save():
        write(INDEX, sorted(recipes.values(), key=lambda r: r["url"]))
        write(STEPS, dict(sorted(steps.items())))
        write(STATE, dict(sorted(state.items())))

    todo = [u for u, m in pages.items() if state.get(u) != m and robots.can_fetch(AGENT, u)]
    todo.sort(key=lambda u: pages[u], reverse=True)
    todo = todo[:args.limit]
    print(f"{len(pages)} posts in sitemap, {len(todo)} to fetch", flush=True)

    failed, blocked = 0, None
    for n, url in enumerate(todo, 1):
        time.sleep(args.delay)
        try:
            found = parse_recipe(fetch(url), url)
        except Blocked as e:
            blocked = e
            break
        except (OSError, EOFError) as e:
            failed += 1  # not recorded in state, so the next run retries it
            print(f"failed: {url}: {e}", file=sys.stderr, flush=True)
            continue
        state[url] = pages[url]
        if found:
            recipes[url], steps[url] = found
        else:
            recipes.pop(url, None)
            steps.pop(url, None)
        if n % 50 == 0:
            save()
            print(f"{n}/{len(todo)} fetched, {len(recipes)} recipes", flush=True)
    save()
    print(f"done: {len(recipes)} recipes indexed, {failed} pages failed")
    if blocked:
        sys.exit(f"Stopped early, the site refused a request: {blocked}")


if __name__ == "__main__":
    main()
