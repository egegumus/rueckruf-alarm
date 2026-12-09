import json, os, sys, textwrap, time, datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo
import requests
from PIL import Image, ImageDraw, ImageFont

DATA_API = "https://megov.bayern.de/verbraucherschutz/baystmuv-verbraucherinfo/rest/api/warnings/merged"
DATA_AUTH = "baystmuv-vi-1.0 os=ios, key=9d9e8972-ff15-4943-8fea-117b5a973c61"
IG = "https://graph.facebook.com/v21.0"
MAX_POSTS_PER_RUN = 5

STATE = Path("posted.json")
IMG_DIR = Path("images")


# ---------- data ----------
def fetch_warnings():
    body = {"food": {"rows": 30, "sort": "publishedDate desc, title asc",
                     "start": 0, "fq": ["publishedDate > 0"]}}
    r = requests.post(DATA_API, json=body, headers={"Authorization": DATA_AUTH}, timeout=30)
    r.raise_for_status()
    return r.json()["response"]["docs"]


def load_posted():
    return set(json.loads(STATE.read_text(encoding="utf-8")))


def save_posted(ids):
    STATE.write_text(json.dumps(sorted(ids), indent=1), encoding="utf-8")


def new_warnings():
    posted = load_posted()
    ws = [w for w in fetch_warnings() if str(w["id"]) not in posted]
    return sorted(ws, key=lambda w: w["publishedDate"])[:MAX_POSTS_PER_RUN]


# ---------- field helpers (API fields can vary, so be defensive) ----------
def product(w):
    return w.get("product") or {}


def states(w):
    out = []
    for s in w.get("affectedStates") or []:
        out.append(s.get("name", "") if isinstance(s, dict) else str(s))
    return ", ".join(x for x in out if x)


def published(w):
    return dt.datetime.fromtimestamp(w["publishedDate"] / 1000, ZoneInfo("Europe/Berlin")).strftime("%d.%m.%Y")


# ---------- image ----------
def render(w) -> Path:
    IMG_DIR.mkdir(exist_ok=True)
    W, H = 1080, 1350
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    bold = lambda s: ImageFont.truetype("fonts/Roboto-Bold.ttf", s)
    reg = lambda s: ImageFont.truetype("fonts/Roboto-Regular.ttf", s)

    d.rectangle([0, 0, W, 180], fill="#C62828")
    d.text((60, 50), "LEBENSMITTELWARNUNG", font=bold(64), fill="white")

    p = product(w)
    y = 240
    blocks = [
        ("Produkt", p.get("productName") or w.get("title", ""), bold, 52),
        ("Hersteller", p.get("manufacturer", ""), reg, 40),
        ("Grund", w.get("warning", ""), reg, 40),
        ("Betroffene Bundesländer", states(w), reg, 34),
        ("Veröffentlicht", published(w), reg, 34),
    ]
    for label, value, font, size in blocks:
        if not value:
            continue
        d.text((60, y), label.upper(), font=bold(28), fill="#888888")
        y += 45
        for line in textwrap.wrap(str(value), width=int(1750 / size))[:6]:
            d.text((60, y), line, font=font(size), fill="#111111")
            y += int(size * 1.3)
        y += 30
        if y > H - 200:
            break

    d.line([60, H - 130, W - 60, H - 130], fill="#DDDDDD", width=2)
    d.text((60, H - 100), "Quelle: lebensmittelwarnung.de  ·  inoffizieller Bot", font=reg(30), fill="#666666")

    path = IMG_DIR / f"{w['id']}.jpg"
    img.save(path, "JPEG", quality=90)
    return path


# ---------- caption ----------
def caption(w):
    p = product(w)
    lines = [
        f"⚠️ {w.get('title', '')}",
        f"Produkt: {p.get('productName', '')}",
        f"Hersteller: {p.get('manufacturer', '')}",
        f"Grund: {w.get('warning', '')}",
        f"Betroffen: {states(w)}",
        f"Veröffentlicht: {published(w)}",
        f"Alle Details: {w.get('link') or 'lebensmittelwarnung.de'}",
        "Dies ist ein inoffizieller, automatischer Account. Maßgeblich ist die Originalmeldung auf lebensmittelwarnung.de.",
        "#Rückruf #Lebensmittelwarnung #Produktrückruf #Verbraucherschutz",
    ]
    return "\n\n".join(l for l in lines if not l.rstrip().endswith(":"))[:2200]


# ---------- instagram ----------
def publish(image_url, text):
    user, token = os.environ["IG_USER_ID"], os.environ["IG_TOKEN"]
    r = requests.post(f"{IG}/{user}/media",
                      data={"image_url": image_url, "caption": text, "access_token": token}, timeout=60)
    if not r.ok:
        raise RuntimeError(f"create container failed: {r.text}")
    cid = r.json()["id"]

    for _ in range(20):
        s = requests.get(f"{IG}/{cid}", params={"fields": "status_code", "access_token": token}, timeout=30).json()
        if s.get("status_code") == "FINISHED":
            break
        if s.get("status_code") == "ERROR":
            raise RuntimeError(f"container error: {s}")
        time.sleep(3)

    r = requests.post(f"{IG}/{user}/media_publish",
                      data={"creation_id": cid, "access_token": token}, timeout=60)
    if not r.ok:
        raise RuntimeError(f"publish failed: {r.text}")
    return r.json()["id"]


# ---------- modes ----------
def cmd_init():
    """Mark all current warnings as posted, so the bot only posts NEW ones."""
    ids = {str(w["id"]) for w in fetch_warnings()}
    save_posted(load_posted() | ids)
    print(f"Marked {len(ids)} existing warnings as posted.")


def cmd_inspect():
    """Print the first warning's raw JSON, to check the field names."""
    print(json.dumps(fetch_warnings()[0], indent=2, ensure_ascii=False))


def cmd_render():
    for w in new_warnings():
        print("Rendered", render(w))
        print(caption(w), "\n" + "-" * 40)


def cmd_publish():
    repo = os.environ["GITHUB_REPOSITORY"]
    branch = os.environ.get("GITHUB_REF_NAME", "main")
    posted = load_posted()
    for w in new_warnings():
        path = IMG_DIR / f"{w['id']}.jpg"
        if not path.exists():
            print("Skipping (no image yet):", w["id"])
            continue
        url = f"https://raw.githubusercontent.com/{repo}/{branch}/{path.as_posix()}"
        media_id = publish(url, caption(w))
        print("Posted", w["id"], "->", media_id)
        posted.add(str(w["id"]))
        save_posted(posted)   # save after each post, so a later failure doesn't cause duplicates


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "render"
    {"init": cmd_init, "inspect": cmd_inspect, "render": cmd_render, "publish": cmd_publish}[mode]()