#!/usr/bin/env python3
"""Збирач графіків відключень ДТЕК (Київські регіональні електромережі) для Divine Tools.

Сайт ДТЕК закритий Imperva/Incapsula і не пускає сервери, але раннери GitHub Actions
відкривають його як звичайний відвідувач (headless Chromium). Збирач читає вбудований
обʼєкт `DisconSchedule.fact` (графіки всіх груп) і, для вулиці з секрету STREETS,
відповідь `getHomeNum` (група кожного будинку й поточне відключення за адресою).
Результат — schedule.json у гілці data; сервер панелі читає його звичайним GET.

STREETS — JSON у секреті репозиторію: [{"key": "...", "city": "...", "street": "..."}].
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

KYIV = ZoneInfo("Europe/Kyiv")
URL = "https://www.dtek-krem.com.ua/ua/shutdowns"
# Київ (ДТЕК Київські електромережі): той самий формат сторінки, лише графіки й довідник
KYIV_URL = "https://www.dtek-kem.com.ua/ua/shutdowns"
# Скільки секунд на прохід довідника будинків за один запуск (по черзі вулиць, найстаріші — першими)
CRAWL_SECONDS = int(os.environ.get("CRAWL_SECONDS") or 480)
RECRAWL_DAYS = 7
# Довідник будинків міста (вулиця → будинок → група) — раз на добу, бо це сотні запитів
CATALOG_URL = "https://raw.githubusercontent.com/{repo}/data/catalog.json"
CATALOG_EVERY = 20 * 3600

HOME_NUM_JS = """async ({city, street}) => {
    const token = document.querySelector('meta[name="csrf-token"]')?.content || ''
    // Київ (city = null): у формі лише вулиця
    const body = city === null
        ? new URLSearchParams({method: 'getHomeNum', 'data[0][name]': 'street', 'data[0][value]': street})
        : new URLSearchParams({
            method: 'getHomeNum',
            'data[0][name]': 'city', 'data[0][value]': city,
            'data[1][name]': 'street', 'data[1][value]': street,
        })
    const r = await fetch('/ua/ajax', {
        method: 'POST', body,
        headers: {'X-CSRF-Token': token, 'X-Requested-With': 'XMLHttpRequest'},
    })
    try { return await r.json() } catch (e) { return {error: String(r.status)} }
}"""


def previous_catalog() -> dict | None:
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not repo:
        return None
    try:
        with urllib.request.urlopen(CATALOG_URL.format(repo=repo) + f"?t={int(time.time())}", timeout=20) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        print("попереднього довідника немає:", e)
        return None


def build_catalog(page, cities: list[str]) -> dict:
    """{місто: {вулиця: {будинок: група}}} — усі вулиці міст із секрету STREETS"""
    all_streets = page.evaluate("() => (window.DisconSchedule && window.DisconSchedule.streets) || {}") or {}
    print("DisconSchedule.streets: міст", len(all_streets), "приклад", list(all_streets)[:3])
    if not any(c in all_streets for c in cities):
        # Інакше — запит getStreets (як у віджеті сторінки) чи обʼєкт зі скрипту HTML
        res = page.evaluate("""async () => {
            const token = document.querySelector('meta[name="csrf-token"]')?.content || ''
            const r = await fetch('/ua/ajax', {method: 'POST', body: new URLSearchParams({method: 'getStreets'}),
                headers: {'X-CSRF-Token': token, 'X-Requested-With': 'XMLHttpRequest'}})
            const t = await r.text()
            try { return JSON.parse(t) } catch (e) { return {raw: t.slice(0, 300), status: r.status} }
        }""")
        print("getStreets:", str(res)[:300] if not isinstance(res, dict) or "streets" not in res else ("міст", len(res["streets"])))
        if isinstance(res, dict) and isinstance(res.get("streets"), dict):
            all_streets = res["streets"]
        else:
            html = page.content()
            m = re.search(r"DisconSchedule\.streets\s*=\s*(\{.*?\});", html)
            if m:
                try:
                    all_streets = json.loads(m.group(1))
                    print("streets зі скрипту: міст", len(all_streets))
                except ValueError:
                    pass
        print("Бориспіль у довіднику:", [c for c in all_streets if "Борисп" in c][:5])
    out = {}
    for city in cities:
        names = all_streets.get(city) or []
        streets = {}
        for street in names:
            res = page.evaluate(HOME_NUM_JS, {"city": city, "street": street})
            houses = {}
            for num, info in ((res or {}).get("data") or {}).items():
                if not isinstance(info, dict):
                    continue
                reasons = info.get("sub_type_reason") or []
                m = re.match(r"GPV(\d+\.\d+)", str(reasons[0] if reasons else ""))
                houses[num] = m.group(1) if m else None
            if houses:
                streets[street] = houses
            page.wait_for_timeout(250)
        out[city] = streets
        print("довідник:", city, "вулиць", len(names), "з будинками", len(streets))
    return out

# Стан години в fact -> пів-години (перша, друга): 0 — світло є, 1 — відключення, 2 — можливе
HALVES = {
    "yes": (0, 0),
    "no": (1, 1),
    "first": (1, 0),
    "second": (0, 1),
    "maybe": (2, 2),
    "mfirst": (2, 0),
    "msecond": (0, 2),
}


def blocked(html: str) -> bool:
    low = html.lower()
    return "_incapsula_resource" in low or "request unsuccessful" in low


FACT_RE = re.compile(r"\bfact\s*=\s*\{")


def extract_fact(html: str):
    """Обʼєкт `fact = {...}` зі скрипту сторінки — балансуванням дужок з урахуванням рядків"""
    m = FACT_RE.search(html)
    if not m:
        return None
    start = m.end() - 1
    depth, in_str, esc = 0, False, False
    for i in range(start, len(html)):
        ch = html[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return json.loads(html[start : i + 1])
    return None


def halves_of(day: dict) -> dict:
    """{"GPV3.2": {"1": "yes", ...}} -> {"3.2": [48 чисел]}; ключ години "1" — це 00:00–01:00"""
    out = {}
    for name, hours in day.items():
        m = re.match(r"GPV(\d+\.\d+)$", name)
        if not m or not isinstance(hours, dict):
            continue
        row = []
        for h in range(1, 25):
            row.extend(HALVES.get(str(hours.get(str(h), "yes")), (0, 0)))
        out[m.group(1)] = row
    return dict(sorted(out.items()))


# Сторінки, що відкрились повністю, але без графіка: змінився формат — це вже наша поломка
BROKEN: set[str] = set()


def open_page(browser, url: str):
    """Сторінка ДТЕК повз заглушку Imperva: (page, fact) або (page, None)"""
    page = browser.new_page(locale="uk-UA")
    for attempt in range(3):
        try:
            page.goto(url, wait_until="load", timeout=60_000)
        except PlaywrightError as e:
            # Після заглушки повторне відкриття часом висить до таймауту — не падаємо, пробуємо ще
            print(f"{url}: спроба {attempt + 1}: {str(e).splitlines()[0]}")
            continue
        page.wait_for_timeout(4_000)
        if blocked(page.content()):
            print(f"{url}: спроба {attempt + 1}: заглушка Imperva")
            page.wait_for_timeout(5_000)
            continue
        fact = page.evaluate("() => ((typeof DisconSchedule !== 'undefined' ? DisconSchedule : window.DisconSchedule) || {}).fact || null") or extract_fact(page.content())
        if fact:
            BROKEN.discard(url)
            return page, fact
        if len(page.content()) > 20_000:
            BROKEN.add(url)
    return page, None


def days_of(fact: dict) -> dict:
    days = {}
    for ts, day in ((fact or {}).get("data") or {}).items():
        try:
            date = datetime.fromtimestamp(int(ts), KYIV).date().isoformat()
        except (TypeError, ValueError):
            continue
        if isinstance(day, dict):
            days[date] = halves_of(day)
    return days


def streets_of(page) -> dict:
    """{місто: [вулиці]} усього регіону — з обʼєкта сторінки або запитом getStreets"""
    all_streets = page.evaluate("() => ((typeof DisconSchedule !== 'undefined' ? DisconSchedule : window.DisconSchedule) || {}).streets || {}") or {}
    # Київ: лише список вулиць, без міст
    if isinstance(all_streets, list):
        return {"м. Київ": all_streets}
    if all_streets:
        return all_streets
    res = page.evaluate("""async () => {
        const token = document.querySelector('meta[name="csrf-token"]')?.content || ''
        const r = await fetch('/ua/ajax', {method: 'POST', body: new URLSearchParams({method: 'getStreets'}),
            headers: {'X-CSRF-Token': token, 'X-Requested-With': 'XMLHttpRequest'}})
        try { return await r.json() } catch (e) { return {} }
    }""")
    return res.get("streets") if isinstance(res, dict) and isinstance(res.get("streets"), dict) else {}


def file_id(city: str) -> str:
    return hashlib.sha1(city.encode("utf-8")).hexdigest()[:12]


def load_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path: str, data) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))


def crawl(pages: dict, streets_by_region: dict, budget: float) -> None:
    """Довідник будинків усіх регіонів потроху: out/houses/<регіон>/<id міста>.json = {вулиця: {будинок: група}}.
    out/houses/state.json = {"регіон|місто|вулиця": час проходу}. Спершу ще не пройдені
    (Київ, потім міста області від найбільших), далі — старші за тиждень"""
    state = load_json("out/houses/state.json", {})
    now = time.time()
    todo = []
    for rank, region in enumerate(["k", "kr"]):
        cities = streets_by_region.get(region) or {}
        for city in sorted(cities, key=lambda c: -len(cities[c])):
            for street in cities[city]:
                key = f"{region}|{city}|{street}"
                seen = state.get(key, 0)
                if now - seen > RECRAWL_DAYS * 86400:
                    todo.append((seen > 0, seen, rank, region, city, street))
    todo.sort(key=lambda t: (t[0], t[1], t[2]))
    # Вулиці, які люди вже відкривали у «Світлі», — першими
    wanted = set()
    if os.environ.get("WANTED_URL"):
        try:
            with urllib.request.urlopen(os.environ["WANTED_URL"], timeout=15) as r:
                wanted = {k for k in json.load(r) if isinstance(k, str)}
        except Exception as e:  # noqa: BLE001 — без черги просто йдемо за порядком
            print("черга бажаних недоступна:", e)
    if wanted:
        todo.sort(key=lambda t: f"{t[3]}|{t[4]}|{t[5]}" not in wanted)
        print("довідник: бажаних вулиць", sum(f"{t[3]}|{t[4]}|{t[5]}" in wanted for t in todo))
    print("довідник: вулиць у черзі", len(todo))
    shards: dict = {}
    done = 0
    started = time.time()
    for _, _, _, region, city, street in todo:
        if time.time() - started > budget:
            break
        page = pages.get(region)
        if not page:
            continue
        res = page.evaluate(HOME_NUM_JS, {"city": None if region == "k" else city, "street": street})
        if not isinstance(res, dict) or res.get("error"):
            print("getHomeNum помилка:", city, street, str(res)[:120])
            break  # імовірно, Imperva — решту наступного разу
        houses = {}
        for num, info in (res.get("data") or {}).items():
            if not isinstance(info, dict):
                continue
            reasons = info.get("sub_type_reason") or []
            m = re.match(r"GPV(\d+\.\d+)", str(reasons[0] if reasons else ""))
            if m:
                houses[num] = m.group(1)
        path = f"out/houses/{region}/{file_id(city)}.json"
        if path not in shards:
            shards[path] = load_json(path, {})
        shards[path][street] = houses
        state[f"{region}|{city}|{street}"] = int(time.time())
        done += 1
        page.wait_for_timeout(150)
    for path, data in shards.items():
        save_json(path, data)
    save_json("out/houses/state.json", state)
    print("довідник: пройдено вулиць", done, "за", int(time.time() - started), "с")


def main() -> int:
    streets = json.loads(os.environ.get("STREETS") or "[]")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page, fact = open_page(browser, URL)
        # Оголошення на сторінці (екстренні відключення, графіки не діють) — текст як є
        try:
            notice = page.evaluate(
            """() => {
                const re = /екстрен|аварійн|графік[иів]* не (діють|застосов)|без застосування графік/i
                const els = [...document.querySelectorAll('h1, h2, h3, p, div, span, strong')]
                const hit = els.find(el => el.children.length < 3 && re.test(el.textContent || '') && (el.textContent || '').trim().length < 400)
                return hit ? hit.textContent.replace(/\\s+/g, ' ').trim() : null
            }"""
            )
            title = page.title()
        except PlaywrightError as e:  # сторінка ще в навігації після таймауту
            print("сторінка недоступна:", str(e).splitlines()[0])
            notice, title = None, ""
        krem_ok = bool(fact)
        if not fact:
            try:
                html = page.content()
            except PlaywrightError:
                html = ""
            print("не отримав fact", title, len(html), "fact=" in html, notice)
            # Що є на сторінці навколо слова fact — щоб підлаштувати розбір
            i = html.find("fact")
            print(html[max(0, i - 200): i + 300] if i >= 0 else "слова fact немає")
            fact = {}

        days = {}
        for ts, day in (fact.get("data") or {}).items():
            try:
                date = datetime.fromtimestamp(int(ts), KYIV).date().isoformat()
            except (TypeError, ValueError):
                continue
            if isinstance(day, dict):
                days[date] = halves_of(day)

        # Будинки вулиць: група й поточне відключення. Назви вулиці в ДТЕК бувають різні
        # («вул. Бабкіна», «вул. Бабкіна Олега»…) — беремо всі збіги з довідника сторінки
        addresses = {}
        # Без сторінки (заглушка) адреси не зібрати — schedule.json лишаємо попередній
        for s in (streets if krem_ok else []):
            cands = page.evaluate(
                """({city, street}) => {
                    const all = (window.DisconSchedule && window.DisconSchedule.streets) || {}
                    const norm = (t) => t.toLowerCase().replace(/^(м|с|смт|вул|просп|пров|бульв)\\.?\\s*/, '').trim()
                    const cities = Object.keys(all).filter(k => norm(k) === norm(city) || k === city)
                    const out = []
                    for (const c of cities) for (const st of all[c] || []) if (norm(st).includes(norm(street))) out.push([c, st])
                    return out
                }""",
                {"city": s["city"], "street": s["street"]},
            ) or [[s["city"], s["street"]]]
            print("варіанти адреси:", json.dumps(cands, ensure_ascii=False))
            houses = {}
            errors = []
            for city, street in cands:
                res = page.evaluate(
                    """async ({city, street}) => {
                        const token = document.querySelector('meta[name="csrf-token"]')?.content || ''
                        const body = new URLSearchParams({
                            method: 'getHomeNum',
                            'data[0][name]': 'city', 'data[0][value]': city,
                            'data[1][name]': 'street', 'data[1][value]': street,
                        })
                        const r = await fetch('/ua/ajax', {
                            method: 'POST', body,
                            headers: {'X-CSRF-Token': token, 'X-Requested-With': 'XMLHttpRequest'},
                        })
                        try { return await r.json() } catch (e) { return {error: String(r.status)} }
                    }""",
                    {"city": city, "street": street},
                )
                for num, info in ((res or {}).get("data") or {}).items():
                    if not isinstance(info, dict):
                        continue
                    reasons = info.get("sub_type_reason") or []
                    group = reasons[0] if isinstance(reasons, list) and reasons else None
                    m = re.match(r"GPV(\d+\.\d+)", str(group or ""))
                    outage = None
                    if info.get("start_date") or info.get("sub_type"):
                        outage = {
                            "type": str(info.get("type") or ""),
                            "reason": str(info.get("sub_type") or ""),
                            "start": str(info.get("start_date") or ""),
                            "end": str(info.get("end_date") or ""),
                        }
                    key = num if len(cands) == 1 else f"{street}, {num}"
                    houses[key] = {"group": m.group(1) if m else group, "outage": outage, "street": street}
                if (res or {}).get("error"):
                    errors.append(str(res["error"]))
            addresses[s["key"]] = {
                "houses": houses,
                "error": None if houses else (", ".join(errors) or "будинків не знайдено"),
            }
        # Довідник будинків: свіжий (молодший за добу) — беремо попередній, інакше збираємо заново
        catalog = previous_catalog()
        cities = sorted({s["city"] for s in streets})
        age = time.time() - (catalog or {}).get("built", 0)
        empty = not catalog or any(not v for v in catalog.get("cities", {}).values())
        if krem_ok and cities and (empty or age > CATALOG_EVERY or sorted(catalog.get("cities", {})) != cities):
            catalog = {"version": 1, "built": int(time.time()), "cities": build_catalog(page, cities)}
        # Київ: графіки груп і вулиці; довідник будинків обох регіонів — потроху
        kpage, kfact = open_page(browser, KYIV_URL)
        kyiv = {
            "version": 1,
            "region": "k",
            "fetched_at": datetime.now(KYIV).isoformat(timespec="seconds"),
            "dtek_updated": (kfact or {}).get("update"),
            "days": days_of(kfact),
        }
        streets_by_region = {"kr": streets_of(page) if krem_ok else {}, "k": streets_of(kpage) if kfact else {}}
        for region, cities in streets_by_region.items():
            if cities:
                save_json(f"out/streets-{region}.json", {c: {"file": file_id(c), "streets": s} for c, s in cities.items()})
            print("вулиці", region, "міст", len(cities), "вулиць", sum(len(s) for s in cities.values()))
        try:
            crawl({"kr": page if krem_ok else None, "k": kpage if kfact else None}, streets_by_region, CRAWL_SECONDS)
        except Exception as e:  # noqa: BLE001 — довідник не має зірвати графіки
            print("довідник: збій", e)
        browser.close()

    if kyiv["days"]:
        save_json("out/kyiv.json", kyiv)

    out = {
        "version": 1,
        "region": "kr",
        "fetched_at": datetime.now(KYIV).isoformat(timespec="seconds"),
        "dtek_updated": fact.get("update"),
        "page_title": title,
        "notice": notice,
        "days": days,
        "addresses": addresses,
    }
    os.makedirs("out", exist_ok=True)
    if krem_ok:
        with open("out/schedule.json", "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    if catalog:
        with open("out/catalog.json", "w", encoding="utf-8") as f:
            json.dump(catalog, f, ensure_ascii=False, separators=(",", ":"))
    print("днів:", list(days), "груп:", len(next(iter(days.values()), {})), "адрес:", {k: len(v["houses"]) for k, v in addresses.items()})
    # Закритий сайт — не збій: лишається попередній графік, застосунок сам пише, на яку він годину.
    # Червоний запуск (і лист від GitHub) — лише коли сторінка є, а графіка на ній не знайти
    if not krem_ok:
        print("::warning::ДТЕК КРЕМ: сайт не відкрився, schedule.json лишився попереднім")
    if BROKEN:
        print("::error::Сторінка ДТЕК відкрилась, але графіка не знайдено — перевірити формат:", ", ".join(sorted(BROKEN)))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
