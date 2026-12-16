import html, io, json, os, re, sys, textwrap, time, datetime as dt
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import requests
from PIL import Image, ImageDraw, ImageFont

FEED_URL = "https://www.lebensmittelwarnung.de/___LMW-Redaktion/RSSNewsfeed/Functions/RssFeeds/rssnewsfeed_Alle_DE.xml?nn=314268"
IG = "https://graph.facebook.com/v21.0"

MAX_POSTS_PER_RUN = 1          # normal mode: 1 per run (runs every 15 min) - account is under spam watch
NORMAL_PAUSE_SECONDS = 180     # normal mode: 3 min between posts
PHOTO_WAIT_HOURS = 6           # no photo found? retry for up to N hours before posting with placeholder
MAX_AGE_DAYS = 7               # normal mode only posts notices from the last N days
MAX_BACKFILL_PER_RUN = 25      # backfill mode (one run does the whole backfill)
BACKFILL_PAUSE_SECONDS = 300   # 5 min between backfill posts (faster triggered Instagram's spam block)

SEEN = Path("posted.json")         # IDs to skip in normal mode (incl. those marked by `init`)
PUBLISHED = Path("published.json") # IDs actually posted -> media IDs (prevents duplicates)
PAUSE = Path("pause.json")         # set when Instagram blocks publishing; runs skip posting until then
STORY_PAUSE = Path("story_pause.json")  # same, for Stories (Story-only mode while the feed is blocked)
STORIED = Path("storied.json")     # warnings already shown as Story (avoid repeating Stories)
PAUSE_HOURS = 48
IMG_DIR = Path("images")
UA = {"User-Agent": "Mozilla/5.0 (rueckruf-alarm bot)"}


# ---------------- state ----------------
def load(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def save(path, data):
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False, sort_keys=True), encoding="utf-8")


def backfill_n():
    return int(os.environ.get("BACKFILL") or 0)


# ---------------- data ----------------
def _clean(s):
    """HTML fragment -> plain text."""
    s = re.sub(r"<br\s*/?>", "\n", s or "")
    s = html.unescape(re.sub(r"<[^>]+>", "", s))
    return "\n".join(" ".join(line.split()) for line in s.splitlines()).strip()


def _field(desc, label):
    """Value after <b>Label...</b> up to the next <br/><b> in the RSS description."""
    m = re.search(rf"<b>\s*{label}[^<]*</b>(.*?)(?=<br\s*/?>\s*<b>|$)", desc, re.S | re.I)
    return _clean(m.group(1)) if m else ""


_FEED_CACHE = []


def fetch_warnings(rows=30):
    """Warnings from the official RSS feed of lebensmittelwarnung.de, newest first.
    (The bund.dev API stopped updating in Aug 2026.)"""
    if not _FEED_CACHE:
        r = None
        for attempt in range(4):   # the site sometimes drops connections for a while
            try:
                r = requests.get(FEED_URL, headers=UA, timeout=30)
                r.raise_for_status()
                break
            except requests.RequestException as e:
                print(f"  feed attempt {attempt + 1} failed: {e}")
                r = None
                time.sleep(10 * (attempt + 1))
        if r is None:
            print("lebensmittelwarnung.de not reachable right now - skipping this run, next run retries.")
            sys.exit(0)
        for it in ET.fromstring(r.content).findall("./channel/item"):
            link = (it.findtext("link") or "").strip()
            desc = it.findtext("description") or ""
            title = _clean(it.findtext("title"))
            states = _field(desc, "Betroffene Bundesl")
            _FEED_CACHE.append({
                "id": link.rstrip("/").split("/")[-2],   # folder name of the notice, stable + unique
                "title": title,
                "link": link,
                "publishedDate": int(parsedate_to_datetime(it.findtext("pubDate")).timestamp() * 1000),
                "warning": _field(desc, "Grund der Meldung"),
                "affectedStates": [s.strip() for s in re.split(r",|\n", states) if s.strip()],
                "product": {
                    "productName": title,
                    "manufacturer": _field(desc, "Hersteller"),
                    "imageUrls": [html.unescape(u) for u in re.findall(r'<img[^>]+src="([^"]+)"', desc)],
                },
            })
        _FEED_CACHE.sort(key=lambda w: w["publishedDate"], reverse=True)
    return _FEED_CACHE[:rows]


BACKFILL_STORIES = 3   # in backfill mode, also post Stories for the N newest warnings


def story_ids():
    """IDs that get a Story: all in normal mode (None), only the newest few in backfill mode."""
    n = backfill_n()
    if not n:
        return None
    newest = fetch_warnings(rows=max(n, 30))[:n]   # API returns newest first
    return {str(w["id"]) for w in newest[:BACKFILL_STORIES]}


def wants_story(w, ids):
    return ids is None or str(w["id"]) in ids


def feed_paused():
    p = load(PAUSE, {})
    return bool(p.get("until")) and dt.datetime.fromisoformat(p["until"]) > dt.datetime.now(dt.timezone.utc)


def candidates(limit=None):
    published = load(PUBLISHED, {})
    n = backfill_n()
    if n:
        ws = [w for w in fetch_warnings(rows=max(n, 30))[:n] if str(w["id"]) not in published]
        limit = MAX_BACKFILL_PER_RUN
    else:
        seen = set(load(SEEN, []))
        cutoff = (time.time() - MAX_AGE_DAYS * 86400) * 1000   # never auto-post old notices
        skip = seen | set(published) | (set(load(STORIED, {})) if feed_paused() else set())
        ws = [w for w in fetch_warnings() if str(w["id"]) not in skip and w["publishedDate"] >= cutoff]
        limit = MAX_POSTS_PER_RUN
    return sorted(ws, key=lambda w: w["publishedDate"])[:limit]


# ---------------- field helpers ----------------
def product(w):
    return w.get("product") or {}


def state_names(w):
    out = []
    for s in w.get("affectedStates") or []:
        out.append(s.get("name", "") if isinstance(s, dict) else str(s))
    return [x for x in out if x]


def published_date(w):
    return dt.datetime.fromtimestamp(w["publishedDate"] / 1000, ZoneInfo("Europe/Berlin")).strftime("%d.%m.%Y")


def find_image_urls(obj, key=""):
    """Collect all image URLs anywhere in the warning JSON."""
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            out += find_image_urls(v, k)
    elif isinstance(obj, list):
        for v in obj:
            out += find_image_urls(v, key)
    elif isinstance(obj, str) and obj.startswith("http"):
        if re.search(r"dummy|platzhalter|placeholder", obj, re.I):
            return out   # site's generic "no image" picture
        if "image" in key.lower() or "bild" in key.lower() or re.search(r"\.(jpe?g|png|webp)(\?|$)", obj, re.I):
            out.append(obj)
    return list(dict.fromkeys(out))


# ---------------- hashtags ----------------
TAG_RULES = [
    # hazards
    (r"salmonell", "#Salmonellen"),
    (r"listeri", "#Listerien"),
    (r"e\.\s?coli|stec|ehec", "#EColi"),
    (r"schimmel", "#Schimmel"),
    (r"fremdkörper|glassplitter|glasstück|metall|kunststoff|plastik", "#Fremdkörper"),
    (r"allergen|nicht deklariert|nicht gekennzeichnet|nicht angegeben", "#Allergie"),
    (r"gluten", "#Glutenfrei"),
    (r"erdnuss|haselnuss|mandel|cashew|walnuss|pistazie", "#Nussallergie"),
    (r"ethylenoxid", "#Ethylenoxid"),
    (r"pestizid|pflanzenschutz", "#Pestizide"),
    (r"aflatoxin|mykotoxin|ochratoxin", "#Mykotoxine"),
    (r"botulinum|clostridi", "#Botulismus"),
    # product groups
    (r"käse", "#Käse"),
    (r"wurst|salami|schinken|aufschnitt", "#Wurst"),
    (r"fleisch|hähnchen|geflügel|rind|schwein|hack", "#Fleisch"),
    (r"fisch|lachs|thunfisch|garnele|shrimp", "#Fisch"),
    (r"milch|joghurt|quark|sahne|butter", "#Milchprodukte"),
    (r"schokolade|praline|süßware|bonbon|keks|gebäck", "#Süßigkeiten"),
    (r"brot|brötchen|backware", "#Backwaren"),
    (r"nahrungsergänzung|kapsel|tablette", "#Nahrungsergänzungsmittel"),
    (r"baby|säugling|kleinkind", "#Babynahrung"),
    (r"saft|getränk|limonade|mineralwasser|bier|wein", "#Getränke"),
    (r"gewürz|pfeffer|paprika|curry|kurkuma|chili", "#Gewürze"),
    (r"obst|gemüse|salat|beere|tiefkühl", "#ObstUndGemüse"),
    (r"nudel|pasta|reis|mehl|müsli", "#Grundnahrungsmittel"),
    (r"vegan", "#Vegan"),
    (r"\bbio\b", "#Bio"),
    # retailers
    (r"\baldi\b", "#Aldi"), (r"\blidl\b", "#Lidl"), (r"\brewe\b", "#Rewe"),
    (r"\bedeka\b", "#Edeka"), (r"\bkaufland\b", "#Kaufland"), (r"\bpenny\b", "#Penny"),
    (r"\bnetto\b", "#Netto"), (r"\bnorma\b", "#Norma"), (r"\bglobus\b", "#Globus"),
    (r"\bdm\b", "#dm"), (r"\brossmann\b", "#Rossmann"),
]
BASE_TAGS = ["#Rückruf", "#Lebensmittelwarnung", "#Produktrückruf", "#Verbraucherschutz"]


def tagify(text):
    t = re.sub(r"\W", "", text.title())
    return f"#{t}" if len(t) >= 3 else None


def hashtags(w):
    p = product(w)
    text = " ".join(str(x) for x in [w.get("title"), p.get("productName"), p.get("manufacturer"),
                                     w.get("warning"), json.dumps(p, ensure_ascii=False)] if x).lower()
    tags = list(BASE_TAGS)
    tags += [tag for pattern, tag in TAG_RULES if re.search(pattern, text)]

    manu_words = manufacturer_short(w).split()
    if 0 < len(manu_words) <= 3 and (tag := tagify(" ".join(manu_words))):
        tags.append(tag)

    states = state_names(w)
    if 0 < len(states) < 16:
        tags += [t for s in states if (t := tagify(s))]
    elif len(states) >= 16:
        tags.append("#Bundesweit")

    return list(dict.fromkeys(tags))[:25]


# ---------------- images ----------------
def font(bold, size):
    return ImageFont.truetype(f"fonts/Roboto-{'Bold' if bold else 'Regular'}.ttf", size)


def download_image(url):
    try:
        r = requests.get(url, headers=UA, timeout=30)
        r.raise_for_status()
        img = Image.open(io.BytesIO(r.content)).convert("RGB")
        if min(img.size) < 100:
            return None   # icons/tiny thumbnails
        if len(img.getcolors(1 << 24) or []) < 500:
            print("  skipped (looks like an icon, not a photo):", url)
            return None
        return img
    except Exception as e:
        print("  image failed:", url, e)
        return None


def page_image_urls(page_url):
    """Fallback: collect product photos from the warning's web page."""
    from urllib.parse import urljoin
    if not page_url:
        return []
    try:
        html = requests.get(page_url, headers=UA, timeout=30).text
    except Exception as e:
        print("  page failed:", page_url, e)
        return []
    urls = re.findall(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', html)
    urls += re.findall(r'<img[^>]+src="([^"]+)"', html)
    urls += re.findall(r'<a[^>]+href="([^"]+\.(?:jpe?g|png|webp)[^"]*)"', html, re.I)  # links to full-size images
    out = []
    for u in urls:
        u = urljoin(page_url, u.replace("&amp;", "&"))
        if re.search(r"logo|icon|sprite|banner|dummy|platzhalter|placeholder|\.svg|\.gif", u, re.I):
            continue
        out.append(u)
    return list(dict.fromkeys(out))


def trim_borders(img, tolerance=20):
    """Cut away uniform (e.g. white) borders around the product."""
    from PIL import ImageChops
    bg = Image.new("RGB", img.size, img.getpixel((0, 0)))
    diff = ImageChops.add(ImageChops.difference(img, bg), ImageChops.difference(img, bg), 2.0, -tolerance)
    bbox = diff.getbbox()
    if not bbox:
        return img
    m = 10  # keep a tiny margin
    bbox = (max(bbox[0] - m, 0), max(bbox[1] - m, 0), min(bbox[2] + m, img.width), min(bbox[3] + m, img.height))
    return img.crop(bbox)


def ean_valid(code):
    digits = [int(c) for c in code]
    s = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(digits[:-1])))
    return (10 - s % 10) % 10 == digits[-1]


def barcodes(w):
    """EAN-8/13 numbers mentioned in the product data (checksum-validated)."""
    text = json.dumps(product(w), ensure_ascii=False) + " " + str(w.get("title", ""))
    codes = re.findall(r"(?<!\d)(\d{13}|\d{8})(?!\d)", text)
    return [c for c in dict.fromkeys(codes) if ean_valid(c)]


def off_image_urls(w):
    """Front photo from Open Food Facts, looked up by exact barcode."""
    urls = []
    for code in barcodes(w):
        try:
            r = requests.get(f"https://world.openfoodfacts.org/api/v2/product/{code}.json",
                             params={"fields": "image_front_url"}, headers=UA, timeout=20).json()
        except Exception as e:
            print("  OFF failed:", code, e)
            continue
        url = (r.get("product") or {}).get("image_front_url")
        if url:
            urls += [re.sub(r"\.\d+\.jpg$", ".full.jpg", url), url]   # try full size first
    return urls


def web_image_urls(w):
    """Last resort: image search (DuckDuckGo). Only results whose title matches the product name."""
    try:
        from ddgs import DDGS
    except ImportError:
        return []
    name = product(w).get("productName") or w.get("title", "")
    name = re.sub(r",?\s*\d+[\d,.]*\s*(gramm|g|kilogramm|kg|milliliter|ml|liter|l|stück|stk)\b.*$", "", name, flags=re.I)
    name = re.sub(r"\b(verschiedene|sorten|charge|mhd)\b", "", name, flags=re.I).strip(" ,-")
    words = [x.lower() for x in re.findall(r"\w{3,}", name)]
    if not words:
        return []
    results = []
    for backend in ("auto", "bing", "duckduckgo", "yahoo"):   # datacenter IPs get blocked by some engines
        try:
            results = DDGS().images(name, region="de-de", safesearch="moderate", max_results=15, backend=backend)
            if results:
                break
        except Exception as e:
            print(f"  web search ({backend}) failed:", str(e)[:120])
    urls = []
    for res in results:
        title = (res.get("title") or "").lower()
        score = sum(1 for x in words if x in title) / len(words)
        if score >= 0.6 and not re.search(r"\.(svg|gif)(\?|$)", res.get("image", ""), re.I):
            urls.append(res["image"])
    return urls[:3]   # keep search ranking; best_photo picks the largest of these


def best_photo(w):
    """Returns (image, source) - source is 'official', 'off' or None. Cached per warning."""
    key = str(w["id"])
    if key in _PHOTO_CACHE:
        return _PHOTO_CACHE[key]
    for ext in ("jpg", "jpeg", "png", "webp"):   # manual photo: overrides/<warning-id>.jpg
        f = Path("overrides") / f"{key}.{ext}"
        if f.exists():
            _PHOTO_CACHE[key] = (Image.open(f).convert("RGB"), "override")
            return _PHOTO_CACHE[key]
    sources = [
        ("official", lambda: find_image_urls(w)),
        ("official", lambda: page_image_urls(w.get("link"))),
        ("off", lambda: off_image_urls(w)),
        ("web", lambda: web_image_urls(w)),
    ]
    result = (None, None)
    for name, get_urls in sources:
        imgs = [i for i in (download_image(u) for u in get_urls()[:8]) if i]
        if imgs:
            result = (max(imgs, key=lambda i: i.width * i.height), name)
            break
    _PHOTO_CACHE[key] = result
    return result


_PHOTO_CACHE = {}


def draw_arrow_right(d, x_right, y_mid, color="white", length=48, head=18, width=7):
    d.line([(x_right - length, y_mid), (x_right - head, y_mid)], fill=color, width=width)
    d.polygon([(x_right, y_mid), (x_right - head - 4, y_mid - head), (x_right - head - 4, y_mid + head)], fill=color)


def draw_warning_sign(d, cx, top, size=130, color="#C62828"):
    h = int(size * 0.87)
    d.polygon([(cx, top), (cx - size // 2, top + h), (cx + size // 2, top + h)], fill=color)
    d.text((cx, top + h * 0.62), "!", font=font(True, int(size * 0.55)), fill="white", anchor="mm")


MANU_LABEL = r"(?:deklarierter\s+)?(?:hersteller(?:\s*/\s*inverkehrbringer)?|inverkehrbringer|importeur|händler|vertrieb|hergestellt\s+für)\s*:"
LEGAL_FORM = (r"\s+(?:gmbh|mbh|gesellschaft\s+m\.?\s?b\.?\s?h\.?|m\.b\.h\.|kgaa|ag|kg|ug|e\.\s?k\.|ohg|ltd\.?|limited"
              r"|b\.\s?v\.|s\.\s?l\.(?:u\.)?|s\.\s?a\.(?:u\.)?|s\.r\.l\.|sdn\s+bhd|inc\.?|&\s?co\.?)(?=[\s,.]|$).*$")
STREET = r"\s+\S*(?:straße|strasse|str\.|weg|allee|platz|ring|gasse|damm|ufer|chaussee)$"


def manufacturer_short(w):
    """'Inverkehrbringer: Foo GmbH & Co. KG, Bar-Str. 1, 12345 Ort' -> 'Foo'."""
    s = str(product(w).get("manufacturer") or "").replace("\xa0", " ")
    s = re.sub(rf"^\s*{MANU_LABEL}\s*", "", s, flags=re.I)
    s = re.split(MANU_LABEL, s, flags=re.I)[0]          # only the first company
    s = re.split(r",|\n| / ", s)[0]                      # drop address after comma
    s = re.split(r"\s\S*\d", s)[0]                        # drop street number / zip
    s = re.sub(LEGAL_FORM, "", s, flags=re.I)             # drop GmbH & Co. KG etc. (and anything after)
    s = re.sub(STREET, "", s, flags=re.I)                 # drop trailing street name
    s = re.sub(r"^firma\s+", "", s, flags=re.I)
    return " ".join(s.split()).strip(" -–:&+")


def fit_text(d, text, fnt, max_w):
    """Shorten text with '…' until it fits max_w pixels."""
    if d.textlength(text, font=fnt) <= max_w:
        return text
    while text and d.textlength(text + "…", font=fnt) > max_w:
        text = text[:-1]
    return text.rstrip() + "…" if text else ""


def product_bar(canvas, W, BAR, w=None):
    d = ImageDraw.Draw(canvas)
    d.rectangle([0, 0, W, BAR], fill="#C62828")
    title_font, swipe_font = font(True, 56), font(True, 44)
    d.text((50, BAR // 2), "RÜCKRUF", font=title_font, fill="white", anchor="lm")

    swipe_left = W - 50 - 70 - d.textlength("Wischen", font=swipe_font)
    d.text((W - 50 - 70, BAR // 2), "Wischen", font=swipe_font, fill="white", anchor="rm")
    draw_arrow_right(d, W - 50, BAR // 2)

    manu = manufacturer_short(w) if w else ""
    if manu:
        x = 50 + d.textlength("RÜCKRUF", font=title_font) + 20
        max_w = swipe_left - 30 - x
        size = 40
        while size > 28 and d.textlength(f"– {manu}", font=font(False, size)) > max_w:
            size -= 2   # shrink first, cut only if still too long
        text = fit_text(d, f"– {manu}", font(False, size), max_w)
        if len(text) > 3:
            d.text((x, BAR // 2 + 3), text, font=font(False, size), fill="white", anchor="lm")
    return d


def render_placeholder(w, W, H, BAR):
    canvas = Image.new("RGB", (W, H), "#F4F4F4")
    d = product_bar(canvas, W, BAR, w)
    name = product(w).get("productName") or w.get("title", "")
    lines = textwrap.wrap(name, width=16)[:6]
    size = 90
    total = len(lines) * int(size * 1.25)
    y = BAR + (H - BAR - total) // 2 - 60
    draw_warning_sign(d, W // 2, y - 170)
    for line in lines:
        d.text((W // 2, y), line, font=font(True, size), fill="#111111", anchor="ma")
        y += int(size * 1.25)
    d.text((W // 2, y + 40), "Kein Produktfoto verfügbar", font=font(False, 38), fill="#777777", anchor="ma")
    return canvas


def render_product(w):
    """First carousel image: product photo as large as possible, or a placeholder. Always returns a path."""
    from PIL import ImageFilter, ImageEnhance
    W, H, BAR, PAD = 1080, 1350, 100, 10

    photo, source = best_photo(w)
    (IMG_DIR / f"{w['id']}_source.txt").write_text(source or "none", encoding="utf-8")
    if photo is None:
        print("  no product photo found -> placeholder")
        canvas = render_placeholder(w, W, H, BAR)
    else:
        print("  photo source:", source)
        photo = trim_borders(photo)

        # background: blurred, lightened version of the photo
        s = max(W / photo.width, H / photo.height)
        bg = photo.resize((int(photo.width * s) + 1, int(photo.height * s) + 1), Image.LANCZOS)
        bg = bg.crop(((bg.width - W) // 2, (bg.height - H) // 2, (bg.width - W) // 2 + W, (bg.height - H) // 2 + H))
        canvas = ImageEnhance.Brightness(bg.filter(ImageFilter.GaussianBlur(40))).enhance(1.3)

        # foreground: fill the available area (max 5x upscale)
        box_w, box_h = W - 2 * PAD, H - BAR - 2 * PAD
        scale = min(box_w / photo.width, box_h / photo.height, 5.0)
        fg = photo.resize((int(photo.width * scale), int(photo.height * scale)), Image.LANCZOS)
        canvas.paste(fg, ((W - fg.width) // 2, BAR + (H - BAR - fg.height) // 2))
        product_bar(canvas, W, BAR, w)
        if source == "web":
            symbol_badge(ImageDraw.Draw(canvas), W - 30, H - 30)

    path = IMG_DIR / f"{w['id']}_product.jpg"
    canvas.save(path, "JPEG", quality=92)
    return path


def render_card(w, H, path, header):
    W = 1080
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    top = 180 if H < 1500 else 300   # stories: leave room for Instagram's top UI
    d.rectangle([0, 0, W, top], fill="#C62828")
    d.text((60, top - 120), header, font=font(True, 64), fill="white")

    p = product(w)
    y = top + 60
    blocks = [
        ("Produkt", p.get("productName") or w.get("title", ""), True, 52),
        ("Hersteller", p.get("manufacturer", ""), False, 40),
        ("Grund", w.get("warning", ""), False, 40),
        ("Betroffene Bundesländer", ", ".join(state_names(w)), False, 34),
        ("Veröffentlicht", published_date(w), False, 34),
    ]
    for label, value, bold, size in blocks:
        if not value:
            continue
        d.text((60, y), label.upper(), font=font(True, 28), fill="#888888")
        y += 45
        for line in textwrap.wrap(str(value), width=int(1750 / size))[:6]:
            d.text((60, y), line, font=font(bold, size), fill="#111111")
            y += int(size * 1.3)
        y += 30
        if y > H - 300:
            break

    footer = "Quelle: lebensmittelwarnung.de  ·  inoffizieller Bot"
    if H >= 1500:
        d.text((W // 2, H - 330), "Alle Details im Beitrag", font=font(True, 44), fill="#C62828", anchor="ma")
    d.line([60, H - 130 - (150 if H >= 1500 else 0), W - 60, H - 130 - (150 if H >= 1500 else 0)], fill="#DDDDDD", width=2)
    d.text((60, H - 100 - (150 if H >= 1500 else 0)), footer, font=font(False, 30), fill="#666666")
    img.save(path, "JPEG", quality=90)
    return path


def wrap_px(d, text, fnt, max_w, max_lines):
    """Word-wrap by real pixel width; adds '…' if text is cut."""
    words, lines, cur = str(text).split(), [], ""
    for word in words:
        test = f"{cur} {word}".strip()
        if d.textlength(test, font=fnt) <= max_w:
            cur = test
        else:
            if cur:
                lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        while lines[-1] and d.textlength(lines[-1] + " …", font=fnt) > max_w:
            lines[-1] = lines[-1].rsplit(" ", 1)[0] if " " in lines[-1] else lines[-1][:-1]
        lines[-1] += " …"
    return lines


def draw_arrow_up(d, cx, top, color="white", length=40, head=16, width=6):
    d.line([(cx, top + head), (cx, top + length)], fill=color, width=width)
    d.polygon([(cx, top), (cx - head, top + head + 4), (cx + head, top + head + 4)], fill=color)


def symbol_badge(d, right, bottom):
    """Small 'Symbolbild' tag in the bottom-right corner (for photos found by web search)."""
    f = font(True, 30)
    text = "Symbolbild"
    tw = d.textlength(text, font=f)
    d.rounded_rectangle([right - tw - 36, bottom - 56, right, bottom], radius=14, fill=(0, 0, 0))
    d.text((right - 18, bottom - 28), text, font=f, fill="white", anchor="rm")


def render_story(w, path):
    """1080x1920 Story: header, big product photo, name + reason, 'tap profile' call to action."""
    W, H = 1080, 1920
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)

    # header (Instagram's own UI covers roughly the top 200px, so text sits lower)
    d.rectangle([0, 0, W, 330], fill="#C62828")
    d.text((W // 2, 255), "NEUE WARNUNG", font=font(True, 76), fill="white", anchor="ms")

    # photo area
    box = (60, 380, W - 60, 1160)
    d.rounded_rectangle(box, radius=36, fill="#F2F2F2")
    photo, source = best_photo(w)
    if photo is not None:
        photo = trim_borders(photo)
        bw, bh = box[2] - box[0] - 40, box[3] - box[1] - 40
        s = min(bw / photo.width, bh / photo.height, 5.0)
        fg = photo.resize((int(photo.width * s), int(photo.height * s)), Image.LANCZOS)
        img.paste(fg, (box[0] + (box[2] - box[0] - fg.width) // 2, box[1] + (box[3] - box[1] - fg.height) // 2))
        if source == "web":
            symbol_badge(d, box[2] - 20, box[3] - 20)
    else:
        draw_warning_sign(d, W // 2, (box[1] + box[3]) // 2 - 130, size=260)

    # product name + reason
    y = 1210
    p = product(w)
    name_font = font(True, 60)
    for line in wrap_px(d, p.get("productName") or w.get("title", ""), name_font, W - 120, 3):
        d.text((W // 2, y), line, font=name_font, fill="#111111", anchor="ma")
        y += 74
    reason = w.get("warning", "")
    if reason:
        y += 20
        reason_font = font(False, 42)
        for line in wrap_px(d, f"Grund: {reason}", reason_font, W - 120, 2):
            d.text((W // 2, y), line, font=reason_font, fill="#C62828", anchor="ma")
            y += 54

    # call to action (above Instagram's reply bar at the bottom)
    cta_top, cta_h = 1560, 120
    d.rounded_rectangle([140, cta_top, W - 140, cta_top + cta_h], radius=60, fill="#C62828")
    text = "Details: Profil oben antippen"
    cta_font = font(True, 44)
    tw = d.textlength(text, font=cta_font)
    x0 = (W - tw - 50) // 2
    draw_arrow_up(d, x0 + 14, cta_top + 38)
    d.text((x0 + 50, cta_top + cta_h // 2), text, font=cta_font, fill="white", anchor="lm")

    d.text((W // 2, 1720), "Quelle: lebensmittelwarnung.de  ·  inoffizieller Bot",
           font=font(False, 30), fill="#888888", anchor="ma")

    img.save(path, "JPEG", quality=90)
    return path


def paths(w):
    i = w["id"]
    return IMG_DIR / f"{i}_product.jpg", IMG_DIR / f"{i}_card.jpg", IMG_DIR / f"{i}_story.jpg"


# ---------------- caption ----------------
REASONS_EN = {
    "krankheitserreger": "Pathogens",
    "fremdkörper": "Foreign bodies",
    "allergene": "Allergens",
    "rückstände und kontaminanten": "Residues and contaminants",
    "gesundheitsschädliche substanz": "Harmful substance",
    "irreführung und täuschung": "Misleading labelling",
    "sonstige gründe": "Other reasons",
}
STATES_EN = {
    "Bayern": "Bavaria", "Hessen": "Hesse", "Niedersachsen": "Lower Saxony",
    "Nordrhein-Westfalen": "North Rhine-Westphalia", "Rheinland-Pfalz": "Rhineland-Palatinate",
    "Sachsen": "Saxony", "Sachsen-Anhalt": "Saxony-Anhalt", "Thüringen": "Thuringia",
    "Mecklenburg-Vorpommern": "Mecklenburg-Western Pomerania",
}


def reason_en(w):
    parts = [x.strip() for x in str(w.get("warning", "")).split(",") if x.strip()]
    return ", ".join(REASONS_EN.get(x.lower(), x) for x in parts)


def states_en(w):
    states = state_names(w)
    if len(states) >= 16:
        return "all of Germany"
    return ", ".join(STATES_EN.get(s, s) for s in states)


def photo_credit(w, lang="de"):
    f = IMG_DIR / f"{w['id']}_source.txt"
    source = f.read_text(encoding="utf-8").strip() if f.exists() else ""
    if source == "off":
        return "Produktfoto: Open Food Facts (openfoodfacts.org), CC BY-SA" if lang == "de" else ""
    if source == "web":
        if lang == "de":
            return "Symbolbild aus dem Internet – kann vom betroffenen Produkt abweichen. Maßgeblich sind die Angaben der Originalmeldung."
        return "Illustrative image from the internet – may differ from the affected product."
    return ""


def caption(w):
    p = product(w)
    keep = lambda lines: [l for l in lines if l.strip() and not l.rstrip().endswith(":")]
    german = keep([
        f"⚠️ {w.get('title', '')}",
        f"Produkt: {p.get('productName', '') if p.get('productName') != w.get('title') else ''}",
        f"Hersteller: {re.sub(rf'^\s*{MANU_LABEL}\s*', '', str(p.get('manufacturer', '')), flags=re.I)}",
        f"Grund: {w.get('warning', '')}",
        f"Betroffen: {', '.join(state_names(w))}",
        f"Veröffentlicht: {published_date(w)}",
        f"Alle Details: {w.get('link') or 'lebensmittelwarnung.de'}",
        "Dies ist ein inoffizieller, automatischer Account. Maßgeblich ist die Originalmeldung auf lebensmittelwarnung.de.",
        photo_credit(w, "de"),
    ])
    english = keep([
        "🇬🇧 ENGLISH",
        f"⚠️ Food recall: {p.get('productName') or w.get('title', '')}",
        f"Manufacturer: {manufacturer_short(w)}",
        f"Reason: {reason_en(w)}",
        f"Affected states: {states_en(w)}",
        f"Published: {published_date(w)}",
        "Unofficial, automated account. The original notice on lebensmittelwarnung.de is authoritative.",
        photo_credit(w, "en"),
    ])
    tags = " ".join(hashtags(w))

    text = "\n\n".join(german + ["—"] + english + [tags])
    if len(text) > 2200:   # Instagram limit: drop English rather than cutting hashtags or German text
        text = "\n\n".join(german + [tags])
    return text[:2200]


# ---------------- instagram ----------------
def user():
    return os.environ["IG_USER_ID"]


def api_post(path, **data):
    r = requests.post(f"{IG}/{path}", data={**data, "access_token": os.environ["IG_TOKEN"]}, timeout=60)
    if not r.ok:
        raise RuntimeError(f"{path}: {r.text}")
    return r.json()


def create(**data):
    cid = api_post(f"{user()}/media", **data)["id"]
    for _ in range(30):
        s = requests.get(f"{IG}/{cid}", params={"fields": "status_code",
                                                "access_token": os.environ["IG_TOKEN"]}, timeout=30).json()
        if s.get("status_code") == "FINISHED":
            return cid
        if s.get("status_code") == "ERROR":
            raise RuntimeError(f"container error: {s}")
        time.sleep(3)
    raise RuntimeError(f"container {cid} not ready in time")


def publish(cid):
    return api_post(f"{user()}/media_publish", creation_id=cid)["id"]


def post_feed(urls, text):
    if len(urls) == 1:
        return publish(create(image_url=urls[0], caption=text))
    children = [create(image_url=u, is_carousel_item="true") for u in urls]
    return publish(create(media_type="CAROUSEL", children=",".join(children), caption=text))


def post_story(url):
    return publish(create(image_url=url, media_type="STORIES"))


def already_on_instagram(w):
    """Media ID if one of the account's latest posts already links this warning, else None."""
    try:
        time.sleep(5)
        r = requests.get(f"{IG}/{user()}/media", params={"fields": "id,caption", "limit": 15,
                                                         "access_token": os.environ["IG_TOKEN"]}, timeout=30).json()
        for m in r.get("data", []):
            if w.get("link") and w["link"] in (m.get("caption") or ""):
                return m["id"]
    except Exception as e:
        print("  duplicate check failed:", e)
    return None


def quota_left():
    try:
        r = requests.get(f"{IG}/{user()}/content_publishing_limit",
                         params={"fields": "quota_usage,config", "access_token": os.environ["IG_TOKEN"]},
                         timeout=30).json()
        d = r["data"][0]
        return d.get("config", {}).get("quota_total", 50) - d.get("quota_usage", 0)
    except Exception:
        return 50


def raw_url(path):
    """Link to the image in this exact commit (branch links can be cached for minutes)."""
    import subprocess
    repo = os.environ["GITHUB_REPOSITORY"]
    try:
        ref = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    except Exception:
        ref = os.environ.get("GITHUB_REF_NAME", "main")
    return f"https://raw.githubusercontent.com/{repo}/{ref}/{path.as_posix()}"


# ---------------- modes ----------------
def cmd_init():
    ids = {str(w["id"]) for w in fetch_warnings()}
    save(SEEN, sorted(set(load(SEEN, [])) | ids))
    print(f"Marked {len(ids)} existing warnings as seen.")


def cmd_inspect():
    w = fetch_warnings()[0]
    print(json.dumps(w, indent=2, ensure_ascii=False))
    print("\nImage URLs found:", find_image_urls(w))
    print("Hashtags:", " ".join(hashtags(w)))


def cmd_render():
    IMG_DIR.mkdir(exist_ok=True)
    ids = story_ids()
    for w in candidates():
        prod, card, story = paths(w)
        print("Rendering", w["id"], "-", w.get("title", "")[:60])
        age_h = (time.time() * 1000 - w["publishedDate"]) / 3.6e6
        if best_photo(w)[0] is None and not backfill_n() and age_h < PHOTO_WAIT_HOURS:
            print(f"  no photo yet -> not posting now, retrying next run (gives up after {PHOTO_WAIT_HOURS}h)")
            for p in (prod, card, story):
                p.unlink(missing_ok=True)
            continue
        render_product(w)
        render_card(w, 1350, card, "LEBENSMITTELWARNUNG")
        if wants_story(w, ids):
            render_story(w, story)
        print(caption(w), "\n" + "-" * 40)


def is_blocked_error(e):
    """Instagram spam protection / rate limit -> pause instead of retrying."""
    s = str(e)
    return any(x in s for x in ("2207051", "action is blocked", '"code":4,', '"code":9,', '"code":32,', "request limit"))


def pause_publishing(hours, reason, path=None):
    path = path or PAUSE
    until = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=hours)
    save(path, {"until": until.isoformat(), "reason": reason[:300]})
    print(f"Instagram blocked publishing ({path}). Pausing until {until:%Y-%m-%d %H:%M} UTC. Reason: {reason[:200]}")


def paused(path=None):
    p = load(path or PAUSE, {})
    if p.get("until") and dt.datetime.fromisoformat(p["until"]) > dt.datetime.now(dt.timezone.utc):
        print(f"Paused until {p['until']} ({path or PAUSE}).")
        return True
    return False


def publish_stories_only():
    """Feed is blocked: post new warnings as Stories only (Stories often still work during a feed block).
    The feed posts follow automatically once the feed pause ends."""
    if paused(STORY_PAUSE):
        return
    storied = load(STORIED, {})
    for w in candidates():
        wid = str(w["id"])
        story = paths(w)[2]
        if wid in storied:
            continue
        if not story.exists():
            print("Skipping story (not rendered):", wid)
            continue
        try:
            media_id = post_story(raw_url(story))
        except Exception as e:
            print("  story failed:", e)
            if is_blocked_error(e):
                pause_publishing(PAUSE_HOURS, str(e), STORY_PAUSE)
            return
        print("Story-only (feed blocked):", wid, "->", media_id)
        storied[wid] = media_id
        save(STORIED, storied)
        return   # one per run


def cmd_publish():
    if paused():
        print("Feed blocked -> trying Story-only mode.")
        publish_stories_only()
        return
    seen, published = set(load(SEEN, [])), load(PUBLISHED, {})
    backfill = backfill_n()
    ids = story_ids()
    for n, w in enumerate(candidates()):
        wid = str(w["id"])
        prod, card, story = paths(w)
        if not card.exists():
            print("Skipping (not rendered):", wid)
            continue
        with_story = wants_story(w, ids) and story.exists() and wid not in load(STORIED, {})
        need = 2 if with_story else 1
        if quota_left() < need:
            print("Publishing quota reached, stopping. Remaining posts follow in the next runs.")
            break
        if n > 0:   # space posts out; bursts triggered Instagram's spam block
            time.sleep(BACKFILL_PAUSE_SECONDS if backfill else NORMAL_PAUSE_SECONDS)

        urls = [raw_url(p) for p in (prod, card) if p.exists()]
        existing = already_on_instagram(w)
        if existing:
            print("Already on Instagram, recording only:", wid, "->", existing)
            published[wid] = existing
            seen.add(wid)
            save(PUBLISHED, published)
            save(SEEN, sorted(seen))
            continue
        try:
            media_id = post_feed(urls, caption(w))
        except Exception as e:
            if is_blocked_error(e):
                # Instagram sometimes publishes despite returning the block error -> record it to avoid duplicates
                existing = already_on_instagram(w)
                if existing:
                    print("Published despite block error:", wid, "->", existing)
                    published[wid] = existing
                    seen.add(wid)
                    save(PUBLISHED, published)
                    save(SEEN, sorted(seen))
                pause_publishing(PAUSE_HOURS, str(e))
                return
            raise
        print("Posted", wid, "->", media_id)
        published[wid] = media_id
        seen.add(wid)
        save(PUBLISHED, published)
        save(SEEN, sorted(seen))

        if with_story:
            try:
                print("  story ->", post_story(raw_url(story)))
            except Exception as e:
                print("  story failed (feed post is fine):", e)
                if is_blocked_error(e):
                    pause_publishing(PAUSE_HOURS, str(e))
                    return


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "render"
    {"init": cmd_init, "inspect": cmd_inspect, "render": cmd_render, "publish": cmd_publish}[mode]()