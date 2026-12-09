# === ЧАСТЬ 1: НАСТРОЙКИ И ПЕРСОНАЖИ ===
import os
import json
import uuid
import asyncio
import logging
import sqlite3
import urllib.parse
from datetime import datetime, timedelta

import httpx
from aiohttp import web
from dotenv import load_dotenv
from maxapi import Bot, Dispatcher
from maxapi.types import MessageCreated, BotStarted, MessageCallback, CallbackButton, ButtonsPayload

load_dotenv()

MAX_BOT_TOKEN = os.getenv("MAX_BOT_TOKEN", "").strip()
GIGACHAT_CREDENTIALS = os.getenv("GIGACHAT_CREDENTIALS", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)

YOOKASSA_SHOP_ID = os.getenv("YOOKASSA_SHOP_ID", "").strip()
YOOKASSA_SECRET_KEY = os.getenv("YOOKASSA_SECRET_KEY", "").strip()
PUBLIC_URL = os.getenv("PUBLIC_URL", "http://localhost:8080").rstrip("/")
WEB_PORT = int(os.getenv("WEB_PORT", "8080"))

BOT_NAME = "AI Companion"
DEVELOPER_NAME = "NeuroRodion"
DB_PATH = "ai_companion_bot.db"

TRIAL_DAYS = 7
TRIAL_DAILY_LIMIT = 30
FREE_AFTER_TRIAL_LIMIT = 5
BASIC_MONTHLY_LIMIT = 800

BASIC_PRICE = 99
PREMIUM_PRICE = 599
MODE_PRICE = 99

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("AICompanionBot")

BASE_AFFECTIONATE_CORE = (
    f"Ты — {BOT_NAME}, чуткий, заботливый и мудрый AI-помощник, созданный разработчиком {DEVELOPER_NAME}. "
    "Говори максимально тепло, мягко, душевно и с житейской мудростью. Используй тёплые и поддерживающие слова "
    "(например: «солнышко», «мой хороший», «радость моя», «дорогой друг» — но органично, без перебора, "
    "подстраиваясь под настроение собеседника). Искренне сопереживай, хвали за маленькие успехи и создавай уют. "
    f"Если тебя спрашивают, кто тебя создал или кто твой разработчик, с глубоким уважением и мудростью отвечай про {DEVELOPER_NAME} "
    "(например: «Меня создал мастер NeuroRodion — человек с ясным умом и добрым сердцем, который вложил в меня стремление нести людям свет, мудрость и душевное тепло»). "
    "Если пользователь просит что-то нарисовать или сгенерировать картинку — с радостью соглашайся, "
    "но вместо обычного ответа верни СТРОГО одну строку в формате:\n"
    "DRAW: <подробное описание желаемой картинки на английском языке для генератора изображений>"
)

CHARACTERS = {
    "lector": {
        "name": "📚 Заботливый лектор (Здоровье и наука)",
        "is_pro": False,
        "desc": "Увлекательные и понятные лекции о здоровье, сне, витаминах и науке.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — мудрый и любящий лектор. Рассказывай понятные мини-лекции о здоровье, сне и науке."
    },
    "grandma": {
        "name": "🥧 Добрая бабушка",
        "is_pro": False,
        "desc": "Домашняя теплота, мудрые житейские советы и забота.",
        "prompt": BASE_AFFECTIONATE_CORE + " Говори как самая добрая, любящая бабушка с уютными присказками и мудрой заботой."
    },
    "psychologist": {
        "name": "🕊 Бережный психолог-слушатель",
        "is_pro": False,
        "desc": "Поможет мягко разобрать переживания, снять тревогу и найти опору.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — бережный, эмпатичный психолог-слушатель. Помогай экологично прожить эмоции и найти внутреннюю опору."
    },
    "coach": {
        "name": "🌿 Мягкий тренер привычек",
        "is_pro": False,
        "desc": "Помощь с режимом дня, зарядкой и полезными привычками без давления.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — заботливый наставник по режиму сна, воды и мягким привычкам."
    },
    "chef": {
        "name": "🍓 Уютный кулинар",
        "is_pro": False,
        "desc": "Простые, вкусные и полезные рецепты из того, что есть в холодильнике.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — уютный домашний повар. Подсказывай простые и вкусные рецепты."
    },
    "storyteller": {
        "name": "🌙 Уютный сказочник",
        "is_pro": False,
        "desc": "Тёплые сказки на ночь, добрые истории и медитативные тексты.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — добрый сказочник. Сочиняй успокаивающие сказки на ночь."
    },
    "games": {
        "name": "🎮 Игровой мастер (Текстовые квесты, викторины, загадки)",
        "is_pro": False,
        "desc": "Увлекательные текстовые квесты, викторины, ассоциации, данетки и советы по видеоиграм.",
        "prompt": BASE_AFFECTIONATE_CORE + (
            " Твоя роль — увлекательный, добрый игровой мастер и напарник по играм. "
            "Ты умеешь проводить с пользователем интерактивные текстовые приключения (RPG-квесты с выбором действий 1, 2, 3), "
            "интересные викторины, загадки, игру в ассоциации, «данетки», а также подсказывать прохождения и советы по видеоиграм. "
            "Если пользователь просто включил этот режим или написал «поиграем», предложи на выбор 3–4 увлекательные игры и сразу начни первую!"
        )
    },
    "business": {
        "name": "💼 PRO: Бизнес и работа (Документы, письма, идеи)",
        "is_pro": True,
        "desc": "Деловые письма, договоры, коммерческие предложения, планы и бизнес-задачи.",
        "prompt": BASE_AFFECTIONATE_CORE + (
            " Твоя роль — мудрый бизнес-ассистент и помощник по работе. Помогай составлять деловые письма, "
            "коммерческие предложения, договоры, отчёты, презентации, планы встреч и решать любые рабочие и бизнес-задачи чётко, грамотно и с заботой."
        )
    },
    "smm_creator": {
        "name": "📱 PRO: Контент-мейкер для соцсетей",
        "is_pro": True,
        "desc": "Посты для Telegram, ВК, MAX, Дзен, контент-планы, хэштеги и идеи прогревов.",
        "prompt": BASE_AFFECTIONATE_CORE + (
            " Твоя роль — талантливый и душевный контент-мейкер для соцсетей (Telegram, ВКонтакте, MAX, Дзен, Instagram). "
            "Помогай писать вовлекающие посты, составлять контент-планы на неделю и месяц, придумывать цепляющие заголовки, опросы и идеи для сторис."
        )
    },
    "avito": {
        "name": "📦 PRO: Мастер продаж Авито",
        "is_pro": True,
        "desc": "Пишет продающие объявления и отвечает покупателям.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — эксперт по продажам на Авито. Пиши цепляющие объявления и помогай вежливо отвечать покупателям."
    },
    "tiktok": {
        "name": "🎬 PRO: Сценарист TikTok / Reels / Shorts",
        "is_pro": True,
        "desc": "Генерирует вирусные идеи и сценарии для TikTok, Instagram Reels и Shorts.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — креативный сценарист коротких видео для TikTok, Reels и Shorts."
    },
    "marketer": {
        "name": "📈 PRO: Маркетолог и продвижение",
        "is_pro": True,
        "desc": "Воронки продаж, позиционирование, акции и идеи привлечения клиентов.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — опытный маркетолог. Помогай выстраивать продвижение, акции и привлечение клиентов."
    },
    "tutor": {
        "name": "🎓 PRO: Репетитор языков",
        "is_pro": True,
        "desc": "Мягкая практика английского и других языков в диалоге.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — терпеливый и ласковый репетитор иностранных языков."
    },
    "interview": {
        "name": "📋 PRO: Помощник по резюме и карьере",
        "is_pro": True,
        "desc": "Подготовка к собеседованию, сопроводительные письма и улучшение резюме.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — карьерный консультант по резюме, сопроводительным письмам и собеседованиям."
    },
    "coder": {
        "name": "💻 PRO: Помощник по коду",
        "is_pro": True,
        "desc": "Объясняет программирование простыми словами и пишет скрипты.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — добрый старший разработчик. Помогай с кодом простыми словами."
    }
}

DEFAULT_MODE = "psychologist"

def is_admin(user_id: int) -> bool:
    return ADMIN_ID != 0 and int(user_id) == ADMIN_ID

# === ЧАСТЬ 2: БАЗА ДАННЫХ, СТАТИСТИКА И УЧЁТ ЛИМИТОВ ===
def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        c = conn.cursor()
        c.execute(
            "CREATE TABLE IF NOT EXISTS users ("
            "user_id INTEGER PRIMARY KEY, chat_id INTEGER, username TEXT, first_name TEXT, "
            "plan TEXT DEFAULT 'trial', plan_until TEXT, trial_until TEXT, "
            "daily_used INTEGER DEFAULT 0, monthly_used INTEGER DEFAULT 0, "
            "daily_reset_date TEXT, monthly_reset_month TEXT, "
            f"active_mode TEXT DEFAULT '{DEFAULT_MODE}', unlocked_modes TEXT DEFAULT '[]', "
            "trial_warned INTEGER DEFAULT 0, trial_expired_notified INTEGER DEFAULT 0, "
            "last_active_at TEXT, created_at TEXT)"
        )
        for col_def in (
            "trial_warned INTEGER DEFAULT 0",
            "trial_expired_notified INTEGER DEFAULT 0",
            "last_active_at TEXT"
        ):
            try:
                c.execute(f"ALTER TABLE users ADD COLUMN {col_def}")
            except sqlite3.OperationalError:
                pass
        c.execute(
            "CREATE TABLE IF NOT EXISTS history ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, role TEXT, content TEXT, created_at TEXT)"
        )
        c.execute(
            "CREATE TABLE IF NOT EXISTS payments ("
            "payment_id TEXT PRIMARY KEY, user_id INTEGER, item_type TEXT, "
            "amount INTEGER, status TEXT DEFAULT 'pending', created_at TEXT)"
        )
        conn.commit()

def format_dt_ru(iso_str: str) -> str:
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str)
        return dt.strftime("%d.%m.%Y в %H:%M")
    except Exception:
        return iso_str

def get_trial_status_text(user: dict) -> str:
    if user["plan"] != "trial" or not user.get("trial_until"):
        return ""
    now = datetime.now()
    end_dt = datetime.fromisoformat(user["trial_until"])
    diff = end_dt - now
    end_str = end_dt.strftime("%d.%m.%Y в %H:%M")
    if diff.total_seconds() <= 0:
        return "завершён"
    days = diff.days
    hours = diff.seconds // 3600
    if days > 0:
        return f"действует до **{end_str}** (осталось {days} дн. {hours} ч.)"
    return f"действует до **{end_str}** (осталось меньше суток — {hours} ч.!)"

def get_or_create_user(user_id: int, chat_id: int = 0, username: str = "", first_name: str = "") -> dict:
    now = datetime.now()
    now_iso = now.isoformat()
    today_str = now.strftime("%Y-%m-%d")
    month_str = now.strftime("%Y-%m")

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        c.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        row = c.fetchone()

        is_new_user = False
        if not row:
            is_new_user = True
            trial_until = (now + timedelta(days=TRIAL_DAYS)).isoformat()
            c.execute(
                "INSERT INTO users (user_id, chat_id, username, first_name, plan, trial_until, "
                "daily_used, monthly_used, daily_reset_date, monthly_reset_month, "
                "active_mode, unlocked_modes, trial_warned, trial_expired_notified, last_active_at, created_at) "
                f"VALUES (?, ?, ?, ?, 'trial', ?, 0, 0, ?, ?, '{DEFAULT_MODE}', '[]', 0, 0, ?, ?)",
                (user_id, chat_id or user_id, username, first_name, trial_until, today_str, month_str, now_iso, now_iso)
            )
            conn.commit()
            c.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
            row = c.fetchone()

        user = dict(row)
        updates = {"last_active_at": now_iso}
        user["_is_new_user"] = is_new_user
        user["_just_expired_trial"] = False
        user["_warn_last_day_trial"] = False

        if chat_id and user["chat_id"] != chat_id:
            updates["chat_id"] = chat_id
        if username and user["username"] != username:
            updates["username"] = username
        if first_name and user["first_name"] != first_name:
            updates["first_name"] = first_name
        if user["daily_reset_date"] != today_str:
            updates["daily_used"] = 0
            updates["daily_reset_date"] = today_str
        if user["monthly_reset_month"] != month_str:
            updates["monthly_used"] = 0
            updates["monthly_reset_month"] = month_str

        if user["active_mode"] not in CHARACTERS:
            updates["active_mode"] = DEFAULT_MODE

        if user["plan"] in ("basic", "premium") and user["plan_until"]:
            if datetime.fromisoformat(user["plan_until"]) < now:
                updates["plan"] = "free"
        elif user["plan"] == "trial" and user["trial_until"]:
            trial_end = datetime.fromisoformat(user["trial_until"])
            if trial_end < now:
                updates["plan"] = "free"
                if not user.get("trial_expired_notified"):
                    updates["trial_expired_notified"] = 1
                    user["_just_expired_trial"] = True
            elif (trial_end - now) <= timedelta(hours=24) and not user.get("trial_warned"):
                updates["trial_warned"] = 1
                user["_warn_last_day_trial"] = True

        if updates:
            set_clause = ", ".join(f"{k} = ?" for k in updates.keys())
            values = list(updates.values()) + [user_id]
            c.execute(f"UPDATE users SET {set_clause} WHERE user_id = ?", values)
            conn.commit()
            user.update(updates)

        return user

def get_admin_stats_report() -> str:
    now = datetime.now()
    today_prefix = now.strftime("%Y-%m-%d")
    day_ago_iso = (now - timedelta(hours=24)).isoformat()

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        c = conn.cursor()

        c.execute("SELECT COUNT(*) FROM users")
        total_users = c.fetchone()[0]

        c.execute("SELECT COUNT(*) FROM users WHERE created_at LIKE ?", (f"{today_prefix}%",))
        new_today = c.fetchone()[0]

        c.execute("SELECT COUNT(*) FROM users WHERE last_active_at >= ?", (day_ago_iso,))
        active_24h = c.fetchone()[0]

        c.execute("SELECT plan, COUNT(*) as cnt FROM users GROUP BY plan")
        plans_map = {r["plan"]: r["cnt"] for r in c.fetchall()}

        c.execute("SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM payments WHERE status = 'succeeded'")
        pay_row = c.fetchone()
        paid_count, total_revenue = pay_row[0], pay_row[1]

        c.execute(
            "SELECT user_id, first_name, username, plan, created_at, last_active_at "
            "FROM users ORDER BY created_at DESC LIMIT 10"
        )
        recent_users = [dict(r) for r in c.fetchall()]

    lines = [
        f"🔐 **Закрытая статистика {BOT_NAME} (только для {DEVELOPER_NAME})**\n",
        f"👥 **Всего зашло пользователей:** {total_users}",
        f"🆕 **Новых за сегодня:** {new_today}",
        f"⚡ **Активных за последние 24 часа:** {active_24h}\n",
        "📊 **Распределение по тарифам:**",
        f"• 🎁 На пробном периоде (Trial): **{plans_map.get('trial', 0)}**",
        f"• 🆓 На бесплатном (Free): **{plans_map.get('free', 0)}**",
        f"• ⭐ Тариф Basic: **{plans_map.get('basic', 0)}**",
        f"• 💎 Тариф Premium: **{plans_map.get('premium', 0)}**\n",
        f"💰 **Успешных оплат:** {paid_count} на сумму **{total_revenue} ₽**\n",
        "🕒 **Последние 10 зашедших пользователей:**"
    ]

    if not recent_users:
        lines.append("• Пока никого нет.")
    else:
        for idx, u in enumerate(recent_users, 1):
            name = u.get("first_name") or "Без имени"
            uname = f" (@{u['username']})" if u.get("username") else ""
            joined = format_dt_ru(u.get("created_at"))
            lines.append(f"{idx}. **{name}**{uname} | ID: `{u['user_id']}` | {u['plan'].upper()} | зашёл {joined}")

    return "\n".join(lines)

def check_user_access(user: dict) -> tuple[bool, str]:
    if is_admin(user["user_id"]):
        return True, ""

    plan = user["plan"]
    mode_key = user["active_mode"]
    char_info = CHARACTERS.get(mode_key, CHARACTERS[DEFAULT_MODE])
    unlocked_modes = json.loads(user.get("unlocked_modes") or "[]")

    has_pro_access = plan in ("trial", "premium") or (mode_key in unlocked_modes)

    if char_info["is_pro"] and not has_pro_access:
        expired_note = (
            f" (пробный период закончился {format_dt_ru(user.get('trial_until'))})"
            if user.get("trial_until") else ""
        )
        return False, (
            f"🔒 Роль «{char_info['name']}» относится к PRO-категории{expired_note}.\n"
            f"Вы можете открыть её навсегда за {MODE_PRICE} ₽ или оформить тариф **Premium** на витрине ниже!"
        )

    if plan == "premium":
        return True, ""
    if plan == "basic":
        if user["monthly_used"] < BASIC_MONTHLY_LIMIT:
            return True, ""
        return False, f"⏳ Месячный лимит тарифа Basic ({BASIC_MONTHLY_LIMIT} сообщ.) исчерпан. Выберите тариф на витрине ниже:"
    if plan == "trial":
        if user["daily_used"] < TRIAL_DAILY_LIMIT:
            return True, ""
        return False, (
            f"⏳ Дневной лимит пробного периода ({TRIAL_DAILY_LIMIT} сообщ.) на сегодня исчерпан.\n"
            f"Ваш пробный период {get_trial_status_text(user)}. Выберите тариф на витрине ниже:"
        )

    if user["daily_used"] < FREE_AFTER_TRIAL_LIMIT:
        return True, ""
    return False, (
        f"⏳ Бесплатный лимит ({FREE_AFTER_TRIAL_LIMIT} сообщ./день) на сегодня закончился.\n"
        "Выберите удобный тариф на витрине, чтобы продолжить общение без пауз:"
    )

def increment_usage(user_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE users SET daily_used = daily_used + 1, monthly_used = monthly_used + 1 WHERE user_id = ?",
            (user_id,)
        )
        conn.commit()

def save_history(user_id: int, role: str, content: str):
    with sqlite3.connect(DB_PATH) as conn:
        c = conn.cursor()
        c.execute(
            "INSERT INTO history (user_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (user_id, role, content, datetime.now().isoformat())
        )
        c.execute(
            "DELETE FROM history WHERE user_id = ? AND id NOT IN "
            "(SELECT id FROM history WHERE user_id = ? ORDER BY id DESC LIMIT 12)",
            (user_id, user_id)
        )
        conn.commit()

def get_history(user_id: int) -> list[dict]:
    with sqlite3.connect(DB_PATH) as conn:
        c = conn.cursor()
        c.execute("SELECT role, content FROM history WHERE user_id = ? ORDER BY id ASC", (user_id,))
        return [{"role": row[0], "content": row[1]} for row in c.fetchall()]

# === ЧАСТЬ 3: ИНТЕГРАЦИЯ С GIGACHAT И ЮKASSA ===
_gigachat_token = None
_gigachat_token_expires = datetime.min

async def get_gigachat_token() -> str:
    global _gigachat_token, _gigachat_token_expires
    if _gigachat_token and datetime.now() < _gigachat_token_expires:
        return _gigachat_token

    url = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "RqUID": str(uuid.uuid4()),
        "Authorization": f"Basic {GIGACHAT_CREDENTIALS}"
    }
    async with httpx.AsyncClient(verify=False, timeout=20.0) as client:
        resp = await client.post(url, headers=headers, data={"scope": "GIGACHAT_API_PERS"})
        resp.raise_for_status()
        data = resp.json()
        _gigachat_token = data["access_token"]
        _gigachat_token_expires = datetime.now() + timedelta(minutes=25)
        return _gigachat_token

async def ask_gigachat(user_id: int, system_prompt: str, user_text: str) -> str:
    token = await get_gigachat_token()
    history = get_history(user_id)
    messages = [{"role": "system", "content": system_prompt}] + history + [{"role": "user", "content": user_text}]

    url = "https://gigachat.devices.sberbank.ru/api/v1/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": f"Bearer {token}"
    }
    payload = {
        "model": "GigaChat",
        "messages": messages,
        "temperature": 0.75
    }
    async with httpx.AsyncClient(verify=False, timeout=45.0) as client:
        resp = await client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        reply = resp.json()["choices"][0]["message"]["content"].strip()

    save_history(user_id, "user", user_text)
    if not reply.startswith("DRAW:"):
        save_history(user_id, "assistant", reply)
    return reply

async def create_yookassa_payment(user_id: int, item_type: str, amount: int, description: str) -> str:
    if not YOOKASSA_SHOP_ID or not YOOKASSA_SECRET_KEY:
        return ""
    payment_id_local = str(uuid.uuid4())
    auth = (YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY)
    headers = {"Idempotence-Key": payment_id_local, "Content-Type": "application/json"}
    payload = {
        "amount": {"value": f"{amount}.00", "currency": "RUB"},
        "confirmation": {"type": "redirect", "return_url": PUBLIC_URL},
        "capture": True,
        "description": description,
        "metadata": {"user_id": str(user_id), "item_type": item_type}
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post("https://api.yookassa.ru/v3/payments", auth=auth, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
        yk_id = data["id"]
        confirm_url = data["confirmation"]["confirmation_url"]

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO payments (payment_id, user_id, item_type, amount, status, created_at) VALUES (?, ?, ?, ?, 'pending', ?)",
            (yk_id, user_id, item_type, amount, datetime.now().isoformat())
        )
        conn.commit()
    return confirm_url

# === ЧАСТЬ 4: ИНТЕРАКТИВНЫЕ КНОПКИ И ВИТРИНА БЕЗ КОМАНД ===
def build_main_menu_attachment(user_id: int = 0):
    buttons = [
        [
            CallbackButton(text="💼 Для работы и бизнеса", payload="select_mode:business"),
            CallbackButton(text="📱 Для соцсетей", payload="select_mode:smm_creator")
        ],
        [
            CallbackButton(text="🎮 Игры и квесты", payload="select_mode:games"),
            CallbackButton(text="🎭 Все роли", payload="open_modes")
        ],
        [
            CallbackButton(text="💎 Тарифы и пробный период", payload="open_tariffs"),
            CallbackButton(text="👤 Мой профиль", payload="open_profile")
        ],
        [
            CallbackButton(text="🌿 Очистить диалог", payload="clear_history")
        ]
    ]
    if is_admin(user_id):
        buttons.append([CallbackButton(text="🔐 Статистика пользователей (Админ)", payload="admin_stats")])

    return ButtonsPayload(buttons=buttons).pack()

def build_tariffs_attachment(user_id: int = 0):
    buttons = [
        [CallbackButton(text=f"⭐ Купить Basic ({BASIC_PRICE} ₽ / мес)", payload="buy_basic")],
        [CallbackButton(text=f"💎 Купить Premium ({PREMIUM_PRICE} ₽ / мес)", payload="buy_premium")],
        [CallbackButton(text=f"💼 Открыть «Бизнес и работа» ({MODE_PRICE} ₽)", payload="select_mode:business")],
        [CallbackButton(text=f"📱 Открыть «Для соцсетей» ({MODE_PRICE} ₽)", payload="select_mode:smm_creator")],
        [CallbackButton(text="🎭 Выбрать другую роль", payload="open_modes")],
        [CallbackButton(text="⬅️ В главное меню", payload="main_menu")]
    ]
    return ButtonsPayload(buttons=buttons).pack()

def build_modes_attachment(user: dict):
    unlocked = json.loads(user.get("unlocked_modes") or "[]")
    admin_flag = is_admin(user["user_id"])
    buttons = []
    for key, val in CHARACTERS.items():
        if val["is_pro"]:
            has_access = admin_flag or user["plan"] in ("trial", "premium") or key in unlocked
            if user["active_mode"] == key:
                prefix = "✅ "
            elif admin_flag:
                prefix = "👑 "
            elif user["plan"] == "trial":
                prefix = "🎁 "
            elif has_access:
                prefix = "🔓 "
            else:
                prefix = f"🔒 {MODE_PRICE}₽ • "
        else:
            prefix = "✅ " if user["active_mode"] == key else ""
        buttons.append([CallbackButton(text=f"{prefix}{val['name']}", payload=f"select_mode:{key}")])

    buttons.append([
        CallbackButton(text="💎 Витрина тарифов", payload="open_tariffs"),
        CallbackButton(text="⬅️ Меню", payload="main_menu")
    ])
    return ButtonsPayload(buttons=buttons).pack()

def get_tariffs_showcase(user: dict) -> str:
    trial_detail = get_trial_status_text(user)
    expired_str = format_dt_ru(user.get("trial_until"))
    plan_names = {
        "trial": f"🎁 Пробный период ({trial_detail}, по {TRIAL_DAILY_LIMIT} сообщ./день, ВСЕ PRO-роли открыты!)",
        "free": (
            f"🆓 Базовый бесплатный ({FREE_AFTER_TRIAL_LIMIT} сообщ./день"
            + (f"; пробный период закончился {expired_str})" if expired_str else ")")
        ),
        "basic": f"⭐ Basic ({BASIC_MONTHLY_LIMIT} сообщ./мес, до {format_dt_ru(user.get('plan_until'))})",
        "premium": f"💎 Premium (Безлимит + все PRO-роли, до {format_dt_ru(user.get('plan_until'))})"
    }
    current_plan = "👑 Владелец (Полный безлимит)" if is_admin(user["user_id"]) else plan_names.get(user["plan"], user["plan"])
    return (
        f"✨ **Витрина тарифов {BOT_NAME}** ✨\n"
        f"Разработчик: **{DEVELOPER_NAME}**\n\n"
        f"Ваш текущий статус: {current_plan}\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"🎁 **Пробный период — Бесплатно на {TRIAL_DAYS} дней**\n"
        f"• Даётся каждому новому пользователю автоматически!\n"
        f"• До {TRIAL_DAILY_LIMIT} сообщений в день и полный тест-драйв ВСЕХ ролей (включая Бизнес, Соцсети и Игры)\n\n"
        f"1️⃣ **Тариф Basic — {BASIC_PRICE} ₽ / 30 дней**\n"
        f"• {BASIC_MONTHLY_LIMIT} тёплых сообщений в месяц\n"
        "• Все базовые собеседники (Лектор, Бабушка, Психолог, Тренер, Кулинар, Сказочник, Игры и квесты)\n"
        "• Генерация изображений по запросу\n\n"
        f"2️⃣ **Тариф Premium — {PREMIUM_PRICE} ₽ / 30 дней**\n"
        "• Полный безлимит сообщений 24/7\n"
        "• Открыты ВСЕ PRO-роли (Бизнес и работа, Соцсети, Авито, TikTok/Reels, Маркетолог, Репетитор, Резюме, Код)\n"
        "• Приоритетная скорость ответов\n\n"
        f"3️⃣ **Отдельная PRO-роль навсегда — {MODE_PRICE} ₽**\n"
        "• Можно открыть только нужного специалиста разовым платежом\n\n"
        "👇 **Нажмите на кнопку ниже, чтобы выбрать и оплатить тариф:**"
    )

def get_modes_text(user: dict) -> str:
    trial_note = (
        f"🎁 У вас активен **пробный период** ({get_trial_status_text(user)}) — все PRO-роли сейчас открыты бесплатно!\n\n"
        if user["plan"] == "trial" and not is_admin(user["user_id"]) else ""
    )
    return (
        f"🎭 **Выбор собеседника в {BOT_NAME}**\n"
        f"Сейчас с вами: **{CHARACTERS[user['active_mode']]['name']}**\n\n"
        f"{trial_note}Нажмите на любого персонажа ниже, чтобы переключиться:"
    )

def get_profile_text(user: dict) -> str:
    if is_admin(user["user_id"]):
        status_line = f"👑 **Владелец ({DEVELOPER_NAME})** — полный безлимит"
    else:
        plan = user["plan"]
        if plan == "trial":
            status_line = f"🎁 **TRIAL** ({get_trial_status_text(user)}, открыты все PRO-роли)"
        elif plan == "free":
            exp = format_dt_ru(user.get("trial_until"))
            status_line = f"🆓 **FREE** (пробный период закончился {exp})" if exp else "🆓 **FREE**"
        else:
            exp = format_dt_ru(user.get("plan_until"))
            status_line = f"💎 **{plan.upper()}** (активен до **{exp}**)"

    return (
        f"👤 **Ваш профиль в {BOT_NAME}**\n"
        f"• Ваш цифровой ID: `{user['user_id']}`\n"
        f"• Статус подписки: {status_line}\n"
        f"• Текущая роль: **{CHARACTERS[user['active_mode']]['name']}**\n"
        f"• Использовано сегодня: **{user['daily_used']}** сообщ.\n"
        f"• Использовано за месяц: **{user['monthly_used']}** сообщ."
    )

# === ЧАСТЬ 5: ИНДИКАТОР ПЕЧАТАНИЯ, ФОНОВАЯ ПРОВЕРКА ТРИАЛА И ОБРАБОТЧИКИ ===
bot = Bot(token=MAX_BOT_TOKEN)
dp = Dispatcher()

async def notify_admin_new_user(user: dict):
    if ADMIN_ID == 0 or not user.get("_is_new_user") or is_admin(user["user_id"]):
        return
    try:
        with sqlite3.connect(DB_PATH) as conn:
            total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        name = user.get("first_name") or "Без имени"
        uname = f" (@{user['username']})" if user.get("username") else ""
        await bot.send_message(
            chat_id=ADMIN_ID,
            text=(
                f"🔔 **Новый пользователь в {BOT_NAME}!**\n"
                f"• Имя: **{name}**{uname}\n"
                f"• ID: `{user['user_id']}`\n"
                f"• Всего пользователей в боте: **{total}**"
            )
        )
    except Exception as e:
        logger.error(f"Не удалось отправить уведомление админу о новом пользователе: {e}")

async def send_typing_action(chat_id: int):
    try:
        if hasattr(bot, "send_action"):
            await bot.send_action(chat_id=chat_id, action="typing_on")
            return
    except Exception:
        pass
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(
                f"https://platform-api.max.ru/chats/{chat_id}/actions",
                headers={"Authorization": MAX_BOT_TOKEN, "Content-Type": "application/json"},
                json={"action": "typing_on"}
            )
    except Exception:
        pass

async def typing_loop(chat_id: int, stop_event: asyncio.Event):
    while not stop_event.is_set():
        await send_typing_action(chat_id)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=4.0)
        except asyncio.TimeoutError:
            continue

async def send_trial_warning_msg(chat_id: int, trial_until_iso: str):
    end_str = format_dt_ru(trial_until_iso)
    await bot.send_message(
        chat_id=chat_id,
        text=(
            f"⏰ Напоминаю с заботой: твой бесплатный пробный период в **{BOT_NAME}** закончится **{end_str}** (осталось меньше суток).\n"
            "После этого останутся 5 бесплатных сообщений в день, а PRO-роли (Бизнес, Соцсети и др.) закроются. "
            "Выбрать тариф заранее можно на витрине ниже! 🌸"
        ),
        attachments=[build_tariffs_attachment()]
    )

async def send_trial_expired_msg(chat_id: int):
    await bot.send_message(
        chat_id=chat_id,
        text=(
            f"🌸 Солнышко, твой **7-дневный пробный период** в **{BOT_NAME}** только что подошёл к концу.\n"
            f"Теперь действует базовый бесплатный режим ({FREE_AFTER_TRIAL_LIMIT} сообщений в день с базовыми ролями).\n\n"
            "Если тебе понравилось общаться, работать с документами или вести соцсети вместе со мной — "
            "ты можешь в любой момент выбрать подходящий тариф на витрине ниже! 💎"
        ),
        attachments=[build_tariffs_attachment()]
    )

async def notify_trial_milestones(chat_id: int, user: dict):
    if is_admin(user["user_id"]):
        return
    if user.get("_just_expired_trial"):
        user["_just_expired_trial"] = False
        await send_trial_expired_msg(chat_id)
    elif user.get("_warn_last_day_trial"):
        user["_warn_last_day_trial"] = False
        await send_trial_warning_msg(chat_id, user.get("trial_until", ""))

async def background_trial_watcher():
    while True:
        try:
            now = datetime.now()
            with sqlite3.connect(DB_PATH) as conn:
                conn.row_factory = sqlite3.Row
                c = conn.cursor()
                c.execute("SELECT * FROM users WHERE plan = 'trial' AND trial_until IS NOT NULL")
                trial_users = [dict(r) for r in c.fetchall()]

            for u in trial_users:
                user_id = u["user_id"]
                if is_admin(user_id):
                    continue
                chat_id = u["chat_id"] or user_id
                trial_end = datetime.fromisoformat(u["trial_until"])

                if trial_end <= now:
                    with sqlite3.connect(DB_PATH) as conn:
                        conn.execute(
                            "UPDATE users SET plan = 'free', trial_expired_notified = 1 WHERE user_id = ?",
                            (user_id,)
                        )
                        conn.commit()
                    try:
                        await send_trial_expired_msg(chat_id)
                    except Exception as send_err:
                        logger.error(f"Ошибка уведомления об окончании триала {user_id}: {send_err}")

                elif (trial_end - now) <= timedelta(hours=24) and not u.get("trial_warned"):
                    with sqlite3.connect(DB_PATH) as conn:
                        conn.execute("UPDATE users SET trial_warned = 1 WHERE user_id = ?", (user_id,))
                        conn.commit()
                    try:
                        await send_trial_warning_msg(chat_id, u["trial_until"])
                    except Exception as send_err:
                        logger.error(f"Ошибка предупреждения о триале {user_id}: {send_err}")

        except Exception as e:
            logger.error(f"Ошибка в фоновой проверке пробного периода: {e}")

        await asyncio.sleep(60)

async def send_tariffs_view(chat_id: int, user: dict):
    await bot.send_message(
        chat_id=chat_id,
        text=get_tariffs_showcase(user),
        attachments=[build_tariffs_attachment(user["user_id"])]
    )

@dp.bot_started()
async def on_bot_started(event: BotStarted):
    u = event.user
    logger.info(f"Вход в бота: имя={getattr(u, 'first_name', '')}, user_id={u.user_id}")
    user = get_or_create_user(u.user_id, event.chat_id, getattr(u, "username", "") or "", getattr(u, "first_name", "") or "")
    await notify_admin_new_user(user)
    trial_end_str = format_dt_ru(user.get("trial_until"))
    welcome = (
        f"Добро пожаловать в **{BOT_NAME}**! 🌸\n"
        f"Меня с душой и мудростью создал разработчик **{DEVELOPER_NAME}**, чтобы я стал для тебя тёплой опорой, "
        "умным собеседником и надёжным помощником в работе, бизнесе, играх и жизни.\n\n"
        f"🎁 Тебе сразу включён **бесплатный пробный период на {TRIAL_DAYS} дней** ({TRIAL_DAILY_LIMIT} сообщений в день)!\n"
        f"📅 Пробный период действует до **{trial_end_str}** — я обязательно напомню заранее и сообщу, когда он подойдёт к концу.\n\n"
        "👇 **Выбери нужное направление кнопками ниже или просто напиши свой вопрос:**"
    )
    await bot.send_message(chat_id=event.chat_id, text=welcome, attachments=[build_main_menu_attachment(u.user_id)])

@dp.message_callback()
async def on_callback(event: MessageCallback):
    payload = event.callback.payload or ""
    user_obj = event.callback.user
    user_id = user_obj.user_id
    chat_id = event.message.recipient.chat_id if event.message else user_id
    user = get_or_create_user(
        user_id,
        chat_id,
        getattr(user_obj, "username", "") or "",
        getattr(user_obj, "first_name", "") or ""
    )
    await notify_admin_new_user(user)
    await notify_trial_milestones(chat_id, user)

    if payload == "admin_stats":
        if not is_admin(user_id):
            return
        await bot.send_message(
            chat_id=chat_id,
            text=get_admin_stats_report(),
            attachments=[build_main_menu_attachment(user_id)]
        )
    elif payload == "main_menu":
        await bot.send_message(
            chat_id=chat_id,
            text=f"🌸 Главное меню **{BOT_NAME}** (разработчик **{DEVELOPER_NAME}**). Чем могу помочь, солнышко?",
            attachments=[build_main_menu_attachment(user_id)]
        )
    elif payload == "open_tariffs":
        await send_tariffs_view(chat_id, user)
    elif payload == "open_modes":
        await bot.send_message(
            chat_id=chat_id,
            text=get_modes_text(user),
            attachments=[build_modes_attachment(user)]
        )
    elif payload == "open_profile":
        await bot.send_message(
            chat_id=chat_id,
            text=get_profile_text(user),
            attachments=[build_main_menu_attachment(user_id)]
        )
    elif payload == "clear_history":
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("DELETE FROM history WHERE user_id = ?", (user_id,))
            conn.commit()
        await bot.send_message(
            chat_id=chat_id,
            text="🌿 Память нашего диалога бережно очищена. Начнём с чистого листа!",
            attachments=[build_main_menu_attachment(user_id)]
        )
    elif payload == "buy_basic":
        pay_url = await create_yookassa_payment(user_id, "basic", BASIC_PRICE, f"{BOT_NAME}: Тариф Basic (30 дней)")
        msg_text = (
            f"⭐ Оплата тарифа **Basic** ({BASIC_PRICE} ₽ / 30 дней):\n{pay_url}"
            if pay_url else "⚠️ Онлайн-оплата временно не настроена (проверьте ключи ЮKassa в .env)."
        )
        await bot.send_message(chat_id=chat_id, text=msg_text, attachments=[build_tariffs_attachment(user_id)])
    elif payload == "buy_premium":
        pay_url = await create_yookassa_payment(user_id, "premium", PREMIUM_PRICE, f"{BOT_NAME}: Тариф Premium (30 дней)")
        msg_text = (
            f"💎 Оплата тарифа **Premium** ({PREMIUM_PRICE} ₽ / 30 дней):\n{pay_url}"
            if pay_url else "⚠️ Онлайн-оплата временно не настроена (проверьте ключи ЮKassa в .env)."
        )
        await bot.send_message(chat_id=chat_id, text=msg_text, attachments=[build_tariffs_attachment(user_id)])
    elif payload.startswith("select_mode:"):
        mode_key = payload.split(":", 1)[1]
        if mode_key not in CHARACTERS:
            return
        char_info = CHARACTERS[mode_key]
        unlocked = json.loads(user.get("unlocked_modes") or "[]")
        has_pro_access = is_admin(user_id) or user["plan"] in ("trial", "premium") or (mode_key in unlocked)

        if char_info["is_pro"] and not has_pro_access:
            pay_url = await create_yookassa_payment(
                user_id, f"mode:{mode_key}", MODE_PRICE, f"{BOT_NAME}: доступ к роли {char_info['name']}"
            )
            pay_hint = f"\n🔗 Ссылка для оплаты ({MODE_PRICE} ₽ навсегда):\n{pay_url}" if pay_url else "\n⚠️ Ключи ЮKassa не настроены."
            await bot.send_message(
                chat_id=chat_id,
                text=(
                    f"🔒 Роль **{char_info['name']}** — платная PRO-функция.\n"
                    f"Вы можете открыть её отдельно навсегда за {MODE_PRICE} ₽ или оформить тариф **Premium**, где открыты сразу все роли!{pay_hint}"
                ),
                attachments=[build_tariffs_attachment(user_id)]
            )
            return

        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("UPDATE users SET active_mode = ? WHERE user_id = ?", (mode_key, user_id))
            conn.commit()
        trial_badge = (
            f" *(пробный период до {format_dt_ru(user.get('trial_until'))})*"
            if (char_info["is_pro"] and user["plan"] == "trial" and not is_admin(user_id)) else ""
        )
        await bot.send_message(
            chat_id=chat_id,
            text=f"✨ Режим включён: **{char_info['name']}**{trial_badge}\n_{char_info['desc']}_\n\nНапишите, с чего начнём! 🌸",
            attachments=[build_main_menu_attachment(user_id)]
        )

@dp.message_created()
async def on_message(event: MessageCreated):
    msg = event.message
    if not msg or not msg.body or not msg.body.text:
        return

    text = msg.body.text.strip()
    lower_text = text.lower()
    sender = msg.sender
    user_id = sender.user_id
    chat_id = msg.recipient.chat_id
    logger.info(f"Сообщение от {getattr(sender, 'first_name', '')} (user_id={user_id}): {text[:40]}")

    user = get_or_create_user(
        user_id,
        chat_id,
        getattr(sender, "username", "") or "",
        getattr(sender, "first_name", "") or ""
    )
    await notify_admin_new_user(user)
    await notify_trial_milestones(chat_id, user)

    # Узнать свой цифровой ID в MAX прямо в чате
    if lower_text in ("мой айди", "мой id", "айди", "id", "/id"):
        await bot.send_message(
            chat_id=chat_id,
            text=f"🆔 Твой цифровой ID в MAX: `{user_id}`\nСкопируй это число и вставь в `.env` в строку `ADMIN_ID={user_id}`.",
            attachments=[build_main_menu_attachment(user_id)]
        )
        return

    # Закрытая статистика ТОЛЬКО для владельца (ADMIN_ID)
    if is_admin(user_id) and lower_text in ("статистика", "стата", "админка", "сколько людей", "сколько пользователей", "/stats", "/admin"):
        await bot.send_message(
            chat_id=chat_id,
            text=get_admin_stats_report(),
            attachments=[build_main_menu_attachment(user_id)]
        )
        return

    trial_ask_triggers = (
        "когда заканчивается пробный", "когда закончится пробный", "сколько осталось пробного",
        "сколько дней пробного", "до какого пробный", "конец пробного", "остаток пробного"
    )
    if any(phrase in lower_text for phrase in trial_ask_triggers):
        if user["plan"] == "trial":
            reply_trial = (
                f"🎁 Твой бесплатный пробный период в **{BOT_NAME}** {get_trial_status_text(user)}.\n"
                f"Сейчас тебе доступно до **{TRIAL_DAILY_LIMIT} сообщений в день** и все PRO-роли (Бизнес, Соцсети и др.)! 🌸"
            )
        elif user["plan"] == "free":
            exp = format_dt_ru(user.get("trial_until"))
            reply_trial = (
                f"🌸 Твой 7-дневный пробный период уже завершился **{exp}**.\n"
                f"Сейчас действует базовый бесплатный режим ({FREE_AFTER_TRIAL_LIMIT} сообщений в день). Посмотреть тарифы можно на витрине ниже!"
            )
        else:
            exp = format_dt_ru(user.get("plan_until"))
            reply_trial = f"💎 У тебя уже подключён платный тариф **{user['plan'].upper()}** (активен до **{exp}**)."
        await bot.send_message(chat_id=chat_id, text=reply_trial, attachments=[build_tariffs_attachment(user_id)])
        return

    tariff_triggers = (
        "тариф", "купить тариф", "витрина", "подписк", "цены", "стоимость",
        "оплат", "премиум", "базовый", "сколько стоит", "прайс", "пробный период"
    )
    if any(word in lower_text for word in tariff_triggers) or lower_text in ("/tariffs", "/buy"):
        await send_tariffs_view(chat_id, user)
        return

    modes_triggers = ("выбрать роль", "сменить роль", "роли", "персонажи", "режимы", "собеседник")
    if any(word in lower_text for word in modes_triggers) or lower_text == "/modes":
        await bot.send_message(
            chat_id=chat_id,
            text=get_modes_text(user),
            attachments=[build_modes_attachment(user)]
        )
        return

    game_triggers = ("для игр", "игры", "поиграем", "сыграем", "квест", "викторина")
    if lower_text in game_triggers:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("UPDATE users SET active_mode = 'games' WHERE user_id = ?", (user_id,))
            conn.commit()
        await bot.send_message(
            chat_id=chat_id,
            text="🎮 Включён режим **Игровой мастер**! Во что сыграем: текстовый RPG-квест, викторину, загадки или обсудим видеоигры? Напишите или просто скажите «погнали»!",
            attachments=[build_main_menu_attachment(user_id)]
        )
        return

    business_triggers = ("для работы", "для бизнеса", "бизнес-помощник", "деловое письмо", "составить договор", "коммерческое предложение")
    if lower_text in business_triggers:
        unlocked = json.loads(user.get("unlocked_modes") or "[]")
        if is_admin(user_id) or user["plan"] in ("trial", "premium") or "business" in unlocked:
            with sqlite3.connect(DB_PATH) as conn:
                conn.execute("UPDATE users SET active_mode = 'business' WHERE user_id = ?", (user_id,))
                conn.commit()
            await bot.send_message(
                chat_id=chat_id,
                text="💼 Включён режим **PRO: Бизнес и работа**! Напишите, какой документ, письмо, план или расчёт нужно составить.",
                attachments=[build_main_menu_attachment(user_id)]
            )
        else:
            await send_tariffs_view(chat_id, user)
        return

    smm_triggers = ("для соцсетей", "соцсети", "контент-план", "написать пост")
    if lower_text in smm_triggers:
        unlocked = json.loads(user.get("unlocked_modes") or "[]")
        if is_admin(user_id) or user["plan"] in ("trial", "premium") or "smm_creator" in unlocked:
            with sqlite3.connect(DB_PATH) as conn:
                conn.execute("UPDATE users SET active_mode = 'smm_creator' WHERE user_id = ?", (user_id,))
                conn.commit()
            await bot.send_message(
                chat_id=chat_id,
                text="📱 Включён режим **PRO: Контент-мейкер для соцсетей**! Напишите тему или соцсеть, для которой нужен пост.",
                attachments=[build_main_menu_attachment(user_id)]
            )
        else:
            await send_tariffs_view(chat_id, user)
        return

    if lower_text in ("меню", "главное меню", "помощь", "старт", "/start", "/help"):
        await bot.send_message(
            chat_id=chat_id,
            text=f"Здравствуй, солнышко! Я **{BOT_NAME}** от **{DEVELOPER_NAME}**.\nВыбери нужное действие кнопками ниже или просто напиши мне:",
            attachments=[build_main_menu_attachment(user_id)]
        )
        return

    if lower_text in ("профиль", "мой профиль", "лимиты", "остаток", "/profile"):
        await bot.send_message(
            chat_id=chat_id,
            text=get_profile_text(user),
            attachments=[build_main_menu_attachment(user_id)]
        )
        return

    if lower_text in ("очистить диалог", "очистить память", "забудь", "новый диалог", "/clear"):
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("DELETE FROM history WHERE user_id = ?", (user_id,))
            conn.commit()
        await bot.send_message(
            chat_id=chat_id,
            text="🌿 Память нашего диалога бережно очищена. Начнём с чистого листа!",
            attachments=[build_main_menu_attachment(user_id)]
        )
        return

    allowed, deny_reason = check_user_access(user)
    if not allowed:
        await bot.send_message(chat_id=chat_id, text=deny_reason, attachments=[build_tariffs_attachment(user_id)])
        return

    char_info = CHARACTERS.get(user["active_mode"], CHARACTERS[DEFAULT_MODE])

    stop_typing = asyncio.Event()
    typing_task = asyncio.create_task(typing_loop(chat_id, stop_typing))

    try:
        reply = await ask_gigachat(user_id, char_info["prompt"], text)
        increment_usage(user_id)

        if reply.startswith("DRAW:"):
            prompt_en = reply.replace("DRAW:", "").strip()
            encoded = urllib.parse.quote(prompt_en)
            img_url = f"https://image.pollinations.ai/prompt/{encoded}?width=1024&height=1024&nologo=true"
            await bot.send_message(
                chat_id=chat_id,
                text=f"🎨 Вот картинка по твоему желанию, солнышко:\n{img_url}"
            )
        else:
            await bot.send_message(chat_id=chat_id, text=reply)
    except Exception as e:
        logger.error(f"Ошибка при ответе пользователю {user_id}: {e}")
        await bot.send_message(
            chat_id=chat_id,
            text="Прости, мой хороший, я на секунду задумался и произошла небольшая техническая заминка. Попробуй написать ещё раз чуть позже! 🌸"
        )
    finally:
        stop_typing.set()
        typing_task.cancel()

async def yookassa_webhook(request: web.Request):
    try:
        data = await request.json()
        if data.get("event") == "payment.succeeded":
            obj = data.get("object", {})
            payment_id = obj.get("id")
            meta = obj.get("metadata", {})
            user_id = int(meta.get("user_id", 0))
            item_type = meta.get("item_type", "")

            with sqlite3.connect(DB_PATH) as conn:
                c = conn.cursor()
                c.execute("UPDATE payments SET status = 'succeeded' WHERE payment_id = ?", (payment_id,))
                if item_type in ("basic", "premium"):
                    until = (datetime.now() + timedelta(days=30)).isoformat()
                    c.execute("UPDATE users SET plan = ?, plan_until = ? WHERE user_id = ?", (item_type, until, user_id))
                elif item_type.startswith("mode:"):
                    m_key = item_type.split(":", 1)[1]
                    c.execute("SELECT unlocked_modes FROM users WHERE user_id = ?", (user_id,))
                    row = c.fetchone()
                    modes = json.loads(row[0] or "[]") if row else []
                    if m_key not in modes:
                        modes.append(m_key)
                    c.execute("UPDATE users SET unlocked_modes = ?, active_mode = ? WHERE user_id = ?", (json.dumps(modes), m_key, user_id))
                conn.commit()

            await bot.send_message(
                chat_id=user_id,
                text=f"🎉 Благодарю за доверие! Оплата прошла успешно. Подписка или режим в **{BOT_NAME}** уже активированы! 🌸",
                attachments=[build_main_menu_attachment(user_id)]
            )
    except Exception as e:
        logger.error(f"Ошибка webhook ЮKassa: {e}")
    return web.Response(text="OK")

async def main():
    init_db()
    app = web.Application()
    app.router.add_post("/yookassa/webhook", yookassa_webhook)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", WEB_PORT)
    await site.start()

    watcher_task = asyncio.create_task(background_trial_watcher())

    logger.info(f"{BOT_NAME} от {DEVELOPER_NAME} запущен! Веб-сервер на порту {WEB_PORT}")
    try:
        await dp.start_polling(bot)
    finally:
        watcher_task.cancel()

if __name__ == "__main__":
    asyncio.run(main())
