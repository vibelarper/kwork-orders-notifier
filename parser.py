#!/usr/bin/env python3
"""
Парсер биржи Kwork (https://kwork.ru/projects) для отслеживания новых заказов
по вашим кворкам: Telegram-боты, игры на Unity и создание/доработка сайтов.

Запуск:
    python parser.py           # постоянный мониторинг на ПК
    python parser.py --once    # одна проверка и выход
    python parser.py --once --ci  # режим для GitHub Actions (уведомления в Telegram)
"""

import argparse
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

try:
    import winsound
except ImportError:
    winsound = None

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
SEEN_PATH = BASE_DIR / "seen_projects.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9",
}


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    # Переменные окружения (GitHub Secrets / .env) имеют приоритет над config.json
    env_token = os.environ.get("TG_BOT_TOKEN", "").strip()
    env_chat = os.environ.get("TG_CHAT_ID", "").strip()
    if env_token and env_chat:
        tg = cfg.setdefault("notifications", {}).setdefault("telegram", {})
        tg["enabled"] = True
        tg["bot_token"] = env_token
        tg["chat_id"] = env_chat
    return cfg


def load_seen() -> set[int]:
    if not SEEN_PATH.exists():
        return set()
    try:
        with open(SEEN_PATH, "r", encoding="utf-8") as f:
            return set(int(x) for x in json.load(f))
    except Exception:
        return set()


def save_seen(seen: set[int]) -> None:
    recent = sorted(seen)[-3000:]
    with open(SEEN_PATH, "w", encoding="utf-8") as f:
        json.dump(recent, f)


def clean_text(raw: str) -> str:
    if not raw:
        return ""
    text = html.unescape(raw)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def fetch_category_projects(cat_id: int) -> list[dict]:
    url = f"https://kwork.ru/projects?c={cat_id}"
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=20) as resp:
        page = resp.read().decode("utf-8", errors="ignore")

    m = re.search(r"window\.stateData\s*=\s*(\{.*?\});", page, re.S)
    if not m:
        return []
    data = json.loads(m.group(1))
    wants = (
        data.get("wantsListData", {}).get("pagination", {}).get("data")
        or data.get("wants")
        or []
    )
    return wants if isinstance(wants, list) else []


def match_profile(project: dict, profiles: list[dict]) -> dict | None:
    cat_id = int(project.get("category_id") or 0)
    title = clean_text(project.get("name", ""))
    desc = clean_text(project.get("description", ""))
    haystack = f"{title} {desc}".lower()

    for prof in profiles:
        if cat_id and prof.get("categories") and cat_id not in prof["categories"]:
            continue
        excludes = [k.lower() for k in prof.get("exclude_keywords", [])]
        if any(ex in haystack for ex in excludes):
            continue
        keywords = [k.lower() for k in prof.get("keywords", [])]
        if not keywords or any(kw in haystack for kw in keywords):
            return prof
    return None


def format_price(project: dict) -> str:
    p1 = project.get("priceLimit")
    p2 = project.get("possiblePriceLimit")
    try:
        v1 = int(float(p1)) if p1 else 0
    except Exception:
        v1 = 0
    try:
        v2 = int(float(p2)) if p2 else 0
    except Exception:
        v2 = 0
    if v1 and v2 and v2 > v1:
        return f"до {v1:,} ₽ (макс. {v2:,} ₽)".replace(",", " ")
    if v1:
        return f"до {v1:,} ₽".replace(",", " ")
    return "не указан"


def send_windows_toast(title: str, body: str) -> None:
    if sys.platform != "win32":
        return
    t = html.escape(title[:80])
    b = html.escape(body[:200])
    ps = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
        "ContentType = WindowsRuntime] | Out-Null; "
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, "
        "ContentType = WindowsRuntime] | Out-Null; "
        f"$xml = '<toast><visual><binding template=\"ToastText02\">"
        f"<text id=\"1\">{t}</text><text id=\"2\">{b}</text>"
        f"</binding></visual></toast>'; "
        "$doc = New-Object Windows.Data.Xml.Dom.XmlDocument; "
        "$doc.LoadXml($xml); "
        "$toast = New-Object Windows.UI.Notifications.ToastNotification $doc; "
        "[Windows.UI.Notifications.ToastNotificationManager]::"
        "CreateToastNotifier('Kwork Parser').Show($toast)"
    )
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=6,
        )
    except Exception:
        pass


def send_telegram(tg_cfg: dict, text: str, link: str | None = None) -> None:
    token = (tg_cfg.get("bot_token") or "").strip()
    chat_id = str(tg_cfg.get("chat_id") or "").strip()
    if not token or not chat_id:
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }
    if link:
        data["reply_markup"] = json.dumps(
            {"inline_keyboard": [[{"text": "🔗 Открыть заказ на Kwork", "url": link}]]},
            ensure_ascii=False,
        )
    payload = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15):
            pass
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="ignore")
        print(f"[Telegram ошибка] {e} | {body}")
    except Exception as e:
        print(f"[Telegram ошибка] {e}")


def notify(project: dict, profile: dict, cfg: dict, silent: bool = False, ci_mode: bool = False) -> None:
    pid = project["id"]
    title = clean_text(project.get("name", "Без названия"))
    desc = clean_text(project.get("description", ""))
    max_len = int(cfg.get("max_description_length", 280))
    if len(desc) > max_len:
        desc = desc[:max_len].rstrip() + "…"
    price = format_price(project)
    offers = project.get("kwork_count", 0)
    link = f"https://kwork.ru/projects/{pid}/view"
    prof_name = profile["name"]
    notif = cfg.get("notifications", {})

    if notif.get("console", True):
        print("=" * 72)
        print(f"{prof_name} | {price} | Откликов: {offers}")
        print(f"Название: {title}")
        if desc:
            print(f"Описание: {desc}")
        print(f"Ссылка:   {link}")

    if silent:
        return

    if not ci_mode:
        if notif.get("sound", True) and winsound:
            try:
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            except Exception:
                pass
        if notif.get("windows_toast", True):
            send_windows_toast(f"{prof_name} ({price})", f"{title}\n{link}")

    tg = notif.get("telegram", {})
    if tg.get("enabled"):
        tg_msg = (
            f"<b>{html.escape(prof_name)}</b>\n"
            f"<b>{html.escape(title)}</b>\n\n"
            f"💰 Бюджет: <b>{html.escape(price)}</b>\n"
            f"👥 Откликов: {offers}\n\n"
            f"{html.escape(desc)}"
        )
        send_telegram(tg, tg_msg, link=link)
        time.sleep(0.35)


def check_once(cfg: dict, seen: set[int], first_run: bool, ci_mode: bool = False) -> int:
    profiles = cfg.get("profiles", [])
    cat_ids = sorted({c for p in profiles for c in p.get("categories", [])})
    matched_new = []

    for cid in cat_ids:
        try:
            projects = fetch_category_projects(cid)
        except Exception as e:
            print(f"[Ошибка категории {cid}] {e}")
            continue

        for proj in projects:
            pid = int(proj.get("id") or 0)
            if not pid or pid in seen:
                continue
            seen.add(pid)
            prof = match_profile(proj, profiles)
            if prof:
                matched_new.append((proj, prof))
        time.sleep(0.5)

    save_seen(seen)

    if first_run:
        if matched_new:
            print(f"\nНайдено актуальных подходящих заказов сейчас: {len(matched_new)}")
            if ci_mode:
                tg = cfg.get("notifications", {}).get("telegram", {})
                if tg.get("enabled"):
                    send_telegram(
                        tg,
                        f"✅ <b>Мониторинг Kwork 24/7 запущен на GitHub Actions!</b>\n"
                        f"Сейчас на бирже {len(matched_new)} подходящих заказов. "
                        f"Показываю 3 свежих, дальше буду присылать только новые каждые 5 минут:",
                    )
                for proj, prof in matched_new[:3]:
                    notify(proj, prof, cfg, silent=False, ci_mode=True)
            else:
                print("Показываю последние 5 (дальше будут приходить уведомления только о новых):\n")
                for proj, prof in matched_new[:5]:
                    notify(proj, prof, cfg, silent=True)
        else:
            print("Подходящих заказов на первой странице пока нет. Жду новые...")
    else:
        for proj, prof in matched_new:
            notify(proj, prof, cfg, silent=False, ci_mode=ci_mode)

    return len(matched_new)


def main() -> None:
    ap = argparse.ArgumentParser(description="Парсер новых заказов с биржи Kwork")
    ap.add_argument("--once", action="store_true", help="Проверить один раз и выйти")
    ap.add_argument("--ci", action="store_true", help="Режим GitHub Actions (уведомления в Telegram)")
    ap.add_argument("--reset", action="store_true", help="Сбросить историю просмотренных заказов")
    args = ap.parse_args()

    if args.reset and SEEN_PATH.exists():
        SEEN_PATH.unlink()

    cfg = load_config()
    seen = load_seen()
    first_run = len(seen) == 0
    interval = max(30, int(cfg.get("check_interval_seconds", 120)))

    print(f"[{datetime.now():%H:%M:%S}] Kwork Parser запущен. Интервал: {interval} сек.")
    print("Отслеживаемые направления:", ", ".join(p["name"] for p in cfg.get("profiles", [])))

    if args.once:
        check_once(cfg, seen, first_run=first_run, ci_mode=args.ci)
        return

    while True:
        try:
            cfg = load_config()
            count = check_once(cfg, seen, first_run=first_run, ci_mode=args.ci)
            if not first_run:
                print(f"[{datetime.now():%H:%M:%S}] Проверено. Новых подходящих заказов: {count}")
            first_run = False
        except KeyboardInterrupt:
            print("\nОстановлено пользователем.")
            break
        except Exception as e:
            print(f"[{datetime.now():%H:%M:%S}] Ошибка цикла: {e}")

        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            print("\nОстановлено пользователем.")
            break


if __name__ == "__main__":
    main()
