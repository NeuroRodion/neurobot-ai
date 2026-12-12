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
ADMIN_IDS = [s.strip() for s in os.getenv("ADMIN_IDS", "").split(",") if s.strip()]

# GigaChat
GIGACHAT_CREDENTIALS = os.getenv("GIGACHAT_CREDENTIALS", "").strip()
GIGACHAT_AUTH_URL = os.getenv("GIGACHAT_AUTH_URL", "https://ngw.devices.sberbank.ru:9443/api/v2/oauth").strip()
GIGACHAT_API_BASE = os.getenv("GIGACHAT_API_BASE", "https://gigachat.devices.sberbank.ru/api/v1").rstrip("/")
GIGACHAT_SCOPE = os.getenv("GIGACHAT_SCOPE", "GIGACHAT_API_PERS").strip()
GIGACHAT_MODEL = os.getenv("GIGACHAT_MODEL", "GigaChat").strip()

# ЮKassa
YOOKASSA_SHOP_ID = os.getenv("YOOKASSA_SHOP_ID", "").strip()
YOOKASSA_SECRET_KEY = os.getenv("YOOKASSA_SECRET_KEY", "").strip()
PUBLIC_URL = os.getenv("PUBLIC_URL", "").strip()

# База
_TG_DB_DEFAULT = "/app/data/tg_bot.db" if os.path.isdir("/app/data") else os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "tg_bot.db")
DB_PATH = os.getenv("TG_DB_PATH", "").strip() or _TG_DB_DEFAULT

# Триал
TRIAL_DAYS = 7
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
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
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
                  "created_at TEXT, last_active_at TEXT, ui_state TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS bot_settings (key TEXT PRIMARY KEY, value TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS feedback (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                  "user_id INTEGER, text TEXT, created_at TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS payments (payment_id TEXT PRIMARY KEY, user_id INTEGER, "
                  "item_type TEXT, amount INTEGER, status TEXT DEFAULT 'pending', created_at TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS promocodes (code TEXT PRIMARY KEY, bonus_days INTEGER, "
                  "max_uses INTEGER DEFAULT 1, used_count INTEGER DEFAULT 0, expires_at TEXT, created_at TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS processed (key TEXT PRIMARY KEY, created_at INTEGER)")
        for k, v in {
            "price_7d": str(PRICE_7D_DEFAULT), "price_30d": str(PRICE_30D_DEFAULT),
            "price_90d": str(PRICE_90D_DEFAULT),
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


def get_price_90d() -> int:
    try:
        return int(float(get_setting("price_90d", str(PRICE_90D_DEFAULT))))
    except Exception:
        return PRICE_90D_DEFAULT


def is_admin(user_id) -> bool:
    candidate = str(user_id).strip()
    if ADMIN_ID and int(ADMIN_ID) != 0 and candidate == str(ADMIN_ID).strip():
        return True
    return candidate in ADMIN_IDS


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
                "INSERT INTO users (user_id, username, first_name, plan, trial_until, created_at, last_active_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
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


# Системный промпт с учётом пола (живой, дружелюбный, без слащавости).
BASE_CORE = (
    f"Ты — {BOT_NAME}, живой, дружелюбный и искренний AI-помощник, созданный разработчиком {DEVELOPER_NAME}. "
    "Общайся естественно, тепло и по-современному, как умный друг. НЕ используй слащавые обращения "
    "«солнышко», «родненький», «зайка», «милая/милый», «дорогая/дорогой», «золотце» и подобные. "
    "Будь лаконичным и по делу, помогай ясно и поддерживающе."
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
    return f"https://t.me/neurobot_ai?start=ref_{user_id}"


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


async def create_yookassa_payment(user_id: int, item_type: str, amount: int, description: str) -> str:
    if not YOOKASSA_SHOP_ID or not YOOKASSA_SECRET_KEY:
        return ""
    auth = (YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY)
    headers = {"Idempotence-Key": str(uuid.uuid4()), "Content-Type": "application/json"}
    payload = {
        "amount": {"value": f"{amount}.00", "currency": "RUB"},
        "confirmation": {"type": "redirect", "return_url": f"{PUBLIC_URL.rstrip('/')}/tg_success"},
        "capture": True,
        "description": description,
        "metadata": {"user_id": str(user_id), "item_type": item_type, "source": "tg"},
    }
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post("https://api.yookassa.ru/v3/payments", auth=auth, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
        with db() as conn:
            conn.execute("INSERT INTO payments (payment_id, user_id, item_type, amount, status, created_at) "
                         "VALUES (?, ?, ?, ?, 'pending', ?)",
                         (data["id"], user_id, item_type, amount, datetime.now().isoformat()))
        return data["confirmation"]["confirmation_url"]
    except Exception as exc:
        logger.error("ЮKassa create payment error: %s", exc)
        return ""


ITEM_DAYS = {"7d": 7, "30d": 30, "90d": 90}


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
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart, Command
from aiogram.types import (Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton, BotCommand,
                           InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile, BufferedInputFile,
                           ContentType, ReplyKeyboardRemove)

_router = Router()


def main_keyboard(user_id: int) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text="📄 Документ Word"), KeyboardButton(text="🔮 Гороскоп")],
        [KeyboardButton(text="🎭 Фишки и игры"), KeyboardButton(text="🎁 +3 дня бесплатно")],
        [KeyboardButton(text="⏳ Мой доступ"), KeyboardButton(text="💎 Тарифы и подписка")],
        [KeyboardButton(text="⭐ Отзывы")],
    ]
    if is_admin(user_id):
        rows.append([KeyboardButton(text="⚙️ Админ-панель")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=True)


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


# ============================== ПРИВЕТСТВИЕ ==============================
def build_start_message(user) -> str:
    cd = format_access_countdown(user["user_id"])
    total_users = count_total_users()
    admin_line = f"\n👥 Всего пользователей: **{total_users} чел.**\n" if is_admin(user["user_id"]) else ""
    trial_info = cd["text"] if cd["kind"] in ("trial", "plan") else "не ограничен/admin"
    return (
        "🤖 **NeuroBot AI** — твой умный ИИ-ассистент в Telegram!\n"
        "Отвечаю на любые вопросы 24/7 и делаю полезные файлы за секунды.\n\n"
        "● 📸 Пришли фото задачи, учебника или квитанции — решу и объясню\n"
        "● 📄 Напиши тему или надиктуй голосом — соберу готовый Word (.docx)\n"
        "● 📑 Кинь файл (.docx/.txt) или ссылку на статью — сделаю выжимку\n"
        "● 💬 Спроси любой вопрос по учёбе, работе или дому 24/7\n\n"
        f"⏳ Доступ: {access_text_for(user['user_id'])}\n"
        f"Тарифы: ⚡ 7 дней — {get_price_7d()} ₽ · 🔥 30 дней — {get_price_30d()} ₽ · "
        f"👑 90 дней — {get_price_90d()} ₽\n"
        f"🎁 7 дней бесплатно + 3 дня за каждого друга!\n{admin_line}"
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

    # Рефералка /start ref_<ID>
    args = (message.text or "").split()
    ref_id = None
    if len(args) > 1:
        m = re.search(r"ref[_-]?(\d+)", args[1])
        if m:
            ref_id = int(m.group(1))
    if ref_id and is_new and ref_id != user_id:
        if register_referral(user_id, ref_id):
            await message.answer("🎁 Твой подарок за переход по ссылке друга: **+3 дня к пробному периоду**!")

    await message.answer(build_start_message(user), reply_markup=main_keyboard(user_id), parse_mode="HTML")
    # «Вау-кнопки» при старте (inline) — сразу после приветствия.
    try:
        await message.answer("✨ **Быстрый старт:**", reply_markup=start_wow_keyboard())
    except Exception as exc:
        logger.debug("start wow buttons: %s", exc)
    _spawn(_send_welcome_video(message))

    # Выбор пола, если не выбран.
    if get_user_gender(user_id) == "" and not is_admin(user_id):
        await message.answer("Скажи, как к тебе обращаться, чтобы общение было естественным 😊",
                             reply_markup=gender_keyboard())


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
    await message.answer("✅ Отлично! Запомнил — буду общаться с учётом этого 😊", reply_markup=main_keyboard(uid))


# Главное меню: Документ Word
@_router.message(F.text == "📄 Документ Word")
async def word_button(message: Message):
    uid = message.from_user.id
    if not _is_allowed(message):
        return
    if not _check_access(message):
        return
    _set_ui_state(uid, {"wait": "doc_topic"})
    await message.answer("📄 **Документ Word**\nОпиши, какой документ нужен: реферат, договор, заявление, "
                         "резюме, план или любой другой. Я соберу готовый .docx файл.", parse_mode="HTML")


# Рефералка
@_router.message(F.text == "🎁 +3 дня бесплатно")
async def refer_button(message: Message):
    uid = message.from_user.id
    bot_me = await message.bot.me()
    username = bot_me.username or ""
    await message.answer(get_refer_text(uid, username), parse_mode="HTML")


# Мой доступ
@_router.message(F.text == "⏳ Мой доступ")
async def my_access(message: Message):
    uid = message.from_user.id
    text = f"👤 **Ваш профиль в {BOT_NAME}**\n" + access_text_for(uid) + \
           f"\n\nИспользовано сегодня: легко увидеть в чате."
    await message.answer(text, parse_mode="HTML", reply_markup=main_keyboard(uid))


# Тарифы
@_router.message(F.text == "💎 Тарифы и подписка")
async def tariffs_button(message: Message):
    uid = message.from_user.id
    user = get_user_by_id(uid) or {}
    await message.answer(get_tariffs_text(user), reply_markup=tariffs_inline(), parse_mode="HTML")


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
    await message.answer("Меню:", reply_markup=main_keyboard(message.from_user.id))


def _check_access(message: Message) -> bool:
    # Проверка: активен триал/подписка/админ.
    uid = message.from_user.id
    if is_admin(uid):
        return True
    cd = format_access_countdown(uid)
    if cd.get("active"):
        return True
    user = get_user_by_id(uid) or {}
    # Новым с активным триалом разрешаем.
    if user.get("plan") == "trial" and user.get("trial_until"):
        return True
    return True  # на время триала всё открыто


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
    user = get_or_create_user(uid, username, first_name)

    # Первое сообщение без /start: регистрируем и сразу показываем нижнее меню.
    if user.get("_is_new_user", False):
        try:
            await message.answer(build_start_message(user), reply_markup=main_keyboard(uid), parse_mode="HTML")
            await message.answer("✨ **Быстрый старт:**", reply_markup=start_wow_keyboard())
        except Exception:
            pass
        if get_user_gender(uid) == "" and not is_admin(uid):
            await message.answer("Скажи, как к тебе обращаться 😊", reply_markup=gender_keyboard())
        return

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
        await message.answer("✅ Спасибо! Ваш отзыв опубликован" + bonus_txt, reply_markup=main_keyboard(uid))
        return

    # Говорящий видеокружок (ввод фразы).
    if wait == "game_video_text":
        _set_ui_state(uid, None)
        await message.answer("🎬 Собираю смешной ИИ-ролик... (3 сцены, может занять ~30 сек)")
        async with keep_typing(message.bot, message.chat.id, action="upload_video"):
            path = await generate_funny_ai_video(text, get_user_gender(uid))
        if path:
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="📤 Отправить другу", callback_data="share")]
            ])
            await message.answer_video(FSInputFile(path),
                                       caption=f"🎬 ИИ-ролик по запросу: {text[:80]}",
                                       reply_markup=kb)
            _spawn(_del_file_after(path))
        else:
            await message.answer("⚠️ Не удалось создать ИИ-ролик. Попробуй с другой темой.")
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
        await message.answer(apply_promocode(uid, text), reply_markup=main_keyboard(uid))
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
        await message.answer("Меню:", reply_markup=main_keyboard(uid))
        return

    # Ссылка → выжимка.
    url = _looks_like_url(text)
    rest = text.replace(url, "").strip() if url else text
    if url and (not rest or len(rest.split()) <= 3):
        await message.answer("🔗 Открываю ссылку и делаю выжимку...")
        async with keep_typing(message.bot, message.chat.id):
            summary = await summarize_url(url)
        await _send_with_word_answer(message, "🔗 **Выжимка по ссылке:**\n" + summary)
        return

# Голос → слово (документ).
    if low and voice_needs_document(text):
        await message.answer("📄 Собираю Word-документ...")
        async with keep_typing(message.bot, message.chat.id, action="upload_document"):
            doc_bytes = await make_document_for_user(uid, text)
        if doc_bytes:
            await message.answer_document(BufferedInputFile(doc_bytes, filename="document.docx"),
                                          caption="📄 Документ готов!")
        else:
            await message.answer("⚠️ Не удалось собрать документ.")
        return

    # Сделать ИИ-ролик прямо в чате: «сделай ролик/видео/сгенерируй видео/сними ролик».
    video_topic = _detect_video_req(text)
    if video_topic is not None:
        await _run_video_for_topic(message, uid, video_topic)
        return

    # Рисование картинок прямо в чате: «нарисуй...» и т.п.
    draw_prompt = _detect_draw(text)
    if draw_prompt:
        await message.answer("🎨 Рисую, пару секунд...")
        async with keep_typing(message.bot, message.chat.id, action="upload_photo"):
            img = await _gigachat_draw(draw_prompt) or await _pollinations_draw(draw_prompt)
        if img:
            import io as _io
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="📤 Поделиться с другом", callback_data="share")]
            ])
            await message.answer_photo(BufferedInputFile(img, filename="art.jpg"),
                                       caption="🎨 Готово!", reply_markup=kb)
        else:
            await message.answer("⚠️ Не удалось нарисовать. Попробуй описать проще.")
        return

    # Обычный ИИ-чат (с индикатором «печатает...» и кнопками 🔊/📄).
    async with keep_typing(message.bot, message.chat.id):
        reply = await ask_gigachat(uid, text)
    await _send_with_word_answer(message, reply)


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
@_router.callback_query(F.data.startswith("buy:"))
async def cb_buy(callback: CallbackQuery):
    item = callback.data.split(":")[1]
    if item not in ITEM_DAYS:
        await callback.answer("Неизвестный тариф", show_alert=True)
        return
    uid = callback.from_user.id
    days = ITEM_DAYS[item]
    amount = {"7d": get_price_7d(), "30d": get_price_30d(), "90d": get_price_90d()}[item]
    label = {"7d": "⚡ Мини (7 дней)", "30d": "🔥 Оптимальный (30 дней)", "90d": "👑 Максимум (90 дней)"}[item]
    url = await create_yookassa_payment(uid, item, amount, f"{BOT_NAME}: {label}")
    if not url:
        await callback.answer("⚠️ Оплата временно недоступна. Настройте ЮKassa.", show_alert=True)
        return
    await callback.message.answer(
        f"💳 Оплата тарифа **{label}** — {amount} ₽.\n"
        f"После оплаты подписка активируется автоматически.\n\n"
        f"[Перейти к оплате]({url})")
    await callback.answer()


@_router.message(F.text)
async def on_payment_success_hint(message: Message):
    # Заглушка для текста (на случай POST-запросов - не обрабатываем)
    pass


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
async def background_watcher():
    while True:
        try:
            now = datetime.now(MIASS_TZ)
            with db() as conn:
                users = [dict(r) for r in conn.execute(
                    "SELECT * FROM users WHERE is_banned=0").fetchall()]
            for u in users:
                uid = u["user_id"]
                if is_admin(uid):
                    continue
                try:
                    target_id = uid
                    if u.get("plan") in ("premium", "basic", "express") and u.get("plan_until"):
                        end = datetime.fromisoformat(u["plan_until"]).astimezone(MIASS_TZ)
                        if end <= now and not u.get("trial_expired_notified"):
                            with db() as conn2:
                                conn2.execute("UPDATE users SET plan='free', trial_expired_notified=1 "
                                              "WHERE user_id=?", (uid,))
                            try:
                                await bot.send_message(target_id, "⏳ **Ваш доступ закончился** — подписка завершилась. "
                                                     "Продлите на витрине тарифов.")
                            except Exception:
                                pass
                        elif ((end - now) <= timedelta(hours=24)) and not u.get("trial_warned_24h"):
                            with db() as conn2:
                                conn2.execute("UPDATE users SET trial_warned_24h=1 WHERE user_id=?", (uid,))
                            try:
                                await bot.send_message(target_id, f"⏰ До окончания доступа осталось **менее 24 часов**.\n"
                                                     f"Действует до {end.strftime('%d.%m.%Y %H:%M')} (UTC+5).")
                            except Exception:
                                pass
                    elif u.get("plan") == "trial" and u.get("trial_until"):
                        end = datetime.fromisoformat(u["trial_until"]).astimezone(MIASS_TZ)
                        if end <= now and not u.get("trial_expired_notified"):
                            with db() as conn2:
                                conn2.execute("UPDATE users SET plan='free', trial_expired_notified=1 "
                                              "WHERE user_id=? AND plan='trial'", (uid,))
                            try:
                                await bot.send_message(target_id, "⏳ **Пробный период закончился**. "
                                                     "Выберите тариф на витрине, чтобы продолжить.")
                            except Exception:
                                pass
                        elif ((end - now) <= timedelta(hours=24)) and not u.get("trial_warned_24h"):
                            with db() as conn2:
                                conn2.execute("UPDATE users SET trial_warned_24h=1 WHERE user_id=?", (uid,))
                            try:
                                await bot.send_message(target_id, "⏰ Пробный период закончится менее чем через 24 часа.\n"
                                                     f"Он действует до {end.strftime('%d.%m.%Y %H:%M')} (UTC+5).")
                            except Exception:
                                pass
                except Exception as exc:
                    logger.debug("watcher user %s: %s", uid, exc)
        except Exception as exc:
            logger.error("watcher: %s", exc)
        await asyncio.sleep(300)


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


# ============================== ЮKASSA WEBHOOK (aiohttp) ==============================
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
            if item_type in ITEM_DAYS:
                grant_subscription(user_id, ITEM_DAYS[item_type])
            with db() as conn:
                conn.execute("UPDATE payments SET status='succeeded' WHERE payment_id=?",
                             (obj.get("id"),))
            u = get_user_by_id(user_id)
            if u:
                _spawn(notify_admin_purchase(u))
                try:
                    await bot.send_message(user_id, "🎉 **Оплата прошла успешно!** Подписка активирована.",
                                           reply_markup=main_keyboard(user_id))
                except Exception:
                    pass
        return __import__("aiohttp.web", fromlist=["web"]).Response(text="OK")
    except Exception as exc:
        logger.error("ЮKassa webhook: %s", exc)
        return __import__("aiohttp.web", fromlist=["web"]).Response(text="error", status=500)


async def _start_yookassa_server():
    """Запускает aiohttp-сервер ЮKassa прямо в текущем event loop.

    Используем AppRunner + TCPSite (без web.run_app / без установки обработчиков
    сигналов), чтобы не падать с 'set_wakeup_fd only works in main thread' —
    сервер живёт в фоновой асинхронной задаче, а не в отдельном потоке.
    """
    try:
        from aiohttp import web
        app = web.Application()
        app.router.add_post("/yookassa/tg", _yookassa_webhook)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", int(os.getenv("TG_WEBHOOK_PORT", "8081")))
        await site.start()
        logger.info("ЮKassa-сервер запущен (aiohttp) на порту %s",
                    os.getenv("TG_WEBHOOK_PORT", "8081"))
        # Держим задачу живой, пока работает основной цикл.
        while True:
            await asyncio.sleep(3600)
    except asyncio.CancelledError:
        logger.info("ЮKassa-сервер остановлен")
    except Exception as exc:
        logger.error("Не удалось запустить ЮKassa-сервер: %s", exc)



# ============================== НОВЫЕ ВАУ-ФУНКЦИИ ==============================
# --- Рисование картинок (GigaChat Kandinsky + fallback Pollinations) ---
_DRAW_TRIGGERS = ("нарисуй", "сделай картинку", "сгенерируй картинку", "создай арт",
                  "нарисуй аватарку", "сделай обои", "нарисуй картинку", "создай картинку")


def _detect_draw(text: str) -> str:
    low = (text or "").strip().lower()
    for t in _DRAW_TRIGGERS:
        if low.startswith(t):
            rest = text.strip()[len(t):].strip(" .:,;")
            return rest or text
    return ""


_VIDEO_TRIGGERS = ("сделай ролик", "сделай видео", "сгенерируй видео", "сними ролик",
                   "создай ролик", "создай видео")


def _detect_video_req(text: str):
    """Возвращает тему ИИ-ролика если текст начинается с триггера, иначе None."""
    low = (text or "").strip().lower()
    for t in _VIDEO_TRIGGERS:
        if low.startswith(t):
            rest = text.strip()[len(t):].strip(" .:,;")
            return rest or "интересная смешная история"
    return None


async def _run_video_for_topic(message: Message, uid: int, topic: str) -> None:
    """Запускает генерацию ИИ-ролика по теме и отправляет результат."""
    try:
        await message.answer(f"🎬 Собираю смешной ИИ-ролик: «{topic[:80]}»... (~30 сек)")
        async with keep_typing(message.bot, message.chat.id, action="upload_video"):
            path = await generate_funny_ai_video(topic, get_user_gender(uid))
        if path:
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="📤 Отправить другу", callback_data="share")]
            ])
            await message.answer_video(FSInputFile(path),
                                       caption=f"🎬 ИИ-ролик по запросу: {topic[:80]}",
                                       reply_markup=kb)
            _spawn(_del_file_after(path))
        else:
            await message.answer("⚠️ Не удалось создать ИИ-ролик. Попробуй с другой темой.")
    except Exception as exc:
        logger.exception("ИИ-ролик (чат): ошибка")
        await message.answer("⚠️ Не удалось создать ИИ-ролик. Попробуй позже.")


async def _gigachat_draw(prompt: str) -> bytes | None:
    """Генерирует картинку через GigaChat (Kandinsky), возвращает байты или None."""
    try:
        msgs = [{"role": "user", "content": "Нарисуй: " + prompt}]
        payload = {"model": "GigaChat-Max", "messages": msgs, "function_call": "auto"}
        token = await get_gigachat_token()
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   "Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(verify=SSL_CONTEXT, timeout=60.0) as client:
            resp = await client.post(f"{GIGACHAT_API_BASE}/chat/completions", headers=headers, json=payload)
            if resp.status_code != 200:
                return None
            content = resp.json()["choices"][0]["message"]["content"] or ""
        m = re.search(r'<img[^>]+src="([^"]+)"', content)
        if not m:
            return None
        file_id = m.group(1)
        async with httpx.AsyncClient(verify=SSL_CONTEXT, timeout=60.0) as client:
            r2 = await client.get(f"{GIGACHAT_API_BASE}/files/{file_id}/content",
                                  headers={"Authorization": f"Bearer {token}"})
            if r2.status_code == 200 and r2.content:
                return r2.content
    except Exception as exc:
        logger.warning("GigaChat draw error: %s", exc)
    return None


async def _pollinations_draw(prompt: str) -> bytes | None:
    """Резерв: Pollinations (промпт переводим на английский простым словарём)."""
    try:
        import urllib.parse
        en = _guess_en_prompt(prompt)
        url = f"https://image.pollinations.ai/prompt/{urllib.parse.quote(en)}?nologo=true&safe=true&width=832&height=832"
        async with httpx.AsyncClient(timeout=45.0, verify=SSL_CONTEXT, follow_redirects=True) as client:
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


# --- Говорящий ИИ-видеокружочек (send_video_note) ---
async def _synthesize_speech_mp3(text: str, gender: str = "") -> str:
    """Генерирует русский .mp3 (путь к временному файлу) без блокируемого edge_tts.

    Порядок движков:
      1. SaluteSpeech (Сбер) — официальный синтез с токеном из GIGACHAT_CREDENTIALS.
      2. gTTS (lang='ru') — мгновенная безотказная генерация, работает с серверов
         Амстердама без блокировок.
      3. edge_tts — только третьим резервом.
    Возвращает путь к .mp3 или ''.
    """
    import tempfile
    text = (text or "").strip()
    if not text:
        return ""
    audio_bytes = await _speech_bytes(text)
    if not audio_bytes:
        return ""
    path = tempfile.NamedTemporaryFile(suffix=".mp3", delete=False).name
    path = path.replace("\\", "/")
    try:
        with open(path, "wb") as f:
            f.write(audio_bytes)
        return path if os.path.getsize(path) > 500 else ""
    except Exception as exc:
        logger.warning("запись mp3 не удалась: %s", exc)
        return ""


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


async def generate_ai_video_note(text: str, gender: str = "") -> str:
    """Озвучивает текст edge_tts + Pillow рендер 384x384 -> MP4 H.264 с аудио.

    Возвращает путь к .mp4 (квадратный, видеокружочек) или "".
    Работает и в Docker (python:3.11-slim): ffmpeg берём из imageio_ffmpeg,
    шрифт с кириллицей ищем безопасно, рендер/сборка в фоновом потоке.
    """
    import tempfile
    try:
        from PIL import Image, ImageDraw, ImageFont
        # Синтез речи: SaluteSpeech → gTTS → edge_tts (gTTS надёжен из Амстердама).
        audio_path = await _synthesize_speech_mp3(text, gender)
        if not audio_path:
            audio_path = await _synthesize_speech_mp3(text, "female" if gender != "female" else "male")
        if not audio_path:
            raise RuntimeError("не удалось синтезировать речь (SaluteSpeech/gTTS/edge_tts)")

        # Безопасный шрифт с кириллицей (в Linux отсутствуют arial.ttf).
        f_logo = _load_safe_font(26)
        f_text = _load_safe_font(22)

        SZ = 384
        img = Image.new("RGB", (SZ, SZ), (14, 10, 40))
        draw = ImageDraw.Draw(img)
        # Неоновое ИИ-кольцо
        for r in (360, 344, 328, 312):
            draw.ellipse([SZ//2-r//2, SZ//2-r//2, SZ//2+r//2, SZ//2+r//2],
                         outline=(0, 191, 255) if r % 2 == 0 else (255, 0, 191), width=3)
        # Логотип
        tw = draw.textlength("NeuroBot AI", font=f_logo)
        draw.text((SZ//2 - tw//2, 30), "NeuroBot AI", font=f_logo, fill=(0, 255, 255))
        # Текст по центру с переносом
        words = (text or "").split()
        lines, cur = [], ""
        for w in words:
            t = (cur + " " + w).strip()
            if draw.textlength(t, font=f_text) <= SZ - 60:
                cur = t
            else:
                if cur: lines.append(cur)
                cur = w
        if cur: lines.append(cur)
        y = SZ // 2 - (len(lines) * 30) // 2
        for ln in lines[:6]:
            draw.text((SZ//2 - draw.textlength(ln, font=f_text)//2, y), ln[:35],
                      font=f_text, fill=(255, 255, 255))
            y += 30
        frame_path = tempfile.NamedTemporaryFile(suffix=".png", delete=False).name.replace("\\", "/")
        img.save(frame_path)

        video_path = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False).name.replace("\\", "/")
        await _ffmpeg_video(frame_path, audio_path, video_path)
        for p in (frame_path, audio_path):
            try: os.remove(p)
            except OSError: pass
        if os.path.getsize(video_path) > 1000:
            return video_path
        raise RuntimeError("результат ffmpeg пуст")
    except Exception as exc:
        logger.exception("generate_ai_video_note error")
        # Краткая техническая причина владельцу (без ловли повторных ошибок).
        _spawn(_send_admin(f"⚠️ Ошибка видеокружочка: {type(exc).__name__}: {exc}"))
        return ""


# ============================== ИИ-РОЛИК (720x1280, 3 сцены) ==============================
async def _generate_video_script(topic: str) -> list:
    """Сценарий из 3 смешных сцен через GigaChat (JSON). Возвращает список dict'ов."""
    MAX_TOPIC = 200
    prompt = (
        f"Придумай смешной, динамичный сценарий для короткого ИИ-ролика на тему: «{topic[:MAX_TOPIC]}». "
        "Верни СТРОГО JSON-массив из 3 объектов без пояснений и без markdown:\n"
        '[{"narration": "короткая смешная фраза 1-2 предложения на русском", '
        '"image_prompt_en": "vibrant cinematic funny illustration prompt in English"}]'
    )
    try:
        out = await gigachat_chat([
            {"role": "system", "content": "Ты — сценарист смешных вертикальных ИИ-роликов и промпт-инженер."},
            {"role": "user", "content": prompt}], timeout=40.0)
    except Exception as exc:
        logger.warning("сценарий не получен: %s", exc)
        out = ""
    scenes = _parse_scenes(out, topic)
    return scenes


def _parse_scenes(raw: str, topic: str) -> list:
    """Парсит JSON сценарий; при неудаче — безопасный fallback на 1 простую сцену."""
    import json as _json
    fallback = [{
        "narration": f"Вот история про «{topic[:60]}»! Смотри, как это смешно.",
        "image_prompt_en": f"vibrant funny cartoon scene about {topic[:40]}, cinematic, highly detailed",
    }]
    if not raw:
        return fallback
    text = raw.strip()
    # Обрезаем возможные markdown-обёртки ```json ... ```
    m = re.search(r"\[.*\]", text, re.S)
    if m:
        text = m.group(0)
    try:
        data = _json.loads(text)
        scenes = []
        for it in data[:3]:
            if isinstance(it, dict):
                nar = str(it.get("narration") or "").strip()
                img = str(it.get("image_prompt_en") or "").strip()
                if nar and img:
                    scenes.append({"narration": nar, "image_prompt_en": img})
        if scenes:
            return scenes[:3]
    except Exception as exc:
        logger.warning("JSON сценария не распарсился: %s", exc)
    # Если получили 1 сцену — дополняем ещё двумя похожими.
    if len(fallback) < 3:
        base = fallback[0]
        for i in range(1, 3):
            fallback.append({
                "narration": f"А дальше — ещё смешнее! {base['narration'][:40]}",
                "image_prompt_en": base["image_prompt_en"] + f", scene {i+1}, different angle",
            })
    return fallback[:3]


def _draw_frame(img_bytes: bytes, caption: str, out_path: str, font_path: str) -> str:
    """Накладывает субтитры (плашка + текст) на кадр 720x1280 и сохраняет PNG."""
    from PIL import Image, ImageDraw
    img = Image.open(__import__("io").BytesIO(img_bytes)).convert("RGB")
    # Приводим к вертикали 720x1280 (обрезка по центру).
    target_w, target_h = 720, 1280
    img.thumbnail((target_w, target_h), Image.LANCZOS)
    if img.width < target_w or img.height < target_h:
        # Дополняем до нужного размера.
        canvas = Image.new("RGB", (target_w, target_h), (0, 0, 0))
        canvas.paste(img, ((target_w - img.width) // 2, (target_h - img.height) // 2))
        img = canvas
    else:
        left = (img.width - target_w) // 2
        top = (img.height - target_h) // 2
        img = img.crop((left, top, left + target_w, top + target_h))
    draw = ImageDraw.Draw(img, "RGBA")
    # Чёрная полупрозрачная плашка внизу.
    bar_h = 170
    overlay = Image.new("RGBA", (target_w, bar_h), (0, 0, 0, 150))
    img.paste(overlay, (0, target_h - bar_h), overlay)
    draw = ImageDraw.Draw(img)
    # Текст реплики.
    from PIL import ImageFont as _IF
    try:
        font = _IF.truetype(font_path, 40) if font_path else _IF.load_default()
    except Exception:
        font = _IF.load_default()
    import textwrap
    lines = textwrap.wrap(caption, width=34)
    y = target_h - bar_h + 18
    for ln in lines[:3]:
        w = draw.textlength(ln, font=font)
        draw.text(((target_w - w) // 2, y), ln, font=font, fill=(255, 255, 255))
        y += 52
    img.save(out_path, "PNG")
    return out_path


async def _combine_scene_video(image_png: str, audio_path: str, out_mp4: str) -> bool:
    """Один кадр + аудио -> короткий MP4 720x1280 с лёгким наездом камеры (zoompan/scale+crop)."""
    import subprocess
    ffmpeg_bin = _find_ffmpeg()

    def _run():
        cmd = [ffmpeg_bin, "-y", "-loop", "1", "-i", image_png, "-i", audio_path,
               "-vf", "scale=1440:2560,zoompan=z='min(zoom+0.0015,1.08)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=25*1:s=720x1280,format=yuv420p,fps=25",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
               "-c:a", "aac", "-shortest", "-pix_fmt", "yuv420p",
               "-movflags", "+faststart", "-t", str(max(5, _mp3_duration(audio_path))), out_mp4]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            raise RuntimeError(f"scene ffmpeg: {r.stderr[-400:]}")

    await asyncio.to_thread(_run)
    return bool(os.path.exists(out_mp4) and os.path.getsize(out_mp4) > 4000)


def _mp3_duration(path: str) -> float:
    """Приблизительная длительность mp3 (битрейт 64k, ~0.4 сек на КБ)."""
    try:
        size = os.path.getsize(path)
        return max(2.0, round(size / 8000, 1))  # ~ по 64kbps
    except Exception:
        return 4.0


async def generate_funny_ai_video(topic: str, gender: str = "") -> str:
    """Полный ИИ-ролик 720x1280: сценарий → 3 картинки → озвучка+субтитры → единый MP4."""
    import tempfile
    tmpdir = tempfile.mkdtemp(prefix="rg_")
    try:
        scenes = await _generate_video_script(topic)
        font_path = _find_font_path()
        scene_videos = []
        for i, scene in enumerate(scenes[:3]):
            nar = scene.get("narration", "")
            img_prompt = scene.get("image_prompt_en", "")
            # 1) ИИ-картинка 720x1280 (генератор вертикального размера).
            img_bytes = await _gigachat_draw(img_prompt or topic) or await _pollinations_draw(img_prompt or topic)
            if not img_bytes:
                continue
            img_png = os.path.join(tmpdir, f"scene_{i}.png").replace("\\", "/")
            _draw_frame(img_bytes, nar, img_png, font_path)
            # 2) Озвучка реплики.
            audio_path = await _synthesize_speech_mp3(nar, gender)
            if not audio_path:
                audio_path = _silence_mp3(os.path.join(tmpdir, f"scene_{i}.mp3"))
            # 3) Короткий трейлер-клип с наездом камеры.
            clip = os.path.join(tmpdir, f"scene_{i}.mp4").replace("\\", "/")
            if await _combine_scene_video(img_png, audio_path, clip):
                scene_videos.append(clip)
            for p in (audio_path, img_png):
                try:
                    if p and os.path.exists(p): os.remove(p)
                except OSError: pass
        if not scene_videos:
            return ""
        # 4) Склеиваем сцены в единый ролик.
        final = os.path.join(tmpdir, "final.mp4").replace("\\", "/")
        if not await _concat_videos(scene_videos, final):
            return ""
        return final
    except Exception:
        logger.exception("generate_funny_ai_video error")
        return ""


def _silence_mp3(path: str) -> str:
    """Запасной аудиофайл (тишина ~3 сек), если синтез речи не удался."""
    try:
        import wave, struct
        import subprocess
        wav = path.replace(".mp3", ".wav")
        rate = 44100
        seconds = 3
        n = rate * seconds
        with wave.open(wav, "wb") as w:
            w.setparams((1, 2, rate, n, "NONE", "not compressed"))
            for _ in range(0, n, 8000):
                w.writeframes(b"\x00\x00" * 8000)
        out = path.replace("\\", "/")
        ff = _find_ffmpeg()
        subprocess.run([ff, "-y", "-i", wav, "-ar", "44100", "-ac", "1",
                        "-c:a", "libmp3lame", "-q:a", "7", out],
                       capture_output=True, text=True, timeout=30)
        try: os.remove(wav)
        except OSError: pass
        return out if os.path.exists(out) else ""
    except Exception:
        return ""


async def _concat_videos(clips: list, out: str) -> bool:
    """Склеивает список MP4 через concat demuxer (ffmpeg)."""
    import subprocess, tempfile
    if len(clips) == 1:
        ff = _find_ffmpeg()
        subprocess.run([ff, "-y", "-i", clips[0], "-c", "copy",
                        "-movflags", "+faststart", out], capture_output=True, timeout=60)
        return bool(os.path.exists(out) and os.path.getsize(out) > 4000)
    listfile = tempfile.NamedTemporaryFile(suffix=".txt", delete=False, mode="w", encoding="utf-8").name
    with open(listfile, "w", encoding="utf-8") as f:
        for c in clips:
            f.write(f"file '{c.replace(chr(92), '/')}'\n")
    ff = _find_ffmpeg()

    def _run():
        cmd = [ff, "-y", "-f", "concat", "-safe", "0", "-i", listfile,
               "-c", "copy", "-movflags", "+faststart", out]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        if r.returncode != 0:
            raise RuntimeError(f"concat: {r.stderr[-400:]}")

    try:
        await asyncio.to_thread(_run)
        ok = bool(os.path.exists(out) and os.path.getsize(out) > 4000)
    except Exception:
        ok = False
    try:
        os.remove(listfile)
    except OSError:
        pass
    return ok


def _find_font_path() -> str:
    """Возвращает путь к шрифту с кириллицей или ''."""
    for c in [
        "bot_font.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
    ]:
        p = c if os.path.isabs(c) else os.path.join(os.path.dirname(os.path.abspath(__file__)), c)
        if os.path.exists(p):
            return p
    return ""


def _find_ffmpeg() -> str:
    """Возвращает путь к ffmpeg: через imageio_ffmpeg (обычно в Docker его нет) или shutil.which."""
    import shutil
    try:
        import imageio_ffmpeg
        p = imageio_ffmpeg.get_ffmpeg_exe()
        if p and os.path.exists(p):
            return p
    except Exception as exc:
        logger.debug("imageio_ffmpeg недоступен: %s", exc)
    p = shutil.which("ffmpeg")
    if p:
        return p
    return "ffmpeg"


def _load_safe_font(size: int):
    """Возвращает безопасный шрифт Pillow с кириллицей.

    Перебирает известные пути в try/except; если ни один не открылся —
    гарантированно возвращает встроенный шрифт Pillow (load_default), который
    никогда не падает с 'cannot open resource'.
    """
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "arial.ttf",
    ]
    from PIL import ImageFont
    for c in candidates:
        try:
            return ImageFont.truetype(c, size)
        except Exception:
            continue
    # Встроенный шрифт Pillow — никогда не падает.
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


async def _ffmpeg_video(frame_path: str, audio_path: str, out: str) -> None:
    """Собирает MP4 из PNG+MP3 через ffmpeg (путь из imageio_ffmpeg) в отдельном потоке."""
    import subprocess
    ffmpeg_bin = _find_ffmpeg()
    cmd = [ffmpeg_bin, "-y", "-loop", "1", "-i", frame_path, "-i", audio_path,
           "-vf", "scale=384:384,format=yuv420p",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
           "-c:a", "aac", "-shortest", "-pix_fmt", "yuv420p",
           "-movflags", "+faststart", out]

    def _run():
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                raise RuntimeError(f"ffmpeg rc={r.returncode}: {r.stderr[-700:]}")
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"ffmpeg timeout: {exc}")

    await asyncio.to_thread(_run)


async def _send_with_word_answer(message: Message, text: str):
    """Прикрепляет к ответу 2 inline-кнопки: 🔊 Озвучить + 📄 В Word."""
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔊 Озвучить голосом", callback_data="tts:" + str(hash(text) % 10**9)),
         InlineKeyboardButton(text="📄 В файл Word (.docx)", callback_data="word:" + str(hash(text) % 10**9))],
    ])
    # Сохраняем текст ответа во временном хранилище по ключу.
    _TEXT_CACHE[str(hash(text) % 10**9)] = text
    try:
        await message.answer(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await message.answer(text, reply_markup=kb)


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


# ============================== ФИШКИ И ИГРЫ ==============================
def games_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎬 Сделать ИИ-ролик", callback_data="game:video")],
        [InlineKeyboardButton(text="🔥 Дружеская прожарка", callback_data="game:roast")],
        [InlineKeyboardButton(text="💞 Совместимость имён", callback_data="game:compat")],
        [InlineKeyboardButton(text="🧠 Объясни на пальцах и играх", callback_data="game:explain")],
        [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="main_menu")],
    ])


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
                         reply_markup=main_keyboard(uid), parse_mode="HTML")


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
                         reply_markup=main_keyboard(uid))


@_router.callback_query(F.data == "main_menu")
async def cb_main_menu(call: CallbackQuery):
    await call.message.answer("Главное меню:", reply_markup=main_keyboard(call.from_user.id))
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
@_router.callback_query(F.data == "game:video")
async def cb_game_video(call: CallbackQuery):
    uid = call.from_user.id
    _set_ui_state(uid, {"wait": "game_video_text"})
    await call.message.answer("🎬 Напиши тему — я сниму смешной ИИ-ролик на ~30 сек из 3 сцен (например: «Дед Мороз орёт на весь дом»):")
    await call.answer()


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
            BotCommand(command="games", description="🎭 Фишки и видеокружочки"),
            BotCommand(command="access", description="⏳ Мой доступ и тарифы"),
        ])
    except Exception as exc:
        logger.warning("Не удалось установить команды бота: %s", exc)

    # Запускаем ЮKassa-сервер, watcher доступа и цикл гороскопов в фоне.
    _spawn(_start_yookassa_server())
    _spawn(background_watcher())
    _spawn(horoscope_cycle())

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
