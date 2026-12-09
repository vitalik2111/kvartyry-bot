"""
Бот, який стежить за сторінками пошуку DOM.RIA та OLX
і надсилає нові квартири (фото + опис) у Telegram-групу.

Налаштування:
  urls.txt                  - посилання на сторінки з фільтрами (по одному в рядку)
  TELEGRAM_BOT_TOKEN (env)  - токен бота від @BotFather
  TELEGRAM_CHAT_ID   (env)  - ID групи (наприклад -1001234567890)

Запуск:
  python bot.py             - перевірити сторінки й надіслати нові оголошення
  python bot.py --dry-run   - лише показати, що знайдено, нічого не надсилаючи
"""

import hashlib
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

ROOT = Path(__file__).resolve().parent
URLS_FILE = ROOT / "urls.txt"
SEEN_FILE = ROOT / "seen.json"

MAX_PHOTOS = 10            # Telegram дозволяє до 10 фото в альбомі
MAX_POSTS_PER_RUN = 15     # захист від спаму, якщо раптом багато нового
OLX_MAX_AGE_HOURS = 72     # OLX: старі оголошення, підняті в топ, не вважаємо новими
SEEN_LIMIT = 3000          # скільки ID пам'ятати для кожного посилання
WAIT_INCOMPLETE_HOURS = 2  # скільки чекати, поки власник додасть фото/ціну

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
S = requests.Session()
S.headers.update({"User-Agent": UA, "Accept-Language": "uk-UA,uk;q=0.9"})


# ---------------------------------------------------------------- DOM.RIA

DOMRIA_DROP = {"type", "polygonAreaId", "s_id", "page", "limit", "sort"}


def domria_fetch(url):
    """Повертає список оголошень (dict) з DOM.RIA, найновіші першими."""
    q = [(k, v) for k, v in parse_qsl(urlsplit(url).query, keep_blank_values=True)
         if k not in DOMRIA_DROP]
    q += [("sort", "created_at"), ("page", "0"), ("limit", "20")]
    r = S.get("https://dom.ria.com/node/searchEngine/v2/?" + urlencode(q), timeout=30)
    r.raise_for_status()
    ids = r.json().get("items", [])
    return [{"id": str(i), "_lazy": i} for i in ids]


def domria_details(realty_id):
    r = S.get(f"https://dom.ria.com/realty/data/{realty_id}?lang_id=4", timeout=30)
    r.raise_for_status()
    d = r.json()

    slug = d.get("beautiful_url", "")
    link = f"https://dom.ria.com/uk/{slug}" if slug else f"https://dom.ria.com/uk/realty-{realty_id}.html"
    base = re.sub(r"^realty-", "", slug)
    base = re.sub(r"-\d+\.html$", "", base)
    photos = sorted((d.get("photos") or {}).values(), key=lambda p: p.get("ordering", 0))
    photo_urls = [f"https://cdn.riastatic.com/photosnew/dom/photo/{base}__{p['id']}fl.jpg"
                  for p in photos if p.get("id")]

    price = d.get("priceArr", {}).get("3") or d.get("price")
    cur = d.get("currency_type_uk") or "грн"
    street = " ".join(x for x in [d.get("street_name_uk") or d.get("street_name"),
                                  str(d.get("building_number_str") or "")] if x).strip()
    lines = [
        f"🏠 <b>{fmt_price(price)} {html.escape(cur)}</b>",
        join_bits([
            f"{d['rooms_count']} кімн." if d.get("rooms_count") else None,
            f"{num(d.get('total_square_meters'))} м²" if d.get("total_square_meters") else None,
            f"{d['floor']}/{d['floors_count']} поверх" if d.get("floor") and d.get("floors_count") else None,
        ]),
        join_bits([d.get("city_name_uk") or d.get("city_name"),
                   d.get("district_name_uk") or d.get("district_name"), street]),
    ]
    return {
        "source": "DOM.RIA",
        "link": link,
        "photos": photo_urls,
        "header": [l for l in lines if l],
        "description": d.get("description_uk") or d.get("description") or "",
        # щойно створене оголошення ще може бути без ціни й фото
        "incomplete": not d.get("price") or not photo_urls,
    }


# ---------------------------------------------------------------- OLX

def olx_fetch(url):
    parts = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
         if k not in ("search[order]", "page")]
    q.append(("search[order]", "created_at:desc"))
    url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))

    r = S.get(url, timeout=30)
    r.raise_for_status()
    m = re.search(r'window\.__PRERENDERED_STATE__\s*=\s*("(?:[^"\\]|\\.)*")', r.text)
    if not m:
        raise RuntimeError("OLX: не знайшов дані на сторінці (можливо, сторінку заблоковано)")
    state = json.loads(json.loads(m.group(1)))
    ads = state["listing"]["listing"]["ads"]

    out = []
    for a in ads:
        out.append({"id": str(a["id"]), "_olx": a})
    return out


def olx_is_fresh(a):
    try:
        created = datetime.fromisoformat(a["createdTime"])
    except Exception:
        return True
    return datetime.now(timezone.utc) - created < timedelta(hours=OLX_MAX_AGE_HOURS)


def olx_details(a):
    params = {p.get("key"): p for p in a.get("params", [])}

    def pv(key):
        p = params.get(key)
        return p.get("normalizedValue") or p.get("value") if p else None

    rooms_p = params.get("number_of_rooms_string")
    rooms = rooms_p.get("value") if rooms_p else None
    price = (a.get("price") or {}).get("displayValue") or "ціну не вказано"
    loc = a.get("location") or {}
    floor, floors = pv("floor"), pv("total_floors")

    photos = [re.sub(r";s=\d+x\d+", ";s=1280x1280", p) for p in a.get("photos", [])]
    lines = [
        f"🏠 <b>{html.escape(price)}</b>",
        f"<b>{html.escape(a.get('title', ''))}</b>",
        join_bits([
            rooms,
            f"{num(pv('total_area'))} м²" if pv("total_area") else None,
            f"{floor}/{floors} поверх" if floor and floors else None,
        ]),
        join_bits([loc.get("cityName"), loc.get("districtName")]),
        "👤 Бізнес / ріелтор" if a.get("isBusiness") else "👤 Приватна особа",
    ]
    return {
        "source": "OLX",
        "link": a.get("url"),
        "photos": photos,
        "header": [l for l in lines if l],
        "description": a.get("description") or "",
    }


# ---------------------------------------------------------------- helpers

def num(x):
    try:
        f = float(x)
        return str(int(f)) if f.is_integer() else str(f)
    except Exception:
        return str(x)


def fmt_price(p):
    try:
        return f"{int(float(str(p).replace(' ', ''))):,}".replace(",", " ")
    except Exception:
        return str(p)


def join_bits(bits):
    bits = [html.escape(str(b)) for b in bits if b]
    return " · ".join(bits) if bits else None


def build_caption(item, limit=1024):
    head = "\n".join(item["header"])
    tail = f'\n\n🔗 <a href="{html.escape(item["link"])}">Відкрити на {item["source"]}</a>'
    desc = re.sub(r"\s+\n", "\n", item["description"]).strip()
    room = limit - len(head) - len(tail) - 10
    if desc and room > 80:
        if len(desc) > room:
            desc = desc[: room - 1].rsplit(" ", 1)[0] + "…"
        return f"{head}\n\n{html.escape(desc)}{tail}"[:4096]
    return head + tail


def source_for(url):
    host = urlsplit(url).netloc.lower()
    if "dom.ria.com" in host:
        return "domria"
    if "olx." in host:
        return "olx"
    return None


def url_key(url):
    return hashlib.sha1(url.strip().encode()).hexdigest()[:12]


# ---------------------------------------------------------------- Telegram

class Telegram:
    def __init__(self, token, chat_id):
        self.base = f"https://api.telegram.org/bot{token}"
        self.chat_id = chat_id

    def _call(self, method, data, files=None):
        for attempt in range(5):
            r = requests.post(f"{self.base}/{method}", data=data, files=files, timeout=120)
            j = r.json()
            if j.get("ok"):
                return j
            retry = (j.get("parameters") or {}).get("retry_after")
            if retry:
                time.sleep(retry + 1)
                continue
            raise RuntimeError(f"Telegram {method}: {j.get('description')}")
        raise RuntimeError(f"Telegram {method}: забагато спроб")

    def send_text(self, text):
        self._call("sendMessage", {"chat_id": self.chat_id, "text": text,
                                   "parse_mode": "HTML", "disable_web_page_preview": True})

    def send_item(self, item):
        caption = build_caption(item)
        images = []
        for u in item["photos"][:MAX_PHOTOS]:
            try:
                r = S.get(u, timeout=30)
                if r.ok and r.headers.get("content-type", "").startswith("image"):
                    images.append(r.content)
            except requests.RequestException:
                pass

        if not images:
            self._call("sendMessage", {"chat_id": self.chat_id, "text": caption,
                                       "parse_mode": "HTML", "disable_web_page_preview": False})
            return
        if len(images) == 1:
            self._call("sendPhoto", {"chat_id": self.chat_id, "caption": caption, "parse_mode": "HTML"},
                       files={"photo": ("0.jpg", images[0], "image/jpeg")})
            return
        media, files = [], {}
        for i, img in enumerate(images):
            m = {"type": "photo", "media": f"attach://p{i}"}
            if i == 0:
                m.update(caption=caption, parse_mode="HTML")
            media.append(m)
            files[f"p{i}"] = (f"{i}.jpg", img, "image/jpeg")
        self._call("sendMediaGroup", {"chat_id": self.chat_id, "media": json.dumps(media)}, files=files)


# ---------------------------------------------------------------- main

def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    dry = "--dry-run" in sys.argv
    urls = [l.strip() for l in URLS_FILE.read_text(encoding="utf-8").splitlines()
            if l.strip() and not l.strip().startswith("#")]
    seen = json.loads(SEEN_FILE.read_text(encoding="utf-8")) if SEEN_FILE.exists() else {}

    tg = None
    if not dry:
        token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
        if not token or not chat:
            sys.exit("Не задано TELEGRAM_BOT_TOKEN або TELEGRAM_CHAT_ID")
        tg = Telegram(token, chat)

    posted = 0
    errors = 0
    now = int(time.time())
    pending = seen.setdefault("_pending", {})
    for url in urls:
        src = source_for(url)
        if not src:
            print(f"! Невідомий сайт, пропускаю: {url}")
            continue
        key = url_key(url)
        first_run = key not in seen
        known = set(seen.get(key, []))
        try:
            items = domria_fetch(url) if src == "domria" else olx_fetch(url)
        except Exception as e:
            errors += 1
            print(f"! Помилка {src}: {e}")
            continue

        new = [it for it in items if it["id"] not in known]
        print(f"{src}: на сторінці {len(items)}, нових {len(new)}"
              + (" (перший запуск — лише запам'ятовую)" if first_run else ""))

        if not first_run:
            for it in reversed(new):  # від старіших до новіших
                if posted >= MAX_POSTS_PER_RUN:
                    break
                try:
                    if src == "olx":
                        if not olx_is_fresh(it["_olx"]):
                            known.add(it["id"])
                            continue
                        item = olx_details(it["_olx"])
                    else:
                        item = domria_details(it["_lazy"])
                        if item.get("incomplete"):
                            first = pending.setdefault(it["id"], now)
                            if now - first < WAIT_INCOMPLETE_HOURS * 3600:
                                print(f"  {it['id']}: ще без фото/ціни, чекаю")
                                continue
                    pending.pop(it["id"], None)
                    if dry:
                        print("---\n" + build_caption(item) + f"\n[фото: {len(item['photos'])}]")
                    else:
                        tg.send_item(item)
                        time.sleep(3)
                    posted += 1
                    known.add(it["id"])
                except Exception as e:
                    errors += 1
                    print(f"! Не вдалося надіслати {it['id']}: {e}")
        else:
            known.update(it["id"] for it in items)
            if tg:
                name = "DOM.RIA" if src == "domria" else "OLX"
                tg.send_text(f"✅ Почав стежити за {name}: зараз на сторінці {len(items)} оголошень. "
                             f"Надсилатиму лише нові.\n{html.escape(url)}")

        # зберігаємо в порядку: найновіші ID в кінці, обрізаємо старі
        ordered = [i for i in seen.get(key, []) if i in known]
        ordered += [i for i in known if i not in set(ordered)]
        seen[key] = ordered[-SEEN_LIMIT:]

    for pid, ts in list(pending.items()):
        if now - ts > 2 * 86400:
            pending.pop(pid)
    if not dry:
        SEEN_FILE.write_text(json.dumps(seen, ensure_ascii=False, indent=0), encoding="utf-8")
    print(f"Готово. Надіслано: {posted}, помилок: {errors}")


if __name__ == "__main__":
    main()
