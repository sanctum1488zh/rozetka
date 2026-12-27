"""Keeps references/id_to_article_extra.json up to date from the Prom API.

27.12.2026: id_to_article.json was built once from a Prom xlsx export
(mid-October). ~1450 products added to Prom later were not in it, so the feed
guessed their cost from the Prom price and skipped the supplier RRP floor.
This script runs before every build and maps every Prom product id that is
missing from id_to_article.json to its supplier article (Prom external_id).
The extra table is used only to find the product in the supplier feed (cost,
RRP, availability) - offer ids stay exactly as before (no duplicates in
Pricecreator). Never fails the build: on any problem it keeps the old file.
"""
import json, os, sys, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
BASE_MAP = os.path.join(HERE, "..", "references", "id_to_article.json")
EXTRA_MAP = os.path.join(HERE, "..", "references", "id_to_article_extra.json")
TOKEN = os.environ.get("PROM_TOKEN", "").strip()


def fetch_all():
    out, last = [], None
    for _ in range(200):
        url = "https://my.prom.ua/api/v1/products/list?limit=100" + (f"&last_id={last}" if last else "")
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {TOKEN}"})
        with urllib.request.urlopen(req, timeout=60) as r:
            page = json.load(r).get("products", [])
        out += page
        if len(page) < 100:
            return out
        last = page[-1]["id"]
        time.sleep(0.3)
    return out


def main():
    if not TOKEN:
        print("WARNING refresh_id_map: PROM_TOKEN is not set, keeping the old extra map")
        return
    try:
        products = fetch_all()
    except Exception as e:
        print(f"WARNING refresh_id_map: Prom API failed ({e}), keeping the old extra map")
        return
    if len(products) < 1000:
        print(f"WARNING refresh_id_map: only {len(products)} products from Prom, keeping the old extra map")
        return
    with open(BASE_MAP, encoding="utf-8") as f:
        base = json.load(f)
    extra = {str(p["id"]): p["external_id"] for p in products
             if p.get("external_id") and str(p["id"]) not in base}
    with open(EXTRA_MAP, "w", encoding="utf-8") as f:
        json.dump(extra, f, ensure_ascii=False, indent=0, sort_keys=True)
    print(f"refresh_id_map: {len(products)} Prom products, {len(extra)} mapped via the extra table")


if __name__ == "__main__":
    main()
