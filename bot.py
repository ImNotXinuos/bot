import urllib.parse
import hmac
import hashlib
import json
# -*- coding: utf-8 -*-
"""
Telegram-бот для розыгрышей в любом канале (мульти-пользовательский сервис).

Любой пользователь может:
  • Добавить бота администратором в свой канал (с правом публикации).
  • Зайти в бота, нажать /new, указать ссылку или юзернейм своего канала (@channel).
  • Бот проверяет права в этом канале и создаёт конкурс именно туда!
  • Каждый видит в /list только свои розыгрыши.

Возможности розыгрышей:
  • Быстрый розыгрыш — побеждает первый нажавший.
  • Обычный розыгрыш (со счётчиком на кнопке).
  • Завершение по достижению нужного количества участников или по таймеру.
  • Автоматический выбор победителей, редактирование поста и рассылка уведомлений.
  • Встроенный веб-сервер для бесплатного тарифа Render (Web Service).
"""

import asyncio
from datetime import datetime, timedelta
import html
import re
import logging
import os
import random
import sqlite3
from zoneinfo import ZoneInfo

from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    MenuButtonWebApp,
    WebAppInfo,
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# ───────────────────────── конфигурация ─────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DEFAULT_CHANNEL_ID = os.getenv("CHANNEL_ID", "").strip()
TZ_NAME = os.getenv("TIMEZONE", "Europe/Moscow").strip()
try:
    TZ = ZoneInfo(TZ_NAME)
except Exception:
    TZ = ZoneInfo("Europe/Moscow")

CHECK_SUBSCRIPTION = os.getenv("CHECK_SUBSCRIPTION", "true").lower() in ("1", "true", "yes")
DB_PATH = os.getenv("DB_PATH", "giveaways.db").strip()
BOT_USERNAME = ""  # сохраняется автоматически при старте бота
DEFAULT_RESULTS_PHOTO = "https://iili.io/oztdSI9.jpg"
RESULTS_PHOTO = os.getenv("RESULTS_PHOTO", "").strip() or DEFAULT_RESULTS_PHOTO
OWNER_ID_RAW = os.getenv("OWNER_ID", "8032155670").strip()
OWNER_ID = int(OWNER_ID_RAW) if OWNER_ID_RAW.isdigit() else 8032155670  # Telegram ID владельца бота

if not BOT_TOKEN:
    raise SystemExit("Заполните BOT_TOKEN в переменных окружения на Render!")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("giveaway")

# ───────────────────────── база данных ─────────────────────────
db = sqlite3.connect(DB_PATH, check_same_thread=False)
def dict_factory(cursor, row):
    return {col[0]: row[idx] for idx, col in enumerate(cursor.description)}
db.row_factory = dict_factory
try:
    db.execute("PRAGMA journal_mode=WAL;")
    db.execute("PRAGMA synchronous=NORMAL;")
except Exception as e:
    pass
db.executescript("""
CREATE TABLE IF NOT EXISTS giveaways (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id       TEXT NOT NULL,              -- @channel или -100...
    kind             TEXT NOT NULL,              -- 'quick' | 'normal'
    text             TEXT NOT NULL,
    photo            TEXT,                       -- file_id картинки
    button           TEXT NOT NULL,
    winners_cnt      INTEGER NOT NULL DEFAULT 1,
    max_participants INTEGER,                    -- лимит участников (если достигнут - финал)
    post_at          INTEGER,                    -- unix-время публикации
    end_at           INTEGER,                    -- unix-время итогов
    status           TEXT NOT NULL,              -- scheduled | active | finished | cancelled
    message_id       INTEGER,
    created_by       INTEGER
);
CREATE TABLE IF NOT EXISTS participants (
    giveaway_id INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    name        TEXT,
    joined_at   INTEGER,
    is_winner   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (giveaway_id, user_id)
);
""")
db.commit()

# Безопасные миграции старых БД.
# Проверяем PRAGMA table_info вместо "ALTER ...; except: pass":
# так мы гарантированно добавляем отсутствующие столбцы, включая sub_targets_json.
def ensure_column(table: str, column: str, definition: str) -> None:
    allowed = {
        "giveaways": {
            "max_participants", "channel_id", "extra_channels",
            "sub_targets_json", "post_messages", "created_by",
        },
        "participants": {"ip_address", "device_id"},
    }
    if table not in allowed or column not in allowed[table]:
        raise ValueError(f"Недопустимая миграция: {table}.{column}")

    existing = {
        row["name"]
        for row in db.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column not in existing:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        db.commit()
        log.info("Миграция SQLite: добавлен столбец %s.%s", table, column)


ensure_column("giveaways", "max_participants", "INTEGER")
ensure_column("giveaways", "channel_id", "TEXT NOT NULL DEFAULT ''")
ensure_column("giveaways", "created_by", "INTEGER")
ensure_column("giveaways", "extra_channels", "TEXT DEFAULT ''")
ensure_column("giveaways", "sub_targets_json", "TEXT DEFAULT ''")
ensure_column("giveaways", "post_messages", "TEXT DEFAULT ''")
ensure_column("participants", "ip_address", "TEXT")
ensure_column("participants", "device_id", "TEXT")


def now_ts() -> int:
    return int(datetime.now(TZ).timestamp())


def fmt_ts(ts: int) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m.%Y %H:%M")



def parse_channels(raw: str) -> list[str]:
    if not raw:
        return []
    res = []
    for ch in re.split(r'[,\s]+', str(raw).strip()):
        ch = ch.strip()
        if ch and ch not in res:
            res.append(ch)
    return res

def parse_dt(s: str) -> int | None:
    s = s.strip()
    s = re.sub(r'[/_\-]', '.', s)
    s = re.sub(r'\s+', ' ', s)

    now = datetime.now(TZ)
    # Если введено только время, например 21:00 или 20.00
    m_time = re.fullmatch(r'(\d{1,2})[:.](\d{2})', s)
    if m_time:
        hour, minute = int(m_time.group(1)), int(m_time.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target.timestamp() <= now.timestamp():
                target += timedelta(days=1)
            return int(target.timestamp())

    # Если введена только дата без времени: например 25.12 или 25.12.2026
    for f_date in ("%d.%m.%Y", "%d.%m.%y", "%d.%m"):
        try:
            dt = datetime.strptime(s, f_date)
            if "%Y" not in f_date and "%y" not in f_date:
                dt = dt.replace(year=now.year)
            dt = dt.replace(hour=23, minute=59, tzinfo=TZ)
            return int(dt.timestamp())
        except ValueError:
            pass

    for f in ("%d.%m.%Y %H:%M", "%d.%m.%y %H:%M", "%d.%m %H:%M",
              "%d.%m.%Y %H.%M", "%d.%m.%y %H.%M", "%d.%m %H.%M"):
        try:
            dt = datetime.strptime(s, f)
            if "%Y" not in f and "%y" not in f:
                dt = dt.replace(year=now.year)
            return int(dt.replace(tzinfo=TZ).timestamp())
        except ValueError:
            continue
    return None


def get_ga(gid: int):
    return db.execute("SELECT * FROM giveaways WHERE id=?", (gid,)).fetchone()


def count_participants(gid: int) -> int:
    return db.execute("SELECT COUNT(*) AS cnt FROM participants WHERE giveaway_id=?", (gid,)).fetchone()["cnt"]


def winners_of(gid: int):
    return db.execute("SELECT * FROM participants WHERE giveaway_id=? AND is_winner=1 "
                      "ORDER BY joined_at", (gid,)).fetchall()


def mention(user_id: int, name: str | None) -> str:
    safe = html.escape(name or "Победитель")
    return f'<a href="tg://user?id={user_id}">{safe}</a>'


def winners_report(gid: int) -> str:
    ws = winners_of(gid)
    if not ws:
        return "Участников не было."
    title = "🏆 Победитель" if len(ws) == 1 else "🏆 Победители"
    lines = [f"<b>{title}:</b>"]
    for i, w in enumerate(ws, 1):
        lines.append(f"{i}. {mention(w['user_id'], w['name'])}")
    return "\n".join(lines)


# ───────────────────────── оформление поста ─────────────────────────
def post_caption(ga) -> str:
    body = ga["text"] or ""
    # Не показываем служебную строку о времени для отписания ни в одном типе конкурса.
    body = re.sub(r"(?im)^[^\\n]*время\\s+для\\s+отписания[^\\n]*(?:\\n|$)", "", body).strip()
    if ga["kind"] == "quick":
        body += "\n\n⚡ <b>Быстрый розыгрыш:</b> побеждает первый, кто нажмёт кнопку!"
    else:
        body += f"\n\n🎁 Победителей: <b>{ga['winners_cnt']}</b>"
        if ga.get("max_participants"):
            body += f"\n🎯 Лимит участников: <b>{ga['max_participants']}</b>"
        sub_raw = ga.get("sub_targets_json") or ""
        if sub_raw:
            try:
                targets = json.loads(sub_raw) if isinstance(sub_raw, str) else sub_raw
                for ch, info in targets.items():
                    if not isinstance(info, dict):
                        info = {"target_count": info}
                    target_count = info.get("target_count")
                    # Поддержка старых розыгрышей, созданных до смены формата.
                    if target_count is None and info.get("target_gain") is not None and info.get("base_count") is not None:
                        target_count = int(info["base_count"]) + int(info["target_gain"])
                    display_name = info.get("display") or str(ch)
                    if target_count:
                        body += f"\n👥 Для подведения итогов необходимо подписчиков в {html.escape(str(display_name))}: <b>{target_count}</b>"
            except Exception:
                log.exception("Не удалось сформировать подпись порога подписчиков для розыгрыша")
        if ga.get("end_at"):
            body += f"\n⏰ Итоги: <b>{fmt_ts(ga['end_at'])}</b>"
    return body

def get_channel_or_post_link(ga) -> str | None:
    ch = str(ga["channel_id"] or DEFAULT_CHANNEL_ID)
    msg_id = ga["message_id"]
    if ch.startswith("@"):
        if msg_id:
            return f"https://t.me/{ch[1:]}/{msg_id}"
        return f"https://t.me/{ch[1:]}"
    elif ch.startswith("-100"):
        if msg_id:
            return f"https://t.me/c/{ch[4:]}/{msg_id}"
        return f"https://t.me/c/{ch[4:]}"
    return None

def post_keyboard(ga) -> InlineKeyboardMarkup | None:
    label = ga["button"]
    # В каналах Telegram разрешены ТОЛЬКО обычные url-ссылки!
    if BOT_USERNAME:
        btn = InlineKeyboardButton(text=label, url=f"https://t.me/{BOT_USERNAME}?start=join_{ga['id']}")
    else:
        btn = InlineKeyboardButton(text=label, callback_data=f"join:{ga['id']}")
    return InlineKeyboardMarkup(inline_keyboard=[[btn]])


async def ensure_sub_target_displays(bot: Bot, gid: int) -> None:
    """Заполняет читаемые названия каналов в JSON порогов (в т.ч. старые записи)."""
    ga = get_ga(gid)
    if not ga:
        return
    raw = ga.get("sub_targets_json") or ""
    if not raw:
        return
    try:
        targets = json.loads(raw)
        if not isinstance(targets, dict):
            return
    except Exception:
        log.exception("Некорректный sub_targets_json у розыгрыша #%s", gid)
        return

    changed = False
    for channel, info in targets.items():
        if not isinstance(info, dict):
            info = {"target_count": info}
            targets[channel] = info
            changed = True
        if info.get("display"):
            continue
        try:
            chat = await bot.get_chat(channel)
            display = f"@{chat.username}" if chat.username else (chat.title or str(channel))
        except Exception:
            display = str(channel)
        info["display"] = display
        changed = True

    if changed:
        db.execute(
            "UPDATE giveaways SET sub_targets_json=? WHERE id=?",
            (json.dumps(targets, ensure_ascii=False), gid)
        )
        db.commit()


async def publish(bot: Bot, gid: int):
    # Атомарный захват публикации, чтобы scheduler и мгновенная отправка не опубликовали дважды
    cur = db.execute("UPDATE giveaways SET status='publishing' WHERE id=? AND status='scheduled'", (gid,))
    db.commit()
    if cur.rowcount == 0:
        return  # Уже опубликован или публикуется другим процессом

    ga = get_ga(gid)
    if not ga:
        return

    main_channel = ga["channel_id"] or DEFAULT_CHANNEL_ID
    # Собираем все каналы для публикации: основной   каналы спонсоров/партнеров
    all_target_channels = [main_channel] if main_channel else []
    extra_raw = ga.get("extra_channels") or ""
    for ch in re.split(r'[,\s]+', extra_raw.strip()):
        ch = ch.strip()
        if ch and ch not in all_target_channels:
            all_target_channels.append(ch)

    await ensure_sub_target_displays(bot, gid)
    ga = get_ga(gid) or ga
    preview = dict(ga)
    preview["status"] = "active"

    # Порог подписчиков абсолютный: итоги публикуются, когда текущее
    # количество подписчиков в каждом указанном канале достигнет target_count.
    sub_targets_val = ga.get("sub_targets_json") or ""

    published_msgs = {} # channel -> message_id
    primary_msg_id = None

    try:
        for ch in all_target_channels:
            try:
                if ga["photo"]:
                    m = await asyncio.wait_for(
                        bot.send_photo(ch, ga["photo"], caption=post_caption(preview),
                                       reply_markup=post_keyboard(ga)),
                        timeout=25)
                else:
                    m = await asyncio.wait_for(
                        bot.send_message(ch, post_caption(preview), reply_markup=post_keyboard(ga)),
                        timeout=25)
                published_msgs[str(ch)] = m.message_id
                if primary_msg_id is None:
                    primary_msg_id = m.message_id
                log.info("Розыгрыш #%s успешно опубликован в канале %s (msg_id=%s)", gid, ch, m.message_id)
            except Exception as e:
                log.error("Ошибка публикации розыгрыша #%s в канале %s: %s", gid, ch, e)

        if not published_msgs:
            raise RuntimeError("Не удалось опубликовать пост ни в одном из каналов")

        db.execute("UPDATE giveaways SET status='active', message_id=?, post_messages=?, sub_targets_json=? WHERE id=?",
                   (primary_msg_id, json.dumps(published_msgs), sub_targets_val, gid))
        db.commit()
    except Exception as e:
        db.execute("UPDATE giveaways SET status='scheduled' WHERE id=? AND status='publishing'", (gid,))
        db.commit()
        raise e


async def refresh_post(bot: Bot, gid: int):
    # Исходный пост с розыгрышем никогда не редактируется
    pass



_CACHED_PHOTO_BYTES = None
_CACHED_PHOTO_URL = None

async def preload_results_photo(photo_val: str):
    await get_results_photo_input(photo_val)

async def get_results_photo_input(photo_val: str):
    global _CACHED_PHOTO_BYTES, _CACHED_PHOTO_URL
    if not photo_val:
        return None
    photo_val = photo_val.strip("'\" ")
    if not photo_val.startswith("http://") and not photo_val.startswith("https://"):
        return photo_val
    if _CACHED_PHOTO_BYTES is not None and _CACHED_PHOTO_URL == photo_val:
        return BufferedInputFile(_CACHED_PHOTO_BYTES, filename="results.png")
    try:
        import aiohttp
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
        async with aiohttp.ClientSession(headers=headers) as session:
            async with session.get(photo_val, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                if resp.status == 200:
                    _CACHED_PHOTO_BYTES = await resp.read()
                    _CACHED_PHOTO_URL = photo_val
                    log.info("Картинка итогов успешно скачана в память (%d байт)", len(_CACHED_PHOTO_BYTES))
                    return BufferedInputFile(_CACHED_PHOTO_BYTES, filename="results.png")
                else:
                    log.error("Не удалось скачать картинку по ссылке %s: HTTP %s", photo_val, resp.status)
    except Exception as e:
        log.error("Исключение при скачивании картинки итогов %s: %s", photo_val, e)
    return photo_val


async def publish_results_post(bot: Bot, gid: int):
    ga = get_ga(gid)
    if not ga:
        return
    main_channel = ga["channel_id"] or DEFAULT_CHANNEL_ID
    if not main_channel:
        log.warning("Не указан канал для розыгрыша #%s", gid)
        return

    # Каналы для подведения итогов: основной   каналы спонсоров/партнеров
    all_target_channels = [main_channel]
    extra_raw = ga.get("extra_channels") or ""
    for ch in re.split(r'[,\s]+', extra_raw.strip()):
        ch = ch.strip()
        if ch and ch not in all_target_channels:
            all_target_channels.append(ch)

    published_msgs = {}
    try:
        if ga.get("post_messages"):
            published_msgs = json.loads(ga["post_messages"])
    except Exception:
        pass

    users = db.execute("SELECT user_id FROM participants WHERE giveaway_id=?", (gid,)).fetchall()
    ws = winners_of(gid)
    
    # Проверяем, принадлежит ли розыгрыш владельцу бота (или его основному каналу)
    is_owner_giveaway = False
    if ga.get("created_by") and ga["created_by"] == OWNER_ID:
        is_owner_giveaway = True
    elif DEFAULT_CHANNEL_ID and str(main_channel).lower() == str(DEFAULT_CHANNEL_ID).lower():
        is_owner_giveaway = True

    if ws:
        title = "🏆 Победитель" if len(ws) == 1 else "🏆 Победители"
        winners_list = "\n".join(f"{i}. {mention(w['user_id'], w['name'])}" for i, w in enumerate(ws, 1))
        
        # Индивидуальная концовка только для каналов владельца:
        # Для быстрых конкурсов — 2 минуты, для обычных конкурсов — 15 минут
        if is_owner_giveaway:
            deadline = "2 минуты" if ga.get("kind") == "quick" else "15 минут"
            footer = f"\n\nВремя на отписку для получения скина {deadline}, писать сюда - @tokyonahelper"
        else:
            footer = ""
        
        results_text = (
            f"🎉 <b>Итоги розыгрыша!</b>\n\n"
            f"Конкурс завершён. Всего участников: <b>{len(users)}</b>.\n\n"
            f"<b>{title}:</b>\n{winners_list}\n\n"
            f"Поздравляем победителей! 🥳"
            f"{footer}"
        )
    else:
        results_text = (
            f"🏁 <b>Итоги розыгрыша!</b>\n\n"
            f"Конкурс завершён, но участников не было 😔"
        )

    post_link = get_channel_or_post_link(ga)
    results_kb = None
    if post_link:
        results_kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="📌 Перейти к конкурсу", url=post_link)
        ]])

    # Картинка итогов прикрепляется ТОЛЬКО для розыгрышей владельца (в чужих каналах пост текстовый)
    photo_source = (RESULTS_PHOTO or DEFAULT_RESULTS_PHOTO) if is_owner_giveaway else None
    if photo_source:
        log.info("Завершение розыгрыша владельца #%s, прикрепляем картинку: %s", gid, photo_source)
    else:
        log.info("Завершение стороннего розыгрыша #%s, публикуем стандартный текстовый пост без фото", gid)

    caption_text = (results_text if len(results_text) <= 900
                    else "🎉 <b>Итоги розыгрыша!</b>\n\nПобедители перечислены ниже отдельным сообщением.")

    any_sent = False
    for target_ch in all_target_channels:
        reply_to = published_msgs.get(str(target_ch))
        if not reply_to and str(target_ch) == str(main_channel):
            reply_to = ga["message_id"]

        sent = False
        photo_sent = False
        if photo_source:
            photo_input = await get_results_photo_input(photo_source)
            try:
                await bot.send_photo(
                    chat_id=target_ch,
                    photo=photo_input,
                    caption=caption_text,
                    reply_markup=results_kb,
                    reply_to_message_id=reply_to
                )
                sent = photo_sent = True
            except Exception as e:
                log.warning("Не удалось отправить фото с reply_to в %s: %s", target_ch, e)
                try:
                    photo_input_retry = await get_results_photo_input(photo_source)
                    await bot.send_photo(
                        chat_id=target_ch,
                        photo=photo_input_retry,
                        caption=caption_text,
                        reply_markup=results_kb
                    )
                    sent = photo_sent = True
                except Exception as e2:
                    log.warning("Не удалось отправить фото без reply_to в %s: %s. Пробуем текстом.", target_ch, e2)

        if not sent and photo_source:
            backup = "https://i.ibb.co/BVjvkZ6m/GPT-Image-2-6-26-12-09-e917641a.png"
            if photo_source != backup:
                try:
                    await bot.send_photo(chat_id=target_ch, photo=backup,
                                         caption=caption_text, reply_markup=results_kb)
                    sent = photo_sent = True
                except Exception as e:
                    log.warning("Резервное фото итогов недоступно: %s", e)
        if not sent:
            try:
                await bot.send_message(
                    chat_id=target_ch,
                    text=results_text,
                    reply_markup=results_kb,
                    reply_to_message_id=reply_to
                )
                sent = True
            except Exception as e:
                log.warning("Не удалось отправить текст итогов с reply_to в %s: %s", target_ch, e)
                try:
                    await bot.send_message(
                        chat_id=target_ch,
                        text=results_text,
                        reply_markup=results_kb
                    )
                    sent = True
                except Exception as e2:
                    log.error("КРИТИЧЕСКАЯ ОШИБКА: не удалось отправить итоги в канал %s: %s", target_ch, e2)

        if photo_sent and caption_text != results_text:
            try:
                await bot.send_message(chat_id=target_ch, text=results_text, reply_markup=results_kb)
            except Exception as e:
                log.error("Не удалось отправить полный список победителей в %s: %s", target_ch, e)

        if sent:
            any_sent = True

    return any_sent


async def finish_timed(bot: Bot, gid: int):
    ga = get_ga(gid)
    if not ga or ga["status"] != "active":
        return
    users = db.execute("SELECT user_id FROM participants WHERE giveaway_id=?", (gid,)).fetchall()
    chosen = random.sample([u["user_id"] for u in users], min(ga["winners_cnt"], len(users)))
    for uid in chosen:
        db.execute("UPDATE participants SET is_winner=1 WHERE giveaway_id=? AND user_id=?", (gid, uid))
    db.execute("UPDATE giveaways SET status='finished' WHERE id=?", (gid,))
    db.commit()
    # Если Telegram недоступен, повторим отправку позже, не теряя выбранных победителей.
    if not await publish_results_post(bot, gid):
        db.execute("UPDATE giveaways SET status='results_pending' WHERE id=?", (gid,))
        db.commit()

    for uid in chosen:
        try:
            await bot.send_message(uid, "🎉 Поздравляем! Вы победили в розыгрыше. "
                                        "С вами свяжутся организаторы.")
        except Exception:
            pass


async def _check_one_channel_target(bot: Bot, gid: int, channel: str, info: dict):
    """Проверяет один канал. Возвращает (channel, достигнут ли порог, обновлённая info)."""
    target_count = info.get("target_count")
    # Совместимость со старыми розыгрышами, где хранился прирост от базового числа.
    if target_count is None and info.get("target_gain") is not None and info.get("base_count") is not None:
        target_count = int(info["base_count"]) + int(info["target_gain"])
    if target_count is None or int(target_count) <= 0:
        return channel, True, info

    try:
        # Запросы для разных каналов выполняются параллельно, а не друг за другом.
        current_count = await asyncio.wait_for(
            bot.get_chat_member_count(channel), timeout=4
        )
        reached = current_count >= int(target_count)
        info["reached"] = reached
        log.info(
            "Проверка порога розыгрыша #%s: канал %s — %s/%s подписчиков%s",
            gid, channel, current_count, target_count,
            " (достигнут)" if reached else ""
        )
        return channel, reached, info
    except Exception as exc:
        log.warning(
            "Не удалось проверить подписчиков канала %s для конкурса #%s: %s",
            channel, gid, exc
        )
        return channel, False, info


async def scheduler(bot: Bot):
    """Планировщик: проверяет пороги часто и параллельно, затем завершает конкурс."""
    while True:
        t = now_ts()
        for ga in db.execute(
            "SELECT id FROM giveaways WHERE status='scheduled' AND post_at<=?", (t,)
        ).fetchall():
            try:
                await publish(bot, ga["id"])
            except Exception:
                log.exception("Не удалось опубликовать розыгрыш #%s", ga["id"])

        for ga in db.execute(
            "SELECT id FROM giveaways WHERE status='active' AND kind != 'quick' AND end_at<=? AND (sub_targets_json IS NULL OR sub_targets_json='')", (t,)
        ).fetchall():
            try:
                await finish_timed(bot, ga["id"])
            except Exception:
                log.exception("Не удалось завершить розыгрыш #%s", ga["id"])

        # Telegram Bot API не присылает отдельное событие об изменении общего
        # количества подписчиков. Поэтому опрашиваем каждый канал раз в ~1 секунду.
        # Проверки каналов одного конкурса выполняются одновременно.
        active_giveaways = db.execute(
            "SELECT id, sub_targets_json FROM giveaways "
            "WHERE status='active' AND sub_targets_json != ''"
        ).fetchall()
        for ga in active_giveaways:
            gid = ga["id"]
            try:
                st = json.loads(ga["sub_targets_json"] or "{}")
                if not isinstance(st, dict) or not st:
                    continue

                checks = await asyncio.gather(*(
                    _check_one_channel_target(bot, gid, str(channel), info)
                    for channel, info in st.items()
                ))
                all_reached = all(reached for _, reached, _ in checks)
                has_targets = any(
                    info.get("target_count") is not None or
                    (info.get("target_gain") is not None and info.get("base_count") is not None)
                    for _, _, info in checks
                )
                # Сохраняем актуальное состояние флагов для диагностики и рестарта.
                db.execute(
                    "UPDATE giveaways SET sub_targets_json=? WHERE id=? AND status='active'",
                    (json.dumps({channel: info for channel, _, info in checks}), gid)
                )
                db.commit()

                if has_targets and all_reached:
                    log.info(
                        "Все пороги подписчиков достигнуты для розыгрыша #%s. "
                        "Немедленно подводим итоги.", gid
                    )
                    try:
                        await finish_timed(bot, gid)
                    except Exception:
                        log.exception(
                            "Ошибка автоматического завершения розыгрыша #%s по порогу подписчиков", gid
                        )
            except Exception:
                log.exception("Ошибка проверки порога подписчиков для розыгрыша #%s", gid)

        for ga in db.execute(
            "SELECT id FROM giveaways WHERE status='results_pending'"
        ).fetchall():
            try:
                if await publish_results_post(bot, ga["id"]):
                    db.execute("UPDATE giveaways SET status='finished' WHERE id=?", (ga["id"],))
                    db.commit()
            except Exception:
                log.exception("Не удалось повторить отправку итогов #%s", ga["id"])

        # Минимальный интервал опроса. Фактическая задержка зависит от ответа Telegram API.
        await asyncio.sleep(1)


# ───────────────────────── участие (кнопка в канале) ─────────────────────────
router = Router()
quick_lock = asyncio.Lock()


async def is_subscribed(bot: Bot, channel_id: str, user_id: int) -> bool:
    try:
        m = await bot.get_chat_member(channel_id, user_id)
        return m.status in (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR,
                            ChatMemberStatus.CREATOR, ChatMemberStatus.RESTRICTED)
    except Exception:
        return True


async def process_join_user(bot: Bot, gid: int, user, raw_send_func, ip_address: str | None = None, device_id: str | None = None):
    """Регистрация участника с защитой от мультиаккаунтов (по IP и по Device UUID)"""
    async def send_func(msg, kb=None, extra_data=None):
        import inspect
        sig = inspect.signature(raw_send_func)
        if len(sig.parameters) >= 3 or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
            return await raw_send_func(msg, kb, extra_data=extra_data)
        elif len(sig.parameters) == 2:
            return await raw_send_func(msg, kb)
        else:
            return await raw_send_func(msg)
    ga = get_ga(gid)
    channel_link = get_channel_or_post_link(ga) if ga else None
    back_kb = None
    if channel_link:
        back_kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="📢 Вернуться в канал", url=channel_link)
        ]])

    if not ga or ga["status"] != "active":
        if ga and ga["status"] == "finished":
            ws = winners_of(gid)
            if ws:
                title = "🏆 Победитель" if len(ws) == 1 else "🏆 Победители"
                winners_list = ", ".join(mention(w["user_id"], w["name"]) for w in ws)
                return await send_func(f"⛔ <b>Розыгрыш #{gid} уже завершён!</b>\n\n{title}: {winners_list}", back_kb)
            return await send_func(f"⛔ <b>Розыгрыш #{gid} уже завершён.</b>", back_kb)
        return await send_func("⛔ Розыгрыш уже завершён — участвовать нельзя.", back_kb)

    target_channel = ga["channel_id"] or DEFAULT_CHANNEL_ID
    
    # Сбор всех каналов для проверки (основной   каналы партнёров)
    all_channels_to_check = [target_channel]
    extra_ch_raw = ""
    try:
        extra_ch_raw = ga["extra_channels"] or ""
    except Exception:
        pass

    if extra_ch_raw:
        for ech in str(extra_ch_raw).split(","):
            ech = ech.strip()
            if ech and ech not in all_channels_to_check:
                all_channels_to_check.append(ech)

    if CHECK_SUBSCRIPTION:
        unsub_channels_info = []
        for ch in all_channels_to_check:
            if not await is_subscribed(bot, ch, user.id):
                title_lbl = "Канал спонсора"
                btn_url = f"https://t.me/{ch[1:]}" if ch.startswith("@") else None
                try:
                    c_info = await bot.get_chat(ch)
                    if c_info.title:
                        title_lbl = c_info.title
                    if not btn_url:
                        if c_info.username:
                            btn_url = f"https://t.me/{c_info.username}"
                        elif c_info.invite_link:
                            btn_url = c_info.invite_link
                except Exception:
                    pass
                if not btn_url and ch.startswith("@"):
                    btn_url = f"https://t.me/{ch[1:]}"
                unsub_channels_info.append({"title": title_lbl, "url": btn_url or f"https://t.me/{ch.lstrip('@')}"})

        if unsub_channels_info:
            sub_buttons = []
            for ch_data in unsub_channels_info:
                sub_buttons.append([InlineKeyboardButton(text=f"📢 {ch_data['title']}", url=ch_data["url"])])

            sub_buttons.append([InlineKeyboardButton(text="🔄 Проверить подписку", url=f"https://t.me/{BOT_USERNAME}?start=join_{gid}")])
            sub_kb = InlineKeyboardMarkup(inline_keyboard=sub_buttons)

            return await send_func(
                "⚠️ <b>Для участия необходимо подписаться на каналы:</b>\n\n"
                  "\n".join(f"• <a href='{c['url']}'>{html.escape(c['title'])}</a>" for c in unsub_channels_info),
                sub_kb,
                extra_data={"unsubscribed": unsub_channels_info}
            )

    # Проверка, участвует ли уже сам пользователь
    existing_user = db.execute("SELECT user_id FROM participants WHERE giveaway_id=? AND user_id=?",
                               (gid, user.id)).fetchone()
    if existing_user:
        return await send_func("✅ <b>Вы уже участвуете в этом розыгрыше!</b>\n\nЖелаем удачи!", back_kb)

    # Анти-мультиаккаунт: проверка по Device UUID (обходит VPN и смену сетей)
    if device_id:
        dup_dev = db.execute("SELECT user_id FROM participants WHERE giveaway_id=? AND device_id=? AND user_id!=?",
                             (gid, device_id, user.id)).fetchone()
        if dup_dev:
            log.warning("Блокировка мультиаккаунта по Device ID: user %s с device %s уже участвовал как user %s в розыгрыше #%s",
                        user.id, device_id, dup_dev["user_id"], gid)
            return await send_func("❌ <b>Использование других аккаунтов для увеличения шансов победы запрещено.</b>", back_kb)

    # Анти-мультиаккаунт: дополнительная проверка по IP адресу
    if ip_address:
        dup_ip = db.execute("SELECT user_id FROM participants WHERE giveaway_id=? AND ip_address=? AND user_id!=?",
                            (gid, ip_address, user.id)).fetchone()
        if dup_ip:
            log.warning("Блокировка мультиаккаунта по IP: user %s с IP %s уже участвовал как user %s в розыгрыше #%s",
                        user.id, ip_address, dup_ip["user_id"], gid)
            return await send_func("❌ <b>Использование других аккаунтов для увеличения шансов победы запрещено.</b>", back_kb)

    if ga["kind"] == "quick":
        async with quick_lock:
            ga = get_ga(gid)
            if ga["status"] != "active":
                return await send_func("⛔ Розыгрыш уже завершён, победитель определён.", back_kb)
            db.execute("INSERT OR IGNORE INTO participants (giveaway_id, user_id, name, joined_at, is_winner, ip_address, device_id) VALUES (?,?,?,?,1,?,?)",
                       (gid, user.id, user.full_name, now_ts(), ip_address, device_id))
            db.execute("UPDATE giveaways SET status='finished' WHERE id=?", (gid,))
            db.commit()
        await send_func("🎉 <b>Поздравляем! Вы нажали первым и ПОБЕДИЛИ!</b>", back_kb)
        if not await publish_results_post(bot, gid):
            db.execute("UPDATE giveaways SET status='results_pending' WHERE id=?", (gid,))
            db.commit()
        if ga["created_by"]:
            try:
                await bot.send_message(ga["created_by"], f"⚡ Быстрый розыгрыш #{gid} завершён.\n" + winners_report(gid))
            except Exception:
                pass
        return

    # обычный розыгрыш
    cur = db.execute("INSERT OR IGNORE INTO participants (giveaway_id, user_id, name, joined_at, is_winner, ip_address, device_id) VALUES (?,?,?,?,0,?,?)",
                     (gid, user.id, user.full_name, now_ts(), ip_address, device_id))
    db.commit()
    if cur.rowcount == 0:
        return await send_func("✅ <b>Вы уже участвуете в этом розыгрыше!</b>\n\nЖелаем удачи!", back_kb)

    current_cnt = count_participants(gid)
    if ga["max_participants"] and current_cnt >= ga["max_participants"]:
        await send_func("✅ <b>Вы успешно зарегистрировались!</b>\n\nЛимит участников набран, подводим итоги!", back_kb)
        await finish_timed(bot, gid)
        return

    try:
        targets = json.loads(ga.get("sub_targets_json") or "{}")
    except Exception:
        targets = {}
    if targets:
        await send_func("✅ <b>Вы участвуете в розыгрыше!</b>\n\n🏁 Итоги будут подведены только после достижения заданного количества подписчиков.", back_kb)
    else:
        await send_func(f"✅ <b>Вы участвуете в розыгрыше!</b>\n\n⏰ Итоги: <b>{fmt_ts(ga['end_at'])}</b>", back_kb)


@router.callback_query(F.data.startswith("join:"))
async def on_join(cb: CallbackQuery, bot: Bot):
    gid = int(cb.data.split(":")[1])
    async def reply(msg: str, kb_markup):
        await cb.answer(msg.replace("<b>", "").replace("</b>", "")[:200], show_alert=True)
    await process_join_user(bot, gid, cb.from_user, reply)


# ───────────────────────── создание розыгрыша ─────────────────────────
class New(StatesGroup):
    channel = State()
    extra_channels = State()
    kind = State()
    photo = State()
    text = State()
    button = State()
    winners = State()
    sub_targets = State()
    max_participants = State()
    end_at = State()
    post_at = State()
    confirm = State()


def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows])


HELP = """

<b>Инструкция:</b>
1. Добавьте этого бота в администраторы вашего канала (с правом отправки сообщений).
2. Нажмите /new для создания розыгрыша.
3. Бот попросит ссылку или @username вашего канала и опубликует пост туда.

<b>Команды:</b>
/new — создать розыгрыш
/list — ваши активные розыгрыши
/finish — подвести итоги розыгрыша досрочно
/cancel — отменить розыгрыш
/stop — отменить создание"""


@router.message(CommandStart())
async def start(m: Message, bot: Bot, state: FSMContext):
    text = m.text or ""
    parts = text.split(maxsplit=1)
    if len(parts) > 1 and parts[1].startswith("join_"):
        try:
            gid = int(parts[1].replace("join_", ""))
            render_url = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
            if render_url and render_url.startswith("http"):
                from aiogram.types import WebAppInfo
                # В личке бота открываем WebApp для моментальной фиксации IP
                kb_webapp = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="🎯 Подтвердить участие", web_app=WebAppInfo(url=f"{render_url}/webapp?gid={gid}"))
                ]])
                return await m.answer(
                    f"🎁 <b>Участие в розыгрыше #{gid}</b>\n\n"
                    f"Нажмите кнопку ниже, чтобы подтвердить участие и зарегистрироваться:",
                    reply_markup=kb_webapp
                )
            else:
                async def reply(msg: str, kb_markup):
                    await m.answer(msg, reply_markup=kb_markup)
                return await process_join_user(bot, gid, m.from_user, reply)
        except Exception as e:
            log.warning("Ошибка обработки участия по ссылке: %s", e)
    await state.clear()
    await m.answer(HELP)


@router.message(Command("myid"))
async def cmd_myid(m: Message):
    uid = m.from_user.id
    await m.answer(f"🆔 Ваш Telegram ID: <code>{uid}</code>\n\nСкопируйте его и укажите в Render в переменной <code>OWNER_ID</code>, чтобы картинка в итогах была только в ваших розыгрышах.")


@router.message(Command("stop"))
async def stop(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Создание розыгрыша отменено.")


@router.message(Command("new"))
async def new(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(New.channel)
    await m.answer("📢 <b>В какой канал опубликовать розыгрыш?</b>\n\n"
                   "Пришлите юзернейм канала (например: <code>@mychannel</code>) "
                   "или перешлите любой пост из вашего канала.\n\n"
                   "<i>⚠️ Бот должен быть предварительно добавлен в этот канал администратором с правом публикации!</i>")


@router.message(Command("list"))
async def list_ga(m: Message, state: FSMContext):
    await state.clear()
    uid = m.from_user.id
    rows = db.execute("SELECT * FROM giveaways WHERE created_by=? AND status IN ('scheduled','active') ORDER BY id",
                      (uid,)).fetchall()
    if not rows:
        return await m.answer("У вас нет активных розыгрышей. Создать: /new")
    lines = ["📋 <b>Ваши активные розыгрыши:</b>\n"]
    for g in rows:
        kind = "⚡ быстрый" if g["kind"] == "quick" else "🎲 обычный"
        cnt = count_participants(g['id'])
        st = (f"публикация {fmt_ts(g['post_at'])}" if g["status"] == "scheduled"
              else f"идёт, участников: {cnt}")
        if g["max_participants"]:
            st  = f"/{g['max_participants']}"
        if g["kind"] == "normal":
            st  = f", итоги {fmt_ts(g['end_at'])}"
        lines.append(f"#{g['id']} {kind} — {st}")
    await m.answer("\n".join(lines))


@router.message(Command("finish"))
async def finish_cmd(m: Message, bot: Bot, state: FSMContext):
    await state.clear()
    uid = m.from_user.id
    try:
        gid = int(m.text.split()[1])
    except (IndexError, ValueError):
        return await m.answer("Пример: /finish 3")
    ga = get_ga(gid)
    if not ga:
        return await m.answer("Розыгрыш с таким номером не найден.")
    if ga["created_by"] and ga["created_by"] != uid and (OWNER_ID is None or uid != OWNER_ID):
        return await m.answer("Вы не являетесь создателем этого розыгрыша.")
    if ga["status"] == "finished":
        return await m.answer(f"Розыгрыш #{gid} уже завершён.")
    if ga.get("sub_targets_json"):
        return await m.answer(
            "Этот розыгрыш завершается только после достижения заданного количества подписчиков во всех указанных каналах."
        )
    if ga["status"] != "active":
        return await m.answer(f"Розыгрыш #{gid} не активен (статус: {ga['status']}).")
    await finish_timed(bot, gid)
    await m.answer(f"🏁 Итоги розыгрыша #{gid} подведены досрочно.")


@router.message(Command("cancel"))
async def cancel_cmd(m: Message, bot: Bot, state: FSMContext):
    await state.clear()
    uid = m.from_user.id
    try:
        gid = int(m.text.split()[1])
    except (IndexError, ValueError):
        return await m.answer("Пример: /cancel 3")
    ga = get_ga(gid)
    if not ga:
        return await m.answer("Розыгрыш с таким номером не найден.")
    if ga["created_by"] and ga["created_by"] != uid and (OWNER_ID is None or uid != OWNER_ID):
        return await m.answer("Вы не являетесь создателем этого розыгрыша.")
    if ga["status"] not in ("scheduled", "active"):
        return await m.answer(f"Нельзя отменить розыгрыш со статусом «{ga['status']}».")
    db.execute("UPDATE giveaways SET status='cancelled' WHERE id=?", (gid,))
    db.commit()
    target_channel = ga["channel_id"] or DEFAULT_CHANNEL_ID
    if ga["message_id"]:
        try:
            await bot.delete_message(target_channel, ga["message_id"])
        except Exception:
            pass
    await m.answer(f"Розыгрыш #{gid} отменён.")


@router.message(New.channel, F.forward_from_chat)
async def set_channel_forward(m: Message, state: FSMContext, bot: Bot):
    chat = m.forward_from_chat
    await check_and_save_channel(m, state, bot, str(chat.id), chat.title or str(chat.id))


@router.message(New.channel, F.text)
async def set_channel_text(m: Message, state: FSMContext, bot: Bot):
    raw = m.text.strip()
    if "/" in raw and not raw.startswith("@") and not raw.startswith("-"):
        raw = "@" + raw.rstrip("/").split("/")[-1]
    if not raw.startswith("@") and not raw.startswith("-"):
        raw = "@" + raw
    await check_and_save_channel(m, state, bot, raw, raw)


async def check_and_save_channel(m: Message, state: FSMContext, bot: Bot, channel_ref: str, title: str):
    # Проверяем, что бот админ в канале и есть ли права у создателя
    try:
        chat = await bot.get_chat(channel_ref)
        bot_member = await bot.get_chat_member(chat.id, (await bot.get_me()).id)
        if bot_member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR):
            return await m.answer(f"❌ Бот не является администратором канала <b>{html.escape(chat.title)}</b>.\n"
                                  f"Добавьте бота в канал как админа и попробуйте снова.")
        
        # Проверяем права самого пользователя в канале
        try:
            user_member = await bot.get_chat_member(chat.id, m.from_user.id)
            if user_member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR):
                return await m.answer(f"❌ Вы не являетесь администратором канала <b>{html.escape(chat.title)}</b>!\n"
                                      f"Проводить конкурсы в канале могут только его администраторы.")
        except Exception:
            pass  # Если анонимный админ, пропускаем

        channel_display = f"@{chat.username}" if chat.username else (chat.title or str(chat.id))
        await state.update_data(
            channel_id=str(chat.id),
            channel_title=chat.title,
            channel_username=chat.username or "",
            channel_display=channel_display
        )
    except Exception as e:
        return await m.answer(f"❌ Не удалось получить доступ к каналу: <code>{html.escape(str(e))}</code>\n\n"
                              f"Убедитесь, что канал существует, имя указано правильно и бот добавлен туда как администратор.")

    await state.set_state(New.extra_channels)
    await m.answer(
        f"✅ Основной канал: <b>{html.escape(chat.title)}</b>\n\n"
        "🤝 <b>Совместный розыгрыш (дополнительные каналы)?</b>\n\n"
        "Нужно ли обязать участников подписаться на канал партнёра/спонсора?\n"
        "• Отправьте <code>@юзернейм</code> канала партнёра (или несколько через пробел)\n"
        "• Или нажмите кнопку <b>«Пропустить»</b>, если конкурс только для вашего канала.\n\n"
        "<i>⚠️ Важно: чтобы бот мог проверить подписку на канал партнёра, он должен быть добавлен туда администратором!</i>",
        reply_markup=kb([("➡️ Пропустить (только мой канал)", "extra:none")])
    )


@router.callback_query(New.extra_channels, F.data == "extra:none")
async def extra_channels_skip(cb: CallbackQuery, state: FSMContext):
    await state.update_data(extra_channels="")
    await cb.answer("Без доп. каналов")
    await state.set_state(New.kind)
    await cb.message.answer(
        "Какой розыгрыш создаём?",
        reply_markup=kb(
            [("⚡ Быстрый (первый нажавший)", "k:quick")],
            [("🎲 Обычный", "k:normal")]
        )
    )


@router.message(New.extra_channels, F.text)
async def extra_channels_input(m: Message, state: FSMContext, bot: Bot):
    raw_channels = m.text.replace(",", " ").split()
    valid_channels = []
    # Храним читаемые названия партнёрских каналов для следующих шагов FSM.
    # Без инициализации словаря возникал NameError: extra_channel_labels is not defined.
    extra_channel_labels = {}
    
    for ch in raw_channels:
        ch = ch.strip()
        if not ch:
            continue
        if "/" in ch and not ch.startswith("@") and not ch.startswith("-"):
            ch = "@" + ch.rstrip("/").split("/")[-1]
        if not ch.startswith("@") and not ch.startswith("-"):
            ch = "@" + ch
            
        try:
            chat_obj = await bot.get_chat(ch)
            bot_member = await bot.get_chat_member(chat_obj.id, (await bot.get_me()).id)
            if bot_member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR):
                return await m.answer(
                    f"❌ В канале партнёра <b>{html.escape(chat_obj.title or ch)}</b> бот не является администратором!\n\n"
                    f"Попросите владельца канала добавить @{BOT_USERNAME} в администраторы (для проверки подписок), "
                    f"после чего отправьте @username снова или нажмите «Пропустить».",
                    reply_markup=kb([("➡️ Пропустить (без этого канала)", "extra:none")])
                )
            valid_channels.append(ch)
            extra_channel_labels[ch] = (
                f"@{chat_obj.username}" if chat_obj.username
                else (chat_obj.title or ch)
            )
        except Exception as e:
            return await m.answer(
                f"❌ Не удалось получить доступ к каналу <code>{html.escape(ch)}</code>: {html.escape(str(e))}\n\n"
                f"Убедитесь, что имя указано верно и бот добавлен в канал.",
                reply_markup=kb([("➡️ Пропустить (без партнёров)", "extra:none")])
            )
            
    if not valid_channels:
        return await m.answer("Укажите хотя бы один @username канала или нажмите «Пропустить».")
        
    extra_str = ",".join(valid_channels)
    await state.update_data(
        extra_channels=extra_str,
        extra_channel_labels=extra_channel_labels
    )
    await state.set_state(New.kind)
    await m.answer(
        f"✅ Дополнительные каналы спонсоров добавлены: <b>{html.escape(' '.join(valid_channels))}</b>\n\n"
        "Какой розыгрыш создаём?",
        reply_markup=kb(
            [("⚡ Быстрый (первый нажавший)", "k:quick")],
            [("🎲 Обычный", "k:normal")]
        )
    )

@router.callback_query(New.kind, F.data.startswith("k:"))
async def set_kind(cb: CallbackQuery, state: FSMContext):
    await state.update_data(kind=cb.data[2:])
    await state.set_state(New.photo)
    await cb.message.edit_text("🖼 Пришлите картинку для поста (как фото) или нажмите «Без картинки».",
                               reply_markup=kb([("Без картинки", "nophoto")]))
    await cb.answer()


@router.message(New.photo, F.photo)
async def set_photo(m: Message, state: FSMContext):
    await state.update_data(photo=m.photo[-1].file_id)
    await ask_text(m, state)


@router.callback_query(New.photo, F.data == "nophoto")
async def no_photo(cb: CallbackQuery, state: FSMContext):
    await state.update_data(photo=None)
    await cb.answer()
    await ask_text(cb.message, state)


async def ask_text(m: Message, state: FSMContext):
    await state.set_state(New.text)
    await m.answer("✍️ Напишите текст поста: что разыгрываем, условия.\n"
                   "Можно использовать жирный/курсив и эмодзи.")


@router.message(New.text, F.text)
async def set_text(m: Message, state: FSMContext):
    await state.update_data(text=m.html_text)
    await state.set_state(New.button)
    await m.answer("🔘 Текст на кнопке? Например: «🎁 Участвовать».",
                   reply_markup=kb([("🎁 Участвовать", "btn:default")]))


@router.callback_query(New.button, F.data == "btn:default")
async def btn_default(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await set_button_value(cb.message, state, "🎁 Участвовать")


@router.message(New.button, F.text)
async def set_button(m: Message, state: FSMContext):
    await set_button_value(m, state, m.text[:40])


async def set_button_value(m: Message, state: FSMContext, value: str):
    await state.update_data(button=value)
    if (await state.get_data())["kind"] == "quick":
        await state.update_data(winners=1, max_participants=1, end_at=None)
        return await ask_post_at(m, state)
    await state.set_state(New.winners)
    await m.answer("🏆 Сколько победителей? Напишите число.")


@router.message(New.winners, F.text)
async def set_winners(m: Message, state: FSMContext):
    if not m.text.isdigit() or not 1 <= int(m.text) <= 100:
        return await m.answer("Нужно число от 1 до 100.")
    await state.update_data(winners=int(m.text))
    
    # Инициализируем сбор целей по подписчикам
    d = await state.get_data()
    all_channels = []
    if d.get("channel_id"):
        all_channels.append(d["channel_id"])
    if d.get("extra_channels"):
        for ch in parse_channels(d["extra_channels"]):
            if ch not in all_channels:
                all_channels.append(ch)
    
    labels = {}
    if d.get("channel_id"):
        labels[str(d["channel_id"])] = d.get("channel_display") or d.get("channel_title") or str(d["channel_id"])
    labels.update(d.get("extra_channel_labels") or {})
    await state.update_data(
        sub_targets_channels=all_channels,
        sub_targets_labels=labels,
        sub_targets_idx=0,
        sub_targets_map={}
    )
    await ask_sub_target_step(m, state)


async def ask_sub_target_step(m: Message, state: FSMContext):
    d = await state.get_data()
    chs = d.get("sub_targets_channels", [])
    idx = d.get("sub_targets_idx", 0)
    
    if idx >= len(chs):
        d = await state.get_data()
        if d.get("sub_targets_map"):
            # Если задан хотя бы один порог подписчиков, это единственное
            # условие завершения: без лимита участников и без таймера.
            await state.update_data(max_participants=None, end_at=None)
            return await ask_post_at(m, state)
        return await ask_max_participants(m, state)
        
    current_ch = chs[idx]
    labels = d.get("sub_targets_labels", {})
    current_label = labels.get(str(current_ch), str(current_ch))
    await state.set_state(New.sub_targets)
    await m.answer(
        f"👥 <b>Необходимое количество подписчиков для итогов в {html.escape(str(current_label))}</b>\n\n"
        f"При достижении какого общего количества подписчиков в этом канале бот должен автоматически выбрать победителей и опубликовать итоги?\n\n"
        f"• Отправьте <b>общее количество подписчиков</b> (например, <code>1000</code> или <code>5000</code>)\n"
        f"• Или нажмите кнопку, чтобы пропустить:",
        reply_markup=kb(
            [("➡️ Пропустить для этого канала", "subtarget:skip")],
            [("⏩ Пропустить для всех каналов", "subtarget:skip_all")]
        )
    )


@router.callback_query(New.sub_targets, F.data == "subtarget:skip")
async def sub_target_skip(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    d = await state.get_data()
    await state.update_data(sub_targets_idx=d.get("sub_targets_idx", 0) + 1)
    await ask_sub_target_step(cb.message, state)


@router.callback_query(New.sub_targets, F.data == "subtarget:skip_all")
async def sub_target_skip_all(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    d = await state.get_data()
    if d.get("sub_targets_map"):
        await state.update_data(max_participants=None, end_at=None)
        return await ask_post_at(cb.message, state)
    await ask_max_participants(cb.message, state)


@router.message(New.sub_targets, F.text)
async def sub_target_input(m: Message, state: FSMContext):
    text = m.text.strip()
    if not text.isdigit() or int(text) <= 0:
        return await m.answer("Пожалуйста, отправьте положительное число (например, <code>50</code>) или нажмите кнопку «Пропустить».")
    
    gain = int(text)
    d = await state.get_data()
    chs = d.get("sub_targets_channels", [])
    idx = d.get("sub_targets_idx", 0)
    st_map = d.get("sub_targets_map", {})
    
    if idx < len(chs):
        st_map[str(chs[idx])] = gain
        
    await state.update_data(sub_targets_map=st_map, sub_targets_idx=idx + 1)
    await ask_sub_target_step(m, state)


async def ask_max_participants(m: Message, state: FSMContext):
    await state.set_state(New.max_participants)
    await m.answer("🎯 <b>Как завершать конкурс?</b>\n\n"
                   "• <b>По количеству участников:</b> просто отправьте число сообщением (например, <code>20</code> или <code>50</code>). Как только наберётся столько человек — бот мгновенно определит победителей!\n\n"
                   "• <b>Только по времени:</b> нажмите кнопку ниже (число участников будет неограниченным, а финал наступит строго по таймеру).",
                   reply_markup=kb([("⏰ Только по времени (любое кол-во участников)", "limit:none")]))


@router.callback_query(New.max_participants, F.data == "limit:none")
async def no_limit(cb: CallbackQuery, state: FSMContext):
    await state.update_data(max_participants=None)
    await cb.answer()
    await ask_end_at(cb.message, state)


@router.message(New.max_participants, F.text)
async def set_max_participants(m: Message, state: FSMContext):
    text = m.text.strip()
    direct_ts = parse_dt(text)
    if direct_ts is not None:
        if direct_ts <= now_ts():
            curr_str = datetime.now(TZ).strftime("%d.%m.%Y %H:%M")
            return await m.answer(
                f"⚠️ Указанное время уже в прошлом! Сейчас: <code>{curr_str}</code> (МСК).\n\n"
                f"Укажите дату и время в будущем, например: <code>25.12.2026 18:00</code>"
            )
        await state.update_data(max_participants=None, end_at=direct_ts)
        return await ask_post_at(m, state)

    if not text.isdigit() or int(text) < 1:
        return await m.answer("Напишите число участников, дату завершения (например: <code>25.12.2026 18:00</code>) "
                              "или нажмите кнопку «Только по времени».")
    data = await state.get_data()
    val = int(text)
    if val < data.get("winners", 1):
        return await m.answer(f"Лимит участников не может быть меньше числа победителей ({data.get('winners', 1)}).")
    await state.update_data(max_participants=val)
    await ask_end_at(m, state)


async def ask_end_at(m: Message, state: FSMContext):
    await state.set_state(New.end_at)
    await m.answer("⏰ До какого времени идёт розыгрыш (максимальный срок)?\n"
                   "Если участников наберётся раньше — бот завершит его сразу.\n"
                   "Формат: <code>25.12.2026 18:00</code>")


@router.message(New.end_at, F.text)
async def set_end(m: Message, state: FSMContext):
    ts = parse_dt(m.text)
    if ts is None:
        return await m.answer("Не понял дату. Пример: <code>25.12.2026 18:00</code> или <code>21:00</code>")
    if ts <= now_ts():
        curr_str = datetime.now(TZ).strftime("%d.%m.%Y %H:%M")
        return await m.answer(
            f"⚠️ Указанное время уже в прошлом! Сейчас: <code>{curr_str}</code> (МСК).\n\n"
            f"Укажите дату и время в будущем, например: <code>25.12.2026 18:00</code>"
        )
    await state.update_data(end_at=ts)
    await ask_post_at(m, state)


async def ask_post_at(m: Message, state: FSMContext):
    await state.set_state(New.post_at)
    await m.answer("📅 Когда опубликовать в канале? Нажмите «Сейчас» или напишите дату и время, "
                   "например <code>20.12.2026 12:00</code>", reply_markup=kb([("🚀 Сейчас", "post:now")]))


@router.callback_query(New.post_at, F.data == "post:now")
async def post_now(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await state.update_data(post_at=now_ts())
    await show_preview(cb.message, state)


@router.message(New.post_at, F.text)
async def set_post_at(m: Message, state: FSMContext):
    ts = parse_dt(m.text)
    if ts is None:
        return await m.answer("Не понял дату. Пример: <code>20.12.2026 12:00</code> или <code>15:00</code>")
    if ts <= now_ts():
        curr_str = datetime.now(TZ).strftime("%d.%m.%Y %H:%M")
        return await m.answer(
            f"⚠️ Время публикации уже в прошлом! Сейчас: <code>{curr_str}</code> (МСК).\n\n"
            f"Нажмите кнопку «🚀 Сейчас» или укажите дату в будущем."
        )
    d = await state.get_data()
    if d.get("end_at") and ts >= d["end_at"]:
        return await m.answer("Публикация должна быть раньше подведения итогов.")
    await state.update_data(post_at=ts)
    await show_preview(m, state)


async def show_preview(m: Message, state: FSMContext):
    d = await state.get_data()
    await state.set_state(New.confirm)
    
    st_map = d.get("sub_targets_map", {})
    st_data = {}
    labels = d.get("sub_targets_labels", {})
    for ch, target in st_map.items():
        st_data[ch] = {
            "target_count": target,
            "reached": False,
            "display": labels.get(str(ch), str(ch))
        }
    st_json = json.dumps(st_data, ensure_ascii=False) if st_data else ""
    
    fake = {"id": 0, "kind": d["kind"], "text": d["text"], "winners_cnt": d["winners"],
            "max_participants": d.get("max_participants"),
            "end_at": d.get("end_at"), "status": "active", "button": d["button"],
            "sub_targets_json": st_json}
    cap = "👀 <b>Так будет выглядеть пост:</b>\n\n" + post_caption(fake)
    when = "сразу" if d["post_at"] <= now_ts() + 5 else fmt_ts(d["post_at"])
    kind_label = ("быстрый" if d["kind"] == "quick" else "обычный")
    cap += f"\n\n— канал: <b>{html.escape(d.get('channel_title', 'Выбранный канал'))}</b>"
    if d.get("extra_channels"):
        cap += f"\n— спонсоры: <b>{html.escape(d['extra_channels'])}</b>"
    cap += f"\n— тип: {kind_label}\n— кнопка: «{html.escape(d['button'])}»"
    if d.get("max_participants"):
        cap += f"\n— лимит участников: {d['max_participants']}"
    if st_map:
        cap += "\n— завершение: <b>только после достижения всех заданных порогов подписчиков</b>"
        cap += "\n— необходимое количество подписчиков для итогов:"
        labels = d.get("sub_targets_labels", {})
        for ch, target_count in st_map.items():
            display_name = labels.get(str(ch), str(ch))
            cap += f"\n  • {html.escape(str(display_name))}:  {target_count} подписчиков"
    cap += f"\n— публикация: {when}"
    markup = kb([("✅ Опубликовать / запланировать", "ok")], [("❌ Отмена", "no")])
    if d["photo"]:
        await m.answer_photo(d["photo"], caption=cap[:1024], reply_markup=markup)
    else:
        await m.answer(cap, reply_markup=markup)


@router.callback_query(New.confirm, F.data == "no")
async def confirm_no(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.answer("Отменено")
    await cb.message.answer("Розыгрыш не создан.")


@router.callback_query(New.confirm, F.data == "ok")
async def confirm_ok(cb: CallbackQuery, state: FSMContext, bot: Bot):
    # Сразу подтверждаем нажатие, чтобы Telegram не показывал вечную загрузку кнопки.
    await cb.answer("Запускаю публикацию…")
    d = await state.get_data()
    await state.clear()
    
    st_map = d.get("sub_targets_map", {})
    st_data = {}
    labels = d.get("sub_targets_labels", {})
    for ch, target in st_map.items():
        st_data[ch] = {
            "target_count": target,
            "reached": False,
            "display": labels.get(str(ch), str(ch))
        }
    st_json = json.dumps(st_data, ensure_ascii=False) if st_data else ""
    
    try:
        cur = db.execute(
            "INSERT INTO giveaways (channel_id,kind,text,photo,button,winners_cnt,max_participants,post_at,end_at,status,created_by,extra_channels,sub_targets_json) "
            "VALUES (?,?,?,?,?,?,?,?,?, 'scheduled', ?, ?, ?)",
            (d["channel_id"], d["kind"], d["text"], d["photo"], d["button"], d["winners"], d.get("max_participants"), d["post_at"], d.get("end_at"),
             cb.from_user.id, d.get("extra_channels", ""), st_json))
        db.commit()
    except Exception as e:
        db.rollback()
        log.exception("Не удалось сохранить розыгрыш в SQLite")
        await cb.message.answer(
            "❗ Не удалось сохранить конкурс в базе данных. "
            f"Ошибка: <code>{html.escape(str(e))}</code>"
        )
        return

    gid = cur.lastrowid
    if d["post_at"] <= now_ts() + 5:
        try:
            await publish(bot, gid)
            await cb.message.answer(f"🚀 Розыгрыш #{gid} опубликован в канале!")
        except Exception as e:
            db.execute("UPDATE giveaways SET status='cancelled' WHERE id=?", (gid,))
            db.commit()
            await cb.message.answer(f"❗ Не получилось опубликовать: {html.escape(str(e))}\n"
                                    "Проверьте, что бот — администратор канала с правом публикации.")
    else:
        await cb.message.answer(f"📅 Розыгрыш #{gid} запланирован на {fmt_ts(d['post_at'])}.")




# ───────────────────────── веб-сервер для Render и WebApp (Anti-Cheat IP) ─────────────────────────
GLOBAL_BOT_INSTANCE: Bot | None = None

def get_client_ip(request: web.Request) -> str:
    cf_ip = request.headers.get("CF-Connecting-IP")
    if cf_ip:
        return cf_ip.strip()
    x_forwarded_for = request.headers.get("X-Forwarded-For")
    if x_forwarded_for:
        return x_forwarded_for.split(",")[0].strip()
    x_real_ip = request.headers.get("X-Real-IP")
    if x_real_ip:
        return x_real_ip.strip()
    peername = request.transport.get_extra_info("peername") if request.transport else None
    if peername:
        return str(peername[0])
    return "unknown"

def validate_webapp_init_data(init_data: str, bot_token: str) -> dict | None:
    try:
        parsed = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
        if "hash" not in parsed:
            return None
        received_hash = parsed.pop("hash")
        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
        calc_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
        if calc_hash != received_hash:
            return None
        if "user" in parsed:
            parsed["user"] = json.loads(parsed["user"])
        return parsed
    except Exception as e:
        log.warning("Ошибка валидации init_data WebApp: %s", e)
        return None

async def handle_ping(request):
    return web.Response(text="Bot is running!")

async def handle_webapp_page(request):
    gid = request.query.get("gid", "")
    html_content = f"""<!DOCTYPE html>
<html lang="ru">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, user-scalable=no">
    <title>Участие в розыгрыше</title>
    <script src="https://telegram.org/js/telegram-web-app.js"></script>
    <style>
        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
            background: var(--tg-theme-bg-color, #18222d);
            color: var(--tg-theme-text-color, #ffffff);
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            height: 100vh;
            margin: 0;
            padding: 20px;
            box-sizing: border-box;
            text-align: center;
        }}
        .spinner {{
            width: 44px;
            height: 44px;
            border: 4px solid rgba(255,255,255,0.2);
            border-top-color: var(--tg-theme-button-color, #2481cc);
            border-radius: 50%;
            animation: spin 0.8s linear infinite;
            margin-bottom: 20px;
        }}
        @keyframes spin {{
            to {{ transform: rotate(360deg); }}
        }}
        .msg {{
            font-size: 16px;
            line-height: 1.4;
            max-width: 320px;
        }}
        .channel-btn {{
            display: block;
            background: rgba(255, 255, 255, 0.12);
            color: #ffffff;
            text-decoration: none;
            padding: 12px 16px;
            border-radius: 10px;
            font-size: 14px;
            font-weight: 500;
            margin-bottom: 8px;
            border: 1px solid rgba(255, 255, 255, 0.2);
            word-break: break-word;
        }}
        .channel-btn:hover {{
            background: rgba(255, 255, 255, 0.22);
        }}
        .btn {{
            margin-top: 24px;
            background: var(--tg-theme-button-color, #2481cc);
            color: var(--tg-theme-button-text-color, #ffffff);
            border: none;
            padding: 12px 24px;
            border-radius: 10px;
            font-size: 15px;
            font-weight: 600;
            cursor: pointer;
            display: none;
        }}
    </style>
</head>
<body>
    <div id="spinner" class="spinner"></div>
    <div id="status" class="msg">Проверка и регистрация участия...</div>
    <div id="actionBtns" style="width: 100%; max-width: 320px; margin-top: 16px;"></div>
    <button id="closeBtn" class="btn" onclick="Telegram.WebApp.close()">Закрыть</button>

    <script>
        const tg = window.Telegram.WebApp;
        tg.ready();
        tg.expand();

        function getOrCreateDeviceUUID() {{
            let uuid = null;
            try {{
                uuid = localStorage.getItem('tg_device_uuid');
            }} catch (e) {{}}

            if (!uuid || uuid.length < 16) {{
                if (window.crypto && window.crypto.randomUUID) {{
                    uuid = window.crypto.randomUUID();
                }} else {{
                    uuid = 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function(c) {{
                        const r = Math.random() * 16 | 0;
                        const v = c === 'x' ? r : (r & 0x3 | 0x8);
                        return v.toString(16);
                    }});
                }}
                try {{ localStorage.setItem('tg_device_uuid', uuid); }} catch (e) {{}}
            }}
            return uuid;
        }}

        function renderSafeTelegramHtml(target, source) {{
            // Разрешаем только безопасные теги форматирования и ссылки Telegram.
            const parsed = new DOMParser().parseFromString(String(source || ''), 'text/html');
            const allowedTags = new Set(['B', 'STRONG', 'I', 'EM', 'U', 'S', 'A', 'CODE']);
            function copySafe(node, parent) {{
                if (node.nodeType === Node.TEXT_NODE) {{
                    parent.appendChild(document.createTextNode(node.nodeValue || ''));
                    return;
                }}
                if (node.nodeType !== Node.ELEMENT_NODE) return;
                const tag = node.tagName.toUpperCase();
                if (!allowedTags.has(tag)) {{
                    node.childNodes.forEach(child => copySafe(child, parent));
                    return;
                }}
                const clean = document.createElement(tag.toLowerCase());
                if (tag === 'A') {{
                    const href = node.getAttribute('href') || '';
                    if (/^(https:\\/\\/|tg:\\/\\/user\\?id=\\d+$)/i.test(href)) {{
                        clean.setAttribute('href', href);
                        clean.setAttribute('target', '_blank');
                        clean.setAttribute('rel', 'noopener noreferrer');
                    }}
                }}
                node.childNodes.forEach(child => copySafe(child, clean));
                parent.appendChild(clean);
            }}
            target.replaceChildren();
            parsed.body.childNodes.forEach(node => copySafe(node, target));
        }}

        async function registerParticipation() {{
            const status = document.getElementById('status');
            const spinner = document.getElementById('spinner');
            const closeBtn = document.getElementById('closeBtn');
            const actionBtns = document.getElementById('actionBtns');
            try {{
                const response = await fetch('/api/join', {{
                    method: 'POST',
                    headers: {{'Content-Type': 'application/json'}},
                    body: JSON.stringify({{
                        gid: {int(gid) if gid.isdigit() else 0},
                        init_data: tg.initData,
                        device_id: getOrCreateDeviceUUID()
                    }})
                }});
                let data;
                try {{
                    data = await response.json();
                }} catch (parseError) {{
                    data = {{message: 'Сервер вернул некорректный ответ. Закройте окно и попробуйте ещё раз.'}};
                }}
                spinner.style.display = 'none';
                if (data.channels && data.channels.length) {{
                    status.textContent = 'Вы не подписаны на этот канал:';
                    data.channels.forEach(function(ch) {{
                        const link = document.createElement('a');
                        link.className = 'channel-btn';
                        link.href = ch.url;
                        link.target = '_blank';
                        link.textContent = '📢 ' + ch.title;
                        actionBtns.appendChild(link);
                    }});
                }} else {{
                    renderSafeTelegramHtml(status, data.message || 'Не удалось обработать участие.');
                }}
                closeBtn.style.display = 'inline-block';
            }} catch (e) {{
                spinner.style.display = 'none';
                status.textContent = 'Ошибка соединения. Закройте окно и попробуйте ещё раз.';
                closeBtn.style.display = 'inline-block';
            }}
        }}
        registerParticipation();
    </script>
</body>
</html>"""
    return web.Response(text=html_content, content_type="text/html")

async def handle_webapp_join(request: web.Request):
    if GLOBAL_BOT_INSTANCE is None:
        return web.json_response({"message": "Бот ещё запускается. Попробуйте позже."}, status=503)
    try:
        payload = await request.json()
        gid = int(payload.get("gid", 0))
        init_data = str(payload.get("init_data", ""))
        device_id = str(payload.get("device_id", ""))[:128]
    except Exception:
        return web.json_response({"message": "Некорректный запрос."}, status=400)

    validated = validate_webapp_init_data(init_data, BOT_TOKEN)
    if not validated or not isinstance(validated.get("user"), dict):
        return web.json_response({"message": "Не удалось подтвердить Telegram-пользователя. Откройте участие из Telegram."}, status=403)
    user_data = validated["user"]
    try:
        from types import SimpleNamespace
        user = SimpleNamespace(
            id=int(user_data["id"]),
            full_name=" ".join(filter(None, [user_data.get("first_name", ""), user_data.get("last_name", "")])).strip() or "Участник"
        )
    except Exception:
        return web.json_response({"message": "Не удалось определить пользователя Telegram."}, status=400)

    result = {"message": "Запрос обработан.", "channels": []}
    async def webapp_reply(message, markup=None, extra_data=None):
        result["message"] = message
        if extra_data and extra_data.get("unsubscribed"):
            result["channels"] = extra_data["unsubscribed"]

    await process_join_user(
        GLOBAL_BOT_INSTANCE, gid, user, webapp_reply,
        ip_address=get_client_ip(request), device_id=device_id
    )
    return web.json_response(result)


def authenticate_webapp_request(request: web.Request):
    validated = validate_webapp_init_data(request.headers.get("X-Telegram-Init-Data", ""), BOT_TOKEN)
    if not validated or not isinstance(validated.get("user"), dict):
        return None
    try:
        auth_date = int(validated.get("auth_date", "0"))
        if auth_date <= 0 or abs(now_ts() - auth_date) > 86400:
            return None
        u = validated["user"]
        return {"id": int(u["id"]), "first_name": str(u.get("first_name", ""))[:128],
                "last_name": str(u.get("last_name", ""))[:128], "username": str(u.get("username", ""))[:64], "photo_url": str(u.get("photo_url", ""))[:2048]}
    except Exception:
        return None

def serialize_giveaway(row):
    gid = int(row["id"])
    channel = str(row.get("channel_id") or "")
    return {"id": gid, "channel_id": channel, "channel_title": channel,
            "text_preview": re.sub(r"<[^>]*>", "", str(row.get("text") or ""))[:110],
            "status": row.get("status"), "kind": row.get("kind"),
            "winners_cnt": int(row.get("winners_cnt") or 1), "participants": count_participants(gid),
            "created_at": fmt_ts(int(row.get("post_at") or row.get("end_at") or now_ts()))}

async def handle_webapp_dashboard(request: web.Request):
    user = authenticate_webapp_request(request)
    if not user:
        return web.json_response({"message": "Сессия Telegram недействительна. Закрой и заново открой Web App."}, status=403)
    rows = db.execute("SELECT * FROM giveaways WHERE created_by=? ORDER BY id DESC LIMIT 100", (user["id"],)).fetchall()
    return web.json_response({"user": user, "giveaways": [serialize_giveaway(r) for r in rows]})

async def handle_webapp_create_giveaway(request: web.Request):
    if GLOBAL_BOT_INSTANCE is None:
        return web.json_response({"message": "Бот ещё запускается. Попробуй позже."}, status=503)
    user = authenticate_webapp_request(request)
    if not user:
        return web.json_response({"message": "Сессия Telegram недействительна. Перезапусти Web App."}, status=403)
    try:
        p = await request.json()
        channel_ref, body = str(p.get("channel", "")).strip(), str(p.get("text", "")).strip()
        kind, button = str(p.get("kind", "normal")), str(p.get("button", "🎁 Участвовать")).strip()[:40] or "🎁 Участвовать"
        winners = int(p.get("winners", 1))
        max_raw = str(p.get("max_participants", "")).strip()
        max_participants = int(max_raw) if max_raw else None
        end_raw = str(p.get("end_at", "")).strip()
    except Exception:
        return web.json_response({"message": "Проверь поля формы и попробуй ещё раз."}, status=400)
    if not channel_ref or not body:
        return web.json_response({"message": "Укажи канал и текст публикации."}, status=400)
    if kind not in ("quick", "normal") or not 1 <= winners <= 100:
        return web.json_response({"message": "Проверь тип конкурса и число победителей (1–100)."}, status=400)
    if max_participants is not None and (max_participants < winners or max_participants > 10000000):
        return web.json_response({"message": "Лимит участников не может быть меньше числа победителей."}, status=400)
    if kind == "quick":
        winners, max_participants = 1, 1
    end_at = None
    if end_raw:
        try:
            dt = datetime.fromisoformat(end_raw)
            if dt.tzinfo is None: dt = dt.replace(tzinfo=TZ)
            end_at = int(dt.timestamp())
            if end_at <= now_ts(): raise ValueError()
        except Exception:
            return web.json_response({"message": "Укажи корректную будущую дату итогов."}, status=400)
    try:
        normalized = channel_ref
        if "/" in normalized and not normalized.startswith("@") and not normalized.startswith("-"):
            normalized = "@" + normalized.rstrip("/").split("/")[-1]
        if not normalized.startswith("@") and not normalized.startswith("-"): normalized = "@" + normalized
        chat = await GLOBAL_BOT_INSTANCE.get_chat(normalized)
        me = await GLOBAL_BOT_INSTANCE.get_me()
        bm = await GLOBAL_BOT_INSTANCE.get_chat_member(chat.id, me.id)
        if bm.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR):
            return web.json_response({"message": "Сначала добавь бота администратором выбранного канала."}, status=400)
        um = await GLOBAL_BOT_INSTANCE.get_chat_member(chat.id, user["id"])
        if um.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR):
            return web.json_response({"message": "Твой аккаунт не является администратором этого канала."}, status=403)
    except Exception as e:
        log.info("WebApp channel validation failed for user %s: %s", user["id"], e)
        return web.json_response({"message": "Не удалось проверить канал. Проверь ссылку и права администратора."}, status=400)
    try:
        cur = db.execute("INSERT INTO giveaways (channel_id,kind,text,photo,button,winners_cnt,max_participants,post_at,end_at,status,created_by,extra_channels,sub_targets_json) VALUES (?,?,?,?,?,?,?,?,?, 'scheduled', ?, '', '')",
            (str(chat.id), kind, body, None, button, winners, max_participants, now_ts(), end_at, user["id"]))
        db.commit()
        gid = int(cur.lastrowid)
    except Exception:
        db.rollback()
        log.exception("WebApp: failed to create giveaway")
        return web.json_response({"message": "Не удалось сохранить конкурс в базе."}, status=500)
    try:
        await publish(GLOBAL_BOT_INSTANCE, gid)
        return web.json_response({"ok": True, "id": gid, "message": f"Конкурс #{gid} опубликован в канале."})
    except Exception:
        log.exception("WebApp: failed to publish giveaway #%s", gid)
        db.execute("UPDATE giveaways SET status='cancelled' WHERE id=?", (gid,))
        db.commit()
        return web.json_response({"message": "Конкурс сохранён, но публикация не удалась. Проверь права бота на публикацию."}, status=502)

async def handle_webapp_giveaway_detail(request: web.Request):
    user = authenticate_webapp_request(request)
    if not user:
        return web.json_response({"message": "Сессия Telegram недействительна."}, status=403)
    try: gid = int(request.match_info["gid"])
    except Exception: return web.json_response({"message": "Некорректный ID конкурса."}, status=400)
    ga = db.execute("SELECT * FROM giveaways WHERE id=? AND created_by=?", (gid, user["id"])).fetchone()
    if not ga: return web.json_response({"message": "Конкурс не найден или нет доступа."}, status=404)
    people = db.execute("SELECT user_id,name,is_winner,joined_at FROM participants WHERE giveaway_id=? ORDER BY joined_at", (gid,)).fetchall()
    return web.json_response({"giveaway": serialize_giveaway(ga), "participants": [
        {"user_id": int(p["user_id"]), "name": p.get("name") or "", "is_winner": bool(p.get("is_winner")), "joined_at": int(p.get("joined_at") or 0)} for p in people]})


async def handle_cosmic_webapp(request: web.Request):
    return web.FileResponse(os.path.join(os.path.dirname(__file__), "webapp.html"))

async def start_web_server():
    app = web.Application()
    app.router.add_get("/", handle_ping)
    app.router.add_get("/health", handle_ping)
    app.router.add_get("/webapp", handle_webapp_page)
    app.router.add_get("/app", handle_cosmic_webapp)
    app.router.add_get("/api/dashboard", handle_webapp_dashboard)
    app.router.add_post("/api/giveaways", handle_webapp_create_giveaway)
    app.router.add_get("/api/giveaways/{gid}", handle_webapp_giveaway_detail)
    app.router.add_post("/api/join", handle_webapp_join)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    log.info("HTTP server started on port %s", port)
    return runner

async def main():
    global GLOBAL_BOT_INSTANCE, BOT_USERNAME
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    GLOBAL_BOT_INSTANCE = bot
    me = await bot.get_me()
    BOT_USERNAME = me.username or ""
    webapp_url = os.getenv("WEBAPP_URL", "https://konkurs-bot-gmu9.onrender.com/app").strip()
    try:
        await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Открыть панель", web_app=WebAppInfo(url=webapp_url)))
        log.info("Telegram Web App menu button configured: %s", webapp_url)
    except Exception:
        log.exception("Не удалось настроить кнопку Web App в меню бота")
    dp = Dispatcher()
    dp.include_router(router)
    runner = await start_web_server()
    scheduler_task = asyncio.create_task(scheduler(bot))
    try:
        await dp.start_polling(bot)
    finally:
        scheduler_task.cancel()
        try:
            await scheduler_task
        except asyncio.CancelledError:
            pass
        await runner.cleanup()
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
