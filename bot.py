import urllib.parse
import hmac
import hashlib
import base64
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
"""

import asyncio
from datetime import datetime, timedelta
import html
import re
import logging
import os
import random
import secrets
import sqlite3
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    InputMediaPhoto,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    MenuButtonDefault,
    BotCommand,
    ChatMemberUpdated,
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
DB_PATH_CONFIG = os.getenv("DB_PATH", "giveaways.db").strip()
BOT_USERNAME = ""  # сохраняется автоматически при старте бота
RESULTS_PHOTO = "https://i.ibb.co/9kHBkcD7/IMG-20261224-023759.jpg"
OWNER_ID_RAW = os.getenv("OWNER_ID", "8032155670").strip()
OWNER_ID = int(OWNER_ID_RAW) if OWNER_ID_RAW.isdigit() else 8032155670  # Telegram ID владельца бота
ANTI_TWIN_SECRET = os.getenv("ANTI_TWIN_SECRET", BOT_TOKEN).strip() or BOT_TOKEN

if not BOT_TOKEN:
    raise SystemExit("Заполните BOT_TOKEN в переменных окружения на хостинге!")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("giveaway")


# ───────────────────────── веб-приложение ─────────────────────────
from aiohttp import web
from pathlib import Path
import urllib.parse

WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()
# BotHost может передать домен без схемы — Telegram требует полный HTTPS URL.
if WEBAPP_URL and "://" not in WEBAPP_URL:
    WEBAPP_URL = "https://" + WEBAPP_URL
WEBAPP_HOST = os.getenv("WEBAPP_HOST", "0.0.0.0").strip()
WEBAPP_PORT = int(os.getenv("SERVER_PORT", os.getenv("PORT", os.getenv("WEBAPP_PORT", "10000"))))

def validate_telegram_init_data(init_data: str):
    """Проверяет подпись Telegram Mini App initData и возвращает безопасный код причины отказа."""
    if not init_data:
        return None, "empty_init_data"
    if len(init_data) > 8192:
        return None, "init_data_too_large"
    try:
        pairs = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except Exception:
        return None, "malformed_init_data"
    received_hash = pairs.pop("hash", "")
    if not received_hash:
        return None, "missing_hash"
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calculated = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated, received_hash):
        return None, "invalid_signature"
    try:
        auth_date = int(pairs.get("auth_date", "0"))
    except (TypeError, ValueError):
        return None, "invalid_auth_date"
    if not auth_date or abs(now_ts() - auth_date) > 86400:
        return None, "expired_auth_data"
    try:
        user = json.loads(pairs.get("user", "{}"))
    except (TypeError, ValueError):
        return None, "invalid_user"
    if not isinstance(user, dict) or not user.get("id"):
        return None, "invalid_user"
    return user, None

@web.middleware
async def miniapp_auth(request, handler):
    # Браузерный CORS preflight не содержит Authorization. Он не является
    # API-вызовом и не должен проходить Telegram initData-аутентификацию.
    if request.method == "OPTIONS":
        return await handler(request)
    if request.path in ("/", "/favicon.ico") or request.path.startswith("/assets/") or request.path.startswith("/media/giveaway/") or request.path == "/health":
        return await handler(request)
    # Некоторые прокси/хостинги удаляют Authorization перед передачей запроса приложению.
    # Поэтому Mini App дублирует initData в отдельном заголовке, который используем как fallback.
    raw = request.headers.get("Authorization", "")
    if raw.startswith("tma "):
        init_data = raw[4:].strip()
    else:
        init_data = request.headers.get("X-Telegram-Init-Data", "").strip()
    if not init_data:
        user, reason = None, "missing_tma_authorization"
    else:
        user, reason = validate_telegram_init_data(init_data)
    if not user:
        # Не записываем initData, Telegram ID, подпись или токен в логи.
        log.warning("Mini App auth rejected: method=%s reason=%s path=%s origin=%s",
                    request.method, reason, request.path, request.headers.get("Origin", "")[:160])
        return web.json_response({
            "ok": False,
            "error": "Telegram authorization required",
            "reason": reason,
            "message": "Не удалось подтвердить вход через Telegram. Закройте Mini App и откройте его заново кнопкой в боте."
        }, status=401)
    request["tg_user"] = user
    return await handler(request)

async def web_health(request):
    return web.json_response({"status": "ok", "app": "giveaway-miniapp"})

ANTI_TWIN_HIGH_RISK_THRESHOLD = max(1, min(100, int(os.getenv("ANTI_TWIN_HIGH_RISK_THRESHOLD", "70"))))


def _b64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _b64url_decode(value: str) -> bytes:
    value = str(value or "")
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _webauthn_config(request):
    """Определяет WebAuthn RP из HTTPS origin Mini App без ручной настройки."""
    origin_header = str(request.headers.get("Origin") or "").strip()
    parsed = urllib.parse.urlsplit(origin_header)
    request_host = urllib.parse.urlsplit("//" + str(request.headers.get("Host") or request.host)).hostname
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment
            or not request_host or parsed.hostname.lower() != request_host.lower()):
        raise web.HTTPForbidden(text="Passkey доступен только на исходном HTTPS-домене приложения.")
    return parsed.hostname.lower(), f"https://{parsed.netloc}"


def _stepup_issue(user_id: int, method: str) -> str:
    token = secrets.token_urlsafe(32)
    digest = _anti_twin_identifier_hash("stepup:" + token)
    db.execute("INSERT INTO anti_twin_stepup_tokens(token_hash,user_id,method,expires_at,used_at) VALUES(?,?,?,?,NULL)",
               (digest, user_id, method, now_ts() + 300))
    db.commit()
    return token


def _stepup_consume(user_id: int, token: str | None) -> bool:
    if not token:
        return False
    digest = _anti_twin_identifier_hash("stepup:" + token)
    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute("SELECT token_hash FROM anti_twin_stepup_tokens WHERE token_hash=? AND user_id=? AND expires_at>? AND used_at IS NULL",
                         (digest, user_id, now_ts())).fetchone()
        if not row:
            db.rollback()
            return False
        cur = db.execute("UPDATE anti_twin_stepup_tokens SET used_at=? WHERE token_hash=? AND user_id=? AND used_at IS NULL",
                         (now_ts(), digest, user_id))
        if cur.rowcount != 1:
            db.rollback()
            return False
        db.commit()
        return True
    except Exception:
        db.rollback()
        raise


def anti_twin_risk_for_join(user_id: int, device_id: str | None, installation_id: str | None) -> dict:
    hashes = [_anti_twin_identifier_hash(v) for v in (device_id, installation_id) if v]
    linked = set()
    for digest in hashes:
        linked.update(int(x["user_id"]) for x in db.execute(
            "SELECT DISTINCT user_id FROM device_identifier_accounts WHERE identifier_hash=?", (digest,)).fetchall())
    key_versions = 0
    if installation_id:
        ih = _anti_twin_identifier_hash(installation_id)
        key_versions = int(db.execute("SELECT COUNT(DISTINCT key_fingerprint) AS n FROM installation_key_registry WHERE installation_hash=?",
                                      (ih,)).fetchone()["n"])
    linked.discard(int(user_id))
    linked_count = len(linked)
    score = min(100, linked_count * 35 + max(0, len(hashes)-1) * 10 + (15 if key_versions > 1 else 0))
    return {"score": score, "linked_accounts": sorted(linked), "key_versions": key_versions}


async def web_security_status(request):
    uid = int(request["tg_user"]["id"])
    passkeys = int(db.execute("SELECT COUNT(*) AS n FROM anti_twin_passkeys WHERE user_id=?", (uid,)).fetchone()["n"])
    eligible = int(db.execute(
        "SELECT COUNT(*) AS n FROM anti_twin_passkeys WHERE user_id=? AND created_at<=?",
        (uid, now_ts()-86400)).fetchone()["n"])
    return web.json_response({"ok": True, "passkey_count": passkeys, "passkey_eligible_count": eligible,
                              "high_risk_threshold": ANTI_TWIN_HIGH_RISK_THRESHOLD})


async def web_passkey_register_options(request):
    uid = int(request["tg_user"]["id"])
    rp_id, _ = _webauthn_config(request)
    try:
        from webauthn import generate_registration_options, options_to_json
        from webauthn.helpers.structs import AuthenticatorSelectionCriteria, ResidentKeyRequirement, UserVerificationRequirement
    except ImportError:
        raise web.HTTPServiceUnavailable(text="Passkey-модуль не установлен. Требуется обновление зависимостей.")
    options = generate_registration_options(
        rp_id=rp_id, rp_name="Giveaway Security", user_id=str(uid).encode(),
        user_name=str(uid), user_display_name="Telegram " + str(uid),
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.REQUIRED
        )
    )
    challenge = _b64url_encode(options.challenge)
    db.execute("INSERT INTO anti_twin_passkey_challenges(user_id,purpose,challenge,expires_at) VALUES(?,?,?,?) "
               "ON CONFLICT(user_id,purpose) DO UPDATE SET challenge=excluded.challenge,expires_at=excluded.expires_at",
               (uid, "register", challenge, now_ts()+300))
    db.commit()
    return web.json_response(json.loads(options_to_json(options)))


async def web_passkey_register_verify(request):
    uid = int(request["tg_user"]["id"])
    rp_id, origin = _webauthn_config(request)
    try:
        from webauthn import verify_registration_response
    except ImportError:
        raise web.HTTPServiceUnavailable(text="Passkey-модуль не установлен.")
    credential = await request.json()
    if not isinstance(credential, dict) or not isinstance(credential.get("response"), dict):
        raise web.HTTPBadRequest(text="Некорректный ответ Passkey.")
    db.execute("BEGIN IMMEDIATE")
    try:
        challenge = db.execute(
            "SELECT challenge FROM anti_twin_passkey_challenges WHERE user_id=? AND purpose='register' AND expires_at>?",
            (uid, now_ts())
        ).fetchone()
        if not challenge:
            db.rollback()
            raise web.HTTPBadRequest(text="Срок регистрации Passkey истёк или запрос уже использован.")
        try:
            verified = verify_registration_response(
                credential=credential, expected_challenge=_b64url_decode(challenge["challenge"]),
                expected_rp_id=rp_id, expected_origin=origin, require_user_verification=True
            )
        except Exception as exc:
            db.rollback()
            log.warning("Passkey registration rejected for user %s: %s", uid, type(exc).__name__)
            raise web.HTTPBadRequest(text="Passkey не прошёл проверку. Повторите попытку.")
        credential_id = _b64url_encode(verified.credential_id)
        try:
            # Credential ID глобально уникален: нельзя перезаписывать ключ другого Telegram-аккаунта.
            db.execute("INSERT INTO anti_twin_passkeys(credential_id,user_id,public_key,sign_count,transports_json,created_at,last_used) VALUES(?,?,?,?,?,?,NULL)",
                       (credential_id, uid, _b64url_encode(verified.credential_public_key), int(verified.sign_count),
                        json.dumps(credential["response"].get("transports", [])), now_ts()))
        except sqlite3.IntegrityError:
            db.rollback()
            raise web.HTTPConflict(text="Этот Passkey уже привязан к другому аккаунту.")
        db.execute("DELETE FROM anti_twin_passkey_challenges WHERE user_id=? AND purpose='register'", (uid,))
        db.commit()
    except web.HTTPException:
        raise
    except Exception:
        db.rollback()
        raise
    return web.json_response({"ok": True, "message": "Passkey добавлен. Теперь его можно использовать для подтверждения подозрительных входов."})


async def web_passkey_auth_options(request):
    uid = int(request["tg_user"]["id"])
    rp_id, _ = _webauthn_config(request)
    try:
        from webauthn import generate_authentication_options, options_to_json
        from webauthn.helpers.structs import PublicKeyCredentialDescriptor, UserVerificationRequirement
    except ImportError:
        raise web.HTTPServiceUnavailable(text="Passkey-модуль не установлен.")
    rows = db.execute("SELECT credential_id,transports_json FROM anti_twin_passkeys WHERE user_id=?", (uid,)).fetchall()
    if not rows:
        raise web.HTTPNotFound(text="Для аккаунта ещё не зарегистрирован Passkey.")
    descriptors = []
    for row in rows:
        try: transports = json.loads(row["transports_json"] or "[]")
        except Exception: transports = []
        descriptors.append(PublicKeyCredentialDescriptor(id=_b64url_decode(row["credential_id"])))
    options = generate_authentication_options(rp_id=rp_id, allow_credentials=descriptors,
                                               user_verification=UserVerificationRequirement.REQUIRED)
    challenge = _b64url_encode(options.challenge)
    db.execute("INSERT INTO anti_twin_passkey_challenges(user_id,purpose,challenge,expires_at) VALUES(?,?,?,?) "
               "ON CONFLICT(user_id,purpose) DO UPDATE SET challenge=excluded.challenge,expires_at=excluded.expires_at",
               (uid, "authenticate", challenge, now_ts()+300))
    db.commit()
    return web.json_response(json.loads(options_to_json(options)))


async def web_passkey_auth_verify(request):
    uid = int(request["tg_user"]["id"])
    rp_id, origin = _webauthn_config(request)
    try:
        from webauthn import verify_authentication_response
    except ImportError:
        raise web.HTTPServiceUnavailable(text="Passkey-модуль не установлен.")
    credential = await request.json()
    if not isinstance(credential, dict):
        raise web.HTTPBadRequest(text="Некорректный ответ Passkey.")
    credential_id = str(credential.get("id") or credential.get("rawId") or "")
    if not credential_id:
        raise web.HTTPBadRequest(text="В ответе Passkey отсутствует идентификатор ключа.")
    db.execute("BEGIN IMMEDIATE")
    try:
        challenge = db.execute(
            "SELECT challenge FROM anti_twin_passkey_challenges WHERE user_id=? AND purpose='authenticate' AND expires_at>?",
            (uid, now_ts())
        ).fetchone()
        if not challenge:
            db.rollback()
            raise web.HTTPBadRequest(text="Срок проверки Passkey истёк или запрос уже использован.")
        row = db.execute("SELECT * FROM anti_twin_passkeys WHERE credential_id=? AND user_id=?",
                         (credential_id, uid)).fetchone()
        if not row:
            db.rollback()
            raise web.HTTPForbidden(text="Этот Passkey не принадлежит аккаунту.")
        try:
            verified = verify_authentication_response(
                credential=credential, expected_challenge=_b64url_decode(challenge["challenge"]),
                expected_rp_id=rp_id, expected_origin=origin,
                credential_public_key=_b64url_decode(row["public_key"]),
                credential_current_sign_count=int(row["sign_count"]), require_user_verification=True
            )
        except Exception as exc:
            db.rollback()
            log.warning("Passkey authentication rejected for user %s: %s", uid, type(exc).__name__)
            raise web.HTTPForbidden(text="Passkey не прошёл проверку.")
        stamp = now_ts()
        db.execute("UPDATE anti_twin_passkeys SET sign_count=?,last_used=? WHERE credential_id=? AND user_id=?",
                   (int(verified.new_sign_count), stamp, credential_id, uid))
        db.execute("DELETE FROM anti_twin_passkey_challenges WHERE user_id=? AND purpose='authenticate'", (uid,))
        token = secrets.token_urlsafe(32)
        token_hash = _anti_twin_identifier_hash("stepup:" + token)
        db.execute("INSERT INTO anti_twin_stepup_tokens(token_hash,user_id,method,expires_at,used_at) VALUES(?,?,?,?,NULL)",
                   (token_hash, uid, "passkey", stamp + 300))
        db.commit()
    except web.HTTPException:
        raise
    except Exception:
        db.rollback()
        raise
    return web.json_response({"ok": True, "step_up_token": token, "method": "passkey"})


async def resolve_channel_scope(bot, raw_channel):
    raw = str(raw_channel or "").strip()
    if not raw:
        raise web.HTTPBadRequest(text="Не указан канал")
    try:
        chat = await bot.get_chat(raw)
    except Exception:
        raise web.HTTPBadRequest(text="Не удалось найти канал. Проверьте @username или добавьте бота администратором.")
    channel_key = str(chat.id)
    aliases = {raw, channel_key}
    if getattr(chat, "username", None):
        aliases.add("@" + str(chat.username).lstrip("@"))
    for alias in aliases:
        db.execute("INSERT OR IGNORE INTO anti_twin_channel_aliases(channel_id,channel_alias) VALUES(?,?)",(channel_key,alias))
    db.commit()
    return channel_key, (getattr(chat, "title", None) or getattr(chat, "username", None) or raw)


async def verify_channel_block_admin(request, raw_channel):
    bot = request.app["bot"]
    uid = int(request["tg_user"]["id"])
    channel_key, title = await resolve_channel_scope(bot, raw_channel)
    try:
        me = await bot.get_me()
        chat = await bot.get_chat(int(channel_key))
        bot_member = await bot.get_chat_member(chat.id, me.id)
        admin_member = await bot.get_chat_member(chat.id, uid)
    except Exception:
        raise web.HTTPForbidden(text="Бот должен быть администратором канала, а у вас должны быть права администратора.")
    if not is_telegram_channel_admin(bot_member):
        raise web.HTTPForbidden(text="Бот не является администратором этого канала.")
    if not is_telegram_channel_admin(admin_member):
        raise web.HTTPForbidden(text="Управлять блокировками могут только администраторы этого канала.")
    return channel_key, title


async def web_channel_blacklist(request):
    uid = int(request["tg_user"]["id"])
    bot = request.app["bot"]
    if request.method == "GET":
        raw_channel = request.query.get("channel_id", "").strip()
        if not raw_channel:
            saved = db.execute(
                "SELECT channel_id FROM user_saved_channels WHERE user_id=? ORDER BY title COLLATE NOCASE", (uid,)
            ).fetchall()
            legacy = db.execute(
                "SELECT DISTINCT channel_id FROM giveaways WHERE created_by=? ORDER BY channel_id", (uid,)
            ).fetchall()
            candidates = list(dict.fromkeys([str(x["channel_id"]) for x in saved + legacy]))
            channels = []
            for raw_channel in candidates:
                try:
                    key, title = await verify_channel_block_admin(request, raw_channel)
                    save_user_channel(uid, await bot.get_chat(key))
                    if not any(x["channel_id"] == key for x in channels):
                        channels.append({"channel_id": key, "title": title})
                except web.HTTPException:
                    continue
            return web.json_response({"ok": True, "channels": channels})
        channel_key, title = await verify_channel_block_admin(request, raw_channel)
        save_user_channel(uid, await bot.get_chat(channel_key))
        users = db.execute("SELECT user_id,reason,created_at,active FROM anti_twin_channel_user_blacklist WHERE channel_id=? ORDER BY created_at DESC LIMIT 500",(channel_key,)).fetchall()
        usernames = db.execute("SELECT username,reason,created_at,active FROM anti_twin_channel_username_blacklist WHERE channel_id=? ORDER BY created_at DESC LIMIT 500",(channel_key,)).fetchall()
        identifiers = db.execute("SELECT identifier_hash,identifier_type,substr(identifier_hash,1,12) AS fingerprint,reason,created_at,active FROM anti_twin_channel_identifier_blacklist WHERE channel_id=? ORDER BY created_at DESC LIMIT 500",(channel_key,)).fetchall()
        known = db.execute("""
            SELECT r.identifier_hash,r.identifier_type,substr(r.identifier_hash,1,12) AS fingerprint,
                   COUNT(DISTINCT c.user_id) AS account_count
            FROM device_identifier_registry r
            JOIN giveaway_device_claims c ON c.identifier_hash=r.identifier_hash
            JOIN giveaways g ON g.id=c.giveaway_id
            WHERE (g.channel_id=? OR g.channel_id IN
                   (SELECT channel_alias FROM anti_twin_channel_aliases WHERE channel_id=?))
            GROUP BY r.identifier_hash,r.identifier_type
            ORDER BY MAX(r.last_seen) DESC LIMIT 500
        """,(channel_key,channel_key)).fetchall()
        return web.json_response({"ok":True,"channel_id":channel_key,"channel_title":title,
                                  "users":users,"usernames":usernames,"identifiers":identifiers,"known_identifiers":known})
    data = await request.json()
    channel_key, title = await verify_channel_block_admin(request, data.get("channel_id"))
    action = str(data.get("action") or "")
    reason = str(data.get("reason") or "").strip()[:300]
    stamp = now_ts()
    if action in ("add_user","remove_user"):
        try: target = int(data.get("user_id"))
        except (TypeError,ValueError): raise web.HTTPBadRequest(text="Некорректный Telegram ID")
        if target <= 0 or target == uid: raise web.HTTPBadRequest(text="Некорректный Telegram ID")
        if action == "add_user":
            if len(reason)<3: raise web.HTTPBadRequest(text="Укажите причину (минимум 3 символа)")
            db.execute("""INSERT INTO anti_twin_channel_user_blacklist(channel_id,user_id,reason,created_by,created_at,active)
                VALUES(?,?,?,?,?,1) ON CONFLICT(channel_id,user_id) DO UPDATE SET reason=excluded.reason,
                created_by=excluded.created_by,created_at=excluded.created_at,active=1""",(channel_key,target,reason,uid,stamp))
            msg="Участник заблокирован в этом канале"
        else:
            db.execute("UPDATE anti_twin_channel_user_blacklist SET active=0 WHERE channel_id=? AND user_id=?",(channel_key,target))
            msg="Блокировка участника в этом канале снята"
    elif action in ("add_username","remove_username"):
        username=str(data.get("username") or "").strip().lstrip("@").lower()
        if not re.fullmatch(r"[a-z0-9_]{5,32}",username): raise web.HTTPBadRequest(text="Некорректный username")
        if action=="add_username":
            if len(reason)<3: raise web.HTTPBadRequest(text="Укажите причину (минимум 3 символа)")
            db.execute("""INSERT INTO anti_twin_channel_username_blacklist(channel_id,username,reason,created_by,created_at,active)
                VALUES(?,?,?,?,?,1) ON CONFLICT(channel_id,username) DO UPDATE SET reason=excluded.reason,
                created_by=excluded.created_by,created_at=excluded.created_at,active=1""",(channel_key,username,reason,uid,stamp))
            msg="Username заблокирован в этом канале"
        else:
            db.execute("UPDATE anti_twin_channel_username_blacklist SET active=0 WHERE channel_id=? AND username=?",(channel_key,username))
            msg="Блокировка username снята"
    elif action in ("add_registered_identifier","remove_identifier"):
        digest=str(data.get("identifier_hash") or "").strip().lower()
        if action=="add_registered_identifier":
            kind=str(data.get("identifier_type") or "")
            if kind not in ("device_uuid","installation_id"): raise web.HTTPBadRequest(text="Неизвестный тип идентификатора")
            if len(reason)<3: raise web.HTTPBadRequest(text="Укажите причину (минимум 3 символа)")
            registered=db.execute("""SELECT 1 FROM giveaway_device_claims c
                JOIN giveaways g ON g.id=c.giveaway_id
                JOIN device_identifier_registry r ON r.identifier_hash=c.identifier_hash
                WHERE c.identifier_hash=? AND r.identifier_type=? AND
                (g.channel_id=? OR g.channel_id IN (SELECT channel_alias FROM anti_twin_channel_aliases WHERE channel_id=?))
                LIMIT 1""",(digest,kind,channel_key,channel_key)).fetchone()
            if not registered: raise web.HTTPBadRequest(text="Этот идентификатор не встречался в конкурсах выбранного канала")
            db.execute("""INSERT INTO anti_twin_channel_identifier_blacklist(channel_id,identifier_hash,identifier_type,reason,created_by,created_at,active)
                VALUES(?,?,?,?,?,?,1) ON CONFLICT(channel_id,identifier_hash) DO UPDATE SET identifier_type=excluded.identifier_type,
                reason=excluded.reason,created_by=excluded.created_by,created_at=excluded.created_at,active=1""",(channel_key,digest,kind,reason,uid,stamp))
            msg="Идентификатор заблокирован в этом канале"
        else:
            db.execute("UPDATE anti_twin_channel_identifier_blacklist SET active=0 WHERE channel_id=? AND identifier_hash=?",(channel_key,digest))
            msg="Блокировка идентификатора снята"
    else:
        raise web.HTTPBadRequest(text="Неизвестная операция")
    db.commit()
    log.info("Channel anti-twin blacklist updated: channel=%s actor=%s action=%s",channel_key,uid,action)
    return web.json_response({"ok":True,"message":msg,"channel_id":channel_key})


def channel_blacklist_match(channel_id: str, user_id: int, device_id: str | None,
                            installation_id: str | None, username: str | None = None):
    row=db.execute("SELECT reason FROM anti_twin_channel_user_blacklist WHERE channel_id=? AND user_id=? AND active=1",(channel_id,user_id)).fetchone()
    if row:return {"type":"account","reason":row["reason"]}
    normalized=str(username or "").strip().lstrip("@").lower()
    if normalized:
        row=db.execute("SELECT reason FROM anti_twin_channel_username_blacklist WHERE channel_id=? AND username=? AND active=1",(channel_id,normalized)).fetchone()
        if row:return {"type":"username","reason":row["reason"]}
    for kind,raw in (("device_uuid",device_id),("installation_id",installation_id)):
        if raw:
            digest=_anti_twin_identifier_hash(raw)
            row=db.execute("SELECT reason FROM anti_twin_channel_identifier_blacklist WHERE channel_id=? AND identifier_hash=? AND active=1",(channel_id,digest)).fetchone()
            if row:return {"type":kind,"reason":row["reason"]}
    return None


def global_blacklist_match(user_id: int, device_id: str | None, installation_id: str | None, username: str | None = None):
    row = db.execute("SELECT reason FROM anti_twin_global_blacklist WHERE user_id=? AND active=1",(user_id,)).fetchone()
    if row: return {"type":"account","reason":row["reason"]}
    normalized_username = str(username or "").strip().lstrip("@").lower()
    if normalized_username:
        row = db.execute("SELECT reason FROM anti_twin_global_username_blacklist WHERE username=? AND active=1",(normalized_username,)).fetchone()
        if row: return {"type":"username","reason":row["reason"]}
    for kind, raw in (("device_uuid",device_id),("installation_id",installation_id)):
        if raw:
            digest = _anti_twin_identifier_hash(raw)
            row = db.execute("SELECT reason FROM anti_twin_global_identifier_blacklist WHERE identifier_hash=? AND active=1",(digest,)).fetchone()
            if row: return {"type":kind,"reason":row["reason"]}
    return None


async def web_join(request):
    """Регистрация участника из Mini App с серверной проверкой Telegram и device UUID."""
    import uuid
    from types import SimpleNamespace

    data = await request.json()
    try:
        gid = int(data.get("giveaway_id"))
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Некорректный номер конкурса")

    raw_device = str(data.get("device_id") or "").strip().lower()
    raw_installation = str(data.get("installation_id") or "").strip().lower()
    device_id = installation_id = None
    for raw_value, field_name in ((raw_device, "идентификатор устройства"), (raw_installation, "идентификатор установки")):
        if raw_value:
            try:
                normalized = str(uuid.UUID(raw_value))
            except (ValueError, AttributeError):
                raise web.HTTPBadRequest(text=f"Некорректный {field_name}")
            if field_name == "идентификатор устройства":
                device_id = normalized
            else:
                installation_id = normalized
    raw_metadata = data.get("device_metadata") if isinstance(data.get("device_metadata"), dict) else {}
    device_metadata = {
        key: str(raw_metadata.get(key, ""))[:160]
        for key in ("user_agent", "platform", "language")
        if raw_metadata.get(key)
    }

    ga = get_ga(gid)
    if not ga or ga.get("status") != "active":
        raise web.HTTPConflict(text="Этот конкурс уже завершён или недоступен")

    user_data = request["tg_user"]
    user = SimpleNamespace(
        id=int(user_data["id"]),
        full_name=" ".join(x for x in [user_data.get("first_name", ""), user_data.get("last_name", "")] if x).strip() or "Пользователь"
    )
    proof_ok, proof_status = verify_installation_proof(gid,user.id,device_id,installation_id,
        data.get("installation_proof") if isinstance(data.get("installation_proof"),dict) else None)
    if not proof_ok:
        log_giveaway_event(gid,"anti_twin_proof_rejected",json.dumps({"user_id":user.id,"reason":proof_status},ensure_ascii=False))
        raise web.HTTPBadRequest(text="Не удалось подтвердить ключ установки. Обновите приложение и попробуйте снова.")
    bot = request.app["bot"]
    channel_key, _channel_title = await resolve_channel_scope(bot, ga["channel_id"])
    channel_block = channel_blacklist_match(channel_key, user.id, device_id, installation_id, user_data.get("username"))
    if channel_block:
        log_giveaway_event(gid, "anti_twin_channel_blacklist_blocked", json.dumps({
            "user_id": user.id, "match_type": channel_block["type"], "channel_id": channel_key
        }, ensure_ascii=False))
        raise web.HTTPForbidden(text="Участие недоступно: вы заблокированы в канале проведения этого конкурса.")
    risk = anti_twin_risk_for_join(user.id, device_id, installation_id)
    if risk["score"] >= ANTI_TWIN_HIGH_RISK_THRESHOLD:
        passkey_count = int(db.execute("SELECT COUNT(*) AS n FROM anti_twin_passkeys WHERE user_id=? AND created_at<=?",
                                       (user.id, now_ts()-86400)).fetchone()["n"])
        stepup_token = str(data.get("step_up_token") or "")
        if passkey_count and not _stepup_consume(user.id, stepup_token):
            log_giveaway_event(gid, "anti_twin_stepup_required", json.dumps({
                "user_id": user.id, "risk_score": risk["score"], "linked_accounts": risk["linked_accounts"]
            }, ensure_ascii=False))
            return web.json_response({"ok":False,"verification_required":True,"risk_score":risk["score"],
                "passkey_available":True,
                "message":"Из-за повышенного риска подтвердите вход ранее зарегистрированным Passkey."}, status=428)
        if not passkey_count:
            # Риск сам по себе не блокирует участника: без заранее привязанного ключа
            # это сигнал для организатора. Защита от повторного устройства работает отдельно.
            log_giveaway_event(gid, "anti_twin_stepup_unavailable", json.dumps({
                "user_id": user.id, "risk_score": risk["score"], "linked_accounts": risk["linked_accounts"]
            }, ensure_ascii=False))
        elif stepup_token:
            log_giveaway_event(gid, "anti_twin_stepup_passed", json.dumps({"user_id":user.id,"risk_score":risk["score"]},ensure_ascii=False))
    if proof_status=="missing":
        log_giveaway_event(gid,"anti_twin_proof_missing",json.dumps({"user_id":user.id},ensure_ascii=False))
    # На BotHost приложение может находиться за reverse proxy; X-Real-IP задаётся прокси.
    ip_address = (request.headers.get("X-Real-IP") or request.remote or "").strip() or None
    captured = {"message": "Не удалось зарегистрировать участие", "unsubscribed": []}

    async def capture_reply(message, keyboard=None, extra_data=None):
        captured["message"] = str(message)
        if isinstance(extra_data, dict):
            captured["unsubscribed"] = extra_data.get("unsubscribed", []) or []

    if not allow_registration_attempt(gid, device_id, installation_id, ip_address):
        log_giveaway_event(gid, "anti_twin_rate_limited", json.dumps({"user_id": user.id}, ensure_ascii=False))
        raise web.HTTPTooManyRequests(text="Слишком много попыток регистрации. Подождите 10 минут и попробуйте снова.")

    await process_join_user(
        bot, gid, user, capture_reply, ip_address=ip_address,
        device_id=device_id, installation_id=installation_id,
        device_metadata=device_metadata, key_fingerprint=proof_status
    )
    log_giveaway_event(gid, "web_join_attempt", json.dumps({
        "user_id": user.id,
        "device_id_present": bool(device_id),
        "ip_present": bool(ip_address)
    }, ensure_ascii=False))
    return web.json_response({
        "ok": True,
        "message": captured["message"],
        "unsubscribed": captured.get("unsubscribed", [])
    })


async def web_me(request):
    u = request["tg_user"]
    return web.json_response({"ok": True, "user": {"id": int(u["id"]), "name": " ".join(x for x in [u.get("first_name",""), u.get("last_name","")] if x).strip() or "Пользователь", "username": u.get("username"), "is_owner": int(u["id"]) == OWNER_ID}})

async def web_giveaways(request):
    uid = int(request["tg_user"]["id"])
    rows = db.execute(
        "SELECT g.id,g.channel_id,g.kind,g.text,g.photo,g.button,g.winners_cnt,g.max_participants,g.end_at,g.status,g.created_by,g.claim_minutes,g.extra_channels,g.sub_targets_json,g.post_at,"
        "(SELECT COUNT(*) FROM participants p WHERE p.giveaway_id=g.id) AS participants_count,"
        "(SELECT COUNT(*) FROM winner_claims wc WHERE wc.giveaway_id=g.id) AS claims_count "
        "FROM giveaways g WHERE g.created_by=? ORDER BY g.id DESC LIMIT 100", (uid,)
    ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        photo = str(item.get("photo") or "")
        if photo.startswith("upload:"):
            try:
                upload_id = int(photo.split(":", 1)[1])
            except (TypeError, ValueError):
                upload_id = 0
            if upload_id:
                expires = now_ts() + 30 * 24 * 60 * 60
                payload = f"{uid}.{upload_id}.{expires}"
                signature = hmac.new(
                    ANTI_TWIN_SECRET.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
                ).hexdigest()
                item["photo_url"] = f"/media/giveaway/{payload}.{signature}"
        elif photo.startswith(("https://", "http://")):
            item["photo_url"] = photo
        items.append(item)
    return web.json_response({"ok": True, "items": items})


async def web_giveaway_image(request):
    token = str(request.match_info.get("token") or "")
    try:
        uid_s, upload_id_s, expires_s, signature = token.split(".", 3)
        uid, upload_id, expires = int(uid_s), int(upload_id_s), int(expires_s)
    except (TypeError, ValueError):
        raise web.HTTPNotFound(text="Изображение не найдено")
    if expires < now_ts() or expires > now_ts() + 31 * 24 * 60 * 60:
        raise web.HTTPNotFound(text="Срок ссылки на изображение истёк")
    payload = f"{uid}.{upload_id}.{expires}"
    expected = hmac.new(
        ANTI_TWIN_SECRET.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise web.HTTPNotFound(text="Изображение не найдено")
    row = db.execute(
        "SELECT image_data,filename,mime_type FROM giveaway_uploads WHERE id=? AND owner_id=?",
        (upload_id, uid)
    ).fetchone()
    if not row:
        raise web.HTTPNotFound(text="Изображение не найдено")
    return web.Response(
        body=row["image_data"],
        content_type=row["mime_type"],
        headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"}
    )


async def web_giveaway_participants(request):
    gid = int(request.match_info["gid"])
    ga = await web_owned_giveaway(request, gid)
    channel_key, _channel_title = await resolve_channel_scope(request.app["bot"], ga["channel_id"])
    rows = db.execute(
        """SELECT p.user_id,p.name,p.joined_at,p.is_winner,
                  EXISTS(SELECT 1 FROM anti_twin_channel_user_blacklist b WHERE b.channel_id=? AND b.user_id=p.user_id AND b.active=1) AS is_channel_blocked
           FROM participants p WHERE p.giveaway_id=?
           ORDER BY joined_at,user_id""",
        (channel_key, gid)
    ).fetchall()
    return web.json_response({"ok": True, "items": rows})


async def web_device_review(request):
    gid = int(request.match_info["gid"])
    await web_owned_giveaway(request, gid)
    rows = db.execute(
        """SELECT c.identifier_type,substr(c.identifier_hash,1,12) AS fingerprint,
                  c.user_id,c.claimed_at,
                  (SELECT COUNT(DISTINCT a.user_id) FROM device_identifier_accounts a
                   WHERE a.identifier_hash=c.identifier_hash) AS linked_account_count,
                  (SELECT GROUP_CONCAT(DISTINCT a.user_id) FROM device_identifier_accounts a
                   WHERE a.identifier_hash=c.identifier_hash) AS linked_user_ids,
                  (SELECT COUNT(DISTINCT k.key_fingerprint) FROM installation_key_registry k
                   WHERE k.installation_hash=c.identifier_hash) AS key_versions
           FROM giveaway_device_claims c
           WHERE c.giveaway_id=? ORDER BY c.claimed_at""",
        (gid,)
    ).fetchall()
    events = db.execute(
        "SELECT event_type,details,created_at FROM giveaway_events "
        "WHERE giveaway_id=? AND event_type IN ('anti_twin_blocked','anti_twin_rate_limited') ORDER BY id DESC LIMIT 100",
        (gid,)
    ).fetchall()
    account_risks=[]
    for account_id in sorted({int(row["user_id"]) for row in rows}):
        hashes=[x["identifier_hash"] for x in db.execute("SELECT identifier_hash FROM device_identifier_accounts WHERE user_id=?",(account_id,)).fetchall()]
        linked=set()
        if hashes:
            marks=",".join("?" for _ in hashes)
            linked={int(x["user_id"]) for x in db.execute(f"SELECT DISTINCT user_id FROM device_identifier_accounts WHERE identifier_hash IN ({marks})",hashes).fetchall()}
        linked.discard(account_id)
        edge_count=int(db.execute("SELECT COALESCE(SUM(occurrences),0) AS n FROM anti_twin_account_links WHERE source_user_id=?",(account_id,)).fetchone()["n"])
        key_versions=max([int(x.get("key_versions") or 0) for x in rows if int(x["user_id"])==account_id] or [0])
        score=min(100,len(linked)*35+max(0,len(hashes)-1)*10+min(30,edge_count*5)+(15 if key_versions>1 else 0))
        account_risks.append({"user_id":account_id,"risk_score":score,"linked_accounts":sorted(linked),"identifier_count":len(hashes),"confirmed_link_attempts":edge_count,"installation_key_versions":key_versions})
    links=db.execute("""SELECT source_user_id,target_user_id,giveaway_id,identifier_type,first_seen,last_seen,occurrences
        FROM anti_twin_account_links WHERE source_user_id IN (SELECT DISTINCT user_id FROM giveaway_device_claims WHERE giveaway_id=?)
        OR target_user_id IN (SELECT DISTINCT user_id FROM giveaway_device_claims WHERE giveaway_id=?) ORDER BY last_seen DESC LIMIT 200""",(gid,gid)).fetchall()
    return web.json_response({"ok":True,"items":rows,"blocked_attempts":events,"account_risks":account_risks,"account_links":links})


async def web_participant_exclude(request):
    gid = int(request.match_info["gid"])
    await web_owned_giveaway(request, gid)
    if get_ga(gid).get("status") != "active":
        raise web.HTTPConflict(text="Исключать участников можно только до завершения конкурса")
    try:
        user_id = int(request.match_info["user_id"])
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Некорректный ID участника")
    data = await request.json()
    reason = str(data.get("reason") or "").strip()[:300]
    if len(reason) < 3:
        raise web.HTTPBadRequest(text="Укажите причину исключения (минимум 3 символа)")
    row = db.execute(
        "SELECT device_id,ip_address,is_winner FROM participants WHERE giveaway_id=? AND user_id=?",
        (gid, user_id)
    ).fetchone()
    if not row:
        raise web.HTTPNotFound(text="Участник не найден")
    if row["is_winner"]:
        raise web.HTTPConflict(text="Нельзя исключить победителя после выбора")
    db.execute(
        "INSERT OR REPLACE INTO participant_withdrawals(giveaway_id,user_id,device_id,ip_address,withdrawn_at) VALUES(?,?,?,?,?)",
        (gid, user_id, row.get("device_id") or "", row.get("ip_address") or "", now_ts())
    )
    db.execute("DELETE FROM participants WHERE giveaway_id=? AND user_id=?", (gid, user_id))
    db.commit()
    log_giveaway_event(gid, "participant_excluded", json.dumps({"user_id":user_id,"reason":reason},ensure_ascii=False))
    return web.json_response({"ok": True, "message": "Участник исключён"})


async def web_claim_status(request):
    gid = int(request.match_info["gid"])
    await web_owned_giveaway(request, gid)
    try:
        user_id = int(request.match_info["user_id"])
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Некорректный ID победителя")
    data = await request.json()
    new_status = str(data.get("status") or "")
    allowed = {"contacted": "С организатором связались", "agreed": "Получение согласовано"}
    if new_status not in allowed:
        raise web.HTTPBadRequest(text="Неизвестный этап выдачи")
    winner = db.execute(
        "SELECT 1 FROM participants WHERE giveaway_id=? AND user_id=? AND is_winner=1",
        (gid, user_id)
    ).fetchone()
    if not winner:
        raise web.HTTPNotFound(text="Победитель не найден")
    stamp = now_ts()
    db.execute(
        """INSERT INTO winner_claims(giveaway_id,user_id,due_at,status,created_at)
           VALUES(?,?,? ,?,?)
           ON CONFLICT(giveaway_id,user_id) DO UPDATE SET status=excluded.status""",
        (gid, user_id, stamp, new_status, stamp)
    )
    db.commit()
    log_giveaway_event(gid, "prize_status_changed", json.dumps({"user_id":user_id,"status":new_status},ensure_ascii=False))
    return web.json_response({"ok": True, "message": allowed[new_status]})


async def web_giveaway_claims(request):
    gid = int(request.match_info["gid"])
    await web_owned_giveaway(request, gid)
    rows = db.execute(
        """SELECT p.user_id,p.name,COALESCE(wc.status,'not_required') AS status,
                  wc.due_at,COALESCE(wc.created_at,0) AS created_at,
                  1 AS is_current_winner
           FROM participants p
           LEFT JOIN winner_claims wc
             ON wc.giveaway_id=p.giveaway_id AND wc.user_id=p.user_id
           WHERE p.giveaway_id=? AND p.is_winner=1
           ORDER BY p.joined_at,p.user_id""",
        (gid,)
    ).fetchall()
    now = now_ts()
    items = []
    for row in rows:
        item = dict(row)
        item["remaining_seconds"] = max(0, int(item["due_at"] or 0) - now) if item["status"] == "pending" else 0
        items.append(item)
    return web.json_response({"ok": True, "items": items})


async def web_claim_issue(request):
    gid = int(request.match_info["gid"])
    await web_owned_giveaway(request, gid)
    try:
        user_id = int(request.match_info["user_id"])
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Некорректный ID победителя")
    winner = db.execute(
        "SELECT 1 FROM participants WHERE giveaway_id=? AND user_id=? AND is_winner=1",
        (gid, user_id)
    ).fetchone()
    if not winner:
        raise web.HTTPNotFound(text="Этот пользователь не является текущим победителем")
    current = db.execute(
        "SELECT status FROM winner_claims WHERE giveaway_id=? AND user_id=?",
        (gid, user_id)
    ).fetchone()
    if current and current["status"] == "issued":
        raise web.HTTPConflict(text="Выдача этого приза уже отмечена")
    stamp = now_ts()
    db.execute(
        """INSERT INTO winner_claims(giveaway_id,user_id,due_at,status,created_at)
           VALUES(?,?,?,'issued',?)
           ON CONFLICT(giveaway_id,user_id) DO UPDATE SET status='issued'""",
        (gid, user_id, stamp, stamp)
    )
    db.commit()
    log_giveaway_event(gid, "prize_issued", "user_id=" + str(user_id))
    return web.json_response({"ok": True, "message": "Выдача приза отмечена"})


async def web_upload_photo(request):
    uid = int(request["tg_user"]["id"])
    reader = await request.multipart()
    field = await reader.next()
    if field is None or field.name != "photo":
        raise web.HTTPBadRequest(text="Выберите изображение")
    content_type = (field.headers.get("Content-Type") or "").lower()
    if content_type not in ("image/jpeg", "image/png", "image/webp"):
        raise web.HTTPBadRequest(text="Поддерживаются JPG, PNG и WEBP")
    data = await field.read(decode=False)
    if not data or len(data) > 8 * 1024 * 1024:
        raise web.HTTPBadRequest(text="Изображение пустое или превышает 8 МБ")
    ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}[content_type]
    cur = db.execute(
        "INSERT INTO giveaway_uploads(owner_id,image_data,filename,mime_type,created_at) VALUES(?,?,?,?,?)",
        (uid, data, "contest-image." + ext, content_type, now_ts())
    )
    db.commit()
    return web.json_response({"ok": True, "photo": "upload:" + str(cur.lastrowid)})


async def web_owned_giveaway(request, gid):
    uid = int(request["tg_user"]["id"])
    ga = get_ga(gid)
    if not ga:
        raise web.HTTPNotFound(text="Конкурс не найден")
    if ga.get("created_by") != uid and uid != OWNER_ID:
        raise web.HTTPForbidden(text="Нет доступа к этому конкурсу")
    return ga

async def web_edit_giveaway(request):
    gid = int(request.match_info["gid"])
    ga = await web_owned_giveaway(request, gid)
    if ga["status"] not in ("scheduled", "active"):
        raise web.HTTPConflict(text="Редактировать можно только запланированный или активный конкурс")
    data = await request.json()
    body = str(data.get("text") or "").strip()
    button = str(data.get("button") or "").strip()[:40]
    photo = str(data.get("photo") or "").strip() or None
    extra_channels = str(data.get("extra_channels") or "").strip()
    try:
        winners = max(1, min(100, int(data.get("winners_cnt", ga["winners_cnt"]))))
        max_participants = int(data.get("max_participants") or 0) or None
        end_at = int(data.get("end_at") or 0) or None
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Проверьте количество победителей, лимит и дату итогов")
    post_at = int(ga.get("post_at") or now_ts())
    raw_post = str(data.get("post_at") or "").strip()
    if ga["status"] == "scheduled" and raw_post:
        try:
            post_dt = datetime.fromisoformat(raw_post)
            if post_dt.tzinfo is None:
                post_dt = post_dt.replace(tzinfo=TZ)
            post_at = int(post_dt.timestamp())
        except ValueError:
            raise web.HTTPBadRequest(text="Некорректная дата публикации")
        if post_at <= now_ts():
            raise web.HTTPBadRequest(text="Дата публикации должна быть в будущем")
    if photo and photo.startswith("upload:"):
        try:
            upload_id = int(photo.split(":", 1)[1])
        except ValueError:
            raise web.HTTPBadRequest(text="Некорректное изображение")
        upload = db.execute("SELECT id,owner_id FROM giveaway_uploads WHERE id=?", (upload_id,)).fetchone()
        if not upload or (int(upload["owner_id"]) != int(request["tg_user"]["id"]) and int(request["tg_user"]["id"]) != OWNER_ID):
            raise web.HTTPForbidden(text="Это изображение загружено другим пользователем")
        # Храним фото под владельцем конкурса: так его сможет прочитать publish()/редактор.
        if int(upload["owner_id"]) != int(ga.get("created_by") or 0):
            db.execute("UPDATE giveaway_uploads SET owner_id=? WHERE id=?", (int(ga.get("created_by") or 0), upload_id))
            db.commit()
    elif photo and photo != ga.get("photo"):
        raise web.HTTPBadRequest(text="Для нового изображения загрузите файл через редактор")
    if ga["status"] == "active" and ga.get("photo") and not photo:
        raise web.HTTPBadRequest(text="У активного конкурса нельзя убрать изображение. Можно заменить его другим файлом.")
    # Дополнительные каналы — каналы партнёров: их владельцу не нужно
    # быть администратором основного канала, а боту не обязательно быть
    # администратором партнёрского канала. Права на публикацию проверяем
    # только для основного канала конкурса.
    new_channels = []
    for channel in re.split(r"[,\s]+", extra_channels):
        channel = channel.strip()
        if channel and channel != str(ga["channel_id"]) and channel not in new_channels:
            new_channels.append(channel)
    bot = request.app["bot"]
    for channel in new_channels:
        try:
            partner_chat = await bot.get_chat(channel)
            if getattr(partner_chat.type, "value", partner_chat.type) != "channel":
                raise web.HTTPBadRequest(text=f"{channel} не является Telegram-каналом")
        except web.HTTPException:
            raise
        except Exception:
            raise web.HTTPBadRequest(text=f"Не удалось найти канал-партнёр {channel}. Проверьте публичный username")

    targets = {}
    raw_targets = str(data.get("sub_targets") or "").strip()
    if raw_targets:
        for entry in re.split(r"[,;\n]+", raw_targets):
            entry = entry.strip()
            if not entry:
                continue
            match = re.fullmatch(r"([^=\s]+)\s*=\s*(\d+)", entry)
            if not match or int(match.group(2)) < 1:
                raise web.HTTPBadRequest(text="Пороги укажите в формате @channel=1000")
            target_channel, target_count = match.group(1), int(match.group(2))
            try:
                chat = await bot.get_chat(target_channel)
                allowed_ids = {str(ga["channel_id"])}
                main_chat = await bot.get_chat(ga["channel_id"])
                allowed_ids.add(str(main_chat.id))
                for extra in new_channels:
                    allowed_ids.add(str((await bot.get_chat(extra)).id))
            except Exception:
                raise web.HTTPBadRequest(text=f"Не удалось получить канал порога {target_channel}")
            if str(chat.id) not in allowed_ids:
                raise web.HTTPBadRequest(text=f"Канал {target_channel} должен быть основным или дополнительным")
            targets[str(chat.id)] = {"target_count": target_count, "reached": False,
                                     "channel_ref": target_channel,
                                     "display": ("@" + chat.username) if chat.username else (chat.title or target_channel)}
    elif ga.get("sub_targets_json") and not raw_targets:
        targets = {}
    if not body or not button:
        raise web.HTTPBadRequest(text="Текст конкурса и название кнопки обязательны")
    current_count = count_participants(gid)
    if max_participants is not None and max_participants < winners:
        raise web.HTTPBadRequest(text="Лимит участников не может быть меньше числа победителей")
    if max_participants is not None and max_participants < current_count:
        raise web.HTTPBadRequest(text="Нельзя установить лимит меньше текущего числа участников")
    if ga["kind"] == "normal" and end_at and end_at <= now_ts():
        raise web.HTTPBadRequest(text="Дата итогов должна быть в будущем")
    if ga["kind"] == "normal" and not end_at and max_participants is None and not targets:
        raise web.HTTPBadRequest(text="Нужно хотя бы одно условие завершения: время, лимит участников или порог подписчиков")
    if end_at and end_at <= post_at:
        raise web.HTTPBadRequest(text="Итоги должны быть позже публикации")
    # Основной канал остаётся неизменным; редактируются дополнительные площадки и пороги.
    db.execute(
        "UPDATE giveaways SET text=?,button=?,winners_cnt=?,max_participants=?,end_at=?,post_at=?,photo=?,extra_channels=?,sub_targets_json=? WHERE id=?",
        (body, button, winners, max_participants, end_at, post_at, photo, " ".join(new_channels),
         json.dumps(targets, ensure_ascii=False) if targets else "", gid)
    )
    db.commit()
    updated = get_ga(gid)
    if ga["status"] == "active":
        message_map = {}
        try:
            message_map = json.loads(ga.get("post_messages") or "{}")
        except Exception:
            message_map = {}
        if not message_map and ga.get("message_id"):
            message_map[str(ga["channel_id"])] = ga["message_id"]
        desired = [str(ga["channel_id"])] + new_channels
        errors = []
        old_channels = set(message_map)
        new_set = set(desired)
        # Удаляем публикации с дополнительных каналов, которые убрали из списка.
        for channel in old_channels - new_set:
            try:
                await bot.delete_message(channel, message_map[channel])
                message_map.pop(channel, None)
            except Exception as exc:
                errors.append(f"{channel}: {str(exc)[:120]}")
        # Обновляем существующие посты; при замене фото используем editMessageMedia.
        photo_source = get_giveaway_photo_input(updated)
        for channel in desired:
            message_id = message_map.get(channel)
            try:
                if message_id:
                    if photo_source and ga.get("photo"):
                        media = BufferedInputFile(photo_source[0], filename=photo_source[1]) if isinstance(photo_source, tuple) else photo_source
                        await bot.edit_message_media(
                            chat_id=channel, message_id=message_id,
                            media=InputMediaPhoto(media=media, caption=post_caption(updated), parse_mode=ParseMode.HTML),
                            reply_markup=post_keyboard(updated)
                        )
                    elif photo_source and not ga.get("photo"):
                        media = BufferedInputFile(photo_source[0], filename=photo_source[1]) if isinstance(photo_source, tuple) else photo_source
                        replacement = await bot.send_photo(channel, media, caption=post_caption(updated), reply_markup=post_keyboard(updated))
                        await bot.delete_message(channel, message_id)
                        message_map[channel] = replacement.message_id
                    else:
                        await bot.edit_message_text(
                            chat_id=channel, message_id=message_id,
                            text=post_caption(updated), reply_markup=post_keyboard(updated)
                        )
                else:
                    # Новый дополнительный канал получает отдельный пост.
                    if photo_source:
                        media = BufferedInputFile(photo_source[0], filename=photo_source[1]) if isinstance(photo_source, tuple) else photo_source
                        message = await bot.send_photo(channel, media, caption=post_caption(updated), reply_markup=post_keyboard(updated))
                    else:
                        message = await bot.send_message(channel, post_caption(updated), reply_markup=post_keyboard(updated))
                    message_map[channel] = message.message_id
            except Exception as exc:
                errors.append(f"{channel}: {str(exc)[:120]}")
        db.execute("UPDATE giveaways SET post_messages=?,message_id=? WHERE id=?",
                   (json.dumps(message_map), message_map.get(str(ga["channel_id"]), ga.get("message_id")), gid))
        db.commit()
        if errors:
            log.warning("Не все публикации конкурса #%s обновлены: %s", gid, errors)
            log_giveaway_event(gid, "edited", "publication update warning: " + "; ".join(errors))
            return web.json_response({"ok": True, "message": "Настройки сохранены, но не все публикации обновились: " + "; ".join(errors), "warning": True})
    log_giveaway_event(gid, "edited", "updated from Mini App")
    return web.json_response({"ok": True, "message": "Изменения сохранены"})


async def web_action(request):
    gid = int(request.match_info["gid"])
    ga = await web_owned_giveaway(request, gid)
    action = request.match_info["action"]
    bot = request.app["bot"]
    if action == "finish":
        if ga["status"] != "active":
            raise web.HTTPConflict(text="Можно завершить только активный конкурс")
        # Ручное завершение доступно и для конкурсов с порогами подписчиков.
        published = await finish_timed(bot, gid)
        if not published:
            raise web.HTTPBadGateway(text="Победители выбраны, но Telegram не принял публикацию итогов. Конкурс сохранён со статусом «Ожидает публикации» — нажмите «Опубликовать итоги» после проверки прав бота.")
        return web.json_response({"ok": True, "message": "Итоги опубликованы в канале"})
    if action == "publish":
        if ga["status"] != "results_pending":
            raise web.HTTPConflict(text="Повторная публикация доступна только для итогов, которые не удалось отправить")
        published = await publish_results_post(bot, gid)
        if not published:
            raise web.HTTPBadGateway(text="Не удалось опубликовать итоги. Проверьте, что бот — администратор канала и имеет право публиковать сообщения.")
        pending = db.execute("SELECT COUNT(*) AS c FROM winner_claims WHERE giveaway_id=? AND status='pending'", (gid,)).fetchone()["c"]
        db.execute("UPDATE giveaways SET status=? WHERE id=?", ("claim_pending" if pending else "finished", gid))
        db.commit()
        log_giveaway_event(gid, "results_published_retry", "manual retry from web dashboard")
        return web.json_response({"ok": True, "message": "Итоги успешно опубликованы"})
    if action == "reroll":
        try:
            reroll_data = await request.json() if request.can_read_body else {}
            requested_winners = int(reroll_data.get("winners_cnt")) if reroll_data.get("winners_cnt") not in (None, "") else None
        except (TypeError, ValueError, json.JSONDecodeError):
            raise web.HTTPBadRequest(text="Укажите корректное количество новых победителей.")
        ok, message, chosen = await reroll_winners(bot, gid, requested_winners)
        if not ok:
            raise web.HTTPConflict(text=message)
        return web.json_response({"ok": True, "message": message, "winners": chosen})
    if action == "cancel":
        if ga["status"] not in ("scheduled", "active"):
            raise web.HTTPConflict(text="Этот конкурс нельзя отменить")
        db.execute("UPDATE giveaways SET status='cancelled' WHERE id=?", (gid,))
        db.commit()
        channel = ga["channel_id"] or DEFAULT_CHANNEL_ID
        if ga.get("message_id"):
            try:
                await bot.delete_message(channel, ga["message_id"])
            except Exception:
                pass
        log_giveaway_event(gid, "cancelled", "web dashboard")
        return web.json_response({"ok": True, "message": "Конкурс отменён"})
    raise web.HTTPNotFound(text="Неизвестное действие")

def is_telegram_channel_admin(member):
    status = getattr(member, "status", "")
    status = getattr(status, "value", status)
    return str(status).lower() in ("administrator", "creator")


def save_user_channel(user_id: int, chat):
    channel_id = str(chat.id)
    stamp = now_ts()
    db.execute(
        """INSERT INTO user_saved_channels(user_id,channel_id,title,username,added_at,last_verified)
           VALUES(?,?,?,?,?,?)
           ON CONFLICT(user_id,channel_id) DO UPDATE SET
             title=excluded.title,username=excluded.username,last_verified=excluded.last_verified""",
        (int(user_id), channel_id, str(getattr(chat, "title", None) or channel_id),
         getattr(chat, "username", None), stamp, stamp)
    )
    db.commit()


async def web_user_channels(request):
    uid = int(request["tg_user"]["id"])
    bot = request.app["bot"]
    saved = db.execute(
        "SELECT channel_id FROM user_saved_channels WHERE user_id=? ORDER BY title COLLATE NOCASE",
        (uid,)
    ).fetchall()
    legacy = db.execute(
        "SELECT DISTINCT channel_id FROM giveaways WHERE created_by=? ORDER BY channel_id",
        (uid,)
    ).fetchall()
    candidates = list(dict.fromkeys([str(x["channel_id"]) for x in saved + legacy]))
    channels = []
    me = await bot.get_me()
    for raw in candidates:
        try:
            chat = await bot.get_chat(raw)
            bot_member = await bot.get_chat_member(chat.id, me.id)
            user_member = await bot.get_chat_member(chat.id, uid)
            if not is_telegram_channel_admin(bot_member):
                continue
            if not is_telegram_channel_admin(user_member):
                log.info("Saved channel %s skipped for user %s: Telegram reports status=%s",
                         chat.id, uid, getattr(user_member.status, "value", user_member.status))
                continue
            if not any(x["channel_id"] == str(chat.id) for x in channels):
                save_user_channel(uid, chat)
                channels.append({
                    "channel_id": str(chat.id),
                    "title": chat.title or chat.username or str(chat.id),
                    "username": chat.username or ""
                })
        except Exception as exc:
            log.info("Saved channel %s unavailable for user %s: %s", raw, uid, type(exc).__name__)
    channels.sort(key=lambda x: str(x["title"]).casefold())
    return web.json_response({"ok": True, "channels": channels})


async def web_check_channel(request):
    uid = int(request["tg_user"]["id"])
    data = await request.json()
    channel = str(data.get("channel_id") or "").strip()
    if not channel:
        raise web.HTTPBadRequest(text="Сначала укажите канал")
    bot = request.app["bot"]
    try:
        chat = await bot.get_chat(channel)
        owner_member = await bot.get_chat_member(chat.id, uid)
        if not is_telegram_channel_admin(owner_member):
            status = getattr(owner_member.status, "value", owner_member.status)
            log.warning("Channel preflight denied: user=%s channel=%s returned_status=%s",
                        uid, chat.id, status)
            raise web.HTTPForbidden(text=f"Telegram сообщает, что ваш аккаунт не администратор этого канала (статус: {status})")
        bot_member = await bot.get_chat_member(chat.id, (await bot.get_me()).id)
        if not is_telegram_channel_admin(bot_member):
            raise web.HTTPBadRequest(text="Бот не назначен администратором канала")
        if not getattr(bot_member, "can_post_messages", False):
            raise web.HTTPBadRequest(text="У бота нет права публиковать сообщения")
        save_user_channel(uid, chat)
        return web.json_response({"ok": True, "message": "Права проверены, канал сохранён в вашем списке", "channel": chat.title or channel})
    except web.HTTPException:
        raise
    except Exception as exc:
        log.warning("Mini App channel preflight failed for user %s, channel %s: %s", uid, channel, exc)
        raise web.HTTPBadRequest(text="Не удалось проверить канал. Проверьте @username и права бота.")



async def web_preview_giveaway(request):
    """Return the exact caption generated by the same formatter used for channel publication."""
    data = await request.json()
    kind = str(data.get("kind") or "normal")
    if kind not in ("normal", "quick"):
        raise web.HTTPBadRequest(text="Неизвестный тип конкурса")
    body = str(data.get("text") or "").strip()
    if not body:
        raise web.HTTPBadRequest(text="Укажите текст конкурса")
    try:
        winners = max(1, min(100, int(data.get("winners_cnt", 1))))
        max_participants = int(data.get("max_participants") or 0) or None
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Проверьте количество победителей и лимит")
    end_at = None
    raw_end = str(data.get("end_at") or "").strip()
    if kind == "normal" and raw_end:
        try:
            end_dt = datetime.fromisoformat(raw_end)
            if end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=TZ)
            end_at = int(end_dt.timestamp())
        except ValueError:
            raise web.HTTPBadRequest(text="Некорректная дата завершения")
    fake = {
        "kind": kind,
        "text": body,
        "winners_cnt": winners,
        "max_participants": max_participants,
        "end_at": end_at,
        "sub_targets_json": "",
    }
    return web.json_response({
        "ok": True,
        "caption": post_caption(fake),
        "button": str(data.get("button") or "Участвовать").strip()[:40] or "Участвовать",
        "has_photo": bool(str(data.get("photo") or "").strip()),
    })


async def web_create_giveaway(request):
    uid = int(request["tg_user"]["id"])
    data = await request.json()
    channel = str(data.get("channel_id") or "").strip()
    body = str(data.get("text") or "").strip()
    button = str(data.get("button") or "Участвовать").strip()[:40]
    kind = str(data.get("kind") or "normal")
    if not channel or not body:
        raise web.HTTPBadRequest(text="Укажите канал и текст конкурса")
    if kind not in ("normal", "quick"):
        raise web.HTTPBadRequest(text="Неизвестный тип конкурса")
    try:
        winners = max(1, min(100, int(data.get("winners_cnt", 1))))
        max_participants = int(data.get("max_participants") or 0) or None
        if max_participants is not None and (max_participants < 1 or max_participants < winners):
            raise ValueError()
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Проверьте количество победителей и лимит")
    bot = request.app["bot"]
    # Создатель и бот должны иметь права только в основном канале — туда
    # публикуется исходный конкурс. Каналы партнёров доступны по username:
    # не требуем, чтобы создатель или бот были их администраторами.
    extra_channels = []
    for item in re.split(r"[,\s]+", str(data.get("extra_channels") or "").strip()):
        item = item.strip()
        if item and item != channel and item not in extra_channels:
            extra_channels.append(item)
    try:
        channel_chat = await bot.get_chat(channel)
        member = await bot.get_chat_member(channel_chat.id, uid)
        if not is_telegram_channel_admin(member):
            status = getattr(member.status, "value", member.status)
            log.warning("Giveaway creation denied: user=%s channel=%s returned_status=%s",
                        uid, channel_chat.id, status)
            raise web.HTTPForbidden(text=f"Ваш аккаунт не администратор основного канала {channel_chat.title or channel} (статус Telegram: {status})")
        bot_member = await bot.get_chat_member(channel_chat.id, (await bot.get_me()).id)
        if not is_telegram_channel_admin(bot_member) or not getattr(bot_member, "can_post_messages", False):
            raise web.HTTPBadRequest(text=f"Добавьте бота администратором основного канала {channel_chat.title or channel} с правом публикации")
        save_user_channel(uid, channel_chat)
    except web.HTTPException:
        raise
    except Exception:
        raise web.HTTPBadRequest(text=f"Не удалось проверить основной канал {channel}. Проверьте username и права бота")
    for partner_channel in extra_channels:
        try:
            partner_chat = await bot.get_chat(partner_channel)
            if getattr(partner_chat.type, "value", partner_chat.type) != "channel":
                raise web.HTTPBadRequest(text=f"{partner_channel} не является Telegram-каналом")
        except web.HTTPException:
            raise
        except Exception:
            raise web.HTTPBadRequest(text=f"Не удалось найти канал-партнёр {partner_channel}. Укажите публичный @username")

    end_at = None
    if kind == "normal":
        raw_end = str(data.get("end_at") or "").strip()
        if raw_end:
            try:
                dt = datetime.fromisoformat(raw_end)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=TZ)
                end_at = int(dt.timestamp())
            except ValueError:
                raise web.HTTPBadRequest(text="Некорректная дата завершения")
        if end_at and end_at <= now_ts():
            raise web.HTTPBadRequest(text="Дата итогов должна быть в будущем")

    raw_post = str(data.get("post_at") or "").strip()
    if raw_post:
        try:
            post_dt = datetime.fromisoformat(raw_post)
            if post_dt.tzinfo is None:
                post_dt = post_dt.replace(tzinfo=TZ)
            post_at = int(post_dt.timestamp())
        except ValueError:
            raise web.HTTPBadRequest(text="Некорректная дата публикации")
    else:
        post_at = now_ts()
    if post_at <= now_ts() - 5:
        raise web.HTTPBadRequest(text="Дата публикации уже прошла")
    if end_at and end_at <= post_at:
        raise web.HTTPBadRequest(text="Итоги должны быть позже публикации конкурса")

    # Формат порогов: @channel=1000, @sponsor=500. Указываются абсолютные значения.
    targets = {}
    raw_targets = str(data.get("sub_targets") or "").strip()
    if raw_targets:
        for entry in re.split(r"[,;\n]+", raw_targets):
            entry = entry.strip()
            if not entry:
                continue
            match = re.fullmatch(r"([^=\s]+)\s*=\s*(\d+)", entry)
            if not match or int(match.group(2)) < 1:
                raise web.HTTPBadRequest(text="Пороги укажите в формате @channel=1000, @sponsor=500")
            target_channel, target_count = match.group(1), int(match.group(2))
            try:
                chat = await bot.get_chat(target_channel)
                allowed_ids = {str((await bot.get_chat(channel)).id)}
                for extra in extra_channels:
                    allowed_ids.add(str((await bot.get_chat(extra)).id))
            except Exception:
                raise web.HTTPBadRequest(text=f"Не удалось получить канал порога {target_channel}")
            if str(chat.id) not in allowed_ids:
                raise web.HTTPBadRequest(text=f"Канал {target_channel} должен быть основным или дополнительным")
            targets[str(chat.id)] = {"target_count": target_count, "reached": False,
                                     "channel_ref": target_channel,
                                     "display": ("@" + chat.username) if chat.username else (chat.title or target_channel)}
    if kind == "normal" and not end_at and max_participants is None and not targets:
        raise web.HTTPBadRequest(text="Укажите хотя бы одно условие завершения: время, лимит участников или порог подписчиков")
    if kind == "quick" and (end_at or targets):
        raise web.HTTPBadRequest(text="Быстрый конкурс не поддерживает таймер и пороги подписчиков")

    cur = db.execute(
        "INSERT INTO giveaways(channel_id,kind,text,photo,button,winners_cnt,max_participants,post_at,end_at,status,created_by,claim_minutes,extra_channels,sub_targets_json) VALUES(?,?,?,?,?,?,?,?,?,'scheduled',?,0,?,?)",
        (channel, kind, body, str(data.get("photo") or "").strip() or None, button, winners,
         max_participants, post_at, end_at, uid, " ".join(extra_channels),
         json.dumps(targets, ensure_ascii=False) if targets else "")
    )
    db.commit()
    gid = cur.lastrowid
    if post_at <= now_ts() + 5:
        try:
            await publish(bot, gid)
        except Exception as exc:
            log.exception("Mini App publication failed for giveaway #%s", gid)
            db.execute("UPDATE giveaways SET status='cancelled' WHERE id=? AND status='publishing'", (gid,))
            db.commit()
            raise web.HTTPBadRequest(text="Не удалось опубликовать конкурс: " + str(exc)[:300])
        message = "Конкурс опубликован"
    else:
        message = "Конкурс запланирован на " + fmt_ts(post_at)
    log_giveaway_event(gid, "created_from_miniapp", message)
    return web.json_response({"ok": True, "id": gid, "message": message})


async def web_events(request):
    gid = int(request.match_info["gid"])
    await web_owned_giveaway(request, gid)
    rows = db.execute("SELECT event_type,details,created_at FROM giveaway_events WHERE giveaway_id=? ORDER BY id DESC LIMIT 100", (gid,)).fetchall()
    return web.json_response({"ok": True, "items": rows})

async def web_dashboard(request):
    # The dashboard HTML contains asset version URLs; never let a proxy/WebView keep an old shell.
    return web.FileResponse(
        Path(__file__).parent / "web" / "index.html",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )

async def web_favicon(request):
    return web.Response(status=204)

async def start_webapp(bot):
    app = web.Application(client_max_size=9 * 1024 * 1024, middlewares=[miniapp_auth])
    app['bot'] = bot
    app.router.add_get("/", web_dashboard)
    app.router.add_get("/health", web_health)
    app.router.add_get("/favicon.ico", web_favicon)
    app.router.add_get("/api/me", web_me)
    app.router.add_get("/api/channels", web_user_channels)
    app.router.add_get("/api/security/status", web_security_status)
    app.router.add_post("/api/security/passkey/register/options", web_passkey_register_options)
    app.router.add_post("/api/security/passkey/register/verify", web_passkey_register_verify)
    app.router.add_post("/api/security/passkey/auth/options", web_passkey_auth_options)
    app.router.add_post("/api/security/passkey/auth/verify", web_passkey_auth_verify)
    app.router.add_route("*", "/api/anti-twin/channel-blacklist", web_channel_blacklist)
    app.router.add_post("/api/join", web_join)
    app.router.add_get("/media/giveaway/{token}", web_giveaway_image)
    app.router.add_get("/api/giveaways", web_giveaways)
    app.router.add_get("/api/giveaways/{gid}/participants", web_giveaway_participants)
    app.router.add_get("/api/giveaways/{gid}/device-review", web_device_review)
    app.router.add_post("/api/giveaways/{gid}/participants/{user_id}/exclude", web_participant_exclude)
    app.router.add_post("/api/upload-photo", web_upload_photo)
    app.router.add_put("/api/giveaways/{gid}", web_edit_giveaway)
    app.router.add_post("/api/giveaways/{gid}/{action}", web_action)
    app.router.add_post("/api/check-channel", web_check_channel)
    app.router.add_post("/api/giveaways/preview", web_preview_giveaway)
    app.router.add_post("/api/giveaways", web_create_giveaway)
    app.router.add_static("/assets/", str(Path(__file__).parent / "web" / "assets"), show_index=False)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, WEBAPP_HOST, WEBAPP_PORT)
    await site.start()
    log.info("Mini App web server listening on %s:%s", WEBAPP_HOST, WEBAPP_PORT)
    return runner

# ───────────────────────── база данных ─────────────────────────
def resolve_persistent_db_path(configured_path):
    """Place SQLite on Bothost's persistent data volume and migrate legacy files safely."""
    configured = (configured_path or "giveaways.db").strip()
    if configured == ":memory:":
        return configured

    data_dir = Path(os.getenv("DATA_DIR", "/app/data")).expanduser()
    data_dir.mkdir(parents=True, exist_ok=True)
    configured_path = Path(configured).expanduser()

    # Explicit paths already inside the persistent volume are respected.
    try:
        configured_path.resolve().relative_to(data_dir.resolve())
        persistent_path = configured_path
        legacy_candidates = []
    except ValueError:
        # Keep custom absolute paths outside /app as explicitly configured;
        # the historical /app/<file> and relative defaults are migrated.
        if configured_path.is_absolute() and configured_path.parent != Path("/app"):
            return str(configured_path)
        persistent_path = data_dir / configured_path.name
        legacy_candidates = [
            configured_path if configured_path.is_absolute() else Path.cwd() / configured_path,
            Path("/app") / configured_path.name,
        ]

    persistent_path.parent.mkdir(parents=True, exist_ok=True)
    if not persistent_path.exists():
        for legacy_path in legacy_candidates:
            try:
                if legacy_path.resolve() == persistent_path.resolve() or not legacy_path.is_file():
                    continue
                source = sqlite3.connect(str(legacy_path))
                destination = sqlite3.connect(str(persistent_path))
                try:
                    source.backup(destination)
                    destination.commit()
                finally:
                    destination.close()
                    source.close()
                log.warning("Migrated SQLite database from %s to persistent path %s",
                            legacy_path, persistent_path)
                break
            except Exception:
                log.exception("Could not migrate legacy SQLite database from %s", legacy_path)
                if persistent_path.exists():
                    persistent_path.unlink()
                raise

    log.info("SQLite database path: %s", persistent_path.resolve())
    return str(persistent_path.resolve())


DB_PATH = resolve_persistent_db_path(DB_PATH_CONFIG)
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
CREATE TABLE IF NOT EXISTS reroll_exclusions (
    giveaway_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    PRIMARY KEY (giveaway_id, user_id)
);
""")
db.execute("DROP TABLE IF EXISTS giveaway_referrals")
db.commit()

# Безопасные миграции старых БД.
# Проверяем PRAGMA table_info вместо "ALTER ...; except: pass":
# так мы гарантированно добавляем отсутствующие столбцы, включая sub_targets_json.
def ensure_column(table: str, column: str, definition: str) -> None:
    allowed = {
        "giveaways": {
            "max_participants", "channel_id", "extra_channels",
            "sub_targets_json", "post_messages", "created_by", "claim_minutes",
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
ensure_column("giveaways", "claim_minutes", "INTEGER NOT NULL DEFAULT 0")
ensure_column("participants", "ip_address", "TEXT")

ensure_column("participants", "device_id", "TEXT")

db.executescript("""
CREATE TABLE IF NOT EXISTS giveaway_events (
 id INTEGER PRIMARY KEY AUTOINCREMENT, giveaway_id INTEGER NOT NULL,
 event_type TEXT NOT NULL, details TEXT DEFAULT '', created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS winner_claims (
 giveaway_id INTEGER NOT NULL, user_id INTEGER NOT NULL, due_at INTEGER NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending', created_at INTEGER NOT NULL,
 PRIMARY KEY(giveaway_id,user_id)
);
CREATE TABLE IF NOT EXISTS participant_withdrawals (
 giveaway_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
 device_id TEXT DEFAULT '', ip_address TEXT DEFAULT '', withdrawn_at INTEGER NOT NULL,
 PRIMARY KEY(giveaway_id,user_id)
);
CREATE TABLE IF NOT EXISTS giveaway_ip_device_claims (
 giveaway_id INTEGER NOT NULL,
 ip_hash TEXT NOT NULL,
 metadata_hash TEXT NOT NULL,
 user_id INTEGER NOT NULL,
 claimed_at INTEGER NOT NULL,
 PRIMARY KEY(giveaway_id, ip_hash, metadata_hash)
);
CREATE INDEX IF NOT EXISTS idx_giveaway_ip_device_user
 ON giveaway_ip_device_claims(giveaway_id, user_id);
CREATE TABLE IF NOT EXISTS giveaway_device_claims (
 giveaway_id INTEGER NOT NULL,
 identifier_hash TEXT NOT NULL,
 identifier_type TEXT NOT NULL,
 user_id INTEGER NOT NULL,
 claimed_at INTEGER NOT NULL,
 PRIMARY KEY(giveaway_id, identifier_hash)
);
CREATE INDEX IF NOT EXISTS idx_giveaway_device_claims_user
 ON giveaway_device_claims(giveaway_id, user_id);
CREATE TABLE IF NOT EXISTS device_identifier_registry (
 identifier_hash TEXT PRIMARY KEY,
 identifier_type TEXT NOT NULL,
 first_seen INTEGER NOT NULL,
 last_seen INTEGER NOT NULL,
 metadata_json TEXT DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS device_identifier_accounts (
 identifier_hash TEXT NOT NULL,
 user_id INTEGER NOT NULL,
 first_seen INTEGER NOT NULL,
 last_seen INTEGER NOT NULL,
 last_giveaway_id INTEGER,
 PRIMARY KEY(identifier_hash, user_id)
);
CREATE TABLE IF NOT EXISTS anti_twin_account_links (
 source_user_id INTEGER NOT NULL,target_user_id INTEGER NOT NULL,giveaway_id INTEGER NOT NULL,
 identifier_type TEXT NOT NULL,first_seen INTEGER NOT NULL,last_seen INTEGER NOT NULL,
 occurrences INTEGER NOT NULL DEFAULT 1,
 PRIMARY KEY(source_user_id,target_user_id,giveaway_id,identifier_type)
);
CREATE INDEX IF NOT EXISTS idx_anti_twin_links_source ON anti_twin_account_links(source_user_id);
CREATE INDEX IF NOT EXISTS idx_anti_twin_links_target ON anti_twin_account_links(target_user_id);
CREATE TABLE IF NOT EXISTS installation_key_registry (
 installation_hash TEXT NOT NULL,key_fingerprint TEXT NOT NULL,first_seen INTEGER NOT NULL,
 last_seen INTEGER NOT NULL,last_user_id INTEGER,
 PRIMARY KEY(installation_hash,key_fingerprint)
);
CREATE TABLE IF NOT EXISTS installation_key_nonces (nonce_hash TEXT PRIMARY KEY,expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS channel_installation_key_accounts (
 channel_id TEXT NOT NULL,key_fingerprint TEXT NOT NULL,user_id INTEGER NOT NULL,
 first_seen INTEGER NOT NULL,last_seen INTEGER NOT NULL,
 PRIMARY KEY(channel_id,key_fingerprint,user_id)
);
CREATE INDEX IF NOT EXISTS idx_channel_installation_key_accounts_user
 ON channel_installation_key_accounts(channel_id,user_id);
CREATE INDEX IF NOT EXISTS idx_channel_installation_key_accounts_fingerprint
 ON channel_installation_key_accounts(channel_id,key_fingerprint);

CREATE INDEX IF NOT EXISTS idx_device_identifier_accounts_user
 ON device_identifier_accounts(user_id);
CREATE TABLE IF NOT EXISTS anti_twin_rate_limits (
 giveaway_id INTEGER NOT NULL,
 identifier_hash TEXT NOT NULL,
 window_start INTEGER NOT NULL,
 attempts INTEGER NOT NULL DEFAULT 0,
 last_attempt INTEGER NOT NULL,
 PRIMARY KEY(giveaway_id, identifier_hash)
);
CREATE TABLE IF NOT EXISTS anti_twin_global_blacklist (
 user_id INTEGER PRIMARY KEY, reason TEXT NOT NULL, created_by INTEGER NOT NULL,
 created_at INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS anti_twin_global_identifier_blacklist (
 identifier_hash TEXT PRIMARY KEY, identifier_type TEXT NOT NULL, reason TEXT NOT NULL,
 created_by INTEGER NOT NULL, created_at INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS anti_twin_global_username_blacklist (
 username TEXT PRIMARY KEY, reason TEXT NOT NULL, created_by INTEGER NOT NULL,
 created_at INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS anti_twin_channel_user_blacklist (
 channel_id TEXT NOT NULL,user_id INTEGER NOT NULL,reason TEXT NOT NULL,created_by INTEGER NOT NULL,
 created_at INTEGER NOT NULL,active INTEGER NOT NULL DEFAULT 1,PRIMARY KEY(channel_id,user_id)
);
CREATE TABLE IF NOT EXISTS anti_twin_channel_username_blacklist (
 channel_id TEXT NOT NULL,username TEXT NOT NULL,reason TEXT NOT NULL,created_by INTEGER NOT NULL,
 created_at INTEGER NOT NULL,active INTEGER NOT NULL DEFAULT 1,PRIMARY KEY(channel_id,username)
);
CREATE TABLE IF NOT EXISTS anti_twin_channel_identifier_blacklist (
 channel_id TEXT NOT NULL,identifier_hash TEXT NOT NULL,identifier_type TEXT NOT NULL,reason TEXT NOT NULL,
 created_by INTEGER NOT NULL,created_at INTEGER NOT NULL,active INTEGER NOT NULL DEFAULT 1,
 PRIMARY KEY(channel_id,identifier_hash)
);
CREATE TABLE IF NOT EXISTS anti_twin_channel_aliases (
 channel_id TEXT NOT NULL,channel_alias TEXT NOT NULL,PRIMARY KEY(channel_id,channel_alias)
);
CREATE TABLE IF NOT EXISTS user_saved_channels (
 user_id INTEGER NOT NULL,
 channel_id TEXT NOT NULL,
 title TEXT NOT NULL,
 username TEXT,
 added_at INTEGER NOT NULL,
 last_verified INTEGER NOT NULL,
 PRIMARY KEY(user_id,channel_id)
);
CREATE INDEX IF NOT EXISTS idx_user_saved_channels_user ON user_saved_channels(user_id,last_verified DESC);
CREATE INDEX IF NOT EXISTS idx_channel_user_blacklist ON anti_twin_channel_user_blacklist(channel_id,active);
CREATE INDEX IF NOT EXISTS idx_channel_username_blacklist ON anti_twin_channel_username_blacklist(channel_id,active);
CREATE INDEX IF NOT EXISTS idx_channel_identifier_blacklist ON anti_twin_channel_identifier_blacklist(channel_id,active);

CREATE INDEX IF NOT EXISTS idx_global_blacklist_active ON anti_twin_global_blacklist(active,user_id);
CREATE TABLE IF NOT EXISTS anti_twin_passkeys (
 credential_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, public_key TEXT NOT NULL,
 sign_count INTEGER NOT NULL DEFAULT 0, transports_json TEXT DEFAULT '[]',
 created_at INTEGER NOT NULL, last_used INTEGER
);
CREATE INDEX IF NOT EXISTS idx_anti_twin_passkeys_user ON anti_twin_passkeys(user_id);
CREATE TABLE IF NOT EXISTS anti_twin_passkey_challenges (
 user_id INTEGER NOT NULL, purpose TEXT NOT NULL, challenge TEXT NOT NULL,
 expires_at INTEGER NOT NULL, PRIMARY KEY(user_id,purpose)
);
CREATE TABLE IF NOT EXISTS anti_twin_stepup_tokens (
 token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, method TEXT NOT NULL,
 expires_at INTEGER NOT NULL, used_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_anti_twin_stepup_user ON anti_twin_stepup_tokens(user_id,expires_at);
CREATE TABLE IF NOT EXISTS giveaway_uploads (
 id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL,
 image_data BLOB NOT NULL, filename TEXT NOT NULL, mime_type TEXT NOT NULL,
 created_at INTEGER NOT NULL
);
""")
db.commit()

def log_giveaway_event(gid: int, event_type: str, details: str = ""):
    db.execute("INSERT INTO giveaway_events(giveaway_id,event_type,details,created_at) VALUES(?,?,?,?)", (gid,event_type,details[:1000],now_ts()))
    db.commit()



def now_ts() -> int:
    return int(datetime.now(TZ).timestamp())


def fmt_ts(ts: int) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m.%Y %H:%M")


def _anti_twin_identifier_hash(value: str) -> str:
    """HMAC-хеш идентификатора: исходные UUID не хранятся в глобальном реестре."""
    return hmac.new(ANTI_TWIN_SECRET.encode("utf-8"), value.encode("utf-8"), hashlib.sha256).hexdigest()

def verify_installation_proof(gid: int, user_id: int, device_id: str | None,
                              installation_id: str | None, proof: dict | None) -> tuple[bool, str]:
    if not proof:
        return False, "missing_proof"
    try:
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        jwk=proof.get("public_key") or {}
        if jwk.get("kty")!="EC" or jwk.get("crv")!="P-256": return False,"invalid_public_key"
        def b64d(v):
            v=str(v); return base64.urlsafe_b64decode(v+"="*(-len(v)%4))
        xr,yr=b64d(jwk["x"]),b64d(jwk["y"])
        if len(xr)!=32 or len(yr)!=32: return False,"invalid_public_key"
        pub=ec.EllipticCurvePublicNumbers(int.from_bytes(xr,"big"),int.from_bytes(yr,"big"),ec.SECP256R1()).public_key()
        raw=b64d(proof.get("signature",""))
        if len(raw)!=64: return False,"invalid_signature"
        signed_at=int(proof.get("signed_at") or 0); nonce=str(proof.get("nonce") or "")
        if abs(now_ts()-signed_at)>300 or len(nonce)<20 or len(nonce)>128: return False,"expired_proof"
        msg="|".join([str(gid),str(user_id),device_id or "",installation_id or "",str(signed_at),nonce]).encode()
        der=encode_dss_signature(int.from_bytes(raw[:32],"big"),int.from_bytes(raw[32:],"big"))
        pub.verify(der,msg,ec.ECDSA(hashes.SHA256()))
        fp=hashlib.sha256(xr+yr).hexdigest()
        nh=_anti_twin_identifier_hash("nonce:"+nonce)
        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute("DELETE FROM installation_key_nonces WHERE expires_at<?",(now_ts(),))
            db.execute("INSERT INTO installation_key_nonces(nonce_hash,expires_at) VALUES(?,?)",(nh,now_ts()+600))
            if installation_id:
                ih=_anti_twin_identifier_hash(installation_id); stamp=now_ts()
                db.execute("INSERT OR IGNORE INTO installation_key_registry(installation_hash,key_fingerprint,first_seen,last_seen,last_user_id) VALUES(?,?,?,?,?)",(ih,fp,stamp,stamp,user_id))
                db.execute("UPDATE installation_key_registry SET last_seen=?,last_user_id=? WHERE installation_hash=? AND key_fingerprint=?",(stamp,user_id,ih,fp))
            db.commit()
        except sqlite3.IntegrityError:
            db.rollback(); return False,"replayed_nonce"
        except Exception:
            db.rollback(); raise
        return True,fp
    except ImportError:
        log.exception("cryptography dependency unavailable"); return False,"verifier_unavailable"
    except Exception:
        return False,"invalid_signature"




def allow_registration_attempt(gid: int, device_id: str | None,
                               installation_id: str | None, ip_address: str | None,
                               limit: int = 8, window_seconds: int = 600) -> bool:
    """Ограничивает частые попытки; IP применяется только как rate-limit fallback."""
    identifiers = []
    if device_id:
        identifiers.append(_anti_twin_identifier_hash("uuid:" + device_id))
    if installation_id:
        identifiers.append(_anti_twin_identifier_hash("installation:" + installation_id))
    if not identifiers and ip_address:
        identifiers.append(_anti_twin_identifier_hash("ip:" + ip_address))
    if not identifiers:
        return True

    stamp = now_ts()
    db.execute("BEGIN IMMEDIATE")
    try:
        for digest in identifiers:
            row = db.execute(
                "SELECT window_start,attempts FROM anti_twin_rate_limits WHERE giveaway_id=? AND identifier_hash=?",
                (gid, digest)
            ).fetchone()
            if row and int(row["window_start"]) > stamp - window_seconds and int(row["attempts"]) >= limit:
                db.rollback()
                return False
            if row and int(row["window_start"]) > stamp - window_seconds:
                db.execute(
                    "UPDATE anti_twin_rate_limits SET attempts=attempts+1,last_attempt=? WHERE giveaway_id=? AND identifier_hash=?",
                    (stamp, gid, digest)
                )
            else:
                db.execute(
                    """INSERT INTO anti_twin_rate_limits(giveaway_id,identifier_hash,window_start,attempts,last_attempt)
                       VALUES(?,?,?,1,?)
                       ON CONFLICT(giveaway_id,identifier_hash) DO UPDATE SET
                         window_start=excluded.window_start,attempts=1,last_attempt=excluded.last_attempt""",
                    (gid, digest, stamp, stamp)
                )
        db.commit()
        return True
    except Exception:
        db.rollback()
        raise


def record_anti_twin_link(source_user_id: int,target_user_id: int,gid: int,identifier_type: str):
    if not source_user_id or not target_user_id or source_user_id==target_user_id:return
    stamp=now_ts()
    db.execute("""INSERT INTO anti_twin_account_links(source_user_id,target_user_id,giveaway_id,identifier_type,first_seen,last_seen,occurrences)
    VALUES(?,?,?,?,?,?,1) ON CONFLICT(source_user_id,target_user_id,giveaway_id,identifier_type)
    DO UPDATE SET last_seen=excluded.last_seen,occurrences=anti_twin_account_links.occurrences+1""",
    (source_user_id,target_user_id,gid,identifier_type,stamp,stamp))


def claim_device_for_join(gid: int, user_id: int, device_id: str | None,
                          installation_id: str | None, ip_address: str | None,
                          metadata: dict | None = None, channel_id: str | None = None,
                          key_fingerprint: str | None = None):
    """Постоянная привязка устройства и ключа к одному аккаунту в пределах канала."""
    identifiers = []
    if device_id:
        identifiers.append(("device_uuid", device_id))
    if installation_id:
        identifiers.append(("installation_id", installation_id))

    # Проверяем всю историю канала, а не только текущий конкурс.
    # Отмена участия и новая регистрация в следующем конкурсе не освобождают устройство.
    scope = str(channel_id or "")
    if not scope:
        giveaway_row = get_ga(gid)
        scope = str(giveaway_row["channel_id"] or "") if giveaway_row else ""
    if scope:
        for kind, value in identifiers:
            digest = _anti_twin_identifier_hash(value)
            previous = db.execute(
                """SELECT c.user_id FROM giveaway_device_claims c
                   JOIN giveaways g ON g.id=c.giveaway_id
                   WHERE g.channel_id=? AND c.identifier_hash=?
                     AND c.identifier_type=? AND c.user_id<>?
                   ORDER BY c.claimed_at ASC LIMIT 1""",
                (scope, digest, kind, user_id)
            ).fetchone()
            if previous:
                return {"user_id": int(previous["user_id"]), "match_type": kind}

        if key_fingerprint:
            previous_key = db.execute(
                """SELECT user_id FROM channel_installation_key_accounts
                   WHERE channel_id=? AND key_fingerprint=? AND user_id<>?
                   ORDER BY first_seen ASC LIMIT 1""",
                (scope, key_fingerprint, user_id)
            ).fetchone()
            if previous_key:
                return {"user_id": int(previous_key["user_id"]), "match_type": "installation_key"}
            stamp = now_ts()
            db.execute(
                """INSERT INTO channel_installation_key_accounts
                   (channel_id,key_fingerprint,user_id,first_seen,last_seen)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(channel_id,key_fingerprint,user_id)
                   DO UPDATE SET last_seen=excluded.last_seen""",
                (scope, key_fingerprint, user_id, stamp, stamp)
            )

    existing_user_hashes = {
        row["identifier_hash"] for row in db.execute(
            "SELECT identifier_hash FROM giveaway_device_claims "
            "WHERE giveaway_id=? AND user_id=? AND identifier_type='device_uuid'",
            (gid, user_id)
        ).fetchall()
    }
    current_device_hash = _anti_twin_identifier_hash(device_id) if device_id else None

    # После отмены участия аккаунт остаётся закреплён за исходным UUID.
    if existing_user_hashes and (
        not current_device_hash or current_device_hash not in existing_user_hashes
    ):
        return {"user_id": user_id, "match_type": "device_changed"}

    # Один UUID — один Telegram-аккаунт в пределах конкретного конкурса.
    if device_id:
        conflict = db.execute(
            "SELECT user_id FROM giveaway_device_claims "
            "WHERE giveaway_id=? AND identifier_hash=? AND identifier_type='device_uuid' AND user_id!=?",
            (gid, current_device_hash, user_id)
        ).fetchone()
        if conflict:
            return {"user_id": int(conflict["user_id"]), "match_type": "device_uuid"}

        legacy = db.execute(
            "SELECT user_id FROM participants WHERE giveaway_id=? AND device_id=? AND user_id!=? "
            "UNION ALL SELECT user_id FROM participant_withdrawals WHERE giveaway_id=? AND device_id=? AND user_id!=? LIMIT 1",
            (gid, device_id, user_id, gid, device_id, user_id)
        ).fetchone()
        if legacy:
            return {"user_id": int(legacy["user_id"]), "match_type": "device_uuid"}

    # IP — только резервный способ, когда браузер не смог получить UUID.
    # Наличие UUID всегда отключает IP-сопоставление: общий Wi-Fi/VPN/NAT
    # не должен мешать разным людям участвовать с разных устройств.
    ip_device_hashes = None
    if not device_id and ip_address:
        ip_hash = _anti_twin_identifier_hash("ip:" + ip_address)
        ip_conflict = db.execute(
            "SELECT user_id FROM giveaway_ip_device_claims "
            "WHERE giveaway_id=? AND ip_hash=? AND user_id!=? LIMIT 1",
            (gid, ip_hash, user_id)
        ).fetchone()
        if ip_conflict:
            return {"user_id": int(ip_conflict["user_id"]), "match_type": "ip_match"}
        ip_device_hashes = (ip_hash, _anti_twin_identifier_hash("ip-only-claim"))

    stamp = now_ts()
    if ip_device_hashes:
        db.execute(
            "INSERT OR IGNORE INTO giveaway_ip_device_claims(giveaway_id,ip_hash,metadata_hash,user_id,claimed_at) VALUES(?,?,?,?,?)",
            (gid, ip_device_hashes[0], ip_device_hashes[1], user_id, stamp)
        )
    metadata_json = json.dumps(metadata or {}, ensure_ascii=False, separators=(",", ":"))
    for kind, value in identifiers:
        digest = _anti_twin_identifier_hash(value)
        db.execute(
            "INSERT OR IGNORE INTO giveaway_device_claims(giveaway_id,identifier_hash,identifier_type,user_id,claimed_at) VALUES(?,?,?,?,?)",
            (gid, digest, kind, user_id, stamp)
        )
        db.execute(
            """INSERT INTO device_identifier_registry(identifier_hash,identifier_type,first_seen,last_seen,metadata_json)
               VALUES(?,?,?,?,?)
               ON CONFLICT(identifier_hash) DO UPDATE SET last_seen=excluded.last_seen,
                 metadata_json=CASE WHEN excluded.metadata_json='{}' THEN device_identifier_registry.metadata_json ELSE excluded.metadata_json END""",
            (digest, kind, stamp, stamp, metadata_json)
        )
        db.execute(
            """INSERT INTO device_identifier_accounts(identifier_hash,user_id,first_seen,last_seen,last_giveaway_id)
               VALUES(?,?,?,?,?)
               ON CONFLICT(identifier_hash,user_id) DO UPDATE SET last_seen=excluded.last_seen,last_giveaway_id=excluded.last_giveaway_id""",
            (digest, user_id, stamp, stamp, gid)
        )
    return None


def backfill_legacy_device_registry():
    """Переносит UUID из старых участий и отмен в постоянный HMAC-реестр."""
    rows = db.execute(
        """SELECT giveaway_id,user_id,device_id,joined_at AS seen_at FROM participants
           WHERE COALESCE(device_id,'')!=''
           UNION ALL
           SELECT giveaway_id,user_id,device_id,withdrawn_at AS seen_at FROM participant_withdrawals
           WHERE COALESCE(device_id,'')!=''"""
    ).fetchall()
    for row in rows:
        digest = _anti_twin_identifier_hash(str(row["device_id"]))
        seen = int(row["seen_at"] or now_ts())
        db.execute(
            "INSERT OR IGNORE INTO device_identifier_registry(identifier_hash,identifier_type,first_seen,last_seen,metadata_json) VALUES(?,?,?,?, '{}')",
            (digest, "device_uuid", seen, seen)
        )
        db.execute(
            "INSERT OR IGNORE INTO device_identifier_accounts(identifier_hash,user_id,first_seen,last_seen,last_giveaway_id) VALUES(?,?,?,?,?)",
            (digest, int(row["user_id"]), seen, seen, int(row["giveaway_id"]))
        )
        db.execute(
            "INSERT OR IGNORE INTO giveaway_device_claims(giveaway_id,identifier_hash,identifier_type,user_id,claimed_at) VALUES(?,?,?,?,?)",
            (int(row["giveaway_id"]), digest, "device_uuid", int(row["user_id"]), seen)
        )
    db.commit()


backfill_legacy_device_registry()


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
    body = re.sub(r"(?im)^([^\n])*время\s+для\s+отписания[^\n]*(?:\n|$)", "", body).strip()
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

def participant_keyboard(ga):
    rows = []
    channel_link = get_channel_or_post_link(ga) if ga else None
    if channel_link:
        rows.append([InlineKeyboardButton(text="📢 Вернуться в канал", url=channel_link)])
    rows.append([InlineKeyboardButton(text="🚪 Отменить участие", callback_data=f"leave:{ga['id']}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def winner_contact_keyboard(ga):
    owner_id = int(ga.get("created_by") or 0) if ga else 0
    if not owner_id:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✉️ Связаться с организатором", url=f"tg://user?id={owner_id}")
    ]])


def audited_draw(gid: int, pool: list[int], count: int, draw_type: str):
    """Воспроизводимый случайный отбор с контрольными данными в журнале."""
    seed = secrets.token_hex(32)
    ordered_pool = sorted(int(uid) for uid in pool)
    pool_hash = hashlib.sha256(",".join(map(str, ordered_pool)).encode()).hexdigest()
    chosen = random.Random(int(seed, 16)).sample(ordered_pool, k=min(count, len(ordered_pool)))
    details = json.dumps({
        "method": "python_random_seeded_sha256",
        "pool_count": len(ordered_pool),
        "pool": ordered_pool,
        "pool_sha256": pool_hash,
        "seed": seed,
        "winners": chosen
    }, ensure_ascii=False, separators=(",", ":"))
    db.execute("INSERT INTO giveaway_events(giveaway_id,event_type,details,created_at) VALUES(?,?,?,?)", (gid, "fair_draw" if draw_type == "initial" else "fair_reroll", details, now_ts()))
    return chosen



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


def get_giveaway_photo_input(ga):
    photo = ga.get("photo")
    if not photo:
        return None
    if isinstance(photo, str) and photo.startswith("upload:"):
        try:
            upload_id = int(photo.split(":", 1)[1])
        except (TypeError, ValueError):
            raise RuntimeError("Некорректная ссылка на загруженное изображение")
        row = db.execute(
            "SELECT image_data,filename FROM giveaway_uploads WHERE id=? AND owner_id=?",
            (upload_id, int(ga.get("created_by") or 0))
        ).fetchone()
        if not row:
            raise RuntimeError("Загруженное изображение не найдено")
        return (row["image_data"], row["filename"])
    return photo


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
    photo_source = get_giveaway_photo_input(ga)

    # Порог подписчиков абсолютный: итоги публикуются, когда текущее
    # количество подписчиков в каждом указанном канале достигнет target_count.
    sub_targets_val = ga.get("sub_targets_json") or ""

    published_msgs = {} # channel -> message_id
    primary_msg_id = None

    try:
        for ch in all_target_channels:
            try:
                if photo_source:
                    photo = BufferedInputFile(photo_source[0], filename=photo_source[1]) if isinstance(photo_source, tuple) else photo_source
                    m = await asyncio.wait_for(
                        bot.send_photo(ch, photo, caption=post_caption(preview),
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
        log_giveaway_event(gid, "published", "message_id=" + str(primary_msg_id))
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
        log.error("Не указан канал для публикации итогов розыгрыша #%s", gid)
        return False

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
        

        results_text = (
            f"🎉 <b>Итоги розыгрыша!</b>\n\n"
            f"Конкурс завершён. Всего участников: <b>{len(users)}</b>.\n\n"
            f"<b>{title}:</b>\n{winners_list}\n\n"
            f"Поздравляем победителей! 🥳"
        )
    else:
        results_text = (
            f"🏁 <b>Итоги розыгрыша!</b>\n\n"
            f"Конкурс завершён, но участников не было 😔"
        )

    # Кнопка подтверждения находится прямо в публичном посте итогов.
    pending_claims = db.execute(
        "SELECT COUNT(*) AS c FROM winner_claims WHERE giveaway_id=? AND status='pending'",
        (gid,)
    ).fetchone()["c"]
    keyboard_rows = []
    if pending_claims:
        keyboard_rows.append([InlineKeyboardButton(
            text="🎁 Я забираю приз",
            callback_data=f"claim:{gid}:yes"
        )])
    post_link = get_channel_or_post_link(ga)
    if post_link:
        keyboard_rows.append([InlineKeyboardButton(text="📌 Перейти к конкурсу", url=post_link)])
    results_kb = InlineKeyboardMarkup(inline_keyboard=keyboard_rows) if keyboard_rows else None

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


async def complete_claim_flow(bot: Bot, gid: int):
    """Закрывает подтверждения; итоги публикуются в момент завершения конкурса."""
    pending = db.execute(
        "SELECT COUNT(*) AS c FROM winner_claims WHERE giveaway_id=? AND status='pending'",
        (gid,)
    ).fetchone()["c"]
    if pending:
        return False
    ga = get_ga(gid)
    if not ga or ga["status"] not in ("claim_pending", "finished", "results_pending"):
        return False
    db.execute("UPDATE giveaways SET status='finished' WHERE id=?", (gid,))
    db.commit()
    log_giveaway_event(gid, "claims_completed", "all_winners_confirmed_or_replaced")
    return True


async def finish_timed(bot: Bot, gid: int):
    ga = get_ga(gid)
    if not ga or ga["status"] != "active":
        return False
    if CHECK_SUBSCRIPTION:
        channels=list(dict.fromkeys([ga.get("channel_id") or DEFAULT_CHANNEL_ID]+parse_channels(ga.get("extra_channels") or "")))
        checks=db.execute("SELECT user_id,device_id,ip_address FROM participants WHERE giveaway_id=?",(gid,)).fetchall()
        removed=[]; uncertain=[]
        for p in checks:
            states=[await subscription_status_for_draw(bot,ch,int(p["user_id"])) for ch in channels]
            if any(s is False for s in states):
                uid=int(p["user_id"]);removed.append(uid)
                db.execute("INSERT OR REPLACE INTO participant_withdrawals(giveaway_id,user_id,device_id,ip_address,withdrawn_at) VALUES(?,?,?,?,?)",
                    (gid,uid,p.get("device_id") or "",p.get("ip_address") or "",now_ts()))
                db.execute("DELETE FROM participants WHERE giveaway_id=? AND user_id=?",(gid,uid))
            elif any(s is None for s in states):uncertain.append(int(p["user_id"]))
        if removed:
            db.commit();log_giveaway_event(gid,"subscription_recheck_removed",json.dumps({"user_ids":removed,"count":len(removed)},ensure_ascii=False))
        if uncertain:log_giveaway_event(gid,"subscription_recheck_uncertain",json.dumps({"user_ids":uncertain,"count":len(uncertain)},ensure_ascii=False))
    users = db.execute("SELECT user_id FROM participants WHERE giveaway_id=?", (gid,)).fetchall()
    # У всех оставшихся участников одинаковый шанс на победу.
    pool = [row["user_id"] for row in users]
    chosen = audited_draw(gid, pool, ga["winners_cnt"], "initial")

    claim_minutes = int(ga.get("claim_minutes") or 0)
    for uid in chosen:
        db.execute("UPDATE participants SET is_winner=1 WHERE giveaway_id=? AND user_id=?", (gid, uid))
        if claim_minutes > 0:
            db.execute(
                "INSERT OR REPLACE INTO winner_claims(giveaway_id,user_id,due_at,status,created_at) VALUES(?,?,?,'pending',?)",
                (gid, uid, now_ts() + claim_minutes * 60, now_ts())
            )
    db.execute(
        "UPDATE giveaways SET status=? WHERE id=?",
        ("claim_pending" if claim_minutes > 0 and chosen else "finished", gid)
    )
    db.commit()
    log_giveaway_event(gid, "finished", "winner_count=" + str(len(chosen)))

    if claim_minutes > 0 and chosen:
        # Победитель подтверждает получение приза кнопкой в публичном посте итогов.
        published = await publish_results_post(bot, gid)
        if not published:
            db.execute("UPDATE giveaways SET status='results_pending' WHERE id=?", (gid,))
            db.commit()
            log.error("Итоги конкурса #%s не опубликованы; требуется повторная отправка", gid)
        return bool(published)

    # Если подтверждение выключено или победителей нет — публикуем сразу.
    published = await publish_results_post(bot, gid)
    if not published:
        db.execute("UPDATE giveaways SET status='results_pending' WHERE id=?", (gid,))
        db.commit()
        log.error("Итоги конкурса #%s не опубликованы; требуется повторная отправка", gid)
    for uid in chosen:
        try:
            await bot.send_message(uid, "🎉 Поздравляем! Вы победили в розыгрыше. Нажмите кнопку ниже, чтобы связаться с организатором.", reply_markup=winner_contact_keyboard(get_ga(gid)))
        except Exception:
            log.exception("Не удалось уведомить победителя %s розыгрыша #%s", uid, gid)
    return bool(published)


async def reroll_winners(bot: Bot, gid: int, requested_winners: int | None = None) -> tuple[bool, str, list[int]]:
    """Выбирает новых победителей, исключая всех победителей предыдущих попыток."""
    ga = get_ga(gid)
    if not ga:
        return False, "Розыгрыш не найден.", []
    if ga["status"] != "finished":
        return False, "Повторный розыгрыш доступен только после подведения итогов.", []

    db.execute("BEGIN IMMEDIATE")
    try:
        current = db.execute(
            "SELECT user_id FROM participants WHERE giveaway_id=? AND is_winner=1",
            (gid,)
        ).fetchall()
        if not current:
            db.rollback()
            return False, "В этом розыгрыше нет победителей, которых можно заменить.", []

        db.executemany(
            "INSERT OR IGNORE INTO reroll_exclusions (giveaway_id, user_id) VALUES (?, ?)",
            [(gid, row["user_id"]) for row in current]
        )
        candidates = db.execute(
            """SELECT user_id FROM participants
               WHERE giveaway_id=?
                 AND user_id NOT IN (
                     SELECT user_id FROM reroll_exclusions WHERE giveaway_id=?
                 )""",
            (gid, gid)
        ).fetchall()
        if not candidates:
            db.rollback()
            return False, "Больше нет участников для выбора: остальные уже были победителями.", []

        pool = [row["user_id"] for row in candidates]
        winner_count = len(current) if requested_winners is None else int(requested_winners)
        if winner_count < 1 or winner_count > 100:
            db.rollback()
            return False, "Количество новых победителей должно быть от 1 до 100.", []
        if winner_count > len(pool):
            db.rollback()
            return False, f"Доступно только {len(pool)} новых участников, нельзя выбрать {winner_count} победителей.", []
        chosen = audited_draw(gid, pool, winner_count, "reroll")
        db.execute("UPDATE participants SET is_winner=0 WHERE giveaway_id=?", (gid,))
        db.executemany(
            "UPDATE participants SET is_winner=1 WHERE giveaway_id=? AND user_id=?",
            [(gid, uid) for uid in chosen]
        )
        db.executemany(
            "INSERT OR IGNORE INTO reroll_exclusions (giveaway_id, user_id) VALUES (?, ?)",
            [(gid, uid) for uid in chosen]
        )
        db.commit()
        log_giveaway_event(gid, "reroll", "new_winners=" + str(len(chosen)))
    except Exception:
        db.rollback()
        raise

    channels = [ga["channel_id"] or DEFAULT_CHANNEL_ID]
    for ch in parse_channels(ga.get("extra_channels") or ""):
        if ch not in channels:
            channels.append(ch)
    channels = [ch for ch in channels if ch]
    names = db.execute(
        "SELECT user_id, name FROM participants WHERE giveaway_id=? AND is_winner=1 ORDER BY joined_at",
        (gid,)
    ).fetchall()
    winner_lines = "\n".join(
        f"{i}. {mention(row['user_id'], row['name'])}" for i, row in enumerate(names, 1)
    )
    text = (
        f"🔄 <b>Повторный розыгрыш #{gid}</b>\n\n"
        "Предыдущие победители исключены из повторного выбора.\n\n"
        f"<b>Новые победители:</b>\n{winner_lines}\n\n"
        "Поздравляем! 🎉"
    )
    try:
        post_messages = json.loads(ga.get("post_messages") or "{}")
    except Exception:
        post_messages = {}
    sent_count = 0
    for channel in channels:
        try:
            reply_to = post_messages.get(str(channel))
            if not reply_to and str(channel) == str(ga["channel_id"]):
                reply_to = ga.get("message_id")
            await bot.send_message(
                channel, text,
                reply_to_message_id=reply_to,
                allow_sending_without_reply=True
            )
            sent_count += 1
        except Exception as exc:
            log.error("Не удалось опубликовать повторный розыгрыш #%s в %s: %s", gid, channel, exc)

    for uid in chosen:
        try:
            await bot.send_message(uid, f"🎉 Вас выбрали новым победителем в повторном розыгрыше #{gid}! Организаторы свяжутся с вами.")
        except Exception:
            pass

    if sent_count:
        return True, f"Новые победители выбраны и опубликованы в {sent_count} канале(ах).", chosen
    return True, "Новые победители выбраны, но опубликовать сообщение в каналах не удалось. Проверьте права бота.", chosen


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
        try:
            await expire_winner_claims(bot)
        except Exception:
            log.exception('Ошибка обработки подтверждений победителей')
        for ga in db.execute(
            "SELECT id FROM giveaways WHERE status='scheduled' AND post_at<=?", (t,)
        ).fetchall():
            try:
                await publish(bot, ga["id"])
            except Exception:
                log.exception("Не удалось опубликовать розыгрыш #%s", ga["id"])

        for ga in db.execute(
            "SELECT id FROM giveaways WHERE status='active' AND kind != 'quick' AND end_at IS NOT NULL AND end_at<=?", (t,)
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
                    pending_claims = db.execute(
                        "SELECT COUNT(*) AS c FROM winner_claims WHERE giveaway_id=? AND status='pending'",
                        (ga["id"],)
                    ).fetchone()["c"]
                    db.execute(
                        "UPDATE giveaways SET status=? WHERE id=?",
                        ("claim_pending" if pending_claims else "finished", ga["id"])
                    )
                    db.commit()
            except Exception:
                log.exception("Не удалось повторить отправку итогов #%s", ga["id"])

        # Минимальный интервал опроса. Фактическая задержка зависит от ответа Telegram API.
        await asyncio.sleep(1)


# ───────────────────────── участие (кнопка в канале) ─────────────────────────
router = Router()

@router.callback_query(F.data.startswith("claim:"))
async def winner_claim_callback(cb: CallbackQuery, bot: Bot):
    try:
        _, raw_gid, action = cb.data.split(":")
        gid = int(raw_gid)
    except Exception:
        return await cb.answer()
    if action != "yes":
        return await cb.answer()

    ga = get_ga(gid)
    if not ga or ga["status"] not in ("claim_pending", "results_pending"):
        return await cb.answer()

    # Подтверждение принимается только от текущего победителя.
    row = db.execute(
        "SELECT status,due_at FROM winner_claims WHERE giveaway_id=? AND user_id=?",
        (gid, cb.from_user.id)
    ).fetchone()
    if not row or row["status"] != "pending" or row["due_at"] < now_ts():
        # Посторонним пользователям не показываем никаких уведомлений.
        return await cb.answer()

    updated = db.execute(
        "UPDATE winner_claims SET status='confirmed' "
        "WHERE giveaway_id=? AND user_id=? AND status='pending' AND due_at>=?",
        (gid, cb.from_user.id, now_ts())
    )
    db.commit()
    if updated.rowcount != 1:
        return await cb.answer()

    # Персональное всплывающее сообщение видит только нажавший победитель.
    # Никаких личных сообщений бота и переходов по ссылкам не требуется.
    await cb.answer(
        "✅ Вы подтвердили получение приза! Свяжитесь с владельцем канала, "
        "чтобы договориться о его получении.",
        show_alert=True
    )
    try:
        contact_kb = winner_contact_keyboard(ga)
        if contact_kb:
            await bot.send_message(
                cb.from_user.id,
                f"🎉 Подтверждение получения приза по конкурсу #{gid} принято. Свяжитесь с организатором:",
                reply_markup=contact_kb
            )
    except Exception:
        log.exception("Не удалось отправить победителю ссылку на организатора конкурса #%s", gid)

    # Когда все победители подтвердили, меняем кнопку в общем посте.
    # При нескольких победителях кнопка остаётся активной, пока не подтвердится каждый.
    pending = db.execute(
        "SELECT COUNT(*) AS c FROM winner_claims WHERE giveaway_id=? AND status='pending'",
        (gid,)
    ).fetchone()["c"]
    if pending == 0 and cb.message:
        try:
            rows = []
            post_link = get_channel_or_post_link(ga)
            rows.append([InlineKeyboardButton(
                text="✅ Все победители подтвердили получение приза",
                callback_data=f"claim:{gid}:done"
            )])
            if post_link:
                rows.append([InlineKeyboardButton(text="📌 Перейти к конкурсу", url=post_link)])
            await cb.message.edit_reply_markup(
                reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
            )
        except Exception:
            log.exception("Не удалось обновить кнопку итогов розыгрыша #%s", gid)

    await complete_claim_flow(bot, gid)


async def expire_winner_claims(bot: Bot):
    expired = db.execute(
        "SELECT giveaway_id,user_id FROM winner_claims WHERE status='pending' AND due_at<=? ORDER BY due_at LIMIT 50",
        (now_ts(),)
    ).fetchall()
    touched_giveaways = set()
    for claim in expired:
        gid, old_uid = claim["giveaway_id"], claim["user_id"]
        touched_giveaways.add(gid)
        db.execute("BEGIN IMMEDIATE")
        try:
            current = db.execute(
                "SELECT status FROM winner_claims WHERE giveaway_id=? AND user_id=?",
                (gid, old_uid)
            ).fetchone()
            if not current or current["status"] != "pending":
                db.rollback()
                continue
            current_winners = db.execute(
                "SELECT user_id FROM participants WHERE giveaway_id=? AND is_winner=1",
                (gid,)
            ).fetchall()
            db.executemany(
                "INSERT OR IGNORE INTO reroll_exclusions(giveaway_id,user_id) VALUES(?,?)",
                [(gid, row["user_id"]) for row in current_winners]
            )
            db.execute(
                "UPDATE winner_claims SET status='expired' WHERE giveaway_id=? AND user_id=?",
                (gid, old_uid)
            )
            db.execute(
                "UPDATE participants SET is_winner=0 WHERE giveaway_id=? AND user_id=?",
                (gid, old_uid)
            )
            candidate = db.execute(
                """SELECT user_id FROM participants WHERE giveaway_id=?
                   AND user_id NOT IN (SELECT user_id FROM reroll_exclusions WHERE giveaway_id=?)
                   ORDER BY RANDOM() LIMIT 1""",
                (gid, gid)
            ).fetchone()
            if candidate:
                new_uid = candidate["user_id"]
                db.execute(
                    "UPDATE participants SET is_winner=1 WHERE giveaway_id=? AND user_id=?",
                    (gid, new_uid)
                )
                db.execute(
                    "INSERT OR IGNORE INTO reroll_exclusions(giveaway_id,user_id) VALUES(?,?)",
                    (gid, new_uid)
                )
                ga = get_ga(gid)
                minutes = max(1, int((ga or {}).get("claim_minutes") or 1))
                db.execute(
                    "INSERT OR REPLACE INTO winner_claims(giveaway_id,user_id,due_at,status,created_at) VALUES(?,?,?,'pending',?)",
                    (gid, new_uid, now_ts() + minutes * 60, now_ts())
                )
            db.commit()
        except Exception:
            db.rollback()
            log.exception("Не удалось заменить неподтвердившего победителя в конкурсе #%s", gid)
            continue

        replacement = candidate["user_id"] if candidate else "none"
        log_giveaway_event(gid, "winner_claim_expired", f"user_id={old_uid}; replacement={replacement}")
        # Не отправляем личные сообщения: новый победитель подтверждает приз
        # той же кнопкой в публичном посте итогов.

    for gid in touched_giveaways:
        await complete_claim_flow(bot, gid)


quick_lock = asyncio.Lock()


async def subscription_status_for_draw(bot: Bot,channel_id: str,user_id: int):
    try:
        m=await bot.get_chat_member(channel_id,user_id)
        if m.status in (ChatMemberStatus.MEMBER,ChatMemberStatus.ADMINISTRATOR,ChatMemberStatus.CREATOR):return True
        if m.status==ChatMemberStatus.RESTRICTED:return bool(getattr(m,"is_member",False))
        return False
    except Exception as exc:
        log.warning("Subscription recheck failed user=%s channel=%s: %s",user_id,channel_id,exc);return None


async def is_subscribed(bot: Bot, channel_id: str, user_id: int) -> bool:
    try:
        m = await bot.get_chat_member(channel_id, user_id)
        return m.status in (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR,
                            ChatMemberStatus.CREATOR, ChatMemberStatus.RESTRICTED)
    except Exception as exc:
        # Telegram гарантирует getChatMember для других пользователей,
        # когда бот является администратором канала. Для партнёрских каналов
        # без админки проверка может быть недоступна: не блокируем участника
        # ошибкой API, но пишем предупреждение организатору в логи.
        log.warning("Не удалось достоверно проверить подписку: channel=%s user=%s error=%s",
                    channel_id, user_id, exc)
        return True


async def process_join_user(bot: Bot, gid: int, user, raw_send_func, ip_address: str | None = None,
                            device_id: str | None = None, installation_id: str | None = None,
                            device_metadata: dict | None = None, key_fingerprint: str | None = None):
    """Регистрация участника: UUID устройства основной, IP только резервный сигнал при отсутствии UUID."""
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
        return await send_func("✅ <b>Вы уже участвуете в этом розыгрыше!</b>\n\nЖелаем удачи!", participant_keyboard(ga))

    # UUID и Installation ID резервируются транзакционно вместе с участием.
    if ga["kind"] == "quick":
        async with quick_lock:
            ga = get_ga(gid)
            if ga["status"] != "active":
                return await send_func("⛔ Розыгрыш уже завершён, победитель определён.", back_kb)
            db.execute("BEGIN IMMEDIATE")
            try:
                if db.execute("SELECT 1 FROM participants WHERE giveaway_id=? AND user_id=?", (gid, user.id)).fetchone():
                    db.rollback()
                    return await send_func("✅ <b>Вы уже участвуете в этом розыгрыше!</b>", participant_keyboard(ga))
                conflict = claim_device_for_join(gid, user.id, device_id, installation_id, ip_address, device_metadata,
                                                   channel_id=ga["channel_id"], key_fingerprint=key_fingerprint)
                if conflict:
                    linked_user = int(conflict["user_id"])
                    match_type = str(conflict["match_type"])
                    db.rollback()
                    if linked_user != user.id:
                        record_anti_twin_link(user.id, linked_user, gid, match_type)
                        record_anti_twin_link(linked_user, user.id, gid, match_type)
                    db.commit()
                    log.warning("Повторная регистрация: user=%s conflict=%s type=%s giveaway=%s", user.id, linked_user, match_type, gid)
                    log_giveaway_event(gid, "anti_twin_blocked", json.dumps({
                        "attempted_user_id": user.id, "linked_user_id": linked_user,
                        "match_type": match_type
                    }, ensure_ascii=False))
                    return await send_func(
                        "❌ <b>Это устройство или Telegram-аккаунт уже привязаны к другому участию в этом конкурсе.</b>",
                        back_kb
                    )
                db.execute("INSERT INTO participants (giveaway_id, user_id, name, joined_at, is_winner, ip_address, device_id) VALUES (?,?,?,?,1,?,?)",
                           (gid, user.id, user.full_name, now_ts(), ip_address, device_id))
                db.execute("UPDATE giveaways SET status='finished' WHERE id=?", (gid,))
                db.commit()
            except Exception:
                db.rollback()
                raise
        await send_func("🎉 <b>Поздравляем! Вы нажали первым и ПОБЕДИЛИ!</b>\n\nНажмите кнопку ниже, чтобы связаться с организатором.", winner_contact_keyboard(ga))
        if not await publish_results_post(bot, gid):
            db.execute("UPDATE giveaways SET status='results_pending' WHERE id=?", (gid,))
            db.commit()
        if ga["created_by"]:
            try:
                await bot.send_message(ga["created_by"], f"⚡ Быстрый розыгрыш #{gid} завершён.\n" + winners_report(gid))
            except Exception:
                pass
        return

    # Обычный розыгрыш: claim идентификаторов и запись участника — одна транзакция.
    db.execute("BEGIN IMMEDIATE")
    try:
        if db.execute("SELECT 1 FROM participants WHERE giveaway_id=? AND user_id=?", (gid, user.id)).fetchone():
            db.rollback()
            return await send_func("✅ <b>Вы уже участвуете в этом розыгрыше!</b>\n\nЖелаем удачи!", back_kb)
        conflict = claim_device_for_join(gid, user.id, device_id, installation_id, ip_address, device_metadata,
                                           channel_id=ga["channel_id"], key_fingerprint=key_fingerprint)
        if conflict:
            linked_user = int(conflict["user_id"])
            match_type = str(conflict["match_type"])
            db.rollback()
            if linked_user != user.id:
                record_anti_twin_link(user.id, linked_user, gid, match_type)
                record_anti_twin_link(linked_user, user.id, gid, match_type)
            db.commit()
            log.warning("Повторная регистрация: user=%s conflict=%s type=%s giveaway=%s", user.id, linked_user, match_type, gid)
            log_giveaway_event(gid, "anti_twin_blocked", json.dumps({
                "attempted_user_id": user.id, "linked_user_id": linked_user,
                "match_type": match_type
            }, ensure_ascii=False))
            return await send_func(
                        "❌ <b>Это устройство или Telegram-аккаунт уже привязаны к другому участию в этом конкурсе.</b>",
                        back_kb
                    )
        cur = db.execute(
            "INSERT INTO participants (giveaway_id, user_id, name, joined_at, is_winner, ip_address, device_id) VALUES (?,?,?,?,0,?,?)",
            (gid, user.id, user.full_name, now_ts(), ip_address, device_id)
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    if cur.rowcount == 0:
        return await send_func("✅ <b>Вы уже участвуете в этом розыгрыше!</b>\n\nЖелаем удачи!", back_kb)

    log_giveaway_event(gid, "participant_joined", "user_id=" + str(user.id))
    current_cnt = count_participants(gid)
    if ga["max_participants"] and current_cnt >= ga["max_participants"]:
        await send_func("✅ <b>Вы успешно зарегистрировались!</b>\n\nЛимит участников набран, подводим итоги!", participant_keyboard(ga))
        await finish_timed(bot, gid)
        return

    try:
        targets = json.loads(ga.get("sub_targets_json") or "{}")
    except Exception:
        targets = {}
    if targets:
        await send_func("✅ <b>Вы участвуете в розыгрыше!</b>\n\n🏁 Итоги будут подведены только после достижения заданного количества подписчиков.", participant_keyboard(ga))
    else:
        await send_func(f"✅ <b>Вы участвуете в розыгрыше!</b>\n\n⏰ Итоги: <b>{fmt_ts(ga['end_at'])}</b>", participant_keyboard(ga))


@router.callback_query(F.data.startswith("leave:"))
async def on_leave(cb: CallbackQuery, bot: Bot):
    await cb.answer()
    try:
        gid = int(cb.data.split(":", 1)[1])
    except (ValueError, IndexError):
        return await cb.answer("Некорректный конкурс.", show_alert=True)
    ga = get_ga(gid)
    if not ga or ga.get("status") != "active":
        return await cb.answer("Отменить участие уже нельзя: конкурс завершён или закрыт.", show_alert=True)
    row = db.execute(
        "SELECT device_id,ip_address,is_winner FROM participants WHERE giveaway_id=? AND user_id=?",
        (gid, cb.from_user.id)
    ).fetchone()
    if not row:
        return await cb.answer("Вы уже не участвуете в этом конкурсе.", show_alert=True)
    if row.get("is_winner"):
        return await cb.answer("Победитель не может отменить участие после выбора.", show_alert=True)
    db.execute(
        "INSERT OR REPLACE INTO participant_withdrawals(giveaway_id,user_id,device_id,ip_address,withdrawn_at) VALUES(?,?,?,?,?)",
        (gid, cb.from_user.id, row.get("device_id") or "", row.get("ip_address") or "", now_ts())
    )
    db.execute("DELETE FROM participants WHERE giveaway_id=? AND user_id=?", (gid, cb.from_user.id))
    db.commit()
    log_giveaway_event(gid, "participant_withdrew", "user_id=" + str(cb.from_user.id))
    await cb.answer("Вы вышли из конкурса. Повторно вступить можно, пока он открыт.", show_alert=True)


@router.callback_query(F.data.startswith("join:"))
async def on_join(cb: CallbackQuery, bot: Bot):
    await cb.answer()
    gid = int(cb.data.split(":")[1])
    ga = get_ga(gid)
    if WEBAPP_URL and ga and ga.get("status") == "active":
        from aiogram.types import WebAppInfo
        join_url = WEBAPP_URL + ("&" if "?" in WEBAPP_URL else "?") + f"join={gid}"
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="📱 Открыть участие", web_app=WebAppInfo(url=join_url))
        ]])
        await cb.message.answer("Для регистрации откройте защищённую форму участия:", reply_markup=markup)
        return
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
/помощь — показать эту справку
/создать — создать розыгрыш
/список — ваши активные розыгрыши
/итоги 3 — досрочно подвести итоги розыгрыша №3
/повтор 3 — заново выбрать победителей розыгрыша №3
/отмена 3 — отменить розыгрыш №3
/стоп — остановить создание розыгрыша
/emojiid — получить ID Premium Emoji из сообщения (можно ответить командой на сообщение)

<b>Также работают старые английские названия:</b> /help, /new, /list, /finish, /reroll, /cancel"""


async def help_cmd(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(HELP)


async def cmd_custom_emoji_id(m: Message):
    """Показывает ID кастомных эмодзи из сообщения или ответа на него."""
    source = m.reply_to_message or m
    entities = list(source.entities or []) + list(source.caption_entities or [])
    found = []
    for entity in entities:
        if getattr(entity.type, "value", entity.type) == "custom_emoji":
            emoji_id = getattr(entity, "custom_emoji_id", None)
            if emoji_id and emoji_id not in found:
                found.append(emoji_id)
    if not found:
        return await m.answer(
            "Не нашёл кастомных эмодзи. Отправь сообщение с Premium Emoji или ответь командой /emojiid на такое сообщение."
        )
    lines = ["<b>Найденные Telegram Custom Emoji:</b>"]
    for emoji_id in found:
        lines.append(f'<code>&lt;tg-emoji emoji-id="{html.escape(str(emoji_id))}"&gt;😀&lt;/tg-emoji&gt;</code>')
    lines.append("\nСкопируй нужный тег и вставь его в текст конкурса в веб-приложении. "
                 "В Telegram он отобразится как оригинальный кастомный эмодзи.")
    await m.answer("\n".join(lines))


@router.message(CommandStart())
async def start(m: Message, state: FSMContext):
    """Главное меню управления конкурсами в обычной личке."""
    await state.clear()
    await m.answer(
        "Привет! Я помогу создать и вести конкурсы в Telegram-каналах.\n\n"
        "Основные команды:\n"
        "/создать — создать конкурс пошагово\n"
        "/список — активные и запланированные конкурсы\n"
        "/итоги ID — завершить конкурс досрочно\n"
        "/повтор ID — выбрать новых победителей\n"
        "/отмена ID — отменить конкурс\n"
        "/помощь — все команды и инструкция"
    )


async def cmd_myid(m: Message):
    uid = m.from_user.id
    await m.answer(f"🆔 Ваш Telegram ID: <code>{uid}</code>\n\nСкопируйте его и укажите в настройках переменных окружения BotHost <code>OWNER_ID</code>, чтобы картинка в итогах была только в ваших розыгрышах.")


async def stop(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Создание розыгрыша отменено.")


async def new(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(New.channel)
    await m.answer("📢 <b>В какой канал опубликовать розыгрыш?</b>\n\n"
                   "Пришлите юзернейм канала (например: <code>@mychannel</code>) "
                   "или перешлите любой пост из вашего канала.\n\n"
                   "<i>⚠️ Бот должен быть предварительно добавлен в этот канал администратором с правом публикации!</i>")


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
    if ga["status"] != "active":
        return await m.answer(f"Розыгрыш #{gid} не активен (статус: {ga['status']}).")
    published = await finish_timed(bot, gid)
    if published:
        await m.answer(f"🏁 Итоги розыгрыша #{gid} подведены и опубликованы.")
    else:
        await m.answer(f"⚠️ Победители конкурса #{gid} выбраны, но публикация итогов не удалась. Проверьте права бота в канале; в веб-панели появится кнопка повторной публикации.")


async def reroll_cmd(m: Message, bot: Bot, state: FSMContext):
    await state.clear()
    uid = m.from_user.id
    try:
        gid = int(m.text.split()[1])
    except (IndexError, ValueError):
        return await m.answer("Пример: /reroll 3\nКоманда выбирает новых победителей завершённого розыгрыша.")
    ga = get_ga(gid)
    if not ga:
        return await m.answer("Розыгрыш с таким номером не найден.")
    if ga["created_by"] and ga["created_by"] != uid and uid != OWNER_ID:
        return await m.answer("Повторный розыгрыш может запустить только создатель конкурса или владелец бота.")
    try:
        ok, message, chosen = await reroll_winners(bot, gid)
    except Exception as exc:
        log.exception("Ошибка повторного розыгрыша #%s", gid)
        return await m.answer(f"❗ Не удалось выполнить повторный розыгрыш: {html.escape(str(exc))}")
    await m.answer(("✅ " if ok else "⚠️ ") + html.escape(message))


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


@router.my_chat_member()
async def remember_channel_bot_membership(event: ChatMemberUpdated, bot: Bot):
    chat = event.chat
    if getattr(chat, "type", None) != "channel":
        return
    old_status = getattr(event.old_chat_member, "status", "")
    new_status = getattr(event.new_chat_member, "status", "")
    if new_status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR):
        return
    actor = getattr(event, "from_user", None)
    if not actor:
        return
    try:
        bot_member = await bot.get_chat_member(chat.id, (await bot.get_me()).id)
        if bot_member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR):
            save_user_channel(actor.id, chat)
            log.info("Saved channel from my_chat_member update: user=%s channel=%s old=%s", actor.id, chat.id, old_status)
    except Exception as exc:
        log.warning("Could not save channel membership update: %s", type(exc).__name__)


async def set_channel_forward(m: Message, state: FSMContext, bot: Bot):
    chat = m.forward_from_chat
    await check_and_save_channel(m, state, bot, str(chat.id), chat.title or str(chat.id))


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
        "<i>ℹ️ Канал партнёра можно добавить без админки у бота. Telegram может не предоставить проверку подписки без прав администратора; если проверка недоступна, участник не блокируется из-за ошибки Telegram.</i>",
        reply_markup=kb([("➡️ Пропустить (только мой канал)", "extra:none")])
    )


async def extra_channels_skip(cb: CallbackQuery, state: FSMContext):
    await cb.answer("Без доп. каналов")
    await state.update_data(extra_channels="")
    await state.set_state(New.kind)
    await cb.message.answer(
        "Какой розыгрыш создаём?",
        reply_markup=kb(
            [("⚡ Быстрый (первый нажавший)", "k:quick")],
            [("🎲 Обычный", "k:normal")]
        )
    )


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
            if getattr(chat_obj.type, "value", chat_obj.type) != "channel":
                return await m.answer(f"❌ <b>{html.escape(chat_obj.title or ch)}</b> не является Telegram-каналом.")
            # Для канала-партнёра не требуем админку у бота или у создателя.
            valid_channels.append(ch)
            extra_channel_labels[ch] = (
                f"@{chat_obj.username}" if chat_obj.username
                else (chat_obj.title or ch)
            )
        except Exception as e:
            return await m.answer(
                f"❌ Не удалось получить доступ к каналу <code>{html.escape(ch)}</code>: {html.escape(str(e))}\n\n"
                f"Убедитесь, что канал публичный и username указан правильно. Админка у бота для добавления канала не требуется.",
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

async def set_kind(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await state.update_data(kind=cb.data[2:])
    await state.set_state(New.photo)
    await cb.message.edit_text("🖼 Пришлите картинку для поста (как фото) или нажмите «Без картинки».",
                               reply_markup=kb([("Без картинки", "nophoto")]))


async def set_photo(m: Message, state: FSMContext):
    await state.update_data(photo=m.photo[-1].file_id)
    await ask_text(m, state)


async def no_photo(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await state.update_data(photo=None)
    await ask_text(cb.message, state)


async def ask_text(m: Message, state: FSMContext):
    await state.set_state(New.text)
    await m.answer("✍️ Напишите текст поста: что разыгрываем, условия.\n"
                   "Можно использовать жирный/курсив и эмодзи.")


async def set_text(m: Message, state: FSMContext):
    await state.update_data(text=m.html_text)
    await state.set_state(New.button)
    await m.answer("🔘 Текст на кнопке? Например: «🎁 Участвовать».",
                   reply_markup=kb([("🎁 Участвовать", "btn:default")]))


async def btn_default(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await set_button_value(cb.message, state, "🎁 Участвовать")


async def set_button(m: Message, state: FSMContext):
    await set_button_value(m, state, m.text[:40])


async def set_button_value(m: Message, state: FSMContext, value: str):
    await state.update_data(button=value)
    if (await state.get_data())["kind"] == "quick":
        await state.update_data(winners=1, max_participants=1, end_at=None)
        return await ask_post_at(m, state)
    await state.set_state(New.winners)
    await m.answer("🏆 Сколько победителей? Напишите число.")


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
        # Порог подписчиков, лимит участников и время — независимые условия.
        # Конкурс завершится при первом выполненном условии.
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


async def sub_target_skip(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    d = await state.get_data()
    await state.update_data(sub_targets_idx=d.get("sub_targets_idx", 0) + 1)
    await ask_sub_target_step(cb.message, state)


async def sub_target_skip_all(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    d = await state.get_data()
    # Даже при заданных порогах подписчиков можно дополнительно задать
    # лимит участников и крайнее время завершения.
    await ask_max_participants(cb.message, state)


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


async def no_limit(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await state.update_data(max_participants=None)
    await ask_end_at(cb.message, state)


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
    data = await state.get_data()
    limit = data.get("max_participants")
    if limit:
        prompt = (
            f"⏰ Можно указать максимальный срок конкурса или завершать его только по количеству участников.\n\n"
            f"Сейчас установлен порог: <b>{int(limit)}</b> участников.\n"
            "• Отправьте дату и время, чтобы добавить запасной срок.\n"
            "• Напишите <code>без срока</code>, если конкурс должен завершиться только при наборе указанного количества участников."
        )
    else:
        prompt = (
            "⏰ До какого времени идёт розыгрыш?\n"
            "Укажите дату и время в формате <code>25.12.2026 18:00</code>."
        )
    await state.set_state(New.end_at)
    await m.answer(prompt)


async def set_end(m: Message, state: FSMContext):
    raw = (m.text or "").strip().lower()
    if raw in ("без срока", "без времени", "только по участникам", "0"):
        data = await state.get_data()
        if not data.get("max_participants"):
            return await m.answer("Без срока можно оставить только конкурс с установленным лимитом участников. Сначала укажите количество участников.")
        await state.update_data(end_at=None)
        return await ask_post_at(m, state)

    ts = parse_dt(m.text)
    if ts is None:
        return await m.answer("Не понял дату. Пример: <code>25.12.2026 18:00</code>. Если установлен лимит участников, можно написать <code>без срока</code>.")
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


async def post_now(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await state.update_data(post_at=now_ts())
    await show_preview(cb.message, state)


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
        cap += "\n— завершение: <b>при первом выполненном условии</b> (подписчики, лимит участников или время)"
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


async def confirm_no(cb: CallbackQuery, state: FSMContext):
    await cb.answer("Отменено")
    await state.clear()
    await cb.message.answer("Розыгрыш не создан.")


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




# ───────────────────────── регистрация команд и FSM личного чата ─────────────────────────
router.message.register(help_cmd, Command("помощь", "help"))
router.message.register(new, Command("создать", "new"))
router.message.register(list_ga, Command("список", "list"))
router.message.register(finish_cmd, Command("итоги", "finish"))
router.message.register(reroll_cmd, Command("повтор", "reroll"))
router.message.register(cancel_cmd, Command("отмена", "cancel"))
router.message.register(stop, Command("стоп", "stop"))
router.message.register(cmd_custom_emoji_id, Command("emojiid"))
router.message.register(cmd_myid, Command("myid"))

router.message.register(set_channel_forward, New.channel, F.forward_from_chat)
router.message.register(set_channel_text, New.channel, F.text)
router.message.register(extra_channels_input, New.extra_channels, F.text)
router.message.register(set_photo, New.photo, F.photo)
router.message.register(set_text, New.text, F.text)
router.message.register(set_button, New.button, F.text)
router.message.register(set_winners, New.winners, F.text)
router.message.register(sub_target_input, New.sub_targets, F.text)
router.message.register(set_max_participants, New.max_participants, F.text)
router.message.register(set_end, New.end_at, F.text)
router.message.register(set_post_at, New.post_at, F.text)

router.callback_query.register(extra_channels_skip, F.data == "extra:none")
router.callback_query.register(set_kind, F.data.startswith("k:"))
router.callback_query.register(no_photo, F.data == "nophoto")
router.callback_query.register(btn_default, F.data == "btn:default")
router.callback_query.register(sub_target_skip, F.data == "subtarget:skip")
router.callback_query.register(sub_target_skip_all, F.data == "subtarget:skip_all")
router.callback_query.register(no_limit, F.data == "limit:none")
router.callback_query.register(post_now, F.data == "post:now")
router.callback_query.register(confirm_ok, F.data == "ok")
router.callback_query.register(confirm_no, F.data == "no")


async def main():
    global BOT_USERNAME
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    scheduler_task = None
    web_runner = None
    try:
        me = await bot.get_me()
        BOT_USERNAME = me.username or ""
        # Сначала запускаем веб-сервер на основном порту BotHost,
        # затем регистрируем ссылку Mini App в Telegram.
        web_runner = await start_webapp(bot)
        # Возвращаем обычное меню команд в личной переписке.
        await bot.set_chat_menu_button(menu_button=MenuButtonDefault())
        from aiogram.types import BotCommand
        await bot.set_my_commands([
            BotCommand(command="start", description="Главное меню"),
            BotCommand(command="new", description="Создать конкурс"),
            BotCommand(command="list", description="Мои активные конкурсы"),
            BotCommand(command="finish", description="Завершить конкурс досрочно"),
            BotCommand(command="reroll", description="Повторно выбрать победителей"),
            BotCommand(command="cancel", description="Отменить конкурс"),
            BotCommand(command="help", description="Инструкция и все команды"),
            BotCommand(command="emojiid", description="Получить ID Premium Emoji"),
        ])
        dp = Dispatcher()
        dp.include_router(router)
        scheduler_task = asyncio.create_task(scheduler(bot))
        await dp.start_polling(bot)
    finally:
        if web_runner is not None:
            await web_runner.cleanup()
        if scheduler_task is not None:
            scheduler_task.cancel()
            try:
                await scheduler_task
            except asyncio.CancelledError:
                pass
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
