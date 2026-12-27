#!/usr/bin/env python3
"""
Rozetka feed builder.

Pulls the seller's own Prom.ua YML feed + the supplier's YML feed,
re-prices everything for Rozetka's real (progressive, bracket-based)
commission schedule, cleans descriptions, maps categories, and writes
a single Rozetka-compatible YML file.

Run manually:   python build_feed.py
Run in CI:      see .github/workflows/update-feed.yml
Config:         all URLs/secrets come from environment variables (see
                README.md) so nothing sensitive lives in this file.
"""
import os
import re
import io
import math
import json
import html
from datetime import datetime
from urllib.request import Request, urlopen

from lxml import etree

# ---------------------------------------------------------------
# Код_товару -> Ідентифікатор_товару translation table. The seller's
# live Prom YML feed uses vendorCode = zero-padded "Код_товару" (Prom's
# own internal id), while the supplier feed keys on "Ідентифікатор_
# товару" (the hyphenated article, e.g. "00945-01") - two different ID
# spaces that don't convert into each other mathematically. This table
# bridges them; rebuild it (see references/README) whenever it goes
# stale (new products added after the last xlsx export won't resolve
# until the table is refreshed).
# ---------------------------------------------------------------
# Код_товару -> Ідентифікатор_товару translation table (kept for reference /
# backward compatibility, but see id_to_article below for the table that
# actually matters).
_MAPPING_PATH = os.path.join(os.path.dirname(__file__), "..", "references", "code_to_article.json")
try:
    with open(_MAPPING_PATH, encoding="utf-8") as _f:
        CODE_TO_ARTICLE = json.load(_f)
except FileNotFoundError:
    CODE_TO_ARTICLE = {}

# Offer id -> Ідентифікатор_товару translation table. This is the reliable
# one: most offers in the live Prom YML feed have NO <vendorCode> element
# at all (only a sparse subset do) - vendorCode-based matching silently
# fails for the majority of the catalog. The offer's own `id` attribute
# (a large Prom-internal number, e.g. "3160909425") IS always present, and
# corresponds exactly to the "Унікальний_ідентифікатор" column in a full
# Prom xlsx export - use that instead. Discovered 2026-09-18 after a
# picture-source audit found ~84% of offers falling back to the
# unverified images.prom.ua source instead of the supplier feed.
_ID_MAPPING_PATH = os.path.join(os.path.dirname(__file__), "..", "references", "id_to_article.json")
try:
    with open(_ID_MAPPING_PATH, encoding="utf-8") as _f:
        ID_TO_ARTICLE = json.load(_f)
except FileNotFoundError:
    ID_TO_ARTICLE = {}

# 27.12.2026: Prom id -> supplier article for products added after the
# id_to_article.json export, refreshed from the Prom API before every build
# (scripts/refresh_id_map.py). Used ONLY to find the product in the supplier
# feed (cost, RRP floor, availability); offer ids are derived as before.
try:
    with open(os.path.join(os.path.dirname(__file__), "..", "references", "id_to_article_extra.json"), encoding="utf-8") as _f:
        ID_TO_ARTICLE_EXTRA = json.load(_f)
except FileNotFoundError:
    ID_TO_ARTICLE_EXTRA = {}
UNMATCHED = []
FLOORED = []
COD_ADDED = []

# Frozen supplier article -> offer id exactly as imported into Pricecreator
# on 2026-09-15. Never change these ids: Rozetka links items by offer id.
_PC_IDS_PATH = os.path.join(os.path.dirname(__file__), "..", "references", "pricecreator_ids.json")
try:
    with open(_PC_IDS_PATH, encoding="utf-8") as _f:
        PRICECREATOR_IDS = json.load(_f)
except FileNotFoundError:
    PRICECREATOR_IDS = {}

# ---------------------------------------------------------------
# Config (from environment / GitHub Actions secrets)
# ---------------------------------------------------------------
PROM_FEED_URL = os.environ.get("PROM_FEED_URL", "")


def with_both_languages(url):
    """Prom exports name_ua/description_ua only when languages=ru,uk.
    A link copied with languages=ru (Nov 2026) silently put Russian text into
    the UA fields, so force both languages whatever the stored link says."""
    from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
    parts = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "languages"]
    q = [(k, v) for k, v in q if k != "html_description"]
    q.append(("languages", "ru,uk"))
    # Keep Prom's HTML formatting (paragraphs/lists); with 0 Prom glues the
    # lines together without spaces ("...КиевАминокислоты...").
    q.append(("html_description", "1"))
    return urlunsplit(parts._replace(query=urlencode(q, safe=",")))
SUPPLIER_FEED_URL = os.environ.get("SUPPLIER_FEED_URL", "")
OUTPUT_PATH = os.environ.get("OUTPUT_PATH", "feed/rozetka_feed.xml")
SHOP_NAME = os.environ.get("SHOP_NAME", "ProteinPlus")
SHOP_URL = os.environ.get("SHOP_URL", "https://proteinpro.prom.ua/")

# Manually sourced photos for specific articles confirmed absent from the
# supplier feed (found via web search on official brand sites). Add new
# entries here as they're found rather than leaving items on the
# unverified images.prom.ua fallback.
# Flavour-exact photos found per variant (Rozetka moderation 04.11.2026
# rejected ~400 items: supplier feed has one photo per product line, showing
# another flavour). Keys: supplier article, or "id<offer id>" for offers
# without one. Takes priority over everything else.
_PIC_PATH = os.path.join(os.path.dirname(__file__), "..", "references", "picture_overrides.json")
try:
    with open(_PIC_PATH, encoding="utf-8") as _f:
        FLAVOUR_PICTURES = json.load(_f)
except FileNotFoundError:
    FLAVOUR_PICTURES = {}

# 19.12.2026: fixes for products Rozetka moderation rejected on 20-21.11.2026
# (duplicate / extra photos, photo of another flavour, pack count, flavour or
# size in the description). Keyed by offer id; "pictures" replaces the offer's
# photo list, "description"/"description_ua" replace the cleaned Prom text.
_MOD_PATH = os.path.join(os.path.dirname(__file__), "..", "references", "moderation_fixes.json")
try:
    with open(_MOD_PATH, encoding="utf-8") as _f:
        MODERATION_FIXES = json.load(_f)
except FileNotFoundError:
    MODERATION_FIXES = {}

# Lowest price of the same product on Rozetka (snapshot, see the file's _note).
# When our margin price is more than 5% under it, we raise to ~1.5% under it.
_MKT_PATH = os.path.join(os.path.dirname(__file__), "..", "references", "market_prices.json")
try:
    with open(_MKT_PATH, encoding="utf-8") as _f:
        MARKET_PRICES = json.load(_f).get("prices", {})
except FileNotFoundError:
    MARKET_PRICES = {}
MARKET_GAP = 0.05      # only act when we're this much cheaper than market
MARKET_UNDERCUT = 0.015  # then sit this far under the cheapest competitor

RAW_IMAGES_BASE = "https://raw.githubusercontent.com/sanctum1488zh/rozetka/main/images/"
_IMG_DIR = os.path.join(os.path.dirname(__file__), "..", "images")


def mirrored(url):
    """Self-hosted copy of a hand-picked photo (see mirror_images.py)."""
    import hashlib
    name = hashlib.sha1(url.encode()).hexdigest()[:16]
    try:
        for f in os.listdir(_IMG_DIR):
            if f.split(".")[0] == name:
                return RAW_IMAGES_BASE + f
    except FileNotFoundError:
        pass
    return url


MANUAL_PICTURE_OVERRIDES = {
    '23719-06': 'https://ostrovit.com/hpeciai/089b15a36fad960e5c9ae106ce252372/eng_pl_OstroVit-Creatine-Monohydrate-1000-g-26790_3.png',  # OstroVit Creatine Monohydrate 1kg cola
    '19467-01': 'https://www.gosupps.com/media/catalog/product/6/1/61yil6qQwDL.jpg',  # Blender Bottle Classic 600ml red
    '20813-01': 'https://amixstore.com/cdn/shop/files/AX_Xfat_60ml_5c1d9ea7-3379-4726-8ebc-2bcc7c9c4dc9.png',  # AMIX X-Fat shot 60ml fruity
    '24065-04': 'https://sporternutrition.com/image/cache/catalog/prod/bcaa_cherry2-1400x1000.png',  # Sporter BCAA Instant 300g grapefruit (generic line photo, flavor label not confirmed)
    '23291-01': 'https://www.fruitfulyield.com/media/catalog/product/cache/fc2a32dea7220c8701f102b3bcaf4544/n/a/natures_plus_calcium_1.jpg',  # Natures Plus Animal Parade Calcium vanilla sundae 90 tabs
    '18610-01': 'https://mst-nutrition.de/cdn/shop/files/zinc-25-citrate-1.jpg',  # MST Zinc 25 Citrate 100 vcaps
}

# 27.11.2026: owner approved raising these 344 SKUs to a 500 UAH floor
# promo_price to escape Rozetka's top 27% commission bracket (sub-500
# bracket). List is curated (excludes accessories, bars, meal-replacers,
# and single-serving formats like shots/sachets/gels/sticks/cookies/mini
# packs/RTD cans) -- do not auto-regenerate from a bracket scan without
# the same exclusions re-applied and owner re-approval.
# 27.12.2026: owner - Rozetka sells at <price> (promo_price is ignored), so
# the 500 UAH floor applies to the SALE price (<price>), which is what the
# commission bracket is based on (23.76% from 500 UAH). It covers the
# November list below AND, by rule, every BADY product except samples /
# single servings, bars, accessories and meal replacers (jams, pastes,
# syrups). New products are covered automatically.
SALE_FLOOR = 500
# 27.12.2026 (owner): cheap offers (sale price below 122 UAH) get the cash-on-
# delivery transfer fee (20 UAH + 2%) added to the sale price, so a single
# cheap item paid on delivery does not lose money.
COD_ADD_BELOW = 122
AUTO_FLOOR_SKIP_CATS = {"4653703"}   # meal replacers
AUTO_FLOOR_SKIP_RE = re.compile(
    r"батончик|\bbar\b|\bbars\b|печень|печив|cookie|вафл|"
    r"пробник|sample|тестер|tester|саше|пакетик|стик|stick|шот|\bshot|гель|\bgel\b|"
    r"напит|drink|\brtd\b|мини|\bmini\b|порци|порці|"
    r"шейкер|shaker|бутыл|пляшк|bottle|контейнер|таблетниц|"
    r"(?<![\d.,])\d{1,2}(?:[.,]\d+)? ?(?:г|g|мл|ml)\b|\b1 ?(?:шт|таб|капс|caps|tab)",
    re.I)


def sale_floor_applies(final_id, name, category_id):
    if final_id in PRICE_FLOOR_OVERRIDES:
        return True
    return (category_id in BADY_CATS and category_id not in AUTO_FLOOR_SKIP_CATS
            and not AUTO_FLOOR_SKIP_RE.search(name or ""))


PRICE_FLOOR_OVERRIDES = {
    "000032380": 500,
    "000032385": 500,
    "000032386": 500,
    "000032413": 500,
    "000034245": 500,
    "000034621": 500,
    "0209001": 500,
    "0546601": 500,
    "0587801": 500,
    "0605501": 500,
    "0674901": 500,
    "0716001": 500,
    "0738101": 500,
    "0798901": 500,
    "0914901": 500,
    "1001801": 500,
    "1001804": 500,
    "1001805": 500,
    "1001810": 500,
    "1009501": 500,
    "1018601": 500,
    "1018801": 500,
    "1062301": 500,
    "1064001": 500,
    "1090601": 500,
    "1098801": 500,
    "1128901": 500,
    "1158401": 500,
    "1177201": 500,
    "1874801": 500,
    "1878701": 500,
    "1891901": 500,
    "1909801": 500,
    "1932101": 500,
    "1939301": 500,
    "1952001": 500,
    "1953301": 500,
    "2028101": 500,
    "2080201": 500,
    "2110201": 500,
    "2147401": 500,
    "2182101": 500,
    "2225001": 500,
    "2233701": 500,
    "2234901": 500,
    "2236901": 500,
    "2241501": 500,
    "2250601": 500,
    "2268001": 500,
    "2305501": 500,
    "2322301": 500,
    "2344901": 500,
    "2351101": 500,
    "2364901": 500,
    "2373401": 500,
    "2385401": 500,
    "2391001": 500,
    "2400001": 500,
    "2417601": 500,
    "2417701": 500,
    "2425901": 500,
    "2429701": 500,
    "2437501": 500,
    "2441701": 500,
    "2441801": 500,
    "2442501": 500,
    "2454301": 500,
    "2455701": 500,
    "2480501": 500,
    "2480601": 500,
    "3160950404": 500,
    "3160950406": 500,
    "3160950407": 500,
    "3160950444": 500,
    "3160950495": 500,
    "3160950498": 500,
    "3167792636": 500,
    "3167850985": 500,
    "3169868836": 500,
    "3169868853": 500,
    "3169868855": 500,
    "3169868896": 500,
    "3169868921": 500,
    "3169868951": 500,
    "3169868980": 500,
    "3169868991": 500,
    "3169868992": 500,
    "3169869017": 500,
    "3169869023": 500,
    "3169869029": 500,
    "3169869043": 500,
    "3169869072": 500,
    "3169869337": 500,
    "3169869348": 500,
    "3169869353": 500,
    "3169869370": 500,
    "3169869467": 500,
    "3169869509": 500,
    "3169869516": 500,
    "3169869534": 500,
    "3169869550": 500,
    "3169869559": 500,
    "3169869573": 500,
    "3169869575": 500,
    "3169869860": 500,
    "3169869870": 500,
    "3169869877": 500,
    "3169869881": 500,
    "3169869888": 500,
    "3169869904": 500,
    "3169869941": 500,
    "3169869943": 500,
    "3169869983": 500,
    "3169870008": 500,
    "3169870009": 500,
    "3169870018": 500,
    "3169870028": 500,
    "3169870031": 500,
    "3169870048": 500,
    "3174676382": 500,
    "3174676388": 500,
    "3175738410": 500,
    "3175738425": 500,
    "3176911687": 500,
    "3176911698": 500,
    "3177008902": 500,
    "3182049930": 500,
    "3182049941": 500,
    "3182049949": 500,
    "3182049980": 500,
    "3182049982": 500,
    "3182049996": 500,
    "3182049998": 500,
    "3182050002": 500,
    "3182050005": 500,
    "3182050006": 500,
    "3182050025": 500,
    "3182050033": 500,
    "3182050042": 500,
    "3182050049": 500,
    "3182050055": 500,
    "3182050058": 500,
    "3182050065": 500,
    "3182050066": 500,
    "3182050069": 500,
    "3182050075": 500,
    "3182050079": 500,
    "3182050084": 500,
    "3182050088": 500,
    "3182050093": 500,
    "3182050096": 500,
    "3182050100": 500,
    "3182050107": 500,
    "3182050112": 500,
    "3182050114": 500,
    "3182050118": 500,
    "3182050139": 500,
    "3182050142": 500,
    "3182050153": 500,
    "3182050169": 500,
    "3182050175": 500,
    "3182050179": 500,
    "3182050730": 500,
    "3182050734": 500,
    "3182050743": 500,
    "3182050753": 500,
    "3182050768": 500,
    "3182050772": 500,
    "3182050791": 500,
    "3182050793": 500,
    "3182050797": 500,
    "3182050808": 500,
    "3182050824": 500,
    "3182050827": 500,
    "3182050830": 500,
    "3182050839": 500,
    "3182050845": 500,
    "3182050860": 500,
    "3182050862": 500,
    "3182050870": 500,
    "3182050874": 500,
    "3182050890": 500,
    "3182050899": 500,
    "3182050905": 500,
    "3182050907": 500,
    "3182050910": 500,
    "3182050914": 500,
    "3182050915": 500,
    "3182050916": 500,
    "3182050917": 500,
    "3182050925": 500,
    "3182050930": 500,
    "3182050950": 500,
    "3182050953": 500,
    "3182050955": 500,
    "3182050959": 500,
    "3182050961": 500,
    "3182051414": 500,
    "3182051417": 500,
    "3182051422": 500,
    "3182051426": 500,
    "3182051429": 500,
    "3182051436": 500,
    "3182051440": 500,
    "3182051446": 500,
    "3182051447": 500,
    "3182051449": 500,
    "3182051454": 500,
    "3182051455": 500,
    "3182217154": 500,
    "3182217163": 500,
    "3182217213": 500,
    "3182217214": 500,
    "3182217216": 500,
    "3182218521": 500,
    "3182245239": 500,
    "3182245296": 500,
    "3182245304": 500,
    "3182245309": 500,
    "3182245328": 500,
    "3182245356": 500,
    "3182245359": 500,
    "3182245385": 500,
    "3182321705": 500,
    "3182321713": 500,
    "3182321718": 500,
    "3182321727": 500,
    "3182321736": 500,
    "3182321741": 500,
    "3182321751": 500,
    "3182321752": 500,
    "3182839149": 500,
    "3191950781": 500,
    "3200909148": 500,
    "3230671167": 500,
    "3230671168": 500,
    "3230675330": 500,
    "3230675685": 500,
    "3230675687": 500,
    "3235097266": 500,
    "3235097267": 500,
    "3235097276": 500,
    "3235097278": 500,
    "3235097279": 500,
    "3235097280": 500,
    "3235097281": 500,
    "3235097284": 500,
    "3235097285": 500,
    "3235097289": 500,
    "3235097290": 500,
    "3235097294": 500,
    "3235097296": 500,
    "3235097298": 500,
    "3235097299": 500,
    "3235097302": 500,
    "3235097303": 500,
    "3235097306": 500,
    "3235097311": 500,
    "3235097312": 500,
    "3235097315": 500,
    "3235097319": 500,
    "3235097326": 500,
    "3235097327": 500,
    "3235097330": 500,
    "3235097338": 500,
    "3235097339": 500,
    "3235097340": 500,
    "3235097358": 500,
    "3235097359": 500,
    "3235097360": 500,
    "3235097361": 500,
    "3235097363": 500,
    "3235097364": 500,
    "3235097365": 500,
    "3235097366": 500,
    "3235097367": 500,
    "3235097370": 500,
    "3235097371": 500,
    "3235097372": 500,
    "3235097373": 500,
    "3235097374": 500,
    "3235097375": 500,
    "3235097378": 500,
    "3235097379": 500,
    "3235097380": 500,
    "3235097381": 500,
    "3235097382": 500,
    "3235097383": 500,
    "3235097393": 500,
    "3235097394": 500,
    "3235097398": 500,
    "3235097404": 500,
    "3238779361": 500,
    "3242448579": 500,
    "3242448588": 500,
    "3242448626": 500,
    "3242448627": 500,
    "3242448628": 500,
    "3242448630": 500,
    "3242448638": 500,
    "3242448645": 500,
    "3242448648": 500,
    "3242448652": 500,
    "3242448654": 500,
    "3242448657": 500,
    "3242448658": 500,
    "3242448660": 500,
    "3242448662": 500,
    "3242448666": 500,
    "3242448668": 500,
    "3242448670": 500,
    "3242448675": 500,
    "3242448683": 500,
    "3242448684": 500,
    "3242448685": 500,
    "3242448689": 500,
    "3242448701": 500,
    "3242448702": 500,
    "3247195381": 500,
    "3252452154": 500,
    "3254209453": 500,
    "3260548429": 500,
    "3260548454": 500,
    "3263418127": 500,
    "3265942504": 500,
    "3266017684": 500,
    "3269877311": 500,
    "3269877312": 500,
    "3269877323": 500,
    "3269877327": 500,
    "3269877328": 500,
    "3269877329": 500,
    "3269877330": 500,
    "3269877331": 500,
    "3269877332": 500,
    "3277279238": 500,
    "3277279239": 500,
    "3277279240": 500,
    "3277279241": 500,
    "3277279251": 500,
    "3277279261": 500,
    "3277279262": 500,
    "3277279263": 500,
    "3277279267": 500,
    # 17.12.2026: owner approved raising these 26 meal-replacers (priced near
    # the Rozetka market at 500 UAH; checked against competitors 17.12).
    "3183770766": 500,  # 18122-01
    "3183770767": 500,  # 18122-02
    "3183770804": 500,  # 18122-04
    "3183770807": 500,  # 18122-06
    "3183770808": 500,  # 18122-08
    "3183770817": 500,  # 18122-10
    "3194670501": 500,  # 18122-03
    "3194670502": 500,  # 18122-09
    "3194670503": 500,  # 18122-05
    "3183770770": 500,  # 20087-01
    "3183770803": 500,  # 20085-01
    "3183770775": 500,  # 18077-01
    "3183770785": 500,  # 18076-01
    "3183770788": 500,  # 18040-01
    "3183770806": 500,  # 20433-01
    "3183770816": 500,  # 21376-01
    "3242448608": 500,  # 20437-01
    "1818201": 500,  # 18182-01
    "3183770797": 500,  # 18182-02
    "1818203": 500,  # 18182-03
    "2454601": 500,  # 24546-01
    "3236065138": 500,  # 24829-01
    "3277279266": 500,  # 18198-01
    "3235097242": 500,  # 09403-01
    "3235097243": 500,  # 10108-01
    "3235097384": 500,  # 18049-01
}

TARGET_MARGIN = 0.07  # 21.11.2026: owner chose 7% (was 5%)

# 16.12.2026: owner asked to raise all Rozetka prices by 0.2% (RozetkaPay
# fee goes from 1.5% to 1.7% on 18.12.2026). Applied last, after margin,
# RRP floor, market cap and PRICE_FLOOR_OVERRIDES; rounded up to 1 UAH.
PRICE_UPLIFT = 0.002
# 27.12.2026: owner's order - stimulating discount test. For protein (273294)
# and joint products the feed adds <price_old> = price / 0.70 (-30%);
# <price> (what the buyer pays on Rozetka) and margin are unchanged. The test ends
# by itself after STIM_UNTIL (old -16% comes back).
STIM_DIVISOR = 0.70
STIM_UNTIL = "2027-01-10"
STIM_CATEGORIES = {"273294"}
STIM_NAME_RE = re.compile(r"хондро|глюкозамин|глюкозамін|суглоб|сустав|коллаген|колаген|collagen", re.I)


def is_stim(name, category_id):
    if datetime.now().strftime("%Y-%m-%d") > STIM_UNTIL:
        return False
    return category_id in STIM_CATEGORIES or bool(STIM_NAME_RE.search(name or ""))
K_PROM = (1 + TARGET_MARGIN) / ((1 - 0.16) * (1 - 0.1889))  # for back-solving implied cost from a Prom price

# ---------------------------------------------------------------
# Rozetka's real commission brackets (already VAT-inclusive), from
# the seller's official tariff sheet. Confirmed 2026-09-13. Re-verify
# periodically - Rozetka can change these without much notice.
# ---------------------------------------------------------------
BADY_BRACKETS = [(0, 499, 0.27), (500, 999, 0.2376), (1000, 1999, 0.1944),
                 (2000, 3999, 0.1404), (4000, 5999, 0.108), (6000, 10**9, 0.0864)]
ACC_BRACKETS = [(0, 999, 0.27), (1000, 2999, 0.1944), (3000, 9999, 0.1296), (10000, 10**9, 0.0756)]
FIT_BRACKETS = [(0, 1999, 0.2268), (2000, 4999, 0.1944), (5000, 9999, 0.1296), (10000, 10**9, 0.0756)]

# ---------------------------------------------------------------
# Category mapping: Prom category name (as it appears in the seller's
# own Prom YML <categories> block) -> Rozetka leaf category id.
# Extend this dict whenever a new Prom category needs a home.
# ---------------------------------------------------------------
DIRECT_CATEGORY_MAP = {
    "Креатин": "273293",
    "Протеины": "273294",
    "Протеиновые, энергетические батончики, зерновые мюсли": "273294",
    "Жиросжигатели": "273296",
    "Гейнеры": "273297",
    "Витамины и Минералы": "274789",
    "Аминокислоты": "273295",
    "Bcaa": "273295",
    "Энергетики и изотоники": "299356",
    "No, предтренировочники": "341460",
    "Для повышение тестостерона": "4653731",
    "Заменители питания": "4653703",
    # Intentionally NOT mapped (confirmed with seller 2026-09-15):
    # "Уценка спортивного питания", "Спортивное питание на развес",
    # "Hi-tech pharma", "Cla - конъюгированная линолевая к-та",
    # "Глютамин", "Препараты для суставов и связок", "Карбо (углеводы)",
    # "Постренировочные комплексы и специальные препараты" - seller
    # confirmed these 6 categories are not needed at all (likely empty
    # shell categories with 0 real products; no offer using their
    # categoryIds was found in the portion of the live feed that could
    # be inspected).
    # "Американские PURCHASEPEPTIDES", "Zhengzhou Pharmaceutical Co Ltd",
    #   "Пептиды (инъекционная форма)", "Фактор роста" - injectable
    #   peptides/research chemicals, seller does not sell these on
    #   Rozetka at all (likely separate regulatory requirements from
    #   ordinary dietary supplements). Do not add without an explicit
    #   decision to do so.
}
BADY_CATS = {"273293", "273294", "273295", "273296", "273297", "274390", "274789",
             "299356", "341460", "4653703", "4653717", "4653724", "4653731"}
ACCESSORY_CATS = {"4624914", "4627638", "4653745", "4653773", "4656294",
                   "4669267", "4669333", "4669351", "4670126"}
FITNESS_CATS = {"159461"}

ROZETKA_CATEGORY_NAMES = {
    "273293": "Креатин", "273294": "Протеїн", "273295": "Амінокислоти",
    "273296": "Жироспалювачі", "273297": "Гейнери", "274390": "Натуральні добавки і екстракти",
    "274789": "Вітаміни та мінерали", "299356": "Ізотоніки", "341460": "Передтренувальні комплекси",
    "4653703": "Замінники харчування", "4653717": "Риб'ячий жир та омега",
    "4653724": "Пробіотики та пребіотики", "4653731": "Стимулятори тестостерону",
    "4624914": "Пояси та рукавички", "4627638": "Термоси", "4653745": "Пляшки для води",
    "4653773": "Таблетниці", "4656294": "Спортивні шейкери", "4669267": "Еспандери",
    "4669333": "Лямки, гачки, накладки", "4669351": "Спортивна магнезія", "4670126": "Бинти",
    "159461": "Йога",
}


def classify_active_longevity(name):
    n = name.lower()
    if re.search(r"омега|omega|рыбий жир|риб.ячий жир|fish oil", n):
        return "4653717"
    if re.search(r"пробиотик|пробіотик|prebiot|пребиотик|пребіотик|lactobac|bifidobac", n):
        return "4653724"
    if re.search(r"витамин|вітамін|vitamin|мультивитамин|мультивітамін|цинк|zinc|магни|магні|"
                 r"кальций|кальцій|calcium|железо|залізо|iron\b", n):
        return "274789"
    return "274390"


def classify_accessory(name):
    n = name.lower()
    if re.search(r"бутыл|пляшк|gallon|галлон", n):
        return "4653745"
    if re.search(r"шейкер|shaker", n):
        return "4656294"
    if re.search(r"рукавич|перчат|glove|пояс тяжелоатлет|belt\b", n):
        return "4624914"
    if re.search(r"бинт", n):
        return "4670126"
    if re.search(r"лямк|гачк|hook|манжет|тяга для шеи|петл[іи] береш", n):
        return "4669333"
    if re.search(r"магнези|магнезі|chalk", n):
        return "4669351"
    if re.search(r"эспандер|еспандер|резинка для фитнеса|power band|loop band|fitness band", n):
        return "4669267"
    if re.search(r"таблетниц|pillbox|pill box", n):
        return "4653773"
    if re.search(r"термофляг|термос|thermo|food storage|контейнер для еды", n):
        return "4627638"
    if re.search(r"йога|yoga|массажный мяч|массажный ролик|коврик|чехол для коврика", n):
        return "159461"
    return None


def assign_rozetka_category(prom_category_name, product_name):
    # Stop list: like the supplier's "Уцінка", these never go to Rozetka.
    # CBD needs per-SKU documents (Rozetka category manager, 16.10.2026).
    if re.search(r"\bCBD\b", product_name or "", re.I):
        return None
    if prom_category_name in DIRECT_CATEGORY_MAP:
        return DIRECT_CATEGORY_MAP[prom_category_name]
    if "долголет" in prom_category_name.lower():
        return classify_active_longevity(product_name)
    if "аксессуар" in prom_category_name.lower() or "перчат" in prom_category_name.lower():
        return classify_accessory(product_name)
    return None


# ---------------------------------------------------------------
# Characteristic inference (real Rozetka filter values where we've
# verified them; generic fallbacks otherwise)
# ---------------------------------------------------------------
FORM_PATTERNS = [
    (re.compile(r"жевательн|жувальн", re.I), "Жувальні таблетки"),
    (re.compile(r"шипуч", re.I), "Шипучі таблетки"),
    (re.compile(r"капсул", re.I), "Капсули"),
    (re.compile(r"таблет", re.I), "Таблетки"),
    (re.compile(r"\bshot\b|гель|\bмл\b|\bл\b(?!\w)", re.I), "Рідина"),
    (re.compile(r"батончик", re.I), "Батончик"),
    (re.compile(r"порошок|\bг\b|\bкг\b", re.I), "Порошок"),
]
CREATINE_TYPE_PATTERNS = [
    (re.compile(r"гидрохлорид|гідрохлорид|\bHCL\b|\bHCl\b", re.I), "Креатин гідрохлорид"),
    (re.compile(r"малат|\bTCM\b|tri.?creatine", re.I), "Трикреатинмалат"),
    (re.compile(r"ph.?x|буфериз|kre.?alkalyn", re.I), "Буферний креатин"),
    (re.compile(r"комплекс|kick|xplode|crea.?bomb|crea.?zero|effervescent|sport\b|creaport|gummies|chews", re.I), "Креатинова матриця"),
    (re.compile(r"моногидрат|моногідрат|monohydrate|creapure", re.I), "Креатин моногідрат"),
]
PROTEIN_TYPE_PATTERNS = [
    (re.compile(r"мицелляр|міцелярн|micellar", re.I), "Міцелярний казеїн"),
    (re.compile(r"казеин|казеїн|casein", re.I), "Казеїновий"),
    (re.compile(r"соев|соєв|\bsoy\b", re.I), "Соєвий"),
    (re.compile(r"яичн|яєчн|\begg\b", re.I), "Яєчний"),
    (re.compile(r"говяж|яловичий|\bbeef\b", re.I), "Яловичий"),
    (re.compile(r"горохов|\bpea\b", re.I), "Гороховий"),
    (re.compile(r"рисов|\brice\b", re.I), "Рисовий"),
    (re.compile(r"конопл|hemp", re.I), "Конопляний"),
    (re.compile(r"сывороточ|сироватков|\bwhey\b", re.I), "Сироватковий"),
]
PROTEIN_PURITY_PATTERNS = [
    (re.compile(r"гидролизат|гідролізат|hydrolysate|hydrolyzed", re.I), "Гідролізат"),
    (re.compile(r"изолят|ізолят|isolate", re.I), "Ізолят"),
    (re.compile(r"концентрат|concentrate", re.I), "Концентрат"),
    (re.compile(r"комплекс|matrix|power|blend|combo", re.I), "Комбінована"),
]
PROTEIN_ORIGIN_ANIMAL = re.compile(
    r"сывороточ|сироватков|whey|казеин|казеїн|casein|говяж|яловичий|beef|яичн|яєчн|egg", re.I)
PROTEIN_ORIGIN_PLANT = re.compile(
    r"веган|vegan|соев|соєв|soy|горохов|pea|рисов|rice|конопл|hemp", re.I)
GAINER_TYPE_PATTERNS = [
    (re.compile(r"carbo|waxy|dextrin|instant oats|овсянк", re.I), "Високовуглеводні гейнери"),
]
FATBURNER_TYPE_PATTERNS = [
    (re.compile(r"l-carnitine|л-карнитин|карнітин", re.I), "L-карнітин"),
    (re.compile(r"\bcla\b|конъюгирован|кон'югован", re.I), "Кон'югована лінолева кислота"),
    (re.compile(r"термоген|thermogenic|caffeine.*fat|fat.*burn", re.I), "Термогеніки"),
    (re.compile(r"диуретик|діуретик|diuretic|water\s?loss", re.I), "Діуретики"),
]
MAGNESIA_FORM_PATTERNS = [
    (re.compile(r"брикет|block", re.I), "Брикети"),
    (re.compile(r"жидк|рідк|liquid", re.I), "Рідка"),
    (re.compile(r"шар|ball|куля", re.I), "Куля"),
    (re.compile(r"гель|gel", re.I), "Гель"),
    (re.compile(r"порошок|рассыпн|розсипн|powder", re.I), "Порошок"),
]
EXPANDER_TYPE_PATTERNS = [
    (re.compile(r"резинка для фитнеса|фітнес.?гумка|power band|loop band|fitness band|resistance band", re.I), "Стрічкові"),
    (re.compile(r"кистевой эспандер|кистьовий еспандер|hand grip|силикон|силікон", re.I), "Гелеві"),
    (re.compile(r"пружин|spring", re.I), "Пружинні"),
    (re.compile(r"трубчаст|tube", re.I), "Трубчасті"),
]
FEMALE_RE = re.compile(r"жіноч|женск|for women|lady|femme", re.I)

# Rozetka requires the name to start with the product TYPE, not the brand
# (name formula: Тип товару + Бренд + Модель + ...). Some Prom listings in
# these categories start directly with a Latin brand/model name instead -
# flagged by a Rozetka consultant reviewing an actual import (2026-09-15).
# Fix: prepend a category type word whenever the name doesn't already start
# with a Cyrillic word (a decent proxy for "already has a type descriptor",
# since a real type noun in this catalog is always Cyrillic).
NAME_TYPE_PREFIX = {
    "273296": ("Жиросжигатель", "Жироспалювач"),      # Жироспалювачі
    "4653731": ("Стимулятор тестостерона", "Стимулятор тестостерону"),  # Стимулятори тестостерону
}
STARTS_CYRILLIC_RE = re.compile(r"^[А-Яа-яІіЇїЄєҐґ]")


# Rozetka-модератор 26.11: сокращения «предтрен/передтренік» в названии не допускаются
ABBR_FIX = [
    (re.compile(r"\bПредтрен(ик)?\b"), "Предтренировочный комплекс"),
    (re.compile(r"\bпредтрен(ик)?\b"), "предтренировочный комплекс"),
    (re.compile(r"\bПередтрен(ік)?\b"), "Передтренувальний комплекс"),
    (re.compile(r"\bпередтрен(ік)?\b"), "передтренувальний комплекс"),
]


def fix_abbr(s):
    for rx, rep in ABBR_FIX:
        s = rx.sub(rep, s)
    return s


def apply_name_type_prefix(name, name_ua, category_id):
    name, name_ua = fix_abbr(name), fix_abbr(name_ua)
    prefix = NAME_TYPE_PREFIX.get(category_id)
    if not prefix or STARTS_CYRILLIC_RE.match(name):
        return name, name_ua
    ru_prefix, ua_prefix = prefix
    new_name = f"{ru_prefix} {name}" if not name.lower().startswith(ru_prefix.lower()) else name
    new_name_ua = f"{ua_prefix} {name_ua}" if not name_ua.lower().startswith(ua_prefix.lower()) else name_ua
    return new_name, new_name_ua
COLOR_WORDS = {
    "black": "Чорний", "white": "Білий", "red": "Червоний", "blue": "Синій",
    "green": "Зелений", "yellow": "Жовтий", "grey": "Сірий", "gray": "Сірий",
    "pink": "Рожевий", "purple": "Фіолетовий", "orange": "Помаранчевий",
    "camo": "Камуфляж", "navy": "Темно-синій", "beige": "Бежевий",
    "brown": "Коричневий", "silver": "Срібний", "gold": "Золотий", "turquoise": "Бірюзовий",
    "черный": "Чорний", "белый": "Білий", "красный": "Червоний", "синий": "Синій",
    "зеленый": "Зелений", "желтый": "Жовтий", "серый": "Сірий", "розовый": "Рожевий",
}
SIZE_RE = re.compile(r"\b(XXXL|XXL|XL|XS|S|M|L)\b")


def extract_color(name):
    for t in re.findall(r"[A-Za-zА-Яа-яІіЇїЄєҐґ']+", name):
        if t.lower() in COLOR_WORDS:
            return COLOR_WORDS[t.lower()]
    return None


def extract_size(name):
    m = SIZE_RE.search(name)
    return m.group(1) if m else None


def match_first(patterns, name):
    for pat, val in patterns:
        if pat.search(name):
            return val
    return None


def build_params(name, category_id, prom_params):
    """prom_params: list of (name, value) already present on the Prom offer."""
    params = list(prom_params)
    names_lower = {p[0].lower() for p in params}

    if category_id == "273293":
        t = match_first(CREATINE_TYPE_PATTERNS, name)
        if t and "тип" not in names_lower:
            params.append(("Тип", t))
            names_lower.add("тип")

    if category_id == "273294":
        pt = match_first(PROTEIN_TYPE_PATTERNS, name)
        if pt and "вид білка" not in names_lower:
            params.append(("Вид білка", pt))
            names_lower.add("вид білка")
        pp = match_first(PROTEIN_PURITY_PATTERNS, name)
        if pp and "ступінь очищення" not in names_lower:
            params.append(("Ступінь очищення", pp))
            names_lower.add("ступінь очищення")
        if "різновид за походженням" not in names_lower:
            if PROTEIN_ORIGIN_ANIMAL.search(name):
                params.append(("Різновид за походженням", "Тваринний"))
                names_lower.add("різновид за походженням")
            elif PROTEIN_ORIGIN_PLANT.search(name):
                params.append(("Різновид за походженням", "Рослинний"))
                names_lower.add("різновид за походженням")

    if category_id == "273297":
        gt = match_first(GAINER_TYPE_PATTERNS, name)
        if gt and "тип" not in names_lower:
            params.append(("Тип", gt))
            names_lower.add("тип")

    if category_id == "273296":
        fb = match_first(FATBURNER_TYPE_PATTERNS, name)
        if fb and "різновид" not in names_lower:
            params.append(("Різновид", fb))
            names_lower.add("різновид")

    if category_id in BADY_CATS:
        form = match_first(FORM_PATTERNS, name)
        if form and "форма випуску" not in names_lower:
            params.append(("Форма випуску", form))
            names_lower.add("форма випуску")
        if "стать" not in names_lower:
            gender = "Жіночий" if FEMALE_RE.search(name) else "Чоловічий, Жіночий"
            params.append(("Стать", gender))
            names_lower.add("стать")
        if "вікова група" not in names_lower:
            params.append(("Вікова група", "Від 18 років"))
            names_lower.add("вікова група")

    if category_id == "4669351":
        mf = match_first(MAGNESIA_FORM_PATTERNS, name)
        if mf and "форма випуску" not in names_lower:
            params.append(("Форма випуску", mf))
            names_lower.add("форма випуску")

    if category_id == "4669267":
        et = match_first(EXPANDER_TYPE_PATTERNS, name)
        if et and "тип" not in names_lower:
            params.append(("Тип", et))
            names_lower.add("тип")

    if category_id == "4653745" and "тип" not in names_lower:
        params.append(("Тип", "Спортивна пляшка"))
        names_lower.add("тип")

    if category_id == "4627638" and "тип" not in names_lower:
        if re.search(r"контейнер|food storage|для еды|для їжі", name, re.I):
            params.append(("Тип", "Термос для їжі"))
        else:
            params.append(("Тип", "Термос класичний"))
        names_lower.add("тип")

    if category_id in ACCESSORY_CATS or category_id in FITNESS_CATS:
        color = extract_color(name)
        if color and "колір" not in names_lower:
            params.append(("Колір", color))
            names_lower.add("колір")
        size = extract_size(name)
        if size and "розмір" not in names_lower:
            params.append(("Розмір", size))
            names_lower.add("розмір")

    if len(params) < 3 and "стан" not in names_lower:
        params.append(("Стан", "Новий"))

    return params


# ---------------------------------------------------------------
# Description cleaning (strip the Prom SEO boilerplate that violates
# Rozetka's "no delivery/payment/warranty info in description" rule)
# ---------------------------------------------------------------
DESC_CUT_RE = re.compile(r"\s*(Купити з доставкою|Купить с доставкой).*$", re.IGNORECASE | re.DOTALL)


# Rozetka moderation (Nov 2026, 380 items hidden: "прибрати доставку в
# описі"): no delivery / return / warranty promises anywhere in the text.
# Drop any sentence or list item that mentions them.
DESC_SERVICE_RE = re.compile(
    r"[^.!?<>]*(?:доставк|возврат|повернен|Нов(?:ой|ою|ая|а|ій) [ПпPp](?:очт|ошт)|гаранті|гаранти|оплат[аиуі] при)[^.!?<>]*[.!?]?",
    re.IGNORECASE)
# Rozetka stop-word ".com" (26.11, GymBeam): no website mentions in the text.
DESC_DOMAIN_RE = re.compile(r",?\s*(?:на|по данным|за даними|on)?\s*\b[\w-]+\.(?:com|net|org|com\.ua|ua|pl|de|eu)\b(?:\s*[—-]\s*[^<.;]*)?", re.IGNORECASE)
EMPTY_TAG_RE = re.compile(r"<(p|li|strong|b|em|span)>\s*</\1>", re.IGNORECASE)


def clean_description(text):
    if not text:
        return ""
    text = DESC_CUT_RE.sub("", text)
    text = DESC_SERVICE_RE.sub("", text)
    text = DESC_DOMAIN_RE.sub("", text)
    text = fix_abbr(text)
    for _ in range(3):
        text = EMPTY_TAG_RE.sub("", text)
    text = re.sub(r"<ul>\s*</ul>", "", text, flags=re.IGNORECASE)
    return text.strip()


# ---------------------------------------------------------------
# Pricing: back-solve an implied cost from the Prom price (using the
# Prom margin formula), then solve for the Rozetka price that clears
# 5% margin under Rozetka's *actual* progressive commission bracket
# (iterative, since the bracket depends on the price itself).
# ---------------------------------------------------------------
def get_brackets(category_id):
    if category_id in BADY_CATS:
        return BADY_BRACKETS
    if category_id in ACCESSORY_CATS:
        return ACC_BRACKETS
    if category_id in FITNESS_CATS:
        return FIT_BRACKETS
    return BADY_BRACKETS  # safest default if a category isn't classified yet


def rate_for(price, brackets):
    for lo, hi, rate in brackets:
        if lo <= price <= hi:
            return rate
    return brackets[-1][2]


def price_for_margin(cost, brackets):
    """Lowest price P with P*(1-rate(P)) >= cost*(1+TARGET_MARGIN).
    Checks every bracket instead of iterating, so a price can't oscillate
    across a bracket edge and end up under the margin."""
    need = cost * (1 + TARGET_MARGIN)
    best = None
    for lo, hi, rate in brackets:
        p = max(lo, math.ceil(need / (1 - rate)))
        if p <= hi and (best is None or p < best):
            best = p
    return best


def compute_prices(prom_price, rrp_uah, category_id, cost=None, market=None):
    """Returns (base_price, promo_price) both already >= supplier RRP as a safety floor.
    cost = supplier purchase price (vendorPrice). When known, the price is
    built from it; the Prom back-solve below is only a fallback (19.10.2026:
    the back-solve underestimated cost and ~2000 SKUs sold at a loss)."""
    if cost:
        promo_price = price_for_margin(cost, get_brackets(category_id))
        if rrp_uah:
            promo_price = max(promo_price, math.ceil(rrp_uah))
        if market and promo_price < market * (1 - MARKET_GAP):
            promo_price = max(promo_price, math.floor(market * (1 - MARKET_UNDERCUT)))
        return math.ceil(promo_price / 0.84), promo_price

    if prom_price is None:
        return None, None

    if rrp_uah:
        rrp_anchored = math.ceil(rrp_uah / (1 - 0.16))
        is_rrp_branch = abs(prom_price - rrp_anchored) <= max(2, 0.01 * rrp_anchored)
    else:
        is_rrp_branch = False

    if is_rrp_branch:
        assumed_cost = rrp_uah * (1 - 0.16) / K_PROM
    else:
        assumed_cost = prom_price / K_PROM

    brackets = get_brackets(category_id)
    price = assumed_cost * (1 + TARGET_MARGIN) / (1 - brackets[0][2])
    for _ in range(6):
        rate = rate_for(price, brackets)
        new_price = assumed_cost * (1 + TARGET_MARGIN) / (1 - rate)
        if abs(new_price - price) < 0.5:
            price = new_price
            break
        price = new_price
    promo_price = math.ceil(price)

    if rrp_uah:
        promo_price = max(promo_price, math.ceil(rrp_uah))

    base_price = math.ceil(promo_price / 0.84)
    return base_price, promo_price


# ---------------------------------------------------------------
# Feed I/O
# ---------------------------------------------------------------
def fetch_xml(url):
    req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(req, timeout=120) as resp:
        return resp.read()


def parse_supplier_feed(raw_bytes):
    """vendorCode -> {available, rrp_uah, picture, country}"""
    feed = {}
    context = etree.iterparse(io.BytesIO(raw_bytes), events=("end",), tag="offer")
    for _, elem in context:
        vc = elem.findtext("vendorCode")
        if vc:
            price = elem.findtext("price")
            vprice = (elem.findtext("vendorPrice") or "").strip()
            feed[vc] = {
                "available": elem.get("available") == "true",
                "rrp_uah": float(price) if price else None,
                "cost": float(vprice) if vprice and float(vprice) > 0 else None,
                "picture": elem.findtext("picture"),
                "country": elem.findtext("country"),
            }
        elem.clear()
    return feed


def s(v):
    return (v or "").strip()


def dedupe_names(offers):
    from collections import Counter
    counts = Counter(o["name"] for o in offers)
    for o in offers:
        if counts[o["name"]] > 1:
            tag = o["article"] or o["id"]
            o["name"] = f'{o["name"]} ({tag})'


def build_rozetka_feed(prom_offers, supplier_feed):
    root = etree.Element("yml_catalog", date=datetime.now().strftime("%Y-%m-%d %H:%M"))
    shop = etree.SubElement(root, "shop")
    etree.SubElement(shop, "name").text = SHOP_NAME
    etree.SubElement(shop, "company").text = SHOP_NAME
    etree.SubElement(shop, "url").text = SHOP_URL
    currencies = etree.SubElement(shop, "currencies")
    etree.SubElement(currencies, "currency", id="UAH", rate="1")

    categories_el = etree.SubElement(shop, "categories")
    for cat_id in sorted(set(o["category_id"] for o in prom_offers if o["category_id"])):
        etree.SubElement(categories_el, "category", id=cat_id).text = \
            ROZETKA_CATEGORY_NAMES.get(cat_id, cat_id)

    offers_el = etree.SubElement(shop, "offers")

    resolved = []
    for o in prom_offers:
        if not o["category_id"]:
            continue
        # o["article"] here is the Prom vendorCode (Код_товару-style in this
        # feed) - translate to the supplier's Ідентифікатор_товару before
        # looking it up in the supplier feed. Try a few formats since the
        # feed isn't perfectly consistent about zero-padding.
        # Primary: match via the offer's own `id` attribute (always present)
        # against Унікальний_ідентифікатор -> Ідентифікатор_товару.
        # Fallback: the older vendorCode-based lookup, for the rare offers
        # not covered by id_to_article (e.g. added after the xlsx export
        # this table was built from).
        raw_code = o["article"]
        supplier_article = (
            ID_TO_ARTICLE.get(o["id"])
            or CODE_TO_ARTICLE.get(raw_code)
            or CODE_TO_ARTICLE.get(raw_code.zfill(9))
            or CODE_TO_ARTICLE.get(str(int(raw_code)).zfill(9) if raw_code.isdigit() else "")
        )
        legacy_article = (
            CODE_TO_ARTICLE.get(raw_code)
            or CODE_TO_ARTICLE.get(raw_code.zfill(9))
            or CODE_TO_ARTICLE.get(str(int(raw_code)).zfill(9) if raw_code.isdigit() else "")
        )
        price_article = supplier_article or ID_TO_ARTICLE_EXTRA.get(o["id"])
        fe = supplier_feed.get(price_article) if price_article else None
        if not fe:
            UNMATCHED.append(o["id"])
        available = fe["available"] if fe else o["available"]
        # 20.11.2026: Prom photos are now the maintained source (the seller
        # updates them there), so they win over the supplier feed photo.
        # Manual overrides still come first; supplier photo is the fallback.
        prom_pics = o.get("pictures") or ([o["picture"]] if o["picture"] else [])
        if prom_pics:
            pictures = prom_pics
        elif MANUAL_PICTURE_OVERRIDES.get(supplier_article):
            # Brand-site photos; some hosts block Rozetka, so Prom wins.
            pictures = [MANUAL_PICTURE_OVERRIDES[supplier_article]]
        elif fe and fe.get("picture"):
            pictures = [fe["picture"]]
        else:
            pictures = []
        picture = pictures[0] if pictures else None
        country = (fe["country"] if fe and fe.get("country") else o["country"])
        rrp = fe["rrp_uah"] if fe else None
        base_price, promo_price = compute_prices(o["price"], rrp, o["category_id"],
                                                 cost=fe.get("cost") if fe else None,
                                                 market=MARKET_PRICES.get(price_article))
        if base_price is None or not picture:
            continue
        fixed_name, fixed_name_ua = apply_name_type_prefix(
            o["name"], o["name_ua"] or o["name"], o["category_id"])
        final_id = (PRICECREATOR_IDS.get(supplier_article or "")
                    or re.sub(r"[^A-Za-z0-9]", "", legacy_article or raw_code) or o["id"])
        if PRICE_UPLIFT:
            promo_price = math.ceil(round(promo_price * (1 + PRICE_UPLIFT), 6))
            base_price = math.ceil(promo_price / 0.84)
        if base_price < SALE_FLOOR and sale_floor_applies(final_id, o["name"], o["category_id"]):
            base_price = SALE_FLOOR
            promo_price = math.ceil(SALE_FLOOR * 0.84)
            FLOORED.append(final_id)
        # Rozetka sells at <price> (promo_price is ignored), so the test adds a
        # crossed-out <price_old> = price / 0.70 and leaves <price> as is.
        # 27.12.2026 (owner): like on Prom - every offer shows a crossed-out
        # <price_old> = price / 0.84 (-16%); test products -30% (STIM_DIVISOR).
        # <price> (what the buyer pays) is not changed by this.
        if base_price < COD_ADD_BELOW:
            base_price = base_price + int(20 + 0.02 * base_price)
            promo_price = math.ceil(base_price * 0.84)
            COD_ADDED.append(final_id)
        price_old = math.ceil(base_price / (STIM_DIVISOR if is_stim(o["name"], o["category_id"]) else 0.84))
        resolved.append({
            # Offer id must stay exactly as first imported into Pricecreator
            # (15.09): Pricecreator/Rozetka match items by offer id, so it is
            # derived WITHOUT ID_TO_ARTICLE (added 18.09), else ~3200 items
            # get new ids and turn into duplicates.
            "id": final_id,
            "article": supplier_article or raw_code,
            "name": fixed_name,
            "name_ua": fixed_name_ua,
            "vendor": o["vendor"] or "Без бренду",
            "available": available,
            "base_price": base_price,
            "promo_price": promo_price,
            "price_old": price_old,
            "picture": picture,
            "pictures": pictures,
            "country": country,
            "description": clean_description(o["description"]),
            "description_ua": clean_description(o["description_ua"]) or clean_description(o["description"]),
            "category_id": o["category_id"],
            "params": build_params(o["name"], o["category_id"], o["params"]),
        })

    dedupe_names(resolved)

    for r in resolved:
        flav = FLAVOUR_PICTURES.get(r["article"] or "") or FLAVOUR_PICTURES.get("id" + r["id"])
        if flav and mirrored(flav) != flav:
            # Flavour-exact photo, self-hosted copy only: hosts that refused
            # the mirror download also refuse Rozetka ("Фото не
            # завантажуються"), so such offers keep their Prom photos.
            # Extra Prom photos may show another flavour -> only this one.
            r["pictures"] = [mirrored(flav)]
        mod_pics = MODERATION_FIXES.get("pictures", {}).get(r["id"])
        if mod_pics:
            r["pictures"] = mod_pics
        if MODERATION_FIXES.get("description", {}).get(r["id"]):
            r["description"] = MODERATION_FIXES["description"][r["id"]]
        if MODERATION_FIXES.get("description_ua", {}).get(r["id"]):
            r["description_ua"] = MODERATION_FIXES["description_ua"][r["id"]]
        offer = etree.SubElement(offers_el, "offer", id=r["id"],
                                  available="true" if r["available"] else "false")
        etree.SubElement(offer, "price").text = str(r["base_price"])
        if r.get("price_old"):
            etree.SubElement(offer, "price_old").text = str(r["price_old"])
        etree.SubElement(offer, "promo_price").text = str(r["promo_price"])
        etree.SubElement(offer, "currencyId").text = "UAH"
        etree.SubElement(offer, "categoryId").text = r["category_id"]
        for pic in r["pictures"]:
            etree.SubElement(offer, "picture").text = pic
        etree.SubElement(offer, "vendor").text = r["vendor"]
        if r["article"]:
            etree.SubElement(offer, "article").text = r["article"]
        etree.SubElement(offer, "stock_quantity").text = "100" if r["available"] else "0"
        etree.SubElement(offer, "name").text = r["name"]
        etree.SubElement(offer, "name_ua").text = r["name_ua"]
        etree.SubElement(offer, "description").text = etree.CDATA(r["description"])
        etree.SubElement(offer, "description_ua").text = etree.CDATA(r["description_ua"])
        if r["country"]:
            etree.SubElement(offer, "param", name="Країна-виробник товару").text = r["country"]
        for pname, pval in r["params"]:
            etree.SubElement(offer, "param", name=pname).text = pval

    return root, len(resolved), len(prom_offers)


def parse_prom_feed(raw_bytes):
    """Standard Prom.ua YML export -> list of offer dicts."""
    root = etree.fromstring(raw_bytes)
    cat_names = {c.get("id"): c.text for c in root.findall(".//categories/category")}
    offers = []
    for o in root.findall(".//offers/offer"):
        cat_id = o.findtext("categoryId")
        prom_cat_name = cat_names.get(cat_id, "")
        name = s(o.findtext("name"))
        params = [(p.get("name"), s(p.text)) for p in o.findall("param") if p.get("name") and s(p.text)]
        price_text = o.findtext("price")
        offers.append({
            "id": o.get("id"),
            "article": s(o.findtext("vendorCode") or o.findtext("article")),
            "name": name,
            "name_ua": s(o.findtext("name_ua")),
            "vendor": s(o.findtext("vendor")),
            "price": float(price_text) if price_text else None,
            "available": o.get("available") == "true",
            "picture": s(o.findtext("picture")),
            "pictures": [s(x.text) for x in o.findall("picture") if s(x.text)][:15],
            "country": s(o.findtext("country_of_origin") or o.findtext("country")),
            "description": s(o.findtext("description")),
            "description_ua": s(o.findtext("description_ua")),
            "params": params,
            "category_id": assign_rozetka_category(prom_cat_name, name),
        })
    return offers


def main():
    if not PROM_FEED_URL:
        raise SystemExit("PROM_FEED_URL is not set (see README.md)")
    if not SUPPLIER_FEED_URL:
        raise SystemExit("SUPPLIER_FEED_URL is not set (see README.md)")

    print("Fetching Prom feed...")
    prom_offers = parse_prom_feed(fetch_xml(with_both_languages(PROM_FEED_URL)))
    print(f"  {len(prom_offers)} offers parsed")
    with_ua = sum(1 for o in prom_offers if o["name_ua"])
    if with_ua < 0.9 * len(prom_offers):
        # Guard: without UA texts every new offer would go to Rozetka with
        # Russian in the Ukrainian fields and fail moderation.
        raise SystemExit(f"Prom feed has name_ua for only {with_ua}/{len(prom_offers)} offers - "
                         "check PROM_FEED_URL (needs languages=ru,uk); feed NOT updated")

    print("Fetching supplier feed...")
    supplier_feed = parse_supplier_feed(fetch_xml(SUPPLIER_FEED_URL))
    print(f"  {len(supplier_feed)} supplier entries parsed")

    print("Building Rozetka feed...")
    root, n_written, n_total = build_rozetka_feed(prom_offers, supplier_feed)

    os.makedirs(os.path.dirname(OUTPUT_PATH), exist_ok=True)
    etree.ElementTree(root).write(OUTPUT_PATH, xml_declaration=True, encoding="UTF-8", pretty_print=True)
    print(f"Wrote {n_written}/{n_total} offers to {OUTPUT_PATH}")
    print(f"Sale floor {SALE_FLOOR} UAH applied to {len(FLOORED)} offers")
    print(f"COD fee added to {len(COD_ADDED)} offers cheaper than {COD_ADD_BELOW} UAH")
    if UNMATCHED:
        # Not fatal, but must be visible: these offers are priced from a cost
        # guessed from the Prom price, without the supplier RRP floor.
        print(f"WARNING: {len(UNMATCHED)} Prom offers not found in the supplier feed "
              f"(priced from the Prom price, no RRP floor). First ids: {', '.join(UNMATCHED[:20])}")


if __name__ == "__main__":
    main()
