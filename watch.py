#!/usr/bin/env python3
"""willhaben-flat-watcher: стежить за пошуком оренди на willhaben.at
(Відень, ціна до 1100 EUR, від 45 м2, з паркомісцем - фільтри вже в посиланні)
і шле в Telegram кожну НОВУ квартиру: назва, ціна, площа, дата, посилання."""
import html as htmllib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests

STATE_FILE = os.environ.get("STATE_FILE", "state_flat.json")
BASE = "https://www.willhaben.at"
VIENNA_TZ = ZoneInfo("Europe/Vienna")

# Твій пошук (фільтри: район, ESTATE_PREFERENCE=15, PRICE_TO=1100, площа від 45).
# Додано sort=1 (найновіші зверху) і rows=60 (більше оголошень за раз).
DEFAULT_URL = (
    BASE + "/iad/immobilien/mietwohnungen/mietwohnung-angebote"
    "?sfId=e0d2945e-a04e-4d51-9c0c-6afd9d3a4fab&parent_areaid=900&areaId=117244"
    "&rows=200&sort=1&isNavigation=true&ESTATE_PREFERENCE=15"
    "&PRICE_TO=1100&ESTATE_SIZE/LIVING_AREA_FROM=45"
)


def env(name, default):
    v = os.environ.get(name, "")
    return v.strip() if v.strip() else default


TOKEN = env("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = env("TELEGRAM_CHAT_ID", "")
WATCH_URLS = [u.strip() for u in env("WATCH_URLS", DEFAULT_URL).split(",") if u.strip()]
ERROR_ALERT_AFTER = int(env("ERROR_ALERT_AFTER", "3"))
LOOP_SECONDS = int(env("LOOP_SECONDS", "0"))
MAX_RUNTIME_SECONDS = int(env("MAX_RUNTIME_SECONDS", "21000"))   # ~5 год 50 хв
NOTIFY_EXISTING = env("NOTIFY_EXISTING_ON_FIRST_RUN", "0") == "1"
MAX_PRICE = float(env("MAX_PRICE", "1100"))
MIN_AREA = float(env("MIN_AREA", "45"))
MAX_PER_CYCLE = int(env("MAX_PER_CYCLE", "15"))
PAGE_MARKERS = [m.lower() for m in env("PAGE_MARKERS", "willhaben|__next_data__").split("|")]

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "Accept-Language": "de-AT,de;q=0.9,en;q=0.8",
}


def log(*a):
    print(datetime.now(VIENNA_TZ).strftime("%H:%M:%S"), *a, flush=True)


# ---------- стан ----------
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(s):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False)


# ---------- Telegram ----------
def tg(text):
    if not TOKEN or not CHAT_ID:
        log("[TG не налаштовано]", text.replace("\n", " | "))
        return False
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    payload = {"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
               "disable_web_page_preview": "false"}
    for _ in range(3):
        try:
            r = requests.post(url, data=payload, timeout=20)
            if r.status_code == 200:
                return True
            if r.status_code == 429:
                wait = 5
                try:
                    wait = r.json().get("parameters", {}).get("retry_after", 5)
                except Exception:
                    pass
                log(f"Telegram 429, чекаю {wait} с...")
                time.sleep(wait + 1)
                continue
            log("Telegram помилка:", r.status_code, r.text[:200])
            return False
        except Exception as e:
            log("Telegram виняток:", e)
            time.sleep(2)
    return False


# ---------- парсинг ----------
def _find_key(obj, key):
    if isinstance(obj, dict):
        if key in obj and isinstance(obj[key], list):
            return obj[key]
        for v in obj.values():
            r = _find_key(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v, key)
            if r is not None:
                return r
    return None


def _attr(ad, *names):
    for a in (ad.get("attributes") or {}).get("attribute", []) or []:
        if a.get("name") in names:
            vals = a.get("values") or []
            if vals:
                return str(vals[0])
    return ""


def to_num(s):
    """'1.234,50' / '1.050' / '750' / '55.5 m2' -> float або None."""
    if not s:
        return None
    m = re.search(r"\d[\d.,]*", str(s).replace("\xa0", " "))
    if not m:
        return None
    t = m.group(0)
    if "," in t and "." in t:
        t = t.replace(".", "").replace(",", ".")
    elif "," in t:
        t = t.replace(",", ".")
    elif t.count(".") > 1 or re.fullmatch(r"\d{1,3}\.\d{3}", t):
        t = t.replace(".", "")
    try:
        return float(t)
    except ValueError:
        return None


def fmt_date(ad):
    """Дата публікації: з timestamp (мс) -> ДД.ММ.РРРР ГГ:ХВ, інакше текст сайту."""
    ts = (ad.get("published_ts") or "").strip()
    if ts.isdigit():
        v = int(ts)
        if v > 10_000_000_000:
            v //= 1000
        try:
            return datetime.fromtimestamp(v, tz=VIENNA_TZ).strftime("%d.%m.%Y %H:%M")
        except Exception:
            pass
    return ad.get("published") or "дата не вказана"


def parse_next_data(page):
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    if not m:
        return None
    data = json.loads(m.group(1))
    ads = _find_key(data, "advertSummary")
    if ads is None:
        return []
    out = []
    for ad in ads:
        ad_id = str(ad.get("id") or "")
        if not ad_id:
            continue
        seo = _attr(ad, "SEO_URL")
        out.append({
            "id": ad_id,
            "title": (ad.get("description") or "").strip(),
            "url": f"{BASE}/iad/{seo}" if seo else f"{BASE}/iad/object?adId={ad_id}",
            "price": to_num(_attr(ad, "PRICE", "RENT/PER_MONTH_LETTINGS")),
            "price_text": _attr(ad, "PRICE_FOR_DISPLAY"),
            "area": to_num(_attr(ad, "ESTATE_SIZE/LIVING_AREA", "LIVING_AREA", "ESTATE_SIZE")),
            "rooms": _attr(ad, "NUMBER_OF_ROOMS"),
            "postcode": _attr(ad, "POSTCODE"),
            "location": _attr(ad, "LOCATION"),
            "address": _attr(ad, "ADDRESS"),
            "published": _attr(ad, "PUBLISHED_String"),
            "published_ts": _attr(ad, "PUBLISHED"),
        })
    return out


def parse_links(page):
    """Запасний варіант: лише посилання на оголошення."""
    out, seen = [], set()
    for m in re.finditer(r'/iad/immobilien/d/([a-z0-9\-äöüß]+?)-(\d{6,})', page):
        slug, ad_id = m.group(1), m.group(2)
        if ad_id in seen:
            continue
        seen.add(ad_id)
        out.append({"id": ad_id, "title": slug.replace("-", " "),
                    "url": f"{BASE}/iad/immobilien/d/{slug}-{ad_id}", "price": None,
                    "price_text": "", "area": None, "rooms": "", "postcode": "",
                    "location": "", "address": "", "published": "", "published_ts": ""})
    return out


def matches(ad):
    """Сайт уже фільтрує за посиланням; тут лише страховка за ціною і площею."""
    if ad["price"] is not None and ad["price"] > MAX_PRICE:
        return False
    if ad["area"] is not None and ad["area"] < MIN_AREA:
        return False
    return True


def fetch(url):
    try:
        r = requests.get(url, headers=HEADERS, timeout=30)
    except Exception as e:
        return None, f"запит не вдався: {e}"
    if r.status_code != 200:
        return None, f"HTTP {r.status_code}"
    page = r.text
    low = page.lower()
    if "just a moment" in low and "cloudflare" in low:
        return None, "Cloudflare-челендж"
    if not any(m in low for m in PAGE_MARKERS):
        return None, "немає маркерів сторінки"
    try:
        ads = parse_next_data(page)
    except Exception as e:
        log("JSON не розібрався:", e)
        ads = None
    if ads is None:
        ads = parse_links(page)
    return ads, None


def format_ad(ad):
    price = ad["price_text"] or (f"€ {ad['price']:,.0f}".replace(",", " ") if ad["price"] else "ціна не вказана")
    lines = ["🏠 <b>Нова квартира з паркомісцем!</b>",
             f"📦 {htmllib.escape(ad['title'] or 'Без назви')}",
             f"💶 Ціна: {htmllib.escape(price)}"]
    size = []
    if ad["area"]:
        size.append(f"{ad['area']:.0f} м²")
    if ad["rooms"]:
        size.append(f"{htmllib.escape(ad['rooms'])} кімн.")
    if size:
        lines.append("📐 " + ", ".join(size))
    place = " ".join(x for x in (ad["postcode"], ad["location"], ad["address"]) if x)
    if place:
        lines.append(f"📍 {htmllib.escape(place)}")
    lines.append(f"🕒 Дата: {htmllib.escape(fmt_date(ad))}")
    lines.append(f'🔗 <a href="{htmllib.escape(ad["url"])}">Відкрити оголошення</a>')
    return "\n".join(lines)


# ---------- один прогін ----------
def run_once():
    st = load_state()
    first_run = not st
    if first_run:
        tg("🤖 <b>Бот запущено</b>\nСтежу за новими квартирами: до "
           f"{MAX_PRICE:.0f} €, від {MIN_AREA:.0f} м², з паркомісцем. Повідомлю про нові.")
    seen = set(st.get("seen", []))
    fails = st.get("fails", {})
    broken = st.get("broken", {})
    to_notify = []

    for url in WATCH_URLS:
        ads, err = fetch(url)
        if err:
            fails[url] = fails.get(url, 0) + 1
            log("ПОМИЛКА", err, f"(поспіль: {fails[url]})")
            if fails[url] >= ERROR_ALERT_AFTER and not broken.get(url):
                broken[url] = True
                tg(f"⚠️ <b>Не можу перевірити сторінку</b>\nПричина: {htmllib.escape(err)}")
            continue
        if broken.get(url):
            broken[url] = False
            tg("✅ <b>Автомат знову працює</b>")
        fails[url] = 0
        fresh = [a for a in ads if a["id"] not in seen]
        good = [a for a in fresh if matches(a)]
        log(f"Всього: {len(ads)} | Нових: {len(fresh)} | Підходять: {len(good)}")
        for a in fresh:
            seen.add(a["id"])
        to_notify.extend(good)

    if first_run and not NOTIFY_EXISTING:
        log(f"Старт: {len(to_notify)} поточних квартир записано без повідомлень")
        to_notify = []

    for ad in to_notify[:MAX_PER_CYCLE]:
        tg(format_ad(ad))
        time.sleep(0.45)
    if len(to_notify) > MAX_PER_CYCLE:
        tg(f"…і ще {len(to_notify) - MAX_PER_CYCLE} нових квартир. Відкрий пошук на сайті.")

    save_state({"seen": list(seen)[-5000:], "fails": fails, "broken": broken,
                "updated": datetime.now(timezone.utc).isoformat()})


def main():
    if LOOP_SECONDS > 0:
        deadline = time.time() + MAX_RUNTIME_SECONDS
        while True:
            try:
                run_once()
            except Exception as e:
                log("Збій прогону:", e)
            if time.time() + LOOP_SECONDS >= deadline:
                log("Ліміт часу досягнуто, виходжу (наступний запуск підхопить стан).")
                break
            log(f"Наступна перевірка через {LOOP_SECONDS} с...")
            time.sleep(LOOP_SECONDS)
    else:
        run_once()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("Збій прогону:", e)
        sys.exit(1)
