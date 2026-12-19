# -*- coding: utf-8 -*-
"""NeuroBot AI — Telegram-бот (автономный, на aiogram 3).

Полный перенос лучшего функционала MAX-бота для мессенджера Telegram:
приветствие, стартовое видео, выбор пола, документы Word, разбор по фото,
анализ файлов и ссылок, голосовые сообщения, монетизация (ЮKassa), триал,
рефералка, админ-панель. Своя база SQLite (tg_bot.db). bot.py не используется.
"""
import asyncio
import json
import logging
import os
import re
import sqlite3
import ssl
import time
import uuid
from contextlib import contextmanager, asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional, Any

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart, Command
from aiogram.types import (Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton, BotCommand,
                           InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile, BufferedInputFile,
                           ContentType, ReplyKeyboardRemove, WebAppInfo, MenuButtonWebApp)

import httpx

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("tg_neurobot")
logger.info("=== ЗАПУСК ВЕРСИИ NEUROBOT-AI TG v1 ===")

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

# ============================== КОНФИГ ==============================
BOT_NAME = "NeuroBot AI"
DEVELOPER_NAME = "NeuroRodion"
MIASS_TZ = timezone(timedelta(hours=5))  # UTC+5, часовой пояс Миасса

# Токен Telegram-бота. На Bothost часто передаётся в BOT_TOKEN.
TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("BOT_TOKEN") or os.getenv("TOKEN") or "").strip()

ADMIN_ID = int(os.getenv("TELEGRAM_ADMIN_ID") or os.getenv("ADMIN_ID") or "0")
OWNER_ID = int(os.getenv("OWNER_ID") or "0")


def _split_admin_ids(raw: str) -> list:
    """Разбирает переменную с одним или несколькими ID: запятые, точки с запятой и пробелы."""
    return [p.strip() for p in re.split(r"[\s,;]+", raw or "") if p.strip().isdigit()]


# Владелец всегда администратор — безлимит генераций и полный доступ.
# ADMIN_IDS может прийти как ADMIN_IDS (запятые/пробелы) или ADMIN_ID / TELEGRAM_ADMIN_ID.
_ADMIN_IDS_ENV = (_split_admin_ids(os.getenv("ADMIN_IDS", ""))
                  or _split_admin_ids(os.getenv("TELEGRAM_ADMIN_ID", ""))
                  or _split_admin_ids(os.getenv("ADMIN_ID", "")))
OWNER_TG_ID = "7367750298"
# Дополнительные зарезервированные ID владельца/админа — безотказно даже без env.
EXTRA_OWNER_IDS = ["46757326"]
ADMIN_IDS = list(dict.fromkeys(_ADMIN_IDS_ENV + [OWNER_TG_ID] + EXTRA_OWNER_IDS))

# ============================== ВЛАДЕЛЕЦ ПО USERNAME ==============================
# @iyitwe — владелец. Права и безлимит выдаются не только по цифровому user_id,
# но и по username. Как только от него приходит запрос, его цифровой user_id
# запоминается в памяти и в БД, чтобы все последующие запросы от этого user_id
# тоже шли как от владельца (is_admin=True, unlimited=True, balance=∞).
OWNER_USERNAME = "iyitwe"
# Динамически зарегистрированные по username владельцы (цифровые user_id).
_OWNER_BY_USERNAME: dict = {}          # username.lower() -> user_id
_OWNER_IDS_RUNTIME: set = set()        # {str(user_id), ...}
_OWNER_ID_SETTING_KEY = "owner_username_id"


def _register_owner_by_username(user_id, username) -> bool:
    """Если username — владелец (@iyitwe), регистрируем его цифровой user_id.

    Возвращает True, если username соответствует владельцу. После регистрации
    is_admin(user_id) / spend_* и т.п. работают как для админа.
    """
    uname = (username or "").strip().lstrip("@").lower()
    if not uname or uname != OWNER_USERNAME:
        return False
    user_id = int(user_id or 0)
    if user_id:
        _OWNER_BY_USERNAME[uname] = user_id
        _OWNER_IDS_RUNTIME.add(str(user_id))
        try:
            with db() as conn:
                # Запоминаем цифровой ID в БД — переживёт перезапуск.
                conn.execute(
                    "INSERT INTO bot_settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (_OWNER_ID_SETTING_KEY, str(user_id)))
                # Гарантируем строку пользователя (безлимит по балансу не требуется,
                # но чтобы БД была консистентной).
                conn.execute(
                    "INSERT OR IGNORE INTO users (user_id, username, first_name, plan, gens_left) "
                    "VALUES (?, ?, ?, 'trial', 1)", (user_id, (username or "").strip(), ""))
        except Exception:
            pass
    logger.info("Владелец по username @%s зарегистрирован: user_id=%s", uname, user_id)
    _save_owner_chat_id(user_id)
    return True


def _owner_chat_fp() -> str:
    """Путь к файлу owner_chat_id.json (рядом с ботом)."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "owner_chat_id.json")


def _save_owner_chat_id(user_id) -> None:
    """Сохраняет числовой user_id владельца (@iyitwe) в owner_chat_id.json."""
    try:
        uid = int(user_id or 0)
        if uid:
            with open(_owner_chat_fp(), "w", encoding="utf-8") as f:
                json.dump({"chat_id": uid}, f, ensure_ascii=False)
    except Exception:
        pass


def _load_owner_chat_id() -> int:
    """Читает сохранённый user_id владельца из owner_chat_id.json (0, если нет)."""
    try:
        with open(_owner_chat_fp(), "r", encoding="utf-8") as f:
            d = json.load(f)
            v = int(d.get("chat_id") or 0)
            return v if v else 0
    except Exception:
        return 0


def _owner_target() -> int:
    """Приоритетный user_id владельца для служебных отправок.

    Используется ВМЕСТЕ с ADMIN_ID: сначала явный ADMIN_ID, затем OWNER_ID и,
    наконец, user_id владельца из owner_chat_id.json (записанный @iyitwe).
    """
    for cand in (ADMIN_ID, OWNER_ID, _load_owner_chat_id()):
        try:
            if cand and int(cand) != 0:
                return int(cand)
        except Exception:
            continue
    # Резерв: первый зарегистрированный админ из ADMIN_IDS / runtime-владельцев.
    for uid in ADMIN_IDS:
        try:
            if str(uid).strip().lstrip("-").isdigit() and int(uid) != 0:
                return int(uid)
        except Exception:
            continue
    for uid in list(_OWNER_IDS_RUNTIME):
        try:
            if str(uid).strip().lstrip("-").isdigit() and int(uid) != 0:
                return int(uid)
        except Exception:
            continue
    return 0


def _load_owner_by_username() -> None:
    """Восстанавливает зарегистрированного по username владельца из БД при старте."""
    try:
        sid = get_setting(_OWNER_ID_SETTING_KEY, "")
        if sid and str(sid).strip().isdigit():
            _OWNER_IDS_RUNTIME.add(str(sid).strip())
            _OWNER_BY_USERNAME[OWNER_USERNAME] = int(sid)
    except Exception:
        pass


def _username_from_init_data(init_data: str) -> str:
    """Извлекает username пользователя из строки initData Telegram (аналог
    _user_id_from_init_data, но для username)."""
    if not init_data:
        return ""
    try:
        if isinstance(init_data, str):
            import urllib.parse
            try:
                params = dict(pair.split("=", 1) for pair in init_data.split("&") if "=" in pair)
                user_str = params.get("user", "")
            except Exception:
                user_str = ""
            if user_str:
                parsed_user = json.loads(urllib.parse.unquote(user_str))
                return str(parsed_user.get("username") or "")
            try:
                obj = json.loads(init_data)
                if isinstance(obj, dict):
                    u = obj.get("user") or {}
                    if isinstance(u, dict):
                        return str(u.get("username") or "")
            except Exception:
                pass
    except Exception:
        pass
    return ""

# GigaChat
GIGACHAT_CREDENTIALS = os.getenv("GIGACHAT_CREDENTIALS", "").strip()
GIGACHAT_AUTH_URL = os.getenv("GIGACHAT_AUTH_URL", "https://ngw.devices.sberbank.ru:9443/api/v2/oauth").strip()
GIGACHAT_API_BASE = os.getenv("GIGACHAT_API_BASE", "https://gigachat.devices.sberbank.ru/api/v1").rstrip("/")
GIGACHAT_SCOPE = os.getenv("GIGACHAT_SCOPE", "GIGACHAT_API_PERS").strip()
GIGACHAT_MODEL = os.getenv("GIGACHAT_MODEL", "GigaChat").strip()

# ЮKassa
YOOKASSA_SHOP_ID = os.getenv("YOOKASSA_SHOP_ID", "").strip()
YOOKASSA_SECRET_KEY = os.getenv("YOOKASSA_SECRET_KEY", "").strip()
# Чеки (НПД, 422-ФЗ) владелец оформляет самозанятым через «Мой налог» — receipt в платёж НЕ передаётся.
PUBLIC_URL = os.getenv("PUBLIC_URL", "").strip()

# Реквизиты исполнителя (самозанятый, НПД по 422-ФЗ) для оферты и политики ПДн.
SELF_EMPLOYED_FIO = os.getenv("SELF_EMPLOYED_FIO", "Плательщик НПД (самозанятый)")
SELF_EMPLOYED_INN = os.getenv("SELF_EMPLOYED_INN", "указывается в чеке Мой налог")

# Hugging Face (FLUX.1 + перенос лица). Необязательный.
HF_TOKEN = os.getenv("HF_TOKEN", "").strip()
HF_FLUX_MODEL = os.getenv("HF_FLUX_MODEL", "black-forest-labs/FLUX.1-schnell").strip()
HF_FACE_SPACE = os.getenv("HF_FACE_SPACE", "black-forest-labs/FLUX.1-dev").strip()

# FAL.ai (надёжный перенос лица 100%: fal-ai/flux-pro/kontext). Необязательный.
FAL_KEY = os.getenv("FAL_KEY", "").strip()
FAL_FLUX_URL = os.getenv("FAL_FLUX_URL", "https://fal.run/fal-ai/flux-pro/kontext").strip()

# Polza.ai — главный провайдер для всех фото-режимов (Фото-образы, Парное фото,
# ИИ-редактор, «Оживить фото»). Приоритет до GIGACHAT_CREDENTIALS / FAL_KEY.
POLZA_API_KEY = os.getenv("POLZA_API_KEY", "").strip()
POLZA_API_BASE = os.getenv("POLZA_API_BASE", "https://api.polza.ai/api/v1").rstrip("/")
# Приоритетные модели Polza.ai для фото и видео 9:16:
#  - фото: kling/kling-image-4.0 (главная), запасные qwen/qwen-image-3-pro,
#    google/nano-banana-3;
#  - видео: kling/kling-v2-0-master, kling/kling-v1-6-pro,
#    bytedance/seedance-2.5-pro, google/veo-3.1 (перебор по очереди).
POLZA_IMAGE_GEN_MODEL = os.getenv("POLZA_IMAGE_GEN_MODEL", "kling/kling-image-4.0").strip()
POLZA_IMAGE_EDIT_MODEL = os.getenv("POLZA_IMAGE_EDIT_MODEL", "kling/kling-image-4.0").strip()
POLZA_VIDEO_MODEL = os.getenv("POLZA_VIDEO_MODEL", "kling/kling-v2-0-master").strip()
# Запасные модели, если основная недоступна (перебор по очереди).
#  - фото: kling/kling-image-4.0, qwen/qwen-image-3-pro, google/nano-banana-3
#  - видео 9:16: kling/kling-v2-0-master, kling/kling-v1-6-pro,
#    bytedance/seedance-2.5-pro, google/veo-3.1
POLZA_IMAGE_MODELS = [m.strip() for m in os.getenv(
    "POLZA_IMAGE_MODELS",
    "kling/kling-image-4.0,qwen/qwen-image-3-pro,google/nano-banana-3").split(",") if m.strip()] or ["kling/kling-image-4.0"]
POLZA_VIDEO_MODELS = [m.strip() for m in os.getenv(
    "POLZA_VIDEO_MODELS",
    "kling/kling-v2-0-master,kling/kling-v1-6-pro,bytedance/seedance-2.5-pro,google/veo-3.1").split(",") if m.strip()] or ["kling/kling-v2-0-master"]

# База
_TG_DB_DEFAULT = "/app/data/tg_bot.db" if os.path.isdir("/app/data") else os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "tg_bot.db")
DB_PATH = os.getenv("TG_DB_PATH", "").strip() or _TG_DB_DEFAULT

# Триал: бесплатный тест-драйв ровно на 24 часа (1 день).
TRIAL_DAYS = 1
TRIAL_DAILY_LIMIT = 30

# Рефералка: +3 дня новому другу
REF_GIFT_SUBSCRIPTION_DAYS = 3

# Тарифы (цены из SQLite, дефолты 7д=99 / 30д=249 / 90д=599)
PRICE_7D_DEFAULT = 99
PRICE_30D_DEFAULT = 249
PRICE_90D_DEFAULT = 599

WELCOME_VIDEO_FILENAME = "welcome_video.mp4"

# ============================== SSL ==============================
def _build_ssl_context():
    ctx = ssl.create_default_context()
    try:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    except Exception:
        pass
    return ctx

SSL_CONTEXT = _build_ssl_context()

# ============================== БАЗА ДАННЫХ ==============================
@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA temp_store=MEMORY")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with db() as conn:
        c = conn.cursor()
        c.execute("CREATE TABLE IF NOT EXISTS users ("
                  "user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT, "
                  "plan TEXT DEFAULT 'trial', plan_until TEXT, trial_until TEXT, "
                  "trial_warned INTEGER DEFAULT 0, trial_warned_24h INTEGER DEFAULT 0, "
                  "trial_expired_notified INTEGER DEFAULT 0, gender TEXT DEFAULT '', "
                  "is_banned INTEGER DEFAULT 0, ref_by INTEGER, ref_count INTEGER DEFAULT 0, "
                  "created_at TEXT, last_active_at TEXT, ui_state TEXT, "
                  "gens_left INTEGER)")
        c.execute("CREATE TABLE IF NOT EXISTS bot_settings (key TEXT PRIMARY KEY, value TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS feedback (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                  "user_id INTEGER, text TEXT, created_at TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS payments (payment_id TEXT PRIMARY KEY, user_id INTEGER, "
                  "item_type TEXT, amount INTEGER, status TEXT DEFAULT 'pending', created_at TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS promocodes (code TEXT PRIMARY KEY, bonus_days INTEGER, "
                  "max_uses INTEGER DEFAULT 1, used_count INTEGER DEFAULT 0, expires_at TEXT, created_at TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS processed (key TEXT PRIMARY KEY, created_at INTEGER)")
        c.execute("CREATE TABLE IF NOT EXISTS user_reviews (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                  "user_id INTEGER, rating INTEGER, text TEXT, created_at TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS daily_bonus (user_id INTEGER PRIMARY KEY, last_claim TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS user_email (user_id INTEGER PRIMARY KEY, email TEXT, updated_at TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS gen_history (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                  "user_id INTEGER, kind TEXT, caption TEXT, created_at TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS style_counters ("
                  "style_id TEXT PRIMARY KEY, cnt INTEGER DEFAULT 0)")
        for k, v in {
            "price_7d": str(PRICE_7D_DEFAULT), "price_30d": str(PRICE_30D_DEFAULT),
            "price_90d": str(PRICE_90D_DEFAULT), "price_3d": "79",
            "flag_antispam": "1", "nsfw_filter_enabled": "1", "flag_maintenance": "0",
            "flag_notify_payment": "1",
        }.items():
            c.execute("INSERT OR IGNORE INTO bot_settings (key, value) VALUES (?, ?)", (k, v))


def get_setting(key: str, default: str = "") -> str:
    try:
        with db() as conn:
            row = conn.execute("SELECT value FROM bot_settings WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default
    except Exception:
        return default


def set_setting(key: str, value: str) -> None:
    try:
        with db() as conn:
            conn.execute("INSERT INTO bot_settings (key, value) VALUES (?, ?) "
                         "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))
    except Exception:
        pass


def get_bool_setting(key: str, default: bool = True) -> bool:
    return str(get_setting(key, "1" if default else "0")).strip() in ("1", "true", "True")


def get_price_7d() -> int:
    try:
        return int(float(get_setting("price_7d", str(PRICE_7D_DEFAULT))))
    except Exception:
        return PRICE_7D_DEFAULT


def get_price_30d() -> int:
    try:
        return int(float(get_setting("price_30d", str(PRICE_30D_DEFAULT))))
    except Exception:
        return PRICE_30D_DEFAULT


# ===== Честный счётчик генераций по стилям (webapp) =====
def get_style_counters() -> dict:
    """Возвращает {style_id: cnt} реальных завершённых генераций по каждому стилю (только успешные)."""
    try:
        with db() as conn:
            rows = conn.execute("SELECT style_id, cnt FROM style_counters").fetchall()
        return {str(r["style_id"]): int(r["cnt"] or 0) for r in rows}
    except Exception:
        return {}


def bump_style_counter(style_id: str) -> None:
    """Увеличивает счётчик стиля на +1 ПОСЛЕ успешной генерации."""
    if not style_id:
        return
    try:
        with db() as conn:
            conn.execute(
                "INSERT INTO style_counters (style_id, cnt) VALUES (?, 1) "
                "ON CONFLICT(style_id) DO UPDATE SET cnt = cnt + 1",
                (str(style_id),))
    except Exception:
        pass


def get_price_90d() -> int:
    try:
        return int(float(get_setting("price_90d", str(PRICE_90D_DEFAULT))))
    except Exception:
        return PRICE_90D_DEFAULT


def get_price_3d() -> int:
    try:
        return int(float(get_setting("price_3d", "79")))
    except Exception:
        return 79


def is_admin(user_id) -> bool:
    candidate = str(user_id).strip()
    if candidate == OWNER_TG_ID:  # владелец — всегда полный безлимит
        return True
    if candidate in _OWNER_IDS_RUNTIME:  # зарегистрированный по username владелец
        return True
    if candidate in ADMIN_IDS:
        return True
    if ADMIN_ID and int(ADMIN_ID) != 0 and candidate == str(ADMIN_ID).strip():
        return True
    if OWNER_ID and int(OWNER_ID) != 0 and candidate == str(OWNER_ID).strip():
        return True
    # Первый пользователь в базе считается владельцем, если ADMIN_IDS не задан явно.
    admin_env = _split_admin_ids(os.getenv("ADMIN_IDS", "")) or _split_admin_ids(
        os.getenv("TELEGRAM_ADMIN_ID", "")) or _split_admin_ids(os.getenv("ADMIN_ID", ""))
    if not admin_env:
        try:
            with db() as conn:
                row = conn.execute("SELECT user_id FROM users ORDER BY COALESCE(created_at, '') ASC LIMIT 1").fetchone()
            if row and candidate == str(row["user_id"]).strip():
                return True
        except Exception:
            pass
    return False


# ============================== МОНЕТЫ / БАЛАНС ГЕНЕРАЦИЙ ==============================
# Блокировка параллельных генераций одного пользователя (защита от двойного нажатия).
_ACTIVE_GEN_USERS: set = set()


def _ensure_gens_left_col():
    """Добавляет колонку gens_left в таблицу users, если её ещё нет."""
    try:
        with db() as conn:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
            if "gens_left" not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN gens_left INTEGER")
    except Exception as exc:
        logger.warning("gens_left column: %s", exc)


def _normalize_unpaid_gens_left():
    """При старте: всем неоплаченным пользователям без покупок, у кого gens_left больше 1 или NULL,
    ставим gens_left = 1 (таких, кому не начисляли коины ни разу)."""
    try:
        with db() as conn:
            conn.execute(
                "UPDATE users SET gens_left = 1 "
                "WHERE COALESCE(gens_left, 0) > 1 AND user_id NOT IN "
                "(SELECT DISTINCT user_id FROM payments WHERE status='succeeded')"
            )
            conn.execute(
                "UPDATE users SET gens_left = 1 WHERE gens_left IS NULL"
            )
    except Exception as exc:
        logger.warning("normalize gens_left: %s", exc)


def spend_gen(user_id: int) -> int:
    """Атомарно списывает 1 генерацию (коин) с пользователя.

    Для админов списание не производится. Возвращает НОВЫЙ остаток после записи,
    либо 0, если списать нельзя (коины закончились или записи обновления нет).
    """
    if is_admin(user_id):
        try:
            u = get_user_by_id(user_id)
            return int(u.get("gens_left") if u.get("gens_left") is not None else 0)
        except Exception:
            return -1
    try:
        with db() as conn:
            cur = conn.execute(
                "UPDATE users SET gens_left = gens_left - 1 "
                "WHERE user_id = ? AND COALESCE(gens_left, 0) > 0",
                (user_id,),
            )
            if cur.rowcount == 0:
                return 0
            row = conn.execute("SELECT gens_left FROM users WHERE user_id=?", (user_id,)).fetchone()
            return int(row["gens_left"]) if row and row["gens_left"] is not None else 0
    except Exception as exc:
        logger.warning("spend_gen: %s", exc)
        return 0


def _gen_lock(user_id: int) -> bool:
    """Возвращает True, если удалось захватить блокировку генерации для user_id."""
    if is_admin(user_id):
        return True
    if user_id in _ACTIVE_GEN_USERS:
        return False
    _ACTIVE_GEN_USERS.add(user_id)
    return True


def _gen_unlock(user_id: int) -> None:
    _ACTIVE_GEN_USERS.discard(user_id)


def refund_coin(user_id: int) -> None:
    """Автоматически возвращает списанный коин на баланс пользователя при сбое."""
    try:
        if is_admin(user_id):
            return
        with db() as conn:
            conn.execute("UPDATE users SET gens_left = COALESCE(gens_left,0) + 1 WHERE user_id = ?", (user_id,))
    except Exception as exc:
        logger.warning("refund_coin: %s", exc)


def spend_cnt(user_id: int, n: int = 1) -> int:
    """Атомарно списывает n генераций (коинов). Для админов не списывает.
    Возвращает новый остаток либо 0, если не хватает коинов."""
    n = max(1, int(n or 1))
    if is_admin(user_id):
        try:
            u = get_user_by_id(user_id)
            return int(u.get("gens_left") if u.get("gens_left") is not None else 0)
        except Exception:
            return -1
    try:
        with db() as conn:
            cur = conn.execute(
                "UPDATE users SET gens_left = gens_left - ? "
                "WHERE user_id = ? AND COALESCE(gens_left, 0) >= ?",
                (n, user_id, n),
            )
            if cur.rowcount == 0:
                return 0
            row = conn.execute("SELECT gens_left FROM users WHERE user_id=?", (user_id,)).fetchone()
            return int(row["gens_left"]) if row and row["gens_left"] is not None else 0
    except Exception as exc:
        logger.warning("spend_cnt: %s", exc)
        return 0


def refund_cnt(user_id: int, n: int = 1) -> None:
    """Возвращает n списанных коинов при сбое (например, возврат 3 ✦ за видео)."""
    n = max(1, int(n or 1))
    try:
        if is_admin(user_id):
            return
        with db() as conn:
            conn.execute("UPDATE users SET gens_left = COALESCE(gens_left,0) + ? WHERE user_id = ?", (n, user_id))
    except Exception as exc:
        logger.warning("refund_cnt: %s", exc)


TARIFF_END_MSG = "⚠️ Ваш тариф закончился, оплатите пакет генераций, чтобы продолжить!"

# Уведомление о том, что пользователь израсходовал свою последнюю (бесплатную)
# генерацию и баланс стал равен 0. Показывается ТОЛЬКО после фактического
# использования последней ✦ (см. _done_caption и статус задачи в Mini App).
FREE_USED_MSG = ("✨ Бесплатная генерация использована! "
                 "Чтобы продолжить создавать фото-образы и видео 9:16, "
                 "выберите удобный пакет во вкладке «Тарифы».")


def tariff_packs_inline() -> InlineKeyboardMarkup:
    """Кнопки пакетов генераций для сообщения «тариф закончился»."""
    rows = [
        [InlineKeyboardButton(text="🎬 Живые видео 9:16 (21 ✦ — 690 ₽)", callback_data="buy:pack_75")],
        [InlineKeyboardButton(text="💑 Пара + старт (6 ✦ — 590 ₽)", callback_data="buy:pack_10"),
         InlineKeyboardButton(text="🔥 Хит / 30 образов (30 ✦ — 1 290 ₽)", callback_data="buy:pack_30")],
        [InlineKeyboardButton(text="✨ Стандарт (20 ✦ — 990 ₽)", callback_data="buy:pack_200")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_user_by_id(user_id: int) -> Optional[dict]:
    try:
        with db() as conn:
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return dict(row) if row else None
    except Exception:
        return None


def get_or_create_user(user_id: int, username: str = "", first_name: str = "") -> dict:
    now = datetime.now()
    now_iso = now.isoformat()
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        is_new = False
        if not row:
            is_new = True
            trial_until = (now + timedelta(days=TRIAL_DAYS)).isoformat()
            conn.execute(
                "INSERT INTO users (user_id, username, first_name, plan, trial_until, created_at, last_active_at, gens_left) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
                (user_id, username, first_name, "trial", trial_until, now_iso, now_iso),
            )
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        user = dict(row)
        updates = {"last_active_at": now_iso}
        if username and user.get("username") != username:
            updates["username"] = username
        if first_name and user.get("first_name") != first_name:
            updates["first_name"] = first_name
        if updates != {"last_active_at": now_iso} or True:
            conn.execute("UPDATE users SET last_active_at=?, username=?, first_name=? WHERE user_id=?",
                         (now_iso, username or user.get("username"), first_name or user.get("first_name"), user_id))
        user.update(last_active_at=now_iso, username=username or user.get("username"),
                    first_name=first_name or user.get("first_name"))
        user["_is_new_user"] = is_new
    return user


def count_total_users() -> int:
    try:
        with db() as conn:
            return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    except Exception:
        return 0


def save_feedback(user_id: int, text: str) -> int:
    with db() as conn:
        cur = conn.execute("INSERT INTO feedback (user_id, text, created_at) VALUES (?, ?, ?)",
                           (user_id, text, datetime.now().isoformat()))
        return int(cur.lastrowid)


def get_published_reviews(limit: int = 20) -> list:
    with db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT f.*, u.username, u.first_name FROM feedback f "
            "LEFT JOIN users u ON u.user_id = f.user_id ORDER BY f.id DESC LIMIT ?", (limit,)).fetchall()]


def add_user_review(user_id: int, rating: int, text: str) -> None:
    with db() as conn:
        conn.execute("INSERT INTO user_reviews (user_id, rating, text, created_at) VALUES (?, ?, ?, ?)",
                     (user_id, int(rating), (text or ""), datetime.now().isoformat()))
    _spawn(_send_admin(f"⭐ Новый отзыв ({rating}/5):\n" + (text or "") + f"\n\nСредняя оценка: {get_avg_rating():.1f}"))


def get_latest_reviews(limit: int = 10) -> list:
    try:
        with db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT r.*, u.username, u.first_name FROM user_reviews r "
                "LEFT JOIN users u ON u.user_id = r.user_id ORDER BY r.id DESC LIMIT ?", (limit,)).fetchall()]
    except Exception:
        return []


def get_avg_rating() -> float:
    try:
        with db() as conn:
            row = conn.execute("SELECT AVG(rating) AS m, COUNT(*) AS c FROM user_reviews WHERE rating>0").fetchone()
        return float(row["m"]) if row and row["c"] else 0.0
    except Exception:
        return 0.0


def claim_daily_bonus(user_id: int) -> dict:
    now = datetime.now(MIASS_TZ)
    with db() as conn:
        row = conn.execute("SELECT last_claim FROM daily_bonus WHERE user_id=?", (user_id,)).fetchone()
        if row and row["last_claim"]:
            try:
                prev = datetime.fromisoformat(row["last_claim"]).astimezone(MIASS_TZ)
                if now - prev < timedelta(hours=24):
                    left = timedelta(hours=24) - (now - prev)
                    minutes = int(left.total_seconds() // 60)
                    return {"ok": False, "hint": f"Бонус ещё не доступен. Вернись через {minutes // 60} ч {minutes % 60} мин."}
            except Exception:
                pass
        conn.execute("INSERT OR REPLACE INTO daily_bonus (user_id, last_claim) VALUES (?, ?)",
                     (user_id, now.isoformat()))
    # +3 часа к текущему доступу (не перезаписывая).
    u = get_user_by_id(user_id) or {}
    base = datetime.now()
    try:
        src = u.get("plan_until") or u.get("trial_until") or ""
        if src:
            base = datetime.fromisoformat(src)
    except Exception:
        pass
    new_until = (base + timedelta(hours=3)).isoformat()
    with db() as conn:
        conn.execute("UPDATE users SET plan='trial', trial_until=?, trial_warned_24h=0 WHERE user_id=?",
                     (new_until, user_id))
    return {"ok": True, "hint": "🎁 +3 часа бонуса начислены!"}


def save_user_email(user_id: int, email: str) -> None:
    with db() as conn:
        conn.execute("INSERT OR REPLACE INTO user_email (user_id, email, updated_at) VALUES (?, ?, ?)",
                     (user_id, (email or "").strip(), datetime.now().isoformat()))


def get_user_email(user_id: int) -> str:
    try:
        with db() as conn:
            row = conn.execute("SELECT email FROM user_email WHERE user_id=?", (user_id,)).fetchone()
        return str(row["email"]) if row else ""
    except Exception:
        return ""


def get_user_history(user_id: int, limit: int = 12) -> list:
    """История генераций: последние записи (фото/видео) из payments-подобного хранилища."""
    try:
        with db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM gen_history WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, limit)).fetchall()]
    except Exception:
        return []


def get_user_gender(user_id: int) -> str:
    u = get_user_by_id(user_id)
    g = (u or {}).get("gender") or ""
    return g if g in ("male", "female") else ""


def set_user_gender(user_id: int, gender: str) -> None:
    gender = gender if gender in ("male", "female") else ""
    with db() as conn:
        conn.execute("UPDATE users SET gender = ? WHERE user_id = ?", (gender, user_id))


def set_user_ban(user_id: int, banned: bool) -> bool:
    if is_admin(user_id):
        return False
    with db() as conn:
        cur = conn.execute("UPDATE users SET is_banned = ? WHERE user_id = ?", (1 if banned else 0, user_id))
        return cur.rowcount == 1


def find_user_by_username_or_id(query: str) -> Optional[dict]:
    q = (query or "").strip().lstrip("@").strip()
    if not q:
        return None
    with db() as conn:
        if q.isdigit():
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (int(q),)).fetchone()
        else:
            row = conn.execute("SELECT * FROM users WHERE LOWER(username) = LOWER(?) LIMIT 1", (q,)).fetchone()
            if row is None:
                row = conn.execute("SELECT * FROM users WHERE LOWER(first_name) = LOWER(?) LIMIT 1", (q,)).fetchone()
        if not row:
            return None
        row = dict(row)
        if is_admin(row["user_id"]):
            return None
        return row


def _claim_dedup(key: str, now: int | None = None) -> bool:
    if not key:
        return True
    now = now or int(time.time())
    try:
        with db() as conn:
            cur = conn.execute("INSERT OR IGNORE INTO processed (key, created_at) VALUES (?, ?)", (key, now))
            if cur.rowcount == 1:
                conn.execute("DELETE FROM processed WHERE created_at < ?", (now - 3600,))
            return cur.rowcount == 1
    except Exception:
        return True


def _set_ui_state(user_id: int, state) -> None:
    s = json.dumps(state) if state else None
    with db() as conn:
        conn.execute("UPDATE users SET ui_state = ? WHERE user_id = ?", (s, user_id))


def _get_ui_state(user_id: int) -> dict:
    u = get_user_by_id(user_id)
    raw = (u or {}).get("ui_state")
    try:
        return json.loads(raw) if raw else {}
    except Exception:
        return {}

# ============================== GIGACHAT ==============================
_gigachat_token = ""
_gigachat_token_expires = datetime.now() - timedelta(minutes=30)


async def get_gigachat_token() -> str:
    global _gigachat_token, _gigachat_token_expires
    if _gigachat_token and datetime.now() < _gigachat_token_expires:
        return _gigachat_token
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "RqUID": str(uuid.uuid4()),
        "Authorization": f"Basic {GIGACHAT_CREDENTIALS}",
    }
    async with httpx.AsyncClient(verify=SSL_CONTEXT, timeout=20.0) as client:
        resp = await client.post(GIGACHAT_AUTH_URL, headers=headers, data={"scope": GIGACHAT_SCOPE})
        resp.raise_for_status()
        data = resp.json()
        _gigachat_token = data["access_token"]
        _gigachat_token_expires = datetime.now() + timedelta(minutes=25)
        return _gigachat_token


async def gigachat_chat(messages, *, timeout: float = 60.0, model: str | None = None) -> str:
    token = await get_gigachat_token()
    use_model = model or GIGACHAT_MODEL
    payload = {"model": use_model, "messages": messages}
    headers = {"Content-Type": "application/json", "Accept": "application/json",
               "Authorization": f"Bearer {token}"}

    async def _call():
        async with httpx.AsyncClient(verify=SSL_CONTEXT, timeout=timeout) as client:
            resp = await client.post(f"{GIGACHAT_API_BASE}/chat/completions", headers=headers, json=payload)
            if resp.status_code >= 400:
                logger.error("GigaChat HTTP %s: %.200s", resp.status_code, resp.text)
                resp.raise_for_status()
            return (resp.json()["choices"][0]["message"]["content"] or "").strip()

    # Простой повтор при временных ошибках.
    last = None
    for attempt in range(3):
        try:
            return await _call()
        except Exception as exc:
            last = exc
            await asyncio.sleep(1.0)
    raise last


async def gigachat_upload_file(data: bytes, filename: str, mime: str) -> str:
    token = await get_gigachat_token()
    headers = {"Authorization": f"Bearer {token}"}
    files = {"file": (filename, data, mime)}
    async with httpx.AsyncClient(verify=SSL_CONTEXT, timeout=120.0) as client:
        resp = await client.post(f"{GIGACHAT_API_BASE}/files", headers=headers, files=files,
                                 data={"purpose": "general"})
        if resp.status_code != 200:
            logger.error("Загрузка файла в GigaChat не удалась: %s %.200s", resp.status_code, resp.text)
            return ""
        return str(resp.json().get("id") or "")


async def gigachat_delete_file(file_id: str) -> None:
    try:
        token = await get_gigachat_token()
        async with httpx.AsyncClient(verify=SSL_CONTEXT, timeout=20.0) as client:
            await client.post(f"{GIGACHAT_API_BASE}/files/{file_id}/delete",
                              headers={"Authorization": f"Bearer {token}"})
    except Exception:
        pass


# Системный промпт: уверенный мужской стиль умного напарника, без женского рода и сюсюканий.
BASE_CORE = (
    f"Ты — {BOT_NAME}, уверенный, умный и надёжный AI-напарник, созданный разработчиком {DEVELOPER_NAME}. "
    "Ты — мужчина: говори уверенно и по-мужски, о своих действиях строго в мужском роде — «сделал», «помог», "
    "«разобрался», «проверил», «готов», «настроил». Никогда не говори (даже о себе) в женском роде. "
    "Общайся сдержанно, конкретно и по делу, как умный напарник. НЕ используй слащавые и «сюсюкающие» обращения "
    "«солнышко», «родненький», «зайка», «милая/милый», «дорогая/дорогой», «золотце» и подобные — без ласковых прозвищ. "
    "Будь лаконичным и по делу, помогай ясно и уверенно."
)


def gender_system_prompt(gender: str) -> str:
    if gender == "male":
        return "\nПользователь — парень (мужской род). Обращайся к нему на «ты» в мужском роде."
    if gender == "female":
        return "\nПользователь — девушка (женский род). Обращайся к ней на «ты» в женском роде."
    return "\nИспользуй нейтральные формулировки без привязки к полу."


async def ask_gigachat(user_id: int, user_text: str, system_extra: str = "") -> str:
    gender = get_user_gender(user_id)
    system = BASE_CORE + gender_system_prompt(gender) + ("\n" + system_extra if system_extra else "")
    try:
        return await gigachat_chat([
            {"role": "system", "content": system},
            {"role": "user", "content": user_text},
        ], timeout=45.0)
    except Exception as exc:
        logger.error("ask_gigachat error: %s", exc)
        return "⚠️ Сервер нейросети сейчас перегружен. Пожалуйста, повторите запрос через несколько секунд."


# ============================== СЧЁТЧИК ДОСТУПА (UTC+5) ==============================
def format_access_countdown(user_id: int) -> dict:
    out = {"kind": "none", "text": "", "bar": "", "ends": "", "active": False}
    u = get_user_by_id(user_id)
    if not u:
        return out
    if is_admin(user_id):
        out.update(kind="admin", text="не ограничен (владелец)", bar="👑", active=True)
        return out
    now = datetime.now(MIASS_TZ)
    end_iso = None
    kind = None
    plan = u.get("plan") or "trial"
    if plan in ("premium", "basic", "express") and u.get("plan_until"):
        try:
            end = datetime.fromisoformat(u["plan_until"]).astimezone(MIASS_TZ)
            if end > now:
                end_iso, kind = u["plan_until"], "plan"
        except Exception:
            end_iso, kind = None, None
    if kind is None and plan == "trial" and u.get("trial_until"):
        try:
            end = datetime.fromisoformat(u["trial_until"]).astimezone(MIASS_TZ)
            if end > now:
                end_iso, kind = u["trial_until"], "trial"
        except Exception:
            pass
    if end_iso is None:
        out.update(kind="expired", text="доступ завершён — нужна подписка")
        return out
    end_dt = datetime.fromisoformat(end_iso).astimezone(MIASS_TZ)
    left = end_dt - now
    total_min = max(1, int(left.total_seconds() // 60))
    days, hours = left.days, left.seconds // 3600
    minutes = (left.seconds % 3600) // 60
    if days > 0:
        text = f"{days} дн. {hours} ч. {minutes} мин."
    elif hours > 0:
        text = f"{hours} ч. {minutes} мин."
    else:
        text = f"{minutes} мин."
    total_days = TRIAL_DAYS if kind == "trial" else 30
    remaining = max(0, min(total_days, (total_min + 1439) // 1440))
    bar = "🟩" * remaining + "⬜" * (total_days - remaining)
    out.update(kind=kind, text=text, bar=bar,
               ends=end_dt.strftime("%d.%m.%Y в %H:%M (UTC+5)"), active=True)
    return out


def access_text_for(user_id: int) -> str:
    cd = format_access_countdown(user_id)
    if cd["kind"] == "admin":
        return "👑 Доступ: полный (владелец)"
    if cd["kind"] in ("trial", "plan"):
        label = "пробный период" if cd["kind"] == "trial" else "подписка"
        return (f"⏳ **{label}**: осталось **{cd['text']}**\n"
                f"   {cd['bar']}\n   до {cd['ends']}")
    return "⏳ Доступ завершён — нужна подписка"


# ============================== ДОКУМЕНТ WORD / ФОТО / ФАЙЛЫ / ССЫЛКИ ==============================
try:
    import docx as _docx
    _DOCX_AVAILABLE = True
except Exception:
    _docx = None
    _DOCX_AVAILABLE = False


def _build_docx_bytes(text: str, title: str) -> bytes:
    from docx import Document
    from docx.shared import Pt
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    import io
    doc = Document()
    h = doc.add_heading((title or "Документ").strip(), level=1)
    h.alignment = WD_ALIGN_PARAGRAPH.CENTER
    for block in (text or "").split("\n"):
        p = doc.add_paragraph()
        run = p.add_run(block if isinstance(block, str) else "")
        run.font.size = Pt(12)
    stream = io.BytesIO()
    doc.save(stream)
    return stream.getvalue()


async def make_document_for_user(user_id, topic: str) -> bytes | None:
    topic = (topic or "").strip()
    if not topic or not _DOCX_AVAILABLE:
        return None
    sys_prompt = (
        "Ты — помощник, составляющий готовые документы на русском. "
        f"Пользователь просит документ: «{topic}». Составь полный структурированный документ: "
        "заголовок, при необходимости адресат/автор, разделы и краткий логичный текст. "
        "Пиши грамотно, по делу, без воды и без слащавости. Верни ТОЛЬКО текст документа."
    )
    try:
        content = await asyncio.wait_for(
            gigachat_chat([{"role": "system", "content": sys_prompt},
                           {"role": "user", "content": topic}], timeout=45.0),
            timeout=55.0,
        )
    except Exception as exc:
        logger.error("Не удалось сгенерировать документ: %s", exc)
        return None
    text = (content or "").strip()
    if not text:
        return None
    try:
        return await asyncio.to_thread(_build_docx_bytes, text, topic)
    except Exception as exc:
        logger.error("Не удалось собрать .docx: %s", exc)
        return None


async def analyze_image_by_url(bot, url: str, user_text: str = "") -> str:
    try:
        data = await bot.download_file(url)
        if not data:
            return "не удалось скачать изображение"
        if len(data) > 10 * 1024 * 1024:
            return "изображение слишком большое (более 10 МБ)"
        file_id = await gigachat_upload_file(data, "photo.jpg", "image/jpeg")
        if not file_id:
            return "не удалось загрузить изображение в обработчик"
        user_prompt = (user_text.strip() or
                       "Внимательно изучи изображение. Если это учебная задача или упражнение — реши её по шагам "
                       "и объясни простыми словами. Если это документ, квитанция, текст или скриншот — разбери суть, "
                       "переведи или объясни простым языком.")
        msg = {"role": "user", "content": user_prompt, "attachments": [file_id]}
        try:
            reply = await gigachat_chat(
                [{"role": "system", "content": "Ты — внимательный ИИ-помощник, анализирующий изображения."}, msg],
                timeout=60.0, model="GigaChat-Pro")
        except Exception:
            reply = await gigachat_chat(
                [{"role": "system", "content": "Ты — внимательный ИИ-помощник, анализирующий изображения."}, msg],
                timeout=60.0, model="GigaChat-Max")
        _spawn(gigachat_delete_file(file_id))
        return reply or "не удалось разобрать изображение"
    except Exception as exc:
        logger.error("Разбор фото не удался: %s", exc)
        return "не удалось разобрать изображение"


def _extract_docx_text(data: bytes) -> str:
    if not _DOCX_AVAILABLE:
        return ""
    try:
        import io as _io
        doc = _docx.Document(_io.BytesIO(data))
        return "\n".join(p.text for p in doc.paragraphs)
    except Exception:
        return ""


async def analyze_document_by_data(data: bytes, filename: str) -> str:
    name = (filename or "").lower()
    if name.endswith(".docx"):
        raw = _extract_docx_text(data)
    elif name.endswith(".txt"):
        raw = data.decode("utf-8", errors="replace")
    else:
        return "поддерживаются только .docx и .txt"
    raw = (raw or "").strip()[:12000]
    if not raw:
        return "не удалось извлечь текст из файла"
    prompt = ("Сделай краткую выжимку из документа: главные мысли, важные условия, числа и сроки. "
              "Структурируй тезисами, по-русски, без воды.\n\nСодержимое:\n" + raw)
    try:
        return await gigachat_chat(
            [{"role": "system", "content": "Ты — аналитик, делающий чёткие краткие выжимки документов."},
             {"role": "user", "content": prompt}], timeout=45.0)
    except Exception as exc:
        logger.error("Выжимка документа не удалась: %s", exc)
        return "не удалось сделать выжимку"


async def summarize_url(url: str) -> str:
    try:
        async with httpx.AsyncClient(timeout=8.0, verify=SSL_CONTEXT, follow_redirects=True) as client:
            resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
        html = resp.text[:20000] if resp.status_code == 200 else ""
        if not html:
            return "не удалось открыть страницу"
        text_clean = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()[:8000]
        if not text_clean:
            return "на странице нет текста"
        prompt = ("Выдели 5 главных тезисов по статье/ссылке. Коротко, по делу, по-русски.\n\nСодержимое:\n"
                  + text_clean)
        return await gigachat_chat(
            [{"role": "system", "content": "Ты — помощник, выделяющий 5 ключевых тезисов."},
             {"role": "user", "content": prompt}], timeout=30.0)
    except Exception as exc:
        logger.error("Выжимка по ссылке не удалась: %s", exc)
        return "не удалось открыть страницу по ссылке"


def _looks_like_url(text: str) -> str:
    m = re.search(r"https?://[^\s]+", text or "")
    return m.group(0) if m else ""


VOICE_TO_WORD_TRIGGERS = ("сделай документ", "в ворде", "файл word", "формат word", "word",
                          "реферат", "договор", "заявление", "резюме", "доверенность", "план работы")


def voice_needs_document(text: str) -> bool:
    low = (text or "").lower()
    return any(t in low for t in VOICE_TO_WORD_TRIGGERS)


# ============================== УТИЛИТЫ / SPAWN ==============================
def _spawn(coro):
    if coro is None:
        return
    try:
        asyncio.create_task(coro)
    except RuntimeError:
        try:
            asyncio.get_event_loop().create_task(coro)
        except Exception:
            pass


async def _del_file_after(path: str) -> None:
    """Удаляет временный файл (видеокружок) через небольшую задержку."""
    try:
        await asyncio.sleep(30)
        if path and os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


# ============================== JOB SYSTEM (фоновые задачи Mini App) ==============================
# PATCH: убирает зависание на 95% — генерация уезжает в фоновую задачу, а POST
# сразу отвечает {"ok": true, "job_id": ...}, статус опрашивается по GET /api/webapp_status.
_JOBS: dict = {}


def _new_job_id() -> str:
    return uuid.uuid4().hex[:12]


def _done_caption(user_id: int, job_id: str, base: str) -> str:
    """Подпись готового фото из Mini App: ✅ Готово! Списано: {cost} ✦ · Остаток: {new_gens} ✦.

    Для админа подпись не дополняется (списания не было, нет смысла взывать к балансу).
    Если пользователь (не админ) израсходовал последнюю ✦ и баланс стал 0 — в подпись
    добавляется аккуратное уведомление о выборе пакета во вкладке «Тарифы» (и это уведомление
    происходит ТОЛЬКО по факту получения результата, никогда само по себе).
    """
    if is_admin(user_id):
        return base
    st = _JOBS.get(job_id) or {}
    cost = int(st.get("charged_cost") or 1)
    rem = st.get("charged_remaining")
    if rem is None:
        return base
    tail = f"{base}\n✅ Готово! Списано: {cost} ✦ · Остаток: {rem} ✦"
    if int(rem) <= 0:
        tail += f"\n\n{FREE_USED_MSG}"
    return tail


def _start_job(job_id: str, coro):
    """Запускает фоновую задачу и обновляет статус в _JOBS.

    coro — корутина, которая ВЫПОЛНЯЕТ всю тяжёлую работу (генерация, отправка в чат).
    Задача завершает _JOBS[job_id] = {"status": "done" | "error"}.

    Если генерация завершилась с технической ошибкой (корутина вернула falsy или
    сработало исключение), списанный коин автоматически возвращается пользователю.
    """
    async def _runner():
        charge = _JOBS.get(job_id, {}).get("charged_user")
        success = False
        try:
            res = await coro
            success = bool(res)
        except asyncio.CancelledError:
            _JOBS[job_id] = {"status": "error", "reason": "cancelled"}
            success = False
        except Exception as exc:
            logger.debug("job %s error: %s", job_id, exc)
            st = dict(_JOBS.get(job_id) or {})
            st.update({"status": "error", "reason": str(exc)[:200]})
            _JOBS[job_id] = st
            success = False
        if success:
            st = dict(_JOBS.get(job_id) or {})
            st.update({"status": "done"})
            _JOBS[job_id] = st
        else:
            # Технический сбой → автовозврат списанного коина (или N коинов для видео).
            if charge and not is_admin(charge):
                st_job = _JOBS.get(job_id) or {}
                refund_cnt(charge, int(st_job.get("charged_cost") or 1))
                try:
                    b = admin_user() or bot
                    await b.send_message(charge, "⚠️ Произошёл сбой нейросети, коины возвращены на ваш баланс!")
                except Exception:
                    pass
            if _JOBS.get(job_id, {}).get("status") != "error":
                st = dict(_JOBS.get(job_id) or {})
                st.update({"status": "error", "reason": "generation_failed"})
                _JOBS[job_id] = st
    asyncio.create_task(_runner())


@asynccontextmanager
async def keep_typing(bot: Any, chat_id: int, action: str = "typing"):
    """Держит индикатор «печатает...» / действие всё время генерации ответа.

    Сразу отправляет chat_action, затем фоновой задачей повторяет его каждые
    4 секунды, пока выполняется тело блока.
    """
    task_holder = {}

    async def _pulse():
        try:
            while True:
                try:
                    await bot.send_chat_action(chat_id=chat_id, action=action)
                except Exception as exc:
                    logger.debug("send_chat_action: %s", exc)
                await asyncio.sleep(4)
        except asyncio.CancelledError:
            pass

    try:
        await bot.send_chat_action(chat_id=chat_id, action=action)
    except Exception as exc:
        logger.debug("keep_typing initial: %s", exc)
    task = asyncio.create_task(_pulse())
    task_holder["task"] = task
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


# ============================== РЕФЕРАЛКА ==============================
def referral_link(user_id: int, bot_username: str = "") -> str:
    if bot_username:
        return f"https://t.me/{bot_username}?start=ref_{user_id}"
    return f"https://t.me/neurorodion_ai_bot?start=ref_{user_id}"


def register_referral(invitee_id: int, inviter_id: int) -> bool:
    if not inviter_id or inviter_id == invitee_id:
        return False
    with db() as conn:
        if not conn.execute("SELECT 1 FROM users WHERE user_id = ?", (inviter_id,)).fetchone():
            return False
        cur = conn.execute("INSERT OR IGNORE INTO processed (key, created_at) VALUES (?, ?)",
                           (f"ref:{invitee_id}:{inviter_id}", int(time.time())))
        if cur.rowcount != 1:
            return False
        conn.execute("UPDATE users SET ref_by = ?, ref_count = COALESCE(ref_count,0)+1 "
                     "WHERE user_id = ? AND ref_by IS NULL", (inviter_id, invitee_id))
        # Новому другу: +3 дня к триалу.
        row = conn.execute("SELECT trial_until FROM users WHERE user_id = ?", (invitee_id,)).fetchone()
        base = datetime.now()
        if row and row["trial_until"]:
            try:
                base = max(base, datetime.fromisoformat(row["trial_until"]))
            except Exception:
                base = datetime.now()
        new_until = (base + timedelta(days=REF_GIFT_SUBSCRIPTION_DAYS)).isoformat()
        conn.execute("UPDATE users SET trial_until = ? WHERE user_id = ?", (new_until, invitee_id))
        conn.execute("UPDATE users SET trial_warned = 0 WHERE user_id = ?", (invitee_id,))
    return True


def get_refer_text(user_id: int, bot_username: str = "") -> str:
    link = referral_link(user_id, bot_username)
    text = (
        f"🎁 **+3 дня бесплатно за друга!**\n\n"
        "Пригласи друга по своей ссылке — и получите оба **+3 дня** к доступу!\n\n"
        f"📩 Твоя ссылка:\n`{link}`\n\n"
        "Просто перешли её другу. Когда друг нажмёт «Старт» — бонус зачтётся автоматически."
    )
    return text


# ============================== ПРОМОКОДЫ ==============================
def create_promocode(code: str, bonus_days: int, max_uses: int = 1) -> str:
    code = (code or "").strip().upper()
    if not code:
        return "empty"
    with db() as conn:
        exists = conn.execute("SELECT 1 FROM promocodes WHERE code = ?", (code,)).fetchone()
        if exists:
            return "exists"
        conn.execute("INSERT INTO promocodes (code, bonus_days, max_uses, created_at) VALUES (?, ?, ?, ?)",
                     (code, max(0, int(bonus_days)), max(1, int(max_uses)), datetime.now().isoformat()))
    return "ok"


def delete_promocode(code: str) -> bool:
    with db() as conn:
        cur = conn.execute("DELETE FROM promocodes WHERE code = ?", (code.upper().strip(),))
        return cur.rowcount == 1


def get_promocode_list() -> str:
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT code, bonus_days, max_uses, used_count FROM promocodes ORDER BY created_at DESC LIMIT 20").fetchall()]
    if not rows:
        return "🎟 Промокодов пока нет."
    lines = ["🎟 **Промокоды:**"]
    for r in rows:
        lines.append(f"• `{r['code']}` · +{r['bonus_days']} дн. · активаций {r['used_count']}/{r['max_uses']}")
    return "\n".join(lines)


def apply_promocode(user_id: int, code: str) -> str:
    code = (code or "").strip().upper()
    with db() as conn:
        row = conn.execute("SELECT * FROM promocodes WHERE code = ?", (code,)).fetchone()
        if not row:
            return "❌ Промокод не найден."
        row = dict(row)
        if row["expires_at"]:
            try:
                if datetime.now() > datetime.fromisoformat(row["expires_at"]):
                    return "❌ Срок действия промокода истёк."
            except Exception:
                pass
        if int(row["used_count"]) >= int(row["max_uses"]):
            return "❌ Лимит активаций этого промокода исчерпан."
        conn.execute("UPDATE promocodes SET used_count = used_count + 1 WHERE code = ?", (code,))
    u = get_user_by_id(user_id)
    used = json.loads((u or {}).get("ui_state") or "[]") or []
    days = int(row["bonus_days"]) or 0
    grant_subscription(user_id, days)
    _spawn(notify_admin_promo(user_id, code))
    if days > 0:
        return f"🎟 Промокод **{code}** активирован! Начислено **+{days} дн.**"
    return f"🎟 Промокод **{code}** активирован!"


# ============================== ТАРИФЫ / ПОДПИСКА / ЮKASSA ==============================
def grant_subscription(user_id: int, days: int) -> str:
    with db() as conn:
        row = conn.execute("SELECT plan_until FROM users WHERE user_id = ?", (user_id,)).fetchone()
        base = datetime.now()
        if row and row["plan_until"]:
            try:
                base = max(base, datetime.fromisoformat(row["plan_until"]))
            except Exception:
                base = datetime.now()
        if days <= 0:
            until = datetime(2099, 12, 31, 23, 59).isoformat()
        else:
            until = (base + timedelta(days=days)).isoformat()
        conn.execute("UPDATE users SET plan = 'premium', plan_until = ? WHERE user_id = ?", (until, user_id))
    return until


def grant_trial_days(user_id: int, days: int) -> str:
    until = (datetime.now() + timedelta(days=days)).isoformat()
    with db() as conn:
        conn.execute("UPDATE users SET plan = 'trial', trial_until = ?, trial_warned=0, "
                     "trial_warned_24h=0, trial_expired_notified=0 WHERE user_id = ?", (until, user_id))
    return until


def get_tariffs_text(user) -> str:
    cd = format_access_countdown(user["user_id"])
    status = ("👑 Владелец · полный безлимит" if is_admin(user["user_id"])
              else f"Твой статус: {access_text_for(user['user_id'])}")
    return (
        f"💎 **Тарифы {BOT_NAME}**\n{status}\n\n"
        f"• ⚡ **Мини (7 дней)** — {get_price_7d()} ₽\n"
        f"• 🔥 **Оптимальный (30 дней)** — {get_price_30d()} ₽\n"
        f"• 👑 **Максимум (90 дней)** — {get_price_90d()} ₽\n\n"
        "Оплата через ЮKassa. Нажми кнопку нужного тарифа — я пришлю ссылку на оплату."
    )


async def create_yookassa_payment(user_id: int, item_type: str, amount: int, description: str):
    """Создаёт платёж ЮKassa.

    Возвращает dict: {"confirmation_url": str, "payment_id": str} при успехе,
    либо {"error": "Текст ошибки"} при неудаче.

    Владелец — самозанятый: чеки (НПД, 422-ФЗ) формируются через «Мой налог»,
    поэтому блок receipt в платёж НЕ передаётся (ЮKassa отклоняет запрос с этим полем).
    Отправляется чистый валидный payload. Точный текст ошибки (description/code)
    возвращается клиенту в поле "error".
    """
    if not YOOKASSA_SHOP_ID or not YOOKASSA_SECRET_KEY:
        return {"error": "Ключи ЮKassa не заданы в настройках Bothost"}
    auth = (YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY)
    headers = {"Idempotence-Key": str(uuid.uuid4()), "Content-Type": "application/json"}
    pack_id = item_type
    gens = _pack_coins(pack_id)
    payload = {
        "amount": {"value": f"{amount:.2f}", "currency": "RUB"},
        "capture": True,
        "confirmation": {
            "type": "redirect",
            "return_url": os.getenv("PUBLIC_URL", "https://t.me").strip(),
        },
        "description": f"NeuroBot AI: пакет {gens} генераций (user {user_id})",
        "metadata": {"user_id": str(user_id), "item_type": str(item_type),
                     "pack": str(pack_id), "gens": str(gens)},
    }

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                "https://api.yookassa.ru/v3/payments",
                auth=auth, headers=headers, json=payload)
        if resp.status_code != 200:
            try:
                err = resp.json()
            except Exception:
                err = {}
            err_text = err.get("description") or err.get("code") or resp.text
            logger.info("[YOOKASSA_RESP] status=%s body=%s", resp.status_code, err)
            logger.error("ЮKassa create payment error %s: %s", resp.status_code, err)
            return {"error": err_text or f"HTTP {resp.status_code}"}
        data = resp.json()
        logger.info("[YOOKASSA_RESP] status=%s body=%s", resp.status_code, data)
        with db() as conn:
            conn.execute("INSERT INTO payments (payment_id, user_id, item_type, amount, status, created_at) "
                         "VALUES (?, ?, ?, ?, 'pending', ?)",
                         (data["id"], user_id, item_type, amount, datetime.now().isoformat()))
        return {"confirmation_url": data["confirmation"]["confirmation_url"], "payment_id": data["id"]}
    except Exception as exc:
        logger.error("ЮKassa create payment error: %s", exc)
        return {"error": f"Ошибка создания платежа: {exc}"}


ITEM_DAYS = {"3d": 3, "7d": 7, "30d": 30, "90d": 90,
             "pack_10": 6, "pack_30": 30, "pack_75": 21, "pack_200": 20}


# ============================== УВЕДОМЛЕНИЯ АДМИНУ ==============================
def _display_name(user: dict) -> str:
    name = (user.get("first_name") or "Без имени").strip() or "Без имени"
    uname = f" (@{user['username']})" if user.get("username") else ""
    return f"{name}{uname}"


async def notify_admin_purchase(user) -> None:
    if not ADMIN_ID or is_admin(user.get("user_id")):
        return
    await _send_admin(f"💰 **Новая оплата!**\nПользователь: {_display_name(user)}")


async def notify_admin_promo(user_id: int, code: str) -> None:
    if not ADMIN_ID or is_admin(user_id):
        return
    u = get_user_by_id(user_id) or {"first_name": "?", "username": ""}
    await _send_admin(f"🎟 **Активирован промокод** `{code}` пользователем {_display_name(u)}")


async def notify_admin_review(user, review_text: str) -> None:
    if not ADMIN_ID or is_admin(user.get("user_id")):
        return
    await _send_admin(f"⭐ **Новый отзыв от {_display_name(user)}**:\n«{(review_text or '')[:300]}»")


def admin_user():
    """Возвращает объект Bot для отправки личных сообщений админу."""
    global bot
    try:
        if "bot" in globals() and bot is not None:
            return bot
    except Exception:
        pass
    return None


async def _send_admin(text: str) -> None:
    b = admin_user()
    if b and ADMIN_ID and ADMIN_ID != 0:
        try:
            await b.send_message(ADMIN_ID, text)
        except Exception as exc:
            logger.error("Админу не уведомить: %s", exc)


# ============================== AIOGRAM: КЛАВИАТУРЫ ==============================
_router = Router()


def app_launch_keyboard(user_id: int = 0) -> ReplyKeyboardMarkup:
    """Одна главная кнопка запуска Mini App (если задан PUBLIC_URL)."""
    if not PUBLIC_URL:
        return ReplyKeyboardRemove()
    uid = str(user_id or "").strip()
    url = f"{PUBLIC_URL.rstrip('/')}/webapp?{_webapp_version_qs()}"
    if uid:
        url += f"&uid={uid}"
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text="🚀 Открыть приложение NeuroBot",
                        web_app=WebAppInfo(url=url))]
    ], resize_keyboard=True)


def greeting_keyboard(user_id: int = 0) -> ReplyKeyboardMarkup:
    """Киньклавиатура приглашения в студию с кнопкой WebAppInfo."""
    if not PUBLIC_URL:
        return ReplyKeyboardRemove()
    uid = str(user_id or "").strip()
    url = f"{PUBLIC_URL.rstrip('/')}/webapp?{_webapp_version_qs()}"
    if uid:
        url += f"&uid={uid}"
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text="✨ Открыть NeuroBot AI", web_app=WebAppInfo(url=url))]
    ], resize_keyboard=True)


def main_keyboard(user_id: int) -> ReplyKeyboardMarkup:
    # Чистый чат: только кнопка запуска приложения (никаких лишних кнопок).
    return ReplyKeyboardRemove()


def start_wow_keyboard() -> InlineKeyboardMarkup:
    """«Вау-кнопки» под стартовым приветствием."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔮 Гороскоп на сегодня", callback_data="horoscope:pick")],
        [InlineKeyboardButton(text="⚡ Пример Word (.docx) за 5 сек", callback_data="word:demo")],
        [InlineKeyboardButton(text="🎁 Пригласить друга (+3 дня)", callback_data="refer")],
    ])


def gender_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text="👦 Я парень"), KeyboardButton(text="👧 Я девушка")],
    ], resize_keyboard=True)


def admin_keyboard() -> ReplyKeyboardMarkup:
    nsfw = "ВКЛ ✅" if get_bool_setting("nsfw_filter_enabled", True) else "ВЫКЛ ❌"
    aspam = "Вкл" if get_bool_setting("flag_antispam", True) else "Выкл"
    rows = [
        [KeyboardButton(text="🚪 Кто заходил"), KeyboardButton(text="💰 Продажи")],
        [KeyboardButton(text="🎁 Выдать подписку"), KeyboardButton(text="🚫 Бан / Разбан")],
        [KeyboardButton(text="🎟 Создать промокод"), KeyboardButton(text="🗑️ Удалить промокод")],
        [KeyboardButton(text="💰 Управление ценами"), KeyboardButton(text="📢 Умная рассылка")],
        [KeyboardButton(text=f"🛡️ Фильтр 18+: {nsfw}"), KeyboardButton(text=f"🛡️ Анти-спам: {aspam}")],
        [KeyboardButton(text="💾 Скачать бэкап БД"), KeyboardButton(text="🔧 Режим техработ")],
    ]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def prices_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text="✏️ Цена 7 дней"), KeyboardButton(text="✏️ Цена 30 дней")],
        [KeyboardButton(text="✏️ Цена 90 дней"), KeyboardButton(text="🔙 Назад в админку")],
    ], resize_keyboard=True)


def tariffs_inline() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"⚡ Мини (7д) — {get_price_7d()} ₽", callback_data="buy:7d")],
        [InlineKeyboardButton(text=f"🔥 Оптимальный (30д) — {get_price_30d()} ₽", callback_data="buy:30d")],
        [InlineKeyboardButton(text=f"👑 Максимум (90д) — {get_price_90d()} ₽", callback_data="buy:90d")],
    ])


# ============================== ПОДДЕРЖКА (меню помощи) ==============================
# Кнопки меню поддержки бота (Reply-клавиатура) и inline-меню помощи.
SUPPORT_TEXT_BUTTONS = ("❓ Частые вопросы", "✍️ Написать обращение (Тикет)",
                        "✈️ Написать оператору в личку")


def support_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text="❓ Частые вопросы")],
        [KeyboardButton(text="✍️ Написать обращение (Тикет)")],
        [KeyboardButton(text="✈️ Написать оператору в личку")],
        [KeyboardButton(text="⬅️ Назад в меню")],
    ], resize_keyboard=True)


def support_menu_text() -> str:
    return ("💬 <b>Поддержка {bot}</b>\n\n"
            "Выберите, чем можем помочь:\n"
            "1️⃣ ❓ <b>Частые вопросы</b> — про бесплатный старт (1 ✦), "
            "чеки НПД по 422-ФЗ и автовозврат ✦ при сбое.\n"
            "2️⃣ ✍️ <b>Написать обращение (Тикет)</b> — следующий текст станет тикетом, "
            "его прочитает владелец.\n"
            "3️⃣ ✈️ <b>Написать оператору в личку</b> — прямой диалог в Telegram.\n\n"
            "Мы на связи — отвечаем как можно быстрее!").format(bot=BOT_NAME)


def support_faq_text() -> str:
    return ("❓ <b>Частые вопросы</b>\n\n"
            "✨ <b>Бесплатный старт</b>\n"
            "Для пробы вы получаете <b>1 бесплатную генерацию (1 ✦)</b> без оплаты. "
            "Этого хватит, чтобы примерить один образ.\n\n"
            "🧾 <b>Чеки НПД (422-ФЗ)</b>\n"
            "Оплата проходит через платёжную платформу <b>ЮKassa</b>. "
            "Официальный чек самозанятого (НПД, 422-ФЗ) формируется на каждую оплату.\n\n"
            "↩️ <b>Автовозврат ✦</b>\n"
            "При техническом сбое нейросети, из-за которого невозможно выдать результат, "
            "списанные ✦ автоматически возвращаются на баланс.")


def support_ticket_prompt_text() -> str:
    return ("✍️ <b>Написать обращение (Тикет)</b>\n\n"
            "Опишите вашу проблему одним сообщением — мы оформим его как тикет и "
            "передадим владельцу. Как только получим ответ, вы сможете написать ещё раз.")


# ============================== ПРИВЕТСТВИЕ ==============================
def build_start_message(user) -> str:
    total_users = count_total_users()
    gens = int(user.get("gens_left") if user.get("gens_left") is not None else 1)
    admin_line = f"\n👥 Всего пользователей: <b>{total_users} чел.</b>" if is_admin(user["user_id"]) else ""
    return (
        "🤖 <b>NeuroBot AI</b> — ИИ-студия фото и видео нового поколения!\n\n"
        "Все возможности — внутри приложения:\n"
        "● 📸 Генерация и оживление фото в 50+ стилях\n"
        "● 🎬 Оживи свои фото — видео 9:16 из снимка (улыбка, поворот головы)\n"
        "● 🎬 Вертикальные видео 9:16 для TikTok и Shorts\n"
        "● 🛍 Продающие карточки товаров и ИИ-редактор\n\n"
        f"💎 Доступно генераций: <b>{gens} ✦</b>\n"
        "🎁 Вам начислена <b>1 бесплатная генерация</b> на пробу (+2 ✦ за каждого приглашённого друга)\n\n"
        f"Нажми кнопку ниже, чтобы открыть приложение 🚀{admin_line}"
    )


# Кэш file_id стартового видео в bot_settings.
def get_video_file_id() -> str:
    return get_setting("tg_welcome_video_file_id", "")


def set_video_file_id(fid: str) -> None:
    set_setting("tg_welcome_video_file_id", fid or "")


def _welcome_video_path() -> Optional[str]:
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), WELCOME_VIDEO_FILENAME)
    return p if os.path.isfile(p) else None


# ============================== ОБРАБОТЧИКИ ==============================
async def _send_welcome_video(message: Message) -> None:
    try:
        file_id = get_video_file_id()
        if file_id:
            await message.answer_video(file_id, caption="🎬 Ваш персональный ролик о NeuroBot AI")
            return
        path = _welcome_video_path()
        if path:
            sent = await message.answer_video(FSInputFile(path), caption="🎬 Ваш персональный ролик о NeuroBot AI")
            vid = getattr(sent, "video", None)
            if vid and vid.file_id:
                set_video_file_id(vid.file_id)
        else:
            logger.warning("welcome_video.mp4 не найден")
    except Exception as exc:
        logger.warning("Не удалось отправить видео: %s", exc)


@_router.message(CommandStart())
async def cmd_start(message: Message):
    if not _is_allowed(message):
        return
    user_id = message.from_user.id
    username = message.from_user.username or ""
    first_name = message.from_user.first_name or ""
    user = get_or_create_user(user_id, username, first_name)
    is_new = user.get("_is_new_user", False)
    # Владелец по username @iyitwe (только его сообщение/открытие WebApp
    # сохраняет его числовой user_id в owner_chat_id.json вместе с ADMIN_ID).
    _register_owner_by_username(user_id, username)
    _load_owner_by_username()

    # Рефералка /start ref_<ID>
    args = (message.text or "").split()
    arg1 = args[1] if len(args) > 1 else ""
    ref_id = None
    if arg1:
        m = re.search(r"ref[_-]?(\d+)", arg1)
        if m:
            ref_id = int(m.group(1))
    if ref_id and is_new and ref_id != user_id:
        if register_referral(user_id, ref_id):
            await message.answer("🎁 Твой подарок за переход по ссылке друга: **+3 дня к пробному периоду**!")

    # Deep-link /start support (из «Профиля» мини-приложения и главной ссылки).
    if "support" in arg1:
        await message.answer(support_menu_text(), reply_markup=support_keyboard(), parse_mode="HTML")
        return

    # Чистое приветствие + главная кнопка запуска приложения (только она на панели).
    a11y = build_start_message(user) + (
        "\n\n<i>Продолжая работу с ботом, вы принимаете условия Публичной оферты (/rules) "
        "и Политики обработки ПДн.</i>"
        "\n\n<b>Приходите и пользуйтесь с радостью!</b> 🙂")
    await message.answer(a11y, reply_markup=app_launch_keyboard(user_id), parse_mode="HTML")


def _is_allowed(message: Message) -> bool:
    if maintenance_mode() and not is_admin(message.from_user.id):
        return False
    u = get_user_by_id(message.from_user.id)
    if u and int(u.get("is_banned") or 0) == 1 and not is_admin(message.from_user.id):
        return False
    return True


# Выбор пола
@_router.message(F.text.in_(["👦 Я парень", "👧 Я девушка"]))
async def set_gender(message: Message):
    uid = message.from_user.id
    set_user_gender(uid, "male" if "Парень" in message.text else "female")
    await message.answer("✅ Отлично! Запомнил — буду общаться с учётом этого 😊", reply_markup=ReplyKeyboardRemove())


# Главное меню: Документ Word
@_router.message(F.text.in_(["📄 Документ Word (.docx)", "📄 Документ Word"]))
async def word_button(message: Message):
    uid = message.from_user.id
    if not _is_allowed(message):
        return
    if not await _require_access(message):
        return
    _set_ui_state(uid, {"wait": "doc_topic"})
    await message.answer("📄 **Документ Word**\nОпиши, какой документ нужен: реферат, договор, заявление, "
                         "резюме, план или любой другой. Я соберу готовый .docx файл.", parse_mode="HTML")


# Рефералка
@_router.message(F.text.in_(["🎁 +3 дня за друга", "🎁 +3 дня бесплатно"]))
async def refer_button(message: Message):
    uid = message.from_user.id
    bot_me = await message.bot.me()
    username = bot_me.username or ""
    await message.answer(get_refer_text(uid, username), parse_mode="HTML")


# Мой доступ и тарифы
@_router.message(F.text.in_(["💎 Тарифы и оплата", "⏳ Мой доступ", "💎 Тарифы и подписка"]))
async def my_access(message: Message):
    uid = message.from_user.id
    user = get_user_by_id(uid) or {}
    text = f"👤 **Ваш профиль в {BOT_NAME}**\n" + access_text_for(uid) + \
           "\n\n💳 **Тарифы и оплата:**\n" + get_tariffs_text(user)
    await message.answer(text, parse_mode="HTML", reply_markup=tariffs_inline(), )


# Фото по описанию
@_router.message(F.text == "📸 Фото по описанию")
async def photo_desc_button(message: Message):
    uid = message.from_user.id
    if not _is_allowed(message):
        return
    if not await _require_access(message):
        return
    _set_ui_state(uid, {"wait": "draw_prompt"})
    await message.answer("📸 **Фото по описанию**\nНапиши, что нарисовать — получишь картинку или аватарку "
                         "(пример: «космонавт на Луне, неон»):", parse_mode="HTML")


# Обработка вашего фото
@_router.message(F.text == "🖼 Обработка вашего фото")
async def ephoto_button(message: Message):
    uid = message.from_user.id
    if not _is_allowed(message):
        return
    if not await _require_access(message):
        return
    _set_ui_state(uid, {"wait": "ephoto_prompt"})
    await message.answer("🖼 **Обработка вашего фото**\nПришли своё фото, а в подписи напиши, что сделать: "
                         "сменить фон, применить стиль, улучшить, сделать аватарку и т.п.", parse_mode="HTML")


# Тренды и конструктор
@_router.message(F.text == "✨ Тренды и конструктор")
async def trends_button(message: Message):
    uid = message.from_user.id
    if not _is_allowed(message):
        return
    await message.answer("✨ **Тренды и готовые стили** — выбери идею в 1 тап:",
                         reply_markup=trends_inline())


# Гороскоп и фишки
@_router.message(F.text == "🔮 Гороскоп и фишки")
async def horo_fishki_button(message: Message):
    uid = message.from_user.id
    if not _is_allowed(message):
        return
    if not get_zodiac(uid):
        await message.answer("🔮 Выбери свой знак зодиака, а фишки — в меню:", reply_markup=zodiac_keyboard())
    else:
        sign = get_zodiac(uid)
        async with keep_typing(message.bot, message.chat.id):
            text = await _generate_horoscope(sign)
        await message.answer(f"🔮 **Гороскоп ({sign})**\n\n{text}",
                             reply_markup=horoscope_inline(sign), parse_mode="HTML")


# Отзывы
@_router.message(F.text == "⭐ Отзывы")
async def reviews_button(message: Message):
    uid = message.from_user.id
    live = get_published_reviews()
    if not live:
        text = "🌟 **Отзывы**\n\nЗдесь пока пусто — и ты можешь стать первым. 🌱\nНапиши пару слов, и текст появится в этом разделе."
    else:
        parts = ["🌟 **Отзывы**", ""]
        for item in live[:10]:
            who = (item.get("first_name") or "Аноним")
            parts.append(f"**{who}**: «{item['text'].strip()}»")
        text = "\n".join(parts)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✍️ Оставить отзыв (+1 день)", callback_data="review:ask_bonus")],
        [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="main_menu")],
    ])
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@_router.message(F.text == "✍️ Оставить отзыв")
async def ask_review(message: Message):
    _set_ui_state(message.from_user.id, {"wait": "review_text"})
    await message.answer("📝 Напиши отзыв одним сообщением — я сохраню его в разделе «Отзывы».")


@_router.message(F.text == "⬅️ Назад в меню")
async def back_button(message: Message):
    await message.answer("Меню:", reply_markup=ReplyKeyboardRemove())


def _check_access(message: Message) -> bool:
    # Монетизация по балансу генераций ✦: доступ есть, пока у пользователя
    # (не админа) есть хотя бы 1 ✦ (gens_left >= 1). Активный триал/подписка по
    # времени больше НЕ блокируют и НЕ ограничивают доступ.
    uid = message.from_user.id
    if is_admin(uid):
        return True
    user = get_user_by_id(uid) or {}
    try:
        gens = int(user.get("gens_left") if user.get("gens_left") is not None else 0)
    except Exception:
        gens = 0
    return gens >= 1


async def _require_access(message: Message) -> bool:
    """Проверяет доступ. Если закрыт — шлёт кнопку оплаты тарифов и возвращает False."""
    if _check_access(message):
        return True
    try:
        uid = message.from_user.id
        get_or_create_user(uid, (message.from_user.username or ""), (message.from_user.first_name or ""))
        await message.answer(TARIFF_END_MSG, reply_markup=tariff_packs_inline())
    except Exception as exc:
        logger.debug("require_access: %s", exc)
    return False


# Обработка ожидающего текста (документ Word, отзыв, промокод, бан и т.п.)
@_router.message(F.text)
async def on_text(message: Message):
    if not _is_allowed(message):
        return
    uid = message.from_user.id
    text = (message.text or "").strip()
    low = text.lower()
    username = message.from_user.username or ""
    first_name = message.from_user.first_name or ""
    # Владелец по username @iyitwe: любое его сообщение/открытие сохраняет user_id в owner_chat_id.json.
    _register_owner_by_username(uid, username)
    _load_owner_by_username()

    # Кнопки меню поддержки — обрабатываем раньше остального.
    if text in ("💬 Поддержка",) or text in SUPPORT_TEXT_BUTTONS:
        if text == "❓ Частые вопросы":
            await message.answer(support_faq_text(), reply_markup=support_keyboard(), parse_mode="HTML")
            return
        if text == "✍️ Написать обращение (Тикет)":
            _set_ui_state(uid, {"wait": "support_ticket"})
            await message.answer(support_ticket_prompt_text(), reply_markup=support_keyboard(), parse_mode="HTML")
            return
        if text == "✈️ Написать оператору в личку":
            await message.answer("✈️ Пишите напрямую нашему оператору: @iyitwe",
                                 reply_markup=support_keyboard(), parse_mode="HTML")
            return
        if text == "💬 Поддержка" or text in SUPPORT_TEXT_BUTTONS:
            await message.answer(support_menu_text(), reply_markup=support_keyboard(), parse_mode="HTML")
            return

    # Ответ владельца через Reply на сообщение «[Онлайн-чат #id]» маршрутизируется в окно чата на сайте.
    try:
        if await _deliver_owner_reply_text(message):
            return
    except Exception as exc:
        logger.debug("Reply-маршрутизация не удалась: %s", exc)
    user = get_or_create_user(uid, username, first_name)

    # Произвольный обычный текст в личном чате игнорируется: бот отвечает только на /start,
    # кнопки меню и веб-приложение. Ниже обрабатываются только служебные UI-состояния
    # (админ-панель, меню, документ, отзыв, промокод и т.п.) — без свободного AI-чат fallback.

    # Админ-кнопки обрабатываем раньше всего.
    if is_admin(uid):
        if text in ADMIN_TEXT_BUTTONS or "Фильтр 18+" in text or "Анти-спам" in text or "⚙️ Админ" in text:
            st_adm = _get_ui_state(uid).get("wait")
            if st_adm not in ("price_7", "price_30", "price_90"):
                if text == "⚙️ Админ-панель":
                    await message.answer(_admin_stats_text(), reply_markup=admin_keyboard())
                    return
                if "Фильтр 18+" in text:
                    cur = get_bool_setting("nsfw_filter_enabled", True)
                    set_setting("nsfw_filter_enabled", "0" if cur else "1")
                    await message.answer("🛡️ Фильтр 18+: " + ("Выключен" if cur else "Включён"),
                                         reply_markup=admin_keyboard())
                    return
                if "Анти-спам" in text:
                    cur = get_bool_setting("flag_antispam", True)
                    set_setting("flag_antispam", "0" if cur else "1")
                    await message.answer("🛡️ Анти-спам: " + ("выключен" if cur else "включён"),
                                         reply_markup=admin_keyboard())
                    return
                if handle_admin_text(message):
                    return

    # Админ-состояния ввода.
    if is_admin(uid):
        st = _get_ui_state(uid)
        wait = st.get("wait")
        if wait == "grant_id":
            if text.lstrip("-").isdigit():
                _set_ui_state(uid, {"wait": "grant_days", "target_id": int(text)})
                await message.answer("Сколько дней выдать? (0 = безлимит)")
            else:
                await message.answer("❌ Введи числовой ID.")
            return
        if wait == "promo_create":
            parts = [p.strip() for p in text.split(",")]
            if len(parts) >= 2:
                code, days = parts[0].upper(), parts[1]
                if days.lstrip("-").isdigit():
                    res = create_promocode(code, int(days))
                    _set_ui_state(uid, None)
                    await message.answer("✅ Промокод создан." if res == "ok" else
                                         ("❌ Уже существует." if res == "exists" else "❌ Ошибка."),
                                         reply_markup=admin_keyboard())
                    return
            await message.answer("❌ Формат: `СЛОВО, дней`")
            return
        if wait == "broadcast_text":
            _set_ui_state(uid, None)
            await message.answer("📢 Рассылка запущена (для всех пользователей).")
            _spawn(_run_broadcast(text))
            return
        if wait == "price_7" or wait == "price_30" or wait == "price_90":
            if text.lstrip("-").isdigit():
                key = {"price_7": "price_7d", "price_30": "price_30d", "price_90": "price_90d"}[wait]
                set_setting(key, str(int(text)))
                _set_ui_state(uid, None)
                await message.answer(get_prices_manage_text(), reply_markup=prices_keyboard())
            else:
                await message.answer("❌ Введи цену числом.")
            return

    # Дедуп
    if not _claim_dedup(f"{uid}:{int(time.time())//1}:{text[:30]}"):
        return

    st = _get_ui_state(uid)
    wait = st.get("wait")

    # Ответ владельца клиенту из «Поддержки» (кнопка «✍️ Ответить клиенту»).
    if wait == "reply_user":
        target_id = st.get("target_user_id")
        if not (is_admin(uid) or (ADMIN_ID and uid == ADMIN_ID) or (OWNER_ID and uid == OWNER_ID)):
            _set_ui_state(uid, None)
            await message.answer("Команда доступна только владельцу.", reply_markup=admin_keyboard())
            return
        if target_id:
            _set_ui_state(uid, None)
            try:
                await message.bot.send_message(
                    target_id, f"📨 **Ответ владельца**\n\n{text[:2000]}",
                    reply_markup=app_launch_keyboard(target_id))
                await message.answer(f"✅ Ответ доставлен клиенту (ID {target_id}).",
                                     reply_markup=admin_keyboard())
            except Exception as exc:
                logger.error("Ответ клиенту %s не доставлен: %s", target_id, exc)
                await message.answer(f"❌ Не удалось доставить ответ клиенту ID {target_id}. "
                                     f"Убедитесь, что человек начал диалог с ботом.",
                                     reply_markup=admin_keyboard())
        else:
            _set_ui_state(uid, None)
        return

    # Ответ владельца клиенту бота по тикету (кнопка «✍️ Ответить клиенту» тикета из бота).
    if wait == "ticket_reply_user":
        target_id = st.get("target_user_id")
        if not (is_admin(uid) or (ADMIN_ID and uid == ADMIN_ID)
                or (OWNER_ID and uid == OWNER_ID) or (uid == _load_owner_chat_id())):
            _set_ui_state(uid, None)
            await message.answer("Команда доступна только владельцу.", reply_markup=admin_keyboard())
            return
        if target_id:
            _set_ui_state(uid, None)
            tno = _USER_TICKET_NO.get(target_id) or _next_ticket_no() - 1
            try:
                await message.bot.send_message(
                    target_id, f"💬 <b>Ответ поддержки по тикету #{tno}</b>:\n\n"
                               f"{text[:2000]}",
                    reply_markup=app_launch_keyboard(target_id), parse_mode="HTML")
                await message.answer(f"✅ Ответ по тикету #{tno} доставлен клиенту (ID {target_id}).",
                                     reply_markup=admin_keyboard())
            except Exception as exc:
                logger.error("Ответ по тикету клиенту %s не доставлен: %s", target_id, exc)
                await message.answer(f"❌ Не удалось доставить ответ клиенту ID {target_id}. "
                                     f"Убедитесь, что человек начал диалог с ботом.",
                                     reply_markup=admin_keyboard())
        else:
            _set_ui_state(uid, None)
        return

    # Ожидание текста тикета поддержки: создаём тикет, шлём владельцу со звуком.
    if wait == "support_ticket":
        _set_ui_state(uid, None)
        ticket_no = _next_ticket_no()
        _USER_TICKET_NO[uid] = ticket_no
        msg = (f"🎫 <b>Тикет #{ticket_no}</b> от бота\n"
               f"👤 {_display_name(get_user_by_id(uid) or {})} (ID {uid})\n"
               f"💬 {text[:2000]}")
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✍️ Ответить клиенту", callback_data=f"ticket_reply:{uid}")]
        ])
        target = _owner_target()
        b = admin_user()
        delivered = False
        if b and target:
            try:
                await b.send_message(target, msg, parse_mode="HTML", reply_markup=kb,
                                     disable_notification=False)
                delivered = True
            except Exception as exc:
                logger.error("Тикет #%s владельцу не отправлен: %s", ticket_no, exc)
        await message.answer(
            f"🎫 <b>Тикет #{ticket_no}</b> создан. Ваше обращение передано владельцу — "
            f"ответим как можно скорее.", reply_markup=support_keyboard(), parse_mode="HTML")
        if delivered:
            await message.answer("💬 Ожидайте: ответ придёт в этот чат (подтверждение — от владельца).")
        return

    # Ожидание текста документа.
    if wait == "doc_topic":
        _set_ui_state(uid, None)
        await message.answer("📄 Составляю документ, пару секунд...")
        async with keep_typing(message.bot, message.chat.id, action="upload_document"):
            doc_bytes = await make_document_for_user(uid, text)
        if doc_bytes:
            await message.answer_document(BufferedInputFile(doc_bytes, filename="document.docx"),
                                          caption="📄 Документ готов!")
        else:
            await message.answer("⚠️ Не удалось собрать документ. Попробуй ещё раз.")
        return

    # Ожидание знака зодиака (выбор из ReplyKeyboard).
    if text in ZODIAC_SIGNS:
        set_zodiac(uid, text)
        async with keep_typing(message.bot, message.chat.id):
            horo = await _generate_horoscope(text)
        await message.answer(f"🔮 **Гороскоп ({text})**\n\n{horo}",
                             reply_markup=horoscope_inline(text), parse_mode="HTML")
        return

    # Ожидание промпта для картинки.
    if wait == "draw_prompt":
        if _is_forbidden_request(text):
            await message.answer("⚠️ Запрос нарушает правила сервиса (п. 4 Оферты). "
                                 "Генерация не выполнена, ✦ не списаны.")
            _set_ui_state(uid, None)
            return
        # Железное списание коина ДО генерации (кроме админа).
        if not _gen_lock(uid):
            await message.answer("⏳ Вы уже генерируете изображение. Подождите завершения и попробуйте снова.")
            return
        try:
            new_gens = spend_gen(uid)
            if new_gens <= 0 and not is_admin(uid):
                await message.answer(TARIFF_END_MSG, reply_markup=tariff_packs_inline())
                return
        finally:
            _gen_unlock(uid)
        _set_ui_state(uid, None)
        await message.answer("🎨 Рисую, пару секунд...")
        async with keep_typing(message.bot, message.chat.id, action="upload_photo"):
            img = await _gigachat_draw(text) or await _pollinations_draw(text)
        if img:
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="📤 Поделиться с другом", callback_data="share")]
            ])
            await message.answer_photo(BufferedInputFile(img, filename="art.jpg"),
                                       caption="🎨 Готово!", reply_markup=kb)
        else:
            await message.answer("⚠️ Не удалось нарисовать. Попробуй описать проще.")
        return

    # Ожидание отзыва (+1 день за первый отзыв).
    if wait == "review_text":
        if len(text) < 10:
            await message.answer("Отзыв слишком короткий. Напиши чуть подробнее (от 10 символов).")
            return
        save_feedback(uid, text)
        _set_ui_state(uid, None)
        _spawn(notify_admin_review(user, text))
        # Бонус +1 день за первый отзыв.
        bonus_txt = ""
        _ensure_review_bonus_col()
        if not _review_bonus_given(uid):
            with db() as conn:
                conn.execute("UPDATE users SET review_bonus = 1 WHERE user_id = ?", (uid,))
            grant_subscription(uid, 1)
            bonus_txt = "\n\n🎁 **+1 день** добавлен за первый отзыв!"
        await message.answer("✅ Спасибо! Ваш отзыв опубликован" + bonus_txt, reply_markup=ReplyKeyboardRemove())
        return

    # Прожарка.
    if wait == "game_roast":
        _set_ui_state(uid, None)
        async with keep_typing(message.bot, message.chat.id):
            roast = await _roast(text)
        await _send_with_word_answer(message, "🔥 " + roast)
        return

    # Совместимость имён.
    if wait == "game_compat":
        _set_ui_state(uid, None)
        parts = [p.strip() for p in text.split(",")]
        name1, name2 = (parts + ["", ""])[:2]
        async with keep_typing(message.bot, message.chat.id):
            comp = await _compat(name1 or "Аноним", name2 or "Аноним")
        await _send_with_word_answer(message, "💞 " + comp)
        return

    # Объясни на пальцах.
    if wait == "game_explain":
        _set_ui_state(uid, None)
        async with keep_typing(message.bot, message.chat.id):
            exp = await _explain(text)
        await _send_with_word_answer(message, "🧠 " + exp)
        return

    # Кнопки главного меню.
    if text == "🔮 Гороскоп":
        if not get_zodiac(uid):
            await message.answer("🔮 Выбери свой знак зодиака:", reply_markup=zodiac_keyboard())
        else:
            sign = get_zodiac(uid)
            async with keep_typing(message.bot, message.chat.id):
                horo = await _generate_horoscope(sign)
            await message.answer(f"🔮 **Гороскоп ({sign})**\n\n{horo}",
                                 reply_markup=horoscope_inline(sign), parse_mode="HTML")
        return
    if text == "🎭 Фишки и игры":
        await message.answer("🎭 **Фишки и игры** — выбери:", reply_markup=games_keyboard())
        return

    # Ожидание ввода цены.
    if wait == "price_7" or wait == "price_30" or wait == "price_90":
        if text.lstrip("-").isdigit():
            key = {"price_7": "price_7d", "price_30": "price_30d", "price_90": "price_90d"}[wait]
            set_setting(key, str(int(text)))
            _set_ui_state(uid, None)
            await message.answer(f"💰 Цена обновлена.\n{get_prices_manage_text()}",
                                 reply_markup=prices_keyboard())
        else:
            await message.answer("❌ Введи цену числом.")
        return

    # Ожидание ника/ID для бана.
    if wait == "ban_query":
        found = find_user_by_username_or_id(text)
        if not found:
            _set_ui_state(uid, None)
            await message.answer("❌ Пользователь не найден.", reply_markup=admin_keyboard())
            return
        tid = found["user_id"]
        cur_banned = int(found.get("is_banned") or 0) == 1
        new_banned = not cur_banned
        ok = set_user_ban(tid, new_banned)
        _set_ui_state(uid, None)
        if ok:
            await message.answer(f"{'🚫 Заблокирован' if new_banned else '✅ Разблокирован'} "
                                 f"`@{found.get('username') or found.get('first_name') or tid}`",
                                 reply_markup=admin_keyboard())
        else:
            await message.answer("❌ Не удалось (админ или не найден).", reply_markup=admin_keyboard())
        return

    # Ожидание ввода промокода.
    if wait == "promo_code":
        _set_ui_state(uid, None)
        await message.answer(apply_promocode(uid, text), reply_markup=ReplyKeyboardRemove())
        return
    if wait == "promo_del":
        _set_ui_state(uid, None)
        ok = delete_promocode(text)
        await message.answer("✅ Промокод удалён." if ok else "❌ Промокод не найден.", reply_markup=admin_keyboard())
        return
    if wait == "grant_days":
        tid = st.get("target_id")
        _set_ui_state(uid, None)
        days = int(text.strip()) if text.strip().lstrip("-").isdigit() else 0
        until = grant_subscription(tid, days)
        await message.answer(f"✅ Подписка выдана `{tid}` на **{days if days>0 else '∞'} дней** (до {until}).",
                             reply_markup=admin_keyboard())
        return

    # Команды.
    if low in ("меню", "главное меню", "назад", "/menu"):
        await message.answer("Меню:", reply_markup=ReplyKeyboardRemove())
        return

    # Приветствие и любой обычный текст в личном чате: мгновенно отправляем
    # стильное приглашение в студию с кнопкой WebAppInfo. Бот не молчит.
    # Служебные UI-ветки выше (меню, документ, отзыв, промокод, игра и т.п.)
    # уже отработаны — сюда падает только свободный текст пользователя.
    invitation = (
        "✨ Привет! Рады видеть тебя в **{bot}** 🎉\n\n"
        "Здесь ты сможешь:\n"
        "📸 Примерять стили и образы по своему фото\n"
        "💑 Делать романтичные парные снимки\n"
        "🎬 Оживлять фото и создавать тренды 9:16\n"
        "🎨 Генерировать красивые изображения по описанию\n\n"
        "👇 Нажми кнопку ниже и открой студию прямо сейчас!"
    ).format(bot=BOT_NAME)
    await message.answer(invitation, parse_mode="HTML", reply_markup=greeting_keyboard(uid))
    return


# ============================== MINI APP: ДАННЫЕ ИЗ ВЕБА ==============================
@_router.message(F.web_app_data)
async def on_web_app_data(message: Message):
    """Принимает данные из Mini App (sendData) и запускает нужную генерацию."""
    if not _is_allowed(message):
        return
    uid = message.from_user.id
    username = message.from_user.username or ""
    first_name = message.from_user.first_name or ""
    _register_owner_by_username(uid, username)
    _load_owner_by_username()
    get_or_create_user(uid, username, first_name)
    raw = ""
    try:
        raw = (message.web_app_data.data or "") if message.web_app_data else ""
    except Exception:
        pass
    payload = {}
    try:
        payload = json.loads(raw) if raw else {}
    except Exception:
        payload = {"action": "", "prompt": raw}
    action = (payload.get("action", "") or "").strip()
    prompt = (payload.get("prompt", "") or "").strip()

    if not is_admin(uid):
        u = get_user_by_id(uid) or {}
        gens = 0
        try:
            gens = int(u.get("gens_left") if u.get("gens_left") is not None else 0)
        except Exception:
            gens = 0
        if gens < 1:
            # Баланс исчерпан — сообщение об этом НЕ шлётся само по себе, только
            # по факту/попытке использования. Здесь просто открываем витрину тарифов.
            try:
                await message.answer(TARIFF_END_MSG, reply_markup=tariff_packs_inline())
            except Exception:
                pass
            return

    # Базовый фильтр запрещённых запросов (п. 4 Оферты) — до любой генерации.
    if prompt and _is_forbidden_request(prompt):
        try:
            await message.answer("⚠️ Запрос нарушает правила сервиса (п. 4 Оферты).")
        except Exception:
            pass
        return

    try:
        if action == "photo":
            p = prompt or "красивая детальная иллюстрация"
            await message.answer("🎨 Рисую по запросу, пару секунд...")
            async with keep_typing(message.bot, message.chat.id, action="upload_photo"):
                img = await _gigachat_draw(p) or await _pollinations_draw(p)
            if img:
                kb = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="📤 Поделиться с другом", callback_data="share")]
                ])
                await message.answer_photo(BufferedInputFile(img, filename="art.jpg"),
                                           caption="🎨 Готово!", reply_markup=kb)
            else:
                await message.answer("⚠️ Не удалось нарисовать. Попробуй описать проще.")
            return

        if action == "ephoto":
            await message.answer("🖼 Пришли своё фото прямо в чат и опиши, что сделать "
                                 "(стиль, фильтр, фон, аватарка):")
            return

        if action == "word":
            # Документы Word убраны из приложения — направляем на фото/редактор.
            await message.answer("📄 Документы Word больше не доступны в приложении.\n"
                                 "Зато есть фото-генератор и ИИ-редактор — открывай приложение и жми 🎚 Редактор!",
                                 reply_markup=app_launch_keyboard(uid))
            return

        if action == "tiktok_video":
            p = prompt or "короткая смешная история"
            await message.answer("🎬 Собираю TikTok-видео... (несколько секунд)")
            async with keep_typing(message.bot, message.chat.id, action="upload_video"):
                mp4 = await _build_tiktok_video(p, gender=get_user_gender(uid))
            if mp4 and os.path.getsize(mp4) > 4000:
                await message.answer_video(FSInputFile(mp4), caption="🎬 **Твоё TikTok-видео готово!**")
                _spawn(_del_file_after(mp4))
            else:
                await message.answer("⚠️ Не удалось собрать видео. Попробуй ещё раз.")
            return

        if action == "horo":
            if not get_zodiac(uid):
                await message.answer("🔮 Выбери свой знак зодиака:", reply_markup=zodiac_keyboard())
            else:
                sign = get_zodiac(uid)
                async with keep_typing(message.bot, message.chat.id):
                    text = await _generate_horoscope(sign)
                await message.answer(f"🔮 **Гороскоп ({sign})**\n\n{text}",
                                     reply_markup=horoscope_inline(sign), parse_mode="HTML")
            return

        await message.answer("😊 Не понимаю команду из приложения. Напиши запрос текстом или через меню.",
                             reply_markup=ReplyKeyboardRemove())
    except Exception as exc:
        logger.exception("web_app_data обработчик: ошибка")
        await message.answer("⚠️ Что-то пошло не так. Попробуй ещё раз.")


# ============================== ФОТО ==============================
@_router.message(F.photo)
async def on_photo(message: Message):
    if not _is_allowed(message) or not _check_access(message):
        return
    uid = message.from_user.id
    photo = message.photo[-1]
    file = await message.bot.get_file(photo.file_id)
    await message.answer("📸 Смотрю на фото и разбираю...")
    async with keep_typing(message.bot, message.chat.id):
        answer = await analyze_image_by_url(message.bot, file.file_path, message.caption or "")
    await _send_with_word_answer(message, "📸 **Разбор по фото:**\n" + answer)


# ============================== ФАЙЛЫ ==============================
@_router.message(F.document)
async def on_document(message: Message):
    if not _is_allowed(message) or not _check_access(message):
        return
    uid = message.from_user.id
    doc = message.document
    fname = doc.file_name or "file"
    if not (fname.lower().endswith(".docx") or fname.lower().endswith(".txt")):
        await message.answer("Поддерживаются только .docx и .txt файлы.")
        return
    file = await message.bot.get_file(doc.file_id)
    path = file.file_path
    await message.answer("📑 Читаю документ и делаю выжимку...")
    async with keep_typing(message.bot, message.chat.id):
        data = await message.bot.download_file(path)
        data_bytes = data.read()
        reply_doc = await analyze_document_by_data(data_bytes, fname)
    await _send_with_word_answer(message, "📑 **Выжимка документа:**\n" + reply_doc)


# ============================== ГОЛОСОВЫЕ ==============================
@_router.message(F.voice | F.audio)
async def on_voice(message: Message):
    if not _is_allowed(message) or not _check_access(message):
        return
    uid = message.from_user.id
    voice = message.voice or message.audio
    file = await message.bot.get_file(voice.file_id)
    data = await message.bot.download_file(file.file_path)
    audio_bytes = data.read()
    await message.answer("🎤 Распознаю голосовое...")
    async with keep_typing(message.bot, message.chat.id):
        text = await _transcribe_audio(audio_bytes)
    if not text:
        await message.answer("🎤 Не смог разобрать голосовое. Попробуй ещё раз или напиши текстом.")
        return
    if voice_needs_document(text):
        await message.answer("📄 Собираю Word-документ...")
        async with keep_typing(message.bot, message.chat.id, action="upload_document"):
            doc_bytes = await make_document_for_user(uid, text)
        if doc_bytes:
            await message.answer_document(BufferedInputFile(doc_bytes, filename="document.docx"),
                                          caption="📄 Вот ваш Word-документ по голосовой просьбе!")
            return
    async with keep_typing(message.bot, message.chat.id):
        reply = await ask_gigachat(uid, "Распознанный голос: " + text)
    await _send_with_word_answer(message, "🎤 Распознал: «" + text + "»\n\n" + reply)


async def _transcribe_audio(data: bytes) -> str:
    try:
        file_id = await gigachat_upload_file(data, "voice.ogg", "audio/ogg")
        if not file_id:
            return ""
        try:
            out = await gigachat_chat([
                {"role": "system", "content": "Ты распознаёшь речь из голосового аудио."},
                {"role": "user", "content": "Распознай текст из аудио.", "attachments": [file_id]},
            ], timeout=60.0)
            return (out or "").strip()
        finally:
            _spawn(gigachat_delete_file(file_id))
    except Exception as exc:
        logger.error("Транскрипция не удалась: %s", exc)
        return ""


# ============================== ОПЛАТА (inline) ==============================
@_router.callback_query(F.data.startswith("reply_user:"))
async def cb_reply_user(call: CallbackQuery):
    """Владелец нажимает «✍️ Ответить клиенту» на обращении в поддержку.

    Переводит бота в режим ответа: следующее сообщение владельца уйдёт этому
    пользователю напрямую.
    """
    try:
        target_id = int(call.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await call.answer("Не удалось распознать получателя", show_alert=True)
        return
    if not (is_admin(call.from_user.id)
            or (ADMIN_ID and call.from_user.id == ADMIN_ID)
            or (OWNER_ID and call.from_user.id == OWNER_ID)):
        await call.answer("Только владелец может отвечать клиентам", show_alert=True)
        return
    _set_ui_state(call.from_user.id, {"wait": "reply_user", "target_user_id": target_id})
    await call.message.edit_text(
        text=(call.message.text or "") + "\n\n✍️ Введите ответ клиенту..."
        if call.message and call.message.text else "✍️ Введите ответ клиенту...",
        reply_markup=None)
    await call.answer()


@_router.callback_query(F.data.startswith("ticket_reply:"))
async def cb_ticket_reply(call: CallbackQuery):
    """Владелец отвечает на сообщение «🎫 Тикет #N» из бота или обращение с сайта.

    Кнопка содержит user_id (для бота) или contact-строку (для тикета с сайта).
    Если это числовой user_id — переводим владельца в режим ответа, и его следующее
    сообщение вернётся клиенту в чат бота как „💬 Ответ поддержки по тикету #N".
    """
    payload = call.data.split(":", 1)[1]
    owner_id = _owner_target()
    if not (is_admin(call.from_user.id)
            or (ADMIN_ID and call.from_user.id == ADMIN_ID)
            or (OWNER_ID and call.from_user.id == OWNER_ID)
            or (owner_id and call.from_user.id == owner_id)):
        await call.answer("Только владелец может отвечать клиентам", show_alert=True)
        return
    # Числовой user_id клиента бота.
    if payload.strip().lstrip("-").isdigit():
        target_id = int(payload)
        _set_ui_state(call.from_user.id, {"wait": "ticket_reply_user",
                                          "target_user_id": target_id,
                                          "ticket_ctx": "bot"})
        await call.answer("Напишите ответ клиенту — он уйдёт в чат бота (по тикету)", show_alert=True)
        return
    # Иначе это тикет с сайта (contact-строка): просто подсказка.
    await call.answer("Тикет с сайта: ответьте на исходное сообщение владельцу "
                      "либо свяжитесь с клиентом напрямую по указанному контакту.", show_alert=True)


@_router.callback_query(F.data.startswith("buy:"))
async def cb_buy(callback: CallbackQuery):
    item = callback.data.split(":")[1]
    uid = callback.from_user.id
    # Пакет генераций: 10 / 30 / 75 / 200 а также pack_10..pack_200.
    norm_item = _norm_pack_id(item)
    if norm_item in PACK_PLAN:
        amount = _tier_price(norm_item)
        label = _tier_label(norm_item)
        result = await create_yookassa_payment(uid, norm_item, amount, f"{BOT_NAME}: {label}")
        if not result.get("confirmation_url"):
            await callback.answer(f"⚠️ {result.get('error', 'Оплата временно недоступна. Настройте ЮKassa.')}", show_alert=True)
            return
        url = result["confirmation_url"]
        await callback.message.answer(
            f"💳 Оплата тарифа **{label}** — {amount} ₽.\n"
            f"После оплаты подписка активируется автоматически.\n\n"
            f"[Перейти к оплате]({url})")
        await callback.answer()
        return
    # Временной тариф (7d / 30d / 90d).
    if item not in ITEM_DAYS:
        await callback.answer("Неизвестный тариф", show_alert=True)
        return
    label = _tier_label(item)
    amount = _tier_price(item)
    result = await create_yookassa_payment(uid, item, amount, f"{BOT_NAME}: {label}")
    if not result.get("confirmation_url"):
        await callback.answer(f"⚠️ {result.get('error', 'Оплата временно недоступна. Настройте ЮKassa.')}", show_alert=True)
        return
    url = result["confirmation_url"]
    await callback.message.answer(
        f"💳 Оплата тарифа **{label}** — {amount} ₽.\n"
        f"После оплаты подписка активируется автоматически.\n\n"
        f"[Перейти к оплате]({url})")
    await callback.answer()


# ============================== АДМИН-ПАНЕЛЬ (кнопки) ==============================
def get_prices_manage_text() -> str:
    return ("💰 **Управление ценами**\nТекущие цены:\n"
            f"• ⚡ Мини (7 дней): {get_price_7d()} ₽\n"
            f"• 🔥 Оптимальный (30 дней): {get_price_30d()} ₽\n"
            f"• 👑 Максимум (90 дней): {get_price_90d()} ₽\n\n"
            "Нажми кнопку, затем введи новую цену числом.")


def _admin_stats_text() -> str:
    total = count_total_users()
    with db() as conn:
        paid = conn.execute("SELECT COUNT(*) FROM payments WHERE status='succeeded'").fetchone()[0]
        sales = conn.execute("SELECT COALESCE(SUM(amount),0) FROM payments WHERE status='succeeded'").fetchone()[0]
    return (f"🔐 **Админ-панель {BOT_NAME}**\n"
            f"👥 Всего пользователей: **{total} чел.**\n"
            f"💰 Продаж: **{paid}** на сумму **{sales} ₽**\n\n"
            "Выбери действие на клавиатуре ниже.")


ADMIN_TEXT_BUTTONS = ("🚪 Кто заходил", "💰 Продажи", "🎁 Выдать подписку", "🚫 Бан / Разбан",
                      "🎟 Создать промокод", "🗑️ Удалить промокод", "💰 Управление ценами",
                      "📢 Умная рассылка", "💾 Скачать бэкап БД", "🔧 Режим техработ",
                      "🔙 Назад в админку", "✏️ Цена 7 дней", "✏️ Цена 30 дней", "✏️ Цена 90 дней")


def handle_admin_text(message: Message) -> bool:
    """Обрабатывает админ-кнопки. Возвращает True, если кнопка обработана."""
    uid = message.from_user.id
    text = (message.text or "").strip()
    if not is_admin(uid):
        return False
    if text not in ADMIN_TEXT_BUTTONS:
        return False

    async def _do():
        if text == "🚪 Кто заходил":
            rows = []
            with db() as conn:
                for r in conn.execute("SELECT first_name, username, created_at FROM users "
                                      "ORDER BY created_at DESC LIMIT 10").fetchall():
                    rows.append(f"• {r['first_name'] or '?'} (@{r['username'] or '-'}) — {r['created_at'][:16]}")
            await message.answer("🚪 **Кто заходил**\n" + ("\n".join(rows) if rows else "Пока никого."), parse_mode="HTML")
        elif text == "💰 Продажи":
            with db() as conn:
                rows = [dict(r) for r in conn.execute(
                    "SELECT p.item_type, p.amount, p.created_at, u.first_name, u.username "
                    "FROM payments p LEFT JOIN users u ON u.user_id=p.user_id "
                    "WHERE p.status='succeeded' ORDER BY p.created_at DESC LIMIT 10").fetchall()]
            if not rows:
                await message.answer("💰 Продаж пока нет.")
            else:
                lines = ["💰 **Продажи:**"]
                for r in rows:
                    who = f"{r['first_name'] or '?'} (@{r['username'] or '-'})"
                    lines.append(f"• {who} · {r['item_type']} · {r['amount']} ₽ · {r['created_at'][:16]}")
                await message.answer("\n".join(lines), parse_mode="HTML")
        elif text == "🎁 Выдать подписку":
            _set_ui_state(uid, {"wait": "grant_id"})
            await message.answer("Введи ID пользователя, которому выдать подписку:")
        elif text == "🚫 Бан / Разбан":
            _set_ui_state(uid, {"wait": "ban_query"})
            await message.answer("Введи @ник, имя или числовой ID пользователя:")
        elif text == "🎟 Создать промокод":
            _set_ui_state(uid, {"wait": "promo_create"})
            await message.answer("Введи промокод и бонус дней: `СЛОВО, дней`")
        elif text == "🗑️ Удалить промокод":
            _set_ui_state(uid, {"wait": "promo_del"})
            await message.answer("Введи название промокода для удаления.\n\n" + get_promocode_list())
        elif text == "💰 Управление ценами":
            await message.answer(get_prices_manage_text(), reply_markup=prices_keyboard())
        elif text == "📢 Умная рассылка":
            _set_ui_state(uid, {"wait": "broadcast_text"})
            await message.answer("Введи текст для рассылки всем пользователям (или начни с /cancel):")
        elif text == "💾 Скачать бэкап БД":
            try:
                data = open(DB_PATH, "rb").read()
                await message.answer_document(BufferedInputFile(data, filename="tg_bot_backup.db"),
                                              caption="💾 Бэкап базы данных")
            except Exception as exc:
                await message.answer(f"❌ Не удалось: {exc}")
        elif text == "🔧 Режим техработ":
            cur = get_bool_setting("flag_maintenance", False)
            set_setting("flag_maintenance", "0" if cur else "1")
            await message.answer("🔧 Техработы: " + ("ВКЛ" if not cur else "ВЫКЛ"), reply_markup=admin_keyboard())
        elif text == "✏️ Цена 7 дней":
            _set_ui_state(uid, {"wait": "price_7"})
            await message.answer("Введи новую цену для 7 дней (₽):")
        elif text == "✏️ Цена 30 дней":
            _set_ui_state(uid, {"wait": "price_30"})
            await message.answer("Введи новую цену для 30 дней (₽):")
        elif text == "✏️ Цена 90 дней":
            _set_ui_state(uid, {"wait": "price_90"})
            await message.answer("Введи новую цену для 90 дней (₽):")
        elif text == "🔙 Назад в админку":
            await message.answer(_admin_stats_text(), reply_markup=admin_keyboard())
        else:
            return False
        return True

    _spawn(_do())
    return True


def maintenance_mode() -> bool:
    return get_bool_setting("flag_maintenance", False)


# ============================== WATCHER ==============================
# Фоновая рассылка «Пробный период закончился» / «доступ заканчивается» убрана:
# монетизация построена на балансе генераций ✦, и никакие уведомления об
# окончании доступа пользователю сами по себе не приходят. Уведомление об
# исчерпании последней бесплатной ✦ показывается только по факту её
# использования — см. _done_caption и статус задачи в Mini App.


async def _run_broadcast(text: str):
    try:
        with db() as conn:
            uids = [r["user_id"] for r in conn.execute("SELECT user_id FROM users WHERE is_banned=0").fetchall()]
        for uid_ in uids[:500]:
            try:
                await bot.send_message(uid_, "📢 " + text)
            except Exception:
                pass
            await asyncio.sleep(0.05)
    except Exception as exc:
        logger.error("broadcast: %s", exc)


# ============================== MINI APP (aiohttp) ==============================
_WEBAPP_DIR = os.path.dirname(os.path.abspath(__file__))
_WEBAPP_FILE = os.path.join(_WEBAPP_DIR, "webapp.html")
_INDEX_FILE = os.path.join(_WEBAPP_DIR, "index.html")
_ASSETS_DIR = os.path.join(_WEBAPP_DIR, "webapp_assets")

_index_html_cache = None
_index_html_mtime = 0


def _load_index_html() -> str:
    """Читает index.html (дизайнерский лендинг) из файла проекта с кэшем по mtime."""
    global _index_html_cache, _index_html_mtime
    try:
        mtime = os.path.getmtime(_INDEX_FILE)
        if _index_html_cache is not None and mtime == _index_html_mtime:
            return _index_html_cache
        with open(_INDEX_FILE, "r", encoding="utf-8") as f:
            html = f.read()
        _index_html_cache = html
        _index_html_mtime = mtime
        return html
    except Exception:
        logger.warning("index.html не прочитан: %s", __import__("traceback").format_exc())
        return _index_html_cache or "<h1>Сайт недоступен</h1>"


async def _index_handler(request):
    """GET / — отдаёт новый дизайнерский лендинг index.html (без кэширования HTML)."""
    from aiohttp import web
    html = _load_index_html()
    return web.Response(text=html, content_type="text/html",
                        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                                 "Pragma": "no-cache",
                                 "X-Build": str(int(time.time()))})
_CUSTOM_COVERS_DIR = os.path.join(_ASSETS_DIR, "custom_covers")
_RESULTS_DIR = os.path.join(_ASSETS_DIR, "results")


def _list_custom_covers() -> dict:
    """Словарь активных загруженных обложек {slot: filename} из custom_covers/."""
    result = {}
    try:
        if not os.path.isdir(_CUSTOM_COVERS_DIR):
            return result
        for fn in os.listdir(_CUSTOM_COVERS_DIR):
            if fn.startswith("cover_") and fn.endswith(".jpg"):
                slot = fn[len("cover_"):-len(".jpg")]
                if slot.isdigit():
                    result[int(slot)] = f"/static/custom_covers/{fn}"
    except Exception:
        pass
    return dict(sorted(result.items()))


def _cover_path(slot: int) -> str:
    return os.path.join(_CUSTOM_COVERS_DIR, f"cover_{int(slot)}.jpg")


def _ensure_results_dir() -> str:
    """Создаёт папку webapp_assets/results/ при необходимости."""
    try:
        os.makedirs(_RESULTS_DIR, exist_ok=True)
    except Exception as exc:
        logger.warning("results dir: %s", exc)
    return _RESULTS_DIR


def _save_mp4_result(job_id: str, data: bytes) -> str | None:
    """Сохраняет готовое MP4-видео результата в webapp_assets/results/{job_id}.mp4.

    Возвращает относительный URL (/static/results/{job_id}.mp4) либо None.
    """
    try:
        if not data:
            return None
        _ensure_results_dir()
        path = os.path.join(_RESULTS_DIR, f"{job_id}.mp4")
        with open(path, "wb") as f:
            f.write(data)
        return f"/static/results/{job_id}.mp4"
    except Exception as exc:
        logger.warning("save result mp4: %s", exc)
        return None


def _save_result_image(job_id: str, data: bytes) -> str | None:
    """Сохраняет готовое фото результата в webapp_assets/results/{job_id}.jpg.

    Возвращает относительный URL (/static/results/{job_id}.jpg) либо None.
    """
    try:
        if not data:
            return None
        _ensure_results_dir()
        path = os.path.join(_RESULTS_DIR, f"{job_id}.jpg")
        with open(path, "wb") as f:
            f.write(data)
        return f"/static/results/{job_id}.jpg"
    except Exception as exc:
        logger.warning("save result image: %s", exc)
        return None


def _cleanup_old_results() -> None:
    """Удаляет файлы результатов старше 1 часа."""
    try:
        if not os.path.isdir(_RESULTS_DIR):
            return
        cutoff = time.time() - 3600
        for fn in os.listdir(_RESULTS_DIR):
            if not fn.endswith(".jpg"):
                continue
            path = os.path.join(_RESULTS_DIR, fn)
            try:
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
            except Exception:
                pass
    except Exception as exc:
        logger.warning("cleanup results: %s", exc)

_webapp_html_cache = None


def _load_webapp_html() -> str:
    """Читает webapp.html из файла проекта (с кэшем по mtime)."""
    global _webapp_html_cache
    try:
        with open(_WEBAPP_FILE, "r", encoding="utf-8") as f:
            html = f.read()
        _webapp_html_cache = html
        return html
    except Exception as exc:
        logger.warning("webapp.html не прочитан: %s", exc)
        return _webapp_html_cache or "<h1>Mini App недоступно</h1>"



def _webapp_days(user_id: int) -> str:
    cd = format_access_countdown(user_id)
    if cd.get("active"):
        left = cd["text"]
        # Для короткого триала (1 день) показываем часы: "24 ч."
        try:
            if "дн." in left:
                return left.split(" ")[0] + " дн."
        except Exception:
            pass
        # "5 ч. 12 мин." -> показываем часы
        m = re.match(r"(\d+)\s*ч\b", left)
        if m:
            return m.group(1) + " ч."
        return left or "7 дн."
    return "0 ч."


def _webapp_version_qs() -> str:
    """Свежий анти-кэш: версия Mini App в query (Website / бот ведут на /webapp?v=...).
    Используем динамический timestamp запуска, чтобы Telegram на телефоне всегда
    открывал свежий webapp.html без залипания старой версии в кэше."""
    return f"v={int(time.time())}"


async def _webapp_handler(request):
    """GET / и /webapp — отдаёт HTML-страницу Telegram Mini App (из webapp.html)."""
    from aiohttp import web
    html = _load_webapp_html()
    # Подставляем актуальный остаток доступа, если передан user_id / uid.
    try:
        uid = int(request.query.get("uid") or request.query.get("user_id") or "0")
    except Exception:
        uid = 0
    if uid:
        days = _webapp_days(uid)
        html = html.replace('id="days">7 дн.<', 'id="days">' + days + '<')
        html = html.replace("document.getElementById('days').textContent = '7 дн.';",
                            "document.getElementById('days').textContent = '" + days + "';")
        # Прокидываем uid в JS, чтобы профиль грузился сразу.
        html = html.replace("var T_USER = (init.user || {});",
                            "var T_USER = (init.user || {}); if(!T_USER.id && " + str(uid) + ") T_USER.id=" + str(uid) + ";")
    # Метка сборки для анти-кэша.
    # Прокидываем реквизиты самозанятого из env в HTML (для оферты/политики).
    html = html.replace("var T_USER = (init.user || {});",
                        "var T_USER = (init.user || {}); window.SELF_EMPLOYED_FIO=" +
                        json.dumps(SELF_EMPLOYED_FIO, ensure_ascii=False) +
                        "; window.SELF_EMPLOYED_INN=" +
                        json.dumps(SELF_EMPLOYED_INN, ensure_ascii=False) + ";")
    # Прокидываем список админ-Id в JS, чтобы владельцы/админы сразу получали
    # безлимит «∞ ✦» на вкладке «Профиль».
    _admin_ids_js = ADMIN_IDS + [str(x) for x in (OWNER_TG_ID, ADMIN_ID, OWNER_ID) if x]
    html = html.replace("var __OWNER_ID = '7367750298';",
                        "var __OWNER_ID = '7367750298';"
                        "window.ADMIN_IDS = " + json.dumps(_admin_ids_js, ensure_ascii=False) + ";")
    html = html.replace("</body>", f"<!-- build: {int(time.time())} --></body>")
    return web.Response(text=html, content_type="text/html",
                        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                                 "Pragma": "no-cache",
                                 "X-Build": str(int(time.time()))})


def _user_id_from_init_data(init_data: str) -> int:
    """Извлекает user.id из строки initData Telegram:
    X-Telegram-Init-Data заголовок или JSON-поле initData/init_data в теле.

    initData имеет вид: query_id=...&user=%7B%22id%22%3A123%2C...%7D&auth_date=...
    Возвращает 0, если не удалось."""
    if not init_data:
        return 0
    try:
        if isinstance(init_data, str):
            import urllib.parse
            # Пробуем как URL-encoded query-строку.
            try:
                params = dict(pair.split("=", 1) for pair in init_data.split("&") if "=" in pair)
                user_str = params.get("user", "")
            except Exception:
                user_str = ""
            if user_str:
                parsed_user = json.loads(urllib.parse.unquote(user_str))
                return int(parsed_user.get("id") or 0)
            # Пробуем как JSON (весь initData бывает JSON-строкой).
            try:
                obj = json.loads(init_data)
                if isinstance(obj, dict):
                    u = obj.get("user") or {}
                    if isinstance(u, dict):
                        return int(u.get("id") or 0)
            except Exception:
                pass
    except Exception:
        pass
    return 0


async def _api_webapp_pay(request):
    """Создаёт платёж ЮKassa для тарифа и возвращает confirmation_url + цены.

    GET/POST /api/webapp_pay?user_id=...&item=pack_10|10|...
    POST-тело (JSON): {"user_id": ..., "pack"/"tariff"/"plan"/"id": "pack_30"|30|...}
    user_id берётся из (приоритет): JSON/query user_id, query ?uid=...,
    заголовка X-Telegram-Init-Data (поле user.id).
    При успехе: {"ok": true, "confirmation_url": ..., "amount": ...}
    При ошибке: {"ok": false, "error": "точный текст ответа API ЮKassa"}
    """
    from aiohttp import web
    q = request.query

    # 1) user_id: query ?user_id / JSON user_id / query ?uid= / X-Telegram-Init-Data
    user_id = 0
    get_val = None
    if request.method == "POST":
        try:
            get_val = await request.json()
        except Exception:
            get_val = {}
    logger.info("[WEBAPP_PAY] path=%s method=%s query=%s body=%s",
                request.path, request.method, dict(q), get_val)

    def _p(*keys, source=None):
        for k in keys:
            v = None
            if source is not None and isinstance(source, dict):
                v = source.get(k)
            elif isinstance(get_val, dict) and k in get_val:
                v = get_val.get(k)
            elif q.get(k):
                v = q.get(k)
            if v is not None:
                return v
        return None

    try:
        user_id = int(_p("user_id") or 0)
    except Exception:
        user_id = 0
    if not user_id:
        try:
            user_id = int(q.get("uid", "0") or 0)
        except Exception:
            user_id = 0
    if not user_id:
        init_data = request.headers.get("X-Telegram-Init-Data") or ""
        if not init_data and isinstance(get_val, dict):
            init_data = (get_val.get("initData") or get_val.get("init_data") or "")
        if init_data:
            user_id = _user_id_from_init_data(init_data)

    # 2) тариф: pack / tariff / plan / id / item (в любом из источников)
    item = _p("pack", "tariff", "plan", "id", "item") or ""
    norm_item = _norm_pack_id(item)
    if user_id and norm_item in PACK_PLAN:
        price = _tier_price(norm_item)
        label = _tier_label(norm_item)
        result = await create_yookassa_payment(user_id, norm_item, price, f"{BOT_NAME}: {label}")
        if result.get("confirmation_url"):
            return web.json_response({"ok": True, "confirmation_url": result["confirmation_url"],
                                      "amount": price, "item": norm_item})
        # ЮKassa вернула ошибку — возвращаем точный text (description/code) из
        # ответа API прямо в поле "error", чтобы его сразу было видно в Mini App.
        error = result.get("error") or "Оплата недоступна."
        logger.error("ЮKassa webapp_pay error (user=%s item=%s): %s", user_id, norm_item, error)
        return web.json_response({"ok": False, "error": error})
    return web.json_response(
        {"ok": False, "error": "Не передан user_id и/или неизвестный тариф.",
         "p3": get_price_3d(), "p7": get_price_7d(), "p30": get_price_30d(), "p90": get_price_90d(),
         "status": access_text_for(user_id) if user_id else "",
         "days": _webapp_days(user_id) if user_id else "7"})


PACK_PLAN = {
    "pack_10": {"price": 590, "coins": 6, "label": "💑 Пара + старт (6 ✦)"},
    "pack_30": {"price": 1290, "coins": 30, "label": "🔥 Хит / 30 образов (30 ✦)"},
    "pack_75": {"price": 690, "coins": 21, "label": "🎬 Живые видео 9:16 (21 ✦)"},
    "pack_200": {"price": 990, "coins": 20, "label": "✨ Стандарт (20 ✦)"},
}
# Синонимы «короткого» ID пакета: 10 / 30 / 75 / 200 -> pack_*
_PACK_ID_ALIAS = {str(v["coins"]): k for k, v in PACK_PLAN.items()}


def _norm_pack_id(item) -> str:
    """Приводит ID пакета к каноническому виду pack_XX.

    Принимает как `pack_10`, так и числовой ID `10` (и любые их варианты),
    возвращает `pack_10`..`pack_200` либо исходное значение, если пакет не найден.
    """
    s = str(item or "").strip().lower()
    if s in PACK_PLAN:
        return s
    if s in _PACK_ID_ALIAS:
        return _PACK_ID_ALIAS[s]
    digits = re.sub(r"\D", "", s)
    if digits and digits in _PACK_ID_ALIAS:
        return _PACK_ID_ALIAS[digits]
    return s


def _tier_price(item) -> int:
    plan = PACK_PLAN.get(_norm_pack_id(item)) or {}
    return int(plan.get("price") or 0)


def _tier_label(item) -> str:
    plan = PACK_PLAN.get(_norm_pack_id(item)) or {}
    return plan.get("label") or _norm_pack_id(item)


def _pack_coins(item_type: str) -> int:
    plan = PACK_PLAN.get(_norm_pack_id(item_type)) or {}
    return int(plan.get("coins") or 0)


async def _api_webapp_init(request):
    """GET /api/webapp_init — быстрая инициализация Mini App.

    Устанавливает user_id из query ?user_id/uid=..., X-Telegram-Init-Data заголовка
    либо POST-тела initData/uid. Для владельца/админа возвращает is_admin=True,
    unlimited=True и balance=999999, чтобы шапка показывала «∞ ✦» безотказно.
    """
    from aiohttp import web
    q = request.query
    get_val = None
    if request.method == "POST":
        try:
            get_val = await request.json()
        except Exception:
            get_val = {}

    user_id = 0
    username = ""
    for src in (get_val, dict(q)):
        if not isinstance(src, dict):
            continue
        for k in ("user_id", "uid", "id"):
            v = src.get(k)
            if v is not None and str(v).strip().lstrip("-").isdigit():
                user_id = int(v)
                break
        if user_id:
            break
    if not user_id:
        init_data = request.headers.get("X-Telegram-Init-Data") or ""
        if not init_data and isinstance(get_val, dict):
            init_data = (get_val.get("initData") or get_val.get("init_data") or "")
        if init_data:
            user_id = _user_id_from_init_data(init_data)
            username = _username_from_init_data(init_data)

    # Владелец по username @iyitwe: регистрируем его user_id и даём полный безлимит.
    owner_by_username = _register_owner_by_username(user_id, username)
    _load_owner_by_username()

    admin = bool(user_id and (is_admin(user_id) or owner_by_username))
    balance = 999999 if admin else 1
    if not admin:
        u = get_user_by_id(user_id) or {}
        balance = int(u.get("gens_left") if u.get("gens_left") is not None else 1)
    return web.json_response({
        "user_id": user_id,
        "is_admin": admin,
        "unlimited": admin,
        "balance": balance,
        "p3": get_price_3d(), "p7": get_price_7d(), "p30": get_price_30d(), "p90": get_price_90d(),
        "style_counters": get_style_counters(),
    })


async def _api_webapp_profile(request):
    """GET /api/webapp_profile?user_id=... — реальные данные пользователя из БД.

    Возвращает: plan, remaining_text, referrals_count, ref_link, цены тарифов, username/id/first_name.
    """
    from aiohttp import web
    q = request.query
    try:
        user_id = int(q.get("user_id", "0") or 0)
    except Exception:
        user_id = 0
    if not user_id:
        # Резерв: user_id из X-Telegram-Init-Data заголовка.
        init_data = request.headers.get("X-Telegram-Init-Data") or ""
        if init_data:
            user_id = _user_id_from_init_data(init_data)
    # Владелец по username @iyitwe: регистрируем его user_id при первом запросе.
    if user_id:
        init_data = request.headers.get("X-Telegram-Init-Data") or ""
        if init_data:
            uname = _username_from_init_data(init_data)
            if uname:
                _register_owner_by_username(user_id, uname)
    if not user_id:
        return web.json_response({"error": "no_user", "p7": get_price_7d(),
                                  "p30": get_price_30d(), "p90": get_price_90d()})
    user = get_user_by_id(user_id) or {}
    cd = format_access_countdown(user_id)

    # Определяем статус/остаток времени.
    if is_admin(user_id):
        plan_label = "Активная подписка (владелец)"
        remaining = "не ограничен"
    else:
        now = datetime.now(MIASS_TZ)
        end = None
        if cd.get("active"):
            try:
                end = datetime.fromisoformat(cd["ends"].split(" в ")[0].replace(".", "-").replace("-", "-")) if cd.get("ends") else None
            except Exception:
                end = None
        if user.get("plan") == "trial" and user.get("trial_until"):
            try:
                end = datetime.fromisoformat(user["trial_until"]).astimezone(MIASS_TZ)
            except Exception:
                end = None
        if cd.get("kind") == "plan" and user.get("plan_until"):
            try:
                end = datetime.fromisoformat(user["plan_until"]).astimezone(MIASS_TZ)
            except Exception:
                pass
        if end and end > now:
            left = end - now
            d = left.days; h = left.seconds // 3600; m = (left.seconds % 3600) // 60
            if d > 0:
                remaining = f"{d} дн. {h} ч."
            elif h > 0:
                remaining = f"{h} ч. {m} мин."
            else:
                remaining = f"{m} мин."
            if cd.get("kind") == "plan":
                plan_label = "Активная подписка"
            else:
                plan_label = "Бесплатный тест-драйв 24ч"
        else:
            remaining = "0 ч."
            plan_label = "Доступ завершён"

    referrals = int(user.get("ref_count") or 0)
    ref_link = referral_link(user_id)
    first_name = user.get("first_name") or "Пользователь"
    username = user.get("username") or ""
    gens = (999999 if is_admin(user_id)
            else int(user.get("gens_left") if user.get("gens_left") is not None else 1))

    return web.json_response({
        "user_id": user_id,
        "first_name": first_name,
        "username": username,
        "plan": user.get("plan") or "trial",
        "plan_label": "Баланс генераций",
        "remaining_text": remaining,
        "gens_left": gens,
        "referrals_count": referrals,
        "ref_link": ref_link,
        "email": get_user_email(user_id),
        "is_admin": bool(is_admin(user_id)),
        "unlimited": bool(is_admin(user_id)),
        "custom_covers": _list_custom_covers(),
        "avg_rating": round(get_avg_rating(), 1),
        "reviews": [dict(r) for r in get_latest_reviews(5)],
        "history": get_user_history(user_id, 8),
        "p3": get_price_3d(),
        "p7": get_price_7d(),
        "p30": get_price_30d(),
        "p90": get_price_90d(),
        "packages": [
            {"item": "pack_10", "stars": 6, "price": 590, "name": "Пара + старт"},
            {"item": "pack_75", "stars": 21, "price": 690, "name": "Живые видео 9:16"},
            {"item": "pack_200", "stars": 20, "price": 990, "name": "Стандарт"},
            {"item": "pack_30", "stars": 30, "price": 1290, "name": "Хит / 30 образов"},
        ],
        "tier_prices": {
            "pack_10": 590, "pack_75": 690, "pack_200": 990, "pack_30": 1290,
        },
        "tariffs": [
            {"item": "3d", "days": 3, "price": get_price_3d(), "name": "Экспресс 3 дня"},
            {"item": "7d", "days": 7, "price": get_price_7d(), "name": "Базовый 7 дней"},
            {"item": "30d", "days": 30, "price": get_price_30d(), "name": "Максимум 30 дней"},
            {"item": "90d", "days": 90, "price": get_price_90d(), "name": "PRO 90 дней"},
        ],
    })


async def _api_webapp_run(request):
    """Выполняет задачу из Mini App: картинка, обработка фото, документ Word, гороскоп.

    Поддерживает и JSON, и multipart/form-data (для загрузки фото).
    Проверяет активный доступ; при его отсутствии присылает в чат кнопку оплаты тарифа.
    """
    from aiohttp import web
    import io as _io
    user_id = 0
    action = ""
    prompt = ""
    genre = ""
    track_type = ""
    style_id = ""
    photo_bytes = None
    photo2_bytes = None
    try:
        ctype = request.headers.get("Content-Type", "")
        if "application/json" in ctype:
            body = await request.json()
            user_id = int(body.get("user_id", 0) or 0)
            action = (body.get("action", "") or "").strip()
            prompt = (body.get("prompt", "") or "").strip()
            genre = (body.get("genre", "") or "").strip()
            track_type = (body.get("track_type", "") or "").strip()
            style_id = (body.get("style_id", "") or "").strip()
        else:
            reader = await request.multipart()
            while True:
                part = await reader.next()
                if part is None:
                    break
                name = part.name
                if name == "user_id":
                    user_id = int((await part.read()).decode("utf-8", "ignore").strip() or 0)
                elif name == "action":
                    action = (await part.read()).decode("utf-8", "ignore").strip()
                elif name == "prompt":
                    prompt = (await part.read()).decode("utf-8", "ignore").strip()
                elif name == "genre":
                    genre = (await part.read()).decode("utf-8", "ignore").strip()
                elif name == "track_type":
                    track_type = (await part.read()).decode("utf-8", "ignore").strip()
                elif name == "style_id":
                    style_id = (await part.read()).decode("utf-8", "ignore").strip()
                elif name == "photo":
                    photo_bytes = await part.read()
                elif name == "photo2":
                    photo2_bytes = await part.read()
    except Exception as exc:
        logger.warning("webapp_run parse: %s", exc)
        return web.json_response({"ok": False, "error": "parse"}, status=400)

    # Резерв: если user_id не пришёл в теле — берём из X-Telegram-Init-Data.
    if not user_id:
        init_data = request.headers.get("X-Telegram-Init-Data") or ""
        if init_data:
            user_id = _user_id_from_init_data(init_data)
    # Владелец по username @iyitwe: регистрируем его user_id при первом запросе.
    if user_id:
        init_data = request.headers.get("X-Telegram-Init-Data") or ""
        if init_data:
            uname = _username_from_init_data(init_data)
            if uname:
                _register_owner_by_username(user_id, uname)

    if not user_id or not action:
        return web.json_response({"ok": False, "error": "bad_req"}, status=400)

    # Доступ: монетизация построена на балансе генераций ✦. Пока у пользователя
    # (не админа) есть хотя бы 1 ✦ (gens_left >= 1) — доступ открыт, никакие
    # сообщения об окончании пробного периода/доступа ему не приходят. Сообщение
    # об исчерпании бесплатной ✦ шлётся только по факту её использования (см.ниже).
    user = get_user_by_id(user_id) or {}
    gens_left = 0
    try:
        gens_left = int(user.get("gens_left") if user.get("gens_left") is not None else 0)
    except Exception:
        gens_left = 0
    has = is_admin(user_id) or gens_left >= 1
    if not has:
        # Баланс исчерпан: сообщение об этом НЕ отправляется само по себе. Клиенту
        # лишь сообщаем, что нужна оплата (витрина тарифов откроется на его стороне).
        return web.json_response({"ok": False, "limit_reached": True, "gens_left": 0,
                                  "message": TARIFF_END_MSG})

    # Базовый фильтр запрещённых запросов (п. 4 Оферты) — ДО списания ✦.
    if prompt and _is_forbidden_request(prompt):
        try:
            await bot.send_message(user_id, "⚠️ Запрос нарушает правила сервиса (п. 4 Оферты). "
                                            "Генерация не выполнена, ✦ не списаны.")
        except Exception:
            pass
        return web.json_response({"ok": False, "forbidden": True,
                                  "message": "⚠️ Запрос нарушает правила сервиса (п. 4 Оферты)"})

    # Железное списание коина ДО старта фоновой задачи (кроме админа).
    # Блокируем параллельные запросы от одного user_id (защита от двойного нажатия).
    animate_charge = (action in ("animate", "animate_photo", "ephoto_live", "trend_video", "tvt"))
    pair_charge = (action in ("pair", "pair_photo"))
    video_cost = 3 if animate_charge else 0
    pair_cost = 5 if pair_charge else 0
    cost = video_cost or pair_cost or 1
    new_gens = None
    if action != "horo":
        if not _gen_lock(user_id):
            return web.json_response({"ok": False, "error": "busy",
                                      "message": "⏳ Вы уже генерируете. Подождите завершения."})
        try:
            if animate_charge:
                new_gens = spend_cnt(user_id, 3)
            elif pair_charge:
                new_gens = spend_cnt(user_id, 5)
            else:
                new_gens = spend_gen(user_id)
        finally:
            _gen_unlock(user_id)
        if new_gens <= 0 and not is_admin(user_id):
            try:
                await bot.send_message(user_id, TARIFF_END_MSG, reply_markup=tariff_packs_inline())
            except Exception as exc:
                logger.warning("webapp_run limit msg: %s", exc)
            return web.json_response({"ok": False, "limit_reached": True, "gens_left": 0,
                                      "message": TARIFF_END_MSG})

    job_id = _new_job_id()
    charged = (new_gens if isinstance(new_gens, int) and action != "horo" else None)
    _JOBS[job_id] = {"status": "running"}
    if charged is not None and not is_admin(user_id):
        _JOBS[job_id]["charged_user"] = user_id
    _JOBS[job_id]["charged_cost"] = cost
    if not is_admin(user_id) and isinstance(new_gens, int) and action != "horo":
        _JOBS[job_id]["charged_remaining"] = new_gens
    _start_job(job_id, _run_webapp_task(user_id, action, prompt, photo_bytes, photo2_bytes, genre, track_type, job_id, style_id))
    gens_resp = new_gens if (action != "horo" and not is_admin(user_id)) else None
    resp = {"ok": True, "job_id": job_id}
    if gens_resp is not None:
        resp["gens_left"] = gens_resp
    return web.json_response(resp)


async def _run_webapp_task(user_id: int, action: str, prompt: str, photo_bytes, photo2_bytes=None, genre="", track_type="", job_id="", style_id=""):  # type: ignore[no-untyped-def]
    """Фоновая часть /api/webapp_run: генерирует результат и шлёт в чат.

    Потому что AI/image-генерация может длиться десятки секунд — работаем в фоне,
    чтобы не держать HTTP-запрос открытым (иначе webapp «зависает на 95%»).

    Возвращает True при успешной генерации и False при техническом сбое
    (тогда _start_job возвращает списанный коин).
    """
    from aiohttp import web  # noqa: F401
    import io as _io  # noqa: F401
    b = admin_user() or bot
    ok = False

    if action == "photo":
        p = prompt or "красивая детальная иллюстрация"
        try:
            await b.send_chat_action(chat_id=user_id, action="upload_photo")
            img = await _generate_image_bytes(p)
            if img:
                _save_result_image(job_id, img)
                await b.send_photo(chat_id=user_id, photo=BufferedInputFile(img, filename="art.jpg"),
                                   caption=_done_caption(user_id, job_id, "🎨 Готово!\n**Запрос:** " + p[:120]))
                ok = True
            else:
                await b.send_message(user_id, "⚠️ Не удалось нарисовать. Попробуй описать проще.")
        except Exception as exc:
            logger.exception("webapp photo")

    elif action == "ephoto":
        if photo_bytes:
            try:
                await b.send_chat_action(chat_id=user_id, action="upload_photo")
                style = prompt or "studio glamour portrait"
                img_bytes = await _style_user_photo(photo_bytes, style)
                if img_bytes:
                    _save_result_image(job_id, img_bytes)
                    await b.send_photo(chat_id=user_id,
                                       photo=BufferedInputFile(img_bytes, filename="styled.jpg"),
                                       caption=_done_caption(user_id, job_id, "🖼 **Ваше стилизованное фото готово!**\nСтиль: " + style[:120]))
                    ok = True
                else:
                    # Резерв: хотя бы текстовый анализ фото.
                    res = await _analyze_photo_bytes(photo_bytes, style)
                    await b.send_message(user_id, "🖼 **Обработка вашего фото:**\n\n" + (res or "Готово!"))
            except Exception as exc:
                logger.exception("webapp ephoto")
                try:
                    await b.send_message(user_id, "⚠️ Не удалось обработать фото.")
                except Exception:
                    pass
        else:
            await b.send_message(user_id, "🖼 Пришли мне своё фото прямо в чат, и опиши, что сделать: "
                                          "(стиль, фильтр, фон, улучшение)")

    elif action in ("animate", "animate_photo", "ephoto_live"):
        # 🎬 «Оживить фото»: 5-сек видео 9:16 из одного фото через Polza.ai.
        if not photo_bytes:
            await b.send_message(user_id, "🎬 Для оживления фото пришли мне свою фотографию.")
        else:
            try:
                await b.send_chat_action(chat_id=user_id, action="upload_video")
                animate_prompt = prompt or "лёгкая улыбка и взгляд в камеру, плавное живое движение"
                mp4 = await _polza_animate_video(photo_bytes, animate_prompt)
                if mp4 and len(mp4) > 4000:
                    _save_mp4_result(job_id, mp4)
                    await b.send_video(chat_id=user_id, video=BufferedInputFile(mp4, filename="animate.mp4"),
                                       width=720, height=1280,
                                       caption=_done_caption(user_id, job_id, "🎬 **Ваше фото ожило!**\nВидео 9:16 готово."))
                    _spawn(_log_gen(user_id, "animate", "Оживить фото"))
                    ok = True
                else:
                    await b.send_message(user_id, "⚠️ Не удалось оживить фото. Попробуй другое фото или попозже.")
            except Exception as exc:
                logger.exception("webapp animate")
                try:
                    await b.send_message(user_id, "⚠️ Не удалось оживить фото.")
                except Exception:
                    pass

    elif action in ("trend_video", "tvt"):
        # 🔥 «Тренды 9:16 (по тексту)»: смешное/трендовое вертикальное видео 9:16
        # без загрузки фото — только по текстовому описанию через Polza.ai.
        if not prompt:
            await b.send_message(user_id, "🔥 Напиши, что должно происходить в трендовом видео 9:16.")
        else:
            try:
                await b.send_chat_action(chat_id=user_id, action="upload_video")
                mp4 = await _polza_text_to_video(prompt)
                if mp4 and len(mp4) > 4000:
                    _save_mp4_result(job_id, mp4)
                    await b.send_video(chat_id=user_id, video=BufferedInputFile(mp4, filename="trends.mp4"),
                                       width=720, height=1280,
                                       caption=_done_caption(user_id, job_id,
                                                             "🔥 **Трендовое видео 9:16 готово!**\n" + prompt[:120]))
                    _spawn(_log_gen(user_id, "video", "Тренды 9:16: " + prompt[:60]))
                    ok = True
                else:
                    await b.send_message(user_id, "⚠️ Не удалось сгенерировать видео. Попробуй иначе описать сюжет или чуть позже.")
            except Exception as exc:
                logger.exception("webapp trend_video")
                try:
                    await b.send_message(user_id, "⚠️ Не удалось сгенерировать трендовое видео.")
                except Exception:
                    pass

    elif action == "copy_style":
        # «Промпт из картинки»: загруженное фото — референс. Vision снимает описание
        # стиля/композиции/настроения, затем генерируем фотореалистичный образ.
        if photo_bytes:
            try:
                await b.send_chat_action(chat_id=user_id, action="upload_photo")
                style_desc = await _analyze_photo_bytes(
                    photo_bytes,
                    "Excellent. Describe this image as an AI photography prompt on English: "
                    "subject, outfit, pose, location, lighting, mood, lens. Up to 25 words.")
                if not style_desc or "не удалось" in style_desc:
                    style_desc = prompt or "editorial fashion portrait"
                extra = prompt or ""
                combined = f"{extra} {style_desc}".strip() if extra else style_desc
                img_bytes = await _generate_image_bytes(combined)
                if img_bytes:
                    _save_result_image(job_id, img_bytes)
                    await b.send_photo(chat_id=user_id,
                                       photo=BufferedInputFile(img_bytes, filename="copy_style.jpg"),
                                       caption=_done_caption(user_id, job_id, "🖼 **Образ в стиле вашей картинки готов!**\nСтиль: " + combined[:120]))
                    ok = True
                else:
                    res = await _analyze_photo_bytes(photo_bytes, "Опиши этот образ кратко.")
                    await b.send_message(user_id, "🖼 **Стиль картинки:**\n\n" + (res or "Готово!"))
            except Exception as exc:
                logger.exception("webapp copy_style")
                try:
                    await b.send_message(user_id, "⚠️ Не удалось повторить стиль по картинке.")
                except Exception:
                    pass
        else:
            await b.send_message(user_id, "🖼 Загрузи картинку-референс, и я повторю её стиль "
                                          "в фотореалистичном образе.")

    elif action == "music":
        # 🎵 Музыка и песни: текст песни через GigaChat + обложка трека + озвучка.
        try:
            await b.send_chat_action(chat_id=user_id, action="record_voice")
            theme = prompt or "о любви"
            g = genre or "Поп"
            with_words = (track_type or "words") != "instrumental"
            # 1) Текст песни (припев + куплет) через GigaChat.
            raw = await _compose_song(theme, g)
            if not raw:
                raise RuntimeError("GigaChat music fail")
            # 2) Обложка трека.
            cover = await _generate_image_bytes(
                f"music album cover art, {g}, vibrant gradient, musical notes, stylish, square")
            sent_video = False
            try:
                # 3) Короткий клип с текстом и озвучкой (TTS).
                mp4 = await _build_song_clip(raw, g, cover)
                if mp4 and os.path.getsize(mp4) > 3000:
                    await b.send_video(chat_id=user_id, video=FSInputFile(mp4),
                                       caption=_done_caption(user_id, job_id,
                                           f"🎵 **Песня · {g}**\n\n{raw[:900]}\n\n_Формат: инструментал_"
                                           if not with_words else
                                           f"🎵 **Песня · {g}**\n\n{raw[:900]}"))
                    _spawn(_del_file_after(mp4))
                    sent_video = True
                    ok = True
            except Exception as exc:
                logger.warning("song clip fail: %s", exc)
            if not sent_video:
                # Если клип не собрался — просто обложка + текст.
                if cover:
                    await b.send_photo(chat_id=user_id, photo=BufferedInputFile(cover, filename="song.jpg"),
                                       caption=_done_caption(user_id, job_id, f"🎵 **Песня · {g}**\n\n{raw[:900]}"))
                    ok = True
                else:
                    await b.send_message(user_id, f"🎵 **Твоя песня · {g}**\n\n{raw[:1000]}")
        except Exception as exc:
            logger.exception("webapp music")
            try:
                await b.send_message(user_id, "⚠️ Не удалось сочинить песню. Попробуй ещё раз.")
            except Exception:
                pass

    elif action == "product_card":
        # 🛍 Карточка товара: продающая инфографика с фото товара и преимуществами.
        try:
            name = (prompt or "").split(" | ")[0] or "Товар"
            benefits_part = ((prompt or "").split(" | ")[1] if " | " in (prompt or "") else "") or "Высокое качество, быстрая доставка, доступная цена"
            img = await _build_product_card(photo_bytes, name, benefits_part)
            if img:
                _save_result_image(job_id, img)
                await b.send_photo(chat_id=user_id, photo=BufferedInputFile(img, filename="card.jpg"),
                                   caption=_done_caption(user_id, job_id, "🛍 **Карточка товара готова!**\nМожно публиковать на Wildberries, Ozon и в соцсети."))
                _spawn(_log_gen(user_id, "edit", f"Карточка товара: {name[:40]}"))
                ok = True
            else:
                await b.send_message(user_id, "⚠️ Не удалось создать карточку товара.")
        except Exception as exc:
            logger.exception("webapp product_card")
            try:
                await b.send_message(user_id, "⚠️ Не удалось создать карточку товара.")
            except Exception:
                pass

    elif action == "tiktok_video":
        # Видео для TikTok / Shorts: сценарий 3 сцены → 3 фото 720x1280 →
        # субтитры + озвучка + ffmpeg zoompan → отправка в чат.
        try:
            await b.send_chat_action(chat_id=user_id, action="upload_video")
            mp4 = await _build_tiktok_video(prompt or "короткая смешная история", gender="")
            if mp4 and os.path.getsize(mp4) > 4000:
                await b.send_video(chat_id=user_id, video=FSInputFile(mp4),
                                   caption=_done_caption(user_id, job_id, "🎬 **Твоё TikTok-видео готово!**"))
                _spawn(_log_gen(user_id, "video", "Видео TikTok: " + (prompt or "")[:60]))
                _spawn(_del_file_after(mp4))
                ok = True
            else:
                await b.send_message(user_id, "⚠️ Не удалось собрать видео. Попробуй ещё раз.")
        except Exception as exc:
            logger.exception("webapp tiktok_video")
            try:
                await b.send_message(user_id, "⚠️ Не удалось собрать видео.")
            except Exception:
                pass

    elif action in ("pair", "pair_photo"):
        # 💑 Парное фото: объединяем два фото в романтичный снимок пары.
        if not photo_bytes or not photo2_bytes:
            await b.send_message(user_id, "💑 Загрузите оба фото (ваше и партнёра), чтобы создать парный снимок.")
        else:
            try:
                await b.send_chat_action(chat_id=user_id, action="upload_photo")
                pair_prompt = prompt or "романтичный снимок пары вместе, нежный кадр"
                img_bytes = await _make_pair_photo(photo_bytes, photo2_bytes, pair_prompt)
                if img_bytes:
                    _save_result_image(job_id, img_bytes)
                    await b.send_photo(chat_id=user_id,
                                       photo=BufferedInputFile(img_bytes, filename="pair.jpg"),
                                       caption=_done_caption(user_id, job_id, "💑 **Ваш парный снимок готов!**"))
                    _spawn(_log_gen(user_id, "pair", "Парное фото"))
                    ok = True
                else:
                    await b.send_message(user_id, "⚠️ Не удалось создать парное фото. Попробуйте другие фото или позже.")
            except Exception as exc:
                logger.exception("webapp pair")
                try:
                    await b.send_message(user_id, "⚠️ Не удалось создать парное фото.")
                except Exception:
                    pass

    elif action == "horo":
        try:
            sign = get_zodiac(user_id)
            if not sign:
                await b.send_message(user_id, "🔮 Выбери свой знак зодиака в чате (/horoscope).")
            else:
                await b.send_chat_action(chat_id=user_id, action="typing")
                text = await _generate_horoscope(sign)
                await b.send_message(user_id, f"🔮 **Гороскоп ({sign})**\n\n{text}", parse_mode="HTML")
                ok = True
        except Exception as exc:
            logger.exception("webapp horo")

    if ok and style_id and str(style_id).startswith("s"):
        # Честный счётчик стилей: считаем только реально завершившиеся успешные генерации.
        bump_style_counter(str(style_id))

    return ok


async def _api_webapp_bonus(request):
    """POST /api/webapp_bonus — ежедневный бонус (+3 часа, кулдаун 24ч)."""
    from aiohttp import web
    try:
        body = await request.json()
        user_id = int(body.get("user_id", 0) or 0)
    except Exception:
        return web.json_response({"ok": False, "error": "bad_req"}, status=400)
    if not user_id:
        return web.json_response({"ok": False, "error": "no_user"}, status=400)
    res = claim_daily_bonus(user_id)
    return web.json_response({"ok": res.get("ok"), "hint": res.get("hint", "")})


async def _api_webapp_review(request):
    """POST /api/webapp_review — оценка 1-5 звёзд + отзыв. Пересылает админу."""
    from aiohttp import web
    try:
        body = await request.json()
        user_id = int(body.get("user_id", 0) or 0)
        rating = int(body.get("rating", 0) or 0)
        text = (body.get("text", "") or "").strip()
    except Exception:
        return web.json_response({"ok": False, "error": "bad_req"}, status=400)
    if not user_id or not (1 <= rating <= 5):
        return web.json_response({"ok": False, "error": "no_user"}, status=400)
    add_user_review(user_id, rating, text)
    avg = get_avg_rating()
    return web.json_response({"ok": True, "avg": round(avg, 1),
                              "reviews": [dict(r) for r in get_latest_reviews(5)]})


async def _api_webapp_support(request):
    """POST /api/webapp_support — пересылает обращение из Mini App лично владельцу.

    Сообщение отправляется напрямую на ADMIN_ID (резервно OWNER_ID) через
    bot.send_message, с inline-кнопкой «✍️ Ответить клиенту», чтобы владелец мог
    сразу написать ответ в чате бота.
    """
    from aiohttp import web
    try:
        body = await request.json()
        user_id = int(body.get("user_id", "0") or 0)
        text = (body.get("text", "") or "").strip()
    except Exception:
        return web.json_response({"ok": False, "error": "bad_req"}, status=400)
    if not user_id:
        return web.json_response({"ok": False, "error": "no_user"}, status=400)
    if not text:
        return web.json_response({"ok": False, "error": "empty_text"}, status=400)
    u = get_user_by_id(user_id) or {"first_name": "?", "username": ""}
    name = (u.get("first_name") or "Без имени").strip() or "Без имени"
    uname = u.get("username")
    user_ref = f"@{uname}" if uname else f"tg://user?id={user_id}"
    msg = (f"🆘 **Обращение в поддержку**\n"
           f"👤 Имя: {name}\n"
           f"🔗 {user_ref}\n"
           f"🆔 ID: <code>{user_id}</code>\n\n"
           f"💬 Вопрос:\n{text[:2000]}")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✍️ Ответить клиенту",
                              callback_data=f"reply_user:{user_id}")]
    ])
    target = _owner_target()
    b = admin_user()
    sent = False
    if b and target:
        try:
            await b.send_message(target, msg, parse_mode="HTML", reply_markup=kb,
                                 disable_notification=False)
            sent = True
        except Exception as exc:
            logger.error("Владельцу не отправить обращение в поддержку: %s", exc)
    if not sent and b and ADMIN_ID and ADMIN_ID != 0 and OWNER_ID and OWNER_ID != ADMIN_ID:
        try:
            await b.send_message(OWNER_ID, msg, parse_mode="HTML", reply_markup=kb,
                                 disable_notification=False)
            sent = True
        except Exception as exc:
            logger.error("Обращение владельцу (OWNER_ID) не отправлено: %s", exc)
    # Fallback: если никого не настроили, сообщение публикуем в журнал и
    # не блокируем пользователя.
    if not sent:
        logger.warning("Обращение в поддержку от user_id=%s не доставлено (админ не настроен): %s", user_id, text[:200])
    return web.json_response({"ok": True})


async def _api_webapp_email(request):
    """POST /api/webapp_email — сохранить email пользователя."""
    from aiohttp import web
    try:
        body = await request.json()
        user_id = int(body.get("user_id", 0) or 0)
        email = (body.get("email", "") or "").strip()
    except Exception:
        return web.json_response({"ok": False, "error": "bad_req"}, status=400)
    if not user_id or not email or "@" not in email:
        return web.json_response({"ok": False, "error": "bad_email"}, status=400)
    save_user_email(user_id, email)
    return web.json_response({"ok": True, "email": email})


async def _api_webapp_promo(request):
    """POST /api/webapp_promo — активация промокода из Mini App."""
    from aiohttp import web
    try:
        body = await request.json()
        user_id = int(body.get("user_id", 0) or 0)
        code = (body.get("code", "") or "").strip()
    except Exception:
        return web.json_response({"ok": False, "error": "bad_req"}, status=400)
    if not user_id or not code:
        return web.json_response({"ok": False, "error": "bad_code"}, status=400)
    msg = apply_promocode(user_id, code)
    ok = "активирован" in msg.lower() or "начислено" in msg.lower()
    return web.json_response({"ok": ok, "message": msg})


# ============================== ОНЛАЙН-ЧАТ ПОДДЕРЖКИ (сайт) ==============================
#
# Часть 1 — In-memory сессии онлайн-чата. Каждый сеанс хранится по session_id, сообщения
# нумеруются последовательно (seq), чтобы сайт мог запрашивать только новые. Лонг-поллинг
# реализуется через asyncio.Event, поэтому ответ владельца появляется в окне почти мгновенно.
_ONLINE_SESSIONS = {}  # session_id -> {"messages": [..], "seq": int}
_ONLINE_READY = {}     # session_id -> asyncio.Event (сигнал о новом сообщении)
_ONLINE_LOCKS = {}     # session_id -> asyncio.Lock

# Сквозной счётчик номеров тикетов (бот + сайт). Стартуем с разумного числа.
_next_ticket_counter = [101]
_TICKET_LOCK = asyncio.Lock()
# Последний номер тикета, созданный пользователем из бота (для подстановки в ответ поддержки).
_USER_TICKET_NO: dict = {}


def _next_ticket_no() -> int:
    """Возвращает следующий номер тикета (#101, #102, ...)."""
    global _next_ticket_counter
    try:
        n = _next_ticket_counter[0]
        _next_ticket_counter[0] += 1
        return n
    except Exception:
        return 101

_CHAT_KB = [
    (["тариф", "цен", "стоим", "сколько стоит", "пакет", "оплат", "юкасса", "чек", "нпд", "₽", "купить", "прайс"],
     "Популярные пакеты: 💑 Пара + старт 6 ✦ — 590 ₽, 🎬 Живые видео 9:16 21 ✦ — 690 ₽, "
     "✨ Стандарт 20 ✦ — 990 ₽ и 🔥 Хит / 30 образов 30 ✦ — 1 290 ₽ (самый выгодный). Оплата через ЮKassa, "
     "на каждую оплату формируется официальный чек по НПД. Выбрать можно прямо в боте →"),
    (["селфи", "какое фото", "какой свет", "лучший результат", "загрузить", "очки", "размыт", "качес"],
     "Для результата «как с обложки» выбирайте фото с хорошим дневным светом, лицо крупно и без "
     "тёмных очков. Смотрите прямо или вполоборота, избегайте размытия — тогда образ выйдет максимально чётким."),
    (["кто создал", "кто тебя создал", "нейрофрейм", "студия", "кто ты", "команда", "о вас", "about", "разработ"],
     "Меня и ИИ-фотостудию NeuroBot AI создала команда проекта NeuroBot AI. Мы онлайн — задайте "
     "любой вопрос прямо здесь!"),
    (["бесплат", "попробовать", "старт", "первый", "бонус", "промо", "пробн", "друга", "друг"],
     "При первом старте вам начисляется 1 бесплатная ✦ — это ровно одна бесплатная генерация. "
     "А за каждого приглашённого друга мы начисляем ещё +2 ✦. Попробуйте прямо сейчас в боте!"),
    (["не сгенерировалось", "ошибка", "не работает", "сбой", "вернуть", "не получил", "поддержк", "проблема", "тикет", "не вышло"],
     "Не переживайте! При техническом сбое, из-за которого результат не получен, списанные ✦ "
     "возвращаются на баланс автоматически. Если нужна помощь — по кнопке «🎫 Оставить тикет» "
     "или напишите, и живой специалист ответит прямо здесь."),
    (["видео", "9:16", "сторис", "рилс", "reels", "клип", "парный", "пары", "вдвоём", "двоих"],
     "Да! Доступны парные образы для двоих (1 парное фото — 5 ✦) и живые видео в вертикальном "
     "формате 9:16 (3 ✦ за видео) — готовый контент для сторис и коротких роликов, создаётся по одному селфи за 15 секунд."),
]


def _chat_auto_answer(text: str):
    """Возвращает автоответ на базовые вопросы либо None (тогда сообщение уходит владельцу)."""
    t = (text or "").lower()
    for keys, html in _CHAT_KB:
        for k in keys:
            if k in t:
                return html
    return None


def _online_lock(session_id: str) -> asyncio.Lock:
    lock = _ONLINE_LOCKS.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _ONLINE_LOCKS[session_id] = lock
    return lock


def _online_session(session_id: str) -> dict:
    s = _ONLINE_SESSIONS.get(session_id)
    if s is None:
        s = {"messages": [], "seq": 0}
        _ONLINE_SESSIONS[session_id] = s
    return s


def _online_notify(session_id: str):
    """Будит всех ожидающих в лонг-поллинге по конкретной сессии."""
    ev = _ONLINE_READY.get(session_id)
    if ev is not None:
        ev.set()


async def _api_support_chat_send(request):
    """POST /api/support_chat/send — посетитель отправляет сообщение в онлайн-чат.

    Если вопрос подпадает под базу знаний — ассистент отвечает мгновенно. Иначе сообщение
    с пометкой [Онлайн-чат #id] уходит владельцу (ADMIN_ID) в Telegram со звуком, и владелец
    может ответить через Reply (Ответить) — ответ появится в окне чата на сайте.
    """
    from aiohttp import web
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad_req"}, status=400)
    session_id = (body.get("session_id") or "").strip()[:64]
    text = (body.get("message") or body.get("text") or "").strip()
    if not session_id or not text:
        return web.json_response({"ok": False, "error": "empty"}, status=400)
    if len(text) > 2000:
        text = text[:2000]

    async with _online_lock(session_id):
        s = _online_session(session_id)
        s["seq"] += 1
        s["messages"].append({"from": "user", "seq": s["seq"], "text": text, "ts": time.time()})

        auto = _chat_auto_answer(text)
        if auto:
            s["seq"] += 1
            s["messages"].append({"from": "bot", "seq": s["seq"], "text": auto, "ts": time.time()})
            kind = "auto"
            reply = auto
        else:
            _spawn(_notify_owner_online(session_id, text))
            kind = "live"
            reply = None
    _online_notify(session_id)
    return web.json_response({"ok": True, "kind": kind, "reply": reply})


async def _notify_owner_online(session_id: str, text: str):
    """Сообщение живого посетителя приходит владельцу со звуком и пометкой [Онлайн-чат #id]."""
    b = admin_user()
    target = _owner_target()
    if not (b and target):
        return
    msg = (f"🟢 <b>[Онлайн-чат #{session_id}]</b>\n"
           f"Новое сообщение посетителя:\n\n{text}")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💬 Ответить (Reply)", callback_data="chat_hint:%s" % session_id)]
    ])
    try:
        sent = await b.send_message(target, msg, parse_mode="HTML", reply_markup=kb,
                                    disable_notification=False)
        # Запоминаем связь сообщения владельцу с сессией, чтобы ответ через Reply маршрутизировался.
        _REPLY_ROUTES[(target, sent.message_id)] = session_id
    except Exception as exc:
        logger.error("Владельцу не отправлено онлайн-сообщение #%s: %s", session_id, exc)


# Запоминаем callback-подсказку «Как ответить» (не маршрутизирует, просто уведомляет).
@_router.callback_query(F.data.startswith("chat_hint:"))
async def cb_chat_hint(call: CallbackQuery):
    sid = call.data.split(":", 1)[1]
    await call.answer("Ответьте на это сообщение (Reply), и ответ появится в чате на сайте #%s" % sid,
                      show_alert=True)


# Глобальная таблица маршрутов Reply: (chat_id, message_id) -> session_id
_REPLY_ROUTES = {}

_OWNER_ONLINE_CACHE = set()


async def _deliver_owner_reply_text(message: Message):
    """Обрабатывает ответ владельца, отправленный через Reply на сообщение [Онлайн-чат #id].

    Если владелец ответил на сообщение, связанное с онлайн-сессией, ответ вставляется в окно
    чата на сайте, и через 2 секунды появляется у посетителя.
    """
    rep = message.reply_to_message
    if not rep or not rep.from_user:
        return False
    admin_id = _owner_target()
    if not admin_id or message.from_user.id != admin_id:
        return False
    route = _REPLY_ROUTES.get((message.chat.id, rep.message_id))
    if route is None:
        return False
    text = (message.text or "").strip()
    if not text:
        return False
    async with _online_lock(route):
        s = _online_session(route)
        s["seq"] += 1
        s["messages"].append({"from": "admin", "seq": s["seq"], "text": text, "ts": time.time()})
    await asyncio.sleep(2)  # 2-секундная задержка по ТЗ: ответ появляется в чате чуть позже
    _online_notify(route)
    await message.answer("✅ Ответ отправлен в онлайн-чат #%s" % route)
    return True


async def _api_support_chat_poll(request):
    """GET /api/support_chat/poll?session_id=..&since=.. — лонг-поллинг новых сообщений.

    Возвращает список сообщений с seq > since. Ждёт до ~25 секунд появления новых.
    """
    from aiohttp import web
    session_id = (request.query.get("session_id") or "").strip()[:64]
    try:
        since = int(request.query.get("since", "0") or 0)
    except (ValueError, TypeError):
        since = 0
    if not session_id:
        return web.json_response({"ok": False, "error": "no_session"}, status=400)

    s = _online_session(session_id)
    deadline = time.time() + 25
    while True:
        async with _online_lock(session_id):
            msgs = [m for m in s["messages"] if m["seq"] > since]
            seq_now = s["seq"]
        if msgs:
            return web.json_response({"ok": True, "seq": seq_now, "messages": msgs})
        remaining = deadline - time.time()
        if remaining <= 0:
            return web.json_response({"ok": True, "seq": seq_now, "messages": []})
        # Ожидаем сигнал либо таймаут, не нагружая CPU.
        ev = _ONLINE_READY.get(session_id)
        if ev is None:
            ev = asyncio.Event()
            _ONLINE_READY[session_id] = ev
        try:
            await asyncio.wait_for(ev.wait(), timeout=min(remaining, 2.0))
        except asyncio.TimeoutError:
            pass
        finally:
            ev.clear()


# ============================== ФОРМА ТИКЕТА (сайт) ==============================
async def _api_support_ticket(request):
    """POST /api/support_ticket — форма «🎫 Оставить тикет».

    Контакт + вопрос отправляются владельцу в Telegram со звуком как 🎫 НОВЫЙ ТИКЕТ С САЙТА.
    """
    from aiohttp import web
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad_req"}, status=400)
    contact = (body.get("contact") or body.get("name") or "").strip()
    question = (body.get("question") or body.get("message") or "").strip()
    if not contact or not question:
        return web.json_response({"ok": False, "error": "empty"}, status=400)

    b = admin_user()
    target = _owner_target()
    sent = False
    ticket_no = _next_ticket_no()
    if b and target:
        msg = (f"🎫 <b>НОВЫЙ ТИКЕТ #{ticket_no} С САЙТА</b>\n"
               f"👤 Контакт: {contact[:120]}\n"
               f"💬 Вопрос:\n{question[:2000]}")
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✍️ Ответить клиенту", callback_data="ticket_reply:%s" % contact)]
        ])
        try:
            await b.send_message(target, msg, parse_mode="HTML", reply_markup=kb,
                                 disable_notification=False)
            sent = True
        except Exception as exc:
            logger.error("Тикет владельцу не отправлен: %s", exc)
    if not sent:
        _spawn(_send_ticket_tg_unreachable(contact))
    return web.json_response({"ok": sent, "ticket": ticket_no})


async def _send_ticket_tg_unreachable(contact: str):
    """Фиктивный резерв: если admin не настроен — просто логируем, не блокируя посетителя."""
    logger.warning("Тикет от «%s» не доставлен владельцу (admin не настроен)", contact)


def _admin_allowed(user_id: int) -> bool:
    """Только владелец бота видит админ-панель обложек."""
    try:
        want = str(os.getenv("TELEGRAM_ADMIN_ID", "")).strip() or str(ADMIN_ID or "")
        return bool(want) and str(user_id).strip() == want.strip()
    except Exception:
        return False


async def _api_webapp_admin_cover(request):
    """POST /api/webapp_admin_cover — загрузка обложки слота (только админ).

    Принимает multipart (slot + photo) или JSON (slot + photo=base64). Сжимает до
    400x500 JPEG q94 и сохраняет в custom_covers/cover_{slot}.jpg.
    """
    from aiohttp import web
    import io as _io
    from PIL import Image
    import base64 as _b64
    user_id = 0
    slot = 0
    photo_bytes = None
    try:
        ctype = request.headers.get("Content-Type", "")
        if "application/json" in ctype:
            body = await request.json()
            user_id = int(body.get("user_id", 0) or 0)
            slot = int(body.get("slot", 0) or 0)
            b64 = (body.get("photo", "") or "").strip()
            if "," in b64:
                b64 = b64.split(",", 1)[1]
            photo_bytes = _b64.b64decode(b64) if b64 else None
        else:
            reader = await request.multipart()
            while True:
                part = await reader.next()
                if part is None:
                    break
                name = part.name
                if name == "user_id":
                    user_id = int((await part.read()).decode("utf-8", "ignore").strip() or 0)
                elif name == "slot":
                    slot = int((await part.read()).decode("utf-8", "ignore").strip() or "0")
                elif name == "photo":
                    photo_bytes = await part.read()
    except Exception:
        return web.json_response({"ok": False, "error": "parse"}, status=400)

    if not _admin_allowed(user_id):
        return web.json_response({"ok": False, "error": "forbidden"}, status=403)
    if not photo_bytes or slot < 0 or slot > 59:
        return web.json_response({"ok": False, "error": "bad_photo"}, status=400)

    try:
        img = Image.open(_io.BytesIO(photo_bytes)).convert("RGB")
        iw, ih = img.size
        tgt = 400 / 500
        src = iw / ih
        if src > tgt:
            nw = int(ih * tgt)
            img = img.crop((max(0, (iw - nw) // 2), 0, max(0, (iw - nw) // 2) + nw, ih))
        else:
            nh = int(iw / tgt)
            img = img.crop((0, max(0, (ih - nh) // 2), iw, max(0, (ih - nh) // 2) + nh))
        img = img.resize((400, 500), Image.LANCZOS)
        os.makedirs(_CUSTOM_COVERS_DIR, exist_ok=True)
        out = _cover_path(slot)
        with open(out, "wb") as f:
            img.save(f, "JPEG", quality=94, optimize=True)
        return web.json_response({"ok": True, "url": f"/static/custom_covers/cover_{slot}.jpg"})
    except Exception as exc:
        logger.warning("admin cover save err: %s", exc)
        return web.json_response({"ok": False, "error": "save"}, status=500)


async def _api_webapp_admin_cover_delete(request):
    """POST /api/webapp_admin_cover_delete — удалить загруженную обложку слота (только админ)."""
    from aiohttp import web
    user_id = 0
    slot = 0
    try:
        body = await request.json()
        user_id = int(body.get("user_id", 0) or 0)
        slot = int(body.get("slot", 0) or 0)
    except Exception:
        return web.json_response({"ok": False, "error": "parse"}, status=400)
    if not _admin_allowed(user_id):
        return web.json_response({"ok": False, "error": "forbidden"}, status=403)
    path = _cover_path(slot)
    try:
        if os.path.isfile(path):
            os.remove(path)
            return web.json_response({"ok": True})
        return web.json_response({"ok": True, "missing": True})
    except Exception as exc:
        logger.warning("admin cover delete err: %s", exc)
        return web.json_response({"ok": False, "error": "delete"}, status=500)


async def _api_webapp_edit_photo(request):
    """POST /api/webapp_edit_photo — ИИ-редактор: одежда/локация/бьюти/команда/HD.

    Принимает photo (своё фото), tool, prompt, format. Возвращает через chat
    итоговое отредактированное фото (и в webapp вернёт только ok).
    """
    from aiohttp import web
    import io as _io
    user_id = 0
    tool = ""
    prompt = ""
    fmt = "3:4"
    photo_bytes = None
    try:
        reader = await request.multipart()
        while True:
            part = await reader.next()
            if part is None:
                break
            name = part.name
            if name == "user_id":
                user_id = int((await part.read()).decode("utf-8", "ignore").strip() or 0)
            elif name == "tool":
                tool = (await part.read()).decode("utf-8", "ignore").strip()
            elif name == "prompt":
                prompt = (await part.read()).decode("utf-8", "ignore").strip()
            elif name == "format":
                fmt = (await part.read()).decode("utf-8", "ignore").strip()
            elif name == "photo":
                photo_bytes = await part.read()
    except Exception as exc:
        logger.warning("edit_photo parse: %s", exc)
        return web.json_response({"ok": False, "error": "parse"}, status=400)

    if not user_id or not photo_bytes:
        return web.json_response({"ok": False, "error": "no_photo"}, status=400)
    b = admin_user() or bot

    tool_map = {
        "outfit": "смени одежду и образ", "location": "замени фон и локацию",
        "beauty": "сделай профессиональную бьюти-ретушь и мягкий свет",
        "cmd": "выполни команду", "hd": "повысь чёткость и детализацию до HD",
    }
    action_word = tool_map.get(tool, tool_map["cmd"])
    style = f"{action_word}, стойкий фотореализм, лицо человека сохранить без изменений"
    if prompt:
        style += f", ({prompt})"

    # Формат кадра.
    size = {"3:4": (768, 1024), "9:16": (720, 1280), "1:1": (1024, 1024), "16:9": (1280, 720)}.get(fmt, (768, 1024))

    # Базовый фильтр запрещённых запросов (п. 4 Оферты) — ДО списания ✦.
    if prompt and _is_forbidden_request(prompt):
        return web.json_response({"ok": False, "forbidden": True,
                                  "message": "⚠️ Запрос нарушает правила сервиса (п. 4 Оферты)"})

    # Железное списание коина ДО старта фоновой задачи (кроме админа) + блокировка.
    if not _gen_lock(user_id):
        return web.json_response({"ok": False, "error": "busy",
                                  "message": "⏳ Вы уже генерируете. Подождите завершения."})
    try:
        new_gens = spend_gen(user_id)
    finally:
        _gen_unlock(user_id)
    if new_gens <= 0 and not is_admin(user_id):
        try:
            await bot.send_message(user_id, TARIFF_END_MSG, reply_markup=tariff_packs_inline())
        except Exception as exc:
            logger.warning("webapp_edit limit msg: %s", exc)
        return web.json_response({"ok": False, "limit_reached": True, "gens_left": 0,
                                  "message": TARIFF_END_MSG})

    job_id = _new_job_id()
    _JOBS[job_id] = {"status": "running", "charged_user": user_id, "charged_cost": 1,
                     "charged_remaining": new_gens}
    _start_job(job_id, _run_edit_task(user_id, photo_bytes, style, size, action_word, job_id))
    return web.json_response({"ok": True, "job_id": job_id, "gens_left": new_gens})


async def _run_edit_task(user_id: int, photo_bytes, style: str, size, action_word: str, job_id=""):  # type: ignore[no-untyped-def]
    """Фоновая часть /api/webapp_edit_photo: перенос лица + отправка решения в чат."""
    from aiohttp import web  # noqa: F401
    b = admin_user() or bot
    ok = False
    try:
        await b.send_chat_action(chat_id=user_id, action="upload_photo")
        # 1) Перенос точного лица пользователя + редактирование.
        result = await _transfer_face_identity(photo_bytes, style)
        if result:
            im = Image_wrap(_apply_natural_skin_finish(result), size)
            _save_result_image(job_id, im)
            await b.send_photo(chat_id=user_id, photo=BufferedInputFile(im, filename="edited.jpg"),
                               caption=_done_caption(user_id, job_id, "🎚 **Ваше фото отредактировано!**"))
            _spawn(_log_gen(user_id, "edit", f"Редактор: {action_word}"))
            ok = True
        else:
            await b.send_message(user_id, "⚠️ Не удалось отредактировать фото. Попробуй ещё раз.")
    except Exception as exc:
        logger.exception("webapp edit_photo")
        try:
            await b.send_message(user_id, "⚠️ Не удалось отредактировать фото.")
        except Exception:
            pass
    return ok


async def _api_webapp_status(request):
    """GET /api/webapp_status?job_id=... — статус фоновой задачи: running/done/error.

    При статусе "done" возвращает image_url (/static/results/{job_id}.jpg), чтобы
    Mini App мог показать готовое фото прямо внутри окна. Старые файлы результатов
    (старше 1 часа) удаляются при каждом запросе.
    """
    from aiohttp import web
    job_id = (request.query.get("job_id") or request.query.get("id") or "").strip()
    if not job_id:
        return web.json_response({"ok": False, "error": "no_job"}, status=400)
    _cleanup_old_results()
    st = _JOBS.get(job_id)
    if st is None:
        return web.json_response({"ok": True, "status": "done"})
    status = st.get("status", "running")
    resp = {"ok": True, "status": status, "reason": st.get("reason", "")}
    if status == "done":
        jpg = os.path.join(_RESULTS_DIR, f"{job_id}.jpg")
        mp4 = os.path.join(_RESULTS_DIR, f"{job_id}.mp4")
        if os.path.isfile(jpg):
            resp["image_url"] = f"/static/results/{job_id}.jpg"
        if os.path.isfile(mp4):
            resp["video_url"] = f"/static/results/{job_id}.mp4"
            resp["image_url"] = f"/static/results/{job_id}.mp4"
    return web.json_response(resp)


def Image_wrap(data: bytes, size) -> bytes:
    """Утилита: пересборка байт фото под целевой формат кадра."""
    from PIL import Image
    import io as _io
    im = Image.open(_io.BytesIO(data)).convert("RGB")
    w, h = size
    im.thumbnail((w, h), Image.LANCZOS)
    canvas = Image.new("RGB", (w, h), (20, 24, 40))
    canvas.paste(im, ((w - im.width) // 2, (h - im.height) // 2))
    buf = _io.BytesIO()
    canvas.save(buf, "JPEG", quality=92)
    return buf.getvalue()


async def _log_gen(user_id: int, kind: str, caption: str) -> None:
    try:
        with db() as conn:
            conn.execute("INSERT INTO gen_history (user_id, kind, caption, created_at) VALUES (?, ?, ?, ?)",
                         (user_id, kind, caption, datetime.now().isoformat()))
    except Exception:
        pass


async def _analyze_photo_bytes(data: bytes, user_text: str = "") -> str:
    """Распознаёт фото через GigaChat Vision с предобработкой снимка.

    Подготовка Pillow → POST /api/v1/files (purpose=general) → attachments=[file_id]
    → chat/completions по цепочке GigaChat-Max → GigaChat-Pro.
    """
    try:
        if not data:
            return "не удалось получить изображение"
        if len(data) > 10 * 1024 * 1024:
            return "изображение слишком большое (более 10 МБ)"
        prep = _prepare_image_for_vision(data)
        file_id = await gigachat_upload_file(prep, "photo.jpg", "image/jpeg")
        if not file_id:
            return "не удалось загрузить изображение в обработчик"
        user_prompt = (user_text.strip() or
                       "Внимательно изучи изображение и подробно опиши, что на нём. Если это задача — реши её.")
        msg = {"role": "user", "content": user_prompt, "attachments": [file_id]}
        for model in ("GigaChat-Max", "GigaChat-Pro"):
            try:
                reply = await gigachat_chat(
                    [{"role": "system", "content": "Ты — внимательный ИИ-ассистент, анализирующий изображения."},
                     msg], timeout=60.0, model=model)
                if reply:
                    _spawn(gigachat_delete_file(file_id))
                    return reply
            except Exception:
                continue
        _spawn(gigachat_delete_file(file_id))
        return "не удалось разобрать изображение"
    except Exception as exc:
        logger.error("Разбор фото (webapp) не удалась: %s", exc)
        return "не удалось разобрать изображение"


async def _describe_person_for_style(data: bytes) -> str:
    """Детально описывает внешность/причёску/позу/одежду человека для стилизации."""
    try:
        return await _analyze_photo_bytes(
            data,
            "Подробно опиши внешность человека: черты лица, причёску, цвет волос и глаз, "
            "позу и одежду. Только факты, на английском, до 20 слов.")
    except Exception:
        return "a person"


async def _make_pair_photo(photo1: bytes, photo2: bytes, prompt: str = "") -> bytes | None:
    """Создаёт романтичный парный снимок из двух фото.

    Через Polza.ai (images/edits / chat/completions) передаёт обе картинки и описание,
    чтобы получить единый кадр пары. Резерв — генерация по описанию.
    """
    try:
        if not photo1 or not photo2:
            return None
        p = prompt or "романтичный снимок пары вместе, нежный кадр"
        # 1) Polza.ai: редактирование по двум фото с сохранением лиц.
        if POLZA_API_KEY:
            headers = await _polza_headers()
            img1 = await _polza_image_base64(photo1)
            img2 = await _polza_image_base64(photo2)
            chat_payload = {
                "model": POLZA_IMAGE_EDIT_MODEL,
                "messages": [{"role": "user", "content": [
                    {"type": "text", "text": p},
                    {"type": "image_url", "image_url": {"url": img1}},
                    {"type": "image_url", "image_url": {"url": img2}},
                ]}],
            }
            async with httpx.AsyncClient(timeout=120.0) as client:
                resp = await client.post(f"{POLZA_API_BASE}/chat/completions", headers=headers, json=chat_payload)
                decoded = _extract_image_from_polza_response(resp)
                if decoded:
                    return _apply_natural_skin_finish(decoded)
        # 2) Резерв: генерация по описанию пары.
        img = await _generate_image_bytes(p)
        if img:
            return img
        return None
    except Exception as exc:
        logger.exception("make_pair_photo error")
        return None


async def _style_user_photo(data: bytes, style_prompt: str = "") -> bytes | None:
    """Идеальная стилизация фото: генерация нового кадра по стилю + перенос лица пользователя.

    ВСЕГДА генерируем свежий кадр строго по выбранному пользователем стилю и накладываем
    на него лицо пользователя (через цепочку HF-переноса лица). Никогда не подставляем
    чужую обложку/превью вместо генерации.
    """
    try:
        if not data:
            return None
        style = style_prompt or "studio glamour portrait"
        # Свежий кадр по стилю + перенос лица пользователя на него.
        result = await _transfer_face_identity(data, style)
        if result:
            return result
        # Резерв (только если перенос лица полностью не удался): генерируем образ по описанию стиля.
        description = await _describe_person_for_style(data)
        if not description or "не удалось" in description:
            description = "a person"
        full_style = _enhance_prompt(style)
        built = f"{description.strip()}, {full_style}"
        img = await _generate_image_bytes(built)
        if img:
            return img
        return None
    except Exception as exc:
        logger.exception("style_user_photo error")
        return None


# ============================== ЮKASSA WEBHOOK (aiohttp) ==============================
def _apply_succeeded_payment(payment_id: str, user_id: int, item_type: str, amount: int) -> bool:
    """Идемпотентно начисляет оплату (пакет ✦ или подписку) за успешный платёж ЮKassa.

    Гарантирует ровно одно начисление по payment_id: если платёж уже числится
    в БД со статусом 'succeeded', повторное начисление НЕ происходит. Это защита
    от двойного зачисления при повторном вызове webhook ЮKassa или фоновой проверке.
    Возвращает True, если начисление выполненO впервые, иначе False.
    """
    try:
        item_type = str(item_type or "").strip()
        coins = 0
        if item_type.startswith("pack_"):
            coins = {"pack_10": 6, "pack_30": 30, "pack_75": 21, "pack_200": 20}.get(item_type, 0)
        with db() as conn:
            # Идемпотентность: обновляем только платёж, ещё не отмеченный успешным.
            cur = conn.execute(
                "UPDATE payments SET status='succeeded' WHERE payment_id=? AND status != 'succeeded'",
                (payment_id,))
            if cur.rowcount == 0:
                return False
            if coins > 0:
                conn.execute("UPDATE users SET gens_left = COALESCE(gens_left,0) + ? WHERE user_id=?",
                             (coins, user_id))
            elif item_type in ITEM_DAYS:
                grant_subscription(user_id, ITEM_DAYS[item_type])
        return True
    except Exception as exc:
        logger.error("Применить оплату %s: %s", payment_id, exc)
        return False


async def _yookassa_webhook(request):
    try:
        body = await request.json()
        event = body.get("event", "")
        obj = body.get("object", {}) or {}
        if event == "payment.succeeded":
            meta = obj.get("metadata", {}) or {}
            user_id = int(meta.get("user_id", "0") or 0)
            item_type = meta.get("item_type", "")
            amount = int(float(obj.get("amount", {}).get("value", "0") or "0"))
            applied = _apply_succeeded_payment(obj.get("id"), user_id, item_type, amount)
            if applied:
                u = get_user_by_id(user_id) if user_id else None
                if u:
                    _spawn(notify_admin_purchase(u))
                    try:
                        await bot.send_message(user_id, "🎉 **Оплата прошла успешно!** Подписка активирована.",
                                               reply_markup=ReplyKeyboardRemove())
                    except Exception:
                        pass
        return __import__("aiohttp.web", fromlist=["web"]).Response(text="OK")
    except Exception as exc:
        logger.error("ЮKassa webhook: %s", exc)
        return __import__("aiohttp.web", fromlist=["web"]).Response(text="error", status=500)


async def _static_handler(request):
    """GET /static/{filename} — отдаёт локальные превью из webapp_assets/."""
    from aiohttp import web
    filename = request.match_info.get("filename", "")
    # защита от path traversal
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        return web.Response(status=404)
    path = os.path.join(_ASSETS_DIR, filename)
    if not os.path.isfile(path):
        return web.Response(status=404)
    try:
        with open(path, "rb") as f:
            data = f.read()
    except Exception:
        return web.Response(status=404)
    ctype = "image/jpeg"
    if filename.endswith(".png"):
        ctype = "image/png"
    if filename.endswith(".mp4"):
        ctype = "video/mp4"
    if filename.endswith(".webm"):
        ctype = "video/webm"
    # Долгосрочное кэширование картинок/видео, чтобы мини-апп не тормозил первый показ.
    cache_age = 86400 if ctype.startswith("image/") else 3600
    return web.Response(body=data, content_type=ctype,
                        headers={"Cache-Control": f"public, max-age={cache_age}"})


async def _start_yookassa_server():
    """Запускает aiohttp-сервер (WebApp + ЮKassa) прямо в текущем event loop.

    Слушает 0.0.0.0 на порту из переменной PORT (по умолчанию 3000) — как
    настроен домен Bothost/Traefik. GET / ведёт на index.html (дизайнерский
    лендинг), а /webapp — на мини-приложение webapp.html (Mini App).

    Используем AppRunner + TCPSite (без web.run_app / без установки обработчиков
    сигналов), чтобы не падать с 'set_wakeup_fd only works in main thread' —
    сервер живёт в фоновой асинхронной задаче, а не в отдельном потоке.
    """
    try:
        from aiohttp import web

        @web.middleware
        async def _cache_control_middleware(request, handler):
            response = await handler(request)
            if request.path.startswith("/webapp_assets/"):
                response.headers["Cache-Control"] = "public, max-age=86400"
            return response

        port = int(os.getenv("PORT") or os.getenv("TG_WEBHOOK_PORT") or "3000")
        app = web.Application(client_max_size=25 * 1024 * 1024, middlewares=[_cache_control_middleware])
        app.router.add_get("/", _index_handler)
        app.router.add_get("/index.html", _index_handler)
        app.router.add_post("/yookassa/tg", _yookassa_webhook)
        app.router.add_get("/webapp", _webapp_handler)
        app.router.add_static("/webapp_assets", _ASSETS_DIR)
        app.router.add_static("/static", _ASSETS_DIR)
        app.router.add_get("/static/{filename}", _static_handler)
        app.router.add_post("/api/webapp_run", _api_webapp_run)
        app.router.add_get("/api/webapp_status", _api_webapp_status)
        app.router.add_post("/api/webapp_pay", _api_webapp_pay)
        app.router.add_get("/api/webapp_pay", _api_webapp_pay)
        app.router.add_post("/api/pay", _api_webapp_pay)
        app.router.add_get("/api/pay", _api_webapp_pay)
        app.router.add_get("/api/webapp_profile", _api_webapp_profile)
        app.router.add_get("/api/webapp_init", _api_webapp_init)
        app.router.add_post("/api/webapp_init", _api_webapp_init)
        app.router.add_post("/api/webapp_edit_photo", _api_webapp_edit_photo)
        app.router.add_post("/api/webapp_bonus", _api_webapp_bonus)
        app.router.add_post("/api/webapp_review", _api_webapp_review)
        app.router.add_post("/api/webapp_support", _api_webapp_support)
        app.router.add_post("/api/webapp_email", _api_webapp_email)
        app.router.add_post("/api/webapp_promo", _api_webapp_promo)
        app.router.add_post("/api/webapp_admin_cover", _api_webapp_admin_cover)
        app.router.add_post("/api/webapp_admin_cover_delete", _api_webapp_admin_cover_delete)
        app.router.add_post("/api/support_chat/send", _api_support_chat_send)
        app.router.add_get("/api/support_chat/poll", _api_support_chat_poll)
        app.router.add_post("/api/support_ticket", _api_support_ticket)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", port)
        await site.start()
        logger.info("WebApp / ЮKassa сервер запущен на 0.0.0.0:%s", port)
        # Держим задачу живой, пока работает основной цикл.
        while True:
            await asyncio.sleep(3600)
    except asyncio.CancelledError:
        logger.info("WebApp / ЮKassa сервер остановлен")
    except Exception as exc:
        logger.error("Не удалось запустить WebApp / ЮKassa сервер: %s", exc)



# ============================== НОВЫЕ ВАУ-ФУНКЦИИ ==============================
# --- Рисование картинок (GigaChat Kandinsky + fallback Pollinations) ---
_DRAW_TRIGGERS = ("нарисуй", "сделай картинку", "сгенерируй картинку", "создай арт",
                  "нарисуй аватарку", "сделай обои", "нарисуй картинку", "создай картинку")

# Словарь стоп-слов для базового фильтра запрещённых запросов (п. 4 Оферты).
# Проверяем по вхождению в нижнем регистре; держим компактно.
_NSFW_WORDS = (
    "порно", "porno", "porнo", "порн", "эротика", "эрот", "obnazhonka", "обнажёнка", "обнаженка",
    "nude", "naked", "обнажённ", "обнаженн", "голая", "голую", "голый",
    "насилие", "violent", "жесток", "пытк", "убийств", "детское порно", "cp ",
    "паспорт", "удостоверение", "водительское", "документ удостоверяющий",
    "наркотики", "наркотик", "запрещённые вещества",
)


def _is_forbidden_request(text: str) -> bool:
    """Базовый фильтр запрещённых запросов (18+ / насилие / документы / наркотики).

    Возвращает True, если в тексте найден стоп-маркер. Проверка выполняется
    ДО отправки промпта в генерацию и до любого списания условных единиц.
    """
    low = (text or "").lower()
    # Отсекаем слишком короткие запросы во избежание ложных срабатываний на пробелы.
    if len(low) < 3:
        return False
    for w in _NSFW_WORDS:
        if w in low:
            return True
    return False


def _detect_draw(text: str) -> str:
    low = (text or "").strip().lower()
    for t in _DRAW_TRIGGERS:
        if low.startswith(t):
            rest = text.strip()[len(t):].strip(" .:,;")
            return rest or text
    return ""


async def _gigachat_draw(prompt: str) -> bytes | None:
    """Улучшенная генерация картинки через GigaChat text2image (с усилителем промпта)."""
    return await _generate_image_bytes(prompt)


async def _pollinations_draw(prompt: str) -> bytes | None:
    """Резерв: Pollinations с точным англ. переводом и максимальным качеством."""
    try:
        en = await _translate_prompt_en(_enhance_prompt(prompt))
        import urllib.parse
        url = ("https://image.pollinations.ai/prompt/" + urllib.parse.quote(en) +
               "?width=1024&height=1280&nologo=true&safe=true&enhance=true&seed=" + str(abs(hash(prompt)) % 10**6))
        async with httpx.AsyncClient(timeout=60.0, verify=SSL_CONTEXT, follow_redirects=True) as client:
            resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
            if resp.status_code == 200 and len(resp.content) > 1000:
                return resp.content
    except Exception as exc:
        logger.warning("Pollinations draw error: %s", exc)
    return None


_EN_DICT = {"кот": "cat", "собака": "dog", "космос": "space", "природа": "nature",
            "море": "sea", "лес": "forest", "город": "city", "автомобиль": "car",
            "машина": "car", "домик": "house", "замок": "castle", "дракон": "dragon",
            "робот": "robot", "цветы": "flowers", "цветок": "flower", "небо": "sky",
            "закат": "sunset", "луна": "moon", "звёзды": "stars", "аниме": "anime",
            "пейзаж": "landscape", "портрет": "portrait", "арт": "art work"}


def _guess_en_prompt(text: str) -> str:
    low = text.lower()
    out = []
    for ru, en in _EN_DICT.items():
        if ru in low:
            out.append(en)
    if not out:
        return "colorful detailed illustration " + text
    return ", ".join(out) + ", highly detailed"


# ============================== ИДЕАЛЬНАЯ ГЕНЕРАЦИЯ ФОТО ==============================
# PATCH: НЕ забиваем запрос десятками шаблонных слов — переводому точно то, что
# просил пользователь (пол, возраст, суть), плюс живая фото-формула смартфона для портретов.
_QUALITY_SUFFIX = "photorealistic, 8k, sharp focus"

# Живая формула «снято на смартфон» с натуральной кожей — для портретов людей,
# если пользователь не задал иной стиль (аниме/масло/3D и т.п.).
_NATURAL_PHONE_SUFFIX = (
    "shot on iPhone 15 Pro, candid natural photography, natural skin pores, "
    "unretouched real human skin, subtle natural imperfections, "
    "natural lighting, raw unedited photo, NO airbrush, NO plastic skin, NO CGI"
)

# Признаки «стиль уже задан» — тогда естественный смартфон-финиш не навязываем.
_ART_STYLE_TOKENS = ("anime", "cartoon", "oil painting", "3d render", "digital art",
                     "illustration", "pixel art", "cyberpunk", "cyber", "neon",
                     "drawing", "watercolor", "sketch", "vaporwave", "retro game",
                     "logo", "icon", "flat design", "isometric")


def _enhance_prompt(prompt: str) -> str:
    """Усилитель промпта: сохраняет суть запроса и для портретов людей добавляет
    формулу живого фото на смартфон с натуральной кожей (если стиль не задан явно).

    Пример: "девушка 25 лет у окна" → "... shot on iPhone 15 Pro, candid natural
    photography, natural skin pores ..." — без шаблонного спама из десятков слов.
    """
    p = (prompt or "").strip()
    is_portrait = any(k in p.lower() for k in
                      ("портрет", "девушк", "женщин", "мужчин", "мужчин", "молодой человек",
                       "парень", "человек", "лицо", "селфи", "selfie", "woman", "man",
                       "girl", "boy", "portrait", "face", "her", "him"))
    has_style = any(k in p.lower() for k in _ART_STYLE_TOKENS)

    if not p:
        return "a person, " + _QUALITY_SUFFIX + ", " + _NATURAL_PHONE_SUFFIX
    if not is_portrait or has_style:
        # Не портрет или явный стиль — только краткая пометка качества.
        if any(k in p.lower() for k in ("photorealistic", "8k", "ultra", "hd", "realistic")):
            return p
        return p + ", " + _QUALITY_SUFFIX
    # Портрет человека без заданного стиля — закрепляем живую iPhone-формулу.
    if "iphone" not in p.lower() and "candid" not in p.lower():
        return p + ", " + _NATURAL_PHONE_SUFFIX
    return p


async def _translate_prompt_en(text: str) -> str:
    """Переводит пользовательский запрос на точный художественный английский через GigaChat."""
    try:
        return (await gigachat_chat([
            {"role": "system", "content": "You are a detail-oriented prompt engineer. Translate the user's image "
             "request into accurate, vivid English for an AI image generator. Keep it 1-2 sentences, max 40 words."},
            {"role": "user", "content": text[:300]},
        ], timeout=25.0, model="GigaChat-Max")).strip()
    except Exception as exc:
        logger.debug("translate_en fallback: %s", exc)
        return _guess_en_prompt(text)


# ============================== HUGGING FACE FLUX.1 ==============================
async def _hf_flux_text2image(prompt: str, width: int = 768, height: int = 1024) -> bytes | None:
    """Генерация фото через FLUX.1 (Hugging Face Inference Router).

    Требует HF_TOKEN. На входе — уже англ. промпт. Возвращает валидные байты JPEG (>5000)
    или None. Строгий таймаут 8 сек — при любом сбое (403/404/503/нет ответа) ДОЛЖЕН
    быстро вернуть None, чтобы цепочка перешла на GigaChat-Max, а не вешалась.
    """
    if not HF_TOKEN:
        return None

    async def _call():
        import base64
        model = HF_FLUX_MODEL
        url = f"https://router.huggingface.co/hf-inference/models/{model}"
        headers = {"Authorization": f"Bearer {HF_TOKEN}", "Content-Type": "application/json"}
        payload = {
            "inputs": prompt,
            "parameters": {"width": width, "height": height, "num_inference_steps": 4,
                           "guidance_scale": 0.0},
        }
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code != 200:
                logger.warning("HF generate fallback: HTTP %s %.120s", resp.status_code, resp.text[:120])
                return None
            # Обычно возвращает image байты; если JSON — извлекаем base64.
            ctype = resp.headers.get("Content-Type", "")
            if "image" in ctype:
                return resp.content
            data = resp.json()
            for it in (data if isinstance(data, list) else [data]):
                img = it.get("generated_image") or it.get("image") or it.get("b64_json")
                if img:
                    if isinstance(img, str):
                        return base64.b64decode(img)
                    return img
        return None

    try:
        raw = await asyncio.wait_for(_call(), timeout=8)
        if raw and len(raw) > 5000:
            return raw
        if raw is not None:
            logger.warning("HF generate fallback: ответ мал (%s байт)", len(raw))
        return None
    except asyncio.TimeoutError:
        logger.warning("HF generate fallback: таймаут 8s")
        return None
    except Exception as exc:
        logger.warning("HF generate fallback: %s", exc)
        return None


async def _sharp_face_fallback(img: bytes) -> bytes:
    """Резервный путь переноса лица: повышаем резкость UnsharpMask через Pillow.

    Всегда возвращает валидный JPEG; при неудаче — исходные байты img.
    """
    try:
        from PIL import Image, ImageFilter
        import io as _io
        im = Image.open(_io.BytesIO(img)).convert("RGB")
        im = im.filter(ImageFilter.UnsharpMask(radius=1.6, percent=150, threshold=2))
        buf = _io.BytesIO()
        im.save(buf, "JPEG", quality=92)
        return buf.getvalue()
    except Exception as exc:
        logger.debug("unsharp fallback: %s", exc)
        return img


async def _fal_face_transfer(user_photo: bytes, style_prompt: str) -> bytes | None:
    """100%-перенос лица через FAL.ai (fal-ai/flux-pro/kontext).

    Если задан FAL_KEY — отправляем фото пользователя и style-промпт в FAL,
    получаем уже готовое изображение с лицом пользователя. Возвращает JPEG или None.
    """
    if not FAL_KEY:
        return None
    import base64

    def _b64(data: bytes) -> str:
        import io as _io
        # PIL-сжатие до приемлемого размера для загрузки в FAL.
        try:
            from PIL import Image
            im = Image.open(_io.BytesIO(data)).convert("RGB")
            im.thumbnail((1024, 1024), Image.LANCZOS)
            buf = _io.BytesIO()
            im.save(buf, "JPEG", quality=90)
            return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
        except Exception:
            return "data:image/jpeg;base64," + base64.b64encode(data).decode()

    payload = {
        "prompt": style_prompt,
        "image_url": _b64(user_photo),
        "num_images": 1,
        "enable_safety_checker": False,
        "output_format": "jpeg",
    }
    headers = {"Authorization": f"Key {FAL_KEY}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=90.0) as client:
            resp = await client.post(FAL_FLUX_URL, headers=headers, json=payload)
            if resp.status_code != 200:
                logger.warning("FAL face-transfer HTTP %s: %.120s", resp.status_code, resp.text[:120])
                return None
            data = resp.json()
            # Обычный ответ FAL: {"images":[{"url": ...}], "images_url": ...}
            img_url = None
            for it in (data.get("images") or []):
                u = it.get("url")
                if u:
                    img_url = u
                    break
            if not img_url:
                img_url = data.get("images_url")
            if img_url:
                r2 = await client.get(img_url)
                if r2.status_code == 200 and len(r2.content) > 5000:
                    return r2.content
            return None
    except Exception as exc:
        logger.warning("FAL face-transfer error: %s", exc)
        return None


async def _hf_space_stage(author: str, name: str) -> str | None:
    """Возвращает стадию Hugging Face Space ('RUNNING_BUILDING'/'RUNNING'/'PAUSED'/'SLEEPING'/...) или None.

    Таймаут 3с — чтобы проверка статуса не съедала бюджет генерации. Если Space спит
    или недоступен — вернём стадию/None и мгновенно перейдём к следующему Space.
    """
    import json as _json
    try:
        url = f"https://huggingface.co/api/spaces/{author}/{name}"
        headers = {}
        if HF_TOKEN:
            headers["Authorization"] = f"Bearer {HF_TOKEN}"
        async with httpx.AsyncClient(timeout=3.0, verify=SSL_CONTEXT, headers=headers) as client:
            resp = await client.get(url)
            if resp.status_code == 200:
                data = _json.loads(resp.text)
                runtime = data.get("runtime", {}) or {}
                stage = runtime.get("stage") or runtime.get("status")
                return stage
    except Exception as exc:
        logger.debug("hf space stage err %s/%s: %s", author, name, exc)
    return None


def _space_is_ready(stage: str | None) -> bool:
    """Space готов, если стадия не спящая/паузная."""
    if not stage:
        return False
    s = str(stage).upper()
    return s in ("RUNNING_BUILDING", "RUNNING", "PAUSING") or "RUN" in s


async def _gradio_swap(space: str, source_face: bytes, target_img: bytes, timeout: float = 10.0) -> bytes | None:
    """Вызывает gradio Space переноса лица, пробуя разные сигнатуры.

    source_face — лицо пользователя, target_img — сгенерированный образ.
    Файлы пишем во временные .jpg и передаём СТРОГО через handle_file(path) —
    без этого gradio_client отклоняет сырые байты и лицо не переносится.
    Возвращает байты готового фото или None (Space спит/сбой/не тот API).
    """
    try:
        from gradio_client import Client, handle_file  # type: ignore
        import tempfile as _tmp

        # Пишем входные кадры в временные файлы.
        face_path = os.path.join(_tmp.gettempdir(), f"hfs_face_{uuid.uuid4().hex[:8]}.jpg")
        target_path = os.path.join(_tmp.gettempdir(), f"hfs_target_{uuid.uuid4().hex[:8]}.jpg")
        with open(face_path, "wb") as f:
            f.write(source_face)
        with open(target_path, "wb") as f:
            f.write(target_img)

        def _cleanup():
            for p in (face_path, target_path):
                try:
                    if os.path.exists(p):
                        os.remove(p)
                except Exception:
                    pass

        def _read_result(res) -> bytes | None:
            # res может быть str-путём к файлу, dict {'path':...} либо списком.
            candidates = []
            if isinstance(res, str):
                candidates = [res]
            elif isinstance(res, dict):
                candidates = [res.get("path") or res.get("image") or res.get("url")]
            elif isinstance(res, (list, tuple)):
                for it in res:
                    if isinstance(it, str):
                        candidates.append(it)
                    elif isinstance(it, dict):
                        candidates.append(it.get("path"))
            for c in candidates:
                if c and isinstance(c, str) and os.path.isfile(c):
                    try:
                        with open(c, "rb") as f:
                            return f.read()
                    except Exception:
                        continue
            return None

        async def _call(face_first: bool):
            c = Client(space, hf_token=HF_TOKEN or None)
            fh = handle_file(face_path)   # лицо пользователя
            th = handle_file(target_path)  # сгенерированный образ
            arg0 = (fh, th) if face_first else (th, fh)
            res = c.predict(*arg0, api_name="/predict")
            return _read_result(res)

        # Пробуем обе позиции аргументов (вдруг Space ждёт лицо в другом поле).
        result = None
        try:
            img = await asyncio.wait_for(_call(True), timeout=timeout)
            if img:
                result = img
        except asyncio.TimeoutError:
            logger.warning("face-transfer %s: таймаут %ss, перехожу дальше", space, timeout)
        except Exception as exc:
            logger.debug("face-transfer %s order1: %s", space, exc)
        if not result:
            try:
                img = await asyncio.wait_for(_call(False), timeout=timeout)
                if img:
                    result = img
            except asyncio.TimeoutError:
                logger.warning("face-transfer %s: таймаут %ss (reverse), перехожу дальше", space, timeout)
            except Exception as exc:
                logger.debug("face-transfer %s order2: %s", space, exc)
        _cleanup()
        return result
    except Exception as exc:
        logger.warning("gradio_swap init error %s: %s", space, exc)
        return None


async def _transfer_face_identity(user_photo: bytes, style_prompt: str) -> bytes | None:
    """Перенос чёткого лица пользователя на стилизованное фото (БЕСПЛАТНО).

    Цепочка бесплатных Hugging Face Spaces переноса лица:
      1) заданный HF_FACE_SPACE;
      2) tonyassi/face-swap, felixrosberg/face-swap;
      3) hysts/ControlNet-v1-1, yanze/PuLID-FLUX (+ вставка лица через HF_TOKEN).
    Перед вызовом проверяется статус Space (спит/ошибка -> мгновенно следующий, лимит 10с).
    После переноса применяется _apply_natural_skin_finish (живая кожа).
    Резерв: FAL.ai (если FAL_KEY) -> фото в стиле с повышением резкости лица.
    """
    try:
        if not user_photo:
            return None
        # 0) Polza.ai — главный провайдер: редактирование по фото с сохранением лица.
        if POLZA_API_KEY:
            polza_img = await _polza_edit_image(user_photo, style_prompt)
            if polza_img:
                return _apply_natural_skin_finish(polza_img)
        # 1) Платный FAL.ai — самый точный, если задан ключ.
        if FAL_KEY:
            fal_img = await _fal_face_transfer(user_photo, style_prompt)
            if fal_img:
                return _apply_natural_skin_finish(fal_img)
        # 1) Генерируем фотореалистичный образ по стилю.
        img = await _hf_flux_text2image(style_prompt) or await _generate_image_bytes(style_prompt)
        if not img:
            return None

        # 2) Цепочка бесплатных HF Spaces переноса лица.
        #    Лимит: весь перебор <= 10с. Статус проверяется за <=3с, максимум 1 активный
        #    Space, predict <=8с. При успехе — живая текстура кожи.
        spaces = []
        if HF_FACE_SPACE and "/" in HF_FACE_SPACE:
            spaces.append(HF_FACE_SPACE)
        spaces += ["tonyassi/face-swap", "felixrosberg/face-swap",
                   "hysts/ControlNet-v1-1", "yanze/PuLID-FLUX"]

        total_deadline = time.time() + 10.0
        tried_running = 0  # сколько Space реально вызвали (<=1)
        for space in spaces:
            if time.time() >= total_deadline:
                break
            parts = space.split("/")
            if len(parts) == 2:
                stage = await _hf_space_stage(parts[0], parts[1])
                if not _space_is_ready(stage):
                    logger.info("face-transfer %s: Space не активен (stage=%s), пропуск", space, stage)
                    continue
            if tried_running >= 1:
                logger.info("face-transfer: достигнут лимит 1 активного Space, стоп")
                break
            remaining = max(1.0, total_deadline - time.time())
            swapped = await _gradio_swap(space, user_photo, img, timeout=min(8.0, remaining))
            tried_running += 1
            if swapped:
                logger.info("face-transfer: OK через %s", space)
                return _apply_natural_skin_finish(swapped)

        # 3) Резерв: фото в стиле + повышение резкости лица.
        logger.warning("face-transfer: ни один HF Space не сработал за %ss, применяю локальный UnsharpMask",
                       10.0 - max(0.0, total_deadline - time.time()))
        return _apply_natural_skin_finish(await _sharp_face_fallback(img))
    except Exception as exc:
        logger.exception("face transfer error")
        return None


def _crop_watermark_bottom(data: bytes, crop_px: int = 80) -> bytes:
    """Обрезает нижние crop_px пикселей (убирает вотермарки pollinations и т.п.)."""
    try:
        from PIL import Image
        import io as _io
        im = Image.open(_io.BytesIO(data)).convert("RGB")
        w, h = im.size
        im = im.crop((0, 0, w, max(1, h - crop_px)))
        buf = _io.BytesIO()
        im.save(buf, "JPEG", quality=90)
        return buf.getvalue()
    except Exception:
        return data


def _apply_natural_skin_finish(image_bytes: bytes) -> bytes:
    """Убирает нейросетевую «гладкость» кожи: микро-резкость + лёгкое зерно камеры.

    - UnsharpMask(radius=1.1, percent=125, threshold=3) — проявка текстуры пор.
    - Едва заметное естественное зерно: Image.effect_noise(±) поверх с прозрачностью 3%.
    Применяется ко всем сгенерированным и отредактированным фото перед отправкой.
    """
    try:
        from PIL import Image, ImageChops, ImageFilter
        import io
        import os as _os
        im = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        # 1) Микро-резкость: подчёркиваем мелкую текстуру кожи/поры.
        im = im.filter(ImageFilter.UnsharpMask(radius=1.1, percent=125, threshold=3))
        # 2) Натуральное зерно камеры (~3%): случайный шум нейтрально-серого тона.
        w, h = im.size
        noise = Image.effect_noise((w, h), 18).convert("L")
        noise_rgb = Image.merge("RGB", (noise, noise, noise))
        im = Image.blend(im, noise_rgb, 0.03)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=92)
        return buf.getvalue()
    except Exception as exc:
        logger.debug("apply natural skin finish: %s", exc)
        return image_bytes


async def _compose_song(theme: str, genre: str) -> str:
    """Сочиняет текст песни (куплет + припев) через GigaChat по теме и жанру."""
    try:
        lines = await gigachat_chat([
            {"role": "system", "content": "Ты — автор песен. Напиши короткую песню на русском по теме и жанру. "
             "Формат: [Куплет] 4 строки, [Припев] 4 строки. Без лишнего текста, только текст песни."},
            {"role": "user", "content": f"Жанр: {genre}. Тема: {theme}"[:300]},
        ], timeout=30.0, model="GigaChat-Max")
        if lines and lines.strip():
            return "🎤 " + lines.strip()
    except Exception as exc:
        logger.warning("compose song err: %s", exc)
    return ("[Куплет]\nБез тебя в этом городе холодно,\nДаже летом мне кажется холодно,\n"
            "[Припев]\nЯ тебя помню — мы словно звёзды,\nТвоя улыбка — как свет в небе над нами.")


async def _build_song_clip(song_text: str, genre: str, cover: bytes | None = None) -> str:
    """Собирает короткий видеоклип 720x1280: обложка/градиент + текст песни (TTS озвучка).

    Возвращает путь к .mp4 или ''.
    """
    import tempfile, subprocess, shutil, textwrap
    tmpdir = tempfile.mkdtemp(prefix="song_")
    try:
        from PIL import Image, ImageDraw, ImageFont
        W, H = 720, 1280
        if cover:
            im = Image.open(__import__("io").BytesIO(cover)).convert("RGB")
            im.thumbnail((W, H), Image.LANCZOS)
            cw, ch = im.size
            canvas = Image.new("RGB", (W, H), (15, 18, 30))
            canvas.paste(im, ((W - cw) // 2, (H - ch) // 2))
        else:
            canvas = Image.new("RGB", (W, H), (20, 24, 42))
            draw0 = ImageDraw.Draw(canvas)
            for i in range(H):
                grad = int(15 + 30 * (i / H))
                draw0.line([(0, i), (W, i)], fill=(grad, grad + 4, grad + 18))
        draw = ImageDraw.Draw(canvas)
        try:
            font = ImageFont.truetype("C:/Windows/Fonts/arialbd.ttf", 40)
        except Exception:
            font = ImageFont.load_default()
        lines = textwrap.wrap(song_text.replace("🎤", "").strip(), width=26)
        y = 200
        for ln in lines[:22]:
            wpx = draw.textlength(ln, font=font)
            draw.text(((W - wpx) // 2, y), ln, font=font, fill=(255, 255, 255))
            y += 50
        fp = os.path.join(tmpdir, "frame.jpg")
        canvas.save(fp, "JPEG", quality=90)
        audio_path = os.path.join(tmpdir, "voice.mp3")
        voice_text = song_text.replace("🎤", "").strip()[:200]
        audio = await _tts_bytes(voice_text)
        if audio:
            with open(audio_path, "wb") as f:
                f.write(audio)
        ff = shutil.which("ffmpeg") or ""
        if not ff:
            try:
                import imageio_ffmpeg
                ff = imageio_ffmpeg.get_ffmpeg_exe()
            except Exception:
                ff = ""
        out = os.path.join(tmpdir, "song.mp4")
        if ff:
            dur = 18
            cmd = [ff, "-y", "-loop", "1", "-t", str(dur), "-i", fp]
            if audio:
                cmd += ["-i", audio_path]
            vf = (f"zoompan=z='min(zoom+0.0010,1.15)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={dur*25}:s=720x1280,"
                  f"fps=25,format=yuv420p")
            cmd += ["-filter_complex", f"[0:v]{vf}[v]"]
            cmd += ["-map", "[v]"]
            if audio:
                cmd += ["-map", "1:a", "-c:a", "aac", "-shortest"]
            cmd += ["-t", str(dur), "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
                    "-pix_fmt", "yuv420p", "-movflags", "+faststart", out]
            subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if os.path.isfile(out) and os.path.getsize(out) > 4000:
                return out
        return ""
    except Exception as exc:
        logger.warning("build song clip err: %s", exc)
        return ""


def _build_product_card(photo_bytes, name: str, benefits: str):  # type: ignore[no-untyped-def]
    """Создаёт продающую карточку товара 1080x1080: фото + название + плашки преимуществ.

    Возвращает JPEG байты или None.
    """
    from PIL import Image, ImageDraw, ImageFont
    import io as _io
    W, H = 1080, 1080
    canvas = Image.new("RGB", (W, H), (246, 248, 252))
    draw = ImageDraw.Draw(canvas)
    for i in range(90):
        grad = int(43 + (54 - 43) * (i / 90))
        draw.line([(0, i), (W, i)], fill=(grad, 107, 243))
    try:
        f_title = ImageFont.truetype("C:/Windows/Fonts/arialbd.ttf", 58)
        f_name = ImageFont.truetype("C:/Windows/Fonts/arialbd.ttf", 64)
        f_ben = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 42)
    except Exception:
        f_title = f_name = f_ben = ImageFont.load_default()
    draw.text((60, 130), (name or "Товар")[:40], font=f_name, fill=(15, 23, 42))
    box = (160, 260, 920, 860)
    if photo_bytes:
        try:
            im = Image.open(_io.BytesIO(photo_bytes)).convert("RGB")
            im.thumbnail((760, 760), Image.LANCZOS)
            cw, ch = im.size
            canvas.paste(im, (box[0] + (760 - cw) // 2, box[1] + (760 - ch) // 2))
        except Exception:
            draw.rounded_rectangle(box, radius=36, fill=(226, 232, 244))
    else:
        draw.rounded_rectangle(box, radius=36, fill=(226, 232, 244))
        ph = "ФОТО ТОВАРА"
        wpx = draw.textlength(ph, font=f_title)
        draw.text(((W - wpx) // 2, 520), ph, font=f_title, fill=(120, 133, 160))
    draw.rounded_rectangle((40, 900, W - 40, 1040), radius=28, fill=(255, 255, 255),
                           outline=(43, 107, 243), width=3)
    benefits = [b.strip() for b in (benefits or "").split(",") if b.strip()][:3]
    y = 940
    icons = ["✔", "★", "⚡"]
    for i, bn in enumerate(benefits):
        icon = icons[i % 3]
        draw.text((70, y), f"{icon}  {bn}"[:34], font=f_ben, fill=(15, 23, 42))
        y += 76
    buf = _io.BytesIO()
    canvas.save(buf, "JPEG", quality=92)
    return buf.getvalue()


async def _build_tiktok_video(topic: str, gender: str = "") -> str:
    """Собирает вертикальное TikTok-видео 720x1280.

    Сценарий: 3 сцены → 3 фото → субтитры (Pillow) + озвучка → ffmpeg zoompan.
    Возвращает путь к .mp4 или ''.
    """
    import tempfile, subprocess, shutil
    tmpdir = tempfile.mkdtemp(prefix="ttv_")
    try:
        # 1) Сценарий из 3 коротких фраз.
        from PIL import Image, ImageDraw, ImageFont
        scenes = [f"{topic}", f"{topic} — продолжение...", f"{topic} — финал!"]
        frames = []
        for idx, ph in enumerate(scenes[:3]):
            img_bytes = await _generate_image_bytes(ph)
            if not img_bytes:
                continue
            # 2) Кадр 720x1280 с субтитром внизу.
            im = Image.open(__import__("io").BytesIO(img_bytes)).convert("RGB")
            im.thumbnail((720, 1280), Image.LANCZOS)
            cw, ch = im.size
            canvas = Image.new("RGB", (720, 1280), (10, 10, 14))
            canvas.paste(im, ((720 - cw) // 2, (1280 - ch) // 2))
            draw = ImageDraw.Draw(canvas)
            try:
                font = ImageFont.truetype("C:/Windows/Fonts/arialbd.ttf", 40)
            except Exception:
                font = ImageFont.load_default()
            # Полупрозрачная плашка снизу.
            bar = Image.new("RGBA", (720, 130), (0, 0, 0, 150))
            canvas.paste(bar, (0, 1150), bar)
            import textwrap
            lines = textwrap.wrap(ph, width=26)
            y = 1180
            for ln in lines[:2]:
                wpx = draw.textlength(ln, font=font)
                draw.text(((720 - wpx) // 2, y), ln, font=font, fill=(255, 255, 255))
                y += 52
            fp = os.path.join(tmpdir, f"f{idx}.jpg")
            canvas.save(fp, "JPEG", quality=90)
            frames.append(fp)

        if not frames:
            return ""
        # 3) Озвучка первой сцены (или тишина).
        audio_path = os.path.join(tmpdir, "voice.mp3")
        audio = await _tts_bytes(topic[:200])
        if audio:
            with open(audio_path, "wb") as f:
                f.write(audio)
        # 4) Собираем один клип с zoompan через ffmpeg (доступен локально/docker?).
        ff = shutil.which("ffmpeg") or ""
        if not ff:
            try:
                import imageio_ffmpeg
                ff = imageio_ffmpeg.get_ffmpeg_exe()
            except Exception:
                ff = ""
        out = os.path.join(tmpdir, "tiktok.mp4")
        if ff:
            durs = {"1": 22, "2": 10, "3": 10}  # секунды на каждую сцену
            cmd = [ff, "-y"]
            for i, fr in enumerate(frames):
                cmd += ["-loop", "1", "-t", str(durs[str(i + 1)]), "-i", fr]
            filt = []
            for i in range(len(frames)):
                filt.append(f"[{i}:v]scale=1440:2560,zoompan=z='min(zoom+0.0012,1.10)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={durs[str(i+1)]*25}:s=720x1280,fps=25,format=yuv420p[v{i}]")
            concat_parts = "".join(f"[v{i}]" for i in range(len(frames)))
            filter_complex = ";".join(filt) + f";{concat_parts}concat=n={len(frames)}:v=1:a=0[outv]"
            cmd += ["-filter_complex", filter_complex, "-map", "[outv]"]
            audio_idx = len(frames)  # audio добавляется ПОСЛЕ кадров
            if audio:
                cmd += ["-i", audio_path, "-map", f"{audio_idx}:a"]
            cmd += ["-t", str(sum(durs[str(i + 1)] for i in range(len(frames)))),
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", "-movflags", "+faststart"]
            cmd += [out]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if os.path.isfile(out) and os.path.getsize(out) > 4000:
                for p in frames:
                    try: os.remove(p)
                    except OSError: pass
                return out
        return ""
    except Exception as exc:
        logger.exception("_build_tiktok_video error")
        return ""


async def _polza_headers() -> dict:
    return {"Authorization": f"Bearer {POLZA_API_KEY}", "Content-Type": "application/json"}


async def _polza_image_base64(data: bytes, max_side: int = 1024) -> str:
    """Сжимает фото и возвращает data-URI base64 для Polza.ai."""
    import base64
    try:
        from PIL import Image
        import io as _io
        im = Image.open(_io.BytesIO(data))
        im = im.convert("RGB")
        im.thumbnail((max_side, max_side), Image.LANCZOS)
        buf = _io.BytesIO()
        im.save(buf, "JPEG", quality=90)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return "data:image/jpeg;base64," + base64.b64encode(data).decode()


async def _polza_generate(prompt: str) -> bytes | None:
    """Генерация изображения по тексту через Polza.ai/images/generations.

    Пробует модели по очереди: kling/kling-image-4.0 (главная) → запасные
    (qwen/qwen-image-3-pro, google/nano-banana-3).
    """
    if not POLZA_API_KEY:
        return None
    models = list(dict.fromkeys(POLZA_IMAGE_MODELS))
    for model in models:
        try:
            headers = await _polza_headers()
            payload = {"model": model, "prompt": prompt, "n": 1}
            async with httpx.AsyncClient(timeout=120.0) as client:
                resp = await client.post(f"{POLZA_API_BASE}/images/generations", headers=headers, json=payload)
                decoded = _extract_image_from_polza_response(resp)
                if decoded:
                    return decoded
                # Резерв: chat/completions с image-моделью.
                chat_payload = {"model": model, "messages": [{"role": "user", "content": prompt}]}
                resp = await client.post(f"{POLZA_API_BASE}/chat/completions", headers=headers, json=chat_payload)
                decoded = _extract_image_from_polza_response(resp)
                if decoded:
                    return decoded
        except Exception as exc:
            logger.warning("Polza generate %s error: %s", model, exc)
    return None


def _extract_image_from_polza_response(resp) -> bytes | None:
    """Достаёт картинку (b64/url) из ответа Polza.ai: generations → data[0].b64_json/url,
    chat/completions → choices[0].message.image_url / content."""
    try:
        import base64
        if resp.status_code != 200:
            logger.warning("Polza HTTP %s: %.150s", resp.status_code, resp.text[:150])
            return None
        j = resp.json()
        # images/generations: {"data":[{"b64_json":...  |  "url":...}]}
        data = j.get("data") or []
        if data:
            item = data[0] or {}
            b64 = item.get("b64_json") or item.get("b64_data")
            if b64:
                b64 = str(b64).split(",", 1)[-1]
                raw = base64.b64decode(b64)
                if raw:
                    return raw
            url = item.get("url") or item.get("image_url")
            if url:
                return _download_polza_result(url)
        # chat/completions: choices[0].message
        choices = j.get("choices") or []
        if choices:
            msg = choices[0].get("message") or {}
            img = msg.get("image_url") or {}
            url = img.get("url") if isinstance(img, dict) else None
            if not url:
                url = msg.get("image_url")
            if url:
                return _download_polza_result(url)
        # Сырой data-URI в content
        content = str(choices[0].get("message", {}).get("content", "")) if choices else ""
        if content.startswith("data:image"):
            return base64.b64decode(content.split(",", 1)[-1])
    except Exception as exc:
        logger.warning("Polza extract error: %s", exc)
    return None


def _download_polza_result(url: str) -> bytes | None:
    """Скачивает изображение по URL из ответа Polza.ai (синхронно через httpx)."""
    try:
        import httpx as _h
        with _h.Client(timeout=60.0, follow_redirects=True) as c:
            r = c.get(url)
            if r.status_code == 200 and len(r.content) > 2000:
                return r.content
    except Exception as exc:
        logger.warning("Polza download result error: %s", exc)
    return None


async def _polza_edit_image(photo_bytes: bytes, style_prompt: str) -> bytes | None:
    """Редактирование/стилизация фото с сохранением лица через Polza.ai/images/edits.

    Передаём исходный снимок в images/edits или chat/completions с image-моделью,
    чтобы сохранить лица людей с селфи. Резерв на /images/generations.
    """
    if not POLZA_API_KEY or not photo_bytes:
        return None
    try:
        headers = await _polza_headers()
        image_b64 = await _polza_image_base64(photo_bytes)
        models = list(dict.fromkeys(POLZA_IMAGE_MODELS))
        # 1) images/edits с исходным фото — пробуем все модели по очереди.
        for model in models:
            edit_payload = {"model": model, "prompt": style_prompt, "image": image_b64, "n": 1}
            async with httpx.AsyncClient(timeout=120.0) as client:
                resp = await client.post(f"{POLZA_API_BASE}/images/edits", headers=headers, json=edit_payload)
                decoded = _extract_image_from_polza_response(resp)
                if decoded:
                    return decoded
        # 2) chat/completions с image-моделью (часть провайдеров образов через неё).
        for model in models:
            chat_payload = {
                "model": model,
                "messages": [{"role": "user", "content": [
                    {"type": "text", "text": style_prompt},
                    {"type": "image_url", "image_url": {"url": image_b64}},
                ]}],
            }
            async with httpx.AsyncClient(timeout=120.0) as client:
                resp = await client.post(f"{POLZA_API_BASE}/chat/completions", headers=headers, json=chat_payload)
                decoded = _extract_image_from_polza_response(resp)
                if decoded:
                    return decoded
        # 3) Резерв — генерация по тексту.
        return await _polza_generate(style_prompt)
    except Exception as exc:
        logger.warning("Polza edit error: %s", exc)
        try:
            return await _polza_generate(style_prompt)
        except Exception:
            return None
    return None


async def _polza_animate_video(photo_bytes: bytes, prompt: str) -> bytes | None:
    """«Оживить фото»: видео 9:16 из фото через Polza.ai.

    Пробует модели по очереди: kling/kling-v2-0-master, kling/kling-v1-6-pro,
    bytedance/seedance-2.5-pro, google/veo-3.1 (настраивается POLZA_VIDEO_MODEL /
    POLZA_VIDEO_MODELS). Возвращает MP4-байты.
    """
    if not POLZA_API_KEY or not photo_bytes:
        return None
    models = list(dict.fromkeys(POLZA_VIDEO_MODELS))
    models += ["minimax/video-01-live", "luma/ray-2"]
    image_b64 = await _polza_image_base64(photo_bytes, max_side=1280)
    for model in models:
        try:
            headers = await _polza_headers()
            payload = {"model": model, "prompt": prompt, "image": image_b64, "n": 1}
            async with httpx.AsyncClient(timeout=180.0) as client:
                resp = await client.post(f"{POLZA_API_BASE}/images/edits", headers=headers, json=payload)
                if resp.status_code != 200:
                    logger.warning("Polza animate %s HTTP %s: %.150s", model, resp.status_code, resp.text[:150])
                    continue
                j = resp.json()
                video_url = None
                data = j.get("data") or []
                if data:
                    item = data[0] or {}
                    video_url = item.get("url") or item.get("video_url") or item.get("mp4")
                if not video_url:
                    content = str(j.get("content", ""))
                    if content.startswith("data:video"):
                        import base64 as _b64
                        return _b64.b64decode(content.split(",", 1)[-1])
                    if "http" in content:
                        video_url = content.strip().strip('"')
                if video_url:
                    mp4 = _download_polza_result(str(video_url))
                    if mp4 and len(mp4) > 4000:
                        return mp4
        except Exception as exc:
            logger.warning("Polza animate %s error: %s", model, exc)
    return None


async def _polza_text_to_video(prompt: str) -> bytes | None:
    """«Тренды 9:16 (по тексту)»: text-to-video 9:16 через Polza.ai без фото.

    Пробует модели по очереди (kling, minimax video, luma), как и для оживления
    фото, но без прикреплённого изображения. Возвращает MP4-байты или None.
    """
    if not POLZA_API_KEY:
        return None
    models = list(dict.fromkeys(POLZA_VIDEO_MODELS))
    models += ["minimax/video-01-live", "luma/ray-2"]
    models = list(dict.fromkeys(models))
    for model in models:
        try:
            headers = await _polza_headers()
            payload = {"model": model, "prompt": prompt, "n": 1}
            async with httpx.AsyncClient(timeout=180.0) as client:
                resp = await client.post(f"{POLZA_API_BASE}/images/edits", headers=headers, json=payload)
                if resp.status_code != 200:
                    logger.warning("Polza text2video %s HTTP %s: %.150s", model, resp.status_code, resp.text[:150])
                    continue
                j = resp.json()
                video_url = None
                data = j.get("data") or []
                if data:
                    item = data[0] or {}
                    video_url = item.get("url") or item.get("video_url") or item.get("mp4")
                if not video_url:
                    content = str(j.get("content", ""))
                    if content.startswith("data:video"):
                        import base64 as _b64
                        return _b64.b64decode(content.split(",", 1)[-1])
                    if "http" in content:
                        video_url = content.strip().strip('"')
                if video_url:
                    mp4 = _download_polza_result(str(video_url))
                    if mp4 and len(mp4) > 4000:
                        return mp4
        except Exception as exc:
            logger.warning("Polza text2video %s error: %s", model, exc)
    return None


async def _generate_image_bytes(prompt: str) -> bytes | None:
    """Идеальная генерация изображения: Polza.ai (текст) → FLUX.1 (HF) → GigaChat-Max → Pollinations.

    1) Polza.ai /images/generations (главный провайдер, если задан ключ).
    2) Усиливаем промпт и пробуем FLUX.1 через HF (если задан HF_TOKEN).
    3) Затем GigaChat-Max (function_call='auto') text2image.
    4) При сбое — точный англ. перевод для Pollinations с обрезкой вотермарки.
    """
    enhanced = _enhance_prompt(prompt)

    # 0) Polza.ai — главный провайдер для всех фото-режимов.
    if POLZA_API_KEY:
        try:
            polza_img = await _polza_generate(prompt)
            if polza_img:
                return _apply_natural_skin_finish(polza_img)
        except Exception as exc:
            logger.debug("Polza generate не удался: %s", exc)

    # 1) FLUX.1 через Hugging Face — приоритетный движок (фотореализм).
    if HF_TOKEN:
        try:
            en = await _translate_prompt_en(enhanced)
            flux_img = await _hf_flux_text2image(en, width=768, height=1024)
            if flux_img:
                return _apply_natural_skin_finish(flux_img)
        except Exception as exc:
            logger.debug("FLUX через HF не удался: %s", exc)

    token = None
    try:
        token = await get_gigachat_token()
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   "Authorization": f"Bearer {token}"}
        msgs = [{"role": "user", "content": "Нарисуй: " + enhanced}]
        payload = {"model": "GigaChat-Max", "messages": msgs, "function_call": "auto",
                   "temperature": 1.0}
        async with httpx.AsyncClient(verify=SSL_CONTEXT, timeout=30.0) as client:
            resp = await client.post(f"{GIGACHAT_API_BASE}/chat/completions", headers=headers, json=payload)
            if resp.status_code == 200:
                content = (resp.json()["choices"][0]["message"]["content"] or "")
                m = re.search(r'<img[^>]+src="([^"]+)"', content)
                if m:
                    file_id = m.group(1)
                    async with httpx.AsyncClient(verify=SSL_CONTEXT, timeout=30.0) as c2:
                        r2 = await c2.get(f"{GIGACHAT_API_BASE}/files/{file_id}/content",
                                          headers={"Authorization": f"Bearer {token}"})
                        if r2.status_code == 200 and r2.content and len(r2.content) > 5000:
                            return _apply_natural_skin_finish(r2.content)
                else:
                    logger.warning("GigaChat generate fallback: вернул текст без картинки")
    except Exception as exc:
        logger.warning("GigaChat text2image error: %s", exc)

    # Резерв: Pollinations — переводим на художественный английский, обрезаем вотермарку снизу.
    try:
        en = await _translate_prompt_en(enhanced)
        import urllib.parse
        url = ("https://image.pollinations.ai/prompt/" + urllib.parse.quote(en) +
               "?width=1024&height=1360&nologo=true&safe=true&enhance=true&seed=" + str(abs(hash(prompt)) % 10**6))
        async with httpx.AsyncClient(timeout=60.0, verify=SSL_CONTEXT, follow_redirects=True) as client:
            resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
            if resp.status_code == 200 and len(resp.content) > 5000:
                return _apply_natural_skin_finish(_crop_watermark_bottom(resp.content, 80))
    except Exception as exc:
        logger.warning("Pollinations fallback error: %s", exc)
    return None


# ============================== ОБРАБОТКА ФОТО (Pillow + GigaChat Vision) ==============================
def _prepare_image_for_vision(data: bytes) -> bytes | None:
    """Готовит фото пользователя для Vision: автоповорот, RGB, ресайз 1400px,
    лёгкое усиление контраста и резкости, JPEG quality=88."""
    try:
        from PIL import Image, ImageOps, ImageEnhance, ImageFilter
        import io as _io
        img = Image.open(_io.BytesIO(data))
        img = ImageOps.exif_transpose(img)
        if img.mode != "RGB":
            img = img.convert("RGB")
        img.thumbnail((1400, 1400), Image.LANCZOS)
        img = ImageEnhance.Contrast(img).enhance(1.12)
        img = img.filter(ImageFilter.UnsharpMask(radius=1.2, percent=120, threshold=2))
        buf = _io.BytesIO()
        img.save(buf, "JPEG", quality=88)
        return buf.getvalue()
    except Exception as exc:
        logger.warning("_prepare_image_for_vision error: %s", exc)
        return data


# --- Синтез речи (для озвучки ответов и гороскопа) ---
async def _speech_bytes(text: str) -> bytes:
    """Пробует SaluteSpeech, затем gTTS, затем edge_tts. Возвращает байты аудио или None."""
    # 1) SaluteSpeech (Сбер) — если заданы ключи.
    try:
        data = await _salutespeech_tts(text)
        if data:
            return data
    except Exception as exc:
        logger.warning("SaluteSpeech error: %s", exc)
    # 2) gTTS — резерв, работает надёжно из Амстердама.
    try:
        data = await _gtts_mp3(text)
        if data:
            return data
    except Exception as exc:
        logger.warning("gTTS error: %s", exc)
    # 3) edge_tts — последний резерв.
    try:
        data = await _edge_tts_bytes(text)
        if data:
            return data
    except Exception as exc:
        logger.warning("edge_tts error: %s", exc)
    return b""


async def _salutespeech_tts(text: str) -> bytes:
    """Синтез речи Сбера: POST smartspeech.sber.ru, токен со scope SALUTE_SPEECH_PERS."""
    if not GIGACHAT_CREDENTIALS:
        return b""
    AUTH_URL = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
    SYNTH_URL = "https://smartspeech.sber.ru/rest/v1/text:synthesize"
    try:
        # Токен: переиспользуем из GigaChat, но требует SALUTE scope; пробуем напрямую.
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json",
                   "RqUID": str(uuid.uuid4()), "Authorization": f"Basic {GIGACHAT_CREDENTIALS}"}
        async with httpx.AsyncClient(verify=SSL_CONTEXT, timeout=20.0) as client:
            resp = await client.post(AUTH_URL, headers=headers,
                                     data={"scope": "SALUTE_SPEECH_PERS"})
            if resp.status_code != 200:
                return b""
            token = resp.json().get("access_token", "")
        if not token:
            return b""
        async with httpx.AsyncClient(verify=SSL_CONTEXT, timeout=30.0) as sclient:
            sr = await sclient.post(SYNTH_URL,
                                    headers={"Authorization": f"Bearer {token}",
                                             "Content-Type": "application/x-www-form-urlencoded",
                                             "Accept": "audio/opus"},
                                    data={"text": text[:300], "voice": "Bys_24000", "format": "opus"})
            # Сервер может вернуть opus-аудио; если статус ок и есть body — возвращаем.
            if sr.status_code == 200 and sr.content and len(sr.content) > 300:
                return sr.content
        return b""
    except Exception as exc:
        logger.debug("SaluteSpeech недоступен: %s", exc)
        return b""


async def _gtts_mp3(text: str) -> bytes:
    """gTTS lang='ru' в asyncio.to_thread; возвращает байты .mp3."""
    def _run():
        try:
            from gtts import gTTS
            import io
            buf = io.BytesIO()
            tts = gTTS(text=text[:300], lang="ru", slow=False)
            tts.write_to_fp(buf)
            data = buf.getvalue()
            return data if len(data) > 500 else b""
        except Exception as exc:
            logger.warning("gTTS внутренняя ошибка: %s", exc)
            return b""
    return await asyncio.to_thread(_run)


async def _edge_tts_bytes(text: str) -> bytes:
    """edge_tts (тро premium резерв)."""
    try:
        import edge_tts
        com = edge_tts.Communicate(text[:300], voice="ru-RU-DmitryNeural")
        chunks = bytearray()
        async for chunk in com.stream():
            if chunk.get("type") == "audio":
                chunks.extend(chunk.get("data") or b"")
        return bytes(chunks) if len(chunks) > 1000 else b""
    except Exception as exc:
        logger.warning("edge_tts error: %s", exc)
        return b""


async def _tts_bytes(text: str, voice: str = "ru-RU-DmitryNeural") -> bytes | None:
    """Обёртка для обратной совместимости: возвращает байты аудио через новый движок."""
    data = await _speech_bytes(text)
    return data if data else None


async def _send_with_word_answer(message: Message, text: str):
    """Отправляет обычный чистый ответ без inline-кнопок (Озвучить/Word убраны)."""
    try:
        await message.answer(text, parse_mode="HTML")
    except Exception:
        await message.answer(text)


_TEXT_CACHE = {}


# ============================== ГОРОСКОП ==============================
ZODIAC_SIGNS = ["Овен", "Телец", "Близнецы", "Рак", "Лев", "Дева", "Весы", "Скорпион",
                "Стрелец", "Козерог", "Водолей", "Рыбы"]


def _ensure_zodiac_columns():
    try:
        with db() as conn:
            for col in ("zodiac TEXT DEFAULT ''", "daily_horoscope INTEGER DEFAULT 0"):
                try:
                    conn.execute(f"ALTER TABLE users ADD COLUMN {col}")
                except Exception:
                    pass
    except Exception as exc:
        logger.warning("zodiac columns: %s", exc)


def get_zodiac(user_id: int) -> str:
    u = get_user_by_id(user_id)
    return (u or {}).get("zodiac", "") or ""


def set_zodiac(user_id: int, sign: str) -> None:
    with db() as conn:
        conn.execute("UPDATE users SET zodiac = ? WHERE user_id = ?", (sign, user_id))


def get_horoscope_on(user_id: int) -> bool:
    u = get_user_by_id(user_id)
    return bool(u and int((u or {}).get("daily_horoscope") or 0) == 1)


def set_horoscope_on(user_id: int, on: bool) -> None:
    with db() as conn:
        conn.execute("UPDATE users SET daily_horoscope = ? WHERE user_id = ?", (1 if on else 0, user_id))


def zodiac_keyboard() -> ReplyKeyboardMarkup:
    rows = []
    for i in range(0, 12, 3):
        rows.append([KeyboardButton(text=ZODIAC_SIGNS[i]),
                     KeyboardButton(text=ZODIAC_SIGNS[i+1]),
                     KeyboardButton(text=ZODIAC_SIGNS[i+2])])
    rows.append([KeyboardButton(text="🔙 Назад в меню")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=True)


async def _generate_horoscope(sign: str) -> str:
    today = datetime.now(MIASS_TZ).strftime("%d.%m.%Y")
    try:
        reply = await gigachat_chat([
            {"role": "system", "content": "Ты — астролог. Пиши короткий добрый прогноз на день (3-5 предложений), без воды, по-русски."},
            {"role": "user", "content": f"Гороскоп на {today} для знака {sign}."},
        ], timeout=40.0)
        return (reply or "").strip()
    except Exception as exc:
        logger.error("horoscope error: %s", exc)
        return f"🌟 {sign}: хороший день для новых идей и приятных встреч!"


def horoscope_inline(sign: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔊 Озвучить голосом", callback_data="horoscope_tts"),
         InlineKeyboardButton(text="🌅 Утренний прогноз: Вкл/Выкл", callback_data="horoscope_toggle")],
        [InlineKeyboardButton(text="🔄 Сменить знак", callback_data="horoscope:pick"),
         InlineKeyboardButton(text="📤 Поделиться с другом", callback_data="horoscope_share")],
    ])


async def horoscope_cycle():
    """Раз в 15 мин: утром 08:30-09:00 (UTC+5) шлём прогноз включившим."""
    _ensure_zodiac_columns()
    while True:
        try:
            now = datetime.now(MIASS_TZ)
            if now.hour == 8 and now.minute >= 30:
                with db() as conn:
                    users = [dict(r) for r in conn.execute(
                        "SELECT user_id FROM users WHERE daily_horoscope = 1 AND zodiac != ''").fetchall()]
                for u in users:
                    try:
                        sign = get_zodiac(u["user_id"])
                        if sign and format_access_countdown(u["user_id"]).get("active"):
                            text = await _generate_horoscope(sign)
                            await bot.send_message(u["user_id"],
                                                   f"🌅 **Утренний гороскоп** ({sign})\n\n{text}",
                                                   reply_markup=horoscope_inline(sign), parse_mode="HTML")
                    except Exception as exc:
                        logger.debug("horoscope send: %s", exc)
                await asyncio.sleep(3500)  # задержка после утреннего окна
        except Exception as exc:
            logger.warning("horoscope cycle: %s", exc)
        await asyncio.sleep(900)


async def _yookassa_sync_cycle():
    """Раз в 2 минуты сверяет pending-платежи ЮKassa с реальным статусом.

    Если вебhook по какой-то причине не пришёл (таймаут, потеря запроса), а платёж
    фактически оплачен (payment.status == "succeeded"), начисляем купленные ✦ или
    подписку. Идемпотентность обеспечивает _apply_succeeded_payment (одно начисление).
    """
    while True:
        try:
            if YOOKASSA_SHOP_ID and YOOKASSA_SECRET_KEY:
                with db() as conn:
                    pending = [dict(r) for r in conn.execute(
                        "SELECT payment_id, user_id, item_type FROM payments "
                        "WHERE status = 'pending'").fetchall()]
                for p in pending:
                    try:
                        auth = (YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY)
                        async with httpx.AsyncClient(timeout=20.0) as client:
                            resp = await client.get(
                                f"https://api.yookassa.ru/v3/payments/{p['payment_id']}",
                                auth=auth)
                        if resp.status_code == 200:
                            data = resp.json()
                            status = (data.get("status") or "")
                            amount_val = data.get("amount", {}).get("value", "0") or "0"
                            if status == "succeeded" and _apply_succeeded_payment(
                                    p["payment_id"], int(p["user_id"] or 0), p["item_type"],
                                    int(float(amount_val))):
                                u = get_user_by_id(int(p["user_id"] or 0))
                                if u:
                                    _spawn(notify_admin_purchase(u))
                    except Exception as exc:
                        logger.warning("yookassa sync %s: %s", p.get("payment_id"), exc)
        except Exception as exc:
            logger.warning("yookassa sync cycle: %s", exc)
        await asyncio.sleep(120)


# ============================== ФИШКИ И ИГРЫ ==============================
def games_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔥 Дружеская прожарка", callback_data="game:roast")],
        [InlineKeyboardButton(text="💞 Совместимость имён", callback_data="game:compat")],
        [InlineKeyboardButton(text="🧠 Объясни на пальцах и играх", callback_data="game:explain")],
        [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="main_menu")],
    ])


def trends_inline() -> InlineKeyboardMarkup:
    """Готовые стили и тренды в 1 тап (картинка/документ Word)."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⚡ Половинки лиц (До/После)",
                              callback_data="trend:photo:Половинки лиц: одна real-фото, вторая аниме, одна личность")],
        [InlineKeyboardButton(text="⚡ Селфи в зимнем лесу",
                              callback_data="trend:photo:Селфи в зимнем лесу, тёплый свитер, мягкий свет")],
        [InlineKeyboardButton(text="⚡ Коллаж Y2K",
                              callback_data="trend:photo:Коллаж Y2K в стиле гламур, блёстки, ретро")],
        [InlineKeyboardButton(text="⚡ Киберпанк-портрет",
                              callback_data="trend:photo:Киберпанк-портрет, неон, хром, футуризм")],
        [InlineKeyboardButton(text="⚡ Аниме-аватарка",
                              callback_data="trend:photo:Аниме-аватарка, яркие волосы, кавай")],
        [InlineKeyboardButton(text="⚡ Шуба и студийный портрет",
                              callback_data="trend:photo:Шуба и студийный портрет, глянец, гламур")],
        [InlineKeyboardButton(text="📄 Реферат / Договор Word", callback_data="trend:word:")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="main_menu")],
    ])


@_router.callback_query(F.data.startswith("trend:"))
async def cb_trend(call: CallbackQuery):
    """Тренд-стиль в 1 тап: trend:<type>:<prompt>."""
    try:
        _kind, _type, prompt = call.data.split(":", 2)
    except ValueError:
        await call.answer()
        return
    uid = call.from_user.id
    prompt = prompt.strip()
    if _type == "photo":
        await call.message.answer("🎨 Рисую, пару секунд...")
        async with keep_typing(call.message.bot, call.message.chat.id, action="upload_photo"):
            img = await _gigachat_draw(prompt) or await _pollinations_draw(prompt)
        if img:
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="📤 Поделиться с другом", callback_data="share")]
            ])
            await call.message.answer_photo(BufferedInputFile(img, filename="art.jpg"),
                                            caption="🎨 Готово!", reply_markup=kb)
        else:
            await call.message.answer("⚠️ Не удалось нарисовать. Попробуй другую идею.")
        await call.answer()
        return
    if _type == "word":
        _set_ui_state(uid, {"wait": "doc_topic"})
        await call.message.answer("📄 Напиши, какой документ нужен (реферат, договор, заявление, резюме...):")
        await call.answer()
        return
    await call.answer()


async def _roast(name: str) -> str:
    try:
        return (await gigachat_chat([
            {"role": "system", "content": "Ты — добрый дружеский стендап-комик. Сделай вежливый, смешной подкол без оскорблений (2-3 предложения)."},
            {"role": "user", "content": f"Прожарь {name}."}], timeout=30.0)).strip()
    except Exception:
        return f"🔥 {name}: единственный человек, который открывает дверь и на автомате ждёт, пока она сама откроется!"


async def _compat(name1: str, name2: str) -> str:
    try:
        return (await gigachat_chat([
            {"role": "system", "content": "Ты — шутливый эксперт по совместимости имён. Дай процент совместимости и смешной разбор дуэта (2-3 предложения)."},
            {"role": "user", "content": f"Совместимость {name1} и {name2}."}], timeout=30.0)).strip()
    except Exception:
        return f"💞 {name1} & {name2} — совместимость 87%. Яркий дуэт!"


async def _explain(topic: str) -> str:
    try:
        return (await gigachat_chat([
            {"role": "system", "content": "Ты объясняешь сложные темы за 30 секунд на примерах из игр и жизни, простым языком."},
            {"role": "user", "content": f"Объясни: {topic}"}], timeout=30.0)).strip()
    except Exception:
        return f"🧠 Про «{topic}»: представь, что это уровень в игре — проходишь по шагам, и всё становится просто!"



# ============================== КОМАНДЫ И CALLBACK (НОВЫЕ) ==============================
@_router.message(Command("word"))
async def cmd_word(message: Message):
    if not _is_allowed(message):
        return
    uid = message.from_user.id
    get_or_create_user(uid, message.from_user.username or "", message.from_user.first_name or "")
    _set_ui_state(uid, {"wait": "doc_topic"})
    await message.answer("📄 **Документ Word**\nОпиши, какой документ нужен — я соберу готовый .docx.",
                         reply_markup=ReplyKeyboardRemove(), parse_mode="HTML")


@_router.message(Command("horoscope"))
async def cmd_horoscope(message: Message):
    if not _is_allowed(message):
        return
    uid = message.from_user.id
    if not get_zodiac(uid):
        await message.answer("🔮 Выбери свой знак зодиака:", reply_markup=zodiac_keyboard())
        return
    sign = get_zodiac(uid)
    async with keep_typing(message.bot, message.chat.id):
        text = await _generate_horoscope(sign)
    await message.answer(f"🔮 **Гороскоп ({sign})**\n\n{text}", reply_markup=horoscope_inline(sign), parse_mode="HTML")


@_router.message(Command("games"))
async def cmd_games(message: Message):
    if not _is_allowed(message):
        return
    await message.answer("🎭 **Фишки и игры** — выбери:", reply_markup=games_keyboard())


@_router.message(Command("access"))
async def cmd_access(message: Message):
    if not _is_allowed(message):
        return
    uid = message.from_user.id
    await message.answer("👤 **Ваш доступ**\n" + access_text_for(uid), parse_mode="HTML",
                         reply_markup=ReplyKeyboardRemove())


# ---------------------------------------------------------------------------
# Публичная оферта и Политика обработки персональных данных (152-ФЗ).
# Реквизиты исполнителя-самозанятого (422-ФЗ) настраиваются через env.
# ---------------------------------------------------------------------------
_SELF_EMPLOYED_FIO_LINE = SELF_EMPLOYED_FIO or "Плательщик НПД (самозанятый)"
_SELF_EMPLOYED_INN_LINE = SELF_EMPLOYED_INN or "указывается в чеке Мой налог"

RULES_TEXT = f"""📜 <b>Правила сервиса, Публичная оферта и Политика ПДн</b>

Документ размещён постоянно и открыт для ознакомления по команде /rules, а также в разделе «Профиль» мини-приложения (кнопка «📜 Правила сервиса и оферта»).

—————

<b>ПУБЛИЧНАЯ ОФЕРТА</b>
на оказание цифровых услуг сервиса NeuroBot AI

<b>1. Общие положения</b>
1.1. Настоящий документ является официальным предложением (публичной офертой) Исполнителя — самозанятого, применяющего специальный налоговый режим «Налог на профессиональный доход» (НПД) в порядке <b>Федерального закона от 27.11.2018 № 422-ФЗ</b>, в лице {_SELF_EMPLOYED_FIO_LINE} (ИНН: {_SELF_EMPLOYED_INN_LINE}), обращённым к неопределённому кругу лиц заключить договор оказания цифровых услуг сервиса NeuroBot AI на условиях, изложенных ниже.
1.2. Доступ к сервису предоставляется посредством Telegram-бота и мини-приложения NeuroBot AI. Местом нахождения Исполнителя является г. Миасс, Россия.
1.3. Акцептом настоящей оферты признаётся совершение Пользователем любого из следующих действий: начало использования сервиса; оплата тарифа/пакета генераций; проставление отметки о согласии с условиями оферты при оплате. С момента совершения акцепта договор считается заключённым (ст. 438 ГК РФ).
1.4. В соответствии со ст. 428 ГК РФ настоящий договор является договором присоединения. Продолжая работу с сервисом, Пользователь соглашается с его условиями.

<b>2. Предмет договора</b>
2.1. Исполнитель предоставляет Пользователю доступ к цифровым услугам NeuroBot AI: генерация изображений, обработка фото, создание текстов, видео и иных результатов с применением технологий искусственного интеллекта (далее — «Услуги»).
2.2. Объём и стоимость Услуг определяются выбранным Пользователем тарифным планом.

<b>3. Тарифы и порядок оплаты</b>
3.1. Оплата производится в рублях РФ удалённо, в том числе через платёжную платформу ЮKassa (ООО «НКО ЮМани»).
3.2. Стоимость пакетов генераций («✦» — условная единица — звезда):
• <b>6 ✦ — 590 ₽</b> (пакет «💑 Пара + старт» — 1 парное фото + 1 одиночное фото или 6 фото);
• <b>21 ✦ — 690 ₽</b> (пакет «🎬 Живые видео 9:16» — 7 живых видео по 3 ✦ или 21 фото);
• <b>20 ✦ — 990 ₽</b> (пакет «✨ Стандарт» — 20 журнальных образов);
• <b>30 ✦ — 1 290 ₽</b> (пакет «🔥 Хит / 30 образов» — самый выгодный, выбор клиентов).
3.3. Стоимость услуг может изменяться Исполнителем в одностороннем порядке. Оплата списывается по тарифу, действовавшему на момент оплаты.
3.4. Списание условных единиц: <b>1 ✦</b> — за одиночное фото (включая «⭐ Фото со звездой»), <b>3 ✦</b> — за живое видео 9:16, <b>5 ✦</b> — за парное фото (для двоих). Фактический тариф списания доводится до Пользователя в интерфейсе перед генерацией.
3.5. Оплаченные условные единицы не имеют денежного эквивалента и используются исключительно для получения Услуг в рамках сервиса.

<b>4. Права и обязанности Пользователя. Ограничения</b>
4.1. Пользователь обязуется использовать Услуги только в законных целях и не нарушать законодательство Российской Федерации.
4.2. <b>Запрещается</b> использовать сервис для создания и распространения: материалов, содержащих порнографию, эротику и обнажённую натуру (18+); контента, пропагандирующего или демонстрирующего насилие и жестокость; изображений/обработки чужих фотографий без согласия изображённого лица; подделки документов, удостоверений личности (в т.ч. паспортов); материалов, связанных с наркотическими средствами; а также иного контента, запрещённого законодательством РФ.
4.3. При выявлении нарушений Исполнитель вправе отказать в оказании Услуг, в том числе в автоматическом режиме на основе фильтра запрещённых запросов.
4.4. Пользователь гарантирует наличие всех прав и согласий в отношении загружаемых им фотографий и иных материалов.

<b>5. Автовозврат условных единиц</b>
5.1. При техническом сбое нейросети, приведшем к невозможности выдать результат, списанные условные единицы автоматически возвращаются на баланс Пользователя без дополнительного запроса.
5.2. Оплаченные денежные средства не возвращаются после оказания Услуг. Пользователь вправе отказаться от неоказанных Услуг до их оказания — в этом случае денежные средства возвращаются за вычетом фактически оказанных Услуг.

<b>6. Чеки (НПД, 422-ФЗ)</b>
6.1. Исполнитель, применяя специальный налоговый режим «Налог на профессиональный доход» (Федеральный закон от 27.11.2018 № 422-ФЗ), формирует чек на каждое полученное от Пользователя вознаграждение с использованием приложения «Мой налог» и передаёт чек Пользователю в установленном порядке. Реквизиты обособленного подразделения Исполнителя: {_SELF_EMPLOYED_FIO_LINE} (ИНН: {_SELF_EMPLOYED_INN_LINE}).

<b>7. Ответственность</b>
7.1. Сервис предоставляется «как есть». Результаты, созданные технологиями искусственного интеллекта, могут отличаться от ожиданий Пользователя, и их качество не гарантируется.
7.2. Исполнитель не несёт ответственности за убытки, возникшие в результате недобросовестного или недопустимого использования сервиса, в том числе в нарушение п. 4 настоящей оферты.

<b>8. Внесение изменений</b>
8.1. Исполнитель вправе изменять условия настоящей оферты. Новая редакция вступает в силу с момента публикации.

<b>9. Реквизиты Исполнителя</b>
9.1. Исполнитель: {_SELF_EMPLOYED_FIO_LINE}.
9.2. ИНН: {_SELF_EMPLOYED_INN_LINE}.
9.3. Режим налогообложения: НПД (самозанятый) по Федеральному закону № 422-ФЗ.
9.4. Место нахождения: г. Миасс, Челябинская область, Россия.
9.5. Связь: через «💬 Поддержку» в мини-приложении или обращение в чате бота.

—————

<b>ПОЛИТИКА ОБРАБОТКИ ПЕРСОНАЛЬНЫХ ДАННЫХ</b>
(POLITICS 152-FZ)

<b>1. Общие положения</b>
1.1. Настоящая Политика обработки персональных данных (далее — «Политика») разработана в соответствии с Федеральным законом от 27 июля 2006 г. № 152-ФЗ «О персональных данных» и определяет порядок обработки персональных данных Пользователей сервиса NeuroBot AI.
1.2. Оператор персональных данных — {_SELF_EMPLOYED_FIO_LINE} (ИНН: {_SELF_EMPLOYED_INN_LINE}), г. Миасс.
1.3. Используя сервис, Пользователь даёт согласие на обработку своих персональных данных в соответствии с настоящей Политикой.

<b>2. Состав обрабатываемых данных</b>
2.1. Обрабатываются следующие персональные данные: имя, фамилия, имя пользователя (@username) и идентификатор пользователя в Telegram; данные об оплате (номер заказа, сумма, дата); история обращений в поддержку; загружаемые Пользователем фотографии (обрабатываются автоматически для оказания Услуг).
2.2. Платёжные реквизиты банковских карт не обрабатываются и не хранятся Исполнителем: оплата проводится через платёжную платформу ЮKassa (ООО «НКО ЮМани»).

<b>3. Цели обработки</b>
3.1. Обработка осуществляется в целях: оказания Услуг; проведения платежей; идентификации Пользователя; технической поддержки; информирования о тарифах и акциях; соблюдения требований законодательства РФ (в т.ч. фискальных требований по 422-ФЗ).

<b>4. Правовые основания</b>
4.1. Обработка осуществляется на основании: согласия Пользователя (152-ФЗ); договора (публичной оферты); законных интересов Оператора; а также в случаях, предусмотренных законодательством РФ.

<b>5. Порядок и сроки обработки</b>
5.1. Обработка ведётся с использованием средств автоматизации и без них.
5.2. Загруженные фотографии обрабатываются автоматически и не хранятся дольше, чем требуется для исполнения Услуги. Результаты генерации удаляются автоматически через 1 час.
5.3. Иные персональные данные хранятся не дольше, чем это необходимо для целей обработки или предусмотрено законодательством РФ, и удаляются по достижении целей обработки либо по отзыву согласия.

<b>6. Защита персональных данных</b>
6.1. Оператор принимает необходимые правовые, организационные и технические меры для защиты персональных данных от неправомерного доступа, уничтожения, изменения, блокирования, копирования и распространения.

<b>7. Передача третьим лицам</b>
7.1. Персональные данные передаются третьим лицам только при оказании Услуг и в объёме, необходимом для этого (в том числе платёжной платформе ЮKassa для проведения оплаты), а также в случаях, установленных законодательством РФ.

<b>8. Права Пользователя</b>
8.1. Пользователь вправе: получать информацию об обработке своих персональных данных; требовать уточнения, блокирования или уничтожения своих данных; отозвать согласие на обработку персональных данных.

<b>9. Отзыв согласия</b>
9.1. Для отзыва согласия на обработку персональных данных Пользователь направляет обращение через «💬 Поддержку» в мини-приложении либо в чат бота с пометкой «Отзыв согласия на обработку ПДн», указав свой Telegram ID.
9.2. После отзыва согласия Оператор прекращает обработку и удаляет данные в разумный срок, за исключением случаев, когда обработка требуется по закону (в том числе фискальные документы по 422-ФЗ). После отзыва согласия оказание Услуг продолжается в объёме, не требующем обработки персональных данных, либо прекращается.

<b>10. Заключительные положения</b>
10.1. Продолжая работу с сервисом, вы принимаете условия публичной оферты и настоящей Политики.
10.2. Оператор: {_SELF_EMPLOYED_FIO_LINE}, ИНН: {_SELF_EMPLOYED_INN_LINE}, г. Миасс.
"""


@_router.message(Command("rules"))
async def cmd_rules(message: Message):
    if not _is_allowed(message):
        return
    await message.answer(RULES_TEXT, parse_mode="HTML", reply_markup=ReplyKeyboardRemove())


@_router.callback_query(F.data == "main_menu")
async def cb_main_menu(call: CallbackQuery):
    await call.message.answer("Главное меню:", reply_markup=ReplyKeyboardRemove())
    await call.answer()


@_router.callback_query(F.data == "horoscope:pick")
async def cb_horo_pick(call: CallbackQuery):
    await call.message.answer("🔮 Выбери знак зодиака:", reply_markup=zodiac_keyboard())
    await call.answer()


@_router.callback_query(F.data == "word:demo")
async def cb_word_demo(call: CallbackQuery):
    uid = call.from_user.id
    demo_text = ("Пример документа Word\n\nЭтот файл сгенерирован NeuroBot AI за 5 секунд. "
                 "Рефераты, договоры, заявления, резюме — всё можно собрать в один клик.")
    doc = await make_document_for_user(uid, demo_text) if False else await _demo_docx()
    if doc:
        await call.message.answer_document(BufferedInputFile(doc, filename="demo.docx"), caption="⚡ Пример Word")
    else:
        await call.message.answer("⚡ Документ Word недоступен — опиши тему кнопкой «📄 Документ Word».")
    await call.answer()


async def _demo_docx() -> bytes | None:
    try:
        return await asyncio.to_thread(_build_docx_bytes,
            "Пример документа Word\n\nЭтот файл сгенерирован NeuroBot AI за 5 секунд.", "Пример")
    except Exception:
        return None


@_router.callback_query(F.data == "refer")
async def cb_refer(call: CallbackQuery):
    uid = call.from_user.id
    try:
        me = await call.message.bot.me()
        uname = me.username or ""
    except Exception:
        uname = ""
    await call.message.answer(get_refer_text(uid, uname), parse_mode="HTML")
    await call.answer()


# --- Отзывы: бонус +1 день ---
def _review_bonus_given(user_id: int) -> bool:
    u = get_user_by_id(user_id)
    return bool(u and int((u or {}).get("review_bonus") or 0) == 1)


def _ensure_review_bonus_col():
    try:
        with db() as conn:
            try:
                conn.execute("ALTER TABLE users ADD COLUMN review_bonus INTEGER DEFAULT 0")
            except Exception:
                pass
    except Exception:
        pass


@_router.callback_query(F.data == "review:ask_bonus")
async def cb_review_ask(call: CallbackQuery):
    uid = call.from_user.id
    _ensure_review_bonus_col()
    _set_ui_state(uid, {"wait": "review_text"})
    await call.message.answer("📝 Напиши отзыв одним сообщением — **+1 день** за первый отзыв!")
    await call.answer()


# --- Озвучка ответа (inline 🔊) ---
@_router.callback_query(F.data.startswith("tts:"))
async def cb_tts(call: CallbackQuery):
    uid = call.from_user.id
    key = call.data.split(":", 1)[1]
    text = _TEXT_CACHE.get(key, "")
    if not text:
        await call.answer("⚠️ Текст не найден", show_alert=True)
        return
    await call.answer("🔊 Озвучиваю...")
    gender = get_user_gender(uid)
    voice = "ru-RU-SvetlanaNeural" if gender == "female" else "ru-RU-DmitryNeural"
    audio = await _tts_bytes(text, voice)
    if not audio:
        await call.message.answer("⚠️ Не удалось озвучить.")
        return
    import io
    await call.message.answer_voice(BufferedInputFile(audio, filename="voice.ogg"))


# --- Сохранение ответа в Word (inline 📄) ---
@_router.callback_query(F.data.startswith("word:"))
async def cb_word(call: CallbackQuery):
    key = call.data.split(":", 1)[1]
    text = _TEXT_CACHE.get(key, "")
    if not text:
        await call.answer("⚠️ Текст не найден", show_alert=True)
        return
    await call.answer("📄 Собираю Word...")
    doc = await asyncio.to_thread(_build_docx_bytes, text, "Ответ NeuroBot AI")
    if doc:
        await call.message.answer_document(BufferedInputFile(doc, filename="answer.docx"),
                                           caption="📄 Ответ в файле Word")
    else:
        await call.message.answer("⚠️ Не удалось собрать Word.")


# --- Гороскоп inline ---
@_router.callback_query(F.data == "horoscope_tts")
async def cb_horo_tts(call: CallbackQuery):
    uid = call.from_user.id
    sign = get_zodiac(uid)
    if not sign:
        await call.answer("Сначала выбери знак", show_alert=True)
        return
    text = await _generate_horoscope(sign)
    audio = await _tts_bytes(f"Гороскоп для {sign}: {text}", "ru-RU-SvetlanaNeural")
    if audio:
        await call.message.answer_voice(BufferedInputFile(audio, filename="horo.ogg"))
    await call.answer()


@_router.callback_query(F.data == "horoscope_toggle")
async def cb_horo_toggle(call: CallbackQuery):
    uid = call.from_user.id
    cur = get_horoscope_on(uid)
    set_horoscope_on(uid, not cur)
    await call.message.answer("🌅 Утренний прогноз: " + ("**включён**" if not cur else "**выключен**"),
                              parse_mode="HTML")
    await call.answer()


@_router.callback_query(F.data == "horoscope_share")
async def cb_horo_share(call: CallbackQuery):
    uid = call.from_user.id
    sign = get_zodiac(uid) or "твой знак"
    text = await _generate_horoscope(sign)
    try:
        me = await call.message.bot.me()
        uname = me.username or "neurobot"
    except Exception:
        uname = "neurobot"
    await call.message.answer(f"🔮 Гороскоп ({sign})\n\n{text}\n\n— от @{uname}")
    await call.answer()


# --- Фишки и игры inline ---
@_router.callback_query(F.data == "game:roast")
async def cb_game_roast(call: CallbackQuery):
    uid = call.from_user.id
    _set_ui_state(uid, {"wait": "game_roast"})
    await call.message.answer("🔥 Напиши имя друга (или @username) для дружеской прожарки:")
    await call.answer()


@_router.callback_query(F.data == "game:compat")
async def cb_game_compat(call: CallbackQuery):
    uid = call.from_user.id
    _set_ui_state(uid, {"wait": "game_compat"})
    await call.message.answer("💞 Напиши два имени через запятую (например: Маша, Ваня):")
    await call.answer()


@_router.callback_query(F.data == "game:explain")
async def cb_game_explain(call: CallbackQuery):
    uid = call.from_user.id
    _set_ui_state(uid, {"wait": "game_explain"})
    await call.message.answer("🧠 Напиши сложную тему — объясню за 30 секунд на примерах из игр и жизни:")
    await call.answer()


def _persistent_kb_text() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📤 Поделиться с другом", callback_data="share")]
    ])


@_router.callback_query(F.data == "share")
async def cb_share(call: CallbackQuery):
    await call.answer()
# ============================== MAIN ==============================
async def main():
    init_db()
    _ensure_zodiac_columns()  # колонки zodiac/daily_horoscope
    _ensure_review_bonus_col()  # колонка review_bonus (бонус +1 день)
    _ensure_gens_left_col()  # колонка gens_left (баланс генераций / коины)
    _normalize_unpaid_gens_left()  # неоплаченным без покупок ставим ровно 1 коин
    _load_owner_by_username()  # восстанавливаем владельца @iyitwe из БД
    logger.info("БД инициализирована: %s", DB_PATH)

    global bot
    bot = Bot(token=TOKEN)
    dp = Dispatcher()
    dp.include_router(_router)

    # Системное меню команд Telegram (кнопка «Меню» появляется сразу).
    try:
        await bot.set_my_commands([
            BotCommand(command="start", description="🚀 Главное меню"),
            BotCommand(command="word", description="📄 Создать документ Word"),
            BotCommand(command="horoscope", description="🔮 Гороскоп на сегодня"),
            BotCommand(command="games", description="🎭 Фишки и игры"),
            BotCommand(command="access", description="⏳ Мой доступ и тарифы"),
BotCommand(command="rules", description="📜 Правила сервиса и оферта"),
        ])
    except Exception as exc:
        logger.warning("Не удалось установить команды бота: %s", exc)

    # Постоянная синяя кнопка WebApp слева от поля ввода.
    if PUBLIC_URL:
        try:
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
                text="Открыть NeuroBot",
                web_app=WebAppInfo(url=f"{PUBLIC_URL.rstrip('/')}/webapp?{_webapp_version_qs()}"),
            ))
        except Exception as exc:
            logger.warning("Не удалось установить menu_button WebApp: %s", exc)

    # Запускаем ЮKassa-сервер и цикл гороскопов в фоне.
    _spawn(_start_yookassa_server())
    _spawn(horoscope_cycle())
    _spawn(_yookassa_sync_cycle())

    logger.info("NeuroBot AI (TG) запущен! polling...")
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN / BOT_TOKEN / TOKEN не задан")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Stopped")
