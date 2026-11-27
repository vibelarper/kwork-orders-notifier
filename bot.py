#!/usr/bin/env python3
"""
Telegram-бот для мониторинга новых заказов на бирже Kwork.
Работает на стандартной библиотеке Python (без установки пакетов).

Команды в Telegram:
  /start   — включить уведомления (chat_id сохраняется автоматически)
  /stop    — поставить уведомления на паузу
  /check   — проверить биржу прямо сейчас (пришлёт 5 свежих заказов)
  /filters — включить/выключить направления кнопками
  /status  — текущее состояние бота
"""

import html
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

from parser import (
    BASE_DIR,
    CONFIG_PATH,
    clean_text,
    fetch_category_projects,
    format_price,
    load_config,
    load_seen,
    match_profile,
    save_seen,
)

STATE_PATH = BASE_DIR / "bot_state.json"


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"chat_id": None, "active": True, "disabled_profiles": []}


def save_state(state: dict) -> None:
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


class TgBot:
    def __init__(self, token: str):
        self.token = token.strip()
        self.api = f"https://api.telegram.org/bot{self.token}"

    def call(self, method: str, params: dict | None = None, timeout: int = 35) -> dict:
        data = urllib.parse.urlencode(params or {}).encode("utf-8")
        req = urllib.request.Request(f"{self.api}/{method}", data=data, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def send(self, chat_id: int | str, text: str, reply_markup: dict | None = None) -> None:
        params = {
            "chat_id": str(chat_id),
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }
        if reply_markup:
            params["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        try:
            self.call("sendMessage", params, timeout=15)
        except Exception as e:
            print(f"[Telegram send error] {e}")

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        try:
            self.call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text}, timeout=10)
        except Exception:
            pass

    def edit_markup(self, chat_id: int | str, message_id: int, reply_markup: dict) -> None:
        try:
            self.call(
                "editMessageReplyMarkup",
                {
                    "chat_id": str(chat_id),
                    "message_id": str(message_id),
                    "reply_markup": json.dumps(reply_markup, ensure_ascii=False),
                },
                timeout=10,
            )
        except Exception:
            pass


def format_order_message(project: dict, profile: dict, max_len: int = 280) -> tuple[str, dict]:
    pid = project["id"]
    title = clean_text(project.get("name", "Без названия"))
    desc = clean_text(project.get("description", ""))
    if len(desc) > max_len:
        desc = desc[:max_len].rstrip() + "…"
    price = format_price(project)
    offers = project.get("kwork_count", 0)
    link = f"https://kwork.ru/projects/{pid}/view"

    text = (
        f"<b>{html.escape(profile['name'])}</b>\n"
        f"<b>{html.escape(title)}</b>\n\n"
        f"💰 Бюджет: <b>{html.escape(price)}</b>\n"
        f"👥 Откликов: {offers}\n\n"
        f"{html.escape(desc)}"
    )
    kb = {"inline_keyboard": [[{"text": "🔗 Открыть заказ на Kwork", "url": link}]]}
    return text, kb


def build_filters_keyboard(cfg: dict, state: dict) -> dict:
    disabled = set(state.get("disabled_profiles", []))
    rows = []
    for idx, prof in enumerate(cfg.get("profiles", [])):
        name = prof["name"]
        on = name not in disabled
        label = f"{'✅' if on else '❌'} {name}"
        rows.append([{"text": label, "callback_data": f"toggle:{idx}"}])
    return {"inline_keyboard": rows}


def get_active_profiles(cfg: dict, state: dict) -> list[dict]:
    disabled = set(state.get("disabled_profiles", []))
    return [p for p in cfg.get("profiles", []) if p["name"] not in disabled]


def scan_kwork(cfg: dict, state: dict, seen: set[int], ignore_seen: bool = False) -> list[tuple[dict, dict]]:
    profiles = get_active_profiles(cfg, state)
    if not profiles:
        return []
    cat_ids = sorted({c for p in profiles for c in p.get("categories", [])})
    found = []
    for cid in cat_ids:
        try:
            projects = fetch_category_projects(cid)
        except Exception as e:
            print(f"[Kwork ошибка категории {cid}] {e}")
            continue
        for proj in projects:
            pid = int(proj.get("id") or 0)
            if not pid:
                continue
            if not ignore_seen and pid in seen:
                continue
            seen.add(pid)
            prof = match_profile(proj, profiles)
            if prof:
                found.append((proj, prof))
        time.sleep(0.4)
    save_seen(seen)
    return found


def monitor_loop(bot: TgBot, state_lock: threading.Lock) -> None:
    seen = load_seen()
    first_run = len(seen) == 0

    while True:
        try:
            cfg = load_config()
            interval = max(30, int(cfg.get("check_interval_seconds", 120)))
            with state_lock:
                state = load_state()
                chat_id = state.get("chat_id") or cfg.get("notifications", {}).get("telegram", {}).get("chat_id")
                active = state.get("active", True)

            if chat_id and active:
                found = scan_kwork(cfg, state, seen, ignore_seen=False)
                max_len = int(cfg.get("max_description_length", 280))
                if first_run:
                    # При самом первом запуске не спамим десятками старых заказов —
                    # только запоминаем ID и шлём 3 самых свежих для примера
                    if found:
                        bot.send(
                            chat_id,
                            f"🔎 Мониторинг запущен! Нашёл {len(found)} текущих заказов — показываю 3 свежих, дальше буду присылать только новые:",
                        )
                        for proj, prof in found[:3]:
                            txt, kb = format_order_message(proj, prof, max_len)
                            bot.send(chat_id, txt, kb)
                    first_run = False
                else:
                    if found:
                        print(f"[{datetime.now():%H:%M:%S}] Новых заказов отправлено в Telegram: {len(found)}")
                        for proj, prof in found:
                            txt, kb = format_order_message(proj, prof, max_len)
                            bot.send(chat_id, txt, kb)
                            time.sleep(0.3)
        except Exception as e:
            print(f"[Monitor error] {e}")
            interval = 60

        time.sleep(interval)


def main() -> None:
    cfg = load_config()
    tg_cfg = cfg.get("notifications", {}).get("telegram", {})
    token = (tg_cfg.get("bot_token") or "").strip()
    if not token:
        print("ОШИБКА: не указан bot_token в config.json!")
        print("Получите токен у @BotFather в Telegram и вставьте в config.json -> notifications.telegram.bot_token")
        return

    bot = TgBot(token)
    me = bot.call("getMe", timeout=15)
    username = me.get("result", {}).get("username", "unknown")
    print(f"[{datetime.now():%H:%M:%S}] Telegram-бот @{username} запущен!")
    print(f"Откройте в Telegram https://t.me/{username} и нажмите /start")

    state_lock = threading.Lock()
    if tg_cfg.get("chat_id"):
        with state_lock:
            st = load_state()
            if not st.get("chat_id"):
                st["chat_id"] = str(tg_cfg["chat_id"])
                save_state(st)

    t = threading.Thread(target=monitor_loop, args=(bot, state_lock), daemon=True)
    t.start()

    offset = 0
    while True:
        try:
            res = bot.call("getUpdates", {"timeout": 25, "offset": offset}, timeout=35)
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1

                if "callback_query" in upd:
                    cq = upd["callback_query"]
                    data = cq.get("data", "")
                    msg = cq.get("message", {})
                    cid = msg.get("chat", {}).get("id")
                    mid = msg.get("message_id")
                    if data.startswith("toggle:") and cid and mid:
                        idx = int(data.split(":")[1])
                        cfg = load_config()
                        profs = cfg.get("profiles", [])
                        if 0 <= idx < len(profs):
                            pname = profs[idx]["name"]
                            with state_lock:
                                st = load_state()
                                dis = set(st.get("disabled_profiles", []))
                                if pname in dis:
                                    dis.remove(pname)
                                    ans = f"Включено: {pname}"
                                else:
                                    dis.add(pname)
                                    ans = f"Выключено: {pname}"
                                st["disabled_profiles"] = sorted(dis)
                                save_state(st)
                            bot.answer_callback(cq["id"], ans)
                            bot.edit_markup(cid, mid, build_filters_keyboard(cfg, st))
                    continue

                msg = upd.get("message")
                if not msg:
                    continue
                chat_id = msg["chat"]["id"]
                text = (msg.get("text") or "").strip()

                if text.startswith("/start"):
                    with state_lock:
                        st = load_state()
                        st["chat_id"] = chat_id
                        st["active"] = True
                        save_state(st)
                    cfg = load_config()
                    bot.send(
                        chat_id,
                        "✅ <b>Готово! Я подписал вас на новые заказы с Kwork.</b>\n\n"
                        "Отслеживаю ваши направления:\n"
                        + "\n".join(f"• {p['name']}" for p in get_active_profiles(cfg, st))
                        + "\n\n<b>Команды:</b>\n"
                        "/check — проверить биржу прямо сейчас\n"
                        "/filters — включить/выключить направления\n"
                        "/status — статус мониторинга\n"
                        "/stop — поставить на паузу",
                    )

                elif text.startswith("/stop"):
                    with state_lock:
                        st = load_state()
                        st["active"] = False
                        save_state(st)
                    bot.send(chat_id, "⏸ Уведомления на паузе. Чтобы снова включить, нажмите /start.")

                elif text.startswith("/status"):
                    cfg = load_config()
                    with state_lock:
                        st = load_state()
                    profs = get_active_profiles(cfg, st)
                    interval = cfg.get("check_interval_seconds", 120)
                    bot.send(
                        chat_id,
                        f"Статус: {'🟢 Работает' if st.get('active', True) else '⏸ На паузе'}\n"
                        f"Интервал проверки: каждые {interval} сек.\n"
                        f"Активные направления:\n"
                        + ("\n".join(f"• {p['name']}" for p in profs) or "• Нет активных (включите в /filters)"),
                    )

                elif text.startswith("/filters"):
                    cfg = load_config()
                    with state_lock:
                        st = load_state()
                    bot.send(
                        chat_id,
                        "Выберите направления, по которым присылать заказы:",
                        build_filters_keyboard(cfg, st),
                    )

                elif text.startswith("/check"):
                    bot.send(chat_id, "🔎 Проверяю биржу Kwork…")
                    cfg = load_config()
                    with state_lock:
                        st = load_state()
                    seen = load_seen()
                    found = scan_kwork(cfg, st, seen, ignore_seen=True)
                    max_len = int(cfg.get("max_description_length", 280))
                    if not found:
                        bot.send(chat_id, "Пока подходящих заказов на первой странице нет.")
                    else:
                        bot.send(chat_id, f"Нашёл {len(found)} актуальных заказов. Показываю 5 свежих:")
                        for proj, prof in found[:5]:
                            txt, kb = format_order_message(proj, prof, max_len)
                            bot.send(chat_id, txt, kb)
                            time.sleep(0.3)

        except KeyboardInterrupt:
            print("\nБот остановлен.")
            break
        except Exception as e:
            print(f"[Polling error] {e}")
            time.sleep(5)


if __name__ == "__main__":
    main()
