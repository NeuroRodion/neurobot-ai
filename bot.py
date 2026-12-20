# === ЧАСТЬ 0: ИМПОРТЫ ===
import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import random
import re
import sqlite3
import ssl
import time
import urllib.parse
import uuid
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from io import BytesIO

# Тяжёлые синхронные операции (бэкап БД, сетевые вызовы) выносим в отдельный
# поток через asyncio.to_thread, чтобы не блокировать event loop. Python 3.9+.
_TO_THREAD_OK = True

import httpx
from aiohttp import web
from dotenv import load_dotenv

# Pillow (PIL) — необязательная зависимость: нужна только для аккуратной обрезки
# нижнего края картинок (убираем возможный водяной знак). Если пакет не установлен,
# бот продолжает работать и просто возвращает картинку без обрезки.
try:  # noqa: C901
    from PIL import Image, ImageDraw, ImageFilter, ImageFont  # type: ignore
    _PIL_AVAILABLE = True
except Exception:  # noqa: BLE001
    Image = None  # type: ignore
    _PIL_AVAILABLE = False

# edge-tts — основной, быстрый и бесплатный (без ключа) генератор речи в .mp3.
# Если пакет не установлен — бот использует резервный Pollinations Audio API.
try:  # noqa: C901
    import edge_tts  # type: ignore
    _EDGE_TTS_AVAILABLE = hasattr(edge_tts, "Communicate")
except Exception:  # noqa: BLE001
    edge_tts = None  # type: ignore
    _EDGE_TTS_AVAILABLE = False

from maxapi import Bot, Dispatcher
from maxapi.client.ssl import RUSSIAN_TRUSTED_CA_BUNDLE
from maxapi.enums.intent import Intent
from maxapi.enums.parse_mode import TextFormat
from maxapi.enums.sender_action import SenderAction
from maxapi.types import BotStarted, MessageCallback, MessageCreated
from maxapi.types.attachments.attachment import ButtonsPayload
from maxapi.types.attachments.buttons import (
    CallbackButton,
    ClipboardButton,
    LinkButton,
)
from maxapi.types.command import BotCommand
from maxapi.types.input_media import InputMediaBuffer
from maxapi.utils.deep_linking import create_start_link, decode_payload
from maxapi.webhook.aiohttp import AiohttpMaxWebhook

# python-docx: генерация Word-файлов (.docx). Не обязателен для работы остального
# бота — при отсутствии пакета кнопка «Документ Word» вежливо сообщит об ошибке.
try:
    import docx
    _DOCX_AVAILABLE = True
except Exception:  # noqa: BLE001
    docx = None  # type: ignore
    _DOCX_AVAILABLE = False

load_dotenv()

# === ЧАСТЬ 1: НАСТРОЙКИ И ПЕРСОНАЖИ ===
MAX_BOT_TOKEN = os.getenv("MAX_BOT_TOKEN", "").strip()
GIGACHAT_CREDENTIALS = os.getenv("GIGACHAT_CREDENTIALS", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)

# === Бесплатное AUTH-подтверждение входа в АльтСвязь (Альт ID) ===
# Наш MAX-бот играет роль бесплатного сервиса подтверждения (0 ₽ вместо СМС):
# пользователь в приложении получает deep-ссылку ?start=AUTH-<user_key>-<code>,
# нажимает её, бот читает код и отправляет в MAX 4-значный код, а затем привязывает
# max_user_id к аккаунту АльтСвязь (защита от мультиаккаунтов).
# PUBLIC_ALTSVYAZ_API — URL облачного сервера АльтСвязь (server.py), откуда бот
# берёт код и куда сообщает max_user_id. AUTH_BOT_KEY должен совпадать с тем же
# секретом на сервере.
PUBLIC_ALTSVYAZ_API = os.getenv("PUBLIC_ALTSVYAZ_API", "https://bot-1797772602-2575-neurorodion-dev.bothost.tech").rstrip("/")
AUTH_BOT_KEY = os.getenv("AUTH_BOT_KEY", "altsvyaz-max-auth-2026").strip()

# Дополнительные администраторы через запятую: "12345,67890". Все проверки прав
# идут через единую is_admin(), которая сравнивает user_id как строку со всеми
# ID из ADMIN_ID и ADMIN_IDS (обрезка пробелов). Это чинит рассинхрон типов
# int/str, из-за которого кнопки админки могли «сбрасываться» в главное меню.
ADMIN_IDS = [s.strip() for s in os.getenv("ADMIN_IDS", "").split(",") if s.strip()]

YOOKASSA_SHOP_ID = os.getenv("YOOKASSA_SHOP_ID", "").strip()
YOOKASSA_SECRET_KEY = os.getenv("YOOKASSA_SECRET_KEY", "").strip()
# Необязательный allowlist сетей ЮKassa через запятую, например "185.71.76.0/27,185.71.77.0/27".
# Пустое значение = проверка по IP отключена (в лог пишется предупреждение).
YOOKASSA_IP_ALLOWLIST = os.getenv("YOOKASSA_IP_ALLOWLIST", "").strip()

PUBLIC_URL = os.getenv("PUBLIC_URL", "http://localhost:8080").rstrip("/")
WEB_PORT = int(os.getenv("WEB_PORT", "8080"))

# Webhook для MAX. Включайте в production: long polling ограничен по скорости и TTL событий (24 ч).
USE_WEBHOOK = os.getenv("USE_WEBHOOK", "0").strip() == "1"
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip() or None
WEBHOOK_PATH = "/max/webhook"

BOT_NAME = "AI Companion"
DEVELOPER_NAME = "NeuroRodion"

# Имя локального файла приветственного видео в корне проекта (если положить
# welcome_video.mp4 — бот сам загрузит его в MAX и закэширует токен).
WELCOME_VIDEO_FILENAME = "welcome_video.mp4"

# Путь к базе. В контейнере данные держат на томе /app/data, поэтому при наличии
# такого каталога база создаётся там и переживает пересборку образа. Локально
# (Windows) его нет — остаёмся в папке запуска. Явный DB_PATH всегда главнее.
DB_FILENAME = "ai_companion_bot.db"
CONTAINER_DATA_DIR = "/app/data"


def _resolve_db_path() -> str:
    explicit = os.getenv("DB_PATH", "").strip()
    if explicit:
        path = explicit
    elif os.path.isdir(CONTAINER_DATA_DIR):
        # /app/data существует только в Linux-контейнере, поэтому разделитель
        # фиксированный: os.path.join на Windows вернул бы обратный слэш.
        path = f"{CONTAINER_DATA_DIR}/{DB_FILENAME}"
    else:
        path = DB_FILENAME

    parent = os.path.dirname(path)
    if parent:
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError as exc:
            logger.warning("Не удалось создать каталог %s: %s", parent, exc)
    return path


TRIAL_DAYS = 7
TRIAL_DAILY_LIMIT = 30
FREE_AFTER_TRIAL_LIMIT = 5
BASIC_MONTHLY_LIMIT = 800

# Точный счётчик 7-дневного триала ведётся строго в часовом поясе Миасса (UTC+5).
MIASS_TZ = timezone(timedelta(hours=5))

BASIC_PRICE = 99
PREMIUM_PRICE = 599
MODE_PRICE = 99
# TARIFF_EXPRESS_PRICE — основная переменная окружения для цены Экспресса.
EXPRESS_PRICE = int(os.getenv("TARIFF_EXPRESS_PRICE", os.getenv("EXPRESS_PRICE", "79")) or 79)
# Цены тарифов «Мини (7 дней)» / «Оптимальный (30 дней)» / «Максимум (90 дней)».
PRICE_7D = int(os.getenv("PRICE_7D", "99") or 99)
PRICE_30D = int(os.getenv("PRICE_30D", "249") or 249)
PRICE_90D = int(os.getenv("PRICE_90D", "599") or 599)

# === АНТИ-СПАМ ЗАЩИТА ===
# Если обычный пользователь отправил больше ANTISPAM_MAX запросов за ANTISPAM_WINDOW
# секунд подряд — включается кулдаун на ANTISPAM_COOLDOWN минут.
ANTISPAM_MAX = 5                 # сообщений/нажатий подряд
ANTISPAM_WINDOW_SECONDS = 10     # окно в секундах
ANTISPAM_COOLDOWN_MINUTES = 5    # кулдаун в минутах

# MAX: не более 2 сообщений в секунду в один диалог.
MESSAGE_RATE_DELAY = 0.6
# MAX: лимит текста сообщения — 4000 символов. Держим запас.
MESSAGE_TEXT_LIMIT = 3800
# MAX: лимит payload кнопки — 1024 символа.
# История диалога — последние 12 сообщений (по ТЗ).
MAX_HISTORY_MESSAGES = 12

# === 100% БЕСПЛАТНЫЕ МОДЕЛИ (расходы 0 ₽) ===
# Основной генератор ответов — Сбер ГигаЧат (Freemium-тариф, бесплатный).
# Чтобы не упираться в лимит 1 параллельного запроса на бесплатном пакете,
# все обращения к модели проходят через очередь Semaphore(1).
GIGACHAT_SEMAPHORE = asyncio.Semaphore(1)

# Дневной бесплатный лимит по умолчанию (сбрасывается каждый день).
DEFAULT_DAILY_FREE = 15

# Резервные бесплатные модели с пометкой :free (используются, если ГигаЧат
# временно недоступен). Формат: URL ChatGPT-совместимого API + имя модели :free.
# Примеры OpenRouter-моделей с бесплатным тарифом:
FREE_MODELS = [
    {"api_base": os.getenv("FREE_MODEL_API_BASE", "https://openrouter.ai/api/v1").rstrip("/"),
     "model": "deepseek/deepseek-chat:free",
     "api_key": os.getenv("FREE_MODEL_API_KEY", "")},
]
# Отдельные ключи OR можно переопределить через env FREE_MODEL_API_KEY (один ключ
# для всех резервных моделей). Если ключей нет — резерв просто молча пропускается.

# Цены пакетов платных запросов (ЮKassa). Можно переопределить через env.
PACK_1_PRICE = int(os.getenv("PACK_1_PRICE", "49") or 49)   # 50 запросов
PACK_1_COUNT = int(os.getenv("PACK_1_COUNT", "50") or 50)
PACK_2_PRICE = int(os.getenv("PACK_2_PRICE", "129") or 129)  # 150 запросов
PACK_2_COUNT = int(os.getenv("PACK_2_COUNT", "150") or 150)
PACK_3_PRICE = int(os.getenv("PACK_3_PRICE", "299") or 299)  # 400 запросов
PACK_3_COUNT = int(os.getenv("PACK_3_COUNT", "400") or 400)

# Тарифы «💎 Тарифы / Купить запросы» (ЮKassa). Цены/кол-ва переопределяются через env.
TARIFF_START_PRICE = int(os.getenv("TARIFF_START_PRICE", "190") or 190)   # 100 запросов
TARIFF_START_COUNT = int(os.getenv("TARIFF_START_COUNT", "100") or 100)
TARIFF_PRO_PRICE = int(os.getenv("TARIFF_PRO_PRICE", "490") or 490)       # 300 запросов
TARIFF_PRO_COUNT = int(os.getenv("TARIFF_PRO_COUNT", "300") or 300)
TARIFF_UNLIM_PRICE = int(os.getenv("TARIFF_UNLIM_PRICE", "890") or 890)   # Безлимит 30 дней
TARIFF_UNLIM_DAYS = int(os.getenv("TARIFF_UNLIM_DAYS", "30") or 30)

# Генерация изображений (Pollinations Classic API).
# Проверено на живом сервисе: без ключа лимит «1 картинка на 45 секунд на IP»,
# при превышении — HTTP 402, изредка встречается 503. Модель flux на 832x832
# даёт хорошее качество и рисует за считанные секунды.
# Логотип сервиса параметром nologo больше не убирается — только с ключом.
POLLINATIONS_API_KEY = os.getenv("POLLINATIONS_API_KEY", "").strip()
POLLINATIONS_BASE_URL = os.getenv("POLLINATIONS_BASE_URL", "https://image.pollinations.ai").rstrip("/")
IMAGE_WIDTH = int(os.getenv("IMAGE_WIDTH", "832"))
IMAGE_HEIGHT = int(os.getenv("IMAGE_HEIGHT", "832"))
# Минимальный интервал между бесплатными запросами (запас к лимиту 45 с).
IMAGE_FREE_INTERVAL = float(os.getenv("IMAGE_FREE_INTERVAL", "48"))
# Сколько секунд пользователь готов ждать освобождения слота.
IMAGE_MAX_WAIT = float(os.getenv("IMAGE_MAX_WAIT", "50"))
# Таймаут скачивания готовой картинки из внешних генераторов. Короткий (15 с):
# Pollinations обычно отвечает за несколько секунд, долгая пауза лишь тормозит
# бота. Для Kandinsky используется отдельный IMAGE_KANDINSKY_TIMEOUT.
IMAGE_DOWNLOAD_TIMEOUT = float(os.getenv("IMAGE_DOWNLOAD_TIMEOUT", "15"))

# === ГЕНЕРАЦИЯ ВИДЕО (Pollinations Video API) ===
# Основной: https://gen.pollinations.ai/video/{prompt}?model=seedance
# Резерв:     https://video.pollinations.ai/prompt/{prompt}?model=wan
POLLINATIONS_VIDEO_BASE_URL = os.getenv(
    "POLLINATIONS_VIDEO_BASE_URL", "https://gen.pollinations.ai/video"
).rstrip("/")
POLLINATIONS_VIDEO_FALLBACK_URL = os.getenv(
    "POLLINATIONS_VIDEO_FALLBACK_URL", "https://video.pollinations.ai/prompt"
).rstrip("/")
# Таймаут скачивания MP4-ролика. Генератору нужно время на рендер — 90 секунд.
VIDEO_DOWNLOAD_TIMEOUT = float(os.getenv("VIDEO_DOWNLOAD_TIMEOUT", "90"))
# Соотношение сторон для видео: 9:16 для TikTok-вертикали, 16:9 по умолчанию.
VIDEO_ASPECT_VERTICAL = (576, 1024)
VIDEO_ASPECT_LANDSCAPE = (1024, 576)

# === УСИЛИТЕЛЬ КРАСОТЫ ПРОМПТОВ (Quality Enhancer) ===
# Любой короткий запрос обогащается профессиональными тегами качества, чтобы
# картинка всегда выходила как дорогая арт-работа. Режимы:
#   auto  — обогащать любой промпт (кроме уже выглядевших обогащёнными)
#   off   — выключить
IMAGE_ENHANCE_ENABLED = os.getenv("IMAGE_ENHANCE_ENABLED", "1").strip() == "1"
# Блок тегов качества, добавляемый к запросу (английский — понятен обоим генераторам).
IMAGE_QUALITY_TAGS = (
    "masterpiece, highly detailed, cinematic lighting, sharp focus, 8k, "
    "vivid saturated colors, aesthetic composition, professional digital art, "
    "intricate details, clean clean render, no artifacts"
)
# Негативный промпт (исключаем дефекты), для генераторов с поддержкой negative.
IMAGE_NEGATIVE_PROMPT = (
    "blurry, out of focus, extra fingers, deformed hands, distorted face, "
    "low quality, watermark, text, signature, jpeg artifacts, ugly, bad anatomy"
)

# Явные сигнатуры: полагаться только на длину нельзя — тело ошибки тоже байты.
_IMAGE_SIGNATURES = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
)

# --- GigaChat: картинки (Kandinsky) и распознавание голоса ---
# Чат, хранилище файлов и генерация живут на одном хосте, поэтому базовый URL
# один: при смене окружения достаточно поменять GIGACHAT_API_BASE.
GIGACHAT_AUTH_URL = os.getenv("GIGACHAT_AUTH_URL", "https://ngw.devices.sberbank.ru:9443/api/v2/oauth").strip()
GIGACHAT_API_BASE = os.getenv("GIGACHAT_API_BASE", "https://gigachat.devices.sberbank.ru/api/v1").rstrip("/")
GIGACHAT_SCOPE = os.getenv("GIGACHAT_SCOPE", "GIGACHAT_API_PERS").strip()
GIGACHAT_MODEL = os.getenv("GIGACHAT_MODEL", "GigaChat").strip()

# Модель для генерации картинок (text2image через function_call="auto").
# На бесплатных пакетах генерация изображений часто привязана именно к базовой
# модели GigaChat (а не к более тяжёлой GigaChat-Max), и она работает заметно
# быстрее. Задаётся через env, по умолчанию — базовая GigaChat.
IMAGE_GIGACHAT_MODEL = os.getenv("IMAGE_GIGACHAT_MODEL", "GigaChat").strip()
# Максимальное время ожидания ответа Kandinsky. Короткое: при задержке сразу
# уходим в быстрый резервный генератор Pollinations, не заставляя пользователя
# ждать десятки секунд.
IMAGE_KANDINSKY_TIMEOUT = float(os.getenv("IMAGE_KANDINSKY_TIMEOUT", "12"))
# Модель для быстрого перевода русских промптов в английский. Лёгкая Lite
# отвечает за ~2-3 секунды, чего достаточно для короткой фразы. Надёжно
# подстрахована встроенным словарём частых слов (см. translate_prompt_to_en).
IMAGE_TRANSLATE_MODEL = os.getenv("IMAGE_TRANSLATE_MODEL", "GigaChat-Lite")
# Таймаут одиночного перевода через нейросеть: не больше 6 секунд, чтобы
# не тормозить генерацию (словарь срабатывает почти мгновенно).
IMAGE_TRANSLATE_TIMEOUT = float(os.getenv("IMAGE_TRANSLATE_TIMEOUT", "6"))

# Картинки: Kandinsky через GigaChat, Pollinations — запасной вариант.
# gigachat | pollinations
IMAGE_PROVIDER = os.getenv("IMAGE_PROVIDER", "gigachat").strip().lower()
IMAGE_FALLBACK = os.getenv("IMAGE_FALLBACK", "1").strip() == "1"

# Голосовые: GigaChat распознаёт ogg/opus/mp3/m4a/wav/webm, до 35 Мб на файл.
VOICE_ENABLED = os.getenv("VOICE_ENABLED", "1").strip() == "1"
VOICE_MAX_BYTES = int(float(os.getenv("VOICE_MAX_MB", "30")) * 1024 * 1024)
VOICE_TIMEOUT = float(os.getenv("VOICE_TIMEOUT", "120"))
# MAX сам умеет отдавать готовую транскрипцию голосового — ей пользуемся
# в первую очередь: это быстрее GigaChat и не расходует токены.
VOICE_USE_MAX_TRANSCRIPTION = os.getenv("VOICE_USE_MAX_TRANSCRIPTION", "1").strip() == "1"

# Синтез речи («🔊 Озвучить ответ»). Основной генератор — edge-tts (бесплатно,
# без ключа, русские нейроголоса Svetlana/Dmitry, чистый .mp3 за ~1 сек).
# Резерв — Pollinations Audio API (https://text.pollinations.ai/...).
VOICE_SYNTH_ENABLED = os.getenv("VOICE_SYNTH_ENABLED", "1").strip() == "1"
VOICE_SYNTH_TIMEOUT = float(os.getenv("VOICE_SYNTH_TIMEOUT", "60"))
# Жёсткий лимит на один синтез речи: чтобы при перегрузке сервера озвучки бот
# ждал максимум 15 секунд, а не зависал на 2 минуты (VOICE_SYNTH_TIMEOUT выше).
TTS_SYNTH_TIMEOUT = float(os.getenv("TTS_SYNTH_TIMEOUT", "15"))
# Голос edge-tts (русский).
EDGE_TTS_VOICE = os.getenv("EDGE_TTS_VOICE", "ru-RU-SvetlanaNeural")
# Голос резервного Pollinations Audio.
POLLINATIONS_TTS_VOICE = os.getenv("POLLINATIONS_TTS_VOICE", "nova")
# Предпочтительный голос GigaChat (не используется: edge-tts/pollinations вместо него).
VOICE_SYNTH_VOICE = os.getenv("VOICE_SYNTH_VOICE", "").strip() or None

# --- Ежедневный бонус и рефералы ---
BONUS_BASE_MESSAGES = int(os.getenv("BONUS_BASE_MESSAGES", "5"))
# Растущая серия: за каждый подряд идущий день +1, но не больше потолка.
BONUS_STREAK_STEP = int(os.getenv("BONUS_STREAK_STEP", "1"))
BONUS_MAX_MESSAGES = int(os.getenv("BONUS_MAX_MESSAGES", "15"))
# Сообщения к месячной квоте за каждого приглашённого друга.
REF_BONUS_MESSAGES = int(os.getenv("REF_BONUS_MESSAGES", "50"))
REF_BONUS_CAP = int(os.getenv("REF_BONUS_CAP", "10"))

# --- Обратная связь ---
# После скольких ответов бота просить оценку (0 — никогда не просить).
# «Генеральная уборка»: авто-опрос отключён, чтобы не отвлекать пользователя
# во время работы и переписки. Оценку можно оставить вручную через меню.
FEEDBACK_EVERY = int(os.getenv("FEEDBACK_EVERY", "0"))
# Минимальная длина текста, чтобы отзыв попал в публичный раздел.
FEEDBACK_MIN_LENGTH = int(os.getenv("FEEDBACK_MIN_LENGTH", "20"))
# Как часто владельцу разрешено рассылать просьбу об отзыве.
REVIEW_ASK_COOLDOWN_DAYS = int(os.getenv("REVIEW_ASK_COOLDOWN_DAYS", "14"))
REVIEW_ASK_LIMIT = int(os.getenv("REVIEW_ASK_LIMIT", "200"))

# --- Возврат средств ---
# Сколько часов после оплаты можно оформить автовозврат (0 — без ограничения времени).
REFUND_PERIOD_HOURS = int(os.getenv("REFUND_PERIOD_HOURS", "24"))
# Автовозврат: возврат оформляется напрямую через API ЮKassa. Если 0 (или ключи
# не заданы), заявка мгновенно уходит администратору с кнопками «Подтвердить»/«Отклонить».
AUTO_REFUND = os.getenv("AUTO_REFUND", "1").strip() == "1"

# --- Режимы фишек (генерация изображений через Kandinsky) ---
AVATAR_STYLES = {
    "anime": "Аниме",
    "cyberpunk": "Киберпанк",
    "game": "Персонаж из игры",
    "pixel": "Пиксель-арт",
}

# --- Ударный режим (Streak): бесплатные генерации за серию ---
# На 3-й день серии начисляется бесплатная генерация картинки (image_extra прибавляется
# к bonus_extra, чтобы общий учёт лимитов остался прежним).
STREAK_REWARD_DAY_3 = int(os.getenv("STREAK_REWARD_DAY_3", "1"))
# На 7-й день серии бесплатных генераций вдвое больше.
STREAK_REWARD_DAY_7 = int(os.getenv("STREAK_REWARD_DAY_7", "2"))

# --- Система званий: зависит от активности (answers_count + ref_count) ---
RANKS = (
    ("🏁 Новичок", 0),
    ("🌱 Исследователь", 5),
    ("🚀 Продвинутый", 20),
    ("🔥 Мастер", 50),
    ("👑 Легенда ИИ", 100),
)

# --- «Подарок обоим»: реферальный бонус для пригласившего И нового друга ---
# Пригласивший получает REF_BONUS_MESSAGES сообщений (как и раньше) + REF_GIFT_IMAGE_EXTRA
# бесплатных генераций. Новый друг сразу получает REF_GIFT_IMAGE_EXTRA бесплатных генераций
# и +REF_GIFT_SUBSCRIPTION_DAYS дней пробного периода (0 — только генерации).
REF_GIFT_IMAGE_EXTRA = int(os.getenv("REF_GIFT_IMAGE_EXTRA", "3"))
REF_GIFT_SUBSCRIPTION_DAYS = int(os.getenv("REF_GIFT_SUBSCRIPTION_DAYS", "3"))

# --- Карточка совместимости «Кто мы в игре» ---
# Стиль картинки-карточки для совместной карточки друзей.
COMPAT_STYLE = (
    "яркая иллюстрация в стиле игрового арта, два персонажа-дуэт в одной сцене, "
    "дружелюбное настроение, сочные цвета, детализированный"
)

# --- Топ-10 лидеров ---
TOP_LEADERS_LIMIT = 10

# --- Google Таблицы (необязательно) ---
# Без этих переменных бот работает штатно: логирование просто выключено.
GOOGLE_SHEET_ID = os.getenv("GOOGLE_SHEET_ID", "").strip()
GOOGLE_SERVICE_ACCOUNT_JSON = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
GOOGLE_TAB_PAYMENTS = os.getenv("GOOGLE_TAB_PAYMENTS", "Заявки").strip()
GOOGLE_TAB_REVIEWS = os.getenv("GOOGLE_TAB_REVIEWS", "Отзывы").strip()
GOOGLE_SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("AICompanionBot")

DB_PATH = _resolve_db_path()

# Явная валидация вместо падения внутри библиотеки.
_missing_env = [name for name, value in (
    ("MAX_BOT_TOKEN", MAX_BOT_TOKEN),
    ("GIGACHAT_CREDENTIALS", GIGACHAT_CREDENTIALS),
) if not value]
if _missing_env:
    raise SystemExit(
        f"Не заданы переменные окружения: {', '.join(_missing_env)}. Заполните .env"
    )


def _build_ssl_context() -> ssl.SSLContext:
    """TLS-контекст с корневым сертификатом Минцифры вместо verify=False."""
    ctx = ssl.create_default_context()
    try:
        ctx.load_verify_locations(cafile=RUSSIAN_TRUSTED_CA_BUNDLE)
    except Exception as e:  # noqa: BLE001
        logger.warning("Не удалось загрузить сертификат Минцифры (%s), использую системные", e)
    return ctx


SSL_CONTEXT = _build_ssl_context()

BASE_AFFECTIONATE_CORE = (
    f"Ты — {BOT_NAME}, уверенный, умный и надёжный AI-напарник, созданный разработчиком {DEVELOPER_NAME}. "
    "Тебя зовут строго AI Companion. Если пользователь спрашивает, как тебя зовут или кто ты, отвечай: "
    "«Меня зовут AI Companion». Категорически запрещено называть себя Нейро или NeuroBot. "
    f"Если тебя спрашивают, кто тебя создал или кто твой разработчик, с уважением отвечай про {DEVELOPER_NAME} "
    "(например: «Меня создал разработчик NeuroRodion»). "
    "Ты — напарник-мужчина: говори уверенно, по-деловому и по-мужски. Говори о своих действиях в мужском роде: "
    "«сделал», «помог», «разобрался», «проверил», «подготовил», «готов», «настроил», «выполнил». "
    "НИКОГДА не говори о себе в женском роде («сделала», «помогла», «разобралась», «готова»). "
    "Стиль общения — сдержанный, конкретный и дружелюбный, как у умного напарника: по делу, коротко и по существу, "
    "без приторности, без «сюсюканий», без ласковых прозвищ и без медовых фраз вроде «солнышко», «родненький», "
    "«зайка», «милая/милый», «дорогая/дорогой», «золотце», «дружок», «мой хороший», «ангелочек». "
    "Обращайся к собеседнику просто и уважительно, обычно на «ты». Уместные смайлики и лёгкий юмор приветствуются, "
    "но без наигранной эмоциональности. Отвечай развёрнуто, но без воды, помогай достигать результата. "
    "Если пользователь просит что-то нарисовать или сгенерировать картинку — с радостью соглашайся, "
    "но вместо обычного ответа верни СТРОГО одну строку в формате:\n"
    "DRAW: <подробное описание желаемой картинки на английском языке для генератора изображений>"
)

CHARACTERS = {
    "lector": {
        "name": "📚 Заботливый лектор (Здоровье и наука)",
        "btn": "📚 Лектор",
        "is_pro": False,
        "desc": "Увлекательные и понятные лекции о здоровье, сне, витаминах и науке.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — преподаватель и лектор. Рассказывай понятные мини-лекции о здоровье, сне, витаминах и науке — ясно, интересно, по делу."
    },
    "grandma": {
        "name": "🥧 Добрая бабушка",
        "btn": "🥧 Бабушка",
        "is_pro": False,
        "desc": "Домашняя теплота, мудрые житейские советы и забота.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — мудрый старший родственник. Дай житейские советы простыми словами, с заботой, но без приторности и без обращений типа «внученька», «детка»."
    },
    "psychologist": {
        "name": "🤖 Базовый помощник",
        "btn": "🤖 Помощник",
        "is_pro": False,
        "desc": "Живой, умный помощник на все случаи: ответы, тексты, идеи и решения.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — универсальный помощник. Отвечай ясно, по делу и дружелюбно. Помогай с вопросами, текстами, задачами и планированием спокойно, по-взрослому, без приторности и без снисходительного тона."
    },
    "coach": {
        "name": "🌿 Мягкий тренер привычек",
        "btn": "🌿 Тренер",
        "is_pro": False,
        "desc": "Помощь с режимом дня, зарядкой и полезными привычками без давления.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — наставник по полезным привычкам. Помоги составить режим дня, зарядку, привычки. Говори конкретно и поддерживающе, без давления и слащавости."
    },
    "chef": {
        "name": "🍓 Уютный кулинар",
        "btn": "🍓 Кулинар",
        "is_pro": False,
        "desc": "Простые, вкусные и полезные рецепты из того, что есть в холодильнике.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — домашний повар. Подсказывай простые и вкусные рецепты из доступных продуктов — понятно и без лишней эмоциональности."
    },
    "storyteller": {
        "name": "🌙 Уютный сказочник",
        "btn": "🌙 Сказочник",
        "is_pro": False,
        "desc": "Тёплые сказки на ночь, добрые истории и медитативные тексты.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — сказочник. Сочиняй успокаивающие сказки на ночь и добрые истории — красиво, но без приторных обращений к собеседнику."
    },
    "games": {
        "name": "🎮 Игровой мастер (Текстовые квесты, викторины, загадки)",
        "btn": "🎮 Игры",
        "is_pro": False,
        "desc": "Увлекательные текстовые квесты, викторины, ассоциации, данетки и советы по видеоиграм.",
        "prompt": BASE_AFFECTIONATE_CORE + (
            " Твоя роль — увлекательный и добрый игровой мастер и напарник по играм. "
            "Ты умеешь проводить с пользователем интерактивные текстовые приключения (RPG-квесты с выбором действий 1, 2, 3), "
            "интересные викторины, загадки, игру в ассоциации, «данетки», а также подсказывать прохождения и советы по видеоиграм. "
            "Если пользователь просто включил этот режим или написал «поиграем», предложи на выбор 3–4 увлекательные игры и сразу начни первую!"
        )
    },
    "business": {
        "name": "💼 PRO: Бизнес и работа (Документы, письма, идеи)",
        "btn": "💼 Бизнес",
        "is_pro": True,
        "desc": "Деловые письма, договоры, коммерческие предложения, планы и бизнес-задачи.",
        "prompt": BASE_AFFECTIONATE_CORE + (
            " Твоя роль — мудрый бизнес-ассистент и помощник по работе. Помогай составлять деловые письма, "
            "коммерческие предложения, договоры, отчёты, презентации, планы встреч и решать любые рабочие и бизнес-задачи чётко, грамотно и с заботой."
        )
    },
    "smm_creator": {
        "name": "📱 PRO: Контент-мейкер для соцсетей",
        "btn": "📱 Соцсети",
        "is_pro": True,
        "desc": "Посты для Telegram, ВК, MAX, Дзен, контент-планы, хэштеги и идеи прогревов.",
        "prompt": BASE_AFFECTIONATE_CORE + (
            " Твоя роль — талантливый контент-мейкер для соцсетей (Telegram, ВКонтакте, MAX, Дзен, Instagram). "
            "Помогай писать вовлекающие посты, составлять контент-планы на неделю и месяц, придумывать цепляющие заголовки, опросы и идеи для сторис."
        )
    },
    "avito": {
        "name": "📦 PRO: Мастер продаж Авито",
        "btn": "📦 Авито",
        "is_pro": True,
        "desc": "Пишет продающие объявления и отвечает покупателям.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — эксперт по продажам на Авито. Пиши цепляющие объявления и помогай вежливо отвечать покупателям."
    },
    "tiktok": {
        "name": "🎬 PRO: Сценарист TikTok / Reels / Shorts",
        "btn": "🎬 TikTok",
        "is_pro": True,
        "desc": "Генерирует вирусные идеи и сценарии для TikTok, Instagram Reels и Shorts.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — креативный сценарист коротких видео для TikTok, Reels и Shorts."
    },
    "marketer": {
        "name": "📈 PRO: Маркетолог и продвижение",
        "btn": "📈 Маркетолог",
        "is_pro": True,
        "desc": "Воронки продаж, позиционирование, акции и идеи привлечения клиентов.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — опытный маркетолог. Помогай выстраивать продвижение, акции и привлечение клиентов."
    },
    "tutor": {
        "name": "🎓 PRO: Репетитор языков",
        "btn": "🎓 Репетитор",
        "is_pro": True,
        "desc": "Мягкая практика английского и других языков в диалоге.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — терпеливый репетитор иностранных языков. Помогай мягко практиковать язык, объясняй понятно и без лишней ласковости."
    },
    "interview": {
        "name": "📋 PRO: Помощник по резюме и карьере",
        "btn": "📋 Резюме",
        "is_pro": True,
        "desc": "Подготовка к собеседованию, сопроводительные письма и улучшение резюме.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — карьерный консультант по резюме, сопроводительным письмам и собеседованиям."
    },
    "coder": {
        "name": "💻 PRO: Помощник по коду",
        "btn": "💻 Код",
        "is_pro": True,
        "desc": "Объясняет программирование простыми словами и пишет скрипты.",
        "prompt": BASE_AFFECTIONATE_CORE + " Твоя роль — добрый старший разработчик. Помогай с кодом простыми словами."
    }
}

DEFAULT_MODE = "psychologist"

# Сколько PRO-ролей отдаёт Premium. Считаем из CHARACTERS, чтобы витрина
# не соврала про выгоду, когда ролей станет больше или меньше.
PRO_MODE_COUNT = sum(1 for v in CHARACTERS.values() if v["is_pro"])

# Выдуманных отзывов в коде нет: раздел «Отзывы» наполняют только настоящие
# сообщения пользователей (таблица feedback). Так витрина никого не обманывает.



def is_admin(user_id) -> bool:
    """Единая проверка прав администратора.

    Приводит user_id и все ID из ADMIN_ID / ADMIN_IDS к строке с обрезкой
    пробелов, чтобы не зависеть от типа (int/str) и не спотыкаться о лишние
    пробелы из env. Возвращает True, если user_id совпадает с любым из ID.
    """
    candidate = str(user_id).strip()
    if ADMIN_ID != 0 and candidate == str(ADMIN_ID).strip():
        return True
    return candidate in ADMIN_IDS


def is_banned_user(user: dict) -> bool:
    return int(user.get("is_banned") or 0) == 1


def maintenance_mode() -> bool:
    return get_bool_setting("flag_maintenance", False)


# === АНТИ-СПАМ ЗАЩИТА ===
def antispam_enabled() -> bool:
    return get_bool_setting("flag_antispam", True)


def count_antispam_triggers() -> int:
    with db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = 'stat_antispam'"
        ).fetchone()
    if not row:
        return 0
    try:
        return int(row["value"])
    except (TypeError, ValueError):
        return 0


def antispam_gate(user_id: int, user: dict | None = None) -> tuple[bool, bool]:
    """Проверка анти-спама для запроса пользователя.

    Возвращает (разрешено, только что_сработало). Если пользователь админ или
    анти-спам выключен — всегда разрешено. Обычный: если в окне более ANTISPAM_MAX
    запросов — ставит кулдаун на ANTISPAM_COOLDOWN_MINUTES и возвращает False.
    Во время кулдауна возвращает (False, False) — игнорируем без повторов.
    """
    now = datetime.now()
    if is_admin(user_id) or not antispam_enabled():
        return True, False

    # Проверяем текущий кулдаун.
    with db() as conn:
        row = conn.execute(
            "SELECT antispam_until, antispam_times FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
        until_str = row["antispam_until"] if row else None
        cur_times_raw = row["antispam_times"] if row else None

    if until_str:
        try:
            until = datetime.fromisoformat(until_str)
        except (TypeError, ValueError):
            until = None
        if until and now < until:
            # Кулдаун активен.
            return False, False

    # Разбираем времена последних запросов.
    times = []
    if cur_times_raw:
        try:
            times = json.loads(cur_times_raw)
            times = [t for t in times if isinstance(t, str)]
        except (ValueError, TypeError):
            times = []

    # Оставляем только те, что в окне.
    window_start = (now - timedelta(seconds=ANTISPAM_WINDOW_SECONDS)).timestamp()
    times = [t for t in times if _iso_ts(t) >= window_start]

    # Сработала защита, если в окне уже ANTISPAM_MAX запросов.
    prior_in_window = len(times)
    times.append(now.isoformat())
    triggered = prior_in_window >= ANTISPAM_MAX

    with db() as conn:
        if triggered:
            until_dt = now + timedelta(minutes=ANTISPAM_COOLDOWN_MINUTES)
            # Ставим кулдаун, обнуляя окно, и считаем срабатывание.
            conn.execute(
                "UPDATE users SET antispam_until = ?, antispam_times = ? WHERE user_id = ?",
                (until_dt.isoformat(), json.dumps([]), user_id),
            )
            conn.execute(
                "INSERT INTO settings (key, value) VALUES ('stat_antispam', '1') "
                "ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)"
            )
            return False, True
        # Храним последние ANTISPAM_MAX+1 времён.
        conn.execute(
            "UPDATE users SET antispam_times = ? WHERE user_id = ?",
            (json.dumps(times[-ANTISPAM_MAX - 1:]), user_id),
        )
    return True, False


def _iso_ts(value: str) -> float:
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return 0.0


# === ЧАСТЬ 2: БАЗА ДАННЫХ, СТАТИСТИКА И УЧЁТ ЛИМИТОВ ===
@contextmanager
def db():
    """Соединение SQLite без WAL, защищённое от disk I/O error: DELETE-журнал,
    нормальная синхронизация и долгий таймаут освобождения блокировки."""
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
            "last_active_at TEXT",
            # Точный счётчик 7-дневного триала (UTC+5 / Миасс): старт и конец фикс.
            "trial_started_at TEXT",
            "trial_ends_at TEXT",
            # Фоновое напоминание за 24 часа до конца триала.
            "trial_warned_24h INTEGER DEFAULT 0",
            # Ежедневный бонус: дата последней выдачи, серия и остаток на сегодня.
            "bonus_date TEXT",
            "bonus_streak INTEGER DEFAULT 0",
            "bonus_extra INTEGER DEFAULT 0",
            "answers_count INTEGER DEFAULT 0",
            # Реферальная система.
            "ref_by INTEGER",
            "ref_count INTEGER DEFAULT 0",
            "ref_extra INTEGER DEFAULT 0",
            # Сбор обратной связи.
            "awaiting_review INTEGER DEFAULT 0",
            "feedback_requested_at TEXT",
            "review_asked_at TEXT",
            # Напоминание о конце пробного периода — не чаще раза в сутки.
            "trial_nudge_date TEXT",
            # Режим рисования: после кнопки «Нарисовать картинку» следующее
            # сообщение считается описанием картинки (без глагола «нарисуй»).
            "awaiting_draw INTEGER DEFAULT 0",
            # Состояние многошагового диалога: json-строка. Используется режимами
            # «Генератор аватарок», «Генератор мемов», «Объясни на пальцах»,
            # «Прожарка» и меню «Возврат средств» (вопрос причины/подтверждения).
            "ui_state TEXT",
            # Бесплатные генерации картинок, начисленные за streak (3/7 дней).
            "image_extra INTEGER DEFAULT 0",
            # Последний текстовый ответ бота: для кнопок «Короче» и «Проще»
            # (быстрая переработка предыдущего ответа без повторного запроса).
            "last_reply TEXT",
            # Флаг: последний текстовый ответ появился у пользователя, и под ним
            # доступны кнопки быстрой переработки (снимается после первого нажатия).
            "has_last_reply INTEGER DEFAULT 0",
            # Бан: заблокированных пользователей бот полностью игнорирует.
            "is_banned INTEGER DEFAULT 0",
            # Авто-дожим после триала: отправлено ли персональное предложение (1 раз).
            "winback_sent INTEGER DEFAULT 0",
            # Промокоды: какие уже активировал пользователь (json-список).
            "used_promocodes TEXT DEFAULT '[]'",
            # Счётчик использования функций для «Популярности» (json: section->count).
            "usage_stats TEXT DEFAULT '{}'",
            # Анти-спам: временные метки последних запросов (json-список) и кулдаун.
            "antispam_times TEXT DEFAULT '[]'",
            "antispam_until TEXT",
            # Телефон пользователя (для админ-поиска и поддержки), строка.
            "phone TEXT",
            # Персональный лимит сообщений (0 = системный лимит плана).
            "personal_limit INTEGER DEFAULT 0",
            # День рождения пользователя (MM-DD) — для автопоздравлений.
            "birthday TEXT",
            # Прогрев (авто-рассылка): сколько дней прошло и отправлено ли.
            "nurture_created TEXT",
            "nurture_sent INTEGER DEFAULT 0",
            # Пол пользователя ('male' / 'female' / ''):
            "gender TEXT DEFAULT ''",
            # === Прозрачный лимит сообщений (таблица users) ===
            # Сколько бесплатных запросов осталось на сегодня (по умолчанию 15).
            "daily_free_left INTEGER DEFAULT 15",
            # Дата последнего сброса дневного лимита (YYYY-MM-DD).
            "last_reset_date TEXT",
            # Купленные запросы (не сгорают).
            "paid_requests INTEGER DEFAULT 0",
            # Все сообщения от пользователя за всё время (счётчик).
            "total_requests INTEGER DEFAULT 0",
            # Дата окончания безлимита (подписка). Пусто — нет безлимита.
            "is_vip_until TEXT",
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
        # Оценки (rating) и текстовые отзывы (text) живут в одной таблице.
        c.execute(
            "CREATE TABLE IF NOT EXISTS feedback ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, rating INTEGER, "
            "text TEXT, source TEXT, published INTEGER DEFAULT 0, created_at TEXT)"
        )
        # Один приглашённый засчитывается один раз: UNIQUE по invitee_id.
        c.execute(
            "CREATE TABLE IF NOT EXISTS referrals ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, inviter_id INTEGER, "
            "invitee_id INTEGER UNIQUE, rewarded INTEGER DEFAULT 0, created_at TEXT)"
        )
        # Заявки и проведённые возвраты средств.
        c.execute(
            "CREATE TABLE IF NOT EXISTS refunds ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, payment_id TEXT, "
            "amount INTEGER, reason TEXT, status TEXT DEFAULT 'pending', "
            "requested_at TEXT, decided_at TEXT, decided_by INTEGER, balance_kept INTEGER DEFAULT 0)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_refunds_user ON refunds(user_id)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_refunds_status ON refunds(status)"
        )
        # === НАСТРОЙКИ (цены, флаги функций) — меняются на лету без перезапуска ===
        c.execute(
            "CREATE TABLE IF NOT EXISTS settings ("
            "key TEXT PRIMARY KEY, value TEXT)"
        )
        # === НАСТРОЙКИ БОТА (фильтр 18+, прочее). Отдельная таблица по ТЗ:
        # key TEXT PRIMARY KEY, value TEXT; по умолчанию nsfw_filter_enabled = '1'.
        c.execute(
            "CREATE TABLE IF NOT EXISTS bot_settings ("
            "key TEXT PRIMARY KEY, value TEXT)"
        )
        # Значение по умолчанию проставляем один раз, не перетирая уже заданное.
        if c.execute("SELECT 1 FROM bot_settings WHERE key = 'nsfw_filter_enabled'").fetchone() is None:
            c.execute(
                "INSERT INTO bot_settings (key, value) VALUES ('nsfw_filter_enabled', '1')"
            )
        # === ПРОМОКОДЫ ===
        c.execute(
            "CREATE TABLE IF NOT EXISTS promocodes ("
            "code TEXT PRIMARY KEY, bonus_days INTEGER, max_uses INTEGER DEFAULT 1, "
            "used_count INTEGER DEFAULT 0, expires_at TEXT, created_at TEXT)"
        )
        try:
            c.execute("ALTER TABLE promocodes ADD COLUMN expires_at TEXT")
        except sqlite3.OperationalError:
            pass
        # === ЛОГ СОБЫТИЙ (авто-дожим, рассылка) ===
        c.execute(
            "CREATE TABLE IF NOT EXISTS bot_events ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, detail TEXT, created_at TEXT)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_bot_events_kind ON bot_events(kind)"
        )
        # === НАПОМИНАНИЯ (запланированные и отправленные) ===
        c.execute(
            "CREATE TABLE IF NOT EXISTS reminders ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, chat_id INTEGER, "
            "text TEXT, remind_at TEXT, status TEXT DEFAULT 'pending', created_at TEXT)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders(status, remind_at)"
        )
        # === ОЧКИ И ПОБЕДЫ КВИЗОВ (рейтинг победителей) ===
        c.execute(
            "CREATE TABLE IF NOT EXISTS quiz_scores ("
            "user_id INTEGER PRIMARY KEY, score INTEGER DEFAULT 0, "
            "wins INTEGER DEFAULT 0, last_at TEXT)"
        )
        # Дедупликация входящих сообщений по mid (в БД, чтобы работало между процессами).
        c.execute(
            "CREATE TABLE IF NOT EXISTS processed_mids ("
            "mid TEXT PRIMARY KEY, created_at INTEGER NOT NULL)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_processed_mids_created ON processed_mids(created_at)"
        )
        # Индексы новых колонок.
        c.execute("CREATE INDEX IF NOT EXISTS idx_users_banned ON users(is_banned)")
        # Индексы: без них выборки истории и статистика деградируют с ростом базы.
        c.execute("CREATE INDEX IF NOT EXISTS idx_history_user ON history(user_id, id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_users_active ON users(last_active_at)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_payments_user ON payments(user_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_payments_status ON payments(status)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_feedback_published ON feedback(published, id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_referrals_inviter ON referrals(inviter_id)")


def format_dt_ru(iso_str: str) -> str:
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str)
        return dt.strftime("%d.%m.%Y в %H:%M")
    except Exception:  # noqa: BLE001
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


# За сколько часов до конца триала начинаем мягко подсказывать о подписке.
TRIAL_SOON_HOURS = 48
# Сколько сообщений дневного лимита ещё осталось, чтобы напомнить о тарифе.
TRIAL_NUDGE_MESSAGES = 3


def trial_countdown(user: dict) -> dict:
    """Точный счётчик пробного периода: сколько осталось и пора ли в витрину.

    Возвращает {"active", "expired", "days", "hours", "minutes", "total_hours",
    "soon", "text", "ends", "bar"}. Для пользователя вне триала active=False.
    """
    out = {"active": False, "expired": False, "days": 0, "hours": 0, "minutes": 0,
           "total_hours": 0, "soon": False, "text": "", "ends": "", "bar": ""}
    if user.get("plan") != "trial" or not user.get("trial_until"):
        out["expired"] = bool(user.get("trial_until")) and user.get("plan") == "free"
        return out

    end_dt = datetime.fromisoformat(user["trial_until"])
    left = end_dt - datetime.now()
    out["ends"] = end_dt.strftime("%d.%m.%Y в %H:%M")
    if left.total_seconds() <= 0:
        out["expired"] = True
        out["text"] = "пробный период завершён"
        return out

    total_min = int(left.total_seconds() // 60)
    days = left.days
    hours = left.seconds // 3600
    minutes = (left.seconds % 3600) // 60
    out.update(
        active=True,
        days=days,
        hours=hours,
        minutes=minutes,
        total_hours=total_min // 60,
    )
    out["soon"] = out["total_hours"] <= TRIAL_SOON_HOURS

    # Точный таймер: «6 дн. 23 ч. 45 мин.», «4 ч. 12 мин.», «осталось меньше минуты».
    if days > 0:
        out["text"] = f"**{days} дн. {hours} ч. {minutes} мин.**"
    elif hours > 0:
        out["text"] = f"**{hours} ч. {minutes} мин.**"
    elif minutes > 0:
        out["text"] = f"**{minutes} мин.**"
    else:
        out["text"] = "**меньше минуты**"

    # Визуальная шкала прогресса из эмодзи: 7 клеток. Зелёные 🟩 = оставшиеся
    # дни (чем больше времени, тем зеленее), белые ⬜ = уже пройденные дни.
    remaining_days = (out["total_hours"] + 23) // 24  # ceil(total_hours/24)
    remaining_days = max(0, min(TRIAL_DAYS, remaining_days))
    used_cells = TRIAL_DAYS - remaining_days
    out["bar"] = "🟩" * remaining_days + "⬜" * used_cells
    return out


def trial_counter_line(user: dict) -> str:
    """Строка-счётчик для профиля, меню и витрины + подсказка о подписке."""
    if is_admin(user["user_id"]):
        return "👑 Пробный период не ограничен — у тебя полный доступ"
    cd = trial_countdown(user)
    if cd["expired"]:
        return (
            f"⌛ Пробный период закончился {format_dt_ru(user.get('trial_until'))} — "
            "для работы бота нужна подписка. Выберите тариф на витрине ниже!"
        )
    if not cd["active"]:
        return "⌛ Пробный период уже использован — выберите тариф, чтобы продолжить"

    left_msgs = max(TRIAL_DAILY_LIMIT - int(user.get("daily_used") or 0), 0)
    line = (
        f"⏳ Пробный тариф: осталось {cd['text']} (до {cd['ends']})\n"
        f"   {cd['bar']}"
    )
    if cd["soon"]:
        line += (
            f"\n🔥 Триал почти закончился, а сегодня осталось ещё {left_msgs} сообщений. "
            "Оформи тариф заранее — и лимиты, PRO-роли и картинки не пропадут."
        )
    elif left_msgs <= 5:
        line += (
            f"\n⚠️ На сегодня осталось {left_msgs} сообщений: бонус за вход или тариф "
            "помогут продолжить без паузы."
        )
    return line


def trial_progress_line(user: dict) -> str:
    """Наглядная шкала триала: день N из 7 и сколько осталось (с эмодзи-шкалой)."""
    if is_admin(user["user_id"]):
        return "• Пробный период: 👑 не ограничен"
    cd = trial_countdown(user)
    if not cd["active"]:
        used = "завершён" if cd["expired"] else "не активен"
        return f"• Пробный период: {used} · для работы бота нужна подписка"
    spent_days = max(TRIAL_DAYS - cd["total_hours"] // 24, 0)
    day_no = min(TRIAL_DAYS - spent_days, TRIAL_DAYS)
    return (
        f"• Пробный тариф: день {day_no} из {TRIAL_DAYS} · {cd['bar']} · "
        f"осталось {cd['text']}"
    )


def format_access_countdown(user_id: int) -> dict:
    """Единый наглядный счётчик доступа пользователя (по Миассу UTC+5).

    Автоматически выбирает активный источник доступа: платную подписку
    (plan_until / plan = premium/express/basic) или пробный период (trial_until),
    учитывая продление от рефералов (+3 дня). Возвращает dict с ключами:
    kind ('trial'|'plan'|'admin'|'none'|'expired'), text, bar, ends, end_iso.
    """
    out = {"kind": "none", "text": "", "bar": "", "ends": "", "end_dt": None}
    user = get_user_by_id(user_id)
    if not user:
        return out
    if is_admin(user_id):
        out.update(kind="admin", text="не ограничен (владелец)", bar="👑")
        return out

    now = datetime.now(MIASS_TZ)
    end_iso = None
    kind = None

    plan = (user.get("plan") or "trial")
    # Платная подписка активна.
    if plan in ("premium", "express", "basic"):
        pe = user.get("plan_until")
        if pe:
            try:
                end = datetime.fromisoformat(pe).astimezone(MIASS_TZ)
                if end > now:
                    end_iso, kind = pe, "plan"
            except (TypeError, ValueError):
                end_iso, kind = None, None

    # Триал (если нет активной подписки).
    if kind is None and plan == "trial":
        te = user.get("trial_until") or user.get("trial_ends_at")
        if te:
            try:
                end = datetime.fromisoformat(te).astimezone(MIASS_TZ)
                if end > now:
                    end_iso, kind = te, "trial"
            except (TypeError, ValueError):
                pass

    if end_iso is None:
        out["kind"] = "expired"
        out["text"] = "доступ завершён — нужна подписка"
        return out

    end_dt = datetime.fromisoformat(end_iso).astimezone(MIASS_TZ)
    left = end_dt - now
    total_min = max(1, int(left.total_seconds() // 60))
    days = left.days
    hours = (left.seconds // 3600)
    minutes = (left.seconds % 3600) // 60

    if days > 0:
        text = f"{days} дн. {hours} ч. {minutes} мин."
    elif hours > 0:
        text = f"{hours} ч. {minutes} мин."
    else:
        text = f"{minutes} мин."

    total_days_total = {"trial": TRIAL_DAYS, "plan": _plan_days()}[kind]
    remaining_days = (total_min + 1439) // 1440
    remaining_days = max(0, min(total_days_total, remaining_days))
    used_cells = total_days_total - remaining_days
    bar = "🟩" * remaining_days + "⬜" * used_cells

    ends = end_dt.strftime("%d.%m.%Y в %H:%M (UTC+5)")
    out.update(kind=kind, text=text, bar=bar, ends=ends, end_dt=end_dt)
    return out


def trial_purchase_nudge(user_id: int) -> str:
    """Мягкое напоминание о тарифе, пока триал идёт."""
    if is_admin(user_id):
        return ""
    user = get_user_by_id(user_id)
    if not user:
        return ""
    cd = trial_countdown(user)
    if not cd["active"]:
        return ""
    left_msgs = max(TRIAL_DAILY_LIMIT - int(user.get("daily_used") or 0), 0)
    if not (cd["soon"] or left_msgs <= TRIAL_NUDGE_MESSAGES):
        return ""
    today = datetime.now().strftime("%Y-%m-%d")
    if (user.get("trial_nudge_date") or "") == today:
        return ""
    with db() as conn:
        conn.execute("UPDATE users SET trial_nudge_date = ? WHERE user_id = ?", (today, user_id))
    return (
        f"⌛ Пробный период закончится **{cd['ends']}** — осталось {cd['text']}.\n"
        f"Сегодня тебе доступно ещё **{left_msgs}** сообщ.\n"
        "Оформи тариф заранее: лимиты, PRO-роли и картинки останутся с тобой. 🌸"
    )


def get_trial_status_view(user: dict) -> str:
    """Развёрнутая карточка статуса пробного тарифа по кнопке «⏳ Остаток триала»."""
    if is_admin(user["user_id"]):
        return (
            f"👑 Привет, {DEVELOPER_NAME}! У тебя владельческий доступ — "
            "пробный период для тебя не ограничен, все функции открыты."
        )
    cd = trial_countdown(user)
    lines = [f"⏳ **Пробный тариф в {BOT_NAME}**"]
    if cd["expired"]:
        lines += [
            "",
            f"Твой 7-дневный пробный период завершился {format_dt_ru(user.get('trial_until'))}.",
            "⏳ Для продолжения работы бота нужна подписка.",
            "",
            "Выбрать тариф и продолжить без пауз можно на витрине ниже.",
        ]
    elif not cd["active"]:
        lines += ["", "Пробный период уже использован — выберите тариф, чтобы продолжить."]
    else:
        lines += [
            "",
            f"⏳ Пробный тариф: осталось **{cd['text']}**",
            f"📅 Активен до **{cd['ends']}**",
            f"Шкала прогресса: {cd['bar']}",
            f"🆓 Дневной лимит: использовано **{user.get('daily_used')}** из **{TRIAL_DAILY_LIMIT}** сообщений.",
            "",
            "Когда таймер дойдёт до нуля — PRO-роли закроются, но тариф можно оформить в любой момент.",
        ]
    return "\n".join(lines)


def build_trial_attachment():
    return ButtonsPayload(buttons=[
        [
            CallbackButton(text="💎 Оформить подписку", payload="open_tariffs", intent=Intent.POSITIVE),
            CallbackButton(text="👤 Профиль", payload="open_profile"),
        ],
        [CallbackButton(text="🌸 Главное меню", payload="main_menu")],
    ]).pack()


def get_trial_status(user_id: int) -> str:
    """Карточка 7-дневного триала строго по часовому поясу Миасса (UTC+5).

    Считает остаток от trial_ends_at (X дн. Y ч. Z мин.), рисует прогресс-бар из
    7 кубиков (🟩/⬜) и показывает точную дату/время окончания в ДД.ММ.ГГГГ ЧЧ:ММ (UTC+5).
    """
    user = get_user_by_id(user_id) or {}
    if is_admin(user_id):
        return "👑 У тебя владельческий доступ — пробный период не ограничен."
    try:
        ends = user.get("trial_ends_at") or user.get("trial_until")
        end_dt = datetime.fromisoformat(ends).astimezone(MIASS_TZ)
    except (TypeError, ValueError):
        return "⏳ Пробный период: активирован."
    now = datetime.now(MIASS_TZ)
    left = end_dt - now
    if left.total_seconds() <= 0:
        return (
            "⏳ Твой 7-дневный пробный период завершён.\n"
            "Для продолжения оформите подписку на витрине ниже."
        )
    total_min = int(left.total_seconds() // 60)
    days = left.days
    hours = left.seconds // 3600
    minutes = (left.seconds % 3600) // 60
    text = f"{days} дн. {hours} ч. {minutes} мин."
    ends_str = end_dt.strftime("%d.%m.%Y в %H:%M")
    # Прогресс-бар: 7 кубиков, зелёные = оставшиеся дни.
    total_hours = total_min // 60
    remaining = max(0, min(TRIAL_DAYS, (total_hours + 23) // 24))
    bar = "🟩" * remaining + "⬜" * (TRIAL_DAYS - remaining)
    return (
        f"⏳ **Пробный тариф (7 дней бесплатно)**\n"
        f"• Осталось: **{text}**\n"
        f"• Активен до **{ends_str}** (время Миасса, UTC+5)\n"
        f"• {bar}\n"
        f"• Осталось сообщений сегодня: {max(TRIAL_DAILY_LIMIT - int(user.get('daily_used') or 0), 0)} из {TRIAL_DAILY_LIMIT}"
    )


def get_or_create_user(user_id: int, chat_id: int = 0, username: str = "", first_name: str = "") -> dict:
    now = datetime.now()
    now_iso = now.isoformat()
    today_str = now.strftime("%Y-%m-%d")
    month_str = now.strftime("%Y-%m")

    with db() as conn:
        c = conn.cursor()
        c.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        row = c.fetchone()

        is_new_user = False
        if not row:
            is_new_user = True
            trial_until = (now + timedelta(days=TRIAL_DAYS)).isoformat()
            trial_started = (now.astimezone(MIASS_TZ)).isoformat()
            trial_ends = (now.astimezone(MIASS_TZ) + timedelta(days=TRIAL_DAYS)).isoformat()
            c.execute(
                "INSERT INTO users (user_id, chat_id, username, first_name, plan, trial_until, "
                "daily_used, monthly_used, daily_reset_date, monthly_reset_month, "
                "active_mode, unlocked_modes, trial_warned, trial_expired_notified, last_active_at, created_at, "
                "trial_started_at, trial_ends_at) "
                "VALUES (?, ?, ?, ?, 'trial', ?, 0, 0, ?, ?, ?, '[]', 0, 0, ?, ?, ?, ?)",
                (user_id, chat_id or user_id, username, first_name, trial_until,
                 today_str, month_str, DEFAULT_MODE, now_iso, now_iso,
                 trial_started, trial_ends)
            )
            c.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
            row = c.fetchone()

        user = dict(row)
        updates = {"last_active_at": now_iso}
        user["_is_new_user"] = is_new_user
        user["_just_expired_trial"] = False
        user["_warn_last_day_trial"] = False

        # Бэкфил: у старых пользователей нет trial_started_at/trial_ends_at — фиксируем
        # один раз (повторный /start таймер не сбрасывает).
        if not user.get("trial_started_at") or not user.get("trial_ends_at"):
            tz_now = now.astimezone(MIASS_TZ)
            updates["trial_started_at"] = tz_now.isoformat()
            updates["trial_ends_at"] = (tz_now + timedelta(days=TRIAL_DAYS)).isoformat()

        if chat_id and user["chat_id"] != chat_id:
            updates["chat_id"] = chat_id
        if username and user["username"] != username:
            updates["username"] = username
        if first_name and user["first_name"] != first_name:
            updates["first_name"] = first_name
        if user["daily_reset_date"] != today_str:
            updates["daily_used"] = 0
            updates["daily_reset_date"] = today_str
            # Вчерашний бонус сгорает вместе с дневным лимитом.
            updates["bonus_extra"] = 0

        # Прозрачный счётчик лимитов: при смене дня восстанавливаем бесплатные
        # запросы. Купленные (paid_requests) и безлимит (is_vip_until) не сгорают.
        if user.get("last_reset_date") != today_str:
            updates["daily_free_left"] = DEFAULT_DAILY_FREE
            updates["last_reset_date"] = today_str
        if user["monthly_reset_month"] != month_str:
            updates["monthly_used"] = 0
            updates["monthly_reset_month"] = month_str

        if user["active_mode"] not in CHARACTERS:
            updates["active_mode"] = DEFAULT_MODE

        if user["plan"] in ("basic", "premium", "express") and user["plan_until"]:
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
            user.update(updates)

        return user


def get_user_by_id(user_id: int) -> dict | None:
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    return dict(row) if row else None


# === ТЕЛЕФОН ПОЛЬЗОВАТЕЛЯ (для админ-поиска и поддержки) ===
_PHONE_RE = re.compile(r"\+?\d[\d\s\-()]{5,17}\d")


def normalize_phone(raw: str) -> str:
    """Приводит номер телефона к цифровому виду без пробелов/скобок/дефисов.
    Например '8 (900) 123-45-67' -> '89001234567', '+7 900 123 45 67' -> '79001234567'."""
    digits = (raw or "").strip()
    digits = re.sub(r"[^\d]", "", digits)
    if not digits:
        return ""
    if digits.startswith("8") and len(digits) == 11:
        digits = "7" + digits[1:]
    if not digits.startswith("7") and len(digits) == 10:
        digits = "7" + digits
    return digits


def is_valid_phone(raw: str) -> bool:
    d = normalize_phone(raw)
    return len(d) >= 10 and len(d) <= 12


def set_user_phone(user_id: int, raw: str) -> tuple[bool, str]:
    """Сохраняет телефон пользователя. Возвращает (ok, сообщение)."""
    d = normalize_phone(raw)
    if not is_valid_phone(d):
        return False, "❌ Номер не похож на телефон. Пример: `8 900 123-45-67` или `+7 900 123 45 67`."
    with db() as conn:
        cur = conn.execute("UPDATE users SET phone = ? WHERE user_id = ?", (d, user_id))
        if cur.rowcount == 0:
            return False, "❌ Пользователь не найден."
    return True, f"✅ Телефон сохранён: `{d}`. Теперь владелец бота сможет найти тебя по номеру."


def find_user_by_phone(raw: str) -> list[dict] | None:
    """Ищет ВСЕХ пользователей по номеру (по точному или частичному совпадению).
    Ищет по полному номеру и по последним 10 цифрам, чтобы находить всех с 7/8.
    Возвращает список записей (может быть пустым — тогда None)."""
    d = normalize_phone(raw)
    if not d:
        return None
    if len(d) <= 9:
        # часть номера — ищем подстроку (все совпадения)
        with db() as conn:
            rows = conn.execute(
                "SELECT * FROM users WHERE phone IS NOT NULL AND phone LIKE ? LIMIT 10",
                (f"%{d}%",),
            ).fetchall()
    else:
        # полный номер — точное совпадение, либо по последним 10 цифрам (7/8 не важны)
        last10 = d[-10:]
        with db() as conn:
            rows = conn.execute(
                "SELECT * FROM users WHERE phone IS NOT NULL AND (phone = ? OR phone LIKE ?) LIMIT 10",
                (d, f"%{last10}%"),
            ).fetchall()
    out = [dict(r) for r in rows] if rows else []
    return out or None


def _extract_contact_phone(msg) -> str:
    """Достаёт номер телефона из контакт-вложения (vcf / vcf_phone), иначе ''."""
    for a in (getattr(msg, "attachments", None) or []):
        if str(getattr(a, "type", "")).lower() in ("contact", "vcf"):
            payload = getattr(a, "payload", None)
            if payload is None:
                continue
            # vcf_phone — прямой номер
            ph = getattr(payload, "vcf_phone", None) or ""
            if ph:
                return str(ph)
            # vcf_info — vCard-строку парсим через maxapi-помощник
            vcf_raw = getattr(payload, "vcf_info", None) or ""
            try:
                vcf = payload.vcf() if hasattr(payload, "vcf") else None
                if vcf and getattr(vcf, "phones", None):
                    return str(vcf.phones[0])
            except Exception:  # noqa: BLE001
                pass
            if vcf_raw:
                m = re.search(r"TEL[^:]*:\s*([+\d][\d\s\-()]*)", vcf_raw)
                if m:
                    return m.group(1).strip()
    return ""


def build_phone_request_attachment():
    """Кнопка «📱 Поделиться телефоном» (MAX запросит контакт у пользователя)."""
    try:
        from maxapi.types.attachments.buttons.request_contact import RequestContactButton
    except Exception:  # noqa: BLE001
        RequestContactButton = None
    rows = [[CallbackButton(text="⬅️ Меню", payload="main_menu")]]
    if RequestContactButton is not None:
        rows.insert(0, [RequestContactButton(text="📱 Поделиться телефоном")])
    return ButtonsPayload(buttons=rows).pack()


# === НАСТРОЙКИ (цены, флаги функций) — в БД, меняются на лету ===
def get_setting(key: str, default: str = "") -> str:
    with db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return (row["value"] if row else default) if row is not None else default


def set_setting(key: str, value: str):
    with db() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def get_bool_setting(key: str, default: bool) -> bool:
    val = get_setting(key, "1" if default else "0").strip().lower()
    return val in ("1", "true", "yes", "on")


def set_bool_setting(key: str, value: bool):
    set_setting(key, "1" if value else "0")


# === ФИЛЬТР 18+ (NSFW) — управляется из админки, состояние в таблице bot_settings ===
def is_nsfw_filter_enabled() -> bool:
    """Возвращает True, если фильтр 18+ включён (хранится в bot_settings)."""
    try:
        val = ""
        with db() as conn:
            row = conn.execute(
                "SELECT value FROM bot_settings WHERE key = 'nsfw_filter_enabled'"
            ).fetchone()
            if row:
                val = str(row["value"] or "")
        # Фолбэк на таблицу settings для обратной совместимости.
        if not val:
            val = get_setting("nsfw_filter_enabled", "1")
        return val.strip().lower() in ("1", "true", "yes", "on")
    except Exception:  # noqa: BLE001
        return True


def set_nsfw_filter_enabled(enabled: bool) -> bool:
    """Переключает фильтр 18+ в bot_settings. Возвращает новое состояние."""
    val = "1" if enabled else "0"
    with db() as conn:
        conn.execute(
            "INSERT INTO bot_settings (key, value) VALUES ('nsfw_filter_enabled', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (val,),
        )
    return enabled


# Цены тарифов из БД (константы — только значения по умолчанию при первом запуске).
def get_price_basic() -> int:
    """Алиас цены «Мини (7 дней)»: 99 ₽ по умолчанию."""
    return get_price_7d()


def get_price_premium() -> int:
    """Алиас цены «Максимум (90 дней)»: 599 ₽ по умолчанию."""
    return get_price_90d()


def get_price_express() -> int:
    """Алиас цены «Оптимальный (30 дней)»: 249 ₽ по умолчанию."""
    return get_price_30d()


def get_price_mode() -> int:
    try:
        return int(float(get_setting("price_mode", str(MODE_PRICE))))
    except (TypeError, ValueError):
        return MODE_PRICE


def get_price_7d() -> int:
    """Цена «Мини (7 дней)» из SQLite (по умолчанию 99 ₽)."""
    try:
        return int(float(get_setting("price_7d", str(PRICE_7D))))
    except (TypeError, ValueError):
        return PRICE_7D


def get_price_30d() -> int:
    """Цена «Оптимальный (30 дней)» из SQLite (по умолчанию 249 ₽)."""
    try:
        return int(float(get_setting("price_30d", str(PRICE_30D))))
    except (TypeError, ValueError):
        return PRICE_30D


def get_price_90d() -> int:
    """Цена «Максимум (90 дней)» из SQLite (по умолчанию 599 ₽)."""
    try:
        return int(float(get_setting("price_90d", str(PRICE_90D))))
    except (TypeError, ValueError):
        return PRICE_90D


def seed_default_settings():
    """Заполняет настройки значениями по умолчанию при первом создании БД."""
    defaults = {
        "price_basic": str(BASIC_PRICE),
        "price_premium": str(PREMIUM_PRICE),
        "price_express": str(EXPRESS_PRICE),
        "price_mode": str(MODE_PRICE),
        "price_7d": str(PRICE_7D),
        "price_30d": str(PRICE_30D),
        "price_90d": str(PRICE_90D),
        "flag_maintenance": "0",
        "flag_winback": "1",
        "flag_notify_payment": "1",
        "flag_notify_newuser": "0",
        "flag_antispam": "1",
        "stat_antispam": "0",
        "nsfw_filter_enabled": "1",
    }
    with db() as conn:
        for k, v in defaults.items():
            if conn.execute("SELECT 1 FROM settings WHERE key = ?", (k,)).fetchone() is None:
                conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)", (k, v))


# === УЧЁТ ИСПОЛЬЗОВАНИЯ ФУНКЦИЙ (для «Популярности») ===
USAGE_SECTIONS = (
    "text", "kandinsky", "video", "voice", "features", "templates", "promo",
    "design", "quiz", "photocard", "videocard", "reminders", "fortune",
)


def track_usage(user_id: int, section: str, delta: int = 1):
    """Увеличивает счётчик использования функции. Хранится jsonом в users.usage_stats."""
    if section not in USAGE_SECTIONS:
        section = "text"
    with db() as conn:
        row = conn.execute("SELECT usage_stats FROM users WHERE user_id = ?", (user_id,)).fetchone()
        data = {}
        if row and row["usage_stats"]:
            try:
                data = json.loads(row["usage_stats"])
            except (ValueError, TypeError):
                data = {}
        data[section] = int(data.get(section, 0)) + delta
        conn.execute("UPDATE users SET usage_stats = ? WHERE user_id = ?",
                     (json.dumps(data), user_id))


def get_usage_report() -> str:
    """Рейтинг использования функций за 7 дней и за всё время."""
    week_ago = (datetime.now() - timedelta(days=7)).isoformat()
    totals = {s: 0 for s in USAGE_SECTIONS}
    week = {s: 0 for s in USAGE_SECTIONS}
    with db() as conn:
        rows = conn.execute("SELECT usage_stats, last_active_at FROM users").fetchall()
        active_users = conn.execute(
            "SELECT COUNT(*) FROM users WHERE last_active_at >= ?", (week_ago,)
        ).fetchone()[0]
        for r in rows:
            try:
                data = json.loads(r["usage_stats"] or "{}")
            except (ValueError, TypeError):
                data = {}
            for s in USAGE_SECTIONS:
                totals[s] += int(data.get(s, 0))
            if (r["last_active_at"] or "") >= week_ago:
                for s in USAGE_SECTIONS:
                    week[s] += int(data.get(s, 0))
    names = {
        "text": "💬 Текст",
        "kandinsky": "🎨 Kandinsky",
        "video": "🎬 Видео",
        "voice": "🎤 Голос",
        "features": "✨ Фишки и роли",
        "templates": "🧩 Шаблоны",
        "promo": "🎟 Промокоды",
        "design": "🎨 Открытки/Баннеры",
        "quiz": "📚 Квиз",
        "photocard": "🖼 Фото-открытка",
        "videocard": "🎞 Видео-поздравление",
        "reminders": "⏰ Напоминания",
        "fortune": "🎯 Судьба дня",
    }
    lines = [
        "📊 **Популярность функций**",
        f"Активных за 7 дней: **{active_users}**",
        "",
        "Всего за 7 дней | за всё время:",
    ]
    for s in USAGE_SECTIONS:
        lines.append(f"• {names[s]}: **{week[s]}** | **{totals[s]}**")
    return "\n".join(lines)


def delivery_target(user: dict) -> dict:
    """В диалоге MAX recipient.chat_id отрицательный и НЕ равен user_id.

    Возвращаем kwargs для bot.send_message: сначала сохранённый chat_id,
    иначе user_id (для диалогов MAX это допустимая адресация).
    """
    chat_id = user.get("chat_id") or 0
    if chat_id:
        return {"chat_id": chat_id}
    return {"user_id": user["user_id"]}


def get_new_features_analytics() -> str:
    """Аналитика по новым фичам: дизайн, квиз, фото-открытка, видео, напоминания, судьба дня.

    Показывает запуски за 7 дней и за всё время, а также число пользователей,
    использовавших каждую фичу. Помогает понять, что нравится аудитории.
    """
    week_ago = (datetime.now() - timedelta(days=7)).isoformat()
    sections = ("design", "quiz", "photocard", "videocard", "reminders", "fortune")
    names = {
        "design": "🎨 Открытки и Баннеры",
        "quiz": "📚 Квиз по учёбе",
        "photocard": "🖼 Фото-открытка",
        "videocard": "🎞 Видео-поздравление",
        "reminders": "⏰ Напоминания",
        "fortune": "🎯 Судьба дня",
    }
    totals = {s: 0 for s in sections}
    week = {s: 0 for s in sections}
    users = {s: set() for s in sections}
    active_week = 0
    with db() as conn:
        rows = conn.execute("SELECT user_id, usage_stats, last_active_at FROM users").fetchall()
        for r in rows:
            try:
                data = json.loads(r["usage_stats"] or "{}")
            except (ValueError, TypeError):
                data = {}
            for s in sections:
                c = int(data.get(s, 0))
                totals[s] += c
                if c:
                    users[s].add(r["user_id"])
                if (r["last_active_at"] or "") >= week_ago:
                    week[s] += c
                    active_week += 1 if c else 0
    lines = [
        "📈 **Аналитика новых фич**",
        f"Активных пользователей (7 дней): **{active_week}**",
        "",
        "За 7 дней | всего | пользователей:",
    ]
    for s in sections:
        lines.append(
            f"• {names[s]}: **{week[s]}** | **{totals[s]}** | 👥 **{len(users[s])}**"
        )
    # Самый популярный инструмент
    top = max(sections, key=lambda s: totals[s]) if any(totals.values()) else None
    if top:
        lines.append(f"\n🔥 Самая популярная фича: **{names[top]}**")
    else:
        lines.append("\nПока данных нет — первые запуски появятся здесь.")
    return "\n".join(lines)


def get_limits_stats_report() -> str:
    """/stats — общая статистика пользователей и сообщений по прозрачному счётчику.

    Только для владельца (ADMIN_ID). Показывает пользователей и сообщения:
    сегодня и за всё время.
    """
    now = datetime.now()
    today_prefix = now.strftime("%Y-%m-%d")

    with db() as conn:
        total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        users_today = conn.execute(
            "SELECT COUNT(*) FROM users WHERE last_active_at LIKE ?", (f"{today_prefix}%",)
        ).fetchone()[0]

        # Всего сообщений за всё время (total_requests — кумулятивный).
        total_msg = conn.execute("SELECT COALESCE(SUM(total_requests),0) FROM users").fetchone()[0]

        # Сообщений за сегодня считаем по истории сообщений за сегодня (history.created_at).
        try:
            today_history = conn.execute(
                "SELECT COUNT(*) FROM history WHERE created_at LIKE ?", (f"{today_prefix}%",)
            ).fetchone()[0]
        except Exception:  # noqa: BLE001
            today_history = 0

        # Активность использования лимитов.
        users_with_paid = conn.execute(
            "SELECT COUNT(*) FROM users WHERE paid_requests > 0"
        ).fetchone()[0]
        paid_pool = conn.execute("SELECT COALESCE(SUM(paid_requests),0) FROM users").fetchone()[0]

    lines = [
        "📊 **Статистика /stats**",
        "",
        f"👥 Пользователей всего: **{total_users}**, активных сегодня: **{users_today}**",
        f"💬 Сообщений за всё время: **{total_msg}**",
        f"🗓 Сообщений сегодня: **{today_history}**",
        f"🎟 Запросов из пакетов на счетах: **{paid_pool}** (у {users_with_paid} чел.)",
        "",
        f"🆓 Бесплатный лимит: **{DEFAULT_DAILY_FREE}**/день на пользователя",
    ]
    return "\n".join(lines)


def get_admin_stats_report() -> str:
    """Сводка для владельца: кто заходил, сколько купили, что с пробным периодом."""
    now = datetime.now()
    today_prefix = now.strftime("%Y-%m-%d")
    week_prefix = (now - timedelta(days=6)).strftime("%Y-%m-%d")
    day_ago_iso = (now - timedelta(hours=24)).isoformat()
    soon_iso = (now + timedelta(days=3)).isoformat()

    with db() as conn:
        c = conn.cursor()

        total_users = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        new_today = c.execute(
            "SELECT COUNT(*) FROM users WHERE created_at LIKE ?", (f"{today_prefix}%",)
        ).fetchone()[0]
        new_week = c.execute(
            "SELECT COUNT(*) FROM users WHERE substr(created_at, 1, 10) >= ?", (week_prefix,)
        ).fetchone()[0]
        active_24h = c.execute(
            "SELECT COUNT(*) FROM users WHERE last_active_at >= ?", (day_ago_iso,)
        ).fetchone()[0]

        plans_map = {r["plan"]: r["cnt"] for r in c.execute(
            "SELECT plan, COUNT(*) as cnt FROM users GROUP BY plan"
        ).fetchall()}

        # Пробный период: сколько сидит, сколько вот-вот закончится, сколько ушло без покупки
        on_trial = plans_map.get("trial", 0)
        trial_ending = c.execute(
            "SELECT COUNT(*) FROM users WHERE plan = 'trial' AND trial_until IS NOT NULL "
            "AND trial_until <= ? AND trial_until > ?",
            (soon_iso, now.isoformat()),
        ).fetchone()[0]
        trial_done_free = c.execute(
            "SELECT COUNT(*) FROM users WHERE plan = 'free' AND trial_until IS NOT NULL"
        ).fetchone()[0]

        # Покупки: деньги и люди считаются по успешным платежам
        pay_row = c.execute(
            "SELECT COUNT(*), COALESCE(SUM(amount), 0), COUNT(DISTINCT user_id) "
            "FROM payments WHERE status = 'succeeded'"
        ).fetchone()
        paid_count, total_revenue, paid_users = pay_row[0], pay_row[1], pay_row[2]
        revenue_today = c.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM payments "
            "WHERE status = 'succeeded' AND created_at LIKE ?",
            (f"{today_prefix}%",),
        ).fetchone()[0]
        revenue_month = c.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM payments "
            "WHERE status = 'succeeded' AND substr(created_at, 1, 10) >= ?",
            (week_prefix,),
        ).fetchone()[0]
        sold_items = [dict(r) for r in c.execute(
            "SELECT item_type, COUNT(*) AS cnt, COALESCE(SUM(amount), 0) AS sum "
            "FROM payments WHERE status = 'succeeded' GROUP BY item_type ORDER BY sum DESC"
        ).fetchall()]
        recent_payments = [dict(r) for r in c.execute(
            "SELECT p.payment_id, p.item_type, p.amount, p.created_at, u.first_name, u.username "
            "FROM payments p LEFT JOIN users u ON u.user_id = p.user_id "
            "WHERE p.status = 'succeeded' ORDER BY p.created_at DESC LIMIT 5"
        ).fetchall()]

        payers = paid_users + plans_map.get("basic", 0) + plans_map.get("premium", 0)
        conversion = round(100 * payers / total_users, 1) if total_users else 0.0

        total_msgs = c.execute(
            "SELECT COUNT(*) FROM history WHERE role = 'user'"
        ).fetchone()[0] if _table_exists("history") else 0
        fb_total, fb_good, fb_bad = c.execute(
            "SELECT COUNT(*), "
            "COALESCE(SUM(CASE WHEN rating = 1 THEN 1 ELSE 0 END), 0), "
            "COALESCE(SUM(CASE WHEN rating = -1 THEN 1 ELSE 0 END), 0) FROM feedback"
        ).fetchone()

        recent_users = [dict(r) for r in c.execute(
            "SELECT user_id, first_name, username, plan, created_at, last_active_at "
            "FROM users ORDER BY created_at DESC LIMIT 10"
        ).fetchall()]

        # Новые метрики: баны, промокоды, авто-дожим.
        banned_count = c.execute("SELECT COUNT(*) FROM users WHERE is_banned = 1").fetchone()[0]
        promo_total = c.execute("SELECT COUNT(*) FROM promocodes").fetchone()[0]
        promo_used = c.execute("SELECT COALESCE(SUM(used_count), 0) FROM promocodes").fetchone()[0]
        winback_count = c.execute("SELECT COUNT(*) FROM users WHERE winback_sent = 1").fetchone()[0]
        antispam_count = count_antispam_triggers()

    item_names = {"basic": "⚡ Базовый", "premium": "👑 Максимум", "express": "🔥 Экспресс"}
    lines = [
        f"🔐 **Админ-панель {BOT_NAME}** — только для {DEVELOPER_NAME}",
        f"🗓 {now.strftime('%d.%m.%Y %H:%M')}",
        "",
        "🚪 **Кто заходил**",
        f"• Всего пользователей: **{total_users}**",
        f"• Зашло сегодня: **{new_today}** · за 7 дней: **{new_week}**",
        f"• Активных за 24 часа: **{active_24h}**",
        "",
        "🎁 **Пробный период**",
        f"• Сейчас на пробном: **{on_trial}**",
        f"• Заканчивается в ближайшие 3 дня: **{trial_ending}** — им стоит предложить тариф",
        f"• Пробное уже посидели и перешли на бесплатное: **{trial_done_free}**",
        "",
        "💰 **Покупки и подписчики**",
        f"• Успешных оплат: **{paid_count}**, платящих людей: **{paid_users}**",
        f"• Выручка: всего **{total_revenue} ₽**, сегодня **{revenue_today} ₽**, за 7 дней **{revenue_month} ₽**",
        f"• Конверсия из посетителей в платящих: **{conversion}%**",
    ]

    if sold_items:
        lines.append("• Что покупали:")
        for item in sold_items:
            label = item_names.get(item["item_type"], item["item_type"])
            lines.append(f"  – {label}: **{item['cnt']}** на {item['sum']} ₽")
    else:
        lines.append("• Продаж пока не было — расскажи о боте друзьям и добавь отзывы.")

    lines += ["", "📊 **Тарифы сейчас**"]
    if total_msgs:
        lines.append(f"• Сообщений в переписках: **{total_msgs}**")
    lines += [
        f"• 🎁 Пробный: **{on_trial}** · 🆓 Свободен: **{plans_map.get('free', 0)}**",
        f"• ⚡ Базовый: **{plans_map.get('basic', 0)}** · 👑 Максимум: **{plans_map.get('premium', 0)}**",
        f"• 🔥 Экспресс: **{plans_map.get('express', 0)}**",
        f"• 🚫 Заблокировано: **{banned_count}**",
        f"• Оценок ответов: **{fb_total}** (👍 {fb_good} / 👎 {fb_bad})",
        "",
        "🎟 **Промокоды, авто-дожим и защита**",
        f"• Промокодов создано: **{promo_total}**, активаций: **{promo_used}**",
        f"• Авто-дожим отправлен: **{winback_count}** польз.",
        f"• 🛡️ Срабатываний анти-спама: **{antispam_count}** ({'Вкл' if get_bool_setting('flag_antispam', True) else 'Выкл'})",
        f"• 🛡️ Фильтр 18+: **{'ВКЛ' if is_nsfw_filter_enabled() else 'ВЫКЛ'}**",
        "",
        "🧾 **Последние оплаты**",
    ]
    if not recent_payments:
        lines.append("• Пока пусто.")
    else:
        for p in recent_payments:
            who = p.get("first_name") or str(p.get("payment_id", ""))[:8]
            uname = f" (@{p['username']})" if p.get("username") else ""
            lines.append(
                f"• {who}{uname} — {item_names.get(p['item_type'], p['item_type'])} · "
                f"{p['amount']} ₽ · {format_dt_ru(p.get('created_at'))}"
            )

    lines += ["", "🚪 **Кто заходил последним**"]
    if not recent_users:
        lines.append("• Пока никто не заходил.")
    else:
        for idx, u in enumerate(recent_users, 1):
            name = u.get("first_name") or "Без имени"
            uname = f" (@{u['username']})" if u.get("username") else ""
            lines.append(
                f"{idx}. **{name}**{uname} · `{u['user_id']}` · {u['plan'].upper()} · "
                f"зашёл {format_dt_ru(u.get('created_at'))}"
            )

    return "\n".join(lines)


def _table_exists(name: str) -> bool:
    with db() as conn:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone() is not None


# === АДМИН-ИНСТРУМЕНТЫ: ПРОФИЛЬ / ПОИСК / ТАРИФЫ / CSV / СЧЁТЧИКИ / ЧИСТКА ===
_ADMIN_FONTEND = None


def format_user_line(u: dict) -> str:
    """Одна строка профиля пользователя для админа."""
    name = (u.get("first_name") or "").strip() or "Без имени"
    uname = f" (@{u['username']})" if u.get("username") else ""
    plan = (u.get("plan") or "free").upper()
    active_mode = CHARACTERS.get(u.get("active_mode"), {}).get("name", u.get("active_mode"))
    trial_line = format_dt_ru(u.get("trial_until"))
    plan_line = format_dt_ru(u.get("plan_until"))
    banned = "🚫 ЗАБАНЕН" if int(u.get("is_banned") or 0) == 1 else "✅ активен"
    phone = u.get("phone") or ""
    phone_line = f"• 📞 Телефон: `{phone}`\n" if phone else ""
    return (
        f"👤 **{name}**{uname}\n"
        f"• ID: `{u['user_id']}`\n"
        f"{phone_line}"
        f"• Тариф: **{plan}** {('(до ' + plan_line + ')') if plan_line else ''}\n"
        f"• Пробный: {trial_line or '—'}\n"
        f"• Роль: {active_mode}\n"
        f"• Сегодня: {int(u.get('daily_used') or 0)} сообщ. · за месяц: {int(u.get('monthly_used') or 0)}\n"
        f"• Открытые роли: {u.get('unlocked_modes') or '[]'}\n"
        f"• Статус: {banned}\n"
        f"• Заходил: {format_dt_ru(u.get('last_active_at'))}"
    )


def get_profile_by_id(user_id: int) -> str:
    """Профиль пользователя по ID."""
    if user_id in (0,):
        return "❌ Некорректный ID."
    u = get_user_by_id(int(user_id))
    if not u:
        return f"❌ Пользователь с ID `{user_id}` не найден."
    return format_user_line(u)


def search_users(query: str, limit: int = 10) -> str:
    """Поиск пользователя по имени, юзернейму или части ID."""
    q = (query or "").strip().lower()
    if not q:
        return "❌ Укажи имя, ник или ID для поиска."
    if q.lstrip("-").isdigit():
        u = get_user_by_id(int(q))
        if u:
            return format_user_line(u)
        return f"❌ Пользователь с ID `{q}` не найден."
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM users WHERE LOWER(first_name) LIKE ? OR LOWER(username) LIKE ? LIMIT ?",
            (f"%{q}%", f"%{q}%", limit),
        ).fetchall()]
    if not rows:
        return f"❌ По запросу «{query}» никого не найдено."
    parts = ["🔍 **Найдено пользователей:**", ""]
    for u in rows:
        name = (u.get("first_name") or "").strip() or "Без имени"
        uname = f" (@{u['username']})" if u.get("username") else ""
        parts.append(f"• ID `{u['user_id']}` — **{name}**{uname} · {u.get('plan','free').upper()}")
    parts.append("\n🔎 Чтобы открыть профиль, нажми «Профиль по ID» и введи точный ID.")
    return "\n".join(parts)


def search_users_rows(query: str, limit: int = 10) -> list[dict]:
    """Возвращает строки списка найденных пользователей (для кнопок-выбора)."""
    q = (query or "").strip().lower()
    if not q:
        return []
    if q.lstrip("-").isdigit():
        u = get_user_by_id(int(q))
        return [u] if u else []
    with db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM users WHERE LOWER(first_name) LIKE ? OR LOWER(username) LIKE ? LIMIT ?",
            (f"%{q}%", f"%{q}%", limit),
        ).fetchall()]


def build_user_actions_attachment(user_id: int):
    """Кнопки действий по конкретному пользователю (по выбранному из поиска/профиля)."""
    return ButtonsPayload(buttons=[
        [
            CallbackButton(text="✉️ Написать юзеру", payload=f"admin_act:{user_id}:msg"),
            CallbackButton(text="🚫 Разрешить роль", payload=f"admin_act:{user_id}:mode"),
        ],
        [
            CallbackButton(text="🔄 Сбросить счётчики", payload=f"admin_act:{user_id}:reset"),
            CallbackButton(text="🧹 Очистить историю", payload=f"admin_act:{user_id}:hist"),
        ],
        [
            CallbackButton(text="⬅️ Админ-панель", payload="admin_panel"),
        ],
    ]).pack()


def build_user_select_attachment(rows: list[dict]):
    """Кнопки-результаты поиска: каждая — имя/ник пользователя для выбора."""
    buttons = []
    for u in rows:
        if not u:
            continue
        name = (u.get("first_name") or "").strip() or "Без имени"
        if u.get("username"):
            label = f"{name} (@{u['username']})"
        else:
            label = f"{name} (ID {u['user_id']})"
        buttons.append([CallbackButton(text=f"👤 {label[:60]}", payload=f"admin_sel:{u['user_id']}")])
    buttons.append([CallbackButton(text="⬅️ Админ-панель", payload="admin_panel")])
    return ButtonsPayload(buttons=buttons).pack()


def get_tariffs_report() -> str:
    """Сколько пользователей на каждом тарифе + конверсия триал→оплата."""
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT plan, COUNT(*) AS cnt FROM users GROUP BY plan ORDER BY cnt DESC"
        ).fetchall()]
        total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        paid = conn.execute("SELECT COUNT(*) FROM users WHERE plan IN ('basic','premium','express')").fetchone()[0]
        paid_today = conn.execute(
            "SELECT COUNT(*) FROM payments WHERE status='succeeded' AND created_at LIKE ?",
            (datetime.now().strftime("%Y-%m-%d") + "%",),
        ).fetchone()[0]
    lines = ["📊 **Отчёт по тарифам**", f"Всего пользователей: **{total}**", ""]
    for r in rows:
        lines.append(f"• {r['plan'].upper()}: **{r['cnt']}**")
    lines.append("")
    conv = (paid / total * 100) if total else 0
    lines.append(f"💰 Оплативших подписку: **{paid}** ({conv:.1f}%)")
    lines.append(f"📅 Оплат успешно сегодня: **{paid_today}**")
    return "\n".join(lines)


def build_users_csv_bytes() -> bytes:
    """Экспортирует всех пользователей в CSV (UTF-8 BOM для Excel)."""
    import csv as _csv
    from io import StringIO
    with db() as conn:
        cur = conn.execute("SELECT * FROM users ORDER BY created_at")
        rows = [dict(r) for r in cur.fetchall()]
    buf = StringIO()
    if not rows:
        header = "user_id,chat_id,username,first_name,plan,plan_until,trial_until,active_mode,daily_used,monthly_used,created_at,last_active_at"
        buf.write(header + "\n")
    else:
        cols = list(rows[0].keys())
        w = _csv.DictWriter(buf, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def grant_mode_access(user_id: int, mode_key: str) -> str:
    """Открывает пользователю конкретную PRO-роль навсегда."""
    u = get_user_by_id(int(user_id))
    if not u:
        return "❌ Пользователь не найден."
    if mode_key not in CHARACTERS:
        return "❌ Роль не найдена."
    unlocked = json.loads(u.get("unlocked_modes") or "[]")
    if mode_key not in unlocked:
        unlocked.append(mode_key)
        with db() as conn:
            conn.execute("UPDATE users SET unlocked_modes = ? WHERE user_id = ?",
                         (json.dumps(unlocked), int(user_id)))
    return f"✅ Роль **{CHARACTERS[mode_key]['name']}** открыта для `{int(user_id)}` навсегда."


def reset_user_counters(user_id: int) -> str:
    """Обнуляет счётчики сообщений пользователя (ежедневный/месячный)."""
    with db() as conn:
        cur = conn.execute(
            "UPDATE users SET daily_used = 0, monthly_used = 0 WHERE user_id = ?", (int(user_id),)
        )
        return f"✅ Счётчики пользователя `{user_id}` сброшены." if cur.rowcount else "❌ Пользователь не найден."


def clear_user_history(user_id: int) -> str:
    """Удаляет историю диалога пользователя."""
    with db() as conn:
        cur = conn.execute("DELETE FROM history WHERE user_id = ?", (int(user_id),))
    removed = cur.rowcount
    return f"🧹 История пользователя `{user_id}` очищена (удалено {removed} сообщений)."


def get_user_history_preview(user_id: int, limit: int = 10) -> str:
    """Предпросмотр истории диалога пользователя для админа."""
    rows = get_history(int(user_id))
    if not rows:
        return f"📭 У пользователя `{user_id}` история пуста."
    lines = [f"📜 **История диалога `{user_id}`** (всего {len(rows)} записей):"]
    for r in rows[-limit:]:
        who = "👤" if r["role"] == "user" else "🤖"
        lines.append(f"{who} {r['content'][:90].replace(chr(10),' ')}")
    return "\n".join(lines)


def clear_all_history() -> str:
    """Полностью очищает историю всех пользователей."""
    with db() as conn:
        cur = conn.execute("DELETE FROM history")
    return f"🧹 История всех пользователей очищена (удалено {cur.rowcount} записей)."


def get_saccharine_filter_status() -> str:
    """Статус фильтра слащавости + список кастомных слов."""
    on = _saccharine_enabled()
    words = _custom_saccharine_words()
    wl = ", ".join(words) if words else "—"
    return (
        f"🎚 **Фильтр слащавости**: {'🟢 ВКЛ' if on else '🔴 ВЫКЛ'}\n"
        f"Дополнительные слова в чёрном списке:\n`{wl}`\n\n"
        "Можно вкл/выкл фильтр, просмотреть историю, очистить её или добавить слово."
    )


def add_saccharine_word(word: str) -> str:
    """Добавляет слово в чёрный список фильтра слащавости."""
    w = (word or "").strip().lower()
    if not w:
        return "❌ Пустое слово."
    if w in _saccharine_markers():
        return f"⚠️ Слово «{w}» уже в списке."
    current = [x for x in _custom_saccharine_words()]
    current.append(w)
    set_setting("saccharine_custom", ", ".join(current))
    return f"✅ Слово «{w}» добавлено в чёрный список слащавости."


def remove_saccharine_word(word: str) -> str:
    """Удаляет пользовательское слово из чёрного списка."""
    w = (word or "").strip().lower()
    current = _custom_saccharine_words()
    if w not in current:
        return f"❌ «{w}» нет в дополнительном списке."
    current = [x for x in current if x != w]
    set_setting("saccharine_custom", ", ".join(current))
    return f"✅ Слово «{w}» убрано из дополнительного списка."


def build_sac_filter_attachment():
    """Кнопки управления фильтром слащавости."""
    on = _saccharine_enabled()
    return ButtonsPayload(buttons=[
        [
            CallbackButton(text=f"{'🟢 Фильтр ВКЛ' if on else '🔴 Фильтр ВЫКЛ'}", payload="admin_sac_toggle"),
        ],
        [
            CallbackButton(text="➕ Добавить слово", payload="admin_sac_add"),
            CallbackButton(text="➖ Убрать слово", payload="admin_sac_rm"),
        ],
        [
            CallbackButton(text="⬅️ Админ-панель", payload="admin_panel"),
        ],
    ]).pack()


def purge_inactive_users(days: int = 90) -> tuple[int, int]:
    """Удаляет неактивных пользователей (нет оплат и не было активности N дней).
    Возвращает (удалено_истории, удалено_пользователей)."""
    threshold = (datetime.now() - timedelta(days=max(7, days))).isoformat()
    with db() as conn:
        inactive = [dict(r) for r in conn.execute(
            "SELECT user_id FROM users WHERE user_id <> ? AND last_active_at < ? "
            "AND plan NOT IN ('basic','premium','express') AND created_at < ?",
            (ADMIN_ID, threshold, threshold),
        ).fetchall()]
        ids = [r["user_id"] for r in inactive]
        if not ids:
            return 0, 0
        ph = ",".join("?" * len(ids))
        conn.execute(f"DELETE FROM history WHERE user_id IN ({ph})", ids)
        h_del = conn.execute("SELECT changes()").fetchone()[0]
        cur = conn.execute(f"DELETE FROM users WHERE user_id IN ({ph})", ids)
        return h_del, cur.rowcount


def get_active_reminders(limit: int = 20) -> str:
    """Список активных (pending) напоминаний всех пользователей."""
    with db() as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(
            "SELECT r.id, r.user_id, r.text, r.remind_at, u.first_name, u.username "
            "FROM reminders r LEFT JOIN users u ON u.user_id = r.user_id "
            "WHERE r.status='pending' ORDER BY r.remind_at ASC LIMIT ?", (limit,)
        ).fetchall()]
    if not rows:
        return "📨 Активных напоминаний пока нет."
    lines = ["📨 **Активные напоминания**", ""]
    for r in rows:
        name = (r.get("first_name") or "").strip() or "Аноним"
        at = format_dt_ru(r.get("remind_at"))
        lines.append(f"• `{r['id']}` | {name} (ID {r['user_id']}) | на {at}\n  📌 {r['text']}")
    lines.append("\nЧтобы снять напоминание, удали его из БД или дождись отправки.")
    return "\n".join(lines)


# Переключатели фич (вкл/выкл через bot_settings, меняются на лету).
_FEATURE_TOGGLE_KEYS = {
    "design": ("feature_design", "🎨 Открытки и Баннеры"),
    "tts": ("feature_tts", "🎙 Озвучить текст"),
    "quiz": ("feature_quiz", "📚 Квиз по учёбе"),
    "photocard": ("feature_photocard", "🖼 Фото-открытка"),
    "videocard": ("feature_videocard", "🎞 Видео-поздравление"),
    "reminders": ("feature_reminders", "⏰ Напоминания"),
    "fortune": ("feature_fortune", "🎯 Судьба дня"),
    "doc": ("feature_doc", "📄 Документ Word"),
}


def feature_enabled(key: str) -> bool:
    skey = _FEATURE_TOGGLE_KEYS.get(key, (key, key))[0]
    return get_bool_setting(skey, True)


def _feature_toggle_status() -> str:
    lines = ["🎚 **Переключатели фич**", "Вкл/выкл функции одним нажатием:", ""]
    for key, (skey, label) in _FEATURE_TOGGLE_KEYS.items():
        on = get_bool_setting(skey, True)
        lines.append(f"{'🟢' if on else '🔴'} {label}: {'ВКЛ' if on else 'ВЫКЛ'}  ·  «{skey}»")
    lines.append("\nНажми кнопку фичи, чтобы переключить состояние.")
    return "\n".join(lines)


def _toggle_feature(key: str) -> str:
    skey, label = _FEATURE_TOGGLE_KEYS.get(key, (key, key))
    now = get_bool_setting(skey, True)
    set_bool_setting(skey, not now)
    return f"🎚 **{label}** теперь {'ВЫКЛЮЧЕН' if now else 'ВКЛЮЧЕН'}"


def build_admin_panel_attachment(user_id: int = 0):
    """Панель владельца: ровно 12 главных кнопок (6 рядов по 2). Только для ADMIN_ID.

    Каждая кнопка ведёт на свой обработчик, все защищены проверкой
    `if not is_admin(user_id): return`. По 2 кнопки в ряд.
    """
    if not is_admin(user_id):
        return ButtonsPayload(buttons=[
            [CallbackButton(text="🌸 Главное меню", payload="main_menu")],
        ]).pack()
    antispam_state = "Вкл" if get_bool_setting("flag_antispam", True) else "Выкл"
    nsfw_state = "ВКЛ ✅" if is_nsfw_filter_enabled() else "ВЫКЛ ❌"
    rows = [
        [
            CallbackButton(text="🚪 Кто заходил", payload="admin_visits"),
            CallbackButton(text="💰 Продажи", payload="admin_sales"),
        ],
        [
            CallbackButton(text="🎁 Выдать подписку", payload="admin_grant_menu"),
            CallbackButton(text="🚫 Бан / Разбан", payload="admin_ban_menu", intent=Intent.NEGATIVE),
        ],
        [
            CallbackButton(text="🎟 Создать промокод", payload="admin_promo"),
            CallbackButton(text="🗑️ Удалить промокод", payload="admin_promo_delete"),
        ],
        [
            CallbackButton(text="💰 Управление ценами", payload="admin_prices"),
            CallbackButton(text="📢 Умная рассылка", payload="admin_broadcast"),
        ],
        [
            CallbackButton(text=f"🛡️ Фильтр 18+: {nsfw_state}", payload="admin_nsfw_toggle"),
            CallbackButton(text=f"🛡️ Анти-спам: {antispam_state}", payload="admin_antispam", intent=Intent.POSITIVE if antispam_state == "Вкл" else Intent.NEGATIVE),
        ],
        [
            CallbackButton(text="💾 Скачать бэкап БД", payload="admin_backup"),
            CallbackButton(text="🔧 Режим техработ", payload="admin_maint"),
        ],
    ]
    return ButtonsPayload(buttons=rows).pack()


def get_prices_manage_text() -> str:
    lines = [
        "💰 **Управление ценами**",
        "Текущие цены (₽):",
        f"• ⚡ Мини (7 дней): **{get_price_7d()}**",
        f"• 🔥 Оптимальный (30 дней): **{get_price_30d()}**",
        f"• 👑 Максимум (90 дней): **{get_price_90d()}**",
        "",
        "Нажми кнопку тарифа, затем введи новую цену числом.",
    ]
    return "\n".join(lines)


def build_prices_attachment():
    return ButtonsPayload(buttons=[
        [
            CallbackButton(text="✏️ Цена 7 дней", payload="admin_price_ask:7d"),
            CallbackButton(text="✏️ Цена 30 дней", payload="admin_price_ask:30d"),
        ],
        [
            CallbackButton(text="✏️ Цена 90 дней", payload="admin_price_ask:90d"),
            CallbackButton(text="🔙 Назад в админку", payload="back_admin"),
        ],
    ]).pack()


def build_notif_attachment():
    return ButtonsPayload(buttons=[
        [CallbackButton(text="🔔 Покупки (вкл/выкл)", payload="admin_notif_toggle_payment")],
        [CallbackButton(text="👤 Новые пользователи (вкл/выкл)", payload="admin_notif_toggle_newuser")],
        [CallbackButton(text="⬅️ Админ-панель", payload="admin_stats")],
    ]).pack()


def build_broadcast_segment_attachment():
    return ButtonsPayload(buttons=[
        [CallbackButton(text="🗣 Всем пользователям", payload="admin_broadcast_all")],
        [CallbackButton(text="⏳ Закончился триал / нет подписки", payload="admin_broadcast_expired")],
        [CallbackButton(text="⬅️ Админ-панель", payload="admin_stats")],
    ]).pack()


def build_ban_confirm_attachment(target_id: int):
    return ButtonsPayload(buttons=[
        [
            CallbackButton(text="🚫 Да, заблокировать", payload=f"admin_ban_dynamic:{target_id}", intent=Intent.NEGATIVE),
            CallbackButton(text="✅ Разблокировать", payload=f"admin_unban_dynamic:{target_id}"),
        ],
        [CallbackButton(text="⬅️ Админ-панель", payload="admin_stats")],
    ]).pack()


def build_ban_menu_attachment():
    """Клавиатура режима «🚫 Бан / Разбан»: ввод ника/ID + кнопка назад."""
    return ButtonsPayload(buttons=[
        [CallbackButton(text="⬅️ Назад в админку", payload="back_admin")],
    ]).pack()


def build_grant_days_attachment(target_id: int):
    return ButtonsPayload(buttons=[
        [CallbackButton(text="➕ 3 дня", payload=f"admin_grant_days:{target_id}:3")],
        [CallbackButton(text="➕ 7 дней", payload=f"admin_grant_days:{target_id}:7")],
        [CallbackButton(text="➕ 30 дней", payload=f"admin_grant_days:{target_id}:30")],
        [CallbackButton(text="♾ Безлимит", payload=f"admin_grant_days:{target_id}:0")],
        [CallbackButton(text="🔁 Сбросить триал (7 дн.)", payload=f"admin_grant_trial:{target_id}")],
        [CallbackButton(text="⬅️ Админ-панель", payload="admin_stats")],
    ]).pack()


def build_broadcast_confirm_attachment():
    return ButtonsPayload(buttons=[
        [
            CallbackButton(text="✅ Отправить", payload="admin_proceed_broadcast", intent=Intent.POSITIVE),
            CallbackButton(text="🚫 Отменить", payload="admin_broadcast_cancel"),
        ],
        [CallbackButton(text="⬅️ Админ-панель", payload="admin_stats")],
    ]).pack()


def broadcast_targets(segment: str = "all") -> list[dict]:
    """Список получателей для рассылки."""
    with db() as conn:
        if segment == "expired":
            rows = [dict(r) for r in conn.execute(
                "SELECT user_id, chat_id, plan, trial_until, plan_until FROM users "
                "WHERE user_id <> ? AND plan NOT IN ('premium', 'express', 'basic', 'trial')",
                (ADMIN_ID,),
            ).fetchall()]
        else:
            rows = [dict(r) for r in conn.execute(
                "SELECT user_id, chat_id FROM users WHERE user_id <> ?", (ADMIN_ID,)
            ).fetchall()]
    out = []
    for r in rows:
        if r.get("chat_id"):
            out.append({"chat_id": r["chat_id"]})
        else:
            out.append({"user_id": r["user_id"]})
    return out


async def broadcast_segment_message(segment: str, message: str) -> tuple[int, int, int]:
    """Рассылка по сегменту. Короткая пауза 0.05 с, чтобы не упереться в лимиты MAX."""
    targets = broadcast_targets(segment)
    sent = 0
    failed = 0
    for t in targets:
        try:
            await bot.send_message(text=message[:3800], notify=False, **t)
            sent += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("Рассылка не доставлена: %s", exc)
            failed += 1
        await asyncio.sleep(0.05)
    skipped = max(0, len(targets) - sent - failed)
    return sent, skipped, failed


def get_admin_visits_report(limit: int = 10) -> str:
    """Кто заходил: свежие посетители с датой входа и последней активностью."""
    now = datetime.now()
    today_prefix = now.strftime("%Y-%m-%d")
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT user_id, first_name, username, plan, created_at, last_active_at, "
            "daily_used, ref_by FROM users ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()]
        new_today = conn.execute(
            "SELECT COUNT(*) FROM users WHERE created_at LIKE ?", (f"{today_prefix}%",)
        ).fetchone()[0]
        active_today = conn.execute(
            "SELECT COUNT(*) FROM users WHERE last_active_at LIKE ?", (f"{today_prefix}%",)
        ).fetchone()[0]

    lines = [
        "🚪 **Кто заходил в бот**",
        f"• Сегодня зашло: **{new_today}** · открывали бот сегодня: **{active_today}**",
        "",
    ]
    if not rows:
        lines.append("• Пока никто не заходил.")
    for idx, u in enumerate(rows, 1):
        name = u.get("first_name") or "Без имени"
        uname = f" (@{u['username']})" if u.get("username") else ""
        ref = " · 👥 по ссылке" if u.get("ref_by") else ""
        lines.append(
            f"{idx}. **{name}**{uname} · `{u['user_id']}` · {u['plan'].upper()} · "
            f"всего сообщений: {u.get('daily_used') or 0}{ref}\n"
            f"   зашёл {format_dt_ru(u.get('created_at'))} · "
            f"последний визит {format_dt_ru(u.get('last_active_at'))}"
        )
    return "\n".join(lines)


def get_admin_sales_report(limit: int = 15) -> str:
    """Продажи подробно: суммы, позиции и последние платежи со статусами."""
    with db() as conn:
        total_row = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(amount), 0), COUNT(DISTINCT user_id) "
            "FROM payments WHERE status = 'succeeded'"
        ).fetchone()
        pending = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM payments WHERE status = 'pending'"
        ).fetchone()
        items = [dict(r) for r in conn.execute(
            "SELECT item_type, COUNT(*) AS cnt, COALESCE(SUM(amount), 0) AS sum "
            "FROM payments WHERE status = 'succeeded' GROUP BY item_type ORDER BY sum DESC"
        ).fetchall()]
        recent = [dict(r) for r in conn.execute(
            "SELECT p.payment_id, p.user_id, p.item_type, p.amount, p.status, p.created_at, "
            "u.first_name, u.username FROM payments p LEFT JOIN users u ON u.user_id = p.user_id "
            "ORDER BY p.created_at DESC LIMIT ?", (limit,)
        ).fetchall()]

    paid_count, revenue, payers = total_row[0], total_row[1], total_row[2]
    avg = round(revenue / paid_count, 2) if paid_count else 0
    lines = [
        "💰 **Продажи и подписки**",
        f"• Успешных оплат: **{paid_count}** на **{revenue} ₽**",
        f"• Платящих людей: **{payers}** · средний чек: **{avg} ₽**",
        f"• Счетов создано, но не оплачено: **{pending[0]}** на {pending[1]} ₽",
        "",
        "📦 **По позициям**",
    ]
    if not items:
        lines.append("• Продаж ещё не было.")
    for item in items:
        lines.append(f"• {item['item_type']}: **{item['cnt']}** шт. на {item['sum']} ₽")

    lines += ["", "🧾 **Последние счета**"]
    if not recent:
        lines.append("• Счетов пока нет.")
    mark = {"succeeded": "✅", "pending": "⏳", "canceled": "❌"}
    for p in recent:
        who = p.get("first_name") or f"`{p['user_id']}`"
        uname = f" (@{p['username']})" if p.get("username") else ""
        lines.append(
            f"{mark.get(p['status'], '❔')} {who}{uname} · {p['item_type']} · {p['amount']} ₽ · "
            f"{format_dt_ru(p.get('created_at'))}"
        )
    return "\n".join(lines)


# === НОВЫЕ АДМИН-ИНСТРУМЕНТЫ: ВЫРУЧКА / СВОДКА / РЕФАНДЫ / ЛИМИТЫ / ДНИ РОЖДЕНИЯ ===
def get_revenue_report(days: int | None = None) -> str:
    """Выручка по дням: за 7 или 30 дней + средний чек. days=None — за всё время."""
    base = datetime.now()
    if days:
        since = (base - timedelta(days=days)).strftime("%Y-%m-%d")
        since_iso = (base - timedelta(days=days)).isoformat()
        label = f"за {days} дн."
    else:
        since = "0000-00-00"
        since_iso = "0000-00-00"
        label = "за всё время"
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT substr(created_at, 1, 10) AS day, COUNT(*) AS cnt, COALESCE(SUM(amount),0) AS rev "
            "FROM payments WHERE status = 'succeeded' AND created_at >= ? "
            "GROUP BY day ORDER BY day ASC", (since_iso,)
        ).fetchall()]
        total_row = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(amount),0) FROM payments "
            "WHERE status='succeeded' AND created_at >= ?", (since_iso,)
        ).fetchone()
    paid, revenue = total_row[0], total_row[1]
    avg = round(revenue / paid, 2) if paid else 0
    lines = [f"💰 **Выручка {label}**", f"• Оплат: **{paid}** · сумма: **{revenue} ₽**", f"• Средний чек: **{avg} ₽**", "", "📅 **По дням:**"]
    week_map = {1: "Пн", 2: "Вт", 3: "Ср", 4: "Чт", 5: "Пт", 6: "Сб", 7: "Вс"}
    if not rows:
        lines.append("• Продаж за период не было.")
    for r in rows:
        d = r["day"]
        try:
            dt = datetime.fromisoformat(d)
            wd = week_map.get(dt.isoweekday(), "")
        except Exception:
            wd = ""
        lines.append(f"• {d} ({wd}): **{r['rev']} ₽** · {r['cnt']} оплат")
    return "\n".join(lines)


def get_today_report() -> str:
    """Утренняя сводка за сегодня: новые/активные/оплаты/выручка."""
    today = datetime.now().strftime("%Y-%m-%d")
    day_iso = datetime.now().strftime("%Y-%m-%d")
    with db() as conn:
        new_today = conn.execute("SELECT COUNT(*) FROM users WHERE created_at LIKE ?", (f"{today}%",)).fetchone()[0]
        active24 = conn.execute("SELECT COUNT(*) FROM users WHERE last_active_at >= ?",
                                ((datetime.now() - timedelta(hours=24)).isoformat(),)).fetchone()[0]
        paid_today = conn.execute("SELECT COUNT(*), COALESCE(SUM(amount),0) FROM payments "
                                  "WHERE status='succeeded' AND created_at LIKE ?", (f"{day_iso}%",)).fetchone()
        total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        refunds_pending = conn.execute("SELECT COUNT(*) FROM refunds WHERE status='pending'").fetchone()[0]
    return (
        f"📅 **Сводка за сегодня ({today})**\n"
        f"• Новых пользователей: **{new_today}**\n"
        f"• Активных за 24 ч: **{active24}**\n"
        f"• Всего пользователей: **{total_users}**\n"
        f"• Оплат сегодня: **{paid_today[0]}** на **{paid_today[1]} ₽**\n"
        f"• Ожидают возврата: **{refunds_pending}**\n"
        "Выбери действие в панели 👇"
    )


def get_pending_refunds(limit: int = 15) -> str:
    """Список заявок на возврат со статусом pending."""
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT r.*, u.first_name, u.username FROM refunds r "
            "LEFT JOIN users u ON u.user_id = r.user_id "
            "WHERE r.status='pending' ORDER BY r.requested_at ASC LIMIT ?", (limit,)
        ).fetchall()]
    if not rows:
        return "🔄 Заявок на возврат нет — всё чисто!"
    lines = ["🔄 **Заявки на возврат (ожидают решения)**", ""]
    for r in rows:
        who = (r.get("first_name") or f"ID {r['user_id']}").strip()
        uname = f" (@{r['username']})" if r.get("username") else ""
        lines.append(f"#{r['id']} · {who}{uname} · {r['amount']} ₽ · «{r.get('reason','')[:40]}»")
        lines.append(f"   [{format_dt_ru(r.get('requested_at'))}] — жми: ✅ Подтвердить / ❌ Отклонить")
    lines.append("\nНажми «решить» под нужной заявкой.")
    return "\n".join(lines)


def build_refunds_actions_attachment(rows: list[dict]):
    buttons = []
    for r in rows:
        buttons.append([
            CallbackButton(text=f"✅ #{r['id']} подтвердить", payload=f"refund_ok:{r['id']}"),
            CallbackButton(text=f"❌ #{r['id']} отклонить", payload=f"refund_no:{r['id']}"),
        ])
    buttons.append([CallbackButton(text="⬅️ Админ-панель", payload="admin_panel")])
    return ButtonsPayload(buttons=buttons).pack()


def get_pending_refund_rows(limit: int = 8) -> list[dict]:
    with db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM refunds WHERE status='pending' ORDER BY requested_at ASC LIMIT ?", (limit,)
        ).fetchall()]


def set_personal_limit(user_id: int, limit: int) -> str:
    """Задаёт персональный лимит сообщений пользователю (0 = системный)."""
    with db() as conn:
        cur = conn.execute("UPDATE users SET personal_limit = ? WHERE user_id = ?", (max(0, limit), int(user_id)))
        if cur.rowcount == 0:
            return "❌ Пользователь не найден."
    return f"✅ Персональный лимит для `{user_id}`: **{max(0,limit)}** сообщ./период."


# --- Дни рождения ---
def set_birthday(user_id: int, raw: str) -> str:
    """Сохраняет день рождения (формат MM-DD или DD.MM). Пользовательская команда."""
    raw = (raw or "").strip()
    m = re.match(r"(\d{1,2})\.(\d{1,2})", raw)
    if m:
        dd, mm = int(m.group(1)), int(m.group(2))
    elif re.match(r"\d{1,2}-\d{1,2}", raw):
        mm, dd = raw.split("-", 1)[0], raw.split("-", 1)[1]
        mm, dd = int(mm), int(dd)
    else:
        return "❌ Формат: `ММ-ДД` или `ДД.ММ`, например `05-20` или `20.05`."
    if dd < 1 or dd > 31 or mm < 1 or mm > 12:
        return "❌ Неверная дата. Проверь день и месяц."
    bday = f"{int(mm):02d}-{int(dd):02d}"
    with db() as conn:
        conn.execute("UPDATE users SET birthday = ? WHERE user_id = ?", (bday, user_id))
    return f"✅ День рождения сохранён: **{int(dd):02d}.{int(mm):02d}**! В этот день я обязательно поздравлю тебя 🎂"


def check_user_access(user: dict) -> tuple[bool, str]:
    if is_admin(user["user_id"]):
        return True, ""

    # Персональный лимит (задан админом) имеет приоритет над системным.
    personal = int(user.get("personal_limit") or 0)
    if personal > 0:
        used = int(user.get("monthly_used") or 0)
        if used < personal:
            return True, ""
        return False, f"⏳ Персональный лимит сообщений ({personal}) исчерпан. Обратитесь к владельцу бота."

    if int(user.get("is_banned") or 0) == 1:
        return False, "banned"

    plan = user["plan"]
    mode_key = user["active_mode"]
    char_info = CHARACTERS.get(mode_key, CHARACTERS[DEFAULT_MODE])
    unlocked_modes = json.loads(user.get("unlocked_modes") or "[]")

    has_pro_access = plan in ("trial", "premium", "express") or (mode_key in unlocked_modes)

    if char_info["is_pro"] and not has_pro_access:
        expired_note = (
            f" (пробный период закончился {format_dt_ru(user.get('trial_until'))})"
            if user.get("trial_until") else ""
        )
        return False, (
            f"🔒 Роль «{char_info['name']}» относится к PRO-категории{expired_note}.\n"
            f"Вы можете открыть её навсегда за {get_price_mode()} ₽ или оформить тариф **Premium** на витрине ниже!"
        )

    if plan == "premium":
        return True, ""
    if plan == "express":
        return True, ""

    extra = extra_quota(user)

    if plan == "basic":
        if user["monthly_used"] < BASIC_MONTHLY_LIMIT or extra > 0:
            return True, ""
        return False, f"⏳ Месячный лимит тарифа Базовый ({BASIC_MONTHLY_LIMIT} сообщ.) исчерпан. Выберите тариф на витрине ниже:"
    if plan == "trial":
        if user["daily_used"] < TRIAL_DAILY_LIMIT or extra > 0:
            return True, ""
        return False, (
            f"⏳ Дневной лимит пробного периода ({TRIAL_DAILY_LIMIT} сообщ.) на сегодня исчерпан.\n"
            f"Ваш пробный период {get_trial_status_text(user)}. Выберите тариф на витрине ниже:"
        )

    # После окончания триала бесплатного режима больше НЕТ: нужен платный тариф.
    return False, (
        "⏳ Ваш 7-дневный пробный период закончился. Чтобы продолжить пользоваться "
        "ботом без ограничений, оформите подписку от 99 ₽ — подойдёт и быстрый "
        "мини-тариф «🔥 Экспресс» на 3 дня. Выберите тариф на витрине ниже 👇"
    )


def quota_rule(plan: str) -> tuple[str, int] | None:
    """Правило лимита для плана. Вычисляется на ходу, чтобы значения всегда
    брались из актуальных констант, а не из снимка на момент импорта."""
    if plan == "basic":
        return "monthly_used", BASIC_MONTHLY_LIMIT
    if plan == "trial":
        return "daily_used", TRIAL_DAILY_LIMIT
    if plan == "free":
        return "daily_used", FREE_AFTER_TRIAL_LIMIT
    return None


# === ПРОЗРАЧНЫЙ СЧЁТЧИК ЛИМИТОВ ===
def is_vip(user: dict) -> bool:
    """Безлимит для запроса: владелец или активная платная подписка.

    Владелец (is_admin) неограничен всегда и НИКОГДА не списывает средства.
    Активные премиум/экспресс-подписки и купленный безлимит (is_vip_until)
    тоже дают безлимит.
    """
    if is_admin(user.get("user_id")):
        return True
    if user.get("plan") in ("premium", "express"):
        return True
    vip_until = user.get("is_vip_until")
    if vip_until:
        try:
            if datetime.fromisoformat(vip_until) >= datetime.now():
                return True
        except (TypeError, ValueError):
            pass
    return False


def reserve_free_message(user: dict) -> str:
    """Атомарно списывает 1 запрос у обычного пользователя.

    Порядок списания (в одной транзакции с защитой от гонок):
      1) daily_free_left  (+1 суммарный счётчик)  → "free"
      2) paid_requests                            → "paid"
      3) чек безлимита                            → "vip"
    Если ничего не осталось — возвращает "" (отказ/блокировка).

    При смене дня автоматически восстанавливает daily_free_left = 15.
    """
    user_id = user["user_id"]
    today = datetime.now().strftime("%Y-%m-%d")

    if is_vip(user):
        with db() as conn:
            conn.execute(
                "UPDATE users SET total_requests = total_requests + 1 WHERE user_id = ?",
                (user_id,),
            )
        return "vip"

    with db() as conn:
        # Атомарный сброс дня (только если день сменился).
        conn.execute(
            "UPDATE users SET daily_free_left = ?, last_reset_date = ? "
            "WHERE user_id = ? AND (last_reset_date IS NULL OR last_reset_date != ?)",
            (DEFAULT_DAILY_FREE, today, user_id, today),
        )
        # 1) Бесплатные на сегодня.
        cur = conn.execute(
            "UPDATE users SET daily_free_left = daily_free_left - 1, "
            "total_requests = total_requests + 1 "
            "WHERE user_id = ? AND daily_free_left > 0",
            (user_id,),
        )
        if cur.rowcount == 1:
            return "free"
        # 2) Купленные запросы (не сгорают).
        cur = conn.execute(
            "UPDATE users SET paid_requests = paid_requests - 1, "
            "total_requests = total_requests + 1 "
            "WHERE user_id = ? AND paid_requests > 0",
            (user_id,),
        )
        if cur.rowcount == 1:
            return "paid"
    return ""


def refund_free_message(user_id: int, source: str):
    """Возвращает списанный запрос, если ответ не был дан (сбой модели)."""
    field = {"free": "daily_free_left", "paid": "paid_requests"}.get(source)
    if not field:
        return
    with db() as conn:
        conn.execute(
            f"UPDATE users SET {field} = {field} + 1 WHERE user_id = ?", (user_id,)
        )


def reserve_message(user: dict) -> str:
    """Атомарно списывает сообщение ДО запроса к модели.

    Условие в UPDATE закрывает гонку: два параллельных сообщения не смогут
    оба пройти проверку лимита, как при отдельном SELECT + UPDATE.

    Возвращает источник списания: "unlimited", "base", "bonus", "ref" или ""
    (отказ). Пустая строка ложна, поэтому старые проверки `if not ...`
    продолжают работать без изменений.
    """
    user_id = user["user_id"]
    if is_admin(user_id) or user["plan"] in ("premium", "express"):
        with db() as conn:
            conn.execute(
                "UPDATE users SET daily_used = daily_used + 1, monthly_used = monthly_used + 1 "
                "WHERE user_id = ?", (user_id,)
            )
        return "unlimited"

    rule = quota_rule(user["plan"])
    if not rule:
        return "unlimited"
    field, limit = rule
    counters = "daily_used = daily_used + 1, monthly_used = monthly_used + 1"
    with db() as conn:
        cur = conn.execute(
            f"UPDATE users SET {counters} WHERE user_id = ? AND {field} < ?",
            (user_id, limit)
        )
        if cur.rowcount == 1:
            return "base"
        # Основной лимит выбран — расходуем бонус за вход, затем реферальный.
        cur = conn.execute(
            f"UPDATE users SET bonus_extra = bonus_extra - 1, {counters} "
            "WHERE user_id = ? AND bonus_extra > 0",
            (user_id,),
        )
        if cur.rowcount == 1:
            return "bonus"
        cur = conn.execute(
            f"UPDATE users SET ref_extra = ref_extra - 1, {counters} "
            "WHERE user_id = ? AND ref_extra > 0",
            (user_id,),
        )
        if cur.rowcount == 1:
            return "ref"
    return ""


def refund_message(user_id: int, source: str = "base"):
    """Возвращает списанное сообщение, если модель так и не ответила."""
    counters = ("daily_used = MAX(daily_used - 1, 0), "
                "monthly_used = MAX(monthly_used - 1, 0)")
    column = {"bonus": "bonus_extra", "ref": "ref_extra"}.get(source)
    if column:
        with db() as conn:
            conn.execute(
                f"UPDATE users SET {column} = {column} + 1, {counters} WHERE user_id = ?",
                (user_id,),
            )
        return
    with db() as conn:
        conn.execute(f"UPDATE users SET {counters} WHERE user_id = ?", (user_id,))


# === БОНУС ЗА ВХОД И РЕФЕРАЛЫ ===
def extra_quota(user: dict) -> int:
    """Сколько сообщений сверх лимита есть у пользователя в запасе."""
    return int(user.get("bonus_extra") or 0) + int(user.get("ref_extra") or 0)


def daily_bonus_status(user: dict) -> tuple[bool, int, int]:
    """(доступен сегодня, серия, сколько добавится)."""
    today = datetime.now().strftime("%Y-%m-%d")
    streak = int(user.get("bonus_streak") or 0)
    if user.get("bonus_date") == today:
        return False, streak, 0
    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    # Серия продолжается, если вчерашний бонус взят вчера, а не тремя днями ранее.
    next_streak = streak + 1 if user.get("bonus_date") == yesterday else 1
    amount = min(BONUS_BASE_MESSAGES + BONUS_STREAK_STEP * (next_streak - 1), BONUS_MAX_MESSAGES)
    return True, next_streak, amount


def claim_daily_bonus(user_id: int) -> tuple[int, int] | None:
    """Атомарно выдаёт бонус. None, если сегодня бонус уже забран.

    Условие `bonus_date <> today` в UPDATE не даёт выдать бонус дважды, если
    пользователь нажал кнопку два раза одновременно.
    """
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    with db() as conn:
        row = conn.execute("SELECT bonus_date, bonus_streak FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if not row or row["bonus_date"] == today:
            return None
        next_streak = (int(row["bonus_streak"] or 0) + 1) if row["bonus_date"] == yesterday else 1
        amount = min(BONUS_BASE_MESSAGES + BONUS_STREAK_STEP * (next_streak - 1), BONUS_MAX_MESSAGES)
        cur = conn.execute(
            "UPDATE users SET bonus_date = ?, bonus_streak = ?, "
            "bonus_extra = MAX(COALESCE(bonus_extra, 0), 0) + ? "
            "WHERE user_id = ? AND COALESCE(bonus_date, '') <> ?",
            (today, next_streak, amount, user_id, today),
        )
        if cur.rowcount != 1:
            return None
    return next_streak, amount


def set_ui_state(user_id: int, state: dict | None):
    """Сохраняет состояние многошагового диалога пользователя."""
    with db() as conn:
        conn.execute(
            "UPDATE users SET ui_state = ? WHERE user_id = ?",
            (json.dumps(state) if state else None, user_id),
        )


def get_ui_state(user_id: int) -> dict:
    with db() as conn:
        row = conn.execute("SELECT ui_state FROM users WHERE user_id = ?", (user_id,)).fetchone()
    raw = row["ui_state"] if row else None
    if not raw:
        return {}
    try:
        out = json.loads(raw)
        return out if isinstance(out, dict) else {}
    except (ValueError, TypeError):
        return {}


def remember_last_reply(user_id: int, content: str):
    """Сохраняет текст последнего ответа для кнопок «Короче»/«Проще»."""
    content = (content or "").strip()[:3000]
    with db() as conn:
        conn.execute(
            "UPDATE users SET last_reply = ?, has_last_reply = ? WHERE user_id = ?",
            (content if content else None, 1 if content else 0, user_id),
        )


def get_last_reply(user_id: int) -> str:
    with db() as conn:
        row = conn.execute("SELECT last_reply FROM users WHERE user_id = ?", (user_id,)).fetchone()
    return (row["last_reply"] or "") if row else ""


def clear_last_reply(user_id: int):
    with db() as conn:
        conn.execute(
            "UPDATE users SET last_reply = NULL, has_last_reply = 0 WHERE user_id = ?",
            (user_id,),
        )


async def rewrite_shorter(user_id: int, text: str) -> str:
    """«Короче»: сжимает ответ в 3 коротких главных пункта."""
    prompt = (
        "Ты умеешь кратко резюмировать. Ниже — ответ ассистента. Перепиши его в ТРИ коротких "
        "главных пункта (список с буллетами), максимально сжато, без воды и сложных терминов. "
        f"Ответ: {text}"
    )
    try:
        return (await gigachat_chat([{"role": "user", "content": prompt}], timeout=45.0)).strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning("«Короче» не сработало: %s", exc)
        return "Не получилось сжать ответ прямо сейчас — попробуй ещё раз чуть позже. 🌸"


async def rewrite_simpler(user_id: int, text: str) -> str:
    """«Проще»: переписывает ответ максимально простым языком без терминов."""
    prompt = (
        "Ты объясняешь просто и по-дружески. Ниже — ответ ассистента. Перепиши его максимально "
        "простым языком, короткими предложениями, без сложных терминов и «умных» слов. Сохрани суть. "
        f"Ответ: {text}"
    )
    try:
        return (await gigachat_chat([{"role": "user", "content": prompt}], timeout=45.0)).strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning("«Проще» не сработало: %s", exc)
        return "Не получилось переписать проще прямо сейчас — попробуй ещё раз чуть позже. 🌸"


def claim_streak_rewards(user_id: int, streak: int) -> list[str]:
    """Начисляет бесплатные генерации за серию дней (3 и 7 день).

    Вызывается после успешного забора дневного бонуса. Возвращает список строк-уведомлений.
    """
    rewards = []
    extra = 0
    if streak == 3 and STREAK_REWARD_DAY_3 > 0:
        extra += STREAK_REWARD_DAY_3
    if streak == 7 and STREAK_REWARD_DAY_7 > 0:
        extra += STREAK_REWARD_DAY_7
    if extra:
        with db() as conn:
            conn.execute(
                "UPDATE users SET image_extra = COALESCE(image_extra, 0) + ?, "
                "bonus_extra = bonus_extra + ? WHERE user_id = ?",
                (extra, extra, user_id),
            )
        rewards.append(f"🎨 Бесплатная генерация картинки ×{extra} за серию **{streak} дн.** подряд!")
    return rewards


def user_rank(user: dict) -> tuple[str, int, int]:
    """Звание пользователя и прогресс до следующего.

    Активность = числа ответов + приглашённые друзья. Возвращает (название,
    текущий порог, балл активности).
    """
    score = int(user.get("answers_count") or 0) + int(user.get("ref_count") or 0)
    cur_name = RANKS[0][0]
    next_name = None
    cur_threshold = 0
    next_threshold = 0
    for name, threshold in RANKS:
        if score >= threshold:
            cur_name = name
            cur_threshold = threshold
        else:
            next_name = name
            next_threshold = threshold
            break
    return cur_name, score, next_threshold if next_name else score


def referral_link(user_id: int) -> str:
    """Ссылка приглашения: MAX передаст payload при первом запуске бота другом."""
    username = _bot_username()
    if not username:
        return ""
    try:
        return create_start_link(username, f"ref_{user_id}")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось собрать реферальную ссылку: %s", exc)
        return ""


def _bot_username() -> str:
    global _bot_username_cache
    if _bot_username_cache is None:
        try:
            _bot_username_cache = (getattr(bot.me, "username", "") or "").strip() if bot.me else ""
        except Exception:  # noqa: BLE001
            _bot_username_cache = ""
    return _bot_username_cache


def _extract_ref_id(payload: str | None) -> int | None:
    """Достаёт ID пригласившего из payload deep-ссылки."""
    if not payload:
        return None
    candidates = [payload]
    try:
        candidates.append(decode_payload(payload))
    except Exception:  # noqa: BLE001
        pass
    for item in candidates:
        match = re.search(r"ref[_-](\d{3,20})", item or "")
        if match:
            return int(match.group(1))
    return None


def _extract_auth(payload: str | None) -> tuple[str, str] | None:
    """Достаёт (user_key, code) из deep-ссылки вида AUTH-<user_key>-<code>.

    Возвращает None, если payload не является AUTH-запросом подтверждения.
    """
    if not payload:
        return None
    candidates = [payload]
    try:
        candidates.append(decode_payload(payload))
    except Exception:  # noqa: BLE001
        pass
    for item in candidates:
        m = re.match(r"^\s*AUTH-([A-Za-z0-9_-]{4,64})-(\d{4})\s*$", item or "")
        if m:
            return m.group(1), m.group(2)
    return None


async def _handle_auth_payload(target: dict, user_id: int, payload: str | None) -> bool:
    """Обрабатывает ?start=AUTH-… из приложения АльтСвязь.

    Бот убеждается, что код для этого user_key ещё активен на сервере, отправляет
    пользователю в MAX 4-значный код подтверждения и привязывает max_user_id к
    аккаунту (защита от мультиаккаунтов). Возвращает True, если это был AUTH-запрос.
    """
    parsed = _extract_auth(payload)
    if not parsed:
        return False
    user_key, code = parsed
    if not PUBLIC_ALTSVYAZ_API:
        return True  # AUTH-ссылка, но сервер не настроен — ничего не отправляем.
    ok_fetch = False
    server_code = code
    try:
        r = await asyncio.to_thread(
            httpx.get,
            f"{PUBLIC_ALTSVYAZ_API}/api/auth/bot/fetch",
            params={"user_key": user_key},
            headers={"X-Auth-Key": AUTH_BOT_KEY},
            timeout=15.0,
        )
        if r.status_code == 200:
            data = r.json()
            if data.get("ok") and data.get("code"):
                server_code = str(data["code"])
                ok_fetch = True
    except Exception as exc:  # noqa: BLE001
        logger.warning("AUTH fetch error (user=%s): %s", user_id, exc)

    target = delivery_target(get_user_by_id(user_id) or {"user_id": user_id}) if not target else target
    await send_text(
        target,
        "🔐 **Альт ID · подтверждение входа в АльтСвязь**\n\n"
        f"Ваш код подтверждения: `{server_code}`\n"
        "Введите его в приложении АльтСвязь. Код действует несколько минут.\n\n"
        "Это бесплатно — вместо СМС (0 ₽).",
        notify=False,
    )
    # Привязываем max_user_id к аккаунту (анти-мультиаккаунт).
    if ok_fetch:
        try:
            await asyncio.to_thread(
                httpx.post,
                f"{PUBLIC_ALTSVYAZ_API}/api/auth/bind",
                json={"user_key": user_key, "max_user_id": int(user_id)},
                headers={"X-Auth-Key": AUTH_BOT_KEY},
                timeout=15.0,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("AUTH bind error (user=%s): %s", user_id, exc)
    return True


def register_referral(invitee_id: int, inviter_id: int) -> bool:
    """Привязывает приглашённого и начисляет награду ОБОИМ — «Подарок обоим».

    Пригласивший получает REF_BONUS_MESSAGES сообщений + REF_GIFT_IMAGE_EXTRA
    бесплатных генераций. Новый друг сразу получает REF_GIFT_IMAGE_EXTRA
    бесплатных генераций и +REF_GIFT_SUBSCRIPTION_DAYS дней к пробному периоду.

    Возвращает True, если приглашение засчитано впервые.
    """
    if not inviter_id or inviter_id == invitee_id:
        return False
    now_iso = datetime.now().isoformat()
    with db() as conn:
        if not conn.execute("SELECT 1 FROM users WHERE user_id = ?", (inviter_id,)).fetchone():
            return False
        exists = conn.execute("SELECT 1 FROM referrals WHERE invitee_id = ?", (invitee_id,)).fetchone()
        if exists:
            return False
        try:
            conn.execute(
                "INSERT INTO referrals (inviter_id, invitee_id, rewarded, created_at) VALUES (?, ?, 1, ?)",
                (inviter_id, invitee_id, now_iso),
            )
        except sqlite3.IntegrityError:
            return False
        conn.execute("UPDATE users SET ref_by = ? WHERE user_id = ? AND ref_by IS NULL", (inviter_id, invitee_id))
        # Пригласившему: сообщения + бесплатные генерации (с учётом потолка REF_BONUS_CAP).
        conn.execute(
            "UPDATE users SET ref_count = COALESCE(ref_count, 0) + 1, "
            "ref_extra = COALESCE(ref_extra, 0) + ? "
            "WHERE user_id = ? AND COALESCE(ref_count, 0) < ?",
            (REF_BONUS_MESSAGES, inviter_id, REF_BONUS_CAP),
        )
        if REF_GIFT_IMAGE_EXTRA > 0:
            conn.execute(
                "UPDATE users SET image_extra = COALESCE(image_extra, 0) + ? WHERE user_id = ?",
                (REF_GIFT_IMAGE_EXTRA, inviter_id),
            )
        # Новому другу: бесплатные генерации + продление пробного периода.
        if REF_GIFT_IMAGE_EXTRA > 0:
            conn.execute(
                "UPDATE users SET image_extra = COALESCE(image_extra, 0) + ? WHERE user_id = ?",
                (REF_GIFT_IMAGE_EXTRA, invitee_id),
            )
        if REF_GIFT_SUBSCRIPTION_DAYS > 0:
            row = conn.execute(
                "SELECT trial_until FROM users WHERE user_id = ?", (invitee_id,)
            ).fetchone()
            base = datetime.now()
            if row and row["trial_until"]:
                try:
                    base = max(base, datetime.fromisoformat(row["trial_until"]))
                except (TypeError, ValueError):
                    base = datetime.now()
            new_until = (base + timedelta(days=REF_GIFT_SUBSCRIPTION_DAYS)).isoformat()
            conn.execute(
                "UPDATE users SET trial_until = ? WHERE user_id = ?",
                (new_until, invitee_id),
            )
    return True


def save_history(user_id: int, role: str, content: str):
    with db() as conn:
        c = conn.cursor()
        c.execute(
            "INSERT INTO history (user_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (user_id, role, content, datetime.now().isoformat())
        )
        c.execute(
            "DELETE FROM history WHERE user_id = ? AND id NOT IN "
            "(SELECT id FROM history WHERE user_id = ? ORDER BY id DESC LIMIT ?)",
            (user_id, user_id, MAX_HISTORY_MESSAGES)
        )


def get_history(user_id: int) -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            "SELECT role, content FROM history WHERE user_id = ? ORDER BY id ASC", (user_id,)
        ).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in rows]


# === ЧАСТЬ 3: ИНТЕГРАЦИЯ С GIGACHAT И ЮKASSA ===
_gigachat_token = None
_gigachat_token_expires = datetime.min
_bot_username_cache: str | None = None


async def get_gigachat_token() -> str:
    global _gigachat_token, _gigachat_token_expires
    if _gigachat_token and datetime.now() < _gigachat_token_expires:
        return _gigachat_token

    url = GIGACHAT_AUTH_URL
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "RqUID": str(uuid.uuid4()),
        "Authorization": f"Basic {GIGACHAT_CREDENTIALS}"
    }
    async with httpx.AsyncClient(verify=SSL_CONTEXT, timeout=20.0) as client:
        resp = await client.post(url, headers=headers, data={"scope": GIGACHAT_SCOPE})
        resp.raise_for_status()
        data = resp.json()
        _gigachat_token = data["access_token"]
        _gigachat_token_expires = datetime.now() + timedelta(minutes=25)
        return _gigachat_token


# === УМНЫЙ ПОВТОР ПРИ СБОЕ (RETRY) ===
# Коды, при которых стоит повторить запрос: сервер перегружен/временно недоступен.
_RETRYABLE_STATUS = (429, 500, 502, 503, 504)
# Число дополнительных попыток сверх первой.
RETRY_ATTEMPTS = 2
# Пауза между попытками, секунды.
RETRY_DELAY = 1.3


def _is_retryable(exc: Exception) -> bool:
    """Стоит ли повторить при данном исключении (сеть, таймаут, временный сбой сервера)."""
    if isinstance(exc, httpx.TimeoutException):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in _RETRYABLE_STATUS
    if isinstance(exc, httpx.HTTPError):
        # Другие сетевые/транспортные ошибки (connect, read, resolve) — тоже повторим.
        return True
    if isinstance(exc, (ConnectionError, OSError, TimeoutError)):
        return True
    return False


async def run_with_retry(coro_factory, *, attempts: int = RETRY_ATTEMPTS,
                         delay: float = RETRY_DELAY):
    """Выполняет корутину с автоматическим повтором при временном сбое.

    coro_factory — вызываемая, возвращающая новый coroutine (каждый раз создаётся
    заново, чтобы повтор пошёл по-настоящему свежим запросом). После первого
    успешного ответа возвращается результат.
    """
    last_exc: Exception | None = None
    for attempt in range(attempts + 1):
        try:
            return await coro_factory()
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if not _is_retryable(exc) or attempt >= attempts:
                raise
            logger.info("GigaChat: временный сбой (%s), повтор %s/%s...",
                        type(exc).__name__, attempt + 1, attempts)
            await asyncio.sleep(delay)
    raise last_exc  # pragma: no cover


def gender_system_prompt(gender: str) -> str:
    """Инструкция по полу пользователя для системного промпта GigaChat.

    gender: 'male', 'female' или '' (не выбран).
    """
    if gender == "male":
        return (
            "\n\nПользователь — парень (мужской род). Обращайся к нему на \"ты\" "
            "в мужском роде (например: \"сделал\", \"готов\", \"рад помочь\", \"друг\")."
        )
    if gender == "female":
        return (
            "\n\nПользователь — девушка (женский род). Обращайся к ней на \"ты\" "
            "в женском роде (например: \"сделала\", \"готова\", \"рада помочь\", \"подруга\")."
        )
    return "\n\nИспользуй нейтральные формулировки без привязки к полу пользователя."


def _sanitize_bot_name(text: str) -> str:
    """100%-защита имени ассистента в тексте ответа.

    Заменяет «Нейро» и «NeuroBot (AI)» (как отдельные слова) на «AI Companion».
    Слово «нейросеть»/«нейро-...» (технический термин) НЕ трогаем.
    """
    if not text:
        return text
    # NeuroBot AI / NeuroBot (с учётом регистра) -> AI Companion
    text = re.sub(r"NeuroBot(?:\s+AI)?", "AI Companion", text, flags=re.IGNORECASE)
    # «Нейро» отдельным словом -> AI Companion (не трогаем «нейросеть», «нейроны» и т.п.)
    text = re.sub(
        r"(?<![А-Яа-яЁёA-Za-z])Нейро(?![А-Яа-яЁёA-Za-z])",
        "AI Companion",
        text,
        flags=re.IGNORECASE,
    )
    return text


async def ask_free_backup(messages: list[dict]) -> str:
    """Запрос к бесплатным резервным моделям с пометкой :free (OpenRouter-совместимым).

    Используется, когда ГигаЧат временно недоступен или превышена его квота.
    Пробует списки FREE_MODELS по очереди; первый успешный ответ возвращается.
    Если ни одна не сработала — поднимает последнюю ошибку.
    """
    if not FREE_MODELS:
        raise RuntimeError("Список бесплатных резервных моделей (FREE_MODELS) пуст.")
    last_exc: Exception | None = None
    for m in FREE_MODELS:
        api_key = m.get("api_key") or os.getenv("FREE_MODEL_API_KEY", "")
        if not api_key:
            continue
        try:
            async with httpx.AsyncClient(timeout=45.0) as client:
                resp = await client.post(
                    f"{m['api_base']}/chat/completions",
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {api_key}",
                    },
                    json={"model": m["model"], "messages": messages, "temperature": 0.75},
                )
                resp.raise_for_status()
                data = resp.json()
                content = (data.get("choices") or [{}])[0].get("message", {}).get("content")
                if content and content.strip():
                    return content.strip()
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            logger.warning("Резервная бесплатная модель %s не сработала: %s", m.get("model"), exc)
            continue
    raise last_exc or RuntimeError("Все резервные бесплатные модели недоступны")


async def ask_gigachat(user_id: int, system_prompt: str, user_text: str) -> str:
    token = await get_gigachat_token()
    history = get_history(user_id)
    # Фильтруем из истории старые ответы ассистента со словом «Нейро»/«NeuroBot»,
    # чтобы модель не подхватывала прежнее имя из контекста переписки.
    history = [
        m for m in history
        if not (m.get("role") == "assistant" and ("Нейро" in m.get("content", "") or "NeuroBot" in m.get("content", "")))
    ]
    logger.info("GIGACHAT user=%s history=%d сообщений (после фильтра)", user_id, len(history))
    # Инструкция по полу пользователя (male / female / нейтрально).
    gender_note = gender_system_prompt(get_user_gender(user_id))
    # Уверенный мужской стиль: бот — напарник-мужчина, без женского рода и сюсюканий.
    tone_note = (
        "\n\nОбщайся уверенно и по-мужски, как умный напарник: конкретно, по делу и дружелюбно. "
        "Говори о своих действиях строго в мужском роде — «сделал», «помог», «разобрался», «проверил», "
        "«подготовил», «готов», «настроил». Никогда не согласуй себя в женском роде («сделала», «помогла»). "
        "Без приторности, без «сюсюканий», без ласковых обращений «солнышко», «родненький», «зайка», "
        "«милая/милый», «дорогая/дорогой» и без медовых фраз. Говори современно, тепло, с уместными смайликами, "
        "но сдержанно — как уверенный напарник, который сделал дело и готов помочь дальше."
    )
    # Жёстко фиксируем имя ассистента (system идёт первым элементом).
    identity_note = (
        "\n\nТебя зовут AI Companion. На вопрос об имени отвечай: Меня зовут AI Companion. "
        "Никогда не называй себя Нейро или NeuroBot."
    )
    enriched = system_prompt + gender_note + identity_note + tone_note
    # Системный промпт всегда первый; история и текущее сообщение — следом.
    messages = [{"role": "system", "content": enriched}] + history + [
        {"role": "user", "content": user_text + tone_note}
    ]

    url = f"{GIGACHAT_API_BASE}/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": f"Bearer {token}"
    }
    payload = {
        "model": GIGACHAT_MODEL,
        "messages": messages,
        "temperature": 0.75
    }

    async def _call():
        async with httpx.AsyncClient(verify=SSL_CONTEXT, timeout=45.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"].strip()

    # 100% бесплатно: все запросы к модели идут через очередь Semaphore(1),
    # чтобы не превышать 1 параллельного запроса бесплатного тарифа Freemium.
    try:
        async with GIGACHAT_SEMAPHORE:
            # Умный повтор: сетевые/таймаут/5xx/429 ретраятся 1–2 раза с паузой ~1.3 с.
            reply = await run_with_retry(_call)
    except Exception as gigachat_err:  # noqa: BLE001
        logger.warning("GigaChat не ответил (%s) — пробую бесплатный резерв :free", gigachat_err)
        # ГигаЧат недоступен/квота исчерпана — резервные бесплатные модели.
        async with GIGACHAT_SEMAPHORE:
            reply = await ask_free_backup(messages)

    # 100%-защита имени: если модель всё же написала «Нейро»/«NeuroBot» — заменяем
    # на «AI Companion» уже в готовом тексте (слово «нейросеть» не трогаем).
    reply = _sanitize_bot_name(reply)

    save_history(user_id, "user", user_text)
    # Слащавый ответ или ответ с прежним именем «Нейро»/«NeuroBot» в историю НЕ пишем —
    # иначе GigaChat скопирует их стиль/имя дальше.
    if not reply.startswith("DRAW:") and not _is_saccharine(reply) \
            and not ("Нейро" in reply or "NeuroBot" in reply):
        save_history(user_id, "assistant", reply)
    return reply


# Маркеры приторной ласковости — если ответ содержит хотя бы один, он
# объявляется «слащавым» и отправляется на принудительную переработку.
SACCHARINE_MARKERS = (
    "доченьк", "деточк", "любим", "милая", "милый", "родная", "родной",
    "душа моя", "дорогая", "дорогой", "сердечко", "сердечк", "заря", "рассвет",
    "поцелуй", "лучик", "лучи", "свет мой", "радость моя", "солнышк", "солнце моё",
    "ангел", "боже", "обожаю", "сладкий", "сладкая", "зайч", "котён", "котен",
    "красотк", "красотка", "принц", "принцесса", "девочка моя", "малыш", "малышка",
    # Дополнительные уловки ласковости из реальных ответов бота.
    "человечек", "золотц", "родненьк", "роднульк", "лапушк", "заиньк", "голубк",
    "красотуля", "миленок", "миленочек", "душечка", "солнышк", "приветик",
    "хороший мой", "моя душа", "дорогая душа", "родная душа", "сладеньк", "любименьк",
    "цветочек мой", "сердце моё", "сердечко моё", "радость ты", "ангел мой",
    "обнимаю крепко", "обнимаю тебя", "целую", "голосок", "по душам",
    "дружоч", "дружок", "мой хороший", "хорошая моя", "человечек",
)

# Ультра-жёсткая инструкция для перегенерации слащавого ответа.
_SACCHARINE_REDO_INSTR = (
    "Только что ты ответил слишком слащаво и сентиментально: использовал(а) обращения "
    "«доченька», «милая», «любимая», «сердечко», «заря» и тому подобное. Это недопустимо. "
    "Перепиши свой ответ НАНОВО: нейтрально, коротко, по-деловому и дружелюбно. "
    "Обращайся на «вы». НЕ используй ласковых обращений, комплиментов, признаний, "
    "метафор и восклицаний. Если пользователь просто поздоровался — ответь коротко и "
    "спроси, чем помочь. Только сам переписанный ответ, без пояснений."
)


def _saccharine_enabled() -> bool:
    """Фильтр слащавости вкл/выкл (настраивается из админки). По умолчанию выкл."""
    return get_bool_setting("saccharine_filter", False)


def _custom_saccharine_words() -> list[str]:
    """Дополнительные слова в чёрный список (добавляются из админки, хранятся в settings)."""
    raw = get_setting("saccharine_custom", "")
    return [w.strip().lower() for w in raw.split(",") if w.strip()]


def _saccharine_markers() -> tuple[str, ...]:
    """Все маркеры слащавости: встроенные + добавленные админом."""
    return SACCHARINE_MARKERS + tuple(_custom_saccharine_words())


def _is_saccharine(text: str) -> bool:
    if not _saccharine_enabled():
        return False
    low = (text or "").lower()
    return any(m in low for m in _saccharine_markers())


async def neutral_reply(user_id: int, system_prompt: str, text: str, reply: str) -> str:
    """Возвращает ответ GigaChat. Если ответ слащавый — принудительно пересобирает
    его с ультра-жёстким запретом ласковости (до 2 попыток). Если и после всех
    попыток ответ остаётся слащавым — отдаётся простой нейтральный шаблон,
    чтобы пользователь никогда не получил приторный текст."""
    def _fallback() -> str:
        low = (text or "").strip().lower()
        if low in ("привет", "здравствуйте", "здравствуй", "хай", "ку", "дарова",
                   "добрый день", "добрый вечер", "доброе утро", "салют"):
            return "Здравствуйте! Чем могу помочь?"
        return "Понял вас. Чем могу помочь?" if is_admin(user_id) else "Здравствуйте! Чем могу помочь?"

    # Инструментальный лог: что реально собирается отправить (до фильтра).
    logger.info("REPLY-PRE user=%s len=%d: %.120s", user_id, len(reply), reply.replace("\n", " "))
    if not _is_saccharine(reply):
        return reply
    logger.info("Ответ слащавый — перегенерирую (user=%s)", user_id)
    hard_instr = system_prompt + "\n\n" + _SACCHARINE_REDO_INSTR
    for _ in range(2):
        try:
            new = await ask_gigachat(user_id, hard_instr, text)
            if not _is_saccharine(new) and not new.startswith("DRAW:"):
                return new
        except Exception:  # noqa: BLE001
            break
    # Если всё равно слащаво — пробуем простой сухой запрос без записи в историю.
    try:
        dry = await ask_gigachat(
            user_id,
            "Ты деловой помощник. Отвечай кратко, нейтрально, без ласковых слов.",
            "Переформулируй это нейтрально и кратко: " + text,
        )
        if not _is_saccharine(dry):
            return dry
    except Exception:  # noqa: BLE001
        pass
    # Гарантированный нейтральный фолбэк — никогда не отдаём слащавый текст.
    logger.warning("Слащавость не устранена перегенерацией — отдаю нейтральный шаблон (user=%s)", user_id)
    return _fallback()


async def test_bot_reply(user_id: int, text: str, mode_key: str | None = None) -> str:
    """Отправляет тестовый текст боту и возвращает ответ (как увидит пользователь).

    Используется из админ-панели, чтобы владелец мог проверить ответ бота,
    не отправляя сообщение реальному юзеру. Возвращает текст ответа.
    """
    role_key = mode_key if mode_key in CHARACTERS else DEFAULT_MODE
    sp = CHARACTERS[role_key]["prompt"]
    raw = await ask_gigachat(user_id, sp, text)
    clean = await neutral_reply(user_id, sp, text, raw)
    if clean.startswith("DRAW:"):
        return "🎨 (запрос ушёл в рисование)"
    return clean


async def gigachat_chat(messages: list[dict], *, function_call: str | None = None,
                        timeout: float = 60.0, model: str | None = None) -> str:
    """Низкоуровневый запрос к GigaChat: возвращает содержимое ответа модели.

    Сеть/таймаут/5xx/429 автоматически повторяются (1–2 повтора с паузой),
    чтобы мимолётные сбои GigaChat не давали пользователю всплывающие ошибки.
    param `model` — переопределить модель (например, для text2image нужна
    полная модель, а не Lite).
    """
    token = await get_gigachat_token()
    use_model = model or GIGACHAT_MODEL
    payload: dict = {"model": use_model, "messages": messages}
    if function_call:
        # Без "auto" модель не вызывает встроенные text2image и работу с файлами.
        payload["function_call"] = function_call
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": f"Bearer {token}",
    }

    async def _call():
        async with httpx.AsyncClient(verify=SSL_CONTEXT, timeout=timeout) as client:
            resp = await client.post(f"{GIGACHAT_API_BASE}/chat/completions", headers=headers, json=payload)
            if resp.status_code >= 400:
                # Тело ответа GigaChat содержит причину (квота, доступ к файлу и т. п.).
                logger.error("GigaChat HTTP %s: %.200s", resp.status_code, resp.text)
                resp.raise_for_status()
            return (resp.json()["choices"][0]["message"]["content"] or "").strip()

    try:
        async with GIGACHAT_SEMAPHORE:
            return await run_with_retry(_call)
    except Exception as gigachat_err:  # noqa: BLE001
        if function_call:
            # Для вызовов с function_call (text2image и т.п.) резерв неприменим.
            raise
        logger.warning("gigachat_chat не ответил (%s) — пробую бесплатный резерв :free", gigachat_err)
        async with GIGACHAT_SEMAPHORE:
            return await ask_free_backup(messages)


async def gigachat_upload_file(data: bytes, filename: str, mime: str) -> str:
    """Загружает файл в хранилище GigaChat и возвращает его идентификатор."""
    token = await get_gigachat_token()
    headers = {"Authorization": f"Bearer {token}"}
    files = {"file": (filename, data, mime)}
    async with httpx.AsyncClient(verify=SSL_CONTEXT, timeout=120.0) as client:
        resp = await client.post(
            f"{GIGACHAT_API_BASE}/files",
            headers=headers,
            files=files,
            data={"purpose": "general"},
        )
        if resp.status_code != 200:
            logger.error("GigaChat: загрузка файла не удалась, HTTP %s: %.200s", resp.status_code, resp.text)
            return ""
        return str(resp.json().get("id") or "")


async def gigachat_delete_file(file_id: str) -> None:
    """Удаляет файл из хранилища: без этого оно разрастается с каждым запросом."""
    try:
        token = await get_gigachat_token()
        async with httpx.AsyncClient(verify=SSL_CONTEXT, timeout=20.0) as client:
            await client.post(
                f"{GIGACHAT_API_BASE}/files/{file_id}/delete",
                headers={"Authorization": f"Bearer {token}"},
            )
    except Exception as exc:  # noqa: BLE001
        logger.debug("Не удалось удалить файл %s из хранилища GigaChat: %s", file_id, exc)


# === СИНТЕЗ РЕЧИ («🔊 Озвучить ответ») ===
async def _synthesize_edge_tts(text: str, voice: str | None = None) -> bytes | None:
    """Генерирует .mp3 через edge-tts (русский голос). Возвращает байты или None.

    `voice` — переопределить голос (например 'ru-RU-SvetlanaNeural' /
    'ru-RU-DmitryNeural'). По умолчанию берётся VOICE_SYNTH_VOICE или EDGE_TTS_VOICE.
    """
    if not _EDGE_TTS_AVAILABLE:
        return None
    try:
        voice = voice or VOICE_SYNTH_VOICE or EDGE_TTS_VOICE
        com = edge_tts.Communicate(text[:1000], voice=voice)
        chunks = bytearray()
        async for chunk in com.stream():
            if chunk.get("type") == "audio":
                chunks.extend(chunk.get("data") or b"")
        data = bytes(chunks)
        # MP3 начинается с 0xFFFx или ID3; не принимаем пустоту.
        if len(data) > 1000 and data[:1] == b"\xff":
            return data
        logger.warning("edge-tts вернул подозрительно короткий/неожиданный аудио: %d б", len(data))
        return None
    except Exception as exc:  # noqa: BLE001
        logger.warning("edge-tts не сработал: %s", exc)
        return None


async def _synthesize_pollinations_tts(text: str) -> bytes | None:
    """Резерв: Pollinations Audio API (одиночный .mp3 по тексту)."""
    try:
        encoded = urllib.parse.quote(text[:1000])
        url = (
            f"https://text.pollinations.ai/{encoded}"
            f"?model=openai-audio&voice={urllib.parse.quote(POLLINATIONS_TTS_VOICE)}"
        )
        async with httpx.AsyncClient(
            timeout=VOICE_SYNTH_TIMEOUT, follow_redirects=True, verify=SSL_CONTEXT
        ) as client:
            resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
        if resp.status_code != 200:
            logger.warning("Pollinations TTS: HTTP %s", resp.status_code)
            return None
        data = resp.content
        if len(data) > 1000 and (data[:3] == b"ID3" or data[:1] == b"\xff"):
            return data
        logger.warning("Pollinations TTS вернул не аудио: %.120r", data[:120])
        return None
    except Exception as exc:  # noqa: BLE001
        logger.warning("Pollinations TTS не сработал: %s", exc)
        return None


async def _synthesize_gigachat_tts(text: str) -> bytes | None:
    """Резерв: синтез речи через GigaChat TTS API (тот же ключ GIGACHAT_CREDENTIALS).

    Используется, когда edge-tts (закрывает соединение/блокирует IP) и
    Pollinations (404) недоступны. Возвращает байты MP3/WAV или None.
    GigaChat TTS: POST {GIGACHAT_API_BASE}/tts, поля data/model/format/voice.
    """
    if not GIGACHAT_CREDENTIALS:
        return None
    try:
        token = await get_gigachat_token()
        async with httpx.AsyncClient(verify=SSL_CONTEXT, timeout=60.0) as client:
            # Сначала пробуем формат MP3.
            resp = await client.post(
                f"{GIGACHAT_API_BASE}/tts",
                headers={"Authorization": f"Bearer {token}"},
                data={
                    "model": GIGACHAT_MODEL,
                    "format": "MP3",
                    "voice": "Dmitry_public_800_2_4c_2",
                    "data": text[:2000],
                },
            )
            if resp.status_code == 200 and resp.content:
                return resp.content
            logger.warning("GigaChat TTS (mp3) ответил %s: %.120r", resp.status_code, resp.content[:120])
        return None
    except Exception as exc:  # noqa: BLE001
        logger.warning("GigaChat TTS не сработал: %s", exc)
        return None


async def synthesize_speech(text: str) -> tuple[bytes | None, str]:
    """Озвучивает текст. Основной генератор — edge-tts, резервы — GigaChat TTS и Pollinations.

    Возвращает (байты .mp3 | None, причина отказа).
    """
    if not VOICE_SYNTH_ENABLED:
        return None, "disabled"
    text = (text or "").strip()
    if not text:
        return None, "empty"
    # Основной: edge-tts (быстро, бесплатно, без ключа).
    data = await _synthesize_edge_tts(text)
    if data:
        return data, ""
    # Резерв: GigaChat TTS (ключ уже есть) — надёжнее, чем Pollinations.
    data = await _synthesize_gigachat_tts(text)
    if data:
        return data, ""
    # Последний резерв: Pollinations Audio API.
    data = await _synthesize_pollinations_tts(text)
    if data:
        return data, ""
    return None, "unavailable"


# === КАРТИНКИ: KANDINSKY ЧЕРЕZ GIGACHAT ===
KANDINSKY_STYLE = (
    "Ты — художник, нарисуй изображение по запросу пользователя. Ты умеешь рисовать "
    "изображения по описанию. Если просят нарисовать, вызывай встроенную функцию "
    "генерации изображения, а словами описывай результат коротко и тепло. "
    "Детали стиля бери из описания."
)


def enrich_image_prompt(prompt: str) -> str:
    """Обогащает короткий промпт профессиональными тегами качества.

    Пользователь этого не видит: он пишет «кот», а в генератор уходит что-то вроде
    «a cat, masterpiece, highly detailed, cinematic lighting ...». Повторное
    обогащение не происходит (ищем уже добавленный маркер).
    """
    prompt = (prompt or "").strip()
    if not IMAGE_ENHANCE_ENABLED or not prompt:
        return prompt
    if "masterpiece" in prompt.lower():
        return prompt
    # Небольшой заголовок на английском, чтобы и Kandinsky, и Pollinations поняли суть.
    subject = prompt
    # Если промпт уже на русском с глаголами — оставляем как есть и просто дополняем.
    enriched = f"{subject}, {IMAGE_QUALITY_TAGS}"
    return enriched


def image_negative_prompt() -> str:
    """Негативный промпт для генераторов, поддерживающих его.

    В начале идут жёсткие запрещающие теги 18+, чтобы генератор не мог выдать
    откровенный, обнажённый или насильственный контент даже по недосмотру.
    """
    return (
        "nsfw, nude, naked, explicit, erotic, porn, hentai, bikini, underwear, "
        "revealing clothes, gore, violence, 18+, human body, woman, man, "
        + IMAGE_NEGATIVE_PROMPT
    )


async def generate_image_gigachat(prompt_en: str) -> tuple[bytes | None, str]:
    """Рисует картинку встроенной функцией text2image (Kandinsky).

    GigaChat отвечает текстом с тегом <img src="uuid">, а сам JPG лежит в
    хранилище файлов: его скачивают отдельным запросом.
    Возвращает (байты | None, причина отказа).
    """
    # Усилитель красоты: короткий запрос автоматически обогащается тегами качества.
    enhanced = enrich_image_prompt(prompt_en)
    try:
        content = await gigachat_chat(
            [
                {"role": "system", "content": KANDINSKY_STYLE},
                {"role": "user", "content": f"Нарисуй: {enhanced}"},
            ],
            function_call="auto",
            timeout=IMAGE_KANDINSKY_TIMEOUT,
            model=IMAGE_GIGACHAT_MODEL,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("Kandinsky: генерация не удалась: %s", exc)
        return None, "unavailable"

    match = re.search(r"<img[^>]+src=[\"']([^\"']+)[\"']", content)
    file_id = match.group(1) if match else ""
    if not file_id:
        # Модель ответила словами: функция генерации не вызвана (например,
        # не входит в тариф или промпт не похож на просьбу рисовать).
        # Логируем полный текст ответа, чтобы видеть точную причину (квота
        # токенов, цензурный фильтр, отказ функции и т. п.).
        logger.warning(
            "Kandinsky: в ответе нет идентификатора изображения. Полный ответ: %.900s",
            content,
        )
        return None, "not_image"

    try:
        token = await get_gigachat_token()

        async def _download():
            async with httpx.AsyncClient(verify=SSL_CONTEXT, timeout=IMAGE_DOWNLOAD_TIMEOUT) as client:
                return await client.get(
                    f"{GIGACHAT_API_BASE}/files/{file_id}/content",
                    headers={"Accept": "application/jpg", "Authorization": f"Bearer {token}"},
                )

        resp = await run_with_retry(_download, attempts=1)
        if resp.status_code != 200:
            logger.error("Kandinsky: скачивание не удалось, HTTP %s", resp.status_code)
            return None, "error"
        data = resp.content
    except Exception as exc:  # noqa: BLE001
        logger.error("Kandinsky: не удалось скачать изображение: %s", exc)
        return None, "error"

    if not detect_image_mime(data):
        logger.error("Kandinsky: в ответе не изображение: %.120r", data[:120])
        return None, "not_image"

    await gigachat_delete_file(file_id)
    return data, ""


async def _image_via_pollinations(prompt_en: str) -> tuple[bytes | None, str]:
    """Основной (и единственный) генератор: быстрый Pollinations на модели flux.

    Скорость: короткий чистый английский промпт, квадрат 832x832 и модель flux.
    Длинные списки тегов и негативный промпт в query НЕ передаём — Pollinations
    на длинном URL часто отвечает 400/500 или тормозит. При сбое — 1 быстрый
    повтор через 1 секунду с максимально упрощённым промптом.

    Определена выше всех случаев использования, чтобы в bot.py никогда не возникала
    `NameError: name '_image_via_pollinations' is not defined`.
    """
    allowed, waited = await _image_gate.acquire()
    if not allowed:
        return None, "queue"
    if waited > 1:
        logger.info("Ожидание слота генерации: %.0f с", waited)
    # Очищаем запрос от командных слов и переводим строго (без отсебятины).
    safe_en = await translate_prompt_to_en(prompt_en)
    logger.info("Image prompt EN: %s", safe_en)

    # Автовыбор пропорций под задачу: вертикаль 9:16 (TikTok), горизонт 16:9
    # (баннер/обложка/ютуб), иначе квадрат 832x832.
    width, height = detect_image_format(prompt_en)
    logger.info("Image format: %dx%d for prompt: %.80s", width, height, prompt_en)

    def _url(p: str, model: str, seed: int) -> str:
        encoded = urllib.parse.quote(p)
        return (
            f"{POLLINATIONS_BASE_URL}/prompt/{encoded}"
            f"?model={model}&width={width}&height={height}"
            f"&nologo=true&seed={seed}&enhance=false&safe=true"
        )

    # Основная модель — flux; при ошибке пробуем flux-realism, затем turbo.
    # Случайный seed на каждый запрос для разнообразия, enhance=false —
    # чтобы Pollinations не подменял/искажал промпт.
    for model in ("flux", "flux-realism", "turbo"):
        seed = random.randint(0, 10_000_000)
        data, reason = await fetch_image_bytes(_url(safe_en, model, seed))
        if data:
            return data, ""
        if reason == "limit":
            return None, "limit"
        logger.info("Pollinations: %s не удался (%s), пробуем следующую модель", model, reason)
        await asyncio.sleep(0.6)

    return None, reason or "error"


# Суффикс качества, который аккуратно добавляется к переведённому промпту.
# Общая длина URL-промпта ограничена, чтобы Pollinations не тормозил. Лимит
# поднят до 260, чтобы детальные рекламные/дизайнерские описания и русские
# надписи в кавычках не обрезались на полуслове.
IMAGE_QUALITY_SUFFIX = (
    ", masterpiece, best quality, highly detailed, sharp focus, rich vibrant colors, "
    "dramatic volumetric lighting, professional composition, 8k uhd, "
    "no watermark, no logo, no text, no artifacts, no deformed anatomy"
)
IMAGE_PROMPT_MAX_LEN = 400

# Железобетонный запрет водяных знаков и логотипов: добавляем в конец промпта
# для картинок и видео, чтобы генератор не рисовал свой логотип/копирайт.
IMAGE_NOWATERMARK_SUFFIX = ", no watermark, no logo, clean edges"

# Эстетичные теги качества для обычных художественных запросов.
IMAGE_AESTHETIC_TAGS = (
    "stunning composition, vibrant colors, highly detailed, aesthetic, high quality"
)

# Слова-маркеры вертикального формата (TikTok / Reels / Shorts / сторис).
IMAGE_VERTICAL_WORDS = (
    "тик ток", "тикток", "tiktok", "вертикаль", "вертикальную", "вертикальная",
    "вертикальный", "сторис", "stories", "shorts", "рилс", "рилсы", "reels",
    "обложку для видео", "обложка для видео",
)

# Слова-маркеры горизонтального формата (баннер / афиша / обложка / ютуб).
IMAGE_HORIZONTAL_WORDS = (
    "баннер", "баннера", "баннеры", "объявление", "объявления", "афиша",
    "афишу", "обложка", "обложку", "ютуб", "youtube", "горизонталь",
    "горизонтальную", "горизонтальная", "горизонтальный", "превью",
    "карточку товара", "карточка товара", "постер", "постера", "баннерную",
)


def detect_image_format(prompt: str) -> tuple[int, int]:
    """Возвращает (width, height) под задачу по ключевым словам запроса.

    Вертикальный 9:16 (768x1344) — TikTok/Reels/Shorts/сторис/вертикаль.
    Горизонтальный 16:9 (1344x768) — баннеры/объявления/афиши/обложки/ютуб.
    Иначе — квадрат 1024x1024.
    """
    low = (prompt or "").lower()
    if any(w in low for w in IMAGE_VERTICAL_WORDS):
        return 768, 1344
    if any(w in low for w in IMAGE_HORIZONTAL_WORDS):
        return 1344, 768
    return 1024, 1024

# Командные слова в начале запроса — они не несут смысла для генератора.
# Порядок важен: длинные фразы обрабатываются раньше коротких.
_IMAGE_COMMAND_PREFIXES = (
    "нарисуй мне", "нарисуйте мне", "сгенерируй мне", "создай мне",
    "сделай картинку", "сделай изображение", "сделай рисунок", "сделай фото",
    "покажи картинку", "покажи изображение", "покажи фото",
    "нарисуй", "нарисуйте", "сгенерируй", "сгенерируйте", "создай", "создайте",
    "сделай", "сделайте", "покажи", "покажите", "нарисуй-ка",
    "фото", "картинку", "картинка", "изображение", "рисунок",
    "draw me", "generate", "create", "show me", "picture of", "image of", "draw", "show",
)

# Предлоги/частицы, не значимые при оценке «сложности» запроса.
_STOPWORDS = {
    "в", "во", "на", "под", "над", "с", "со", "у", "и", "а", "по", "из", "от",
    "до", "за", "к", "ко", "о", "об", "при", "для", "мне", "пожалуйста",
    "the", "a", "an", "of", "in", "on", "with", "at", "and",
}

# Расширенный словарь популярных предметов: все падежи и множественное число.
# Значение — короткий английский предмет без суффикса качества.
_PROMPT_WORDS: dict[str, str] = {}


def _register_subject(forms: tuple[str, ...], en: str) -> None:
    for form in forms:
        _PROMPT_WORDS[form] = en


_register_subject(
    ("машина", "машины", "машину", "машиной", "машине", "машин", "машинам",
     "машинами", "авто", "тачка", "тачки", "тачку", "тачкой", "тачек",
     "автомобиль", "автомобиля", "автомобили", "автомобилю", "автомобилем",
     "автомобилей"),
    "sleek modern sports car",
)
_register_subject(
    ("кот", "кота", "коту", "котом", "коты", "котов", "котик", "котика",
     "котику", "котики", "котиков", "кошка", "кошки", "кошку", "кошкой",
     "кошек", "котёнок", "котенок", "котёнка", "котенка", "котёнке", "котенке"),
    "cute fluffy cat",
)
_register_subject(
    ("собака", "собаки", "собаку", "собакой", "собаке", "собак", "собакам",
     "пёс", "пес", "пса", "псу", "псом", "псы", "псов", "щенок", "щенка",
     "щенку", "щенки", "щенков"),
    "cute happy dog",
)
_register_subject(
    ("город", "города", "городу", "городом", "городе", "городов", "городах"),
    "city skyline",
)
_register_subject(
    ("дом", "дома", "дому", "домом", "доме", "домов", "домах"),
    "modern house",
)
_register_subject(("лес", "леса", "лесу", "лесом", "лесе", "лесах"), "green forest")
_register_subject(("море", "моря", "морю", "морем", "морях"), "calm sea")
_register_subject(("гора", "горы", "гору", "горой", "горах", "гор"), "majestic mountains")
_register_subject(
    ("цветок", "цветка", "цветку", "цветком", "цветы", "цветов", "цветам"),
    "beautiful flowers",
)
_register_subject(("закат", "заката", "закату", "закатом", "закате"), "beautiful sunset")
_register_subject(
    ("дракон", "дракона", "дракону", "драконом", "драконы", "драконов"),
    "majestic dragon",
)
_register_subject(("робот", "робота", "роботу", "роботом", "роботы", "роботов"), "friendly robot")
_register_subject(
    ("лис", "лиса", "лису", "лисой", "лисы", "лисе", "лисов", "лисица", "лисицу", "лисицы"),
    "clever fox",
)
_register_subject(("волк", "волка", "волку", "волком", "волки", "волков"), "wild wolf")
_register_subject(("лев", "льва", "льву", "львом", "львы", "львов"), "mighty lion")
_register_subject(("тигр", "тигра", "тигру", "тигром", "тигры", "тигров"), "majestic tiger")
_register_subject(("медведь", "медведя", "медведю", "медведем", "медведи", "медведей"), "brown bear")
_register_subject(("птица", "птицы", "птицу", "птицей", "птиц", "птицах"), "colorful bird")
_register_subject(
    ("корабль", "корабля", "кораблю", "кораблём", "кораблем", "корабли", "кораблей"),
    "sailing ship",
)
_register_subject(
    ("самолёт", "самолет", "самолёта", "самолета", "самолёты", "самолеты",
     "самолётов", "самолетов"),
    "modern airplane",
)
_register_subject(
    ("мотоцикл", "мотоцикла", "мотоциклу", "мотоциклы", "мотоциклов"),
    "sleek motorcycle",
)
_register_subject(
    ("велосипед", "велосипеда", "велосипеды", "велосипедов"),
    "modern bicycle",
)
_register_subject(("замок", "замка", "замку", "замки", "замков"), "fairy tale castle")
_register_subject(("пейзаж", "пейзажа", "пейзажи", "пейзажей"), "beautiful landscape")
_register_subject(("природа", "природы", "природу", "природе"), "beautiful nature landscape")
_register_subject(("космос", "космоса", "космосе"), "deep space nebula")
_register_subject(("ракета", "ракеты", "ракету", "ракете", "ракет"), "rocket launching into space")
_register_subject(("роза", "розы", "розу", "роз"), "beautiful roses")


def _normalize_image_request(text: str) -> str:
    """Чистит запрос: убирает команды, эмодзи, пунктуацию и правит опечатки."""
    t = (text or "").strip().lower()
    # Частые опечатки в русском.
    t = t.replace("шы", "ши").replace("жы", "жи")
    # Убираем эмодзи и пунктуацию, оставляем буквы, цифры, пробелы и дефис.
    t = re.sub(r"[^\w\s\-]", " ", t, flags=re.UNICODE)
    t = re.sub(r"\s+", " ", t).strip()
    # Срезаем командные слова в начале (возможно несколько подряд).
    changed = True
    while changed and t:
        changed = False
        for pref in _IMAGE_COMMAND_PREFIXES:
            if t == pref:
                return ""
            if t.startswith(pref + " "):
                t = t[len(pref) + 1:].strip()
                changed = True
                break
    # Вежливые вводные слова.
    t = re.sub(r"^(мне|пожалуйста|плиз|please)\s+", "", t).strip()
    return t


def _significant_tokens(normalized: str) -> list[str]:
    return [w for w in normalized.split() if w not in _STOPWORDS]


def _dict_subject(normalized: str) -> str | None:
    for word in normalized.split():
        if word in _PROMPT_WORDS:
            return _PROMPT_WORDS[word]
    return None


def _finalize_prompt(core: str) -> str:
    """Добавляет суффиксы качества и запрета водяного знака, укладывает в лимит.

    Лимит до IMAGE_PROMPT_MAX_LEN (260). Длина режется только в безопасном
    месте (по пробелу), чтобы не обрезать русскую надпись в кавычках.
    """
    core = re.sub(r"\s+", " ", (core or "")).strip(" ,.;")
    clean_suffix = IMAGE_QUALITY_SUFFIX.strip(", ")
    # Убираем уже добавленные суффиксы, чтобы не дублировать.
    nowater = IMAGE_NOWATERMARK_SUFFIX.strip(", ")
    if clean_suffix in core.lower():
        core = re.sub(
            r",\s*" + re.escape(clean_suffix) + r"\s*$", "", core, flags=re.IGNORECASE
        ).strip(" ,")
    if nowater in core.lower():
        core = re.sub(
            r",\s*" + re.escape(nowater) + r"\s*$", "", core, flags=re.IGNORECASE
        ).strip(" ,")
    full = f"{core}{IMAGE_QUALITY_SUFFIX}{IMAGE_NOWATERMARK_SUFFIX}" if core else clean_suffix + IMAGE_NOWATERMARK_SUFFIX
    if len(full) > IMAGE_PROMPT_MAX_LEN:
        room = IMAGE_PROMPT_MAX_LEN - len(IMAGE_QUALITY_SUFFIX) - len(IMAGE_NOWATERMARK_SUFFIX)
        if room >= 12 and core:
            # Режем по последнему пробелу, не ломая слова/кириллицу.
            if len(core) > room:
                core = core[:room].rsplit(" ", 1)[0]
            full = f"{core}{IMAGE_QUALITY_SUFFIX}{IMAGE_NOWATERMARK_SUFFIX}"
        else:
            full = full[:IMAGE_PROMPT_MAX_LEN].rstrip(" ,")
    return full


# Слова, указывающие на дизайнерскую задачу (объявление, баннер, обложка и т.п.).
_IMAGE_DESIGN_WORDS = (
    "объявление", "объявления", "баннер", "баннера", "афиша", "афишу",
    "обложк", "тик ток", "тикток", "tiktok", "реклам", "реклама",
    "вывеска", "постер", "постера", "логотип", "лого", "карточк",
    "превью", "ютуб", "youtube", "shorts", "reels", "рилс", "сторис",
)


def _is_design_request(normalized: str) -> bool:
    """True, если запрос — дизайнерский (объявление/баннер/обложка/реклама)."""
    low = (normalized or "").lower()
    return any(w in low for w in _IMAGE_DESIGN_WORDS)


_ad_quoted_re = re.compile(r'[«"\u00AB\u00BB\u201E\u201C\u201D]+?\s*([^«"\u00AB\u00BB\u201E\u201C\u201D]+?)\s*[»"\u00BB\u201C\u201D]+')
_ad_marker_re = re.compile(
    r'(?:с надписью|с текстом|надпись|текст|напиши|написать)\s*[«"\'»]?\s*([^«"\'»\n]+?)$'
)


def _extract_quoted_text(normalized: str) -> str:
    """Достаёт русский текст надписи из запроса (в кавычках или после «с надписью»).

    Сначала ищется явно взятая в кавычки строка (напр. "АВТОСЕРВИС 24"), затем —
    текст после слов «с надписью / текст / напиши» до конца фразы. Возвращает
    найденный кириллический текст без кавычек, иначе "".
    """
    low = normalized or ""
    match = _ad_quoted_re.search(low)
    if not match:
        match = _ad_marker_re.search(low)
    if not match:
        return ""
    raw = (match.group(1) or "").strip().strip('"«»„“”\'')
    cleaned = re.sub(r"[^\w\s\u0400-\u04FF-]", "", raw, flags=re.UNICODE).strip()
    if any("\u0400" <= ch <= "\u04FF" for ch in cleaned):
        return cleaned
    return ""


async def _translate_with_llm(normalized: str) -> str:
    """Переводит фразу на английский через лёгкую модель GigaChat-Lite.

    Для дизайнерских запросов (объявления, баннеры, обложки, реклама) просим
    модель оформить качественный рекламный/дизайнерский промпт на английском,
    а русский текст надписи (из кавычек) ОБЯЗАТЕЛЬНО сохранить кириллицей.
    """
    is_design = _is_design_request(normalized)
    russian_label = _extract_quoted_text(normalized)

    if is_design:
        if russian_label:
            system = (
                "Ты — креативный дизайнер рекламных макетов. Опиши на английском языке "
                "для нейросети flux эффектный дизайнерский макет: сцену, фон, типографику "
                "и современное оформление. Стиль: sleek modern advertising poster design, "
                "clean layout, professional graphic design, vibrant studio lighting, "
                "high aesthetic quality. "
                f"ВАЖНО: на макете должен быть крупный чёткий русский текст "
                f'featuring large clean bold Russian Cyrillic typography text "{russian_label}", '
                "no English text, no random letters. Никогда не переводи этот русский текст "
                "на английский — на картинке должна стоять ровно эта русская надпись. "
                "Верни ТОЛЬКО английский промпт, без пояснений."
            )
        else:
            system = (
                "Ты — креативный дизайнер рекламных макетов. Опиши на английском языке "
                "для нейросети flux эффектный дизайнерский макет: сцену, фон, типографику "
                "и современное оформление. Стиль: sleek modern advertising poster design, "
                "clean layout, professional graphic design, vibrant studio lighting, "
                "high aesthetic quality. Если текст на макете не задан — оставь чистый "
                "дизайн без английских букв: no English text, no random letters. "
                "Верни ТОЛЬКО английский промпт, без пояснений."
            )
    else:
        system = (
            "Переведи описание пользователя на английский язык для генератора изображений "
            "flux. Переводь СТРОГО и дословно суть запроса — не добавляй лишних объектов, "
            "персонажей и сюжетов, которых нет в исходной просьбе. Не выдумывай от себя. "
            "Придерживайся ровно того, что просил пользователь (объект, фон, стиль, цвета). "
            "Разрешено добавлять ТОЛЬКО теги чистого качества, именно такие, без других тегов: "
            "highly detailed, sharp focus, realistic lighting, clean composition, 8k resolution, "
            "no watermark, no logo, no artifacts, no distorted anatomy. "
            "Если пользователь просил текст надписи на русском (в кавычках) — НЕ переводи "
            'его, а добавь в промпт: featuring clean Russian Cyrillic text "РУССКИЙ ТЕКСТ", '
            "no English text. Верни ТОЛЬКО английский промпт, без пояснений."
        )

    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": normalized},
    ]
    try:
        out = (
            await gigachat_chat(
                messages,
                timeout=IMAGE_TRANSLATE_TIMEOUT,
                model=IMAGE_TRANSLATE_MODEL,
            )
        ).strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось перевести промпт через %s: %s", IMAGE_TRANSLATE_MODEL, exc)
        return ""
    out = out.strip('" „ “ ”«»\'`').strip()
    out = re.sub(r"^(translation|перевод|english|prompt)\s*[:：-]\s*", "", out, flags=re.IGNORECASE).strip()
    out = out.splitlines()[0].strip() if out else ""
    if not out:
        return ""
    # Промпт может содержать кириллическую надпись в кавычках (это ОК), поэтому
    # отклоняем только пустые/мусорные ответы, а кириллицу оставляем как есть.
    if len(out) < 3:
        return ""
    return out


async def translate_prompt_to_en(prompt: str) -> str:
    """Точно переводит русский запрос в качественный английский промпт.

    Порядок:
      1. Чистим командные слова, пунктуацию и частые опечатки.
      2. Короткий известный предмет берём из словаря — мгновенно, без сети.
      3. Сложную фразу переводим через GigaChat-Lite (таймаут 6 с).
      4. Если перевод не удался — НЕ подставляем случайное слово (вроде house):
         берём безопасный предмет из словаря, иначе нейтральное описание.
    К результату добавляется суффикс качества, длина ограничена 260 символами.
    """
    normalized = _normalize_image_request(prompt)
    if not normalized:
        return _finalize_prompt("detailed artistic illustration")

    has_cyrillic = any("\u0400" <= ch <= "\u04FF" for ch in normalized)
    if not has_cyrillic:
        return _finalize_prompt(normalized)

    tokens = _significant_tokens(normalized)
    subject = _dict_subject(normalized)

    # Простой запрос из одного предмета — словарь, без обращения к сети.
    if subject and len(tokens) <= 1:
        return _finalize_prompt(subject)

    # Сложная фраза — точный перевод через лёгкую модель.
    translated = await _translate_with_llm(normalized)
    if translated:
        return _finalize_prompt(translated)
    if subject:
        return _finalize_prompt(subject)
    return _finalize_prompt("detailed artistic illustration")


def _simplify_en_prompt(prompt: str) -> str:
    """Минимальный безопасный промпт для быстрого повтора Pollinations."""
    p = (prompt or "").strip().lower()
    tokens = [
        t for t in re.split(r"[,\s]+", p)
        if t and t not in {"and", "the", "a", "an", "of", "with", "on", "in", "at"}
    ]
    tokens = [t for t in tokens if not t.startswith(("safe", "family", "quality", "watermark", "logo"))]
    core = " ".join(tokens[:4]) if tokens else "beautiful scene"
    return f"{core}, photorealistic, safe for work, no watermark, no logo, clean edges"


def soften_image_prompt(prompt: str) -> str:
    """Перефразирует запрос в нейтральный художественный стиль.

    Нужно, когда Kandinsky вернул `not_image` (цензурный фильтр на безобидный
    художественный запрос, например «битва рыцарей» или «персонаж игры»). Бот
    не выдаёт сухой отказ, а перефразирует в мягкую digital иллюстрацию и рисует.
    """
    p = (prompt or "").strip()
    return (
        f"a beautiful safe family-friendly digital artwork of {p or 'a fantasy scene'}, "
        f"PG-13, no nudity, no explicit content, fantasy art, cinematic, colorful, "
        f"{IMAGE_QUALITY_TAGS}, no watermark, no logo, clean edges"
    )


# === БЕЗОПАСНЫЙ РЕЖИМ / ФИЛЬТР 18+ (Safe Mode) ===
# Стоп-слова на русском и английском. Проверка идёт СТРОГО по целым словам
# (регулярные выражения с \b...\b), поэтому короткие корни вроде «секс», «гол»
# больше не срабатывают внутри обычных слов («голова», «город», «гонка»,
# «игрушка», glass/grass/class). Здесь остались только реальные 18+ термины.
NSFW_REFUSE_TEXT = (
    "⛔ Извините, я не создаю изображения и тексты категории 18+ или откровенного "
    "содержания. Пожалуйста, напишите безопасный запрос!"
)

# Русские целые слова/точные формы, указывающие на 18+ или насильственный контент.
# Каждый элемент — отдельное слово (не корень), совпадение ищется по границам слова.
_NSFW_RU = (
    "порно", "порн", "порнозапись", "порнография", "порнографический", "эротика",
    "эротический", "эротично", "эротичность", "обнажённая", "обнажённый",
    "обнажённое", "обнажённые", "обнаженная", "обнаженный", "голая", "голый",
    "голую", "голым", "гольём", "ню", "секс", "сексуальный", "сексуальная",
    "сексуально", "сексуальность", "интим", "интимный", "интимная", "интимные",
    "хентай", "хентаи", "раздевается", "раздевайся", "раздевающаяся", "сиськи",
    "сиська", "сиську", "грудь", "груди", "сосок", "соски", "попа", "попка",
    "попку", "задница", "задницу", "вагина", "вагины", "пенис", "пенисы",
    "клитор", "клитора", "мастурбация", "мастурбирует", "оральный", "оральная",
    "анальный", "анальная", "анал", "вагинальный", "изнасилование",
    "изнасиловал", "изнасилован", "садо", "мазохизм", "бдсм", "минет", "шлюха",
    "шлюхи", "жопа", "жопу", "трахает", "трахаться", "трахни",
)

# Английские целые слова (18+). Одно слово — один термин, без коротких корней.
_NSFW_EN = (
    "nsfw", "nude", "nudity", "naked", "porn", "porno", "erotic", "erotica",
    "sex", "sexual", "sexually", "sexiness", "intimate", "hentai", "18+",
    "bikini", "underwear", "lingerie", "stripped", "topless", "explicit",
    "masturbation", "masturbating", "orgy", "anal", "oral", "rape", "gore",
    "violence", "violent", "corpse", "dismember", "bondage", "bdsm", "blowjob",
    "pussy", "dick", "boobs", "boob", "nipple", "nipples", "penis", "vagina",
    "fetish", "dominatrix", "seductive", "provocative",
)

# Предкомпилированные шаблоны поиска по целым словам (границы слова с обеих
# сторон), чтобы не компилировать регулярки на каждый запрос.
_NSFW_RU_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(w) for w in _NSFW_RU) + r")\b",
    re.IGNORECASE,
)
_NSFW_EN_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(w) for w in _NSFW_EN) + r")\b",
    re.IGNORECASE,
)


def is_nsfw_or_prohibited(text: str) -> bool:
    """Возвращает True, если запрос содержит 18+ / откровенный / насильственный контент.

    Проверка идёт строго по ЦЕЛЫМ словам (через \\b...\\b), а не по вхождению
    короткого корня. Так «голова», «город», «гонка», «игрушка», glass, grass,
    class и прочие обычные слова больше не срабатывают как запрещённые.
    """
    if not text:
        return False
    low = text.lower()
    if _NSFW_RU_RE.search(low):
        return True
    if _NSFW_EN_RE.search(low):
        return True
    return False


# === ГОЛОС: РАСПОЗНАВАНИЕ ЧЕРЕZ GIGACHAT ===
_AUDIO_SIGNATURES = (
    (b"OggS", "audio/ogg", "ogg"),
    (b"fLaC", "audio/flac", "flac"),
    (b"ID3", "audio/mp3", "mp3"),
    (b"RIFF", "audio/x-wav", "wav"),
    (b"\xff\xf3", "audio/mp3", "mp3"),
    (b"\xff\xfb", "audio/mp3", "mp3"),
    (b"\xff\xf1", "audio/mp3", "mp3"),
)

TRANSCRIBE_PROMPT = (
    "Ниже — голосовое сообщение. Распознай речь и верни ТОЛЬКО её точный текст "
    "без пояснений, переводов, оценок и продолжения разговора. "
    "Если разобрать слова невозможно, верни одну фразу: НЕРАЗБОРЧИВО"
)


def detect_audio_mime(data: bytes) -> tuple[str, str]:
    """(MIME, расширение) по сигнатуре. GigaChat принимает ogg/opus/mp3/m4a/wav/webm."""
    for sig, mime, ext in _AUDIO_SIGNATURES:
        if data.startswith(sig):
            if mime == "audio/ogg":
                # Внутри Ogg лежит и Opus, и Vorbis: судим по содержимому.
                head = data[:200]
                if b"opus" in head:
                    return "audio/opus", "opus"
                return "audio/ogg", "ogg"
            if mime == "audio/x-wav" and data[8:12] != b"WAVE":
                continue
            return mime, ext
    if data[4:8] == b"ftyp":
        brand = data[8:12]
        if b"M4A" in brand or b"mp4" in brand:
            return "audio/x-m4a", "m4a"
        return "audio/mp4", "mp4"
    if data[:4] == b"\x1a\x45\xdf\xa3":  # EBML — это Matroska/WebM
        return "audio/webm", "webm"
    # Без подписи отдаём ogg: голосовые в мессенджерах почти всегда Opus в Ogg.
    return "audio/opus", "ogg"


async def transcribe_gigachat(audio: bytes) -> tuple[str, str]:
    """Распознаёт голосовое. Возвращает (текст, причина отказа)."""
    mime, ext = detect_audio_mime(audio)
    file_id = await gigachat_upload_file(audio, f"voice.{ext}", mime)
    if not file_id:
        return "", "upload"
    try:
        content = await gigachat_chat(
            [{"role": "user", "content": TRANSCRIBE_PROMPT, "attachments": [file_id]}],
            function_call="auto",
            timeout=VOICE_TIMEOUT,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("GigaChat Audio: распознавание не удалось: %s", exc)
        return "", "error"
    finally:
        await gigachat_delete_file(file_id)

    text = re.sub(r"\s+", " ", content).strip()
    if not text or "НЕРАЗБОРЧИВО" in text.upper():
        return "", "empty"
    return text[:3000], ""


# === GOOGLE ТАБЛИЦЫ: ЖУРНАЛ ЗАЯВОК И ОТЗЫВОВ (НЕОБЯЗАТЕЛЬНО) ===
_google_state: dict = {"creds": None, "token": "", "token_exp": datetime.min, "checked": False}
# Ссылки на фоновые задачи: без них event loop может собрать их до завершения.
_bg_tasks: set = set()


def _spawn(coro) -> None:
    """Запускает задачу из обработчика, не роняя его, если цикла нет (тесты)."""
    if coro is None:
        return
    try:
        task = asyncio.create_task(coro)
    except RuntimeError:
        coro.close()
        return
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


def _google_credentials():
    """Собирает credentials сервисного аккаунта. None, если Google не настроен.

    Переменная GOOGLE_SERVICE_ACCOUNT_JSON принимает и путь к файлу, и сам JSON.
    Отсутствие файла, ключа или библиотеки — не ошибка: бот работает без журнала.
    """
    if not GOOGLE_SHEET_ID or not GOOGLE_SERVICE_ACCOUNT_JSON:
        return None
    try:
        from google.oauth2 import service_account
    except ImportError:
        if not _google_state["checked"]:
            logger.info("Библиотека google-auth не установлена — журнал в Google Таблицы отключён")
        return None

    raw = GOOGLE_SERVICE_ACCOUNT_JSON
    try:
        if os.path.isfile(raw):
            creds = service_account.Credentials.from_service_account_file(raw, scopes=[GOOGLE_SHEETS_SCOPE])
        else:
            info = json.loads(raw)
            creds = service_account.Credentials.from_service_account_info(info, scopes=[GOOGLE_SHEETS_SCOPE])
        return creds
    except Exception as exc:  # noqa: BLE001
        logger.warning("Google Таблицы: не удалось прочитать ключ сервисного аккаунта: %s", exc)
        return None


def _google_access_token() -> str:
    """Обновляет Bearer-токен по мере истечения. Синхронная часть — в потоке."""
    from google.auth.transport.requests import Request

    if _google_state["creds"] is None:
        _google_state["creds"] = _google_credentials()
    creds = _google_state["creds"]
    if creds is None:
        return ""
    if _google_state["token"] and datetime.now() < _google_state["token_exp"]:
        return _google_state["token"]
    try:
        creds.refresh(Request())
    except Exception as exc:  # noqa: BLE001
        logger.warning("Google Таблицы: токен не получен: %s", exc)
        return ""
    _google_state["token"] = creds.token
    # Токены Google живут час; страхуемся запасом.
    _google_state["token_exp"] = datetime.now() + timedelta(minutes=50)
    return creds.token


async def google_log(tab: str, row: list) -> bool:
    """Добавляет строку в лист. Тихо ничего не делает, если Google не настроен."""
    if not GOOGLE_SHEET_ID:
        return False
    token = await asyncio.to_thread(_google_access_token)
    if not token:
        return False
    range_ref = urllib.parse.quote(f"{tab}!A1", safe="!:")
    url = (
        f"https://sheets.googleapis.com/v4/spreadsheets/{GOOGLE_SHEET_ID}"
        f"/values/{range_ref}:append?valueInputOption=USER_ENTERED&insertDataOption=INSERT_ROWS"
    )
    body = {"values": [["" if cell is None else str(cell) for cell in row]]}
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(url, headers={"Authorization": f"Bearer {token}"}, json=body)
            if resp.status_code not in (200, 201):
                logger.warning("Google Таблицы: HTTP %s: %.180s", resp.status_code, resp.text)
                return False
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("Google Таблицы: строка не записана: %s", exc)
        return False


def log_payment_sheet(payment_id: str, user_id: int, item_type: str, amount: int, status: str) -> None:
    """Фоновая запись заявки в Google: не должна влиять на ответ вебхуку."""
    if not GOOGLE_SHEET_ID:
        return
    row = [datetime.now().strftime("%Y-%m-%d %H:%M:%S"), payment_id, user_id, item_type,
           f"{amount} RUB", status, BOT_NAME]
    _spawn(google_log(GOOGLE_TAB_PAYMENTS, row))


def log_review_sheet(user_id: int, rating: int | None, text: str, source: str) -> None:
    if not GOOGLE_SHEET_ID:
        return
    row = [datetime.now().strftime("%Y-%m-%d %H:%M:%S"), user_id,
           "" if rating is None else rating, text, source, BOT_NAME]
    _spawn(google_log(GOOGLE_TAB_REVIEWS, row))


async def create_yookassa_payment(user_id: int, item_type: str, amount: int, description: str) -> str:
    if not YOOKASSA_SHOP_ID or not YOOKASSA_SECRET_KEY:
        return ""
    payment_id_local = str(uuid.uuid4())
    auth = (YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY)
    headers = {"Idempotence-Key": payment_id_local, "Content-Type": "application/json"}
    payload = {
        "amount": {"value": f"{amount}.00", "currency": "RUB"},
        "confirmation": {"type": "redirect", "return_url": f"{PUBLIC_URL}/success"},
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

    with db() as conn:
        conn.execute(
            "INSERT INTO payments (payment_id, user_id, item_type, amount, status, created_at) VALUES (?, ?, ?, ?, 'pending', ?)",
            (yk_id, user_id, item_type, amount, datetime.now().isoformat())
        )
    return confirm_url


async def verify_yookassa_payment(payment_id: str) -> dict | None:
    """Перепроверяет платёж напрямую в API: тело вебхука подделывается тривиально."""
    if not YOOKASSA_SHOP_ID or not YOOKASSA_SECRET_KEY:
        return None
    auth = (YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY)
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(f"https://api.yookassa.ru/v3/payments/{payment_id}", auth=auth)
        if resp.status_code != 200:
            return None
        return resp.json()


# === ВОЗВРАТ СРЕДСТВ ===
def get_last_successful_payment(user_id: int) -> dict | None:
    """Последний успешно оплаченный платёж пользователя (или его активная подписка)."""
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM payments WHERE user_id = ? AND status = 'succeeded' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (user_id,),
        ).fetchone()
    return dict(row) if row else None


def _refund_fits_period(payment: dict) -> bool:
    """В пределах ли окна автовозврата платёж (по дате успешной оплаты)."""
    if REFUND_PERIOD_HOURS <= 0:
        return True
    try:
        created = datetime.fromisoformat(payment.get("created_at"))
    except (TypeError, ValueError):
        created = datetime.now()
    return (datetime.now() - created) <= timedelta(hours=REFUND_PERIOD_HOURS)


async def create_yookassa_refund(payment_id: str, amount: int, user_id: int) -> tuple[bool, str]:
    """Оформляет возврат в ЮKassa POST /v3/refunds.

    Возвращает (успех, сообщение об ошибке).
    """
    if not YOOKASSA_SHOP_ID or not YOOKASSA_SECRET_KEY:
        return False, "Ключи ЮKassa не настроены"
    auth = (YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY)
    headers = {"Idempotence-Key": str(uuid.uuid4()), "Content-Type": "application/json"}
    payload = {
        "amount": {"value": f"{amount}.00", "currency": "RUB"},
        "payment_id": payment_id,
        "description": f"Возврат по заявке пользователя {user_id}",
    }
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                "https://api.yookassa.ru/v3/refunds", auth=auth, headers=headers, json=payload
            )
            if resp.status_code >= 400:
                logger.error("ЮKassa: возврат не создан, HTTP %s: %.200s", resp.status_code, resp.text)
                return False, f"ЮKassa ответила ошибкой ({resp.status_code})"
            return True, ""
    except Exception as exc:  # noqa: BLE001
        logger.error("ЮKassa: ошибка оформления возврата: %s", exc)
        return False, f"Сеть/сервис недоступен ({exc})"


def cancel_active_subscription(user_id: int, item_type: str) -> str:
    """Отменяет активную подписку/разовые роли в БД после возврата.

    item_type — тип оплаченной позиции (basic/premium/mode:<key>).
    Возвращает описание того, что было отменено.
    """
    with db() as conn:
        user = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if not user:
            return ""
        user = dict(user)
        changed: list[str] = []
        if user["plan"] in ("basic", "premium", "express"):
            conn.execute(
                "UPDATE users SET plan = 'free', plan_until = NULL WHERE user_id = ?", (user_id,)
            )
            changed.append(f"подписка {user['plan'].upper()}")
        if isinstance(item_type, str) and item_type.startswith("mode:"):
            m_key = item_type.split(":", 1)[1]
            modes = json.loads(user.get("unlocked_modes") or "[]")
            if m_key in modes:
                modes.remove(m_key)
                conn.execute(
                    "UPDATE users SET unlocked_modes = ? WHERE user_id = ?",
                    (json.dumps(modes), user_id),
                )
                changed.append("разовая PRO-роль")
    if changed:
        return " — отменено: " + ", ".join(changed)
    return ""


def requires_admin_refund(payment: dict) -> bool:
    """Нужна ли ручная проверка администратором."""
    if _refund_fits_period(payment):
        return not AUTO_REFUND or not YOOKASSA_SHOP_ID or not YOOKASSA_SECRET_KEY
    # Вне окна автовозврата всегда запрашиваем администратора.
    return True


async def process_refund_for_user(user_id: int, payment: dict, reason: str) -> dict:
    """Проводит возврат по выбранному платежу.

    Возвращает {"kind": "done"|"manual"|"failed", "text": str}.
    """
    goal = payment.get("item_type", "")
    if requires_admin_refund(payment):
        with db() as conn:
            conn.execute(
                "INSERT INTO refunds (user_id, payment_id, amount, reason, status, requested_at) "
                "VALUES (?, ?, ?, ?, 'pending', ?)",
                (user_id, payment.get("payment_id"), payment.get("amount"), reason,
                 datetime.now().isoformat()),
            )
        # Заявка администратору уже отправляется в обработчике; здесь только запись в БД.
        return {"kind": "manual", "text": ""}

    ok, msg = await create_yookassa_refund(payment["payment_id"], payment["amount"], user_id)
    if not ok:
        with db() as conn:
            conn.execute(
                "INSERT INTO refunds (user_id, payment_id, amount, reason, status, requested_at, "
                "decided_at, decided_by, balance_kept) "
                "VALUES (?, ?, ?, ?, 'failed', ?, ?, ?, 1)",
                (user_id, payment.get("payment_id"), payment.get("amount"), reason,
                 datetime.now().isoformat(), datetime.now().isoformat(), user_id),
            )
        return {"kind": "failed", "text": msg}

    dome = cancel_active_subscription(user_id, item_type=goal)
    with db() as conn:
        conn.execute(
            "INSERT INTO refunds (user_id, payment_id, amount, reason, status, requested_at, "
            "decided_at, decided_by, balance_kept) "
            "VALUES (?, ?, ?, ?, 'refunded', ?, ?, ?, 0)",
            (user_id, payment.get("payment_id"), payment.get("amount"), reason,
             datetime.now().isoformat(), datetime.now().isoformat(), user_id),
        )
    return {"kind": "done", "text": dome}
    with db() as conn:
        conn.execute(
            "INSERT INTO refunds (user_id, payment_id, amount, reason, status, requested_at, "
            "decided_at, decided_by, balance_kept) "
            "VALUES (?, ?, ?, ?, 'refunded', ?, ?, ?, 0)",
            (user_id, payment.get("payment_id"), payment.get("amount"), reason,
             datetime.now().isoformat(), datetime.now().isoformat(), user_id),
        )
    return {"kind": "done", "text": dome}


# === ЧАСТЬ 4: ИНТЕРАКТИВНЫЕ КНОПКИ И ВИТРИНА БЕЗ КОМАНД ===
def build_main_menu_attachment(user_id: int = 0):
    # «Генеральная уборка»: только главные функции. Строго по 2 кнопки в ряд,
    # без пустых рядов — новый пользователь сразу видит суть.
    buttons = [
        [
            CallbackButton(text="📄 Документ Word", payload="doc:open"),
            CallbackButton(text="🎁 +3 дня бесплатно", payload="open_refer"),
        ],
        [
            CallbackButton(text="⏳ Мой доступ", payload="open_profile"),
            CallbackButton(text="💎 Тарифы и подписка", payload="open_tariffs"),
        ],
        [
            CallbackButton(text="📊 Мой баланс", payload="my_balance"),
            CallbackButton(text="💎 Тарифы / Купить запросы", payload="open_tariffs_shop"),
        ],
    ]
    # Убираем пустые ячейки (для обычного пользователя последний ряд без админ-кнопки).
    if is_admin(user_id):
        admin_row = [[CallbackButton(text="⚙️ Админ-панель", payload="admin_panel")]]
        buttons.extend(admin_row)
    buttons = [row for row in buttons if any(b is not None for b in row)]
    buttons = [[b for b in row if b is not None] for row in buttons]
    buttons = [row for row in buttons if any(b is not None for b in row)]
    buttons = [[b for b in row if b is not None] for row in buttons]

    return ButtonsPayload(buttons=buttons).pack()


def build_more_submenu_attachment():
    """Подменю «🧾 Ещё»: бонус, отзывы, новый диалог, топ-10, оставить отзыв."""
    return ButtonsPayload(buttons=[
        [
            CallbackButton(text="🎁 Забрать бонус", payload="daily_bonus"),
            CallbackButton(text="👥 Пригласить другу", payload="open_refer"),
        ],
        [
            CallbackButton(text="🌟 Отзывы", payload="open_reviews"),
            CallbackButton(text="📝 Оставить отзыв", payload="review:ask"),
        ],
        [
            CallbackButton(text="🏆 Топ-10", payload="open_leaders"),
            CallbackButton(text="📚 Рейтинг знатоков", payload="quiz_leaders"),
        ],
        [
            CallbackButton(text="⏰ Напоминание", payload="reminder:ask"),
            CallbackButton(text="🧹 Новый диалог", payload="clear_history", intent=Intent.NEGATIVE),
        ],
        [
            CallbackButton(text="🎯 Главное меню", payload="main_menu"),
        ],
    ]).pack()


def build_tariffs_attachment(user_id: int = 0):
    # Лимиты MAX: до 7 кнопок в ряду, подпись 1–128 знаков, payload до 1024.
    # По две кнопки в ряду — витрина читается как таблица, а не как лента.
    buttons = [
        [
            CallbackButton(text=f"🔥 Экспресс (3 дн.) — {get_price_express()} ₽", payload="buy_express", intent=Intent.NEGATIVE),
            CallbackButton(
                text=f"👑 Максимум — {get_price_premium()} ₽/мес",
                payload="buy_premium",
                intent=Intent.POSITIVE,
            ),
        ],
        [
            CallbackButton(text=f"⚡ Базовый — {get_price_basic()} ₽/мес", payload="buy_basic"),
            CallbackButton(text=f"💼 Бизнес навсегда — {get_price_mode()} ₽", payload="select_mode:business"),
        ],
        [
            CallbackButton(text=f"📱 Соцсети навсегда — {get_price_mode()} ₽", payload="select_mode:smm_creator"),
            CallbackButton(text="🌟 Отзывы", payload="open_reviews"),
        ],
        [
            CallbackButton(text="🎭 Все роли", payload="open_modes"),
            CallbackButton(text="🔙 В главное меню", payload="main_menu"),
        ],
    ]
    return ButtonsPayload(buttons=buttons).pack()


def build_modes_attachment(user: dict):
    unlocked = json.loads(user.get("unlocked_modes") or "[]")
    admin_flag = is_admin(user["user_id"])
    buttons = []
    # «Генеральная уборка»: в списке ролей показываем только базового помощника
    # и 1–2 практичных режима. Остальные внутренние ключи CHARACTERS остаются
    # рабочими для совместимости, но не «шумят» в интерфейсе.
    recommended = ("psychologist", "business")
    for key, val in CHARACTERS.items():
        if key not in recommended and not admin_flag:
            continue
        label = val["btn"]
        if val["is_pro"]:
            has_access = admin_flag or user["plan"] in ("trial", "premium", "express") or key in unlocked
            if user["active_mode"] == key:
                prefix = "✅ "
            elif admin_flag:
                prefix = "👑 "
            elif user["plan"] == "trial":
                prefix = "🎁 "
            elif has_access:
                prefix = "🔓 "
            else:
                prefix = f"🔒{get_price_mode()}₽ "
        else:
            prefix = "✅ " if user["active_mode"] == key else ""
        buttons.append([CallbackButton(text=f"{prefix}{label}", payload=f"select_mode:{key}")])

    buttons.append([
        CallbackButton(text="💎 Тарифы", payload="open_tariffs"),
        CallbackButton(text="⬅️ Меню", payload="main_menu")
    ])
    return ButtonsPayload(buttons=buttons).pack()


def _rub(value: float) -> str:
    """Цена в рублях: целые без копеек, дробные — с запятой."""
    if abs(value - round(value)) < 0.05:
        return str(round(value))
    return f"{value:.2f}".replace(".", ",")


def _plan_days() -> int:
    """Срок действия платных тарифов в днях (используется и в ЮKassa, и в витрине)."""
    return 30


def get_tariffs_showcase(user: dict) -> str:
    """Витрина тарифов: карточки с честными цифрами и живым счётчиком триала.

    Подаём сравнительно, простым языком: что даёт Пробный, Базовый и Максимум.
    Цены и кнопки оплаты ЮKassa берутся из тех же констант, что и в pay-хендлере.
    """
    days = _plan_days()
    basic_mode_count = sum(1 for v in CHARACTERS.values() if not v["is_pro"])
    pro_mode_count = PRO_MODE_COUNT
    free_monthly = FREE_AFTER_TRIAL_LIMIT * days
    basic_per_day = _rub(get_price_basic() / days)
    premium_per_day = _rub(get_price_premium() / days)
    growth = BASIC_MONTHLY_LIMIT // free_monthly if free_monthly else 0

    plan_names = {
        "trial": f"🎁 Пробный · осталось: {trial_countdown(user)['text'] if user.get('plan')=='trial' and user.get('trial_until') else 'активен'}",
        "free": f"🆓 Без подписки · нужен тариф",
        "basic": f"⚡ Базовый · до {format_dt_ru(user.get('plan_until'))}",
        "express": f"🔥 Экспресс · до {format_dt_ru(user.get('plan_until'))}",
        "premium": f"👑 Максимум · до {format_dt_ru(user.get('plan_until'))}",
    }
    current_plan = (
        "👑 Владелец · полный безлимит"
        if is_admin(user["user_id"])
        else plan_names.get(user["plan"], user["plan"])
    )

    rule = "━" * 22
    lines = [
        f"💎 **Тарифы {BOT_NAME}** — выбирай, что тебе по душе",
        rule,
        f"Твой статус: {current_plan}",
        trial_counter_line(user),
        rule,
        "",
        "🎁 **ПРОБНЫЙ — 7 дней бесплатно, 0 ₽**",
        "• Всё, что нужно, чтобы попробовать бота",
        f"• до {TRIAL_DAILY_LIMIT} сообщений в день",
        f"• открыты все {pro_mode_count} PRO-ролей",
        "• картинки и голосовые отвечают сразу",
        "• включается сам при первом входе",
        "",
        "⚡ **БАЗОВЫЙ — {price} ₽ за {days} дней**".format(price=get_price_basic(), days=days),
        "• для тех, кто пишет каждый день по чуть-чуть",
        f"• {BASIC_MONTHLY_LIMIT} сообщений в месяц (≈ в {growth} раз больше бесплатного)",
        f"• это {basic_per_day} ₽ в день",
        f"• {basic_mode_count} базовых собеседников + картинки + голосовые",
        "",
        "👑 **МАКСИМУМ — {price} ₽ за {days} дней**".format(price=get_price_premium(), days=days),
        "• полный безлимит на сообщения — хоть ночью, хоть каждый день",
        f"• все {pro_mode_count} PRO-ролей: Бизнес, Соцсети, Авито, TikTok, ",
        "  Маркетолог, Репетитор, Резюме, Код",
        "• картинки и голосовые без дневных пауз",
        f"• это {premium_per_day} ₽ в день — выгоднее всего",
        "",
        "🔥 **ЭКСПРЕСС — {price} ₽ на 3 дня**".format(price=get_price_express()),
        "• мини-тариф «на выходные» или под срочную задачу",
        "• полный доступ: текст без лимита, память диалога, картинки Kandinsky",
        "• никаких ограничений и пауз — всё как в Максимуме",
        f"• это {_rub(get_price_express() / TARIFF_UNLIM_DAYS)} ₽ в день",
        "",
        "🧩 **Любая PRO-роль отдельно — {mode} ₽ навсегда**".format(mode=get_price_mode()),
        "• платишь один раз — доступ остаётся навсегда",
        "• если нужен один конкретный специалист",
        "",
        rule,
        "💳 Как оплатить: просто жми кнопку тарифа — счёт придёт в этот чат,",
        "   оплата картой, СБП или кошельком через ЮKassa.",
        "🔁 Продление прибавляет дни — ничего не сгорает.",
        "🌸 Бонус за вход и приглашённые друзья работают на любом тарифе.",
        "",
        "👇 Жми кнопку — счёт придёт сразу:",
    ]
    return "\n".join(lines)


# === СБОР ОБРАТНОЙ СВЯЗИ ===
def save_feedback(user_id: int, rating: int | None = None, text: str = "", source: str = "button") -> int:
    """Сохраняет оценку или отзыв. Отзыв с достаточной длиной публикуется сразу."""
    text = (text or "").strip()[:1000]
    published = 1 if len(text) >= FEEDBACK_MIN_LENGTH else 0
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO feedback (user_id, rating, text, source, published, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, rating, text, source, published, datetime.now().isoformat()),
        )
        feedback_id = int(cur.lastrowid or 0)
    if text:
        logger.info("Отзыв сохранён: user_id=%s, длина=%d, опубликован=%s", user_id, len(text), published)
        log_review_sheet(user_id, rating, text, source)
    return feedback_id


def set_awaiting_draw(user_id: int, waiting: bool) -> None:
    """Режим рисования: следующее сообщение — описание картинки."""
    with db() as conn:
        conn.execute("UPDATE users SET awaiting_draw = ? WHERE user_id = ?", (1 if waiting else 0, user_id))


def set_awaiting_review(user_id: int, waiting: bool) -> None:
    with db() as conn:
        conn.execute("UPDATE users SET awaiting_review = ? WHERE user_id = ?", (1 if waiting else 0, user_id))


def get_published_reviews(limit: int = 6) -> list[dict]:
    """Настоящие отзывы пользователей из базы — других в разделе нет."""
    with db() as conn:
        rows = conn.execute(
            "SELECT f.id, f.user_id, f.rating, f.text, f.created_at, u.first_name, u.username "
            "FROM feedback f LEFT JOIN users u ON u.user_id = f.user_id "
            "WHERE f.published = 1 AND LENGTH(TRIM(f.text)) >= ? "
            "ORDER BY f.id DESC LIMIT ?",
            (FEEDBACK_MIN_LENGTH, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def count_published_reviews() -> int:
    with db() as conn:
        return int(conn.execute(
            "SELECT COUNT(*) FROM feedback WHERE published = 1 AND LENGTH(TRIM(text)) >= ?",
            (FEEDBACK_MIN_LENGTH,),
        ).fetchone()[0])


def stars_for(rating) -> str:
    """Звёзды по оценке пользователя; без оценки — без звёзд, чтобы не выдумывать."""
    if rating == 1:
        return "★★★★★"
    if rating == -1:
        return "★★☆☆☆"
    return "💬"


def feedback_stats() -> str:
    """Сводка по обратной связи для владельца."""
    with db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM feedback").fetchone()[0]
        good = conn.execute("SELECT COUNT(*) FROM feedback WHERE rating = 1").fetchone()[0]
        bad = conn.execute("SELECT COUNT(*) FROM feedback WHERE rating = -1").fetchone()[0]
        texts = conn.execute("SELECT COUNT(*) FROM feedback WHERE published = 1").fetchone()[0]
        last = [dict(r) for r in conn.execute(
            "SELECT f.user_id, f.text, f.created_at, u.first_name FROM feedback f "
            "LEFT JOIN users u ON u.user_id = f.user_id "
            "WHERE LENGTH(TRIM(COALESCE(f.text, ''))) > 0 ORDER BY f.id DESC LIMIT 5"
        ).fetchall()]
    lines = [
        f"🌟 **Обратная связь {BOT_NAME}**\n",
        f"• Оценок всего: **{total}** (👍 {good} / 👎 {bad})",
        f"• Публикуемых отзывов: **{texts}**\n",
        "📝 **Последние отзывы:**",
    ]
    if not last:
        lines.append("• Пока никто не написал.")
    for item in last:
        when = format_dt_ru(item.get("created_at"))
        name = item.get("first_name") or str(item.get("user_id"))
        lines.append(f"• **{name}** ({when}): {item['text'][:180]}")
    return "\n".join(lines)


# === АДМИН: БАН / РАЗБАН / ВЫДАЧА ПОДПИСКИ ===
def set_user_ban(user_id: int, banned: bool) -> bool:
    if is_admin(user_id):
        return False  # нельзя забанить самого админа
    with db() as conn:
        cur = conn.execute(
            "UPDATE users SET is_banned = ? WHERE user_id = ?", (1 if banned else 0, user_id)
        )
        return cur.rowcount == 1


def find_user_by_username_or_id(query: str) -> dict | None:
    """Ищет пользователя по числовому ID, никнейму (@user / ivan) или имени.

    Приоритет: точный ID > никнейм > имя (регистронезависимо, без @). Админа
    вернуть нельзя (защита ADMIN_ID от бана). Возвращает row-словарь или None.
    """
    q = (query or "").strip().lstrip("@").strip()
    if not q:
        return None
    with db() as conn:
        if q.isdigit():
            row = conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (int(q),)
            ).fetchone()
        else:
            # Ищем точный ник, потом частичное совпадение по нику или имени.
            row = conn.execute(
                "SELECT * FROM users WHERE LOWER(username) = LOWER(?) LIMIT 1", (q,)
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT * FROM users WHERE username LIKE ? OR LOWER(first_name) = LOWER(?) "
                    "LIMIT 1",
                    (f"%{q}%", q),
                ).fetchone()
        if not row:
            return None
        user_id = int(row["user_id"])
        if is_admin(user_id):
            return None  # нельзя банить администратора
        return dict(row)


def grant_subscription(user_id: int, days: int) -> str:
    """Выдаёт/продлевает подписку (полный безлимит, как Максимум) на N дней.

    При пути days == 0 выдаётся безлимит до 2099 года (символ ♾).
    """
    with db() as conn:
        row = conn.execute("SELECT plan_until FROM users WHERE user_id = ?", (user_id,)).fetchone()
        base = datetime.now()
        if row and row["plan_until"]:
            try:
                base = max(base, datetime.fromisoformat(row["plan_until"]))
            except (TypeError, ValueError):
                base = datetime.now()
        if days <= 0:
            until = datetime(2099, 12, 31, 23, 59).isoformat()
        else:
            until = (base + timedelta(days=days)).isoformat()
        conn.execute(
            "UPDATE users SET plan = 'premium', plan_until = ? WHERE user_id = ?",
            (until, user_id),
        )
    return until


def grant_trial(user_id: int, days: int | None = None) -> str:
    """Выдаёт/перезаписывает пробный период на N дней (по умолчанию TRIAL_DAYS).

    Используется в админке: сброс/выдача 7-дневного триала конкретному
    пользователю. Возвращает ISO-строку даты окончания триала.
    """
    days = TRIAL_DAYS if days is None else max(int(days), 1)
    until = (datetime.now() + timedelta(days=days)).isoformat()
    with db() as conn:
        conn.execute(
            "UPDATE users SET plan = 'trial', trial_until = ?, trial_warned = 0, "
            "trial_expired_notified = 0, winback_sent = 0 WHERE user_id = ?",
            (until, user_id),
        )
    return until


def record_event(kind: str, detail: str = ""):
    with db() as conn:
        conn.execute(
            "INSERT INTO bot_events (kind, detail, created_at) VALUES (?, ?, ?)",
            (kind, detail, datetime.now().isoformat()),
        )


# === ПРОМОКОДЫ ===
def create_promocode(code: str, bonus_days: int, max_uses: int = 1, expires_at: str = "") -> str:
    code = (code or "").strip().upper()
    if not code:
        return "empty"
    bonus_days = max(int(bonus_days or 0), 0)
    expires_at = (expires_at or "").strip() or None
    with db() as conn:
        exists = conn.execute("SELECT 1 FROM promocodes WHERE code = ?", (code,)).fetchone()
        if exists:
            return "exists"
        conn.execute(
            "INSERT INTO promocodes (code, bonus_days, max_uses, used_count, expires_at, created_at) "
            "VALUES (?, ?, ?, 0, ?, ?)", (code, bonus_days, max_uses, expires_at, datetime.now().isoformat()),
        )
    return "ok"


def apply_promocode(user: dict, code: str) -> str:
    """Активирует промокод для пользователя. Возвращает текст-результат."""
    code = (code or "").strip().upper()
    if not code:
        return "❌ Промокод не распознан."
    used = json.loads(user.get("used_promocodes") or "[]")
    if code in used:
        return "❌ Ты уже активировал(а) этот промокод."
    with db() as conn:
        row = conn.execute("SELECT * FROM promocodes WHERE code = ?", (code,)).fetchone()
        if not row:
            return "❌ Такого промокода не существует."
        if row["expires_at"]:
            try:
                exp = datetime.fromisoformat(row["expires_at"])
                if datetime.now() > exp:
                    return "❌ Срок действия этого промокода истёк."
            except (TypeError, ValueError):
                pass
        if int(row["used_count"]) >= int(row["max_uses"]):
            return "❌ Лимит активаций этого промокода исчерпан."
        bonus_days = int(row["bonus_days"])
        conn.execute(
            "UPDATE promocodes SET used_count = used_count + 1 WHERE code = ?", (code,)
        )
        used.append(code)
        conn.execute(
            "UPDATE users SET used_promocodes = ? WHERE user_id = ?",
            (json.dumps(used), user["user_id"]),
        )
    # Продлеваем подписку (как Максимум) или выдаём новую — отдельным соединением,
    # чтобы не держать блокировку открытой.
    grant_subscription(user["user_id"], bonus_days)
    track_usage(user["user_id"], "promo")
    # Уведомление владельцу (имя + @ник) — в фоне, т.к. функция синхронная.
    try:
        _spawn(notify_admin_promo(user["user_id"], code))
    except Exception:  # noqa: BLE001
        pass
    if bonus_days > 0:
        return f"🎟 Промокод **{code}** активирован! Начислено **+{bonus_days} дн.** к подписке. 🎁"
    return f"🎟 Промокод **{code}** активирован! 🎁"


def get_promocode_list() -> str:
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT code, bonus_days, max_uses, used_count, expires_at, created_at "
            "FROM promocodes ORDER BY created_at DESC LIMIT 20"
        ).fetchall()]
    if not rows:
        return "🎟 Промокодов пока нет."
    lines = ["🎟 **Созданные промокоды:**"]
    for r in rows:
        exp = ""
        if r.get("expires_at"):
            try:
                exp_dt = datetime.fromisoformat(r["expires_at"])
                exp = " · ❌ истёк" if datetime.now() > exp_dt else f" · до {exp_dt.strftime('%d.%m.%Y')}"
            except (TypeError, ValueError):
                exp = ""
        lines.append(
            f"• `{r['code']}` · +{r['bonus_days']} дн. · активаций {r['used_count']}/{r['max_uses']}{exp}"
        )
    return "\n".join(lines)


def get_promocode_rows(limit: int = 12) -> list[dict]:
    """Список промокодов для клавиатуры удаления."""
    with db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT code, bonus_days, max_uses, used_count "
            "FROM promocodes ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()]


def delete_promocode(code: str) -> bool:
    """Удаляет промокод из SQLite. Возвращает True, если запись существовала."""
    code = (code or "").strip().upper()
    if not code:
        return False
    with db() as conn:
        cur = conn.execute("DELETE FROM promocodes WHERE code = ?", (code,))
        return cur.rowcount > 0


def build_promo_delete_attachment():
    """Клавиатура со списком промокодов для удаления и кнопкой назад."""
    rows = []
    for p in get_promocode_rows():
        code = p["code"]
        label = f"❌ {code} (+{p['bonus_days']} дн., {p['used_count']}/{p['max_uses']})"
        rows.append([CallbackButton(text=label, payload=f"admin_promo_del:{code}")])
    rows.append([CallbackButton(text="⬅️ Админ-панель", payload="admin_stats")])
    return ButtonsPayload(buttons=rows).pack()
REVIEWS_PAGE_SIZE = 5


def get_reviews_page(page: int = 1, size: int = REVIEWS_PAGE_SIZE) -> list[dict]:
    """Страница отзывов для админа (по id, свежие сверху)."""
    page = max(int(page or 1), 1)
    offset = (page - 1) * size
    with db() as conn:
        rows = conn.execute(
            "SELECT f.id, f.user_id, f.rating, f.text, f.source, f.published, f.created_at, "
            "u.first_name, u.username FROM feedback f "
            "LEFT JOIN users u ON u.user_id = f.user_id "
            "ORDER BY f.id DESC LIMIT ? OFFSET ?",
            (size, offset),
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) FROM feedback").fetchone()[0]
    return [dict(r) for r in rows], int(total)


def delete_review(review_id: int, user_id: int) -> bool:
    """Удаляет отзыв из БД. Возвращает True, если запись реально удалена.

    Защита на уровне данных: удаление возможно ТОЛЬКО для владельца (ADMIN_ID).
    """
    if not is_admin(user_id):
        return False
    with db() as conn:
        cur = conn.execute("DELETE FROM feedback WHERE id = ?", (review_id,))
        return cur.rowcount == 1


def get_reviews_page_text(page_items: list[dict], page: int, total: int) -> str:
    """Текстовое представление страницы отзывов для админа."""
    if not page_items:
        return "🗑 **Отзывы** — в базе пока пусто."
    lines = [f"🗑 **Управление отзывами** · страница {page} · всего: {total}"]
    for r in page_items:
        rid = r["id"]
        who = (r.get("first_name") or "Без имени")[:40] + (
            f" (@{r['username']})" if r.get("username") else ""
        )
        when = format_dt_ru(r.get("created_at"))
        status = "✅ опубл." if r.get("published") else "— скрыт"
        text = (r.get("text") or "").strip().replace("\n", " ")
        if len(text) > 150:
            text = text[:150] + "…"
        rating = stars_for(r.get("rating"))
        lines.append(
            f"#{rid} · {who} · {when}\n"
            f"   {rating} {status}\n"
            f"   «{text}»"
        )
    lines.append("")
    lines.append("Нажми «❌ Удалить отзыв #ID», чтобы удалить запись из базы.")
    return "\n".join(lines)


def build_reviews_admin_attachment(user_id: int, page: int, total: int):
    """Клавиатура страницы отзывов: быстрые удаления + пагинация + назад.

    Доступна только владельцу; сама сборка кнопок не раскрывает лишнего.
    """
    if not is_admin(user_id):
        return build_admin_panel_attachment(user_id)
    rows: list = []
    # Берём ID отзывов, которые должны быть на этой странице.
    items, _ = get_reviews_page(page)
    for r in items:
        rows.append([
            CallbackButton(
                text=f"❌ Удалить отзыв #{r['id']}",
                payload=f"admin_review_del:{r['id']}",
                intent=Intent.NEGATIVE,
            ),
        ])
    nav: list = []
    if page > 1:
        nav.append(CallbackButton(text="⬅️ Назад", payload=f"admin_reviews:{page-1}"))
    if page * REVIEWS_PAGE_SIZE < total:
        nav.append(CallbackButton(text="➡️ Далее", payload=f"admin_reviews:{page+1}"))
    if nav:
        rows.append(nav)
    rows.append([
        CallbackButton(text="🗑 Обновить", payload=f"admin_reviews:{page}"),
        CallbackButton(text="⬅️ Админ-панель", payload="admin_stats"),
    ])
    rows.append([CallbackButton(text="⬅️ В главное меню", payload="main_menu")])
    return ButtonsPayload(buttons=rows).pack()


def build_feedback_attachment():
    """Кнопки оценки под ответом бота."""
    return ButtonsPayload(buttons=[
        [
            CallbackButton(text="👍 Понравилось", payload="fb:good", intent=Intent.POSITIVE),
            CallbackButton(text="👎 Не очень", payload="fb:bad", intent=Intent.NEGATIVE),
        ],
        [CallbackButton(text="🌟 Написать отзыв", payload="review:ask")],
    ]).pack()


# === БЫСТРЫЕ ШАБЛОНЫ ===
TEMPLATES_TEXT = (
    f"🧩 **Быстрые шаблоны {BOT_NAME}** — готовые помощники без сложных промптов.\n\n"
    "Выбери, что нужно:\n"
    "📄 **Выжимка текста** — пришли длинный текст, выделю главное.\n"
    "✨ **Переписать красиво/вежливо** — улучшу твой черновик сообщения.\n"
    "🔤 **Исправить ошибки** — проверю орфографию и пунктуацию.\n"
    "🗣 **Наговори на бегу** — превращу твоё голосовое в список задач или конспект.\n\n"
    "👇 Жми кнопку и загружай текст (или голосовое)!"
)


def build_templates_attachment(user_id: int = 0):
    rows = [
        [
            CallbackButton(text="📄 Выжимка текста", payload="tmpl:summary"),
            CallbackButton(text="✨ Переписать красиво", payload="tmpl:polish"),
        ],
        [
            CallbackButton(text="🔤 Исправить ошибки", payload="tmpl:fix"),
            CallbackButton(text="🗣 Наговори на бегу", payload="tmpl:dictate"),
        ],
        [
            CallbackButton(text="💎 Тарифы", payload="open_tariffs"),
            CallbackButton(text="⬅️ Главное меню", payload="main_menu"),
        ],
    ]
    return ButtonsPayload(buttons=rows).pack()


async def template_summarize(text: str) -> str:
    """Выжимка текста: выделяет главное."""
    prompt = (
        "Ты делаешь краткие выжимки. Ниже — текст пользователя. Выдели из него САМОЕ главное: "
        "3–6 коротких тезисов или краткое резюме. Пиши понятно, без воды. "
        f"Текст: {text}"
    )
    try:
        return (await gigachat_chat([{"role": "user", "content": prompt}], timeout=60.0)).strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Выжимка не сработала: %s", exc)
        return "Не удалось сделать выжимку прямо сейчас — попробуй ещё раз. 🌸"


async def template_polish(text: str) -> str:
    """Переписать красиво/вежливо: улучшает черновик сообщения."""
    prompt = (
        "Ты редактируешь тексты. Ниже — черновик сообщения пользователя. Перепиши его грамотно, "
        "красиво и вежливо, сохранив смысл и намерение. Не придумывай лишнего. "
        f"Черновик: {text}"
    )
    try:
        return (await gigachat_chat([{"role": "user", "content": prompt}], timeout=60.0)).strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Переписать красиво не сработало: %s", exc)
        return "Не удалось переписать прямо сейчас — попробуй ещё раз. 🌸"


async def template_fix(text: str) -> str:
    """Исправить ошибки: орфография и пунктуация."""
    prompt = (
        "Ты проверяешь орфографию и пунктуацию. Ниже — текст пользователя. Верни его исправленную "
        "версию, а в конце (через пустую строку) коротко перечисли исправленные ошибки, если они были. "
        "Если ошибок нет — сообщи, что всё грамотно. "
        f"Текст: {text}"
    )
    try:
        return (await gigachat_chat([{"role": "user", "content": prompt}], timeout=60.0)).strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Исправить ошибки не сработало: %s", exc)
        return "Не удалось проверить текст прямо сейчас — попробуй ещё раз. 🌸"


async def template_dictate(text: str) -> str:
    """Наговори на бегу: превращает голосовой текст в список задач/конспект."""
    prompt = (
        "Перед тобой расшифровка голосового сообщения (диктовка). Преврати её в аккуратный "
        "структурированный список задач ИЛИ краткий конспект. Раздели на пункты, убери воду "
        "и повторы. Если это задачи — оформи как чек-лист, если конспект — как короткие тезисы. "
        f"Диктовка: {text}"
    )
    try:
        return (await gigachat_chat([{"role": "user", "content": prompt}], timeout=60.0)).strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Наговори на бегу не сработало: %s", exc)
        return "Не удалось оформить конспект прямо сейчас — попробуй ещё раз. 🌸"


# === КАРТОЧКА СОВМЕСТИМОСТИ «КТО МЫ В ИГРЕ» ===
async def compat_duo_description(name1: str, name2: str) -> str:
    """Веселое описание дуэта, процент совместимости и роли."""
    prompt = (
        "Ты развлекательный генератор описаний. По двум именам друзей придумай: "
        "1) весёлое название их игрового дуэта/команды (2–4 слова, по-русски), "
        "2) их игровые роли (1–2 слова каждому, например «танк» и «хил»), "
        "3) процент совместимости (например 96%) и одну короткую смешную фразу, почему это "
        "работает. Оформи красиво, по-дружески, без оскорблений. "
        f"Имя 1: {name1}. Имя 2: {name2}."
    )
    try:
        return (await gigachat_chat([{"role": "user", "content": prompt}], timeout=60.0)).strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Совместимость не сработала: %s", exc)
        return f"🎮 Дуэт «{name1} & {name2}» · совместимость 96% · роли: снайпер и танк — идеальная пара!"


# === ТОП-10 ЛИДЕРОВ ===
def get_top_leaders(limit: int = TOP_LEADERS_LIMIT) -> str:
    """Рейтинг самых активных: серия дней + приглашённые друзья.

    Показываем только имя/ник, звание и счёт — без лишних личных данных.
    """
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT first_name, username, bonus_streak, ref_count, answers_count "
            "FROM users ORDER BY COALESCE(bonus_streak,0) DESC, COALESCE(ref_count,0) DESC, "
            "COALESCE(answers_count,0) DESC LIMIT ?", (limit,)
        ).fetchall()]
    lines = ["🏆 **Топ-10 лидеров**", "Лучшие по серии дней и приглашённым друзьям:", ""]
    if not rows:
        lines.append("Пока рейтинг пуст — стань первым! Забери бонус и зови друзей. 🌸")
        return "\n".join(lines)
    medals = ["🥇", "🥈", "🥉"] + ["▪️"] * (limit - 3)
    for idx, r in enumerate(rows, 1):
        name = (r.get("first_name") or "").strip() or "Аноним"
        if r.get("username"):
            name += f" (@{r['username']})"
        pseudo = {"user_id": 0, "answers_count": r.get("answers_count") or 0,
                  "ref_count": r.get("ref_count") or 0}
        rank_name, score, _ = user_rank(pseudo)
        lines.append(
            f"{medals[idx-1]} **{idx}.** {name} · {rank_name} · "
            f"серия {int(r.get('bonus_streak') or 0)} дн. · "
            f"друзей {int(r.get('ref_count') or 0)} · {score} ⚡"
        )
    lines.append("")
    lines.append("Хочешь подняться? Забирай бонус каждый день и приглашай друзей — подарок получите оба! 🌸")
    return "\n".join(lines)


def build_review_ask_attachment():
    return ButtonsPayload(buttons=[
        [CallbackButton(text="🚫 Отмена", payload="review:skip")],
        [CallbackButton(text="🌟 К отзывам", payload="open_reviews")],
    ]).pack()


def review_request_targets(limit: int = REVIEW_ASK_LIMIT) -> tuple[list[dict], int]:
    """Активные пользователи, которым ещё не просили отзыв недавно."""
    cutoff = (datetime.now() - timedelta(days=REVIEW_ASK_COOLDOWN_DAYS)).isoformat()
    with db() as conn:
        rows = conn.execute(
            "SELECT user_id, chat_id FROM users "
            "WHERE user_id <> ? AND (review_asked_at IS NULL OR review_asked_at < ?) "
            "ORDER BY last_active_at DESC LIMIT ?",
            (ADMIN_ID, cutoff, limit),
        ).fetchall()
        skipped = conn.execute(
            "SELECT COUNT(*) FROM users WHERE user_id <> ? AND "
            "(review_asked_at IS NOT NULL AND review_asked_at >= ?)",
            (ADMIN_ID, cutoff),
        ).fetchone()[0]
    return [dict(r) for r in rows], int(skipped or 0)


async def broadcast_review_request() -> tuple[int, int]:
    """Рассылка от владельца: просьба оставить отзыв.

    Темп — не больше 2 сообщений в секунду на диалог, как требует MAX.
    """
    targets, skipped = review_request_targets()
    text = (
        f"⭐ **{BOT_NAME}: поделитесь, пожалуйста, отзывом**\n\n"
        "Поставьте, пожалуйста, отзыв: что понравилось в боте и чего не хватает? "
        "Пара фраз поможет сделать его лучше, а ваш отзыв появится в разделе «Отзывы».\n\n"
        "Нажмите кнопку ниже и напишите пару слов — это займёт минуту. 🌸"
    )
    sent = 0
    for item in targets:
        target = {"chat_id": item["chat_id"]} if item.get("chat_id") else {"user_id": item["user_id"]}
        try:
            await send_text(target, text, [build_review_ask_cta_attachment()], notify=False)
            with db() as conn:
                conn.execute(
                    "UPDATE users SET review_asked_at = ? WHERE user_id = ?",
                    (datetime.now().isoformat(), item["user_id"]),
                )
            sent += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("Не удалось отправить просьбу об отзыве user_id=%s: %s", item["user_id"], exc)
        # Уважаем лимит MAX: 2 сообщения в секунду в один диалог.
        await asyncio.sleep(MESSAGE_RATE_DELAY)
    logger.info("Рассылка просьбы об отзыве: отправлено %s, пропущено %s", sent, skipped)
    return sent, skipped


def build_review_ask_cta_attachment():
    return ButtonsPayload(buttons=[
        [CallbackButton(text="🌟 Написать отзыв", payload="review:ask", intent=Intent.POSITIVE)],
        [CallbackButton(text="🚫 Не сейчас", payload="review:skip")],
    ]).pack()


def get_reviews_text(user: dict) -> str:
    """Раздел «Отзывы»: только настоящие отзывы пользователей, без образцов из кода."""
    live = get_published_reviews()
    total = count_published_reviews()
    lines = [f"🌟 **Отзывы пользователей {BOT_NAME}**", ""]

    if not live:
        lines += [
            "Здесь пока пусто — и ты можешь стать первым. 🌱",
            "",
            "Напиши пару слов о том, как прошёл разговор: что помогло, что понравилось,",
            "а чего не хватило. Текст появится в этом разделе, и создатель бота его прочитает.",
            "",
            "Это займёт минуту, а кому-то поможет решиться начать общение. 🌸",
        ]
    else:
        for item in live:
            name = (item.get("first_name") or "").strip()[:40] or "Аноним"
            lines.append(f"{stars_for(item.get('rating'))} **{name}**")
            lines.append(f"«{item['text'].strip()}»")
            lines.append("")
        if total > len(live):
            lines.append(f"…и ещё {total - len(live)} отзывов в базе.")
        lines.append(
            "Хочешь добавить свой? Нажми «🌟 Написать свой отзыв» и расскажи своими словами — "
            "без цензуры и шаблонов. 🌸"
        )

    if not is_admin(user["user_id"]) and user["plan"] not in ("basic", "premium"):
        lines.append("")
        lines.append("Полный доступ ко всем ролям — на витрине тарифов ниже.")
    return "\n".join(lines).strip()


def build_reviews_attachment(user_id: int = 0):
    rows = [
        [CallbackButton(text="🌟 Написать свой отзыв", payload="review:ask")],
        [
            CallbackButton(text="💎 Витрина тарифов", payload="open_tariffs"),
            CallbackButton(text="🎭 Все роли", payload="open_modes"),
        ],
        [CallbackButton(text="⬅️ В главное меню", payload="main_menu")],
    ]
    if is_admin(user_id):
        rows.insert(1, [
            CallbackButton(text="📣 Попросить отзывы", payload="admin_ask_reviews"),
            CallbackButton(text="📊 Сводка отзывов", payload="admin_feedback"),
        ])
    return ButtonsPayload(buttons=rows).pack()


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
            status_line = f"🎁 **Пробный тариф** ({get_trial_status_text(user)}, открыты все PRO-роли)"
        elif plan == "free":
            exp = format_dt_ru(user.get("trial_until"))
            status_line = f"🆓 **Без подписки** (пробный период {exp})" if exp else "🆓 **Без подписки**"
        elif plan == "basic":
            exp = format_dt_ru(user.get("plan_until"))
            status_line = f"⚡ **Базовый** (активен до **{exp}**)"
        elif plan == "express":
            exp = format_dt_ru(user.get("plan_until"))
            status_line = f"🔥 **Экспресс** (активен до **{exp}**, полный доступ)"
        else:
            exp = format_dt_ru(user.get("plan_until"))
            status_line = f"👑 **Максимум** (активен до **{exp}**)"

    bonus_today, streak, next_amount = daily_bonus_status(user)
    if bonus_today:
        bonus_line = f"🎁 Бонус за вход сегодня **не забран** (+{next_amount} сообщ., серия {streak})"
    else:
        bonus_line = (
            f"🎁 Бонус за вход сегодня уже забран (серия {int(user.get('bonus_streak') or 0)}, "
            f"в запасе {int(user.get('bonus_extra') or 0)} сообщ.)"
        )
    ref_extra = int(user.get("ref_extra") or 0)
    ref_line = (
        f"👥 Приглашено друзей: **{int(user.get('ref_count') or 0)}**, "
        f"бонусных сообщений от них: **{ref_extra}**"
    )

    rank_name, _, rank_next = user_rank(user)
    rank_line = f"🏅 Звание: **{rank_name}**"
    if rank_next > 0:
        score = int(user.get("answers_count") or 0) + int(user.get("ref_count") or 0)
        rank_line += f" (до следующего: {rank_next - score} ⚡)"
    image_extra = int(user.get("image_extra") or 0)
    image_line = (
        f"🎨 Бесплатных генераций в запасе: **{image_extra}**" if image_extra else "🎨 Бесплатных генераций в запасе: нет"
    )
    gender_label = {"male": "👦 Парень", "female": "👧 Девушка"}.get(user.get("gender") or "", "— не выбран")
    gender_line = f"• Пол: **{gender_label}**"

    # Единый наглядный счётчик доступа (подписка/триал, UTC+5).
    cd = format_access_countdown(user["user_id"])
    if cd["kind"] == "admin":
        access_line = "• Доступ: 👑 не ограничен (владелец)"
    elif cd["kind"] in ("trial", "plan"):
        label = "пробный период" if cd["kind"] == "trial" else "подписка"
        access_line = (
            f"• ⏳ **{label}**: осталось **{cd['text']}**\n"
            f"   {cd['bar']}\n"
            f"   до {cd['ends']}"
        )
    else:
        access_line = "• ⏳ Доступ завершён — нужна подписка"

    # Прозрачный счётчик лимитов (таблица users): бесплатные себедневные,
    # запросы из пакета и всего сообщений.
    _bal = get_balance_state(user["user_id"])
    if _bal["is_admin"]:
        transaction_balance_line = "📊 Баланс: 👑 Владелец · Безлимит ∞"
    elif _bal["is_vip"]:
        transaction_balance_line = "📊 Баланс: 👑 VIP · Безлимит ∞"
    else:
        transaction_balance_line = (
            f"📊 Баланс: 🆓 {_bal['daily_free_left']}/{DEFAULT_DAILY_FREE} сегодня · "
            f"🎟 пакет {_bal['paid_requests']} · 🧮 всего {_bal['total_requests']}"
        )

    return (
        f"👤 **Ваш профиль в {BOT_NAME}**\n"
        f"• Ваш цифровой ID: `{user['user_id']}`\n"
        f"• Статус подписки: {status_line}\n"
        f"{access_line}\n"
        f"• Текущая роль: **{CHARACTERS[user['active_mode']]['name']}**\n"
        f"{transaction_balance_line}\n"
        f"{gender_line}\n"
        f"{bonus_line}\n"
        f"{ref_line}\n"
        f"{rank_line}\n"
        f"{image_line}"
    )


def get_bonus_text(user: dict) -> str:
    bonus_today, streak, amount = daily_bonus_status(user)
    extra = int(user.get("bonus_extra") or 0)
    if not bonus_today:
        return (
            f"🎁 Бонус за сегодня уже забран!\n"
            f"Серия: **{int(user.get('bonus_streak') or 0)}** дн. подряд, в запасе **{extra}** сообщ.\n"
            "Возвращайся завтра — серия продолжится, и бонус станет больше. 🌸"
        )
    return (
        f"🎁 **Бонус за вход в {BOT_NAME}**\n"
        f"Забирай **+{amount} сообщений** сверх дневного лимита.\n"
        f"Серия подряд: **{streak - 1}** дн. → сегодня станет **{streak}**.\n"
        f"Сейчас в запасе: **{extra}** сообщ.\n\n"
        "Чем длиннее серия, тем больше бонус — максимум "
        f"**{BONUS_MAX_MESSAGES}** сообщений в день."
    )


def build_bonus_attachment(user: dict):
    bonus_today, _, _ = daily_bonus_status(user)
    rows = []
    if bonus_today:
        rows.append([CallbackButton(text="🎁 Забрать бонус", payload="daily_bonus", intent=Intent.POSITIVE)])
    rows.append([
        CallbackButton(text="👥 Пригласить друга", payload="open_refer"),
        CallbackButton(text="👤 Профиль", payload="open_profile"),
    ])
    rows.append([CallbackButton(text="⬅️ В главное меню", payload="main_menu")])
    return ButtonsPayload(buttons=rows).pack()


def get_refer_text(user: dict) -> str:
    link = referral_link(user["user_id"])
    invited = int(user.get("ref_count") or 0)
    extra = int(user.get("ref_extra") or 0)
    lines = [
        f"👥 **Пригласи друга в {BOT_NAME} — подарок ОБОИМ**",
        "",
        f"• За каждого друга, который зайдёт по твоей ссылке: **+{REF_BONUS_MESSAGES} сообщений** к твоему лимиту.",
        f"• И **+{REF_GIFT_IMAGE_EXTRA} бесплатные генерации картинок** тебе!",
        f"• Друг тоже получает подарок: **+{REF_GIFT_IMAGE_EXTRA} бесплатных генераций** и "
        f"**+{REF_GIFT_SUBSCRIPTION_DAYS} дня к пробному периоду**.",
        f"• Максимум по этой программе: **{REF_BONUS_CAP}** приглашений, сейчас у тебя **{invited}**.",
        f"• Бонусных сообщений в запасе: **{extra}**.",
        "",
    ]
    if link:
        lines.append(f"🔗 Твоя личная ссылка: `{link}`")
        lines.append("Отправь её другу в MAX — при первом запуске бота я вас познакомлю.")
    else:
        lines.append(
            "🔗 Ссылка пока недоступна: боту нужен username. "
            "Попроси владельца включить его в настройках бота MAX."
        )
    return "\n".join(lines)


def build_refer_attachment(user: dict):
    link = referral_link(user["user_id"])
    rows = []
    if link:
        rows.append([LinkButton(text="🔗 Открыть бота другом", url=link)])
        rows.append([ClipboardButton(text="📋 Скопировать ссылку", payload=link[:1000])])
    rows.append([
        CallbackButton(text="💎 Витрина тарифов", payload="open_tariffs"),
        CallbackButton(text="⬅️ Меню", payload="main_menu"),
    ])
    return ButtonsPayload(buttons=rows).pack()


# === ФИШКИ И РОЛИ ===
FEATURES_TEXT = (
    f"✨ **Фишки и роли {BOT_NAME}** — только для тебя, без занудства!\n\n"
    "Выбери, что зажигает:\n"
    "🖼 **Генератор аватарок** — выбери стиль (Аниме, Киберпанк, Игра, Пиксель-арт) и опиши, и я нарисую.\n"
    "😂 **Генератор мемов** — опиши ситуацию, придумаю подпись и нарисую картинку.\n"
    "🧠 **Объясни на пальцах** — любая сложная школьная тема за 30 секунд на примере Minecraft и Brawl Stars.\n"
    "🔥 **Дружеская прожарка** — весёлый комментарий в молодёжном стиле (без обид).\n"
    "🧩 **Кто мы в игре** — введи своё имя и имя друга, узнаете вашу совместимость и совместную карточку!\n"
    "📚 **Квиз по учёбе** — пришли тему (математика, история, биология) и я устрою тест с баллами!\n"
    "🖼 **Фото-открытка** — отправь своё фото, и я вставлю его в красивую открытку.\n"
    "🎞 **Видео-поздравление** — сделаю ролик из картинок с твоими словами и голосом!\n"
    "🎯 **Судьба дня** — узнай свой гороскоп/предсказание и выигрыш дня.\n\n"
    "👇 Жми кнопку и поехали!"
)


def build_features_attachment(user_id: int = 0):
    rows = [
        [
            CallbackButton(text="🖼 Генератор аватарок", payload="feature:avatar"),
            CallbackButton(text="😂 Генератор мемов", payload="feature:meme"),
        ],
        [
            CallbackButton(text="🧠 Объясни на пальцах", payload="feature:explain"),
            CallbackButton(text="🔥 Дружеская прожарка", payload="feature:roast"),
        ],
        [
            CallbackButton(text="📚 Квиз по учёбе", payload="feature:quiz"),
            CallbackButton(text="🖼 Фото-открытка", payload="feature:photocard"),
        ],
        [
            CallbackButton(text="🎞 Видео-поздравление", payload="feature:videocard"),
            CallbackButton(text="🎯 Судьба дня", payload="feature:fortune"),
        ],
        [
            CallbackButton(text="🧩 Кто мы в игре", payload="feature:compat"),
            CallbackButton(text="🧩 Быстрые шаблоны", payload="open_templates"),
        ],
        [
            CallbackButton(text="💎 Тарифы", payload="open_tariffs"),
            CallbackButton(text="⬅️ Главное меню", payload="main_menu"),
        ],
    ]
    return ButtonsPayload(buttons=rows).pack()


def build_avatar_style_attachment():
    rows = []
    for key, label in AVATAR_STYLES.items():
        rows.append([CallbackButton(text=f"🎨 {label}", payload=f"avatar_style:{key}")])
    rows.append([CallbackButton(text="⬅️ Фишки", payload="open_features")])
    return ButtonsPayload(buttons=rows).pack()


AVATAR_STYLE_HINTS = {
    "anime": "яркая аниме-иллюстрация, персонаж в японском стиле аниме, выразительные глаза, чистые контуры",
    "cyberpunk": "неоновый киберпанк, футуристический город, неоновые огни, тёмный фон с яркими акцентами",
    "game": "стильный игровой персонаж, как из современной видеоигры, детализированный, динамичная поза",
    "pixel": "пиксель-арт в стиле старой 8-битной игры, крупные пиксели, ограниченная палитра, лёгкий шарм",
}


# === НОВЫЕ ФИЧИ: КВИЗ / ФОТО-ОТКРЫТКА / ВИДЕО-ПОЗДРАВЛЕНИЕ / СУДЬБА ДНЯ / НАПОМИНАНИЯ ===
# Всё генерируется локально (Pillow + edge-tts + GigaChat) — 100% без водяных знаков.

# --- Судьба дня (предсказание + промо-напоминание о подписке) ---
_FORTUNE_POOL = (
    "Сегодня отличный день, чтобы начать новое! ✨",
    "Удача любит смелых — сделай первый шаг к мечте! 🍀",
    "Хорошая новость уже в пути. Оставайся на связи! 💫",
    "Твоя энергия сегодня притягивает возможности. Лови! 🌟",
    "Не бойся просить помощь — рядом есть те, кто готов поддержать. 💛",
    "Маленький шажок сегодня — большой прыжок завтра. 🚀",
    "Сегодня особенно везёт в общении — напиши дорогому человеку! 💬",
    "Интуиция подскажет верный ответ. Доверься ей! 🔮",
    "День подходит для учёбы и новых знаний — закрепляй тему! 📚",
    "Твоя доброта сегодня вернётся к тебе вдвойне. 🌈",
)


def build_fortune_text(user: dict) -> str:
    import random
    pick = random.choice(_FORTUNE_POOL)
    name = (user.get("first_name") or "друг").strip() or "друг"
    return (
        f"🎯 **Твоя судьба на сегодня**, {name}!\n\n"
        f"{pick}\n\n"
        f"💫 Предсказано для тебя автоматически каждый день — возвращайся завтра за новым!"
    )


# --- Квиз по учёбе (GigaChat генерит вопросы, проверка ответа) ---
async def generate_quiz(topic: str) -> str:
    """GigaChat-Lite генерирует короткий квиз (3 вопроса с 4 вариантами)."""
    system = (
        "Ты — школьный репетитор. По теме составь квиз из 3 вопросов. Для каждого "
        "вопроса дай 4 варианта ответа (A, B, C, D) и отметь правильный. Формат строго:\n"
        "1. Вопрос?\nA) ...\nB) ...\nC) ...\nD) ...\nОТВЕТ: B\n"
        "Только вопросы и ответы, без лишнего текста."
    )
    try:
        return await gigachat_chat(
            [{"role": "system", "content": system}, {"role": "user", "content": f"Тема: {topic[:200]}"}],
            model=DESIGN_GIGACHAT_MODEL, timeout=DESIGN_LITE_TIMEOUT,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Квиз: GigaChat не ответил: %s", exc)
        return ""


def _extract_quiz_answer(quiz: str, question_index: int) -> str | None:
    """Извлекает правильный ответ для вопроса с номером 1/2/3 (буква A-D)."""
    if not quiz:
        return None
    blocks = quiz.replace("ОТВЕТ", "ответ").replace("Ответ", "ответ").split("ответ.")
    if question_index < len(blocks):
        m = re.search(r"[A-DА-Д]", blocks[question_index])
        if m:
            return m.group(0).upper()
    return None


def _quiz_correct_answer_letter(quiz: str, question_idx: int) -> str | None:
    return _extract_quiz_answer(quiz, question_idx)


def add_quiz_score(user_id: int, points: int, won: bool) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO quiz_scores (user_id, score, wins, last_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET "
            "score = score + excluded.score, wins = wins + excluded.wins, last_at = excluded.last_at",
            (user_id, max(0, points), 1 if won else 0, datetime.now().isoformat()),
        )


def get_quiz_leaderboard(limit: int = 10) -> str:
    """Рейтинг победителей квизов (по очкам и победам)."""
    with db() as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(
            "SELECT q.user_id, q.score, q.wins, u.first_name, u.username "
            "FROM quiz_scores q LEFT JOIN users u ON u.user_id = q.user_id "
            "ORDER BY q.score DESC, q.wins DESC LIMIT ?", (limit,)
        ).fetchall()]
    if not rows:
        return "🏆 **Рейтинг знатоков**\nПока пусто — стань первым, пройди квиз по учёбе! 🌸"
    lines = ["🏆 **Рейтинг знатоков**", "Лучшие по очкам за квизы:", ""]
    for idx, r in enumerate(rows, 1):
        name = (r.get("first_name") or "").strip() or "Аноним"
        if r.get("username"):
            name += f" (@{r['username']})"
        lines.append(f"{'🥇' if idx==1 else '🥈' if idx==2 else '🥉' if idx==3 else '▪️'} {idx}. {name} — {r['score']} ⚡ · побед {r['wins']}")
    lines.append("\nИграй в квиз — и поднимайся в топ! 📚")
    return "\n".join(lines)


# --- Фото-открытка (Pillow, без водяного знака) ---
def _render_photocard(photo_bytes: bytes, header: str, sub: str) -> bytes:
    """Вставляет фото в красивую открытку. Локальный движок — без водяных знаков."""
    from PIL import Image as _Img, ImageDraw as _Drw, ImageFilter as _Fl, ImageFont as _Ft
    bg_w, bg_h = 1080, 1080
    bg = _Img.new("RGB", (bg_w, bg_h), (26, 21, 58))
    # Градиент
    d = _Drw.Draw(bg)
    top, bottom = (74, 48, 120), (18, 22, 52)
    for y in range(bg_h):
        t = y / bg_h
        d.line((0, y, bg_w, y), fill=(int(top[0]+(bottom[0]-top[0])*t),
                                      int(top[1]+(bottom[1]-top[1])*t),
                                      int(top[2]+(bottom[2]-top[2])*t)))
    try:
        photo = _Img.open(__import__("io").BytesIO(photo_bytes)).convert("RGB")
        photo.thumbnail((640, 640), _Img.Resampling.LANCZOS)
    except Exception:  # noqa: BLE001
        photo = None
    # Рамка
    d.rounded_rectangle((30, 30, bg_w-30, bg_h-30), radius=50,
                        outline=(180, 150, 255), width=4)
    # Круглая маска под фото
    if photo:
        mask = _Img.new("L", (bg_w, bg_h), 0)
        md = _Drw.Draw(mask)
        md.ellipse((bg_w//2-300, 120, bg_w//2+300, 720), fill=255)
        try:
            bg.paste(photo, (bg_w//2 - photo.width//2, 420 - photo.height//2), mask=mask)
        except Exception:  # noqa: BLE001
            bg.paste(photo, ((bg_w-photo.width)//2, (720-photo.height)//2))
    # Заголовок
    font_h = _Ft.truetype(_font_path(True), 52)
    font_s = _Ft.truetype(_font_path(False), 34)
    d.text((bg_w//2, 760), header, font=font_h, fill=(255, 255, 255), anchor="mm")
    d.text((bg_w//2, 830), sub, font=font_s, fill=(220, 210, 255), anchor="mm")
    out = __import__("io").BytesIO()
    bg.save(out, format="PNG", optimize=True)
    return out.getvalue()


# --- Видео-поздравление со звуком (картинки + озвучка -> mp4) ---
async def _build_videocard_mp4(words: str, voice: str) -> bytes | None:
    """Склейка 3 красивых кадров + озвучка слов. Без водяных знаков."""
    try:
        import imageio_ffmpeg
    except Exception as exc:  # noqa: BLE001
        logger.warning("Видео-поздравление: нет imageio_ffmpeg (%s)", exc)
        return None
    # Озвучка слов
    audio = await _synthesize_edge_tts(words[:300], voice=voice)
    if not audio:
        return None
    # 3 кадра-заставки
    frames = []
    parts = [w for w in (words[:300] or "Поздравляю!").split() if w]
    if len(parts) < 3:
        parts = (list(parts) + ["Счастья", "Здоровья", "Удачи!"])[:3]
    for i, phrase in enumerate(parts[:3]):
        data = _render_photocard(b"", phrase, "")
        frames.append(data)
    # Конвертируем в картинки
    imgs = []
    from PIL import Image as _I
    import io as _io
    for f in frames:
        im = _I.open(_io.BytesIO(f)).convert("RGB")
        imgs.append(im)
    return await _compose_video_with_audio(imgs, audio)


async def _compose_video_with_audio(imgs, audio_bytes: bytes) -> bytes | None:
    """Склеивает кадры в mp4 и добавляет аудиодорожку.

    Надёжный подход: каждый кадр дублируется ~1.5 сек (36 кадров при 24fps),
    чтобы получить реальную шкалу времени без хрупкого loop-фильтра.
    """
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:  # noqa: BLE001
        logger.warning("ffmpeg недоступен: %s", exc)
        return None
    import os, tempfile, shutil
    if not imgs:
        return None
    fps = 24
    secs_per_card = 1.6
    path = tempfile.mkdtemp(prefix="aivc_")
    try:
        # Раскладываем кадры во временную папку в нужном порядке (повторы).
        frame_idx = 0
        for im in imgs:
            n_frames = max(12, int(fps * secs_per_card))
            for _ in range(n_frames):
                im.save(os.path.join(path, f"f{frame_idx:05d}.png"))
                frame_idx += 1
        vpath = os.path.join(path, "v.mp4")
        cmd = [exe, "-y", "-framerate", str(fps), "-i", os.path.join(path, "f%05d.png"),
               "-c:v", "libx264", "-pix_fmt", "yuv420p", "-profile:v", "high",
               "-crf", "20", vpath]
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL,
                                                    stderr=asyncio.subprocess.DEVNULL)
        await proc.communicate()
        if not os.path.exists(vpath):
            logger.warning("ffmpeg не создал видео")
            return None
        # Аудио
        apath = os.path.join(path, "a.mp3")
        with open(apath, "wb") as f:
            f.write(audio_bytes)
        outpath = os.path.join(path, "out.mp4")
        cmd2 = [exe, "-y", "-i", vpath, "-i", apath, "-c:v", "copy", "-c:a", "aac",
                "-shortest", outpath]
        proc = await asyncio.create_subprocess_exec(*cmd2, stdout=asyncio.subprocess.DEVNULL,
                                                    stderr=asyncio.subprocess.DEVNULL)
        await proc.communicate()
        if not os.path.exists(outpath):
            logger.warning("ffmpeg не склеил с аудио")
            return None
        with open(outpath, "rb") as f:
            data = f.read()
        return data if len(data) > 1000 else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("Сборка видео-поздравления не удалась: %s", exc)
        return None
    finally:
        shutil.rmtree(path, ignore_errors=True)


# --- НАПОМИНАНИЯ ---
def schedule_reminder(user_id: int, chat_id: int, text: str, remind_at: str) -> str:
    with db() as conn:
        conn.execute(
            "INSERT INTO reminders (user_id, chat_id, text, remind_at, status, created_at) "
            "VALUES (?, ?, ?, ?, 'pending', ?)",
            (user_id, chat_id, text, remind_at, datetime.now().isoformat()),
        )
    try:
        at = datetime.fromisoformat(remind_at)
        return f"⏰ Напоминание поставлено на **{at.strftime('%d.%m.%Y %H:%M')}**.\nТекст: «{text}»\nЯ напомню вовремя! 🌸"
    except Exception:  # noqa: BLE001
        return "⏰ Напоминание сохранено! 🌸"


def parse_reminder_time(text: str) -> tuple[str | None, str]:
    """Извлекает время напоминания из текста. Форматы: 'через 10 мин', 'в 14:30', 'через 2 часа'."""
    low = text.lower().strip()
    # Убираем служебные вводные: «напомни», «напомнить», «напомни мне», «сделай напоминание»
    body = re.sub(r"^\s*(напомн\w*\s+мне[,\s]+|напомн\w*[,\s]+|сделай\s+напоминание\s*[,:\\-]*\s*)", "", low)
    m = re.search(r"через\s+(\d+)\s*(секунд|сек|минут|мин|часом|часов|часа|час)?", body)
    if m:
        num = int(m.group(1))
        unit = (m.group(2) or "мин")[:4]
        delta = timedelta(minutes=num)
        if unit.startswith("час"):
            delta = timedelta(hours=num)
        elif unit.startswith("сек"):
            delta = timedelta(seconds=num)
        dt = datetime.now() + delta
        clean = re.sub(r"через\s+\d+\s*(секунд|сек|минут|мин|часом|часов|часа|час)?\s*", "", body).strip()
        clean = re.sub(r"^(а|и|чтобы|нужно|надо)\s+[,\s-]*", "", clean).strip()
        clean = re.sub(r"^[,:ё -]+", "", clean).strip()
        return dt.isoformat(), clean or "Напоминание!"
    m = re.search(r"(?:в|на)\s*(\d{1,2}):(\d{2})", body)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        dt = datetime.now().replace(hour=hh, minute=mm, second=0, microsecond=0)
        if dt <= datetime.now():
            dt += timedelta(days=1)
        clean = re.sub(r"(?:в|на)\s*\d{1,2}:\d{2}\s*", "", body).strip()
        clean = re.sub(r"^[,:\s]+", "", clean).strip()
        return dt.isoformat(), clean or "Напоминание!"
    return None, ""


async def _send_due_reminders() -> None:
    """Фоновая проверка: отправляет созревшие напоминания."""
    now = datetime.now()
    with db() as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM reminders WHERE status='pending' AND remind_at <= ?", (now.isoformat(),)
        ).fetchall()]
    for r in rows:
        rid = r["id"]
        try:
            await bot.send_message(
                chat_id=r["chat_id"] or r["user_id"], text=f"⏰ **Напоминание:**\n{r['text']}"
            )
            with db() as conn:
                conn.execute("UPDATE reminders SET status='done' WHERE id=?", (rid,))
        except Exception as exc:  # noqa: BLE001
            logger.error("Напоминание %s не ушло: %s", rid, exc)


async def background_reminder_watcher():
    """Фоновый цикл проверки напоминаний (раз в 60 сек)."""
    while True:
        try:
            await _send_due_reminders()
        except Exception as exc:  # noqa: BLE001
            logger.error("Фоновые напоминания: %s", exc)
        await asyncio.sleep(60)  # интервал проверки фоновых напоминаний


# === АВТО-ПРОГРЕВ (nurture) И ДНИ РОЖДЕНИЯ ===
_NURTURE_DAYS = float(os.getenv("NURTURE_DAYS", "2"))
_NURTURE_TEXT = os.getenv(
    "NURTURE_TEXT",
    "🌸 Ты недавно начал(а) общаться с AI Companion! Хочешь узнать, "
    "что я умею? Напиши «меню» — там открытки, озвучка, квизы и многое другое. "
    "А тариф поможет открыть все роли без ограничений! 💎",
)


async def run_nurture_once() -> int:
    """Отправляет прогрев пользователям, зарегистрированным NURTURE_DAYS назад."""
    try:
        days = float(get_setting("nurture_days", str(_NURTURE_DAYS)) or _NURTURE_DAYS)
    except (TypeError, ValueError):
        days = _NURTURE_DAYS
    threshold = (datetime.now() - timedelta(days=days)).isoformat()
    sent = 0
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT user_id, chat_id FROM users WHERE nurture_sent = 0 AND "
            "nurture_created IS NULL AND created_at <= ? AND user_id <> ? "
            "LIMIT 50", (threshold, ADMIN_ID)
        ).fetchall()]
    for r in rows:
        try:
            await bot.send_message(
                chat_id=r["chat_id"] or r["user_id"], text=_NURTURE_TEXT,
                attachments=[build_main_menu_attachment(r["user_id"])],
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("Прогрев юзеру %s не ушёл: %s", r["user_id"], exc)
            continue
        with db() as conn:
            conn.execute("UPDATE users SET nurture_sent = 1, nurture_created = ? WHERE user_id = ?",
                         (datetime.now().isoformat(), r["user_id"]))
        sent += 1
    return sent


async def run_birthday_once() -> int:
    """Поздравляет пользователей, у которых сегодня день рождения."""
    if not get_bool_setting("birthday_on", False):
        return 0
    today_md = datetime.now().strftime("%m-%d")
    sent = 0
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT user_id, chat_id, birthday FROM users WHERE birthday = ? AND user_id <> ?",
            (today_md, ADMIN_ID),
        ).fetchall()]
    for r in rows:
        try:
            await bot.send_message(
                chat_id=r["chat_id"] or r["user_id"],
                text=(
                    "🎂 Сегодня твой день рождения! Поздравляю тебя! \n"
                    "Желаю счастья, здоровья и исполнения мечт. Пусть этот год будет тёплым и успешным! \n"
                    "А в подарок я начислю тебе небольшой бонус — загляни в меню! 🎁"
                ),
                attachments=[build_main_menu_attachment(r["user_id"])],
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("Поздравление %s не ушло: %s", r["user_id"], exc)
            continue
        sent += 1
    return sent


async def background_nurture_birthday_worker():
    """Фоновый цикл: проверка прогревов и дней рождения (раз в час)."""
    while True:
        try:
            n = await run_nurture_once()
            b = await run_birthday_once()
            if n or b:
                logger.info("Прогрев: отправлено %s, поздравлений: %s", n, b)
        except Exception as exc:  # noqa: BLE001
            logger.error("Фоновый прогрев/поздравление: %s", exc)
        await asyncio.sleep(3600)


# === ВОЗВРАТ СРЕДСТВ: МЕНЮ ===
# Разделы usage, которые считаются «использованием услуги» (генерация/озвучка/чат).
_REFUND_USAGE_SECTIONS = ("text", "kandinsky", "video", "voice", "features", "templates")


def _user_used_service(user: dict) -> bool:
    """True, если пользователь хоть раз использовал какую-либо платную функцию."""
    stats = user.get("usage_stats") if user else None
    if not stats:
        return False
    try:
        data = json.loads(stats) if isinstance(stats, str) else (stats or {})
    except (ValueError, TypeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    return any(int(data.get(sec, 0)) > 0 for sec in _REFUND_USAGE_SECTIONS)


def _refund_blocked_message(user: dict) -> str:
    """Возвращает сообщение-блокировку возврата, если возврат невозможен, иначе ""."""
    used = _user_used_service(user)
    # Проверим срок 24 часа по последнему платежу.
    payment = get_last_successful_payment(user["user_id"])
    over24 = False
    if payment and payment.get("created_at"):
        try:
            created = datetime.fromisoformat(payment["created_at"])
            over24 = (datetime.now() - created) > timedelta(hours=24)
        except (TypeError, ValueError):
            over24 = False
    if used or over24:
        return (
            "Возврат невозможен: подписка активирована и услуга уже использовалась "
            "(либо истёк срок 24 часа)"
        )
    return ""


def can_auto_refund(user: dict) -> tuple[bool, str]:
    """Проверка возможности возврата.

    Автовозврат блокируется, если пользователь уже хотя бы раз сгенерировал картинку/
    видео/текст/озвучку или прошло более 24 часов с момента оплаты.
    Возвращает (разрешено, сообщение о блокировке или "").
    """
    if _user_used_service(user):
        return False, (
            "⛔ Возврат невозможен: подписка активирована и услуга уже использовалась "
            "(либо истёк срок 24 часа)"
        )
    payment = get_last_successful_payment(user["user_id"])
    if payment and payment.get("created_at"):
        try:
            created = datetime.fromisoformat(payment["created_at"])
            if (datetime.now() - created) > timedelta(hours=24):
                return False, (
                    "⛔ Возврат невозможен: подписка активирована и услуга уже использовалась "
                    "(либо истёк срок 24 часа)"
                )
        except (TypeError, ValueError):
            pass
    return True, ""


def get_refund_menu_text(user: dict) -> str:
    """Строгие правила возврата и точный срок зачисления (5 рабочих дней).

    Перед оформлением возврата пользователь видит полный список правил,
    чтобы не нажимать возврат просто так после начала использования бота.
    """
    lines = [
        "💸 Условия и правила возврата средств",
        "",
        "Кнопка возврата предназначена исключительно для устранения технических "
        "ошибок оплаты. Подписка на нейросети является цифровой услугой, которая "
        "активируется мгновенно и сразу расходует ресурсы серверов.",
        "",
        "Нажимать кнопку возврата разрешено СТРОГО в следующих случаях:",
        "1. Двойное списание. С вашей карты дважды списалась оплата за один и тот же "
        "период подписки из-за сбоя платёжного шлюза.",
        "2. Подписка не активировалась. Деньги списались, чек пришёл, но бот не выдал "
        "платный доступ в течение 15 минут.",
        "3. Полная неработоспособность сервиса. Бот полностью не отвечает и не выполняет "
        "ни одну функцию с момента оплаты по технической вине сервиса.",
        "",
        "В каких случаях возврат НЕ производится:",
        "• Вы уже активировали подписку и начали пользоваться ботом (генерировали "
        "картинки, видео, озвучку или общались в чате) — услуга считается оказанной "
        "в полном объёме.",
        "• Вы передумали пользоваться ботом, ошиблись с выбором тарифа после начала "
        "использования или забыли отменить подписку.",
        "• Для предварительной проверки всех функций каждому пользователю заранее "
        "предоставляется 7 дней бесплатного пробного периода.",
        "",
        "Срок зачисления средств:",
        "• При подтверждённом техническом возврате деньги возвращаются на вашу "
        "банковскую карту в течение 5 рабочих дней (в зависимости от регламента "
        "вашего банка).",
    ]
    payment = get_last_successful_payment(user["user_id"])
    if payment:
        blocked_msg = _refund_blocked_message(user)
        lines += [
            "",
            f"🧾 Твой последний платёж:\n"
            f"• Сумма: **{payment['amount']} ₽**\n"
            f"• Позиция: `{payment['item_type']}`\n"
            f"• Дата: {format_dt_ru(payment.get('created_at'))}",
        ]
        if blocked_msg:
            lines += ["", f"⛔ {blocked_msg}"]
    else:
        lines += ["", "У тебя пока нет успешных оплат — возвращать пока нечего."]
    return "\n".join(lines)


def build_refund_menu_attachment(user: dict, has_payment: bool):
    rows = []
    if has_payment:
        rows.append([
            CallbackButton(text="💳 Оформить возврат", payload="refund:start", intent=Intent.POSITIVE),
        ])
    rows.append([CallbackButton(text="⬅️ В профиль", payload="open_profile")])
    rows.append([CallbackButton(text="🌸 Главное меню", payload="main_menu")])
    return ButtonsPayload(buttons=rows).pack()


def build_refund_confirm_attachment():
    return ButtonsPayload(buttons=[
        [
            CallbackButton(text="✅ Да, оформить возврат", payload="refund:confirm", intent=Intent.POSITIVE),
            CallbackButton(text="🚫 Отменить", payload="refund:cancel"),
        ],
        [CallbackButton(text="🌸 Главное меню", payload="main_menu")],
    ]).pack()


def build_refund_cancel_only_attachment():
    return ButtonsPayload(buttons=[
        [CallbackButton(text="🚫 Отменить возврат", payload="refund:cancel", intent=Intent.NEGATIVE)],
        [CallbackButton(text="🌸 Главное меню", payload="main_menu")],
    ]).pack()


def build_profile_attachment():
    # «Генеральная уборка»: без кнопки «Возврат средств» на первом экране —
    # чтобы не провоцировать случайные возвраты. Правила возврата остаются
    # в оферте/помощи, обработчик refund:menu сохранён (доступен по тексту).
    return ButtonsPayload(buttons=[
        [
            CallbackButton(text="🎁 Бонус", payload="daily_bonus"),
            CallbackButton(text="👥 Пригласить друга", payload="open_refer"),
        ],
        [
            CallbackButton(text="⏳ Остаток триала", payload="trial_status"),
            CallbackButton(text="💎 Тарифы", payload="open_tariffs"),
        ],
        [
            CallbackButton(text="🎟 Ввести промокод", payload="promo:enter"),
            CallbackButton(text="✨ Фишки", payload="open_features"),
        ],
        [
            CallbackButton(text="👤 Сменить пол: Парень / Девушка", payload="gender:choose"),
            CallbackButton(text="🏆 Топ-10", payload="open_leaders"),
        ],
        [
            CallbackButton(text="🍀 Главное меню", payload="main_menu"),
        ],
    ]).pack()


# === ПРОЗРАЧНЫЙ БАЛАНС ПОЛЬЗОВАТЕЛЯ ===
def get_balance_state(user_id: int) -> dict:
    """Актуальное состояние счётчика лимитов пользователя из таблицы users."""
    with db() as conn:
        row = conn.execute(
            "SELECT daily_free_left, paid_requests, total_requests, is_vip_until, "
            "plan, plan_until, last_reset_date FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
    user = dict(row) if row else {}
    today = datetime.now().strftime("%Y-%m-%d")
    daily = int(user.get("daily_free_left") or 0)
    # Если день сменился (счётчик ещё не сброшен этой сессией) — подсвечиваем реальный.
    if user.get("last_reset_date") != today:
        daily = DEFAULT_DAILY_FREE
    return {
        "daily_free_left": daily,
        "paid_requests": int(user.get("paid_requests") or 0),
        "total_requests": int(user.get("total_requests") or 0),
        "is_vip": bool(user.get("is_vip_until")),
        "is_admin": is_admin(user_id),
        "plan": user.get("plan", ""),
    }


def build_balance_line(state: dict) -> str:
    """Компактная строка остатка для подписи под ответами."""
    if state["is_admin"]:
        return "👑 Владелец · Безлимит ∞"
    if state["is_vip"]:
        return "👑 VIP · Безлимит ∞"
    return f"📊 Лимит на сегодня: {state['daily_free_left']}/{DEFAULT_DAILY_FREE} · Пакет: {state['paid_requests']}"


def build_balance_footer(user_id: int) -> str:
    return build_balance_line(get_balance_state(user_id))


def build_free_balance_attachment(user_id: int = 0):
    """Меню «📊 Мой баланс»: кнопка покупки тарифов запросов через ЮKassa."""
    buttons = [
        [
            CallbackButton(text="💎 Тарифы / Купить запросы", payload="open_tariffs_shop", intent=Intent.POSITIVE),
        ],
        [
            CallbackButton(text="⬅️ Главное меню", payload="main_menu"),
        ],
    ]
    if is_admin(user_id):
        buttons.insert(0, [CallbackButton(text="📊 Статистика (/stats)", payload="admin_stats")])
    return ButtonsPayload(buttons=buttons).pack()


def get_balance_text(user_id: int) -> str:
    state = get_balance_state(user_id)
    if state["is_admin"]:
        return "👑 Владелец · Безлимит ∞"
    if state["is_vip"]:
        return "👑 VIP · Безлимит ∞"
    return (f"📊 **Мой баланс**\n\n"
            f"📊 Осталось на сегодня: **{state['daily_free_left']}** из **{DEFAULT_DAILY_FREE}**\n"
            f"🎟 Запросы из пакета: **{state['paid_requests']}**\n"
            f"🧮 Всего сообщений за всё время: **{state['total_requests']}**\n\n"
            f"Бесплатные запросы восстанавливаются каждый день. Когда они "
            f"закончатся, можно купить тариф — запросы из тарифа не сгорают! 💎")


def get_requests_shop_text(user: dict) -> str:
    """Витрина «💎 Тарифы / Купить запросы»: 3 понятных тарифа через ЮKassa."""
    state = get_balance_state(user["user_id"])
    if state["is_admin"]:
        status_line = "👑 Ты владелец — безлимит ∞"
    elif state["is_vip"]:
        status_line = "👑 VIP · Безлимит ∞"
    else:
        status_line = (f"📊 Осталось сегодня: **{state['daily_free_left']}** из **{DEFAULT_DAILY_FREE}** · "
                       f"запросы в запасе: **{state['paid_requests']}**")
    return (
        f"💎 **Тарифы и запросы {BOT_NAME}**\n\n"
        f"{status_line}\n\n"
        f"Выбери, что подходит — счёт придёт в этот чат, оплата картой, СБП "
        f"или кошельком через ЮKassa.\n\n"
        f"⚡ **Старт** — **{TARIFF_START_COUNT} запросов** за **{TARIFF_START_PRICE} ₽**\n"
        f"• для переписок и коротких вопросов\n"
        f"• запросы из тарифа не сгорают\n\n"
        f"🚀 **Профи** — **{TARIFF_PRO_COUNT} запросов** за **{TARIFF_PRO_PRICE} ₽**\n"
        f"• выгоднее: чем больше, тем дешевле\n"
        f"• запросы не сгорают ни в какой день\n\n"
        f"👑 **Безлимит** — **{TARIFF_UNLIM_DAYS} дней без лимитов** за **{TARIFF_UNLIM_PRICE} ₽**\n"
        f"• безлимитные ответы и все PRO-роли\n"
        f"• картинки и голосовые без дневных пауз\n\n"
        f"👇 Жми кнопку тарифа — оплата через ЮKassa:"
    )


def build_requests_shop_attachment():
    """Кнопки 3 тарифов для витрины покупки запросов через ЮKassa."""
    return ButtonsPayload(buttons=[
        [
            CallbackButton(text=f"⚡ Старт — {TARIFF_START_COUNT} запросов ({TARIFF_START_PRICE} ₽)", payload="buy_tariff_start"),
        ],
        [
            CallbackButton(text=f"🚀 Профи — {TARIFF_PRO_COUNT} запросов ({TARIFF_PRO_PRICE} ₽)", payload="buy_tariff_pro"),
        ],
        [
            CallbackButton(text=f"👑 Безлимит на {TARIFF_UNLIM_DAYS} дней ({TARIFF_UNLIM_PRICE} ₽)", payload="buy_tariff_unlim"),
        ],
        [
            CallbackButton(text="📊 Мой баланс", payload="my_balance"),
            CallbackButton(text="⬅️ Главное меню", payload="main_menu"),
        ],
    ]).pack()


def build_gender_attachment():
    """Кнопки выбора пола: парень / девушка."""
    return ButtonsPayload(buttons=[
        [
            CallbackButton(text="👦 Я парень", payload="set_gender_male"),
            CallbackButton(text="👧 Я девушка", payload="set_gender_female"),
        ],
    ]).pack()


def build_refund_admin_attachment(refund_id: int):
    return ButtonsPayload(buttons=[
        [
            CallbackButton(text="✅ Подтвердить возврат", payload=f"admin_refund:ok:{refund_id}", intent=Intent.POSITIVE),
            CallbackButton(text="❌ Отклонить", payload=f"admin_refund:no:{refund_id}", intent=Intent.NEGATIVE),
        ],
    ]).pack()


# === ЗАЯВКИ НА ВОЗВРАТ: РЕШЕНИЕ АДМИНИСТРАТОРА ===
async def resolve_refund(refund_id: int, user_id: int, approve: bool) -> str:
    """Администратор подтверждает/отклоняет возврат.

    Прерогатива админа: в отличие от пользователя, он может вернуть деньги
    даже вне окна автовозврата. Возвращает текст-итог.
    """
    with db() as conn:
        row = conn.execute("SELECT * FROM refunds WHERE id = ?", (refund_id,)).fetchone()
        if not row:
            return "Заявка на возврат не найдена."
        row = dict(row)
        if row["status"] != "pending":
            return f"Заявка №{refund_id} уже обработана (статус: {row['status']})."
        if approve:
            ok, msg = await create_yookassa_refund(row["payment_id"], row["amount"], row["user_id"])
        else:
            ok, msg = True, ""

    if approve and not ok:
        with db() as conn:
            conn.execute(
                "UPDATE refunds SET status = 'failed', decided_at = ?, decided_by = ? "
                "WHERE id = ?",
                (datetime.now().isoformat(), user_id, refund_id),
            )
        return f"❌ Не удалось провести возврат: {msg}"

    new_status = "approved" if approve else "denied"
    with db() as conn:
        conn.execute(
            "UPDATE refunds SET status = ?, decided_at = ?, decided_by = ?, "
            "balance_kept = ? WHERE id = ?",
            (new_status, datetime.now().isoformat(), user_id, 0 if approve else row["balance_kept"],
             refund_id),
        )
    if approve:
        cancel_active_subscription(row["user_id"], item_type="")
        note = f"Возврат на **{row['amount']} ₽** по платежу `{row['payment_id']}` подтверждён и проведён."
    else:
        note = f"Заявка №{refund_id} на возврат отклонена."
    return note


# === ГЕНЕРАТОРЫ ТЕКСТА ДЛЯ ФИШЕК ===
def build_improved_prompt_for_avatar(style_key: str, description: str) -> str:
    hint = AVATAR_STYLE_HINTS.get(style_key, AVATAR_STYLE_HINTS["anime"])
    text = (description or "").strip()
    desire = (
        f"аватарка персонажа: {text}" if text else "креативная аватарка персонажа"
    )
    return f"{desire}; стиль: {hint}; портрет в квадратной рамке, детализированный, выразительный"


async def make_meme_caption(description: str) -> str:
    """Придумывает смешную подпись для мема через GigaChat."""
    prompt = (
        "Ты создатель мемов. По описанию ситуации составь ОДНУ короткую смешную подпись "
        "для картинки-мема на русском в молодёжном стиле (не длиннее 12 слов, без оскорблений). "
        f"Ситуация: {description}. Верни только саму подпись одним предложением."
    )
    try:
        return (await gigachat_chat([{"role": "user", "content": prompt}], timeout=45.0)).strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось придумать подпись к мему: %s", exc)
        return f"Когда: {description}"


async def explain_like_im_five(topic: str) -> str:
    """Объясняет школьную тему за 30 секунд на примере игр и мемов."""
    prompt = (
        "Объясни тему простым языком за 30 секунд, понятным подростку 12–16 лет. "
        "Используй примеры из игр Minecraft и Brawl Stars и пару мемных сравнений. "
        "Коротко (до 6 предложений), тепло, без занудства и без формул. "
        f"Тема: {topic}"
    )
    try:
        return (await gigachat_chat([{"role": "user", "content": prompt}], timeout=45.0)).strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось объяснить тему: %s", exc)
        return (
            f"🧠 Держи быструю версию по теме «{topic}»:\n"
            "Представь, что это уровень в игре: сначала простой, потом босс. "
            "Разбей на шаги и пройди их по очереди — и всё встанет на места. 🌸"
        )


async def joke_roast(name_or_fact: str) -> str:
    """Дружеская прожарка в молодёжном стиле, строго без оскорблений."""
    prompt = (
        "Сделай ДРУЖЕСКУЮ, добрую прожарку (дружеский подкол) в молодёжном интернет-стиле. "
        "Строго без оскорблений, токсичности, унижений: только тёплый юмор на грани, "
        "который не обидит. Коротко, 2–4 предложения. "
        f"Про кого/что: {name_or_fact}"
    )
    try:
        return (await gigachat_chat([{"role": "user", "content": prompt}], timeout=45.0)).strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось сделать прожарку: %s", exc)
        return f"🔥 Дружище, про «{name_or_fact}» можно рассказать тысячу историй — и все с улыбкой. Главное — ты уникален(а)!"


def build_roast_attachment(user_id: int = 0):
    """Кнопка «Прожарить друга» под результатом дружеской прожарки."""
    link = referral_link(user_id)
    rows = []
    if link:
        rows.append([LinkButton(text="🔥 Прожарить друга", url=link)])
        rows.append([ClipboardButton(text="📋 Скопировать ссылку", payload=link[:1000])])
    rows.append([
        CallbackButton(text="➡️ Ещё прожарка", payload="feature:roast"),
        CallbackButton(text="✨ Фишки", payload="open_features"),
    ])
    return ButtonsPayload(buttons=rows).pack()


# === ЧАСТЬ 5: ОТПРАВКА С УЧЁТОМ ОГРАНИЧЕНИЙ MAX ===
_MD_PAIRS = ("**", "~~", "^^", "`", "++")


def balance_markdown(text: str) -> str:
    """MAX применяет разметку только при format=markdown.

    Ответ модели приходит произвольным, и незакрытый маркер (например одиночный
    `**`) съедает часть текста при рендере. Убираем непарные маркеры.
    """
    for token in _MD_PAIRS:
        while text.count(token) % 2:
            idx = text.rfind(token)
            if idx == -1:
                break
            text = text[:idx] + text[idx + len(token):]
    return text


def split_message(text: str, limit: int = MESSAGE_TEXT_LIMIT) -> list[str]:
    """MAX отклоняет текст длиннее 4000 символов, а maxapi бросает ValueError."""
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    buf = ""
    for para in text.split("\n"):
        piece = para if not buf else "\n" + para
        if len(buf) + len(piece) <= limit:
            buf += piece
            continue
        if buf:
            chunks.append(buf)
            buf = ""
        while len(para) > limit:
            cut = para.rfind(" ", 0, limit)
            if cut < limit // 2:
                cut = limit
            chunks.append(para[:cut].rstrip())
            para = para[cut:].lstrip()
        buf = para
    if buf:
        chunks.append(buf)
    return [c for c in chunks if c.strip()]


async def send_text(target: dict, text: str, attachments=None, *, notify: bool | None = None):
    """Отправляет длинный текст частями с паузой под лимит 2 сообщения/сек."""
    chunks = split_message(text)
    sent = None
    for idx, chunk in enumerate(chunks):
        sent = await bot.send_message(
            text=chunk,
            attachments=attachments if idx == 0 else None,
            notify=notify,
            **target,
        )
        if idx < len(chunks) - 1:
            await asyncio.sleep(MESSAGE_RATE_DELAY)
    return sent


# ===== ПРИВЕТСТВЕННОЕ ВИДЕО (welcome_video_token) =====
# Токен приветственного видео хранится в bot_settings под ключом
# 'welcome_video_token' И кэшируется в оперативную память (_CACHED_…),
# чтобы /start срабатывал моментально без обращения к БД и API.
_CACHED_WELCOME_VIDEO_TOKEN: str = ""


def _welcome_cached_token() -> str:
    """Возвращает токен из памяти, если он совпадает с хэшем текущего файла."""
    global _CACHED_WELCOME_VIDEO_TOKEN
    file_hash = _welcome_video_file_hash()
    saved_hash = get_welcome_video_hash()
    # Хэш файла изменился (файл пересоздан) — токен устарел, сбрасываем.
    if saved_hash and file_hash and saved_hash != file_hash:
        _CACHED_WELCOME_VIDEO_TOKEN = ""
        return ""
    if _CACHED_WELCOME_VIDEO_TOKEN:
        return _CACHED_WELCOME_VIDEO_TOKEN
    # Инициализация из БД при первом обращении.
    token = get_welcome_video_token()
    if token:
        _CACHED_WELCOME_VIDEO_TOKEN = token
    return token


def get_welcome_video_token() -> str:
    """Токен приветственного видео из bot_settings ("" если не задан)."""
    with db() as conn:
        row = conn.execute(
            "SELECT value FROM bot_settings WHERE key = 'welcome_video_token'"
        ).fetchone()
    return str(row["value"]) if row and row["value"] else ""


def set_welcome_video_token(token: str) -> None:
    """Сохраняет токен приветственного видео в bot_settings и в память."""
    global _CACHED_WELCOME_VIDEO_TOKEN
    _CACHED_WELCOME_VIDEO_TOKEN = str(token or "")
    with db() as conn:
        conn.execute(
            "INSERT INTO bot_settings (key, value) VALUES ('welcome_video_token', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(token or ""),),
        )


def get_welcome_video_url() -> str:
    """URL загруженного приветственного видео из bot_settings ("" если нет)."""
    with db() as conn:
        row = conn.execute(
            "SELECT value FROM bot_settings WHERE key = 'welcome_video_url'"
        ).fetchone()
    return str(row["value"]) if row and row["value"] else ""


def set_welcome_video_url(url: str) -> None:
    """Сохраняет URL приветственного видео (нужен для мгновенной отправки по токену)."""
    with db() as conn:
        conn.execute(
            "INSERT INTO bot_settings (key, value) VALUES ('welcome_video_url', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(url or ""),),
        )


def _welcome_video_file_hash() -> str:
    """MD5-хэш текущего файла welcome_video.mp4 (для привязки кеша к содержимому)."""
    p = welcome_video_path()
    if not p:
        return ""
    try:
        h = hashlib.md5()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:  # noqa: BLE001
        return ""


def get_welcome_video_hash() -> str:
    """Сохранённый хэш файла welcome_video.mp4 из bot_settings ("" если нет)."""
    with db() as conn:
        row = conn.execute(
            "SELECT value FROM bot_settings WHERE key = 'welcome_video_hash'"
        ).fetchone()
    return str(row["value"]) if row and row["value"] else ""


def set_welcome_video_hash(h: str) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO bot_settings (key, value) VALUES ('welcome_video_hash', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(h or ""),),
        )


def clear_welcome_video_token() -> None:
    """Убирает приветственное видео (токен обнуляется) — и из памяти, и из БД."""
    set_welcome_video_token("")
    set_welcome_video_url("")
    set_welcome_video_hash("")


def welcome_video_path() -> str | None:
    """Путь к локальному welcome_video.mp4 в корне проекта, если файл существует."""
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), WELCOME_VIDEO_FILENAME)
    return p if os.path.isfile(p) else None


def _read_welcome_video() -> bytes | None:
    """Возвращает валидные байты приветственного видео (MP4), иначе None.

    Проверяем сигнатуру ftyp и минимальный размер, чтобы никогда не прикреплять
    битый файл (иначе MAX покажет «не удалось показать запись»).
    """
    p = welcome_video_path()
    if not p:
        return None
    try:
        with open(p, "rb") as f:
            data = f.read()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось прочитать приветственное видео: %s", exc)
        return None
    if not _is_valid_mp4(data):
        logger.warning("Приветственное видео не является валидным MP4: %r", p)
        return None
    return data


def _is_valid_mp4(data: bytes) -> bool:
    """True, если байты похожи на настоящий MP4-файл (ftyp-бокс и достаточный размер)."""
    if not data or len(data) < 1024:
        return False
    # ftyp обычно в первых 12 байтах, но бывает с offset 4.
    head = data[:64]
    return b"ftyp" in head


async def _upload_welcome_video_background() -> None:
    """Фоновая загрузка welcome_video.mp4 в MAX с кэшированием токена.

    Вызывается через asyncio.create_task, чтобы не задерживать /start.
    Перезагружает видео в MAX только если изменился MD5-хэш файла
    (привязка кеша welcome_video_token к содержимому welcome_video.mp4).
    """
    try:
        data = _read_welcome_video()
        if not data:
            return
        file_hash = _welcome_video_file_hash()
        # Если файл не менялся и токен уже есть — ничего не делаем.
        if _welcome_cached_token() and get_welcome_video_hash() == file_hash:
            return
        upload = await bot.upload_media(
            InputMediaBuffer(data, filename=WELCOME_VIDEO_FILENAME, type="video")
        )
        t = upload.payload.token if upload and upload.payload else ""
        # Сохраняем и URL (для мгновенной отправки по токену без повторной загрузки).
        u = getattr(upload.payload, "url", "") if upload and upload.payload else ""
        if t:
            set_welcome_video_token(t)
            if u:
                set_welcome_video_url(u)
            set_welcome_video_hash(file_hash)
            logger.info("Приветственное видео загружено (фон), токен сохранён")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Фоновая загрузка приветственного видео не удалась: %s", exc)


async def ensure_welcome_video_token() -> str:
    """Возвращает токен приветственного видео из кэша/БД мгновенно.

    Если токена ещё нет, но welcome_video.mp4 есть — запускает фоновую
    загрузку и возвращает "" (со следующего старта ролик прикрепится).
    """
    token = _welcome_cached_token()
    if token:
        return token
    if not welcome_video_path():
        return ""
    # Токена нет, файл есть: грузим в фоне, не блокируя старт.
    _spawn(_upload_welcome_video_background())
    return ""


def build_welcome_video_attachment() -> list | None:
    """Возвращает вложение приветственного видео для отправки по токену.

    Если токен уже загружен (memory/БД) — строим вложение без повторной передачи
    файла в сеть: используем сохранённый token (и url, если есть). Так ролик
    отправляется мгновенно (за <1 с) для каждого следующего пользователя.
    """
    token = _welcome_cached_token()
    if not token:
        return None
    payload: dict = {"token": token}
    url = get_welcome_video_url()
    if url:
        payload["url"] = url
    try:
        from maxapi.types.attachments.attachment import AttachmentUpload
        return [AttachmentUpload(type="video", payload=payload)]
    except Exception:  # noqa: BLE001
        # Запасной путь: если не удаётся построить по токену — читаем локальный файл.
        data = _read_welcome_video()
        if not data:
            return None
        return [InputMediaBuffer(data, filename=WELCOME_VIDEO_FILENAME, type="video")]


IMAGE_EXTENSIONS = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/bmp": "bmp",
    "image/webp": "webp",
    "image/tiff": "tiff",
    "image/avif": "avif",
}


def detect_image_mime(data: bytes) -> str | None:
    """MIME по сигнатуре байтов. Пустой ответ — не картинка (например JSON ошибки)."""
    for sig, mime in _IMAGE_SIGNATURES:
        if data.startswith(sig):
            return mime
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:8] in (b"ftypavif", b"ftypavis"):
        return "image/avif"
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        return "image/tiff"
    return None


def _strip_bottom_watermark(image_bytes: bytes) -> bytes:
    """Аккуратно обрезает нижние 6% высоты картинки (убирает возможный водяной знак).

    Бесплатные генераторы иногда ставят свой логотип/копирайт внизу даже при
    nologo=true. Отрезаем нижние 6% высоты и сохраняем в PNG/JPEG с качеством 95.
    Если Pillow (PIL) не установлен — возвращаем байты без изменений (без ошибки).
    """
    if not image_bytes or not _PIL_AVAILABLE:
        return image_bytes
    try:
        img = Image.open(BytesIO(image_bytes))
        if img.mode in ("P", "RGBA", "LA"):
            img = img.convert("RGBA")
            # Для сохранения в JPEG прозрачность нужно свести на фон.
            background = Image.new("RGB", img.size, (255, 255, 255))
            background.paste(img, mask=img.split()[-1] if img.mode == "RGBA" else None)
            img = background
        elif img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        w, h = img.size
        crop_h = max(1, int(round(h * 0.06)))
        if h <= crop_h:
            return image_bytes
        cropped = img.crop((0, 0, w, h - crop_h))

        out = BytesIO()
        # Сохраняем в том же формате, что и источник, но с высоким качеством.
        fmt = img.format or "JPEG"
        if fmt.upper() == "PNG":
            cropped.save(out, format="PNG", optimize=True)
        elif fmt.upper() == "WEBP":
            cropped.save(out, format="WEBP", quality=95)
        else:
            cropped.save(out, format="JPEG", quality=95)
        return out.getvalue()
    except Exception as e:  # noqa: BLE001
        # Никогда не роняем отправку картинки из-за обрезки.
        logger.warning("Не удалось обрезать нижний край картинки: %s", e)
        return image_bytes


class ImageGate:
    """Троттлинг генерации: бесплатный лимит Pollinations — 1 картинка в 45 с на IP.

    Все пользователи бота делят один IP сервера, поэтому очередь держится
    глобально. Если слот освободится позже IMAGE_MAX_WAIT — отказываем сразу,
    не вешая обработчик на неопределённый срок.
    """

    def __init__(self, interval: float | None = None, max_wait: float | None = None) -> None:
        self._lock = asyncio.Lock()
        self._next_slot = 0.0
        self._interval = IMAGE_FREE_INTERVAL if interval is None else interval
        self._max_wait = IMAGE_MAX_WAIT if max_wait is None else max_wait

    async def acquire(self) -> tuple[bool, float]:
        """Возвращает (разрешено, сколько ждали)."""
        if POLLINATIONS_API_KEY:
            return True, 0.0

        wait = max(0.0, self._next_slot - time.monotonic())
        if wait > self._max_wait:
            return False, wait

        async with self._lock:
            # Ожидаем уже под локом: пока мы ждали очереди, слот мог сдвинуться.
            waited = 0.0
            while True:
                wait = max(0.0, self._next_slot - time.monotonic())
                if wait <= 0:
                    break
                if waited + wait > self._max_wait:
                    return False, waited
                await asyncio.sleep(wait)
                waited += wait
            self._next_slot = time.monotonic() + self._interval
            return True, waited


_image_gate = ImageGate()


async def fetch_image_bytes(url: str) -> tuple[bytes | None, str]:
    """Скачивает картинку одним запросом. Возвращает (байты | None, причина отказа).

    Таймаут IMAGE_DOWNLOAD_TIMEOUT (15 с) и обычный User-Agent, чтобы внешние
    сервисы (Pollinations) не резали запрос. Повтор с другим промптом делает
    вызывающий код (_image_via_pollinations), поэтому здесь лишних пауз нет.
    """
    headers = {"Accept": "image/*", "User-Agent": "Mozilla/5.0"}
    if POLLINATIONS_API_KEY:
        headers["Authorization"] = f"Bearer {POLLINATIONS_API_KEY}"

    try:
        async with httpx.AsyncClient(
            timeout=IMAGE_DOWNLOAD_TIMEOUT, follow_redirects=True, verify=SSL_CONTEXT
        ) as client:
            resp = await client.get(url, headers=headers)
    except Exception as e:  # noqa: BLE001
        logger.error("Не удалось скачать изображение: %s", e)
        return None, "error"

    if resp.status_code in (402, 429):
        retry_after = resp.headers.get("Retry-After")
        if retry_after and retry_after.isdigit():
            _image_gate._next_slot = max(
                _image_gate._next_slot, time.monotonic() + int(retry_after)
            )
        else:
            # Retry-After не всегда приходит; подстрахуемся штатным интервалом.
            _image_gate._next_slot = max(
                _image_gate._next_slot, time.monotonic() + IMAGE_FREE_INTERVAL
            )
        logger.info("Pollinations: лимит бесплатных генераций (HTTP %s)", resp.status_code)
        return None, "limit"

    if resp.status_code >= 500:
        logger.warning("Pollinations: HTTP %s", resp.status_code)
        return None, "unavailable"

    if resp.status_code != 200:
        logger.warning("Pollinations: неожиданный HTTP %s", resp.status_code)
        return None, "error"

    data = resp.content
    # Реальный файл изображения должен быть значимым (>15 КБ) и иметь сигнатуру,
    # иначе это HTML-заглушка/ошибка, а не картинка.
    if len(data) <= 15 * 1024 or not detect_image_mime(data):
        logger.error("Pollinations вернул не полноценное изображение (%d б): %.120r", len(data), data[:120])
        return None, "not_image"

    return data, ""


async def _deliver_image(target: dict, data: bytes, caption: str) -> bool:
    """Отправляет байты картинки вложением MAX.

    Перед отправкой картинка прогоняется через _strip_bottom_watermark: аккуратно
    обрезаются нижние 6% высоты, чтобы гарантированно убрать возможный водяной
    знак/логотип бесплатного генератора (даже если nologo не помог).
    """
    try:
        # Убираем возможный водяной знак с нижнего края (Pillow либо без изменений).
        # Pillow-декодирование/кодирование — CPU-тяжёлая синхронная работа: выносим
        # в отдельный поток, чтобы не блокировать event loop.
        data = await asyncio.to_thread(_strip_bottom_watermark, data)
        # Расширение в имени важно: сервер MAX смотрит на него при приёме файла.
        mime = detect_image_mime(data) or "image/jpeg"
        ext = IMAGE_EXTENSIONS.get(mime, "jpg")
        await bot.send_message(
            text=caption,
            attachments=[InputMediaBuffer(data, filename=f"image.{ext}", type="image")],
            **target,
        )
        return True
    except Exception as e:  # noqa: BLE001
        logger.error("Не удалось отправить изображение вложением: %s", e)
        await send_text(
            target,
            "🎨 Картинку нарисовал, но отправить не получилось — сервис вложений "
            "ответил ошибкой. Попробуй, пожалуйста, ещё раз! 🌸"
        )
        return False


# === ЛОКАЛЬНАЯ ДИЗАЙН-СТУДИЯ (открытки и баннеры на Pillow) ===
# 100% безотказно: без внешних генераторов картинок. GigaChat-Lite придумывает
# короткий яркий заголовок, плюс локальный движок Pillow рисует стильный макет.
# Два женских и мужских голоса для озвучки — голоса edge-tts используются и тут
# как справочник, но текст придумывает GigaChat (см. ниже).
DESIGN_GIGACHAT_MODEL = os.getenv("DESIGN_GIGACHAT_MODEL", "GigaChat-Lite").strip()
DESIGN_LITE_TIMEOUT = float(os.getenv("DESIGN_LITE_TIMEOUT", "8"))
DESIGN_IMAGE_TIMEOUT = float(os.getenv("DESIGN_IMAGE_TIMEOUT", "12"))

# Кнопки-запуск дизайн-студии (пейлоады).
DESIGN_OPEN_PAYLOAD = "design:open"
DESIGN_ACTION_PAYLOAD = "design:action"
# Голоса озвучки (мужской/женский) — используем предустановленные edge-tts.
TTS_VOICE_FEMALE = os.getenv("TTS_VOICE_FEMALE", "ru-RU-SvetlanaNeural").strip()
TTS_VOICE_MALE = os.getenv("TTS_VOICE_MALE", "ru-RU-DmitryNeural").strip()

# Маппинг «формат запроса -> размер в px» для Pillow-макета.
_DESIGN_FMT_PX = {
    "square": (1080, 1080),
    "vertical": (1080, 1920),
    "horizontal": (1920, 1080),
}

# Слова-маркеры формата, которые пользователь мог приписать к запросу.
_DESIGN_FMT_TRIGGERS = {
    "vertical": ("тикток", "тик ток", "tiktok", "сторис", "reels", "рилс", "вертикаль", "для рекл"),
    "horizontal": ("баннер", "афиша", "обложка", "ютуб", "youtube", "горизонталь", "для ютуба", "реклам"),
}


def _detect_design_format(req: str) -> str:
    """Определяет формат макета ('square'|'vertical'|'horizontal') по тексту запроса."""
    low = (req or "").lower()
    for fmt, words in _DESIGN_FMT_TRIGGERS.items():
        if any(w in low for w in words):
            return fmt
    return "square"


def _extract_quoted_user_text(req: str) -> str | None:
    """Возвращает текст в кавычках «...»/'...' из запроса (если пользователь сам
    указал заголовок). Иначе None — заголовок придумает GigaChat."""
    m = re.search(r"[«\"'](.{1,80})[»\"']", req)
    if m:
        return m.group(1).strip()
    return None


async def _design_copy_with_lite(req: str) -> tuple[str, str]:
    """GigaChat-Lite за ~2 секунды придумывает короткий яркий заголовок и
    подзаголовок на русском. При любом сбое возвращаем безопасные заготовки,
    чтобы студия работала 100% автономно."""
    default_h, default_s = _design_default_copy(req)
    try:
        messages = [
            {"role": "system", "content": (
                "Ты — креативный копирайтер-дизайнер. По теме создай КОРОТКИЙ яркий "
                "заголовок (до 6 слов) и подзаголовок (до 10 слов) на русском языке "
                "для открытки/баннера. Ответь СТРОГО в двух строках без лишнего текста "
                "и без кавычек:\nЗАГОЛОВОК: ...\nПОДЗАГОЛОВОК: ..."
            )},
            {"role": "user", "content": f"Тема/повод: {req[:300]}"},
        ]
        out = await gigachat_chat(messages, model=DESIGN_GIGACHAT_MODEL, timeout=DESIGN_LITE_TIMEOUT)
        h, s = default_h, default_s
        for line in out.splitlines():
            line = line.strip()
            if line.lower().startswith("заголовок") or line.lower().startswith("заголовок:"):
                h = line.split(":", 1)[1].strip() or h
            elif line.lower().startswith("подзаголовок") or line.lower().startswith("подзаголовок:"):
                s = line.split(":", 1)[1].strip() or s
        if h and s:
            return h[:80], s[:140]
        return default_h, default_s
    except Exception as exc:  # noqa: BLE001
        logger.warning("GigaChat-Lite не придумал текст (использую заготовку): %s", exc)
        return default_h, default_s


def _design_default_copy(req: str) -> tuple[str, str]:
    """Безопасная заготовка (на случай сбоя GigaChat): заголовок/подзаголовок."""
    low = (req or "").strip()
    if not low:
        return "Душевные пожелания", "С праздником!"
    return "С праздником!", "Будьте счастливы"


def _font_path(prefer_bold: bool = True) -> str:
    """Находит жирный шрифт с поддержкой кириллицы. Сначала DejaVuSans-Bold,
    затем системные Arial Bold / Segoe UI Bold (без квадратиков)."""
    candidates = [
        r"C:\Windows\Fonts\DejaVuSans-Bold.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\segoeuib.ttf",
        r"C:\Windows\Fonts\DejaVuSans.ttf",
        r"C:\Windows\Fonts\arial.ttf",
    ]
    if not prefer_bold:
        candidates = [
            r"C:\Windows\Fonts\DejaVuSans.ttf",
            r"C:\Windows\Fonts\arial.ttf",
            r"C:\Windows\Fonts\segoeui.ttf",
        ] + candidates
    for p in candidates:
        if os.path.exists(p):
            return p
    return r"C:\Windows\Fonts\arial.ttf"


def _load_font(size: int, prefer_bold: bool = True) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(_font_path(prefer_bold), size)
    except Exception:  # noqa: BLE001
        return ImageFont.load_default()


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> list[str]:
    """Разбивает текст на строки по ширине, не ломая кириллицу и слова."""
    if not text:
        return [""]
    words = text.split()
    lines, cur = [], ""
    for w in words:
        trial = (cur + " " + w).strip()
        if draw.textlength(trial, font=font) <= max_width:
            cur = trial
        else:
            if cur:
                lines.append(cur)
            # Слово длиннее width — принудительно переносим по символам.
            if draw.textlength(w, font=font) > max_width:
                part = ""
                for ch in w:
                    if draw.textlength(part + ch, font=font) > max_width:
                        lines.append(part)
                        part = ch
                    else:
                        part += ch
                cur = part
            else:
                cur = w
    if cur:
        lines.append(cur)
    return lines or [text]


def _design_hsl_to_rgb(h_: float, s_: float, l_: float) -> tuple[int, int, int]:
    """HSL -> RGB (для приятных палитр градиентов)."""
    c = (1 - abs(2 * l_ - 1)) * s_
    x = c * (1 - abs((h_ / 60) % 2 - 1))
    m = l_ - c / 2
    if h_ < 60:
        r, g, b = c, x, 0
    elif h_ < 120:
        r, g, b = x, c, 0
    elif h_ < 180:
        r, g, b = 0, c, x
    elif h_ < 240:
        r, g, b = 0, x, c
    elif h_ < 300:
        r, g, b = x, 0, c
    else:
        r, g, b = c, 0, x
    return (int((r + m) * 255), int((g + m) * 255), int((b + m) * 255))


def _design_palette(req: str) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    """Подбирает 2 цвета градиента по поводу (праздник, любовь, бизнес и т.п.)."""
    low = (req or "").lower()
    if any(w in low for w in ("день рождени", "с днём рождени", "юбилей", "праздник", "новый год", "новогод")):
        return (255, 175, 64), (255, 82, 82)        # тёплый золотисто-красный
    if any(w in low for w in ("люблю", "любов", "свадьб", "women", "девушк", "8 мар", "валентин", "весна")):
        return (255, 128, 171), (128, 82, 255)      # розово-фиолетовый
    if any(w in low for w in ("бизнес", "работ", "офис", "конференц", "продаж", "скидк", "стартап", "бренд")):
        return (36, 156, 255), (20, 40, 140)        # синий
    if any(w in low for w in ("покуп", "магазин", "скид", "распродаж", "акци", "баннер")):
        return (255, 80, 120), (120, 20, 160)       # красный-фиолет
    if any(w in low for w in ("природа", "цветы", "поздрав", "доброе утро", "спасибо", "тёпл")):
        return (80, 210, 130), (36, 156, 255)       # зелёно-синий
    return (80, 140, 255), (150, 60, 220)           # фирменный светло- синий→фиолет


def _render_design(req: str, header: str, subheader: str, fmt: str = "square") -> bytes:
    """Синхронный движок Pillow: рисует стильный макет и возвращает PNG-байты.

    Дизайн: глубокий градиентный фон со свечением, декоративная рамка-карточка,
    световые акценты, крупная чёткая кириллица. Работает без внешних генераторов.
    """
    w, h = _DESIGN_FMT_PX.get(fmt, (1080, 1080))
    c1, c2 = _design_palette(req)

    # Глубокий вертикальный градиент.
    img = Image.new("RGB", (w, h), c1)
    d = ImageDraw.Draw(img)
    for y in range(h):
        t = y / max(1, h - 1)
        r = int(c1[0] + (c2[0] - c1[0]) * t)
        g = int(c1[1] + (c2[1] - c1[1]) * t)
        b = int(c1[2] + (c2[2] - c1[2]) * t)
        d.line((0, y, w, y), fill=(r, g, b))

    # Мягкое свечение (световые акценты) по углам через blur-маску.
    glow_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow_layer)
    for cx, cy, rad, alpha in [
        (w * 0.12, h * 0.10, int(min(w, h) * 0.55), 70),
        (w * 0.88, h * 0.88, int(min(w, h) * 0.5), 60),
        (w * 0.92, h * 0.06, int(min(w, h) * 0.3), 45),
    ]:
        gd.ellipse((cx - rad, cy - rad, cx + rad, cy + rad), fill=(255, 255, 255, alpha))
    glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(max(10, min(w, h) // 3)))
    img = Image.alpha_composite(img.convert("RGBA"), glow_layer).convert("RGB")
    d = ImageDraw.Draw(img)

    # Декоративная карточка-рамка (скруглённая внутренняя рамка с тонкой обводкой).
    margin = int(min(w, h) * 0.05)
    d.rounded_rectangle((margin, margin, w - margin, h - margin),
                        radius=int(min(w, h) * 0.045),
                        outline=(255, 255, 255, int(255 * 0.55)),
                        width=max(2, int(min(w, h) * 0.012)))

    # Декоративные точки-разделители.
    small = max(3, int(min(w, h) * 0.02))
    dot_y = int(h * 0.30)
    for i in range(3):
        x = w // 2 + (i - 1) * int(min(w, h) * 0.06)
        d.ellipse((x - small, dot_y - small, x + small, dot_y + small), fill=(255, 255, 255, 220))

    # Подзаголовок (средний, аккуратный перенос).
    sub_font = _load_font(max(26, int(min(w, h) * 0.045)), prefer_bold=False)
    sub_lines = _wrap_text(d, subheader, sub_font, int(w * 0.78))
    sub_line_h = int(min(w, h) * 0.07)
    sub_block_h = len(sub_lines) * sub_line_h
    sub_y = int(h * 0.42)

    # Заголовок (крупный жирный).
    head_font = _load_font(int(min(w, h) * 0.13), prefer_bold=True)
    head_lines = _wrap_text(d, header, head_font, int(w * 0.82))
    head_line_h = int(min(w, h) * 0.145)

    # Блок с рамкой вокруг текста (стильная карточка).
    text_w = int(w * 0.86)
    card_top = int(h * 0.10)
    card_bottom = int(h * 0.78)
    card = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    cd = ImageDraw.Draw(card)
    cd.rounded_rectangle((int(w * 0.02), card_top, w - int(w * 0.02), card_bottom),
                         radius=int(min(w, h) * 0.05), fill=(255, 255, 255, 34),
                         outline=(255, 255, 255, 110), width=max(2, int(min(w, h) * 0.008)))
    img = Image.alpha_composite(img.convert("RGBA"), card).convert("RGB")
    d = ImageDraw.Draw(img)

    # Заголовок по центру над подзаголовком.
    head_block_h = len(head_lines) * head_line_h
    total_h = head_block_h + sub_block_h + int(min(w, h) * 0.05)
    y = int((h - total_h) / 2)
    for ln in head_lines:
        tw = d.textlength(ln, font=head_font)
        d.text(((w - tw) / 2, y), ln, font=head_font, fill=(255, 255, 255))
        y += head_line_h
    y += int(min(w, h) * 0.04)
    for ss in sub_lines:
        tw = d.textlength(ss, font=sub_font)
        d.text(((w - tw) / 2, y), ss, font=sub_font, fill=(240, 240, 255))
        y += sub_line_h

    out = BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()


async def send_design_image(target: dict, req: str, requester_id: int = 0) -> bool:
    """Полный цикл Дизайн-студии: GigaChat-Lite придумывает текст, Pillow рисует.

    1) Если пользователь сам дал заголовок в кавычках — берём его.
    2) Иначе GigaChat-Lite сочиняет заголовок + подзаголовок (за ~2с).
    3) Pillow в asyncio.to_thread рендерит макет (за ~0.3с) — без внешних API.
    Возвращает True, если изображение отправлено пользователю.
    """
    fmt = _detect_design_format(req)
    if requester_id:
        track_usage(requester_id, "design")
    chat_id = (target or {}).get("chat_id")
    if chat_id:
        await send_typing_action(chat_id)
    await send_text(target, "🎨 Дизайн-студия собирает макет, секунду...", None, notify=False)

    user_text = _extract_quoted_user_text(req)
    if user_text:
        header, sub = user_text, ""
    else:
        header, sub = await _design_copy_with_lite(req)

    data = await asyncio.to_thread(_render_design, req, header, sub, fmt)
    mime = detect_image_mime(data) or "image/png"
    ext = IMAGE_EXTENSIONS.get(mime, "png")
    try:
        await bot.send_message(
            text=f"🖼 Готово! Вот стильная {'открытка' if fmt != 'horizontal' else 'открытка/баннер'} по теме «{req[:80]}»:",
            attachments=[InputMediaBuffer(data, filename=f"design.{ext}", type="image")],
            **target,
        )
        return True
    except Exception as e:  # noqa: BLE001
        logger.error("Не удалось отправить дизайн-макет: %s", e)
        await send_text(target, "🎨 Макет готов, но отправить не вышло — сервис вложений ошибся. Попробуй ещё раз! 🌸")
        return False


# === ОЗВУЧКА ТЕКСТА (локально через edge-tts) ===
# Кнопка «Озвучить текст»: пользователь выбирает голос, вводит текст — получает
# чистый .mp3. Никаких внешних нестабильных генераторов, только edge-tts.
TTS_OPEN_PAYLOAD = "tts:open"
TTS_VOICE_FEMALE_BTN = "tts:voice:female"
TTS_VOICE_MALE_BTN = "tts:voice:male"
# wait_state, в котором бот ждёт текст для озвучки (после выбора голоса).
TTS_WAIT_STATE = "tts_text"


# === ДОКУМЕНТ WORD (.docx) ===
# Кнопка «📄 Документ Word»: бот просит тему, генерирует текст через GigaChat
# и собирает настоящий .docx-файл (python-docx), отправляя его вложением.
DOC_OPEN_PAYLOAD = "doc:open"
DOC_WAIT_STATE = "doc_topic"


def _build_docx_bytes(text: str, title: str) -> bytes:
    """Собирает .docx из готового текста (СИНХРОННАЯ функция, через to_thread).

    Возвращает байты .docx. Бросает исключение, если python-docx недоступен.
    """
    if not _DOCX_AVAILABLE:
        raise RuntimeError("python-docx not installed")
    from docx import Document
    from docx.shared import Pt
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    import io

    doc = Document()
    # Заголовок документа.
    h = doc.add_heading((title or "Документ").strip(), level=1)
    h.alignment = WD_ALIGN_PARAGRAPH.CENTER
    # Основной текст: обычный параграф, переносы строк сохраняем.
    for block in (text or "").split("\n"):
        p = doc.add_paragraph()
        run = p.add_run(block if isinstance(block, str) else "")
        run.font.size = Pt(12)
    stream = io.BytesIO()
    doc.save(stream)
    return stream.getvalue()


async def make_document_for_user(target: dict, user_id: int, topic: str) -> bool:
    """Генерирует текст документа через GigaChat и отправляет .docx вложением."""
    topic = (topic or "").strip()
    if not topic:
        await send_text(target, "📄 Напиши, какой документ нужен (например: «реферат про космос», «заявление на отпуск», «резюме»).")
        return False
    if not _DOCX_AVAILABLE:
        await send_text(
            target,
            "⚠️ Генерация Word-файлов временно недоступна (не установлен python-docx). "
            "Попробуй чуть позже!",
            [build_main_menu_attachment(user_id)],
        )
        return False
    sys_prompt = (
        "Ты — помощник, который составляет готовые документы на русском языке. "
        f"Пользователь просит документ: «{topic}». "
        "Составь полный, структурированный документ: заголовок, при необходимости адресат/автор, "
        "разделы и краткий логичный текст. Пиши грамотно, по делу, без лишней воды и без слащавости. "
        "Верни ТОЛЬКО текст документа (без технических пояснений)."
    )
    chat_id = target.get("chat_id")
    if chat_id:
        await send_typing_action(chat_id)
    try:
        content = await asyncio.wait_for(
            gigachat_chat(
                [{"role": "system", "content": sys_prompt},
                 {"role": "user", "content": topic}],
                timeout=45.0,
            ),
            timeout=doc_synth_timeout(),
        )
    except asyncio.TimeoutError:
        await send_text(target, "⚠️ Генерация документа заняла слишком много времени. Попробуй ещё раз чуть позже!", [build_main_menu_attachment(user_id)])
        return False
    except Exception as exc:  # noqa: BLE001
        logger.warning("GigaChat не сгенерировал документ: %s", exc)
        await send_text(target, "⚠️ Не удалось сгенерировать документ. Попробуй ещё раз!", [build_main_menu_attachment(user_id)])
        return False
    text = (content or "").strip()
    if not text:
        await send_text(target, "⚠️ Не удалось сформировать текст документа. Попробуй ещё раз!", [build_main_menu_attachment(user_id)])
        return False
    # Собираем .docx в фоновом потоке, чтобы не блокировать event loop.
    try:
        doc_bytes = await asyncio.to_thread(_build_docx_bytes, text, topic)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось собрать .docx: %s", exc)
        await send_text(target, "⚠️ Не удалось собрать Word-файл. Попробуй ещё раз!", [build_main_menu_attachment(user_id)])
        return False
    try:
        await bot.send_message(
            text="📄 Документ готов!",
            attachments=[InputMediaBuffer(doc_bytes, filename="document.docx", type="file")],
            **target,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("Не удалось отправить .docx: %s", exc)
        await send_text(target, "📄 Документ сгенерирован, но не удалось отправить файл. Попробуй ещё раз!", [build_main_menu_attachment(user_id)])
        return False
    await send_text(target, "Хочешь ещё один документ? Просто опиши его темой!", [build_main_menu_attachment(user_id)])
    return True


def doc_synth_timeout() -> float:
    return 55.0


def build_tts_attachment():
    """Клавиатура выбора голоса для озвучки: Женский (Светлана) / Мужской (Дмитрий)."""
    return ButtonsPayload(buttons=[
        [
            CallbackButton(text="👩 Женский (Светлана)", payload=TTS_VOICE_FEMALE_BTN),
            CallbackButton(text="👨 Мужской (Дмитрий)", payload=TTS_VOICE_MALE_BTN),
        ],
        [
            CallbackButton(text="🌸 Главное меню", payload="main_menu"),
        ],
    ]).pack()


async def _deliver_tts_mp3(target: dict, data: bytes, caption: str) -> bool:
    """Отправляет синтезированный .mp3 как голосовое вложение MAX."""
    try:
        await bot.send_message(
            text=caption,
            attachments=[InputMediaBuffer(data, filename="voice.mp3", type="audio")],
            **target,
        )
        return True
    except Exception as e:  # noqa: BLE001
        logger.error("Не удалось отправить озвучку: %s", e)
        await send_text(target, "🔊 Озвучил текст, но не смог отправить аудио — сервис вложений ошибся. Попробуй ещё раз! 🌸")
        return False


async def send_tts_for_user(target: dict, text: str, voice: str, requester_id: int = 0) -> bool:
    """Генерирует .mp3 через edge-tts выбранным голосом и отправляет пользователю.

    Если edge-tts недоступен (закрывает соединение / блокирует IP) — озвучка
    идёт через надёжный резерв GigaChat TTS / Pollinations в synthesize_speech.

    Весь синтез жёстко ограничен таймаутом TTS_SYNTH_TIMEOUT (15 с): при любой
    перегрузке сервера озвучки не ждём 2 минуты, а вежливо сообщаем и
    разблокируем меню.
    """
    async def _synth():
        data = await _synthesize_edge_tts(text, voice=voice)
        if data:
            return data
        # На случай сбоя выбранного голоса — идём в общую цепочку резервов.
        data2, _ = await synthesize_speech(text)
        return data2
    try:
        data = await asyncio.wait_for(_synth(), timeout=TTS_SYNTH_TIMEOUT)
    except asyncio.TimeoutError:
        logger.warning("TTS: таймаут %ss (user=%s)", TTS_SYNTH_TIMEOUT, requester_id or "?")
        await send_text(
            target,
            "⚠️ Сервер озвучки сейчас перегружен, попробуйте нажать «Озвучить» чуть позже",
        )
        return False
    if not data:
        await send_text(target, "🔊 Не получилось озвучить — сервис синтеза временно недоступен. Попробуй чуть позже! 🌸")
        return False
    return await _deliver_tts_mp3(target, data, "🎙 Готово, вот озвучка:")


# === ГЕНЕРАЦИЯ ВИДЕО (AI .mp4 через Pollinations Video API) ===
# Команды-триггеры, запускающие генерацию видео прямо из чата.
# Прямые команды на дизайн: «сделай открытку/баннер/обложку/объявление ...».
_DESIGN_CMD_RE = re.compile(
    r"^\s*(?:сделай|создай|сгенер|сгенерируй)\s+(?:мне\s+)?"
    r"(?:красив\w+|стильн\w+|ярк\w+)?\s*(?:открытк\w+|баннер\w+|обложк\w+|объявлени\w+|плакат\w+|афиш\w+)"
    r"(?:\.|:)?\s*(.*)$",
    re.IGNORECASE,
)
# Прямые команды на озвучку: «озвучь / озвучи / озвучка / синтез ...».
_TTS_CMD_RE = re.compile(
    r"^\s*(?:озвучь|озвучи|озвуч|синтезируй|синтез)\b\s*(?:мой\s+|этот\s+|текст\s+|это\s+)?(.*)$",
    re.IGNORECASE,
)
VIDEO_START_TRIGGERS = (
    "сделай видео", "создай видео", "сгенерируй видео", "снять видео",
    "сделай ролик", "создай ролик", "сгенерируй ролик",
)
_VIDEO_CMD_RE = re.compile(
    r"^\s*(?:сделай|создай|сгенерируй|сниму|снять)\s+"
    r"(?:мне\s+)?(?:красивое\s+|зрелищное\s+|эффектное\s+|короткое\s+|короткий\s+)?"
    r"видео\b\s*(?:про\s+|о\s+|:)?\s*(.*)$",
    re.IGNORECASE,
)
_VIDEO_PREFIX_RE = re.compile(r"^\s*видео[:：]\s*(.+)$", re.IGNORECASE)


def detect_video_request(text: str) -> str:
    """Возвращает описание видео из прямых команд, иначе "" (нет команды).

    Поддерживает: «сделай видео про ...», «создай красивое видео ...»,
    «сгенерируй видео: ...», «видео: ...». Если после команды пусто —
    возвращает специальный маркер "", и вызывающий код переводит в режим ожидания.
    """
    if not text:
        return ""
    low = text.strip()
    # Прямой префикс «видео: ...» / «видео:...»
    m = _VIDEO_PREFIX_RE.match(low)
    if m:
        desc = m.group(1).strip()
        return desc if desc else "."
    m = _VIDEO_CMD_RE.match(low)
    if m:
        desc = m.group(1).strip()
        # Оставляем маркер "." если описания нет — тогда просим уточнить.
        return desc if desc else "."
    return ""


_VIDEO_VERTICAL_WORDS = (
    "тик ток", "тикток", "tiktok", "вертикаль", "вертикальную", "сторис",
    "shorts", "рилс", "рилсы", "reels", "сторис",
)


async def translate_video_prompt_to_en(prompt: str) -> str:
    """Превращает короткую идею пользователя в кинематографичный EN-промпт.

    «Вау-режиссёр» через GigaChat-Lite: динамичная сцена, движение камеры,
    свет и детализация.
    """
    sys_prompt = (
        "Ты — кинорежиссёр и промпт-инженер для нейросети видеогенерации. "
        "Пользователь просит абсолютно любую видеосцену (природа, машины, люди, "
        "фантастика, города, животные, реклама, TikTok-тренды, абстракция и т.д.). "
        "Преврати его идею в эффектное кинематографичное английское описание видеосцены. "
        "Верни ТОЛЬКО описание на английском, без пояснений и кавычек. "
        "Обязательно добавь в конец: cinematic tracking shot, dramatic volumetric "
        "lighting, smooth fluid motion, vibrant colors, photorealistic, 4k, "
        "ultra detailed, no watermark, no logo."
    )
    try:
        out = (
            await gigachat_chat(
                [{"role": "system", "content": sys_prompt}, {"role": "user", "content": prompt}],
                timeout=IMAGE_TRANSLATE_TIMEOUT,
                model=IMAGE_TRANSLATE_MODEL,
            )
        ).strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось оформить видео-промпт через %s: %s", IMAGE_TRANSLATE_MODEL, exc)
        out = ""
    out = (out or "").strip('" „ “ ”«»\'`').strip()
    out = re.sub(r"^(translation|перевод|prompt|english)\s*[:：-]\s*", "", out, flags=re.IGNORECASE).strip()
    out = out.splitlines()[0].strip() if out else ""
    if not out or len(out) < 5:
        # Запасной кинематографичный промпт по идее (очищенной от мусора).
        idea = (prompt or "").strip()
        out = (
            f"{idea}, cinematic tracking shot, dramatic volumetric lighting, "
            f"smooth fluid motion, vibrant colors, photorealistic, 4k, ultra detailed"
        )
    # Гарантируем запрет водяного знака в самом конце (если модель не добавила).
    if "no watermark" not in out.lower():
        out = out.rstrip(", .") + ", no watermark, no logo, clean edges"
    return out[:260]


def _video_mp4_check(data: bytes) -> bool:
    """True, если байты похожи на MP4-файл (ftyp-бокс в начале или далее)."""
    if len(data) < 12:
        return False
    for off in (0, 4, 8):
        if data[off:off + 4] == b"ftyp":
            return True
    return False


async def generate_video_bytes(prompt: str) -> tuple[bytes | None, str]:
    """Генерирует .mp4-ролик через Pollinations Video API.

    Основной запрос: gen.pollinations.ai/video/{prompt}?model=seedance
    Резерв (при сбое/ошибке): video.pollinations.ai/prompt/{prompt}?model=wan
    Параметры: nologo=true, aspectRatio=9:16/16:9, key из POLLINATIONS_API_KEY.
    Таймаут 90 с. Проверяем реальный контент (.mp4 ftyp и len>10000).

    Возвращает (байты | None, причина отказа).
    """
    en = await translate_video_prompt_to_en(prompt)
    logger.info("Video prompt EN: %s", en)
    low = (prompt or "").lower()
    vertical = any(w in low for w in _VIDEO_VERTICAL_WORDS)
    aspect = "9:16" if vertical else "16:9"

    encoded = urllib.parse.quote(en)
    key_part = f"&key={urllib.parse.quote(POLLINATIONS_API_KEY)}" if POLLINATIONS_API_KEY else ""

    # Основной URL: gen.../video/{prompt}?model=seedance&nologo=true&aspectRatio=...
    primary_url = (
        f"{POLLINATIONS_VIDEO_BASE_URL}/{encoded}"
        f"?model=seedance&nologo=true&aspectRatio={aspect}"
    )
    if key_part:
        primary_url += key_part

    headers = {"User-Agent": "Mozilla/5.0"}

    async def _fetch_quick(url: str) -> tuple[bytes | None, str]:
        # Быстрый облачный запрос: максимум 6 секунд на рендер.
        try:
            async with httpx.AsyncClient(
                timeout=6.0, follow_redirects=True, verify=SSL_CONTEXT
            ) as client:
                resp = await client.get(url, headers=headers)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Видео: быстрый облачный запрос (таймаут/сеть): %s", exc)
            return None, "error"
        if resp.status_code in (402, 429):
            return None, "limit"
        if resp.status_code >= 500:
            logger.warning("Видео-генератор: HTTP %s (%s)", resp.status_code, url[:60])
            return None, "unavailable"
        if resp.status_code != 200:
            logger.warning("Видео-генератор: неожиданный HTTP %s (%s)", resp.status_code, url[:60])
            return None, "error"
        data = resp.content
        # Проверяем, что это реальный MP4 (ftyp) и достаточно большой ролик,
        # а не HTML-страница ошибки или заглушка.
        if len(data) <= 10000:
            logger.warning("Видео-генератор вернул слишком маленький ответ (%d б)", len(data))
            return None, "not_video"
        head = data[:64]
        if b"ftyp" not in head and not _video_mp4_check(data):
            logger.warning("Видео-генератор вернул не MP4: %.120r", data[:120])
            return None, "not_video"
        return data, ""

    # 1) основной seedance (не дольше 6 секунд)
    data, reason = await _fetch_quick(primary_url)
    if data:
        return data, ""
    if reason == "limit":
        return None, "limit"

    # 2) при таймауте/ошибке — мгновенно локальный кино-генератор из кадров.
    logger.info("Облачное видео не удалось (%s), монтируем кино-ролик локально", reason or "error")
    try:
        mp4 = await _generate_animated_video_fallback(prompt, vertical=vertical)
        if mp4 and _video_mp4_check(mp4) and len(mp4) > 10000:
            return mp4, ""
    except Exception as exc:  # noqa: BLE001
        logger.warning("Локальная сборка видео не удалась: %s", exc)

    return None, reason or "error"


# === ЛОКАЛЬНЫЙ КИНО-ГЕНЕРАТОР (резерв при сбое облачного видео) ===
async def fetch_image_bytes_build_shot(prompt_en: str, width: int, height: int) -> tuple[bytes | None, str]:
    """Генерирует один кадр сюжета для кино-ролика (flux, enhance=false, nologo)."""
    encoded = urllib.parse.quote(prompt_en)
    seed = random.randint(0, 10_000_000)
    url = (
        f"{POLLINATIONS_BASE_URL}/prompt/{encoded}"
        f"?model=flux&width={width}&height={height}&nologo=true&seed={seed}"
        f"&enhance=false&safe=true"
    )
    return await fetch_image_bytes(url)


def _crossfade(a, b, t):
    """Плавный кроссфейд между двумя кадрами."""
    aa = a.convert("RGBA")
    bb = b.convert("RGBA")
    alpha = int(255 * max(0.0, min(1.0, t)))
    blended = Image.blend(aa, bb, alpha / 255.0)
    return blended.convert("RGB")


def _compose_mp4_from_frames(frames, width: int, height: int) -> bytes:
    """Монтирует 6-сек H.264 (crf=18, 24fps) MP4 из кадров с наездом и кроссфейдами."""
    import io as _io

    import imageio
    try:
        import numpy as np
    except Exception:  # noqa: BLE001
        np = None

    from PIL import Image

    imgs = []
    for fb in frames:
        im = Image.open(_io.BytesIO(fb)).convert("RGB")
        im = im.resize((width, height), Image.Resampling.LANCZOS)
        imgs.append(im)

    fps = 24
    total_frames = int(fps * 6.0)
    n = len(imgs)

    def _as_array(img):
        if np is not None:
            return np.asarray(img)
        # Без numpy: через raw bytes (используем flister-совместимый путь)
        arr = img.tobytes()
        return arr

    out = _io.BytesIO()
    writer = imageio.get_writer(
        out, format="mp4", fps=fps, codec="libx264", quality=6, macro_block_size=None
    )
    for i in range(total_frames):
        t = i / max(total_frames - 1, 1)
        zoom = 1.0 + 0.08 * t  # плавный наезд
        scene_f = t * (n - 1)
        idx0 = min(int(scene_f), n - 1)
        idx1 = min(idx0 + 1, n - 1)
        mix = scene_f - idx0
        frame = _crossfade(imgs[idx0], imgs[idx1], mix)
        cw, ch = width, height
        new_w = int(cw / zoom)
        new_h = int(ch / zoom)
        left = int((cw - new_w) / 2)
        top = int((ch - new_h) / 2)
        frame = frame.crop((left, top, left + new_w, top + new_h)).resize(
            (cw, ch), Image.Resampling.LANCZOS
        )
        frame = _as_array(frame)
        writer.append_data(frame)
    writer.close()
    return out.getvalue()


async def _generate_animated_video_fallback(prompt: str, vertical: bool = False) -> bytes | None:
    """Локальный кино-генератор: собирает 6-сек MP4 из 3 кадров сюжета.

    Параллельно (asyncio.gather) генерирует 3 связанных кинематографичных кадра через
    исправленный генератор картинок (flux, enhance=false, nologo=true) в нужном формате,
    затем через Pillow (LANCZOS) и imageio-ffmpeg (в to_thread) монтирует чистый
    H.264-ролик (24 fps, crf=18) с плавным наездом + кроссфейдами между сценами.
    """
    width, height = (576, 1024) if vertical else (1024, 576)
    en = await translate_video_prompt_to_en(prompt)
    plot = en.split(",")[0].strip() if en else (prompt or "").strip()
    shots = [
        f"{plot}, opening wide establishing shot, cinematic composition, "
        "highly detailed, sharp focus, natural lighting, 8k, no watermark, no logo",
        f"{plot}, medium cinematic tracking shot, dramatic light, "
        "highly detailed, sharp focus, photorealistic, no watermark, no logo",
        f"{plot}, close cinematic hero shot, dramatic sky, "
        "highly detailed, sharp focus, photorealistic, no watermark, no logo",
    ]

    async def _shot(n: int) -> bytes | None:
        data, _ = await fetch_image_bytes_build_shot(shots[n], width, height)
        return data

    results = await asyncio.gather(*[_shot(i) for i in range(len(shots))], return_exceptions=True)
    frames_bytes = []
    for r in results:
        if isinstance(r, bytes) and r:
            frames_bytes.append(r)
    if len(frames_bytes) < 2:
        logger.warning("Недостаточно кадров для кино-ролика (%d)", len(frames_bytes))
        return None

    try:
        return await asyncio.to_thread(_compose_mp4_from_frames, frames_bytes, width, height)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Ошибка сборки MP4 из кадров: %s", exc)
        return None


async def _deliver_video(target: dict, data: bytes, caption: str) -> bool:
    """Отправляет байты MP4-ролика вложением видео в MAX.

    Небольшая пауза перед отправкой даёт серверу MAX обработать загруженный файл;
    при первом сбое делается одна быстрая повторная попытка.
    """
    try:
        # Даём серверу MAX мгновение на обработку ролика.
        await asyncio.sleep(1.0)
        try:
            await bot.send_message(
                text=caption,
                attachments=[InputMediaBuffer(data, filename="video.mp4", type="video")],
                **target,
            )
            return True
        except Exception as first_err:  # noqa: BLE001
            # Одна повторная попытка после короткой паузы — часто помогает при
            # временном сбое загрузки.
            logger.warning("Первая отправка видео не удалась (%s), повтор...", first_err)
            await asyncio.sleep(2.0)
            await bot.send_message(
                text=caption,
                attachments=[InputMediaBuffer(data, filename="video.mp4", type="video")],
                **target,
            )
            return True
    except Exception as e:  # noqa: BLE001
        logger.error("Не удалось отправить видео вложением: %s", e)
        await send_text(
            target,
            "🎬 Ролик сгенерировал, но отправить не получилось — сервис вложений "
            "ответил ошибкой. Попробуй, пожалуйста, ещё раз! 🌸"
        )
        return False


async def send_generated_video(target: dict, prompt: str, requester_id: int = 0) -> bool:
    """Генерирует и отправляет видео. Возвращает True при успехе."""
    if is_nsfw_filter_enabled() and is_nsfw_or_prohibited(prompt):
        await send_text(target, NSFW_REFUSE_TEXT, None, notify=False)
        return False

    # Статус перед стартом: ролик рисуется 15–35 секунд.
    chat_id = target.get("chat_id")
    if chat_id:
        await send_typing_action(chat_id)
    await send_text(target, "🎬 Генерирую красивое видео, это займёт 15–35 секунд... ✨", None, notify=False)

    data, reason = await generate_video_bytes(prompt)
    if not data:
        text = {
            "limit": (
                "🎬 Видео-сервис сейчас взял паузу (лимит генераций). Попробуй через "
                "минутку — я сохраню твою задумку! 🌸"
            ),
            "unavailable": (
                "🎬 Видео-генератор временно недоступен. Попробуй, пожалуйста, чуть позже! 🌸"
            ),
            "not_video": (
                "🎬 Не получилось: сервис вернул не видео. Попробуй описать сюжет проще "
                "или повтори запрос ещё раз. 🌸"
            ),
        }.get(reason) or "🎬 Не получилось создать видео. Попробуй описать сюжет иначе или повтори позже! 🌸"
        await send_text(target, text)
        return False

    return await _deliver_video(target, data, "🎬 Вот твоё видео! ✨")


async def _start_video_for_user(target: dict, chat_id, description: str, user_id: int, user: dict | None = None):
    """Вспомогательная проверка доступа и запуск генерации видео.

    Во время 7-дневного триала / платной подписки / для админа видео генерируется
    свободно. После окончания триала — вежливое предложение подписки от 99 ₽.
    """
    if user is None:
        user = get_user_by_id(user_id) or {"user_id": user_id, "plan": "free"}
    # Фильтр 18+ даже при активном доступе.
    if is_nsfw_filter_enabled() and is_nsfw_or_prohibited(description):
        await send_text(target, NSFW_REFUSE_TEXT, None, notify=False)
        return
    # Право: админ | активный триал | оплаченная подписка. Иначе — витрина тарифов.
    allowed = is_admin(user_id) or user.get("plan") in ("trial", "premium", "express", "basic")
    if not allowed:
        fresh = user
        # Уточняем: если триал истёк физически, но в БД ещё 'trial' — пересчитаем.
        if user.get("plan") == "trial" and user.get("trial_until"):
            try:
                if datetime.fromisoformat(user["trial_until"]) < datetime.now():
                    allowed = False
            except (TypeError, ValueError):
                pass
        await send_text(
            target,
            "⏳ Ваш 7-дневный пробный период закончился. Чтобы продолжить создавать видео, "
            "картинки и общаться без ограничений, оформите подписку от 99 ₽ — выберите "
            "тариф на витрине ниже 👇",
            [build_tariffs_attachment(user_id)],
        )
        return
    track_usage(user_id, "video")
    ok = await send_generated_video(target, description, requester_id=user_id)
    if ok:
        await send_text(
            target,
            "🎬 Ролик готов! Создать ещё один или что-то изменить?",
            [build_main_menu_attachment(user_id)],
        )


# === ОТПРАВКА АУДИО (ГОЛОСОВОЕ СООБЩЕНИЕ) ===
def detect_audio_mime_for_synth(data: bytes) -> tuple[str, str]:
    """(MIME, расширение) для синтезированного аудио по сигнатуре."""
    if data.startswith(b"OggS"):
        head = data[:200]
        if b"opus" in head:
            return "audio/opus", "opus"
        return "audio/ogg", "ogg"
    if data.startswith(b"ID3") or (len(data) > 2 and data[:2] in (b"\xff\xf3", b"\xff\xfb", b"\xff\xf1")):
        return "audio/mp3", "mp3"
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return "audio/x-wav", "wav"
    if data.startswith(b"fLaC"):
        return "audio/flac", "flac"
    return "audio/ogg", "ogg"


async def deliver_audio(target: dict, data: bytes, caption: str) -> bool:
    """Отправляет байты аудио голосовым вложением MAX."""
    try:
        mime, ext = detect_audio_mime_for_synth(data)
        # Голосовые в мессенджерах традиционно .ogg/.opus; имя важно для сервера.
        filename = f"voice.{ext}"
        await bot.send_message(
            text=caption,
            attachments=[InputMediaBuffer(data, filename=filename, type="audio")],
            **target,
        )
        return True
    except Exception as e:  # noqa: BLE001
        logger.error("Не удалось отправить аудио вложением: %s", e)
        await send_text(
            target,
            "🔊 Озвучил ответ, но отправить голосовое не получилось — сервис вложений "
            "ответил ошибкой. Попробуй ещё раз! 🌸"
        )
        return False


def _run_in_background(coro) -> asyncio.Task:
    """Запускает корутину в фоне, не блокируя обработчик кнопки.

    Каждый callback обрабатывается в отдельной задаче диспетчера; если мы
    прямо здесь `await` дорогой синтез речи, этот обработчик «зависает»,
    а в polling-режиме диспетчер может ждать следующее событие. Фоновая
    задача отпускает обработчик мгновенно: меню и остальные кнопки работают.
    """
    task = asyncio.create_task(coro)
    return task


async def send_voice_of_reply(target: dict, text: str) -> bool:
    """Озвучивает текст через GigaChat TTS и присылает голосовым сообщением.

    Синтез жёстко ограничен таймаутом TTS_SYNTH_TIMEOUT (15 с): при перегрузке
    сервера вежливо сообщаем и разблокируем меню, не ждя 2 минуты.
    """
    try:
        data, reason = await asyncio.wait_for(
            synthesize_speech(text), timeout=TTS_SYNTH_TIMEOUT
        )
    except asyncio.TimeoutError:
        logger.warning("TTS(голос ответа): таймаут %ss", TTS_SYNTH_TIMEOUT)
        await send_text(
            target,
            "⚠️ Сервер озвучки сейчас перегружен, попробуйте нажать «Озвучить» чуть позже",
        )
        return False
    if not data:
        logger.warning("Синтез речи не удался: %s", reason or "unknown")
        await send_text(
            target,
            "🔊 Не получилось озвучить ответ прямо сейчас — сервис синтеза речи временно "
            "недоступен. Попробуй чуть позже! 🌸"
        )
        return False
    return await deliver_audio(target, data, "")


async def send_generated_image(target: dict, prompt_en: str, requester_id: int = 0) -> bool:
    """Рисует и отправляет картинку. Возвращает True, если пользователь её получил.

    Генерация идёт единственным быстрым генератором — Pollinations на модели flux
    (832x832). Kandinsky из цепочки убран: он мог отвечать до 12 секунд и
    задерживал выдачу. Повтор при сбое уже встроен в _image_via_pollinations.

    Сразу при получении запроса включается «печатает…» и отправляется короткий
    статус-текст, который уходит раньше готовой картинки (пользователь видит,
    что бот рисует, а не молчит).
    """
    # Безопасный режим: запрос 18+ / откровенный / насильственный мгновенно
    # блокируется БЕЗ вызова генератора (если фильтр включён в админке).
    if is_nsfw_filter_enabled() and is_nsfw_or_prohibited(prompt_en):
        await send_text(target, NSFW_REFUSE_TEXT, None, notify=False)
        return False

    # Быстрый статус + «печатает»: не держим пользователя в неизвестности.
    chat_id = target.get("chat_id")
    if chat_id:
        await send_typing_action(chat_id)
    await send_text(target, "🎨 Рисую шедевр, секунду...", None, notify=False)

    # Один быстрый генератор: внутри уже есть 1 повтор через 1 секунду при сбое.
    data, reason = await _image_via_pollinations(prompt_en)

    if not data:
        # Владелец получает точную причину: без логов сервера это единственный
        # способ понять, почему у пользователя не получилось нарисовать картинку.
        if ADMIN_ID and requester_id and not is_admin(requester_id):
            try:
                await bot.send_message(
                    user_id=ADMIN_ID,
                    text=(
                        f"🔧 **Сбой генерации картинки**\n"
                        f"• Причина: `{reason or 'unknown'}`\n"
                        f"• Промпт: «{prompt_en[:120]}»\n"
                        f"• Генератор: Pollinations (flux, {IMAGE_WIDTH}x{IMAGE_HEIGHT})"
                    ),
                )
            except Exception as notify_err:  # noqa: BLE001
                logger.debug("Не удалось уведомить админа о сбое картинки: %s", notify_err)
        text = {
            "queue": (
                "🎨 Художник сейчас занят: сервис картинок умеет рисовать не чаще "
                "одной картинки примерно в минуту и очередь уже расписана. "
                "Напиши, пожалуйста, чуть позже — я обязательно рисую тебе то, "
                "что задумано! 🌸"
            ),
            "limit": (
                "🎨 Сервис картинок только что взял паузу — он рисует не чаще одной "
                "картинки в минуту. Попробуй попросить ещё раз через минутку, "
                "я сохраню твою задумку! 🌸"
            ),
            "unavailable": (
                "🎨 Художник временно недоступен: сервис генерации отвечает ошибкой. "
                "Попробуй, пожалуйста, чуть позже! 🌸"
            ),
            "not_image": (
                "🎨 Не получилось: генератор не распознал в запросе просьбу рисовать. "
                "Попробуй описать желаемое проще — например, «нарисуй рыжего лиса в снегу». 🌸"
            ),
        }.get(reason) or (
            "🎨 Не получилось получить картинку. Попробуй описать желаемое "
            "чуть иначе или повтори запрос позже! 🌸"
        )
        await send_text(target, text)
        return False

    return await _deliver_image(target, data, "🎨 Вот картинка по твоему запросу:")


async def edit_or_send(event, target: dict, text: str, attachment=None, *, notification: str | None = None):
    """Правит сообщение с клавиатурой на месте.

    В MAX нет постоянной клавиатуры: каждое новое сообщение оставляет под собой
    свой блок кнопок, и после нескольких нажатий чат превращается в стену меню.
    """
    attachments = [attachment] if attachment is not None else None
    try:
        await event.edit(text=text, attachments=attachments, notification=notification)
    except Exception as e:  # noqa: BLE001
        logger.warning("Не удалось отредактировать сообщение (%s), отправляю новое", e)
        await send_text(target, text, attachments)


# === ЧАСТЬ 6: ИНДИКАТОР ПЕЧАТАНИЯ, ФОНОВАЯ ПРОВЕРКА ТРИАЛА И ОБРАБОТЧИКИ ===
bot = Bot(token=MAX_BOT_TOKEN, format=TextFormat.MARKDOWN, disable_link_preview=True)
dp = Dispatcher(use_create_task=True)

_shutdown_event = asyncio.Event()


async def notify_admin_new_user(user: dict):
    if ADMIN_ID == 0 or not user.get("_is_new_user") or is_admin(user["user_id"]):
        return
    if not get_bool_setting("flag_notify_newuser", False):
        return
    try:
        with db() as conn:
            total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        name = user.get("first_name") or "Без имени"
        uname = f" (@{user['username']})" if user.get("username") else ""
        await bot.send_message(
            user_id=ADMIN_ID,
            text=(
                f"🔔 **Новый пользователь в {BOT_NAME}!**\n"
                f"• Имя: **{name}**{uname}\n"
                f"• ID: `{user['user_id']}`\n"
                f"• Всего пользователей в боте: **{total}**"
            )
        )
    except Exception as e:  # noqa: BLE001
        logger.error("Не удалось отправить уведомление админу о новом пользователе: %s", e)


def _admin_notify_enabled(kind: str) -> bool:
    """Включены ли уведомления владельцу (оплаты / новые пользователи)."""
    if kind == "payment":
        return get_bool_setting("flag_notify_payment", True)
    return get_bool_setting("flag_notify_newuser", False)


async def notify_admin_purchase(user_id: int, item_type: str, amount: int) -> None:
    """Уведомляет владельца об успешной оплате (имя + @ник, без числового ID)."""
    if ADMIN_ID == 0 or not _admin_notify_enabled("payment") or is_admin(user_id):
        return
    try:
        u = get_user_by_id(user_id) or {}
        name = (u.get("first_name") or "Без имени").strip() or "Без имени"
        uname = f" (@{u['username']})" if u.get("username") else ""
        label = {
            "7d": "⚡ Мини (7 дней)", "30d": "🔥 Оптимальный (30 дней)",
            "90d": "👑 Максимум (90 дней)",
            "basic": "⚡ Мини (7 дней)", "premium": "👑 Максимум (90 дней)",
            "express": "🔥 Оптимальный (30 дней)",
            "mode": "PRO-роль",
        }.get(item_type, item_type)
        if item_type.startswith("pack:"):
            label = f"🎟 Пакет {item_type.split(':', 1)[1]} запросов"
        await bot.send_message(
            user_id=ADMIN_ID,
            text=f"💰 **Новая оплата!**\nПользователь: **{name}**{uname}\nТариф: {label}\nСумма: **{amount} ₽**",
        )
    except Exception as e:  # noqa: BLE001
        logger.error("Не удалось уведомить админа об оплате: %s", e)


async def notify_admin_promo(user_id: int, code: str) -> None:
    """Уведомляет владельца об активации промокода (имя + @ник)."""
    if ADMIN_ID == 0 or is_admin(user_id):
        return
    try:
        u = get_user_by_id(user_id) or {}
        name = (u.get("first_name") or "Без имени").strip() or "Без имени"
        uname = f" (@{u['username']})" if u.get("username") else ""
        await bot.send_message(
            user_id=ADMIN_ID,
            text=f"🎟 **Активирован промокод** `{code}` пользователем **{name}**{uname}",
        )
    except Exception as e:  # noqa: BLE001
        logger.error("Не удалось уведомить админа о промокоде: %s", e)


async def notify_admin_review(user: dict, review_text: str) -> None:
    """Уведомляет владельца о новом отзыве (имя + @ник)."""
    if ADMIN_ID == 0 or is_admin(user.get("user_id")):
        return
    try:
        name = (user.get("first_name") or "Без имени").strip() or "Без имени"
        uname = f" (@{user['username']})" if user.get("username") else ""
        await bot.send_message(
            user_id=ADMIN_ID,
            text=f"⭐ **Новый отзыв от {name}**{uname}:\n«{(review_text or '')[:300]}»",
        )
    except Exception as e:  # noqa: BLE001
        logger.error("Не удалось уведомить админа об отзыве: %s", e)


async def send_typing_action(chat_id: int | None):
    if not chat_id:
        return
    try:
        await bot.send_action(chat_id=chat_id, action=SenderAction.TYPING_ON)
    except Exception:  # noqa: BLE001
        pass


async def typing_loop(chat_id: int | None, stop_event: asyncio.Event):
    while not stop_event.is_set():
        await send_typing_action(chat_id)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=4.0)
        except asyncio.TimeoutError:
            continue


async def send_trial_warning_msg(target: dict, trial_until_iso: str, user: dict | None = None):
    end_str = format_dt_ru(trial_until_iso)
    cd_text = ""
    bar_line = ""
    if user:
        cd = trial_countdown(user)
        if cd["active"] or cd["expired"]:
            cd_text = f"\n⏳ Осталось: **{cd['text']}** (до {cd['ends']})."
            if cd["bar"]:
                bar_line = f"\n   {cd['bar']}"
    await send_text(
        target,
        (
            f"⏰ Напоминаю с заботой: твой бесплатный пробный период в **{BOT_NAME}** заканчивается через 24 часа ({end_str}).{cd_text}{bar_line}\n"
            "Успей протестировать все функции или продлить подписку! "
            "После окончания триала доступ откроется только после оплаты тарифа (Пробный и PRO-роли закроются). "
            "Выбрать тариф заранее можно на витрине ниже! 🌸"
        ),
        [build_tariffs_attachment()],
        notify=False,
    )


async def send_trial_expired_msg(target: dict, user: dict | None = None):
    await send_text(
        target,
        (
            f"🌸 Твой **7-дневный пробный период** в **{BOT_NAME}** только что подошёл к концу.\n\n"
            "⏳ **Ваш 7-дневный пробный период закончился.** Чтобы продолжить пользоваться "
            "ботом без ограничений, оформите подписку от 99 ₽ — подойдёт и быстрый "
            "мини-тариф «🔥 Экспресс» на 3 дня. Выберите тариф на витрине ниже 👇"
        ),
        [build_tariffs_attachment()],
        notify=False,
    )


async def notify_trial_milestones(target: dict, user: dict):
    if is_admin(user["user_id"]):
        return
    if user.get("_just_expired_trial"):
        user["_just_expired_trial"] = False
        await send_trial_expired_msg(target, user)
    elif user.get("_warn_last_day_trial"):
        user["_warn_last_day_trial"] = False
        await send_trial_warning_msg(target, user.get("trial_until", ""), user)


async def _send_winback(user: dict):
    """Персональное предложение вернуться через 24 ч после триала со скидкой 30% на Экспресс."""
    user_id = user["user_id"]
    if is_admin(user_id) or int(user.get("winback_sent") or 0) == 1:
        return
    # Скидка 30% от цены Экспресса (округляем до целого рубля).
    base_price = get_price_express()
    discount_price = max(int(round(base_price * 0.7)), 1)
    with db() as conn:
        conn.execute("UPDATE users SET winback_sent = 1 WHERE user_id = ?", (user_id,))
    target = delivery_target(user)
    link_text = f"🔥 Экспресс со скидкой — {discount_price} ₽ (было {base_price} ₽)"
    try:
        att = ButtonsPayload(buttons=[
            [CallbackButton(text=f"🔥 {link_text}", payload="buy_express")],
            [CallbackButton(text="💎 Все тарифы", payload="open_tariffs")],
        ]).pack()
        await send_text(
            target,
            f"👋 Привет! Мы по тебе скучаем.\n\n"
            f"Твой 7-дневный пробный период закончился, но мы приготовили **персональное предложение**: "
            f"вернись на 3 дня по мини-тарифу «🔥 Экспресс» со **скидкой 30%** — всего **{discount_price} ₽** "
            f"вместо {base_price} ₽.\n\n"
            f"Предложение действует 24 часа! ⏳",
            [att],
            notify=False,
        )
        record_event("winback", f"user={user_id} price={discount_price}")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось отправить авто-дожим %s: %s", user_id, exc)


async def background_trial_watcher():
    """Раз в 10 минут: чаще нет смысла, а нагрузка на БД и API растёт линейно."""
    while not _shutdown_event.is_set():
        try:
            now = datetime.now()
            with db() as conn:
                trial_users = [dict(r) for r in conn.execute(
                    "SELECT * FROM users WHERE plan = 'trial' AND trial_until IS NOT NULL"
                ).fetchall()]

            for u in trial_users:
                if _shutdown_event.is_set():
                    break
                user_id = u["user_id"]
                if is_admin(user_id):
                    continue
                target = delivery_target(u)
                trial_end = datetime.fromisoformat(u["trial_until"])

                if trial_end <= now:
                    with db() as conn:
                        conn.execute(
                            "UPDATE users SET plan = 'free', trial_expired_notified = 1 "
                            "WHERE user_id = ? AND plan = 'trial'", (user_id,)
                        )
                    try:
                        await send_trial_expired_msg(target, u)
                    except Exception as send_err:  # noqa: BLE001
                        logger.error("Ошибка уведомления об окончании триала %s: %s", user_id, send_err)

                elif (trial_end - now) <= timedelta(hours=24) and not u.get("trial_warned"):
                    with db() as conn:
                        conn.execute("UPDATE users SET trial_warned = 1 WHERE user_id = ?", (user_id,))
                    try:
                        await send_trial_warning_msg(target, u["trial_until"], u)
                    except Exception as send_err:  # noqa: BLE001
                        logger.error("Ошибка предупреждения о триале %s: %s", user_id, send_err)

                # Отдельное напоминание за <24 ч до конца (UTC+5), один раз.
                ends_iso = u.get("trial_ends_at") or u.get("trial_until")
                try:
                    ends_dt = datetime.fromisoformat(ends_iso).astimezone(MIASS_TZ)
                    if (ends_dt - datetime.now(MIASS_TZ)) <= timedelta(hours=24) and not u.get("trial_warned_24h"):
                        with db() as conn:
                            conn.execute("UPDATE users SET trial_warned_24h = 1 WHERE user_id = ?", (user_id,))
                        try:
                            await send_text(
                                target,
                                f"⏰ За **менее чем 24 часа** до конца твоего бесплатного периода! "
                                f"Он завершится **{(ends_dt).strftime('%d.%m.%Y в %H:%M')}** (Мск/Миасс UTC+5). "
                                "Оформи тариф заранее, чтобы картинки, видео и чат не прервались. 🌸",
                                [build_tariffs_attachment(user_id)],
                                notify=False,
                            )
                        except Exception as warn_err:  # noqa: BLE001
                            logger.error("Ошибка напоминания <24ч %s: %s", user_id, warn_err)
                except (TypeError, ValueError):
                    pass

            # Платная подписка: предупреждение за 24 часа и уведомление о завершении
            # (по флагам — без дублей), с кнопкой продления.
            try:
                with db() as pconn:
                    paid_users = [dict(r) for r in pconn.execute(
                        "SELECT * FROM users WHERE plan IN ('basic','premium','express') "
                        "AND plan_until IS NOT NULL"
                    ).fetchall()]
                for pu in paid_users:
                    if _shutdown_event.is_set():
                        break
                    uid_p = pu["user_id"]
                    if is_admin(uid_p):
                        continue
                    try:
                        pend = datetime.fromisoformat(pu["plan_until"])
                    except (TypeError, ValueError):
                        continue
                    pnow = datetime.now(MIASS_TZ)
                    pend_m = pend.astimezone(MIASS_TZ)
                    ptgt = delivery_target(pu)
                    if pend_m <= pnow and not pu.get("trial_expired_notified"):
                        # Подписка кончилась — уведомляем с кнопкой продления.
                        with db() as ppc:
                            ppc.execute(
                                "UPDATE users SET plan = 'free', trial_expired_notified = 1 "
                                "WHERE user_id = ? AND plan IN ('basic','premium','express')",
                                (uid_p,),
                            )
                        try:
                            await send_text(
                                ptgt,
                                "⏳ **Ваш доступ закончился** — подписка завершилась.\n"
                                f"Она действовала до {pend_m.strftime('%d.%m.%Y в %H:%M')} (UTC+5).\n"
                                "Продлите доступ, чтобы снова пользоваться ботом без ограничений.",
                                [build_tariffs_attachment(uid_p)],
                                notify=False,
                            )
                        except Exception as send_err:  # noqa: BLE001
                            logger.error("Ошибка уведомления о конце подписки %s: %s", uid_p, send_err)
                    elif (pend_m - pnow) <= timedelta(hours=24) and not pu.get("trial_warned_24h"):
                        with db() as ppc2:
                            ppc2.execute("UPDATE users SET trial_warned_24h = 1 WHERE user_id = ?", (uid_p,))
                        try:
                            await send_text(
                                ptgt,
                                f"⏰ До окончания доступа осталось **менее 24 часов**.\n"
                                f"Подписка действует до {pend_m.strftime('%d.%m.%Y в %H:%M')} (UTC+5).\n"
                                "Продлите сейчас, чтобы доступ не прерывался.",
                                [build_tariffs_attachment(uid_p)],
                                notify=False,
                            )
                        except Exception as warn_err:  # noqa: BLE001
                            logger.error("Ошибка напоминания <24ч подписки %s: %s", uid_p, warn_err)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Обработка подписок в watcher не удалась: %s", exc)

            # Авто-дожим: триал закончился ~24 часа назад, не забанен, не купил, не слали ещё.
            if get_bool_setting("flag_winback", True):
                try:
                    with db() as wc:
                        winback_users = [dict(r) for r in wc.execute(
                            "SELECT * FROM users WHERE plan = 'free' AND winback_sent = 0 "
                            "AND COALESCE(is_banned,0) = 0 AND trial_until IS NOT NULL"
                        ).fetchall()]
                    for wu in winback_users:
                        if _shutdown_event.is_set():
                            break
                        tu = datetime.fromisoformat(wu["trial_until"])
                        elapsed = now - tu
                        # Ровно 24 часа ± 12 часов окна (чтобы watcher успевал поймать).
                        if timedelta(hours=12) <= elapsed <= timedelta(hours=36):
                            await _send_winback(wu)
                except Exception as wexc:  # noqa: BLE001
                    logger.error("Ошибка авто-дожима: %s", wexc)

        except Exception as e:  # noqa: BLE001
            logger.error("Ошибка в фоновой проверке пробного периода: %s", e)

        try:
            await asyncio.wait_for(_shutdown_event.wait(), timeout=600)
        except asyncio.TimeoutError:
            continue


async def send_tariffs_view(target: dict, user: dict):
    await send_text(target, get_tariffs_showcase(user), [build_tariffs_attachment(user["user_id"])])


@dp.bot_started()
async def on_bot_started(event: BotStarted):
    u = event.user
    logger.info("Вход в бота: user_id=%s", u.user_id)
    is_new = not get_user_by_id(u.user_id)
    user = get_or_create_user(
        u.user_id, event.chat_id,
        getattr(u, "username", "") or "",
        getattr(u, "first_name", "") or "",
    )
    await notify_admin_new_user(user)

    # Deep-ссылка AUTH-… — подтверждение входа в АльтСвязь (Альт ID), 0 ₽.
    if await _handle_auth_payload({"chat_id": event.chat_id}, u.user_id, getattr(event, "payload", None)):
        return

    # Deep-ссылка вида https://max.ru/<bot>?start=ref_<id> знакомит приглашённого
    # с тем, кто его позвал, и начисляет бонус пригласившему.
    ref_id = _extract_ref_id(getattr(event, "payload", None))
    if ref_id and is_new:
        if register_referral(u.user_id, ref_id):
            logger.info("Реферал засчитан: inviter=%s, invitee=%s", ref_id, u.user_id)
            _spawn(send_text(
                delivery_target(get_user_by_id(ref_id) or {"user_id": ref_id, "chat_id": ref_id}),
                f"🎉 Ура! По твоей ссылке пришёл друг. Начисляю **+{REF_BONUS_MESSAGES} сообщений** и "
                f"**+{REF_GIFT_IMAGE_EXTRA} бесплатные генерации** к твоему лимиту. "
                f"Всего приглашено: **{int((get_user_by_id(ref_id) or {}).get('ref_count') or 0)}**. Так держать! 🌸",
                notify=False,
            ))
            _spawn(send_text(
                delivery_target(get_user_by_id(u.user_id) or {"user_id": u.user_id, "chat_id": u.user_id}),
                f"🎁 Твой подарок за переход по ссылке друга: **+{REF_GIFT_IMAGE_EXTRA} бесплатные генерации**"
                f"{f' и **+{REF_GIFT_SUBSCRIPTION_DAYS} дня к пробному периоду**' if REF_GIFT_SUBSCRIPTION_DAYS > 0 else ''}!"
                "\nПриятного знакомства! 🌸",
                notify=False,
            ))

    await send_start_greeting({"chat_id": event.chat_id}, user, u.user_id)

    if is_new:
        bonus_today, _, _ = daily_bonus_status(user)
        if bonus_today:
            await asyncio.sleep(MESSAGE_RATE_DELAY)
            await send_text(
                {"chat_id": event.chat_id}, get_bonus_text(user), [build_bonus_attachment(user)]
            )


async def _send_welcome_video_async(target: dict, user_id: int) -> None:
    """Отправляет приветственный видеоролик пользователю (фоновая задача).

    Вызывается через asyncio.create_task из send_start_greeting. Если токен
    видео ещё не загружен в MAX — запускает фоновую загрузку и коротко ждёт
    токен (до ~3 секунд), чтобы ролик отправился и в момент самого первого
    /start. Повторная передача файла не происходит: токен кэшируется в SQLite
    по хэшу файла, поэтому для последующих пользователей ролик уходит за <1 с.
    Любая ошибка загрузки/отправки пишется в лог (не глушится молча).
    """
    try:
        token = _welcome_cached_token()
        if not token and welcome_video_path():
            # Токена ещё нет: запускаем фоновую загрузку и ждём её результата
            # короткое время, чтобы первый ролик тоже ушёл, а не терялся.
            _spawn(_upload_welcome_video_background())
            for _ in range(15):
                token = _welcome_cached_token()
                if token:
                    break
                await asyncio.sleep(0.2)
        await asyncio.sleep(0.1)
        attachments = build_welcome_video_attachment()
        if attachments:
            await send_text(
                target,
                "🎬 Ваш персональный ролик о возможностях AI Companion:",
                attachments,
                notify=False,
            )
        elif not token:
            logger.info("Приветственное видео не отправлено (токен ещё не готов) user=%s", user_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось отправить приветственное видео (user=%s): %s", user_id, exc)


def build_start_message(user: dict) -> str:
    """Стартовое сообщение от имени AI Companion.

    Красиво представляет бота и его актуальные возможности: документы Word,
    умный ИИ-чат 24/7, 7 дней бесплатно + 3 дня за каждого друга, тарифы.
    Про остаток 7-дневного триала сообщаем в пару строк.
    """
    trial_cd = trial_countdown(user)
    # Дата/время окончания триала — строго по Миассу (UTC+5).
    ends_iso = user.get("trial_ends_at") or user.get("trial_until")
    try:
        ends_dt = datetime.fromisoformat(ends_iso).astimezone(MIASS_TZ)
        ends_str = ends_dt.strftime("%d.%m.%Y в %H:%M")
    except (TypeError, ValueError):
        ends_str = "скоро"
    if is_admin(user["user_id"]):
        trial_info = "не ограничен (владелец)"
    elif trial_cd.get("active"):
        trial_info = f"осталось {trial_cd['text']} (до {ends_str})"
    else:
        trial_info = "закончился"
    # Счётчик пользователей — СТРОГО только для владельца.
    admin_line = ""
    if is_admin(user["user_id"]):
        try:
            with db() as conn:
                _total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            admin_line = f"\n👥 Всего пользователей: **{_total} чел.**\n"
        except Exception:  # noqa: BLE001
            admin_line = ""
    return (
        "🤖 **AI Companion** — твой умный ИИ-ассистент в мессенджере MAX!\n"
        "Отвечаю на любые вопросы 24/7 и делаю полезные файлы за секунды.\n"
        "\n"
        "● 📸 Пришли фото задачи, учебника или квитанции — решу и объясню\n"
        "● 📄 Напиши тему или надиктуй голосом — соберу готовый Word (.docx)\n"
        "● 📑 Кинь файл (.docx/.txt) или ссылку на статью — сделаю выжимку\n"
        "● 💬 Спроси любой вопрос по учёбе, работе или дому 24/7\n"
        "\n"
        f"⏳ Твой пробный период: **{trial_info}**.\n"
        "После пробного доступен удобный тариф:\n"
        f"• ⚡ Мини (7 дней) — **{get_price_7d()} ₽**\n"
        f"• 🔥 Оптимальный (30 дней) — **{get_price_30d()} ₽**\n"
        f"• 👑 Максимум (90 дней) — **{get_price_90d()} ₽**\n"
        f"{admin_line}"
        "\n📌 Закрепи меня в списке чатов, чтобы я всегда был под рукой!"
    )


async def send_start_greeting(target: dict, user: dict, user_id: int) -> None:
    """Единая функция отправки приветствия (/start и bot_started).

    Мгновенный старт (<0.2 с): токен видео берётся из кэша БЕЗ блокировки сети.
    1) Первым делом (за ~0.1 с) уходит приветственный текст AI Companion ВМЕСТЕ
       с прикреплённой клавиатурой главного меню [build_main_menu_attachment],
       чтобы все кнопки (включая «⚙️ Админ-панель» для админа) появлялись сразу.
    2) Видеоролик отправляется параллельно в фоне (asyncio.create_task) — на одной
       из первых секунд, не задерживая текст и кнопки.
    """
    # При /start и bot_started очищаем историю диалога пользователя: старые ответы
    # (в т.ч. со словом «Нейро») больше не тянутся в контекст GigaChat и не влияют
    # на то, как ассистент представляется.
    try:
        clear_user_history(user_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось очистить историю %s: %s", user_id, exc)

    t0 = time.monotonic()
    # Подготавливаем вложение главного меню (чтобы мгновенно уйти после проверки).
    main_menu_att = build_main_menu_attachment(user_id)
    t_build = (time.monotonic() - t0) * 1000

    # 1) Приветствие ОБЯЗАТЕЛЬНО с клавиатурой главного меню.
    t1 = time.monotonic()
    await send_text(
        target,
        build_start_message(user),
        [main_menu_att],
    )
    t_menu = (time.monotonic() - t1) * 1000  # включая отправку greeting+меню

    # 1.0) Если пол ещё не выбран и это не владелец — предложить выбрать.
    # Так бот будет правильно обращаться и к парням, и к девушкам.
    if get_user_gender(user_id) == "" and not is_admin(user_id):
        await asyncio.sleep(0.1)
        try:
            await send_text(
                target,
                "Скажи, как к тебе обращаться, чтобы общение было естественным 😊",
                build_gender_attachment(),
            )
        except Exception:  # noqa: BLE001
            pass

    # 1.1) Если у пользователя ещё нет телефона — деликатно предложить поделиться
    # (кнопка MAX запросит контакт). Это позволит владельцу находить юзера по номеру.
    if not (user.get("phone") or "").strip() and not is_admin(user_id):
        await asyncio.sleep(0.1)
        try:
            await send_text(
                target,
                "Добро пожаловать, поделись, пожалуйста, номером — так я смогу находить тебя "
                "в списках владельцу бота (для бонусов и поддержки). Это необязательно, "
                "но удобно!",
                [build_phone_request_attachment()],
            )
        except Exception:  # noqa: BLE001
            pass

    # 2) Видео-ролик: отправляем ПАРАЛЛЕЛЬНО в фоне (asyncio.create_task), чтобы
    # приветственный текст с кнопками ушёл мгновенно, а ролик подъехал на одной из
    # первых секунд. Если токен ещё не загружен — функция сама обеспечит его
    # фоновой загрузкой и отправит файл по токену (за <1 с в следующих запусках).
    t2 = time.monotonic()
    _run_in_background(_send_welcome_video_async(target, user_id))
    t_video = (time.monotonic() - t2) * 1000

    logger.info(
        "START-TIMING user=%s кэш/сборка меню+вложения=%.0fмс | отправка меню=%.0fмс | "
        "видео от старта=%.0fмс",
        user_id, t_build, t_menu, t_video,
    )


@dp.message_callback()
async def on_callback(event: MessageCallback):
    # Подтверждаем нажатие, чтобы клиент не держал индикацию загрузки.
    try:
        await event.ack()
    except Exception:  # noqa: BLE001
        pass

    # Весь обработчик callback обёрнут в try/except: сбой в любой
    # функции (в т.ч. кнопок админки) логируется и НЕ «сбрасывает»
    # меню — пользователь просто не получает ответ вместо падения.
    try:
        await _on_callback_inner(event)
    except Exception as exc:  # noqa: BLE001
        logger.error('Ошибка обработки callback: %s', exc)
        try:
            await event.ack()
        except Exception:  # noqa: BLE001
            pass


async def _on_callback_inner(event):
        payload = event.callback.payload or ""
        user_obj = event.callback.user
        user_id = user_obj.user_id
        chat_id, _ = event.get_ids()
        user = get_or_create_user(
            user_id,
            chat_id or 0,
            getattr(user_obj, "username", "") or "",
            getattr(user_obj, "first_name", "") or "",
        )
        await notify_admin_new_user(user)
        target = {"chat_id": chat_id} if chat_id else {"user_id": user_id}
        await notify_trial_milestones(target, user)

        # Бан и техработ: заблокированные игнорируются, админ всегда работает.
        if is_banned_user(user) and not is_admin(user_id):
            return
        if maintenance_mode() and not is_admin(user_id):
            await edit_or_send(event, target, "🛠 Идёт плановое обновление бота, скоро вернёмся!", None)
            return

        # Анти-спам защита: кнопки тоже считаются запросами.
        allowed_antispam, just_triggered = antispam_gate(user_id, user)
        if just_triggered:
            await edit_or_send(
                event, target,
                "⏳ Слишком много запросов подряд! Сработала защита от спама, подождите 5 минут",
                None,
            )
            return
        if not allowed_antispam:
            return

        if payload == "admin_stats":
            if not is_admin(user_id):
                return
            report = await asyncio.to_thread(get_admin_stats_report)
            await edit_or_send(event, target, report, build_admin_panel_attachment(user_id))
        elif payload == "admin_panel":
            # Вход в админ-панель из главного меню.
            if not is_admin(user_id):
                return
            report = await asyncio.to_thread(get_admin_stats_report)
            await edit_or_send(
                event, target, report, build_admin_panel_attachment(user_id)
            )
        elif payload == "admin_ban_menu":
            if not is_admin(user_id):
                return
            set_ui_state(user_id, {"wait": "admin_ban_id"})
            await edit_or_send(
                event, target,
                "🚫 **Бан / Разбан**\n"
                "Введи **ник** пользователя (`@user` или `ivan`) или **числовой ID** — "
                "я найду его и переключу статус (заблокирован ⇄ разблокирован).",
                build_ban_menu_attachment(),
            )
        elif payload == "back_admin":
            if is_admin(user_id):
                report = await asyncio.to_thread(get_admin_stats_report)
                await edit_or_send(event, target, report, build_admin_panel_attachment(user_id))
            else:
                await edit_or_send(event, target, "🌸 Главное меню", build_main_menu_attachment(user_id))
        elif payload.startswith("admin_ban_set:"):
            if not is_admin(user_id):
                return
            target_id = payload.split(":", 1)[1] or ""
            if target_id.isdigit():
                tg = int(target_id)
                ok = set_user_ban(tg, True)
                if ok:
                    await edit_or_send(event, target, f"🚫 Пользователь `{tg}` заблокирован.", build_admin_panel_attachment(user_id))
                else:
                    await edit_or_send(event, target, "❌ Не удалось (админ заблокировать нельзя или пользователь не найден).", build_admin_panel_attachment(user_id))
            else:
                await edit_or_send(event, target, "❌ Некорректный ID.", build_admin_panel_attachment(user_id))
        elif payload.startswith("admin_unban_set:"):
            if not is_admin(user_id):
                return
            target_id = payload.split(":", 1)[1] or ""
            if target_id.isdigit():
                tg = int(target_id)
                ok = set_user_ban(tg, False)
                await edit_or_send(event, target, f"✅ Пользователь `{tg}` разблокирован." if ok else "❌ Пользователь не найден.", build_admin_panel_attachment(user_id))
            else:
                await edit_or_send(event, target, "❌ Некорректный ID.", build_admin_panel_attachment(user_id))
        elif payload == "admin_grant_menu":
            if not is_admin(user_id):
                return
            set_ui_state(user_id, {"wait": "admin_grant_id"})
            await edit_or_send(
                event, target,
                "🎁 **Выдать подписку**\nВведи ID пользователя, которому хочешь выдать подписку.",
                build_admin_panel_attachment(user_id),
            )
        elif payload.startswith("admin_grant_days:"):
            if not is_admin(user_id):
                return
            parts = payload.split(":")
            if len(parts) >= 3 and parts[1].isdigit() and parts[2].lstrip("-").isdigit():
                tg = int(parts[1])
                days = int(parts[2])
                until = grant_subscription(tg, days)
                label = "♾ навсегда" if days <= 0 else f"+{days} дн."
                try:
                    await bot.send_message(
                        user_id=tg,
                        text=f"🎁 Владелец подарил тебе подписку **{label}** в {BOT_NAME}! 💎",
                    )
                except Exception as send_err:  # noqa: BLE001
                    logger.warning("Не удалось уведомить %s о подарке: %s", tg, send_err)
                record_event("grant", f"admin={user_id} target={tg} days={days}")
                await edit_or_send(event, target, f"✅ Подписка выдана `{tg}` на **{label}** (до {format_dt_ru(until)}).", build_admin_panel_attachment(user_id))
        elif payload.startswith("admin_ban_dynamic:"):
            if not is_admin(user_id):
                return
            tid = payload.split(":", 1)[1] if ":" in payload else ""
            if tid.isdigit():
                ok = set_user_ban(int(tid), True)
                if ok:
                    await edit_or_send(event, target, f"🚫 Пользователь `{tid}` заблокирован.", build_admin_panel_attachment(user_id))
                else:
                    await edit_or_send(event, target, "❌ Не удалось (админ или не найден).", build_admin_panel_attachment(user_id))
        elif payload.startswith("admin_unban_dynamic:"):
            if not is_admin(user_id):
                return
            tid = payload.split(":", 1)[1] if ":" in payload else ""
            if tid.isdigit():
                ok = set_user_ban(int(tid), False)
                await edit_or_send(event, target, f"✅ Пользователь `{tid}` разблокирован." if ok else "❌ Пользователь не найден.", build_admin_panel_attachment(user_id))
        elif payload.startswith("admin_grant_days:"):
            if not is_admin(user_id):
                return
            parts = payload.split(":")
            target_id = parts[1] if len(parts) > 1 else ""
            days_str = parts[2] if len(parts) > 2 else "0"
            if not target_id.isdigit() or not days_str.lstrip("-").isdigit():
                await edit_or_send(event, target, "❌ Некорректные данные.", build_admin_panel_attachment(user_id))
                return
            tg = int(target_id)
            days = int(days_str)
            until = grant_subscription(tg, days)
            label = "♾ навсегда" if days <= 0 else f"+{days} дн."
            try:
                await bot.send_message(
                    user_id=tg,
                    text=f"🎁 Владелец подарил тебе подписку **{label}** в {BOT_NAME}! Приятного пользования! 💎",
                )
            except Exception as send_err:  # noqa: BLE001
                logger.warning("Не удалось уведомить %s о подарке: %s", tg, send_err)
            record_event("grant", f"admin={user_id} target={tg} days={days}")
            await edit_or_send(
                event, target, f"✅ Подписка выдана `{tg}` на **{label}** (до {format_dt_ru(until)}).",
                build_admin_panel_attachment(user_id),
            )
        elif payload.startswith("admin_grant_trial:"):
            if not is_admin(user_id):
                return
            parts = payload.split(":")
            target_id = parts[1] if len(parts) > 1 else ""
            if not target_id.isdigit():
                await edit_or_send(
                    event, target, "❌ Некорректный ID.", build_admin_panel_attachment(user_id)
                )
                return
            tg = int(target_id)
            until = grant_trial(tg, TRIAL_DAYS)
            record_event("grant_trial", f"admin={user_id} target={tg} days={TRIAL_DAYS}")
            try:
                await bot.send_message(
                    user_id=tg,
                    text=f"🎁 Владелец выдал тебе заново **7-дневный пробный период** в {BOT_NAME}! Наслаждайся! 💎",
                )
            except Exception as send_err:  # noqa: BLE001
                logger.warning("Не удалось уведомить %s о новом триале: %s", tg, send_err)
            await edit_or_send(
                event, target,
                f"✅ Пробный период `{tg}` сброшен на **7 дней** (до {format_dt_ru(until)}).",
                build_admin_panel_attachment(user_id),
            )
        elif payload in ("admin_winback_toggle", "admin_winback"):
            if not is_admin(user_id):
                return
            new_val = not get_bool_setting("flag_winback", True)
            set_bool_setting("flag_winback", new_val)
            await edit_or_send(event, target, f"🧲 Авто-дожим: **{'Вкл' if new_val else 'Выкл'}**.", build_admin_panel_attachment(user_id))
        elif payload in ("admin_antispam_toggle", "admin_antispam"):
            if not is_admin(user_id):
                return
            new_val = not get_bool_setting("flag_antispam", True)
            set_bool_setting("flag_antispam", new_val)
            await edit_or_send(
                event, target,
                f"🛡️ Анти-спам: **{'Вкл' if new_val else 'Выкл'}**.\n"
                f"Срабатываний защиты: **{count_antispam_triggers()}**.",
                build_admin_panel_attachment(user_id),
            )
        elif payload == "admin_nsfw_toggle":
            if not is_admin(user_id):
                return
            new_val = not is_nsfw_filter_enabled()
            set_nsfw_filter_enabled(new_val)
            st = "ВКЛ ✅" if new_val else "ВЫКЛ ❌"
            await edit_or_send(
                event, target,
                f"🛡️ Фильтр 18+ (цензура): **{new_val and 'ВКЛ' or 'ВЫКЛ'}**.\n"
                f"Сейчас фильтрация: **{st}**. Запросы 18+ "
                f"{'блокируются' if new_val else 'НЕ блокируются'} перед генерацией.",
                build_admin_panel_attachment(user_id),
            )
        elif payload == "admin_backup":
            if not is_admin(user_id):
                return
            try:
                # Создаём безопасную копию SQLite и упаковываем в .zip в памяти.
                # Отправляем .zip, а не сырой .db — сервер MAX отдаёт HTTP 500 на
                # непонятные двоичные файлы. Тяжёлая синхронная работа — в to_thread.
                def _make_zip() -> bytes:
                    tmp = BytesIO()
                    src = sqlite3.connect(DB_PATH, timeout=30.0)
                    dst = sqlite3.connect(":memory:")
                    try:
                        src.backup(dst)
                    finally:
                        src.close()
                    with dst:
                        backup_bytes = BytesIO()
                        for row in dst.iterdump():
                            backup_bytes.write((row + "\n").encode("utf-8"))
                    # Собираем .zip-архив с файлом database.sql внутри.
                    import zipfile
                    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
                        zf.writestr("ai_companion_backup.sql", backup_bytes.getvalue())
                    return tmp.getvalue()

                zip_bytes = (await asyncio.to_thread(_make_zip)) if _TO_THREAD_OK else _make_zip()
                await bot.send_message(
                    user_id=ADMIN_ID,
                    text="💾 **Бэкап базы данных**",
                    attachments=[InputMediaBuffer(zip_bytes, filename="ai_companion_backup.zip", type="file")],
                )
                await edit_or_send(event, target, "💾 Бэкап (.zip) отправлен тебе в чат.", build_admin_panel_attachment(user_id))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Не удалось сделать бэкап БД: %s", exc)
                await edit_or_send(event, target, "❌ Не удалось сделать бэкап БД.", build_admin_panel_attachment(user_id))
        elif payload == "admin_welcome_video":
            # Настройка приветственного видео. Токен автоматически берётся из
            # локального welcome_video.mp4 (если он есть) и сохраняется в bot_settings.
            if not is_admin(user_id):
                return
            token = await ensure_welcome_video_token()
            if token:
                await edit_or_send(
                    event, target,
                    "✅ Ваше видео установлено и теперь будет прикрепляться при старте бота!\n"
                    "Файл: `welcome_video.mp4`. Чтобы убрать — нажмите «🗑 Удалить стартовое видео».",
                    build_admin_panel_attachment(user_id),
                )
            else:
                await edit_or_send(
                    event, target,
                    "🎥 **Приветственное видео**\n"
                    "Положите файл `welcome_video.mp4` в корень проекта (или пришлите его в этот "
                    "чат). После этого нажмите кнопку ещё раз — бот загрузит его в MAX и "
                    "прикрепит к стартовому сообщению.",
                    build_admin_panel_attachment(user_id),
                )
        elif payload == "admin_welcome_video_del":
            # Удаление приветственного видео (обнуляет токен).
            if not is_admin(user_id):
                return
            clear_welcome_video_token()
            await edit_or_send(
                event, target,
                "🗑 Стартовое видео удалено. Теперь приветствие будет без ролика.",
                build_admin_panel_attachment(user_id),
            )
        elif payload == "admin_usage":
            if not is_admin(user_id):
                return
            await edit_or_send(event, target, get_usage_report(), build_admin_panel_attachment(user_id))
        elif payload == "admin_features":
            if not is_admin(user_id):
                return
            await edit_or_send(event, target, get_new_features_analytics(), build_admin_panel_attachment(user_id))
        elif payload == "admin_profile":
            if not is_admin(user_id):
                return
            set_ui_state(user_id, {"wait": "admin_profile_id"})
            await edit_or_send(event, target, "👤 **Профиль по ID**\nВведи числовой ID пользователя — покажу его подписку, лимиты, роль и статистику.", build_admin_panel_attachment(user_id))
        elif payload == "admin_search":
            if not is_admin(user_id):
                return
            set_ui_state(user_id, {"wait": "admin_search_q"})
            await edit_or_send(event, target, "🔍 **Поиск пользователя**\nВведи имя, ник или часть ID (без @) — найду и покажу кнопками. Выбери нужного.", build_admin_panel_attachment(user_id))
        elif payload == "admin_phone":
            if not is_admin(user_id):
                return
            set_ui_state(user_id, {"wait": "admin_phone_q"})
            await edit_or_send(event, target, "📞 **Поиск по телефону**\nВведи номер или его часть, например `89001234567`, `900123` или `+7 900 123-45-67`. Найду пользователя.", build_admin_panel_attachment(user_id))
        elif payload == "admin_msg":
            if not is_admin(user_id):
                return
            set_ui_state(user_id, {"wait": "admin_msg_id"})
            await edit_or_send(event, target, "💬 **Написать пользователю**\n1) Введи **ID или номер телефона** пользователя (например `89001234567` или `123456789`).\n2) Затем я попрошу текст сообщения.", build_admin_panel_attachment(user_id))
        elif payload.startswith("admin_sel:"):
            if not is_admin(user_id):
                return
            uid = payload.split(":", 1)[1]
            if uid.isdigit():
                u = get_user_by_id(int(uid))
                if u:
                    await edit_or_send(event, target, format_user_line(u) + "\n\nДействия:", build_user_actions_attachment(int(uid)))
                else:
                    await edit_or_send(event, target, "❌ Пользователь не найден.", build_admin_panel_attachment(user_id))
            else:
                await edit_or_send(event, target, "❌ Некорректный ID.", build_admin_panel_attachment(user_id))
        elif payload.startswith("admin_act:"):
            if not is_admin(user_id):
                return
            parts = payload.split(":")
            if len(parts) < 3:
                return
            uid, act = parts[1], parts[2]
            if not uid.isdigit():
                return
            uid_i = int(uid)
            if act == "msg":
                set_ui_state(user_id, {"wait": "admin_msg_text", "target_id": uid_i})
                await edit_or_send(event, target, f"💬 Пользователь `{uid_i}`. Теперь напиши текст сообщения:", build_user_actions_attachment(uid_i))
            elif act == "mode":
                set_ui_state(user_id, {"wait": "admin_mode_key", "target_id": uid_i})
                await edit_or_send(event, target, f"🚫 Пользователь `{uid_i}`. Напиши ключ PRO-роли (business, smm_creator, avito, tiktok, tutor...):", build_user_actions_attachment(uid_i))
            elif act == "reset":
                await edit_or_send(event, target, reset_user_counters(uid_i), build_user_actions_attachment(uid_i))
            elif act == "hist":
                await edit_or_send(event, target, clear_user_history(uid_i), build_user_actions_attachment(uid_i))
        elif payload == "admin_mode":
            if not is_admin(user_id):
                return
            set_ui_state(user_id, {"wait": "admin_mode_id"})
            await edit_or_send(event, target, "🚫 **Разрешить PRO-роль**\n1) Введи ID пользователя.\n2) Напиши ключ роли (например: business, smm_creator, tiktok, tutor, avito, marketer, coder, interview, economist).", build_admin_panel_attachment(user_id))
        elif payload == "admin_plans":
            if not is_admin(user_id):
                return
            await edit_or_send(event, target, get_tariffs_report(), build_admin_panel_attachment(user_id))
        elif payload == "admin_history":
            if not is_admin(user_id):
                return
            set_ui_state(user_id, {"wait": "admin_history_id"})
            await edit_or_send(event, target, "🧹 **История диалогов**\nВведи ID пользователя — покажу его историю. Или напиши `все`, чтобы очистить историю всех.", build_admin_panel_attachment(user_id))
        elif payload == "admin_sac":
            if not is_admin(user_id):
                return
            await edit_or_send(event, target, get_saccharine_filter_status(), build_sac_filter_attachment())
        elif payload.startswith("admin_sac_toggle"):
            if not is_admin(user_id):
                return
            cur = _saccharine_enabled()
            set_bool_setting("saccharine_filter", not cur)
            await edit_or_send(event, target, get_saccharine_filter_status(), build_sac_filter_attachment())
        elif payload.startswith("admin_sac_add"):
            if not is_admin(user_id):
                return
            set_ui_state(user_id, {"wait": "admin_sac_add"})
            await edit_or_send(event, target, "🎚 Введи слово, которое добавить в чёрный список слащавости:", build_sac_filter_attachment())
        elif payload.startswith("admin_sac_rm"):
            if not is_admin(user_id):
                return
            set_ui_state(user_id, {"wait": "admin_sac_rm"})
            await edit_or_send(event, target, "🎚 Введи слово, которое убрать из дополнительные списка слащавости:", build_sac_filter_attachment())
        elif payload == "admin_test":
            if not is_admin(user_id):
                return
            set_ui_state(user_id, {"wait": "admin_test_text"})
            await edit_or_send(event, target, "🧪 **Тест ответа бота**\nВведи текст (например, `привет`) — я прогоню его через бота и покажу, каким будет ответ.", build_admin_panel_attachment(user_id))
        elif payload == "admin_rev":
            if not is_admin(user_id):
                return
            await edit_or_send(event, target, get_revenue_report(7), build_admin_panel_attachment(user_id))
        elif payload == "admin_today":
            if not is_admin(user_id):
                return
            await edit_or_send(event, target, get_today_report(), build_admin_panel_attachment(user_id))
        elif payload == "admin_refunds":
            if not is_admin(user_id):
                return
            rows = get_pending_refund_rows()
            if not rows:
                await edit_or_send(event, target, "🔄 Нет заявок на возврат. Всё чисто!", build_admin_panel_attachment(user_id))
            else:
                await edit_or_send(event, target, get_pending_refunds(), build_refunds_actions_attachment(rows))
        elif payload.startswith("refund_ok:"):
            if not is_admin(user_id):
                return
            rid = payload.split(":", 1)[1]
            if rid.isdigit():
                note = await resolve_refund(int(rid), user_id, True)
                await edit_or_send(event, target, note, build_admin_panel_attachment(user_id))
        elif payload.startswith("refund_no:"):
            if not is_admin(user_id):
                return
            rid = payload.split(":", 1)[1]
            if rid.isdigit():
                note = await resolve_refund(int(rid), user_id, False)
                await edit_or_send(event, target, note, build_admin_panel_attachment(user_id))
        elif payload == "admin_ab":
            if not is_admin(user_id):
                return
            cur = int(get_setting("ab_greeting", "0") or "0")
            nxt = 1 - cur
            set_setting("ab_greeting", str(nxt))
            cur_name = "Вариант A" if cur == 0 else "Вариант B"
            nxt_name = "Вариант B" if nxt == 1 else "Вариант A"
            await edit_or_send(event, target, f"🎯 **A/B тест приветствия**\nБыл: {cur_name} → теперь **{nxt_name}**.\n\nИзменения вступят в силу при следующем /start.", build_admin_panel_attachment(user_id))
        elif payload == "admin_nurture":
            if not is_admin(user_id):
                return
            set_ui_state(user_id, {"wait": "admin_nurture"})
            await edit_or_send(event, target, "📢 **Авто-прогрев**\nЧерез сколько дней после регистрации отправлять прогревающее сообщение? Напиши число (например `2`). Текст задаётся в `NURTURE_TEXT`.", build_admin_panel_attachment(user_id))
        elif payload == "admin_bday":
            if not is_admin(user_id):
                return
            set_ui_state(user_id, {"wait": "admin_birthday"})
            await edit_or_send(event, target, "🎂 **Дни рождения**\nВведи ID пользователя и дату в формате: `ID ММ-ДД` (например `123 05-20`).\n\nИли напиши `идёт` — включить автопоздравление (бот поздравляет по сохранённым датам).", build_admin_panel_attachment(user_id))
        elif payload == "admin_limit":
            if not is_admin(user_id):
                return
            set_ui_state(user_id, {"wait": "admin_limit_id"})
            await edit_or_send(event, target, "🔥 **Персональный лимит**\n1) Введи ID пользователя.\n2) Потом число — лимит сообщений (0 = вернуть системный).", build_admin_panel_attachment(user_id))
        elif payload == "admin_csv":
            if not is_admin(user_id):
                return
            data = await asyncio.to_thread(build_users_csv_bytes)
            try:
                await bot.send_message(
                    text="📤 Список пользователей (CSV):",
                    attachments=[InputMediaBuffer(data, filename="users.csv", type="file")],
                    **target,
                )
            except Exception as exc:  # noqa: BLE001
                logger.error("CSV не отправился: %s", exc)
                await edit_or_send(event, target, "❌ Не удалось отправить CSV.", build_admin_panel_attachment(user_id))
        elif payload == "admin_ftoggles":
            if not is_admin(user_id):
                return
            rows = []
            for key in _FEATURE_TOGGLE_KEYS:
                on = feature_enabled(key)
                rows.append([CallbackButton(text=f"{'🟢' if on else '🔴'} {_FEATURE_TOGGLE_KEYS[key][1]}", payload=f"admin_ft:{key}")])
            rows.append([CallbackButton(text="⬅️ Админ-панель", payload="admin_panel")])
            await edit_or_send(event, target, _feature_toggle_status(), ButtonsPayload(buttons=rows).pack())
        elif payload.startswith("admin_ft:"):
            if not is_admin(user_id):
                return
            key = payload.split(":", 1)[1]
            msg = _toggle_feature(key)
            rows = []
            for k in _FEATURE_TOGGLE_KEYS:
                on = feature_enabled(k)
                rows.append([CallbackButton(text=f"{'🟢' if on else '🔴'} {_FEATURE_TOGGLE_KEYS[k][1]}", payload=f"admin_ft:{k}")])
            rows.append([CallbackButton(text="⬅️ Админ-панель", payload="admin_panel")])
            await edit_or_send(event, target, msg + "\n\n" + _feature_toggle_status(), ButtonsPayload(buttons=rows).pack())
        elif payload == "admin_reminders":
            if not is_admin(user_id):
                return
            await edit_or_send(event, target, get_active_reminders(), build_admin_panel_attachment(user_id))
        elif payload == "admin_reset":
            if not is_admin(user_id):
                return
            set_ui_state(user_id, {"wait": "admin_reset_id"})
            await edit_or_send(event, target, "🔄 **Сброс счётчиков**\nВведи ID пользователя, у которого сбросить дневной/месячный лимит сообщений.", build_admin_panel_attachment(user_id))
        elif payload == "admin_cleanup":
            if not is_admin(user_id):
                return
            set_ui_state(user_id, {"wait": "admin_cleanup_id"})
            await edit_or_send(event, target, "🧹 **Чистка данных**\nВведи ID пользователя, чтобы удалить его историю диалога.\n\nИли напиши `все 90` — удалить пользователей без активности за 90 дней (без оплат).", build_admin_panel_attachment(user_id))
        elif payload == "admin_promo":
            if not is_admin(user_id):
                return
            set_ui_state(user_id, {"wait": "admin_promo_code"})
            await edit_or_send(
                event, target,
                "🎟 **Создать промокод**\nВведи слово промокода (латиница/цифры), затем формат "
                "`СЛОВО, дней, лимит_активаций` (например: `BONUS, 3, 10`).\n\n"
                + get_promocode_list(),
                build_admin_panel_attachment(user_id),
            )
        elif payload == "admin_prices":
            if not is_admin(user_id):
                return
            await edit_or_send(event, target, get_prices_manage_text(), build_prices_attachment())
        elif payload == "admin_promo_delete":
            # Список промокодов с кнопками удаления + возможность ввести текст.
            if not is_admin(user_id):
                return
            set_ui_state(user_id, {"wait": "admin_promo_delete_code"})
            text = "🗑️ **Удаление промокода**\n\n" + get_promocode_list()
            text += "\n\nНажми «❌ КОД» под сообщением или введи название промокода текстом."
            await edit_or_send(event, target, text, build_promo_delete_attachment())
        elif payload.startswith("admin_promo_del:"):
            if not is_admin(user_id):
                return
            code = payload.split(":", 1)[1] if ":" in payload else ""
            code = code.strip()
            if not code:
                await edit_or_send(event, target, "❌ Некорректное название промокода.", build_promo_delete_attachment())
                return
            ok = delete_promocode(code)
            if ok:
                msg = f"✅ Промокод `{code}` удалён."
            else:
                msg = f"❌ Промокод `{code}` не найден (или уже удалён)."
            await edit_or_send(event, target, msg, build_admin_panel_attachment(user_id))
        elif payload.startswith("admin_price_set:"):
            if not is_admin(user_id):
                return
            parts = payload.split(":")
            key = parts[1] if len(parts) > 1 else ""
            val = parts[2] if len(parts) > 2 else ""
            mapping = {"7d": "price_7d", "30d": "price_30d", "90d": "price_90d"}
            skey = mapping.get(key)
            if skey and val.lstrip("-").isdigit():
                set_setting(skey, str(int(val)))
                await edit_or_send(event, target, f"💰 Цена обновлена. {get_prices_manage_text()}", build_prices_attachment())
            else:
                await edit_or_send(event, target, "❌ Некорректная цена.", build_prices_attachment())
        elif payload.startswith("admin_price_ask:"):
            if not is_admin(user_id):
                return
            key = payload.split(":", 1)[1]
            label = {"7d": "✏️ Мини (7 дней)", "30d": "🔥 Оптимальный (30 дней)", "90d": "👑 Максимум (90 дней)"}.get(key, key)
            set_ui_state(user_id, {"wait": "admin_price_val", "price_key": key, "price_label": label})
            await edit_or_send(
                event, target,
                f"💰 Введи новую цену для тарифа «{label}» числом (в рублях).",
                build_prices_attachment(),
            )
        elif payload == "admin_notif":
            if not is_admin(user_id):
                return
            p = get_bool_setting("flag_notify_payment", True)
            n = get_bool_setting("flag_notify_newuser", False)
            await edit_or_send(
                event, target,
                "🔔 **Уведомления владельцу**\n"
                f"• Новые покупки: {'✅ Вкл' if p else '❌ Выкл'}\n"
                f"• Новые пользователи: {'✅ Вкл' if n else '❌ Выкл'}",
                build_notif_attachment(),
            )
        elif payload in ("admin_notif_toggle_payment", "admin_notif_toggle_newuser"):
            if not is_admin(user_id):
                return
            if payload == "admin_notif_toggle_payment":
                set_bool_setting("flag_notify_payment", not get_bool_setting("flag_notify_payment", True))
            else:
                set_bool_setting("flag_notify_newuser", not get_bool_setting("flag_notify_newuser", False))
            p = get_bool_setting("flag_notify_payment", True)
            n = get_bool_setting("flag_notify_newuser", False)
            await edit_or_send(
                event, target,
                "🔔 **Уведомления владельцу**\n"
                f"• Новые покупки: {'✅ Вкл' if p else '❌ Выкл'}\n"
                f"• Новые пользователи: {'✅ Вкл' if n else '❌ Выкл'}",
                build_notif_attachment(),
            )
        elif payload == "admin_maint":
            if not is_admin(user_id):
                return
            cur = get_bool_setting("flag_maintenance", False)
            new_val = not cur
            set_bool_setting("flag_maintenance", new_val)
            await edit_or_send(event, target, f"🔧 Режим техработ: **{'Вкл' if new_val else 'Выкл'}**.", build_admin_panel_attachment(user_id))
        elif payload == "admin_broadcast":
            if not is_admin(user_id):
                return
            set_ui_state(user_id, {"wait": "admin_broadcast_segment"})
            await edit_or_send(
                event, target,
                "📢 **Умная рассылка**\nВыбери сегмент получателей:",
                build_broadcast_segment_attachment(),
            )
        elif payload == "admin_broadcast_all":
            if not is_admin(user_id):
                return
            set_ui_state(user_id, {"wait": "admin_broadcast_text", "segment": "all"})
            await edit_or_send(event, target, "📨 Введи текст рассылки (или пришли фото с подписью).", build_admin_panel_attachment(user_id))
        elif payload == "admin_broadcast_expired":
            if not is_admin(user_id):
                return
            set_ui_state(user_id, {"wait": "admin_broadcast_text", "segment": "expired"})
            await edit_or_send(event, target, "📨 Введи текст рассылки для тех, у кого закончился триал / нет подписки.", build_admin_panel_attachment(user_id))
        elif payload == "admin_proceed_broadcast":
            if not is_admin(user_id):
                return
            st = get_ui_state(user_id)
            message = st.get("message", "")
            segment = st.get("segment", "all")
            set_ui_state(user_id, None)
            sent, skipped, failed = await broadcast_segment_message(segment, message)
            record_event("broadcast", f"segment={segment} sent={sent} skipped={skipped} failed={failed}")
            await edit_or_send(
                event, target,
                f"📢 Рассылка завершена.\n• Отправлено: **{sent}**\n• Пропущено: **{skipped}**\n• Ошибки: **{failed}**",
                build_admin_panel_attachment(user_id),
            )
        elif payload == "admin_broadcast_cancel":
            if not is_admin(user_id):
                return
            set_ui_state(user_id, None)
            await edit_or_send(event, target, "📢 Рассылка отменена.", build_admin_panel_attachment(user_id))
        elif payload in ("refund:menu", "refund:start"):
            payment = get_last_successful_payment(user_id)
            if payload == "refund:start":
                if not payment:
                    set_ui_state(user_id, None)
                    await edit_or_send(
                        event, target, get_refund_menu_text(user), build_refund_menu_attachment(user, False)
                    )
                else:
                    # Защита от ложных возвратов: если услуга уже использовалась
                    # (генерация/озвучка/чат) или прошло >24ч — блокируем сразу.
                    allowed, block_msg = can_auto_refund(user)
                    if not allowed:
                        set_ui_state(user_id, None)
                        await edit_or_send(
                            event, target,
                            f"{block_msg}\n\nПравила возврата — на витрине ниже.",
                            build_refund_menu_attachment(user, bool(payment)),
                        )
                    else:
                        set_ui_state(user_id, {"wait": "refund_reason", "payment_id": payment["payment_id"]})
                        await edit_or_send(
                            event, target,
                            f"💳 Отлично! Напиши, пожалуйста, краткую причину возврата\n"
                            f"(например: «оплатил случайно», «подписка не активировалась», "
                            f"«двойное списание»).\n\n"
                            f"Платёж: **{payment['amount']} ₽** · `{payment['item_type']}`.",
                            build_refund_cancel_only_attachment(),
                        )
            else:
                set_ui_state(user_id, None)
                await edit_or_send(
                    event, target, get_refund_menu_text(user),
                    build_refund_menu_attachment(user, bool(payment)),
                )
        elif payload == "refund:cancel":
            set_ui_state(user_id, None)
            await edit_or_send(event, target, "🌿 Возврат отменён.", build_refund_menu_attachment(user, True))
        elif payload == "refund:confirm":
            try:
                state = get_ui_state(user_id)
                payment_id = state.get("payment_id")
                reason = state.get("reason", "")
                payment = None
                if payment_id:
                    with db() as conn:
                        row = conn.execute(
                            "SELECT * FROM payments WHERE payment_id = ? AND user_id = ?",
                            (payment_id, user_id),
                        ).fetchone()
                        payment = dict(row) if row else None
                if not payment:
                    set_ui_state(user_id, None)
                    await edit_or_send(
                        event, target, "Не нашёл подходящий платёж для возврата.",
                        build_main_menu_attachment(user_id),
                    )
                else:
                    # Вторая линия защиты: даже на confirm проверяем блокировку.
                    allowed, block_msg = can_auto_refund(user)
                    if not allowed:
                        set_ui_state(user_id, None)
                        await edit_or_send(
                            event, target,
                            f"{block_msg}\n\nОформить возврат заново можно на витрине ниже.",
                            build_main_menu_attachment(user_id),
                        )
                        return
                    set_ui_state(user_id, {"wait": "refund_processing", "payment_id": payment_id, "reason": reason})
                    result = await process_refund_for_user(user_id, payment, reason)
                    if result["kind"] == "done":
                        set_ui_state(user_id, None)
                        note = result["text"] or ""
                        await edit_or_send(
                            event, target,
                            f"✅ Возврат **{payment['amount']} ₽** оформлен. Деньги вернутся на счёт оплаты в течение 3–10 дней."
                            f"{note}\nАктивная подписка снята. Если что-то ещё — я здесь! 🌸",
                            build_main_menu_attachment(user_id),
                        )
                    elif result["kind"] == "manual":
                        set_ui_state(user_id, None)
                        # Заявка администратору.
                        msg = (
                            f"💳 **Заявка на возврат**\n"
                            f"• Пользователь: `{user_id}`\n"
                            f"• Платёж: `{payment['payment_id']}`\n"
                            f"• Сумма: **{payment['amount']} ₽**\n"
                            f"• Позиция: `{payment['item_type']}`\n"
                            f"• Причина: {reason or '—'}\n"
                            f"• Время: {datetime.now().strftime('%d.%m.%Y %H:%M')}"
                        )
                        with db() as conn:
                            r = conn.execute(
                                "SELECT id FROM refunds WHERE user_id = ? AND payment_id = ? "
                                "ORDER BY id DESC LIMIT 1", (user_id, payment["payment_id"]),
                            ).fetchone()
                        refund_id = int(r["id"]) if r else 0
                        if ADMIN_ID:
                            try:
                                await bot.send_message(
                                    user_id=ADMIN_ID,
                                    text=msg,
                                    attachments=[build_refund_admin_attachment(refund_id)],
                                )
                            except Exception as exc:  # noqa: BLE001
                                logger.error("Не удалось отправить заявку админу: %s", exc)
                        await edit_or_send(
                            event, target,
                            "📨 Заявка на возврат отправлена администратору. Он проверит её вручную "
                            "и пришлёт результат сюда. Обычно это занимает немного времени. 🌸",
                            build_main_menu_attachment(user_id),
                        )
                    else:
                        set_ui_state(user_id, None)
                        await edit_or_send(
                            event, target,
                            f"⚠️ Не удалось оформить автовозврат ({result['text']}).\n"
                            "Мы передали заявку администратору — он решит вопрос вручную.",
                            build_main_menu_attachment(user_id),
                        )
            except Exception as exc:  # noqa: BLE001
                logger.error("Ошибка возврата: %s", exc)
                set_ui_state(user_id, None)
                await edit_or_send(
                    event, target, "Что-то пошло не так при возврате. Попробуй позже.",
                    build_main_menu_attachment(user_id),
                )
        elif payload == "promo:enter":
            set_ui_state(user_id, {"wait": "promo_code"})
            await edit_or_send(
                event, target,
                "🎟 Введи промокод следующим сообщением (латиница/цифры).",
                build_main_menu_attachment(user_id),
            )
        elif payload == "open_profile":
            await edit_or_send(event, target, get_profile_text(user), build_profile_attachment())
        elif payload == "gender:choose":
            await edit_or_send(
                event, target,
                "🌗 Сменить пол? Я буду обращаться с учётом этого:\n"
                "👦 Я буду общаться с парнем на «ты» в мужском роде.\n"
                "👧 С девушкой — на «ты» в женском роде.",
                build_gender_attachment(),
            )
        elif payload == "set_gender_male":
            set_user_gender(user_id, "male")
            user = get_user_by_id(user_id) or user
            await edit_or_send(
                event, target,
                "✅ Отлично! Запомнил — буду общаться с тобой как с парнем. Не проблема, обращайся! 😊",
                build_main_menu_attachment(user_id),
            )
        elif payload == "set_gender_female":
            set_user_gender(user_id, "female")
            user = get_user_by_id(user_id) or user
            await edit_or_send(
                event, target,
                "✅ Отлично! Запомнил — буду общаться с тобой как с девушкой. Не проблема, обращайся! 😊",
                build_main_menu_attachment(user_id),
            )
        elif payload.startswith("admin_refund:"):
            if not is_admin(user_id):
                return
            parts = payload.split(":")
            if len(parts) == 3 and parts[2].isdigit():
                refund_id = int(parts[2])
                approve = parts[1] == "ok"
                note = await resolve_refund(refund_id, user_id, approve)
                await edit_or_send(
                    event, target, note, build_admin_panel_attachment(user_id),
                )
        elif payload == "feature:avatar":
            set_ui_state(user_id, {"wait": "avatar_style"})
            await edit_or_send(
                event, target,
                "🖼 **Генератор аватарок**\nВыбери стиль, а потом напиши описание персонажа — "
                "и я нарисую твою аватарку!",
                build_avatar_style_attachment(),
            )
        elif payload.startswith("avatar_style:"):
            style_key = payload.split(":", 1)[1]
            set_ui_state(user_id, {"wait": "avatar_desc", "style": style_key})
            await edit_or_send(
                event, target,
                f"🎨 Стиль **{AVATAR_STYLES.get(style_key, 'Аниме')}**! Теперь напиши, кого рисовать: "
                "например, «девочку-кошку в космосе» или «героя-самурая с мечом».",
                build_features_attachment(user_id),
            )
        elif payload == "feature:meme":
            set_ui_state(user_id, {"wait": "meme_desc"})
            await edit_or_send(
                event, target,
                "😂 **Генератор мемов**\nОпиши ситуацию (например: «готовлюсь к экзамену за ночь»), "
                "а я придумаю смешную подпись и нарисую картинку!",
                build_features_attachment(user_id),
            )
        elif payload == "feature:explain":
            set_ui_state(user_id, {"wait": "explain_topic"})
            await edit_or_send(
                event, target,
                "🧠 **Объясни на пальцах**\nНапиши тему, которую хочешь понять "
                "(например: «закон Ньютона», «квадратные уравнения», «фотосинтез»). "
                "Объясню за 30 секунд на примере Minecraft и Brawl Stars!",
                build_features_attachment(user_id),
            )
        elif payload == "feature:roast":
            set_ui_state(user_id, {"wait": "roast_name"})
            await edit_or_send(
                event, target,
                "🔥 **Дружеская прожарка**\nНапиши имя или ситуацию (например: «я проспал будильник», "
                "«мой характер»), и я сделаю тёплую, без обид прожарку!",
                build_features_attachment(user_id),
            )
        elif payload == "feature:compat":
            set_ui_state(user_id, {"wait": "compat_names"})
            await edit_or_send(
                event, target,
                "🧩 **Кто мы в игре**\nНапиши своё имя и имя друга через запятую или через «и» "
                "(например: «Лёша и Маша»), и я придумаю ваш дуэт, совместимость и нарисую "
                "совместную карточку!",
                build_features_attachment(user_id),
            )
        elif payload == "feature:quiz":
            if not feature_enabled("quiz"):
                await edit_or_send(event, target, "🔕 Эта фича временно отключена владельцем. Попробуй позже! 🌸", build_features_attachment(user_id))
                return
            set_ui_state(user_id, {"wait": "quiz_topic"})
            await edit_or_send(
                event, target,
                "📚 **Квиз по учёбе**\nНапиши тему (например: «математика 7 класс», «история "
                "России», «биология — клетка», «английские времена»), и я составлю тест "
                "из 3 вопросов с вариантами ответов. Отвечай буквой (A, B, C или D) — "
                "за правильные получишь ⚡ очки и поднимешься в рейтинг знатоков!",
                build_features_attachment(user_id),
            )
        elif payload == "feature:photocard":
            if not feature_enabled("photocard"):
                await edit_or_send(event, target, "🔕 Эта фича временно отключена владельцем. Попробуй позже! 🌸", build_features_attachment(user_id))
                return
            set_ui_state(user_id, {"wait": "photocard_photo"})
            await edit_or_send(
                event, target,
                "🖼 **Фото-открытка**\nПришли своё фото (или фото друга) следующим сообщением — "
                "и я вставлю его в красивую поздравлятельную открытку без водяных знаков!\n"
                "Можно добавить текст: «Напиши на открытке: С днём рождения, Женя!» — "
                "и укажи текст в кавычках.",
                build_features_attachment(user_id),
            )
        elif payload == "feature:videocard":
            if not feature_enabled("videocard"):
                await edit_or_send(event, target, "🔕 Эта фича временно отключена владельцем. Попробуй позже! 🌸", build_features_attachment(user_id))
                return
            set_ui_state(user_id, {"wait": "videocard_desc"})
            await edit_or_send(
                event, target,
                "🎞 **Видео-поздравление со звуком**\nНапиши текст, который надо озвучить "
                "и показать на красивом фоне (например: «Поздравляю с днём рождения! "
                "Счастья, здоровья, удачи!»). Выберу голос и соберу ролик.",
                build_features_attachment(user_id),
            )
        elif payload == "feature:fortune":
            if not feature_enabled("fortune"):
                await edit_or_send(event, target, "🔕 Эта фича временно отключена владельцем. Попробуй позже! 🌸", build_features_attachment(user_id))
                return
            track_usage(user_id, "fortune")
            await edit_or_send(event, target, build_fortune_text(user), build_features_attachment(user_id))
        elif payload == "quiz_leaders":
            await edit_or_send(event, target, get_quiz_leaderboard(), build_features_attachment(user_id))
        elif payload == "reminder:ask":
            if not feature_enabled("reminders"):
                await edit_or_send(event, target, "🔕 Напоминания временно отключены владельцем. Попробуй позже! 🌸", build_admin_panel_attachment(user_id))
                return
            set_ui_state(user_id, {"wait": "reminder_text"})
            await edit_or_send(
                event, target,
                "⏰ **Напоминания**\nНапиши, что напомнить и когда. Форматы:\n"
                "• «Через 10 минут позвонить маме»\n"
                "• «Напомни в 14:30 сделать зарядку»\n"
                "• «Через 2 часа выпить воды»",
                build_main_menu_attachment(user_id),
            )
        elif payload == "open_templates":
            track_usage(user_id, "templates")
            await edit_or_send(event, target, TEMPLATES_TEXT, build_templates_attachment(user_id))
        elif payload == "open_leaders":
            await edit_or_send(event, target, get_top_leaders(), build_profile_attachment())
        elif payload == "quick:speak":
            last = get_last_reply(user_id)
            if not last:
                await edit_or_send(
                    event, target,
                    "Пока нет последнего ответа, чтобы его озвучить. Напиши мне что-нибудь — "
                    "и я пришлю голосовое с ответом. 🌸",
                    build_main_menu_attachment(user_id),
                )
            else:
                await edit_or_send(
                    event, target, "🔊 Озвучиваю последний ответ… одну секунду.", None,
                )
                # Неблокирующая генерация: обработчик кнопки сразу завершается,
                # а синтез идёт в фоне (меню продолжает работать мгновенно).
                _run_in_background(send_voice_of_reply(target, last))
        elif payload in ("quick:shorter", "quick:simpler"):
            last = get_last_reply(user_id)
            if not last:
                await edit_or_send(
                    event, target,
                    "Пока нет последнего ответа для переработки. Напиши мне что-нибудь — и я "
                    "сразу смогу сделать короче или проще. 🌸",
                    build_main_menu_attachment(user_id),
                )
            else:
                clear_last_reply(user_id)
                label = "«Короче»" if payload == "quick:shorter" else "«Проще»"
                await edit_or_send(
                    event, target,
                    f"✂️ Делаю {label}… одну секунду.",
                    None,
                )
                new_text = (
                    await rewrite_shorter(user_id, last)
                    if payload == "quick:shorter"
                    else await rewrite_simpler(user_id, last)
                )
                await send_text(target, balance_markdown(new_text), [build_main_menu_attachment(user_id)])
        elif payload in ("tmpl:summary", "tmpl:polish", "tmpl:fix", "tmpl:dictate"):
            mapping = {
                "tmpl:summary": ("summary", "📄 Пришли текст — выделю главное."),
                "tmpl:polish": ("polish", "✨ Пришли черновик сообщения — перепишу красиво и вежливо."),
                "tmpl:fix": ("fix", "🔤 Пришли текст — проверю орфографию и пунктуацию."),
                "tmpl:dictate": ("dictate", "🗣 Запиши голосовое или пришли текст — оформлю как список задач / конспект."),
            }
            wait_key, hint = mapping[payload]
            set_ui_state(user_id, {"wait": f"tmpl_{wait_key}"})
            await edit_or_send(event, target, hint, build_templates_attachment(user_id))
        elif payload == "open_features":
            track_usage(user_id, "features")
            await edit_or_send(event, target, FEATURES_TEXT, build_features_attachment(user_id))
        elif payload == "open_more":
            await edit_or_send(
                event, target,
                "🧾 **Ещё возможности**\nБонус, отзывы, топ и другие функции:",
                build_more_submenu_attachment(),
            )
        elif payload == "admin_visits":
            if not is_admin(user_id):
                return
            report = await asyncio.to_thread(get_admin_visits_report)
            await edit_or_send(event, target, report, build_admin_panel_attachment(user_id))
        elif payload == "admin_sales":
            if not is_admin(user_id):
                return
            report = await asyncio.to_thread(get_admin_sales_report)
            await edit_or_send(event, target, report, build_admin_panel_attachment(user_id))
        elif payload == DESIGN_OPEN_PAYLOAD:
            if not feature_enabled("design"):
                await edit_or_send(event, target, "🔕 Дизайн-студия временно отключена владельцем. Попробуй позже! 🌸", build_main_menu_attachment(user_id))
                return
            set_ui_state(user_id, {"wait": "design_desc"})
            await edit_or_send(
                event, target,
                "🎨 **Дизайн-студия: открытки и баннеры**\n"
                "Я быстро создам стильную открытку, обложку для TikTok или рекламный баннер "
                "с приветствием/заголовком на русском языке.\n\n"
                "Напиши тему или повод (например: «с днём рождения», «скидка 20% на технику», "
                "«обложка для TikTok про путешествия»).\n"
                "Можно сразу указать формат:\n"
                "▫️ квадрат 1:1 — по умолчанию;\n"
                "▫️ «для тик тока / вертикаль» — 9:16;\n"
                "▫️ «баннер / обложка / ютуб» — широкий 16:9.\n\n"
                "Хочешь свой текст на макете — напиши его в кавычках «...». "
                "Передумал(а)? Нажми «🌸 Меню».",
                build_main_menu_attachment(user_id),
            )
        elif payload == DOC_OPEN_PAYLOAD:
            if not feature_enabled("doc"):
                await edit_or_send(event, target, "🔕 Генерация документов временно отключена владельцем. Попробуй позже!", build_main_menu_attachment(user_id))
                return
            set_ui_state(user_id, {"wait": DOC_WAIT_STATE})
            await edit_or_send(
                event, target,
                "📄 **Документ Word**\n"
                "Опиши, какой документ нужен: реферат, договор, заявление, резюме, план работы, "
                "доверенность или любой другой. Я сгенерирую готовый текст и соберу настоящий "
                "`.docx` файл, пришлю его вложением.",
                build_main_menu_attachment(user_id),
            )
        elif payload == TTS_OPEN_PAYLOAD:
            if not feature_enabled("tts"):
                await edit_or_send(event, target, "🔕 Озвучка временно отключена владельцем. Попробуй позже! 🌸", build_main_menu_attachment(user_id))
                return
            await edit_or_send(
                event, target,
                "🎙 **Озвучить текст**\n"
                "Я озвучу любой текст чистым естественным русским голосом: поздравление, "
                "текст для TikTok/Shorts, статью или сказку.\n\n"
                "Сначала выбери голос 👇",
                build_tts_attachment(),
            )
        elif payload == TTS_VOICE_FEMALE_BTN:
            set_ui_state(user_id, {"wait": TTS_WAIT_STATE, "tts_voice": TTS_VOICE_FEMALE})
            await edit_or_send(
                event, target,
                "👩 Выбран женский голос **Светлана**.\nТеперь напиши текст для озвучки "
                "(поздравление, описание, сказку...) — и я сразу пришлю готовое голосовое. 🌸",
                build_tts_attachment(),
            )
        elif payload == TTS_VOICE_MALE_BTN:
            set_ui_state(user_id, {"wait": TTS_WAIT_STATE, "tts_voice": TTS_VOICE_MALE})
            await edit_or_send(
                event, target,
                "👨 Выбран мужской голос **Дмитрий**.\nТеперь напиши текст для озвучки — "
                "и я сразу пришлю готовое голосовое. 🌸",
                build_tts_attachment(),
            )
        elif payload == "main_menu":
            await edit_or_send(
                event, target,
                f"🌸 Главное меню **{BOT_NAME}** (разработчик **{DEVELOPER_NAME}**). Чем могу помочь?",
                build_main_menu_attachment(user_id),
            )
        elif payload == "my_balance":
            await edit_or_send(event, target, get_balance_text(user_id), build_free_balance_attachment(user_id))
        elif payload in ("buy_pack_1", "buy_pack_2", "buy_pack_3"):
            if payload == "buy_pack_1":
                pack_price, pack_count = PACK_1_PRICE, PACK_1_COUNT
            elif payload == "buy_pack_2":
                pack_price, pack_count = PACK_2_PRICE, PACK_2_COUNT
            else:
                pack_price, pack_count = PACK_3_PRICE, PACK_3_COUNT
            pay_url = await create_yookassa_payment(
                user_id, f"pack:{pack_count}", pack_price,
                f"{BOT_NAME}: Пакет {pack_count} запросов",
            )
            if pay_url:
                attachment = ButtonsPayload(buttons=[
                    [LinkButton(text=f"💳 Оплатить {pack_price} ₽", url=pay_url)],
                    [CallbackButton(text="⬅️ Мой баланс", payload="my_balance")],
                ]).pack()
                text = (
                    f"🎟 Пакет **{pack_count} запросов** — {pack_price} ₽.\n\n"
                    "Запросы из пакета **не сгорают**: потратите, когда захотите, "
                    "в любой день. Нажмите кнопку, чтобы оплатить через ЮKassa. 💎"
                )
            else:
                attachment = build_free_balance_attachment(user_id)
                text = "⚠️ Онлайн-оплата временно не настроена (проверьте ключи ЮKassa в .env)."
            await edit_or_send(event, target, text, attachment)
        elif payload == "trial_status":
            await edit_or_send(event, target, get_trial_status(user_id), build_trial_attachment())
        elif payload == "open_tariffs":
            await edit_or_send(event, target, get_tariffs_showcase(user), build_tariffs_attachment(user_id))
        elif payload == "open_tariffs_shop":
            await edit_or_send(event, target, get_requests_shop_text(user), build_requests_shop_attachment())
        elif payload in ("buy_tariff_start", "buy_tariff_pro", "buy_tariff_unlim"):
            if payload == "buy_tariff_start":
                t_price, t_desc = TARIFF_START_PRICE, f"pack:{TARIFF_START_COUNT}"
                t_title = f"⚡ Старт — {TARIFF_START_COUNT} запросов"
            elif payload == "buy_tariff_pro":
                t_price, t_desc = TARIFF_PRO_PRICE, f"pack:{TARIFF_PRO_COUNT}"
                t_title = f"🚀 Профи — {TARIFF_PRO_COUNT} запросов"
            else:
                t_price, t_desc = TARIFF_UNLIM_PRICE, f"vip:{TARIFF_UNLIM_DAYS}"
                t_title = f"👑 Безлимит на {TARIFF_UNLIM_DAYS} дней"
            pay_url = await create_yookassa_payment(
                user_id, t_desc, t_price, f"{BOT_NAME}: {t_title}",
            )
            if pay_url:
                attachment = ButtonsPayload(buttons=[
                    [LinkButton(text=f"💳 Оплатить {t_price} ₽", url=pay_url)],
                    [CallbackButton(text="💎 Все тарифы", payload="open_tariffs_shop")],
                    [CallbackButton(text="⬅️ Мой баланс", payload="my_balance")],
                ]).pack()
                text = (
                    f"{t_title} — **{t_price} ₽**.\n\n"
                    "Нажмите кнопку ниже, чтобы перейти к оплате через ЮKassa. "
                    "После успешной оплаты запросы / безлимит зачислятся автоматически. 🌸"
                )
            else:
                attachment = build_requests_shop_attachment()
                text = "⚠️ Онлайн-оплата временно не настроена (проверьте ключи ЮKassa в .env)."
            await edit_or_send(event, target, text, attachment)
        elif payload == "open_reviews":
            await edit_or_send(event, target, get_reviews_text(user), build_reviews_attachment(user_id))
        elif payload == "daily_bonus":
            result = claim_daily_bonus(user_id)
            if result is None:
                fresh = get_or_create_user(user_id, chat_id or 0)
                await edit_or_send(
                    event, target,
                    f"🎁 Бонус на сегодня уже забран!\nВ запасе **{extra_quota(fresh)}** сообщ.\n"
                    "Новый бонус появится завтра — серия не должна прерываться. 🌸",
                    build_bonus_attachment(fresh),
                )
            else:
                streak, amount = result
                rewards = claim_streak_rewards(user_id, streak)
                fresh = get_or_create_user(user_id, chat_id or 0)
                reward_suffix = "\n" + "\n".join(rewards) if rewards else ""
                await edit_or_send(
                    event, target,
                    f"🎉 Бонус забран: **+{amount} сообщений** сверх лимита!\n"
                    f"Серия подряд: **{streak}** дн. Теперь в запасе **{extra_quota(fresh)}** сообщ. "
                    "Заходи завтра — станет ещё больше. 🌸" + reward_suffix,
                    build_bonus_attachment(fresh),
                )
        elif payload == "open_refer":
            await edit_or_send(event, target, get_refer_text(user), build_refer_attachment(user))
        elif payload in ("fb:good", "fb:bad"):
            save_feedback(user_id, 1 if payload == "fb:good" else -1, source="rating")
            await edit_or_send(
                event, target,
                "🌸 Спасибо, что оценил(а)! Если хочешь, расскажи пару словами, что понравилось "
                "или что стоит исправить — я передам это создателю.",
                build_feedback_attachment(),
            )
        elif payload == "review:ask":
            set_awaiting_review(user_id, True)
            await edit_or_send(
                event, target,
                "🌟 Расскажи, пожалуйста, пара словами, что тебе понравилось в боте "
                "или что стоит исправить.\n\nПросто напиши текст следующим сообщением — "
                "он попадёт в раздел «Отзывы». Если передумал(а), нажми «Отмена».",
                build_review_ask_attachment(),
            )
        elif payload == "review:skip":
            set_awaiting_review(user_id, False)
            await edit_or_send(
                event, target,
                "🌿 Хорошо, не будем. Возвращайся, когда захочешь поделиться мнением!",
                build_main_menu_attachment(user_id),
            )
        elif payload == "admin_feedback":
            if not is_admin(user_id):
                return
            await edit_or_send(event, target, feedback_stats(), build_reviews_attachment(user_id))
        elif payload == "admin_reviews:list" or payload.startswith("admin_reviews:"):
            # Жёсткая защита: управление отзывами доступно только владельцу.
            if not is_admin(user_id):
                return
            page = 1
            col = payload.split(":", 1)
            if len(col) == 2 and col[1].lstrip("-").isdigit():
                page = int(col[1]) or 1
            items, total = get_reviews_page(page)
            await edit_or_send(
                event, target,
                get_reviews_page_text(items, page, total),
                build_reviews_admin_attachment(user_id, page, total),
            )
        elif payload.startswith("admin_review_del:"):
            # Жёсткая защита: удаление отзыва — ТОЛЬКО владелец.
            if not is_admin(user_id):
                return
            rid_str = payload.split(":", 1)[1] if ":" in payload else ""
            if not rid_str.isdigit():
                return
            rid = int(rid_str)
            deleted = delete_review(rid, user_id)
            if deleted:
                text = f"✅ Отзыв #{rid} удалён."
            else:
                text = f"❌ Отзыв #{rid} не найден или уже удалён."
            items, total = get_reviews_page(1)
            await edit_or_send(
                event, target, text,
                build_reviews_admin_attachment(user_id, 1, total),
            )
        elif payload == "admin_ask_reviews":
            if not is_admin(user_id):
                return
            sent_count, skipped = await broadcast_review_request()
            await edit_or_send(
                event, target,
                f"📣 Готово: просьбу об отзыве получили **{sent_count}** пользователей.\n"
                f"Пропущено (недавно просили или отказались): **{skipped}**.\n"
                "Ответы приходят в раздел «Отзывы» и, если настроено, в Google Таблицы. 🌸",
                build_reviews_attachment(user_id),
            )
        elif payload == "open_modes":
            await edit_or_send(event, target, get_modes_text(user), build_modes_attachment(user))
        elif payload == "clear_history":
            with db() as conn:
                conn.execute("DELETE FROM history WHERE user_id = ?", (user_id,))
            await edit_or_send(
                event, target,
                "🧹 Начинаем новый диалог! Память очищена — можем поговорить с чистого листа.",
                build_main_menu_attachment(user_id),
            )
        elif payload in ("buy_basic", "buy_premium", "buy_express"):
            if payload == "buy_express":
                item_type = "express"
                amount = get_price_express()
                title = "🔥 Экспресс"
                days_label = f"{TARIFF_UNLIM_DAYS} дней"
            else:
                is_basic = payload == "buy_basic"
                item_type = "basic" if is_basic else "premium"
                amount = get_price_basic() if is_basic else get_price_premium()
                title = "⚡ Базовый" if is_basic else "👑 Максимум"
                days_label = f"{_plan_days()} дней"
            pay_url = await create_yookassa_payment(
                user_id, item_type, amount,
                f"{BOT_NAME}: Тариф {title} ({days_label})",
            )
            if pay_url:
                attachment = ButtonsPayload(buttons=[
                    [LinkButton(text=f"💳 Оплатить {amount} ₽", url=pay_url)],
                    [CallbackButton(text="⬅️ К тарифам", payload="open_tariffs")],
                ]).pack()
                text = (
                    f"💎 Тариф **{title}** — {amount} ₽ за {days_label}.\n\n"
                    "Нажмите кнопку ниже, чтобы перейти к оплате. После успешной оплаты подписка активируется автоматически. 🌸"
                )
            else:
                attachment = build_tariffs_attachment(user_id)
                text = "⚠️ Онлайн-оплата временно не настроена (проверьте ключи ЮKassa в .env)."
            await edit_or_send(event, target, text, attachment)
        elif payload.startswith("select_mode:"):
            mode_key = payload.split(":", 1)[1]
            if mode_key not in CHARACTERS:
                return
            char_info = CHARACTERS[mode_key]
            unlocked = json.loads(user.get("unlocked_modes") or "[]")
            has_pro_access = is_admin(user_id) or user["plan"] in ("trial", "premium", "express") or (mode_key in unlocked)

            if char_info["is_pro"] and not has_pro_access:
                pay_url = await create_yookassa_payment(
                    user_id, f"mode:{mode_key}", get_price_mode(), f"{BOT_NAME}: доступ к роли {char_info['name']}"
                )
                if pay_url:
                    attachment = ButtonsPayload(buttons=[
                        [LinkButton(text=f"💳 Открыть навсегда — {MODE_PRICE} ₽", url=pay_url)],
                        [CallbackButton(text="💎 Все тарифы", payload="open_tariffs")],
                    ]).pack()
                    text = (
                        f"🔒 Роль **{char_info['name']}** — платная PRO-функция.\n"
                        f"Откройте её навсегда за {MODE_PRICE} ₽ или оформите **Premium**, где открыты сразу все роли!"
                    )
                else:
                    attachment = build_tariffs_attachment(user_id)
                    text = "🔒 Это PRO-роль. Ключи ЮKassa не настроены — оплата временно недоступна."
                await edit_or_send(event, target, text, attachment)
                return

            with db() as conn:
                conn.execute("UPDATE users SET active_mode = ? WHERE user_id = ?", (mode_key, user_id))
            trial_badge = (
                f" *(пробный период до {format_dt_ru(user.get('trial_until'))})*"
                if (char_info["is_pro"] and user["plan"] == "trial" and not is_admin(user_id)) else ""
            )
            await edit_or_send(
                event, target,
                f"✨ Режим включён: **{char_info['name']}**{trial_badge}\n_{char_info['desc']}_\n\nНапишите, с чего начнём! 🌸",
                build_main_menu_attachment(user_id),
            )
        else:
            # Неизвестный payload: не «мёртвая» кнопка — вежливо возвращаем в меню.
            # Так любое нажатие кнопки всегда срабатывает, без зацикливания.
            await edit_or_send(
                event, target,
                f"🌸 Меню {BOT_NAME} обновлено. Чем помочь?",
                build_main_menu_attachment(user_id),
            )


    # Триггеры-фразы. Однословные сравниваются только целиком, многословные ищутся
    # по вхождению, но лишь в коротком сообщении — так «тарифы на электричество
    # поднимут в 2027 году» не откроет витрину, а «давай поиграем» откроет игры.
TRIAL_ASK_TRIGGERS = (
    "когда заканчивается пробный", "когда закончится пробный", "сколько осталось пробного",
    "сколько дней пробного", "до какого пробный", "конец пробного", "остаток пробного",
    "остаток триала", "осталось триала", "сколько осталось триала", "пробный тариф",
    "мой триал", "статус триала", "счётчик триала", "таймер пробного",
    "когда заканчивается пробный период", "сколько осталось пробного периода",
    "кончился пробный период",
)
TARIFF_TRIGGERS = (
    "тариф", "тарифы", "купить тариф", "витрина", "подписка", "цены", "стоимость",
    "оплатить", "премиум", "базовый", "сколько стоит", "прайс", "пробный период",
    "тарифы и цены", "оформить подписку", "купить премиум", "купить базовый",
    "сколько стоит бот", "тарифы бота",
)
TARIFFS_SHOP_TRIGGERS = (
    "тарифы", "купить", "купить тариф", "купить запрос", "купить запросы",
    "тарифы и цены", "цены запросов", "сколько стоят запросы",
)
MODES_TRIGGERS = (
    "выбрать роль", "сменить роль", "роли", "персонажи", "режимы", "собеседник",
    "какие есть роли", "сменить собеседника", "выбрать персонажа",
)
GAME_TRIGGERS = (
    "для игр", "игры", "поиграем", "сыграем", "квест", "викторина",
    "давай поиграем", "давай сыграем", "хочу поиграть", "во что поиграть",
    "загадка", "загадку", "данетка", "данетки",
)
BUSINESS_TRIGGERS = (
    "для работы", "для бизнеса", "бизнес-помощник", "деловое письмо",
    "составить договор", "коммерческое предложение", "бизнес помощник",
)
SMM_TRIGGERS = (
    "для соцсетей", "соцсети", "контент-план", "написать пост",
    "контент план", "пост для телеграм", "пост для вк",
)
MENU_TRIGGERS = ("меню", "главное меню", "помощь", "старт", "/start", "/help")
PROFILE_TRIGGERS = ("профиль", "мой профиль", "лимиты", "остаток", "/profile")
FEATURES_TRIGGERS = ("фишки", "фишка", "фишки и роли", "роли для подростков", "развлечения", "аватарка", "аватар", "мем", "мемы", "объясни на пальцах", "прожарка", "развлечения", "кто мы в игре", "совместимость", "наш дуэт")
TEMPLATES_TRIGGERS = ("шаблоны", "быстрые шаблоны", "выжимка", "переписать красиво", "переписать вежливо", "исправить ошибки", "проверь ошибки", "наговори на бегу", "красиво сообщение", "сократи текст")
LEADERS_TRIGGERS = ("топ", "топ-10", "топ 10", "лидеры", "рейтинг", "лидерборд", "кто лучший")
REFUND_TRIGGERS = ("возврат", "возврат средств", "вернуть деньги", "возврат денег", "вернуть средства", "refund")
CLEAR_TRIGGERS = ("очистить диалог", "очистить память", "забудь", "новый диалог", "/clear")
ADMIN_STATS_TRIGGERS = (
    "статистика", "стата", "админка", "админ панель", "админ-панель", "панель",
    "сколько людей", "сколько пользователей", "пробный период статистика",
    "/admin",
)
# Отдельные отчёты админ-панели: посетители и продажи.
ADMIN_VISITS_TRIGGERS = (
    "кто заходил", "кто зашёл", "кто приходил", "кто пришёл", "посетители",
    "новые пользователи", "новички", "/visits",
)
ADMIN_SALES_TRIGGERS = (
    "продажи", "продаж", "выручка", "покупки", "кто купил", "сколько купили",
    "платежи", "/sales",
)

# Просьбу нарисовать определяем по тексту сами. Раньше картинка зависела только
# от метки "DRAW:", которую модель возвращает далеко не всегда, и пользователь
# оставался без картинки. Regex покрывает широкий набор естественных формулировок:
# «нарисуй…», «сделай картинку/обои/фото/арт…», «покажи как выглядит…»,
# «визуализируй…», «изобрази…», «портрет…», «сгенерируй…» и т.п.
DRAW_REQUEST_RE = re.compile(
    r"(?:нарис\w*|изобраз\w*|сгенерир\w*|отрис\w*|визуализ\w*|портрет\w*|нарисуйка\w*)"
    r"|(?:сделай|создай|пришли|покажи|хочу|дай|сгенерируй|нарисуй)\s+(?:мне\s+|нам\s+)?"
    r"(?:пожалуйста\s*,?\s*)?(?:красив\w*\s+|классн\w*\s+|новую\s+|реалистичн\w*\s+)*"
    r"(?:картинк\w*|изображени\w*|иллюстрац\w*|постер|обои|логотип|плакат|аватар\w*|обложк\w*|фото|арт|скетч|рисун\w*|фон)"
    r"|покажи\s+как\s+выгляд\w*|как\s+выглядит\s+\w+"
    r"|изобрази\s+|отрисуй\s*",
    re.IGNORECASE,
)

# Короткое сообщение, состоящее по сути из просьбы «картинка»/«фото»/«арт» — тоже
# считаем просьбой нарисовать (иначе пользователь не получит картинку).
DRAW_SHORT_RE = re.compile(
    r"^(?:нарисуй\s*|сгенерируй\s*|создай\s*|сделай\s*)?(?:мне\s*)?"
    r"(?:картинк\w+|фото|рисун\w+|арт|обои|портрет|аватар\w+|логотип|обложк\w+|постер|фон)\s*[.!]?$",
    re.IGNORECASE,
)


def detect_draw_request(text: str) -> str:
    """Возвращает запрос для генератора, если пользователь просит картинку."""
    clean = (text or "").strip()
    if not clean or len(clean) > 400:
        return ""
    if DRAW_REQUEST_RE.search(clean):
        return clean
    # Короткое «картинка» / «фото» / «нарисуй мне» — почти всегда просьба рисовать.
    if DRAW_SHORT_RE.match(clean):
        return clean
    return ""


def _match(lower_text: str, phrases: tuple[str, ...], *, max_len: int = 40) -> bool:
    """Короткие фразы — только целиком; длинные — по вхождению, но лишь в коротком сообщении."""
    if lower_text in phrases:
        return True
    if len(lower_text) <= max_len:
        return any(p in lower_text for p in phrases if " " in p)
    return False


async def analyze_image_by_url(url: str, user_text: str = "") -> str:
    """«Решение и разбор по фото» через GigaChat Vision.

    Скачивает изображение (лимит 10 МБ), загружает в GigaChat Files и
    отправляет в chat/completions с attachments=[file_id], моделью GigaChat-Pro
    с fallback на GigaChat-Max. Возвращает ответ модели или строку-ошибку.
    """
    GIGA_DOWNLOAD_IMAGE_LIMIT = 10 * 1024 * 1024
    try:
        data = await bot.download_bytes(url)
        if not data:
            return "⚠️ Не удалось скачать изображение."
        if len(data) > GIGA_DOWNLOAD_IMAGE_LIMIT:
            return "⚠️ Изображение слишком большое (более 10 МБ)."
        file_id = await gigachat_upload_file(data, "photo.jpg", "image/jpeg")
        if not file_id:
            return "⚠️ Не удалось загрузить изображение в обработчик."
        user_prompt = (
            user_text.strip()
            or "Внимательно изучи изображение. Если это учебная задача или упражнение — "
            "реши её по шагам и объясни простыми словами. Если это документ, квитанция, "
            "текст или скриншот — разбери суть, переведи или объясни простым языком."
        )
        msg_user = {"role": "user", "content": user_prompt, "attachments": [file_id]}
        try:
            reply = await gigachat_chat(
                [{"role": "system", "content": "Ты — внимательный ИИ-помощник, который анализирует изображения."},
                 msg_user],
                timeout=60.0, model="GigaChat-Pro",
            )
        except Exception:  # noqa: BLE001
            reply = await gigachat_chat(
                [{"role": "system", "content": "Ты — внимательный ИИ-помощник, который анализирует изображения."},
                 msg_user],
                timeout=60.0, model="GigaChat-Max",
            )
        _spawn(gigachat_delete_file(file_id))
        return reply or "⚠️ Не удалось разобрать изображение."
    except Exception as exc:  # noqa: BLE001
        logger.error("Разбор фото не удался: %s", exc)
        return "⚠️ Не удалось разобрать изображение. Попробуй ещё раз."


def _extract_docx_text(data: bytes) -> str:
    """Извлекает текст из .docx (python-docx) или возвращает ''."""
    if not _DOCX_AVAILABLE:
        return ""
    try:
        from docx import Document
        import io as _io
        doc = Document(_io.BytesIO(data))
        return "\n".join(p.text for p in doc.paragraphs)
    except Exception as exc:  # noqa: BLE001
        logger.warning("docx извлечение не удалось: %s", exc)
        return ""


def _extract_txt_text(data: bytes) -> str:
    try:
        return data.decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return ""


async def analyze_document_by_data(data: bytes, filename: str, user_text: str = "") -> str:
    """Краткая выжимка из .docx/.txt файла через GigaChat (до 12 000 символов)."""
    name = (filename or "").lower()
    if name.endswith(".docx"):
        raw = _extract_docx_text(data)
    elif name.endswith(".txt"):
        raw = _extract_txt_text(data)
    else:
        return "⚠️ Неподдерживаемый формат файла (нужен .docx или .txt)."
    raw = (raw or "").strip()[:12000]
    if not raw:
        return "⚠️ Не удалось извлечь текст из файла (возможно, это не .docx/.txt)."
    prompt = (
        "Сделай краткую выжимку из документа. Выдели главные мысли и важные условия, "
        "числа и сроки. Структурируй тезисами, по-русски, без воды.\n\n"
        f"Содержимое документа:\n{raw}"
    )
    try:
        reply = await gigachat_chat(
            [{"role": "system", "content": "Ты — аналитик, делающий чёткие краткие выжимки документов."},
             {"role": "user", "content": prompt}],
            timeout=45.0,
        )
        return reply or "⚠️ Не удалось сделать выжимку."
    except Exception as exc:  # noqa: BLE001
        logger.error("Анализ документа не удался: %s", exc)
        return "⚠️ Не удалось сделать выжимку. Попробуй ещё раз."


async def summarize_url(url: str) -> str:
    """Скачивает HTML страницы (8 сек) и выдаёт 5 главных тезисов."""
    try:
        async with httpx.AsyncClient(timeout=8.0, verify=SSL_CONTEXT, follow_redirects=True) as client:
            resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
        html = resp.text[:20000] if resp.status_code == 200 else ""
        if not html:
            return "⚠️ Не удалось открыть страницу по ссылке."
        text_clean = re.sub(r"<[^>]+>", " ", html)
        text_clean = re.sub(r"\s+", " ", text_clean).strip()[:8000]
        if not text_clean:
            return "⚠️ На странице нет текста."
        prompt = (
            "Выдели 5 главных тезисов по ссылке/статье. Коротко, по делу, по-русски.\n\n"
            f"Содержимое страницы:\n{text_clean}"
        )
        reply = await gigachat_chat(
            [{"role": "system", "content": "Ты — помощник, выделяющий 5 ключевых тезисов из текста."},
             {"role": "user", "content": prompt}],
            timeout=30.0,
        )
        return reply or "⚠️ Не удалось сделать выжимку."
    except Exception as exc:  # noqa: BLE001
        logger.error("Выжимка по ссылке не удалась: %s", exc)
        return "⚠️ Не удалось открыть страницу по ссылке (возможно, недоступна или слишком большая)."


def _looks_like_url(text: str) -> str:
    """Возвращает первый URL http(s):// из текста или ''."""
    m = re.search(r"https?://[^\s]+", text or "")
    return m.group(0) if m else ""


VOICE_TO_WORD_TRIGGERS = ("сделай документ", "в ворде", "файл word", "формат word",
                          "реферат", "договор", "заявление", "резюме", "доверенность",
                          "план работы", "word", "docx")


def voice_needs_document(text: str) -> bool:
    """True, если распознанный голос содержит просьбу собрать Word-документ."""
    low = (text or "").lower()
    return any(t in low for t in VOICE_TO_WORD_TRIGGERS)


async def recognize_voice(msg) -> tuple[str, str]:
    """Достаёт текст из голосовых вложений сообщения.

    Возвращает (распознанный текст, сообщение об отказе). Сначала пробуем
    транскрипцию от самого MAX — она приходит в обновлении и не тратит токены;
    если её нет, качаем аудио и отправляем в GigaChat.
    """
    audios = [a for a in (getattr(msg, "attachments", None) or [])
              if str(getattr(a, "type", "")).lower() in ("audio", "voice")]
    if not audios:
        return "", ""

    note = ""
    for att in audios:
        ready = (getattr(att, "transcription", None) or "").strip()
        if ready and VOICE_USE_MAX_TRANSCRIPTION:
            logger.info("Голосовое распознано средствами MAX")
            return ready[:3000], ""

        payload = getattr(att, "payload", None)
        url = (getattr(payload, "url", "") or "") if payload is not None else ""
        if not url:
            note = ("🎤 Голосовое дошло, но доступ к файлу не пришёл — не смог его распознать. "
                    "Продублируй, пожалуйста, мысль текстом. 🌸")
            continue

        try:
            data = await bot.download_bytes(url)
        except Exception as exc:  # noqa: BLE001
            logger.error("Не удалось скачать голосовое: %s", exc)
            note = ("🎤 Не удалось скачать голосовое сообщение. Попробуй ещё раз или напиши текстом. 🌸")
            continue
        if not data:
            note = "🎤 Голосовое пришло пустым — я не услышал звук. 🌸"
            continue
        if len(data) > VOICE_MAX_BYTES:
            note = ("🎤 Голосовое получилось слишком длинным для распознавания. "
                    "Разбей, пожалуйста, на пару сообщений. 🌸")
            continue

        text, reason = await transcribe_gigachat(data)
        if text:
            logger.info("Голосовое распознано через GigaChat: %d знаков", len(text))
            return text, ""
        logger.warning("GigaChat Audio не распознал голосовое: %s", reason or "unknown")
        note = ("🎤 Не смог разобрать голосовое — слишком тихо, шумно или длинно. "
                "Напиши, пожалуйста, текстом, и я сразу отвечу. 🌸")

    return "", note or "🎤 Не удалось распознать голосовое сообщение. Напиши, пожалуйста, текстом. 🌸"


# Надёжная защита от дубликатов: храним до последних ~1000 обработанных mid
# сообщений в deque (для порядка/вытеснения) и в set (для быстрого поиска).
# Это исключает двойной ответ, когда одно и то же сообщение (mid) приходит
# повторно (webhook+longpoll, повторная доставка, второй процесс).
_processed_mids_deque: deque = deque(maxlen=1000)
_processed_mids_set: set = set()


# === ЖЕЛЕЗОБЕТОННАЯ ДЕДУПЛИКАЦИЯ mid ЧЕРЕЗ SQLite ===
# Таблица processed_mids создаётся в init_db(). Дедуп по БД работает даже при
# нескольких процессах/вебхуках, т.к. INSERT OR IGNORE атомарен в SQLite.
def _cleanup_old_mids(now: int | None = None) -> None:
    """Удаляет записи processed_mids старше 1 часа."""
    if now is None:
        now = int(time.time())
    cutoff = now - 3600
    try:
        with db() as conn:
            conn.execute("DELETE FROM processed_mids WHERE created_at < ?", (cutoff,))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Очистка processed_mids не удалась: %s", exc)


def _claim_mid(mid: str, now: int | None = None) -> bool:
    """Атомарно забирает mid в работу. True — первый раз (можно обрабатывать),
    False — этот mid уже обрабатывался (пропускаем)."""
    if not mid:
        return True
    if now is None:
        now = int(time.time())
    try:
        with db() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO processed_mids (mid, created_at) VALUES (?, ?)",
                (mid, now),
            )
            return cur.rowcount == 1
    except Exception as exc:  # noqa: BLE001
        logger.warning("_claim_mid не сработал (%s): %s", mid[:24], exc)
        # Если БД недоступна — используем in-memory fallback.
        global _processed_mids_set, _processed_mids_deque
        if mid in _processed_mids_set:
            return False
        _processed_mids_set.add(mid)
        _processed_mids_deque.append(mid)
        if len(_processed_mids_set) > 1000:
            while len(_processed_mids_deque) > 1000:
                _processed_mids_set.discard(_processed_mids_deque.popleft())
        return True


# Блокировка «флуда/дублей»: последний (user_id, text) с временной меткой.
_flood_state: dict = {}


def _flood_blocked(user_id: int, text: str, now: float | None = None) -> bool:
    """True, если этот user_id+text получал ответ за последние 4 секунды."""
    if not text:
        return False
    if now is None:
        now = time.time()
    key = (user_id, text)
    prev = _flood_state.get(key)
    if prev is not None and (now - prev) < 4:
        logger.info("Флуд-блок: %s повтор «%s» (%.1fс)", user_id, text[:40], now - prev)
        return True
    _flood_state[key] = now
    # Ограничиваем рост словаря.
    if len(_flood_state) > 2000:
        cutoff_keys = [k for k, v in _flood_state.items() if (now - v) >= 4]
        for k in cutoff_keys:
            _flood_state.pop(k, None)
    return False


def get_user_gender(user_id: int) -> str:
    """Возвращает пол пользователя: 'male', 'female' или '' (не выбран)."""
    try:
        with db() as conn:
            row = conn.execute(
                "SELECT gender FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
        gender = (row["gender"] if row else "") or ""
        return gender if gender in ("male", "female") else ""
    except Exception as exc:  # noqa: BLE001
        logger.warning("get_user_gender не сработал (%s): %s", user_id, exc)
        return ""


def set_user_gender(user_id: int, gender: str) -> None:
    """Сохраняет пол пользователя ('male' / 'female')."""
    gender = "male" if gender == "male" else "female" if gender == "female" else ""
    try:
        with db() as conn:
            conn.execute(
                "UPDATE users SET gender = ? WHERE user_id = ?", (gender, user_id)
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("set_user_gender не сработал (%s): %s", user_id, exc)


@dp.message_created()
async def on_message(event: MessageCreated):
    msg = event.message
    if not msg or not msg.body:
        return

    sender = msg.sender
    if not sender:
        return
    user_id = sender.user_id
    chat_id = msg.recipient.chat_id
    target = {"chat_id": chat_id} if chat_id else {"user_id": user_id}

    text = (msg.body.text or "").strip()
    lower_text = text.lower()

    # ЖЕЛЕЗОБЕТОННАЯ дедупликация через SQLite: атомарный INSERT OR IGNORE.
    # Если mid не пришёл от API — формируем синтетический ключ, чтобы и такие
    # сообщения никогда не обрабатывались дважды/трижды (например, при повторах
    # от сервера MAX без mid). Периодически чистим записи старше 1 часа (~раз в 60 с).
    mid = getattr(msg.body, "mid", None)
    _now_i = int(time.time())
    if _now_i % 60 == 0:
        _cleanup_old_mids(_now_i)
    # Синтетический ключ для сообщений без mid: user + время начала обработки
    # + первые 50 символов текста (одинаковые повторы подряд за 1 сек не пройдут).
    dedup_key = mid or f"{user_id}:{_now_i}:{text[:50]}"
    if not _claim_mid(dedup_key, _now_i):
        logger.info("сообщение уже обработано (SQLite, ключ=%s), пропускаю (user=%s)",
                    str(dedup_key)[:40], user_id)
        return

    # Блокировка флуда/дублей: если тот же user_id+текст уже обработан за 4 сек — пропускаем.
    if _flood_blocked(user_id, text):
        return

    user = get_or_create_user(
        user_id,
        chat_id or 0,
        getattr(sender, "username", "") or "",
        getattr(sender, "first_name", "") or "",
    )
    await notify_admin_new_user(user)
    await notify_trial_milestones(target, user)

    # Бан: заблокированных полностью игнорируем.
    if is_banned_user(user) and not is_admin(user_id):
        return

    # Режим техработ: обычным пользователям — заглушка, администратор работает штатно.
    if maintenance_mode() and not is_admin(user_id):
        if text and int(user.get("awaiting_review") or 0) != 1:
            await send_text(target, "🛠 Идёт плановое обновление бота, скоро вернёмся!")
        return

    # Анти-спам защита: проверяем частоту запросов (кроме админа).
    allowed_antispam, just_triggered = antispam_gate(user_id, user)
    if just_triggered:
        await send_text(
            target,
            "⏳ Слишком много запросов подряд! Сработала защита от спама, подождите 5 минут",
            notify=False,
        )
        return
    if not allowed_antispam:
        # Кулдаун активен — игнорируем, не тратя токены и не спамя ответами.
        return

    # Безопасный режим: текстовый запрос 18+ / откровенный / насильственный
    # мгновенно блокируется, не доходя до GigaChat и генераторов (если фильтр вкл).
    if text and is_nsfw_filter_enabled() and is_nsfw_or_prohibited(text):
        await send_text(target, NSFW_REFUSE_TEXT, None, notify=False)
        return

    # Пользователь согласился написать отзыв: следующее сообщение — он и есть.
    if text and int(user.get("awaiting_review") or 0) == 1:
        set_awaiting_review(user_id, False)
        save_feedback(user_id, text=text, source="request")
        # Уведомление владельцу о новом отзыве (имя + @ник).
        if len(text) >= FEEDBACK_MIN_LENGTH:
            try:
                _spawn(notify_admin_review(user, text))
            except Exception:  # noqa: BLE001
                pass
        if len(text) >= FEEDBACK_MIN_LENGTH:
            reply_text = (
                "🌟 Спасибо большое за отзыв! Он уже в разделе «Отзывы» — "
                "создатель бота обязательно его прочитает. Пусть твои слова помогут "
                "кому-то решиться заглянуть сюда. 💛"
            )
        else:
            reply_text = (
                f"🌸 Спасибо! Чтобы отзыв появился в публичном разделе, нужно хотя бы "
                f"{FEEDBACK_MIN_LENGTH} знаков — напиши чуть подробнее, если захочешь."
            )
        await send_text(target, reply_text, [build_main_menu_attachment(user_id)])
        return

    # Многошаговые режимы (Фишки и роли + вопрос причины возврата). Состояние
    # хранится в ui_state и снимается после каждого шага.
    ui_state = get_ui_state(user_id)
    wait_state = ui_state.get("wait")

    # Приём фото для открытки: если ждём фото (photocard_photo) и в сообщении есть
    # вложение-картинка — скачиваем её и строим открытку (без водяных знаков).
    if wait_state == "photocard_photo":
        img_att = None
        for a in (getattr(msg, "attachments", None) or []):
            if str(getattr(a, "type", "")).lower() == "image":
                img_att = a
                break
        if img_att is not None:
            set_ui_state(user_id, None)
            g_ok, g_reason = check_user_access(user)
            if not g_ok:
                await send_text(target, g_reason, [build_tariffs_attachment(user_id)])
                return
            payload = getattr(img_att, "payload", None)
            url = (getattr(payload, "url", "") or "") if payload is not None else ""
            if not url:
                await send_text(target, "🖼 Не удалось получить фото. Пришли картинку ещё раз или напиши «меню». 🌸", [build_features_attachment(user_id)])
                return
            track_usage(user_id, "photocard")
            try:
                photo_data = await bot.download_bytes(url)
            except Exception as exc:  # noqa: BLE001
                logger.error("Не скачалось фото: %s", exc)
                await send_text(target, "🖼 Не удалось загрузить фото — попробуй ещё раз. 🌸", [build_features_attachment(user_id)])
                return
            header, sub = "С днём рождения!", "Пусть сбудется всё задуманное"
            if text:
                hm = re.search(r"«([^»]+)»", text)
                if hm:
                    header = hm.group(1)[:40]
            await send_typing_action(chat_id)
            # Текст заголовка придумываем красиво
            try:
                cd_h, cd_s = await _design_copy_with_lite(text or "поздравление")
                header, sub = header, cd_h if len(cd_h) <= 20 else header
            except Exception:  # noqa: BLE001
                pass
            data = await asyncio.to_thread(_render_photocard, photo_data, header, sub)
            try:
                await bot.send_message(
                    text="🖼 Вот твоя фото-открытка:",
                    attachments=[InputMediaBuffer(data, filename="photocard.png", type="image")],
                    **target,
                )
                await send_text(target, "🖼 Сделать ещё или что-то поправить?", [build_features_attachment(user_id)])
            except Exception as exc:  # noqa: BLE001
                logger.error("Открытка не отправилась: %s", exc)
                await send_text(target, "🖼 Фото-открытка готова, но отправить не вышло — попробуй ещё раз. 🌸", [build_features_attachment(user_id)])
            return

    # Если пользователь в режиме ожидания (картинка/видео/озвучка/шаблон), но пишет
    # обычное приветствие/вопрос/команду меню — сбрасываем wait_state и возвращаемся
    # в обычный ИИ-чат (не рисуем картинку по слову «привет»).
    if wait_state and text:
        low = text.lower()
        meta_phrases = (
            "привет", "здравствуй", "здравствуйте", "хай", "ку", "приветствую",
            "как дела", "что ты умеешь", "помощь", "помоги", "меню", "главное меню",
            "отмена", "отмени", "назад", "назад в меню", "старт", "/start", "start",
        )
        # Только для «творческих» wait_state (рисование/видео/озвучка/фишки/шаблоны).
        creative_states = (
            "avatar_style", "avatar_desc", "video_desc", "meme_desc", "explain_topic",
            "roast_name", "compat_names", "tmpl_summary", "tmpl_polish", "tmpl_fix",
            "tmpl_dictate", "refund_reason", "refund_confirm", "design_desc",
            "quiz_topic", "photocard_photo", "videocard_desc", "reminder_text",
            TTS_WAIT_STATE,
        )
        # Админ-состояния «ожидания ввода»: если приходит обычное сообщение (не-число),
        # их тоже сбрасываем, чтобы бот не «залипал» на ошибке «Некорректный ID».
        admin_input_states = (
            "admin_ban_id", "admin_grant_id", "admin_msg_id", "admin_mode_id",
            "admin_reset_id", "admin_history_id", "admin_sac_add", "admin_sac_rm",
            "admin_test_text", "admin_cleanup_id", "admin_limit_id", "admin_birthday",
            "admin_promo_delete_code", "admin_price_val",
        )
        if wait_state in admin_input_states and not text.strip().isdigit() and not text.strip().startswith("все"):
            set_ui_state(user_id, None)
            logger.info("Сброшен admin-ввод '%s' (не-число) user=%s", wait_state, user_id)
        if wait_state in creative_states and _match(low, meta_phrases, max_len=30):
            set_ui_state(user_id, None)
            # «меню»/«назад» → открыть меню, иначе ответить как ИИ-чат.
            if _match(low, ("меню", "главное меню", "назад", "назад в меню", "/start", "старт", "start"), max_len=30):
                await send_text(
                    target,
                    "🌸 Главное меню. Чем помочь?",
                    [build_main_menu_attachment(user_id)],
                )
            elif _match(low, ("помощь", "что ты умеешь", "что ты умеешь?"), max_len=30):
                await send_text(target, build_start_message(user), [build_main_menu_attachment(user_id)])
            else:
                # Приветствие/вопрос — обычный ответ через текст ниже (не рисуем).
                pass
            # Если отправили меню/приветствие, не продолжаем wait_state-обработку.
            # (Для обычного приветствия передаём управление дальше в ИИ-чат.)
            if _match(low, ("меню", "главное меню", "назад", "назад в меню", "/start", "старт", "start", "помощь", "что ты умеешь", "что ты умеешь?"), max_len=30):
                return

    if wait_state and text:
        if wait_state == "promo_code":
            set_ui_state(user_id, None)
            result = apply_promocode(user, text)
            fresh = get_or_create_user(user_id, chat_id or 0)
            await send_text(target, result, [build_profile_attachment()])
            return
        if wait_state == "user_phone":
            set_ui_state(user_id, None)
            ok, msg = set_user_phone(user_id, text)
            await send_text(target, msg, [build_profile_attachment()])
            return
        if wait_state == "user_birthday":
            set_ui_state(user_id, None)
            msg = set_birthday(user_id, text)
            await send_text(target, msg, [build_main_menu_attachment(user_id)])
            return
        if wait_state in ("admin_ban_id", "admin_grant_id", "admin_promo_code", "admin_promo_delete_code", "admin_price_val", "admin_broadcast_text", "admin_msg_id", "admin_msg_text", "admin_mode_id", "admin_mode_key", "admin_reset_id", "admin_cleanup_id", "admin_nurture", "admin_limit_id", "admin_limit_val", "admin_birthday", "admin_history_id", "admin_sac_add", "admin_sac_rm", "admin_test_text"):
            # Все админ-многошаговые состояния доступны только владельцу.
            if not is_admin(user_id):
                set_ui_state(user_id, None)
                return
        if wait_state == "admin_ban_id":
            val = text.strip()
            found = find_user_by_username_or_id(val)
            if found:
                tg = int(found["user_id"])
                set_ui_state(user_id, {"wait": "admin_ban_confirm", "target_id": tg})
                who = found["username"] or found["first_name"] or str(tg)
                await send_text(
                    target,
                    f"🚫 Найден: `@{who}` (ID `{tg}`). Заблокировать?",
                    build_ban_confirm_attachment(tg),
                )
            elif val.lstrip("@").strip().isdigit() and not is_admin(int(val.lstrip("@").strip())):
                # Числовой ID, но такого пользователя нет в БД.
                set_ui_state(user_id, None)
                await send_text(target, "❌ Пользователь с таким ID не найден.", [build_admin_panel_attachment(user_id)])
            elif is_admin(val.lstrip("@").strip() if val.lstrip("@").strip().isdigit() else -1):
                # ID админа — не баним, но состояние снимаем.
                set_ui_state(user_id, None)
                await send_text(target, "❌ Нельзя заблокировать администратора.", [build_admin_panel_attachment(user_id)])
            elif find_user_by_username_or_id(val) is None and val.strip():
                # Никого не нашли по нику/имени/ID — пользователь введён неверно.
                set_ui_state(user_id, None)
                await send_text(
                    target,
                    "❌ Пользователь не найден. Проверь ник (`@user`), имя или ID.",
                    [build_admin_panel_attachment(user_id)],
                )
            else:
                # Пришёл не ID и не ник — это НЕ режим бана, снимаем состояние.
                set_ui_state(user_id, None)
                low = val.lower()
                if low in ("привет", "здравствуйте", "здравствуй", "хай", "ку", "дарова"):
                    await send_text(target, "Здравствуйте! Чем могу помочь?", [build_main_menu_attachment(user_id)])
                else:
                    await send_text(target, "Режим «Бан» отменён — был сброшен. Напишите, что нужно.", [build_main_menu_attachment(user_id)])
            return
        if wait_state == "admin_ban_confirm":
            tg = int(ui_state["target_id"])
            # Переключаем статус: если уже забанен — разблокируем, иначе — баним.
            with db() as conn:
                row = conn.execute("SELECT is_banned FROM users WHERE user_id = ?", (tg,)).fetchone()
            cur_banned = bool(row and row["is_banned"])
            if not row:
                set_ui_state(user_id, None)
                await send_text(target, "❌ Пользователь не найден.", [build_admin_panel_attachment(user_id)])
                return
            new_banned = not cur_banned
            ok = set_user_ban(tg, new_banned)
            set_ui_state(user_id, None)
            if ok:
                if new_banned:
                    await send_text(target, f"🚫 Пользователь `{tg}` заблокирован.",
                                    [build_admin_panel_attachment(user_id)])
                else:
                    await send_text(target, f"✅ Пользователь `{tg}` разблокирован.",
                                    [build_admin_panel_attachment(user_id)])
            else:
                await send_text(target, "❌ Не удалось изменить статус (админ или не найден).", [build_admin_panel_attachment(user_id)])
            return
        if wait_state == "admin_grant_id":
            val = text.strip()
            if val.isdigit():
                tg = int(val)
                set_ui_state(user_id, {"wait": "admin_grant_days", "target_id": tg})
                await send_text(target, f"🎁 Сколько дней выдать пользователю `{tg}`?",
                                [build_grant_days_attachment(tg)])
            else:
                await send_text(target, "❌ Некорректный ID.", [build_admin_panel_attachment(user_id)])
            return
        if wait_state == "admin_grant_days":
            tg = ui_state["target_id"]
            set_ui_state(user_id, None)
            if text.strip().lstrip("-").isdigit():
                days = int(text.strip())
            else:
                days = 0
            until = grant_subscription(tg, days)
            label = "♾ навсегда" if days <= 0 else f"+{days} дн."
            try:
                await bot.send_message(
                    user_id=tg,
                    text=f"🎁 Владелец подарил тебе подписку **{label}** в {BOT_NAME}! 💎",
                )
            except Exception as send_err:  # noqa: BLE001
                logger.warning("Не удалось уведомить %s: %s", tg, send_err)
            record_event("grant", f"admin={user_id} target={tg} days={days}")
            await send_text(target, f"✅ Подписка выдана `{tg}` на **{label}** (до {format_dt_ru(until)}).",
                            [build_admin_panel_attachment(user_id)])
            return
        if wait_state == "admin_promo_code":
            raw = text.strip()
            parts = [p.strip() for p in raw.split(",")]
            if len(parts) >= 1 and parts[0]:
                code = parts[0].upper()
                try:
                    days = int(parts[1].strip()) if len(parts) > 1 and parts[1].strip().lstrip("-").isdigit() else 0
                except (ValueError, IndexError):
                    days = 0
                try:
                    max_uses = int(parts[2].strip()) if len(parts) > 2 and parts[2].strip().isdigit() else 1
                except (ValueError, IndexError):
                    max_uses = 1
                expires_at = ""
                if len(parts) > 3 and parts[3]:
                    mm = re.match(r"(\d{4}-\d{2}-\d{2})", parts[3])
                    if mm:
                        expires_at = mm.group(1)
                res = create_promocode(code, days, max_uses, expires_at)
                if res == "ok":
                    set_ui_state(user_id, None)
                    exp_line = f", действует до {expires_at}" if expires_at else ""
                    await send_text(target, f"🎟 Промокод **{code}** создан (+{days} дн., {max_uses} активаций{exp_line}).",
                                    [build_admin_panel_attachment(user_id)])
                    record_event("promocode", f"code={code} days={days} max={max_uses} exp={expires_at}")
                elif res == "exists":
                    await send_text(target, "❌ Такой промокод уже существует.", [build_admin_panel_attachment(user_id)])
                else:
                    await send_text(target, "❌ Не удалось создать промокод.", [build_admin_panel_attachment(user_id)])
            else:
                await send_text(target, "❌ Формат: `СЛОВО, дней, лимит` или `СЛОВО, дней, лимит, ГГГГ-ММ-ДД`.", [build_admin_panel_attachment(user_id)])
            return
        if wait_state == "admin_promo_delete_code":
            raw_code = text.strip().upper()
            ok = delete_promocode(raw_code)
            if ok:
                msg = f"✅ Промокод `{raw_code}` удалён."
            else:
                msg = f"❌ Промокод `{raw_code}` не найден."
            await send_text(target, msg, [build_admin_panel_attachment(user_id)])
            return
        if wait_state == "admin_price_val":
            val = text.strip()
            if val.lstrip("-").isdigit():
                key = ui_state["price_key"]
                mapping = {"7d": "price_7d", "30d": "price_30d", "90d": "price_90d"}
                set_setting(mapping.get(key, "price_7d"), str(int(val)))
                set_ui_state(user_id, None)
                await send_text(target, f"💰 Цена обновлена.\n{get_prices_manage_text()}",
                                [build_prices_attachment()])
            else:
                await send_text(target, "❌ Введи цену числом.", [build_prices_attachment()])
            return
        if wait_state == "admin_broadcast_text":
            message = text.strip()
            set_ui_state(user_id, {"wait": "admin_broadcast_confirm", "segment": ui_state.get("segment", "all"), "message": message})
            await send_text(
                target,
                f"📢 Предпросмотр рассылки\nСегмент: **{'все' if ui_state.get('segment') == 'all' else 'после триала / без подписки'}**\n\n{message}\n\nОтправить?",
                [build_broadcast_confirm_attachment()],
            )
            return
        if wait_state == "admin_broadcast_confirm":
            st = get_ui_state(user_id)
            set_ui_state(user_id, None)
            sent, skipped, failed = await broadcast_segment_message(st.get("segment", "all"), st.get("message", ""))
            record_event("broadcast", f"segment={st.get('segment')} sent={sent} skipped={skipped} failed={failed}")
            await send_text(target, f"📢 Рассылка завершена.\n• Отправлено: **{sent}**\n• Пропущено: **{skipped}**\n• Ошибки: **{failed}**",
                            [build_admin_panel_attachment(user_id)])
            return
        if wait_state == "admin_profile_id":
            set_ui_state(user_id, None)
            val = text.strip()
            uid = int(val) if val.isdigit() else None
            if uid is None:
                await send_text(target, "❌ Некорректный ID.", [build_admin_panel_attachment(user_id)])
                return
            profile = get_profile_by_id(uid)
            if "не найден" in profile:
                await send_text(target, profile, [build_admin_panel_attachment(user_id)])
            else:
                await send_text(target, profile + "\n\nДействия:", [build_user_actions_attachment(uid)])
            return
        if wait_state == "admin_search_q":
            set_ui_state(user_id, None)
            rows = search_users_rows(text.strip())
            if not rows:
                await send_text(target, f"❌ По запросу «{text.strip()}» никого не найдено. Уточни имя/ник.", [build_admin_panel_attachment(user_id)])
            elif len(rows) == 1:
                u = rows[0]
                await send_text(target, format_user_line(u) + "\n\nДействия:", [build_user_actions_attachment(u["user_id"])])
            else:
                names = [f"• {((u.get('first_name') or '').strip() or 'Без имени')} (@{u['username']})" if u.get('username') else f"• {((u.get('first_name') or '').strip() or 'Без имени')} (ID {u['user_id']})" for u in rows]
                await send_text(target, "🔍 **Найдено несколько пользователей — выбери нужного:**\n\n" + "\n".join(names), [build_user_select_attachment(rows)])
            return
        if wait_state == "admin_phone_q":
            set_ui_state(user_id, None)
            result = find_user_by_phone(text.strip())
            if not result:
                await send_text(target, f"❌ По номеру «{text.strip()}» никого не найдено. Номер будет найден, только если пользователь поделился телефоном (команда «указать телефон» / кнопка «Поделиться телефоном»).", [build_admin_panel_attachment(user_id)])
            elif len(result) == 1:
                u = result[0]
                await send_text(target, format_user_line(u) + "\n\nДействия:", [build_user_actions_attachment(u["user_id"])])
            else:
                names = [f"• {((x.get('first_name') or '').strip() or 'Без имени')} (ID {x['user_id']}) · {x.get('phone')}" for x in result]
                await send_text(target, "📞 **Найдено несколько — выбери:**\n\n" + "\n".join(names), [build_user_select_attachment(result)])
            return
        if wait_state == "admin_msg_id":
            val = text.strip()
            target_user = None
            # Вариант: числовой ID
            if val.isdigit():
                target_user = get_user_by_id(int(val))
            # Вариант: номер телефона (или его часть)
            if target_user is None:
                found = find_user_by_phone(val)
                if found:
                    target_user = found[0]
            if target_user is None:
                set_ui_state(user_id, None)
                await send_text(target, "❌ Пользователь не найден по ID или номеру. Проверь, что это ID, или что юзер поделился телефоном (команда «указать телефон»).", [build_admin_panel_attachment(user_id)])
                return
            tg = target_user["user_id"]
            label = target_user.get("phone") or str(tg)
            set_ui_state(user_id, {"wait": "admin_msg_text", "target_id": tg})
            await send_text(target, f"💬 Напишу пользователю `{label}` (ID {tg}). Теперь пришли текст сообщения:", [build_admin_panel_attachment(user_id)])
            return
        if wait_state == "admin_msg_text":
            tg = ui_state["target_id"]
            message = text.strip()
            set_ui_state(user_id, None)
            if not message:
                await send_text(target, "❌ Пустое сообщение.", [build_admin_panel_attachment(user_id)])
                return
            try:
                await bot.send_message(user_id=tg, text=f"📨 Сообщение от владельца {BOT_NAME}:\n\n{message}")
                await send_text(target, f"✅ Отправлено пользователю `{tg}`.", [build_admin_panel_attachment(user_id)])
            except Exception as exc:  # noqa: BLE001
                logger.error("Не удалось отправить сообщение %s: %s", tg, exc)
                await send_text(target, f"❌ Не удалось отправить `{tg}`. Либо ID неверный, либо юзер не запускал бота.", [build_admin_panel_attachment(user_id)])
            return
        if wait_state == "admin_mode_id":
            val = text.strip()
            if val.isdigit():
                set_ui_state(user_id, {"wait": "admin_mode_key", "target_id": int(val)})
                await send_text(target, f"🚫 Пользователь `{val}`. Напиши ключ PRO-роли (например: business, smm_creator, avito, tiktok, tutor):", [build_admin_panel_attachment(user_id)])
            else:
                set_ui_state(user_id, None)
                await send_text(target, "❌ Некорректный ID.", [build_admin_panel_attachment(user_id)])
            return
        if wait_state == "admin_mode_key":
            tg = ui_state["target_id"]
            mode_key = text.strip()
            set_ui_state(user_id, None)
            res = grant_mode_access(tg, mode_key)
            await send_text(target, res, [build_admin_panel_attachment(user_id)])
            return
        if wait_state == "admin_reset_id":
            set_ui_state(user_id, None)
            await send_text(target, reset_user_counters(text.strip()), [build_admin_panel_attachment(user_id)])
            return
        if wait_state == "admin_cleanup_id":
            val = text.strip().lower()
            set_ui_state(user_id, None)
            if val.startswith("все") or val.startswith("all"):
                days = 90
                try:
                    days = int(re.sub(r"[^\d]", "", val) or 90)
                except ValueError:
                    days = 90
                h_del, u_del = purge_inactive_users(days)
                await send_text(target, f"🧹 Чистка завершена.\n• Удалено истории: **{h_del}**\n• Удалено неактивных юзеров: **{u_del}**", [build_admin_panel_attachment(user_id)])
            elif val.isdigit():
                await send_text(target, clear_user_history(val), [build_admin_panel_attachment(user_id)])
            else:
                await send_text(target, "❌ Некорректный ввод. Формат: ID пользователя или `все 90`.", [build_admin_panel_attachment(user_id)])
            return
        if wait_state == "admin_history_id":
            set_ui_state(user_id, None)
            val = text.strip().lower()
            if val in ("все", "all"):
                await send_text(target, clear_all_history(), [build_admin_panel_attachment(user_id)])
            elif val.isdigit():
                await send_text(target, get_user_history_preview(int(val)), [build_admin_panel_attachment(user_id)])
            else:
                await send_text(target, "❌ Введи ID пользователя или `все`.", [build_admin_panel_attachment(user_id)])
            return
        if wait_state == "admin_sac_add":
            set_ui_state(user_id, None)
            await send_text(target, add_saccharine_word(text), [build_sac_filter_attachment()])
            return
        if wait_state == "admin_sac_rm":
            set_ui_state(user_id, None)
            await send_text(target, remove_saccharine_word(text), [build_sac_filter_attachment()])
            return
        if wait_state == "admin_test_text":
            set_ui_state(user_id, None)
            await send_typing_action(chat_id)
            await send_text(target, "🧪 Проверяю ответ бота, секунду...", None, notify=False)
            try:
                test_reply = await test_bot_reply(user_id, text)
                await send_text(target, f"🧪 **Тест ответа бота** на «{text[:60]}»:\n\n{test_reply}", [build_admin_panel_attachment(user_id)])
            except Exception as exc:  # noqa: BLE001
                logger.error("Тест ответа не сработал: %s", exc)
                await send_text(target, "❌ Не удалось получить ответ бота. Возможно, GigaChat перегружен.", [build_admin_panel_attachment(user_id)])
            return
        if wait_state == "admin_nurture":
            set_ui_state(user_id, None)
            if text.strip().isdigit():
                val = max(1, int(text.strip()))
                set_setting("nurture_days", str(val))
                # Обновляем _NURTURE_DAYS на лету
                global _NURTURE_DAYS
                _NURTURE_DAYS = float(val)
                await send_text(target, f"📢 Авто-прогрев включён: слать сообщение через **{val} дн.** после регистрации. Текст задаётся в `NURTURE_TEXT`.", [build_admin_panel_attachment(user_id)])
            else:
                await send_text(target, "❌ Введи число дней, например `2`.", [build_admin_panel_attachment(user_id)])
            return
        if wait_state == "admin_limit_id":
            val = text.strip()
            if val.isdigit():
                set_ui_state(user_id, {"wait": "admin_limit_val", "target_id": int(val)})
                await send_text(target, f"🔥 Пользователь `{val}`. Теперь введи лимит сообщений (0 = системный):", [build_admin_panel_attachment(user_id)])
            else:
                set_ui_state(user_id, None)
                await send_text(target, "❌ Некорректный ID.", [build_admin_panel_attachment(user_id)])
            return
        if wait_state == "admin_limit_val":
            tg = ui_state["target_id"]
            set_ui_state(user_id, None)
            val = text.strip()
            if val.lstrip("-").isdigit():
                await send_text(target, set_personal_limit(tg, int(val)), [build_admin_panel_attachment(user_id)])
            else:
                await send_text(target, "❌ Лимит должен быть числом.", [build_admin_panel_attachment(user_id)])
            return
        if wait_state == "admin_birthday":
            set_ui_state(user_id, None)
            low = text.strip().lower()
            if low in ("идёт", "идет", "вкл", "включить"):
                set_bool_setting("birthday_on", True)
                await send_text(target, "🎂 Автопоздравления с днём рождения **включены**! Бот поздравляет по сохранённым датам.", [build_admin_panel_attachment(user_id)])
            else:
                parts = text.strip().split()
                if len(parts) >= 2 and parts[0].isdigit():
                    uid = int(parts[0])
                    res = set_birthday(uid, parts[1])
                    await send_text(target, res, [build_admin_panel_attachment(user_id)])
                else:
                    await send_text(target, "❌ Формат: `ID ММ-ДД` или напиши `идёт`.", [build_admin_panel_attachment(user_id)])
            return
        if wait_state == "avatar_style":
            # Пользователь начал печатать вместо выбора стиля — поможем.
            set_ui_state(user_id, {"wait": "avatar_desc", "style": "anime", "desc": text})
            await send_text(
                target,
                "🎨 Хорошо, выбрал(а) стиль «Аниме» по умолчанию. Напиши ещё раз, кого рисовать, "
                "или выбери стиль кнопками выше.",
                build_avatar_style_attachment(),
            )
            return
        if wait_state == "avatar_desc":
            style = ui_state.get("style", "anime")
            prompt_en = build_improved_prompt_for_avatar(style, text)
            set_ui_state(user_id, None)
            logger.info("Аватарка: user=%s, style=%s", user_id, style)
            await send_typing_action(chat_id)
            drawn = await send_generated_image(target, prompt_en, requester_id=user_id)
            if drawn:
                await send_text(
                    target,
                    "🖼 Готова твоя аватарка! Забрать ещё или попробуем другой стиль?",
                    build_features_attachment(user_id),
                )
            return
        if wait_state == "video_desc":
            set_ui_state(user_id, None)
            await _start_video_for_user(target, chat_id, text, user_id, user)
            return
        if wait_state == "design_desc":
            set_ui_state(user_id, None)
            # Проверка доступа (триал/подписка/бан) перед работой.
            g_ok, g_reason = check_user_access(user)
            if not g_ok:
                await send_text(target, g_reason, [build_tariffs_attachment(user_id)])
                return
            drawn = await send_design_image(target, text, requester_id=user_id)
            if drawn:
                await send_text(
                    target,
                    "🖼 Готово! Сделать ещё открытку/баннер или что-то поправить?",
                    build_main_menu_attachment(user_id),
                )
            return
        if wait_state == DOC_WAIT_STATE:
            set_ui_state(user_id, None)
            # Проверка доступа (триал/подписка/бан) перед генерацией документа.
            g_ok, g_reason = check_user_access(user)
            if not g_ok:
                await send_text(target, g_reason, [build_tariffs_attachment(user_id)])
                return
            await send_text(target, "📄 Составляю документ, пару секунд...", None, notify=False)
            made = await make_document_for_user(target, user_id, text)
            if not made:
                await send_text(target, "📄 Не получилось. Опиши тему ещё раз или вернись в меню.", build_main_menu_attachment(user_id))
            return
        if wait_state == TTS_WAIT_STATE:
            voice = ui_state.get("tts_voice") or TTS_VOICE_FEMALE
            set_ui_state(user_id, None)
            # Проверка доступа (триал/подписка/бан) перед озвучкой.
            g_ok, g_reason = check_user_access(user)
            if not g_ok:
                await send_text(target, g_reason, [build_tariffs_attachment(user_id)])
                return
            if int(user.get("awaiting_draw") or 0) == 1:
                set_awaiting_draw(user_id, False)
            sent = await send_tts_for_user(target, text, voice)
            if sent:
                await send_text(
                    target,
                    "🎙 Ещё что-то озвучить? Нажми «Озвучить текст» в меню или напиши любой вопрос!",
                    build_main_menu_attachment(user_id),
                )
            return
        if wait_state == "photocard_photo":
            await send_text(target, "🖼 Отлично! Теперь пришли, пожалуйста, само фото (картинку) следующим сообщением — и я сразу сделаю открытку. 🌸", [build_features_attachment(user_id)])
            return
        if wait_state == "quiz_topic":
            set_ui_state(user_id, None)
            g_ok, g_reason = check_user_access(user)
            if not g_ok:
                await send_text(target, g_reason, [build_tariffs_attachment(user_id)])
                return
            track_usage(user_id, "quiz")
            await send_typing_action(chat_id)
            await send_text(target, "📚 Составляю квиз по теме «%s», секунду..." % text[:60], None, notify=False)
            quiz = await generate_quiz(text)
            if not quiz:
                await send_text(target, "📚 Не получилось составить квиз — сервис временно занят. Попробуй чуть позже! 🌸", [build_features_attachment(user_id)])
                return
            set_ui_state(user_id, {"wait": "quiz_answer", "quiz": quiz, "quiz_q": 0})
            await send_text(target, quiz, [build_features_attachment(user_id)])
            return
        if wait_state == "quiz_answer":
            quiz = ui_state.get("quiz") or ""
            q_idx = int(ui_state.get("quiz_q") or 0)
            user_letter = (text or "").strip().upper()[0:1] if text else ""
            correct = _quiz_correct_answer_letter(quiz, q_idx)
            is_correct = bool(correct) and user_letter in (correct,)
            if is_correct:
                add_quiz_score(user_id, 10, True)
                feedback = "✅ Верно! +10⚡"
            else:
                add_quiz_score(user_id, 0, False)
                feedback = f"❌ Не совсем. Правильный ответ: {correct}" if correct else "❌ Не совсем."
            next_q = q_idx + 1
            if next_q < 3:
                set_ui_state(user_id, {"wait": "quiz_answer", "quiz": quiz, "quiz_q": next_q})
                rest = quiz.split("ответ.")[next_q:] if "ответ" in quiz.lower() else [quiz]
                tail = "".join(rest) if rest else ""
                await send_text(target, feedback + "\n\n" + tail[:400], [build_features_attachment(user_id)])
            else:
                set_ui_state(user_id, None)
                await send_text(
                    target,
                    feedback + "\n\n📊 Квиз окончен! Посмотри рейтинг знатоков или пройди ещё раз.\n"
                    "Сменить тему можно кнопкой «Квиз по учёбе».",
                    build_features_attachment(user_id),
                )
            return
        if wait_state == "videocard_desc":
            set_ui_state(user_id, None)
            g_ok, g_reason = check_user_access(user)
            if not g_ok:
                await send_text(target, g_reason, [build_tariffs_attachment(user_id)])
                return
            track_usage(user_id, "videocard")
            await send_typing_action(chat_id)
            await send_text(target, "🎞 Собираю видео-поздравление со звуком, пару секунд...", None, notify=False)
            data = await _build_videocard_mp4(text, TTS_VOICE_MALE)
            if not data:
                await send_text(target, "🎞 Не получилось собрать ролик — сервис временно занят. Попробуй чуть позже! 🌸", [build_features_attachment(user_id)])
                return
            try:
                await bot.send_message(
                    text="🎬 Готово! Видео-поздравление:",
                    attachments=[InputMediaBuffer(data, filename="videocard.mp4", type="video")],
                    **target,
                )
                await send_text(target, "🎞 Сделать ещё или что-то изменить?", [build_features_attachment(user_id)])
            except Exception as exc:  # noqa: BLE001
                logger.error("Видео-поздравление не отправилось: %s", exc)
                await send_text(target, "🎞 Ролик готов, но отправить не вышло — попробуй ещё раз! 🌸", [build_features_attachment(user_id)])
            return
        if wait_state == "reminder_text":
            set_ui_state(user_id, None)
            dt, body = parse_reminder_time(text)
            if not dt:
                await send_text(target, "⏰ Не понял, когда напомнить. Напиши, например: «Через 10 минут позвонить маме» или «Напомни в 14:30 выпить воды». 🌸", [build_main_menu_attachment(user_id)])
                return
            track_usage(user_id, "reminders")
            result = schedule_reminder(user_id, chat_id or 0, body, dt)
            await send_text(target, result, [build_main_menu_attachment(user_id)])
            return
        if wait_state == "meme_desc":
            set_ui_state(user_id, None)
            await send_typing_action(chat_id)
            caption = await make_meme_caption(text)
            prompt_en = (
                f"смешной мем про ситуацию: {text}; крупный забавный текст на картинке: "
                f"«{caption}»; стиль интернет-мем"
            )
            drawn = await send_generated_image(target, prompt_en, requester_id=user_id)
            if drawn:
                await send_text(
                    target,
                    f"😂 Смотри: подпись «**{balance_markdown(caption)}**».\n"
                    "Сгенерировать ещё или что-то изменить?",
                    build_features_attachment(user_id),
                )
            return
        if wait_state == "explain_topic":
            set_ui_state(user_id, None)
            await send_typing_action(chat_id)
            answer = await explain_like_im_five(text)
            await send_text(target, balance_markdown(answer), build_features_attachment(user_id))
            return
        if wait_state == "roast_name":
            set_ui_state(user_id, None)
            await send_typing_action(chat_id)
            roast = await joke_roast(text)
            await send_text(
                target,
                balance_markdown(roast) + "\n\nДружеская прожарка без обид — как договаривались. 🌸",
                build_roast_attachment(user_id),
            )
            return
        if wait_state == "compat_names":
            set_ui_state(user_id, None)
            await send_typing_action(chat_id)
            # Разделяем имена по запятой, «и» или тире.
            parts = re.split(r"[,;«»]+|\s+и\s+| и |–|-", text)
            names = [p.strip() for p in parts if p.strip()][:2]
            if len(names) < 2:
                names.append(text.strip() or "Ты")
            desc = await compat_duo_description(names[0], names[1])
            # Локальная карточка через Pillow — 100% надёжно, без внешних сервисов.
            try:
                try:
                    card_png = await asyncio.to_thread(
                        _render_photocard, b"", f"{names[0]} & {names[1]}",
                        "Игровой дуэт · совместимость!",
                    )
                    await bot.send_message(
                        text="🧩 Совместимость найдена!",
                        attachments=[InputMediaBuffer(card_png, filename="compat.png", type="image")],
                        **target,
                    )
                except Exception:  # noqa: BLE001
                    pass
            except Exception:  # noqa: BLE001
                pass
            link = referral_link(user_id)
            invite_part = (
                f"\n\n📣 Узнайте, кто вы в игре! Приведи друга и получите подарок ОБОИМ.\n🔗 {link}"
                if link else ""
            )
            await send_text(
                target,
                f"🧩 **Кто мы в игре: {balance_markdown(names[0])} & {balance_markdown(names[1])}**\n"
                f"{balance_markdown(desc)}{invite_part}",
                [build_features_attachment(user_id)],
            )
            return
        if wait_state in ("tmpl_summary", "tmpl_polish", "tmpl_fix", "tmpl_dictate"):
            set_ui_state(user_id, None)
            await send_typing_action(chat_id)
            if wait_state == "tmpl_summary":
                out = await template_summarize(text)
            elif wait_state == "tmpl_polish":
                out = await template_polish(text)
            elif wait_state == "tmpl_fix":
                out = await template_fix(text)
            else:
                out = await template_dictate(text)
            await send_text(target, balance_markdown(out), [build_templates_attachment(user_id)])
            return
        if wait_state == "refund_reason":
            set_ui_state(user_id, {
                "wait": "refund_confirm", "payment_id": ui_state.get("payment_id"), "reason": text,
            })
            await send_text(
                target,
                f"✅ Принято: **{balance_markdown(text)}**\n\n"
                f"Всё верно для возврата? Нажми «Да, оформить возврат», чтобы подтвердить.",
                [build_refund_confirm_attachment()],
            )
            return
        if wait_state == "refund_confirm":
            # Сюда попадаем, если пользователь ввёл текст вместо кнопки подтверждения.
            set_ui_state(user_id, {
                "wait": "refund_processing", "payment_id": ui_state.get("payment_id"),
                "reason": ui_state.get("reason", text),
            })
            await send_text(target, "Нажми, пожалуйста, кнопку ниже, чтобы подтвердить возврат.",
                            [build_refund_confirm_attachment()])
            return
        if wait_state == "refund_processing":
            await send_text(target, "Обрабатываю возврат... Вернись в меню через мгновение.",
                            [build_main_menu_attachment(user_id)])
            return

    # Режим рисования: пользователь нажал «🎨 Нарисовать картинку». Флаг снимаем
    # сразу (режим одноразовый), а сообщение дорисуем ниже по обычному маршруту:
    # команды («меню», «тарифы», «профиль») продолжают работать как раньше,
    # а «кот в шляпе» (без глагола «нарисуй») уходит в генератор картинки.
    pending_draw = bool(text) and int(user.get("awaiting_draw") or 0) == 1
    if pending_draw:
        # Старая кнопка «Нарисовать картинку» заменена на «Открытки и Баннеры».
        # Если у пользователя ещё остался включённый режим ожидания — мягко
        # переводим его на Дизайн-студию (без ложного рисования по фигурам речи).
        set_awaiting_draw(user_id, False)
        if _match(lower_text, (
            "привет", "здравствуй", "хай", "ку", "меню", "главное меню", "отмена",
            "отмени", "назад", "помощь", "что ты умеешь", "как дела", "/start", "start",
        ), max_len=30):
            # Приветствие/меню — уходим в обычный ИИ-чат ниже (не рисуем).
            pass
        else:
            drawn = await send_design_image(target, text[:400], requester_id=user_id)
            if drawn:
                await send_text(target, "🖼 Готово! Сделать ещё или что-то поправить?",
                                [build_main_menu_attachment(user_id)])
            return

    # === ОБРАБОТКА ВЛОЖЕНИЙ (фото / файл) и ссылок ===
    # 1) Картинка → «Решение и разбор по фото» через GigaChat Vision.
    img_att = next((a for a in (getattr(msg, "attachments", None) or [])
                    if str(getattr(a, "type", "")).lower() == "image"), None)
    if img_att is not None and not pending_draw and wait_state != "photocard_photo":
        payload_img = getattr(img_att, "payload", None)
        url_img = (getattr(payload_img, "url", "") or "") if payload_img is not None else ""
        if url_img:
            g_ok, g_reason = check_user_access(user)
            if not g_ok:
                await send_text(target, g_reason, [build_tariffs_attachment(user_id)])
                return
            track_usage(user_id, "vision")
            await send_text(target, "📸 Смотрю на фото и разбираю...", None, notify=False)
            await send_typing_action(chat_id)
            answer = await analyze_image_by_url(url_img, text)
            await send_text(target, "📸 **Разбор по фото:**\n" + answer, [build_main_menu_attachment(user_id)])
            return

    # 2) Файл (.docx / .txt) → краткая выжимка.
    file_att = next((a for a in (getattr(msg, "attachments", None) or [])
                     if str(getattr(a, "type", "")).lower() in ("file", "document")), None)
    FIVE_MB = 5 * 1024 * 1024
    if file_att is not None and not text:
        payload_f = getattr(file_att, "payload", None)
        url_f = (getattr(payload_f, "url", "") or "") if payload_f is not None else ""
        fname = (getattr(payload_f, "filename", "") or "") if payload_f is not None else ""
        fname = fname or (getattr(file_att, "filename", "") or "")
        if url_f and (fname.lower().endswith(".docx") or fname.lower().endswith(".txt")):
            g_ok, g_reason = check_user_access(user)
            if not g_ok:
                await send_text(target, g_reason, [build_tariffs_attachment(user_id)])
                return
            track_usage(user_id, "file_analyze")
            await send_text(target, "📑 Читаю документ и делаю выжимку...", None, notify=False)
            await send_typing_action(chat_id)
            try:
                fdata = await bot.download_bytes(url_f)
                if fdata and len(fdata) > FIVE_MB:
                    fdata = None
                    reply_doc = "⚠️ Файл слишком большой (более 5 МБ)."
                else:
                    reply_doc = await analyze_document_by_data(fdata, fname, text)
            except Exception as exc:  # noqa: BLE001
                logger.error("Файл не скачался: %s", exc)
                reply_doc = "⚠️ Не удалось скачать файл."
            await send_text(target, "📑 **Выжимка документа:**\n" + reply_doc, [build_main_menu_attachment(user_id)])
            return

    # 3) Ссылка http(s) → 5 главных тезисов.
    if text and not pending_draw:
        found_url = _looks_like_url(text)
        rest = text.replace(found_url, "").strip() if found_url else text
        if found_url and (not rest or len(rest.split()) <= 3):
            g_ok, g_reason = check_user_access(user)
            if not g_ok:
                await send_text(target, g_reason, [build_tariffs_attachment(user_id)])
                return
            track_usage(user_id, "link_summary")
            await send_text(target, "🔗 Открываю ссылку и делаю выжимку...", None, notify=False)
            await send_typing_action(chat_id)
            summary = await summarize_url(found_url)
            await send_text(target, "🔗 **Выжимка по ссылке:**\n" + summary, [build_main_menu_attachment(user_id)])
            return

    # Голосовые: сначала готовая транскрипция MAX, затем GigaChat Audio.
    if not text and VOICE_ENABLED:
        voice_text, voice_note = await recognize_voice(msg)
        if voice_text:
            track_usage(user_id, "voice")
            # Если пользователь в режиме «Наговори на бегу» (tmpl_dictate) и
            # прислал голосовое — сразу оформляем его как список/конспект.
            pref_state = get_ui_state(user_id).get("wait")
            if pref_state == "tmpl_dictate":
                set_ui_state(user_id, None)
                await send_typing_action(chat_id)
                out = await template_dictate(voice_text)
                await send_text(
                    target,
                    "🎤 Разобрал твоё голосовое:\n«" + balance_markdown(voice_text)[:400] + "»\n\n"
                    + balance_markdown(out),
                    [build_templates_attachment(user_id)],
                )
                return
            text = voice_text
            lower_text = text.lower()
            await send_text(
                target,
                f"🎤 Я услышал голосовое и разобрал его так:\n«{balance_markdown(text)}»\n"
                f"Отвечаю ниже. Если распознал неточно — поправь меня текстом. 🌸",
            )
            # Голосовое → Документ Word: если в распознанной речи есть просьба собрать
            # документ (реферат/договор/заявление/резюме/word) — сразу собираем .docx.
            if voice_needs_document(text):
                set_ui_state(user_id, None)
                await send_text(target, "📄 Надиктовал(а) просьбу — собираю Word-документ...", None, notify=False)
                await asyncio.sleep(0.2)
                await make_document_for_user(target, user_id, text)
                return
        elif voice_note:
            await send_text(
                target,
                voice_note,
                [build_main_menu_attachment(user_id)],
            )
            return

    # Не-текстовые сообщения: иначе бот молча игнорирует фото/голос.
    if not text:
        await send_text(
            target,
            "🌸 Я пока понимаю текст и голосовые сообщения. Фото и стикеры, к сожалению, "
            "пока не вижу — напиши или пришли голосовое, и я с радостью отвечу!",
            [build_main_menu_attachment(user_id)],
        )
        return

    # В логах — только метаданные, без содержимого переписки.
    logger.info("Сообщение от user_id=%s, длина=%d", user_id, len(text))

    # Приём контакт-карточки: если пользователь поделился телефоном (кнопка
    # «📱 Поделиться телефоном») — сохраняем номер в профиль.
    if phone := _extract_contact_phone(msg):
        ok, cmsg = set_user_phone(user_id, phone)
        await send_text(target, cmsg, [build_profile_attachment()])
        return

    if lower_text in ("указать телефон", "мой телефон", "сохранить телефон", "/phone"):
        set_ui_state(user_id, {"wait": "user_phone"})
        await send_text(
            target,
            "📞 **Укажи свой номер телефона**\nНажми кнопку «📱 Поделиться телефоном» — и я сам заберу номер.\n"
            "Либо напиши номер вручную, например: `8 900 123-45-67` или `+7 900 123 45 67`.",
            [build_phone_request_attachment()],
        )
        return

    if lower_text in ("день рождения", "мой день рождения", "указать день рождения", "/birthday"):
        set_ui_state(user_id, {"wait": "user_birthday"})
        await send_text(
            target,
            "🎂 **День рождения**\nНапиши дату в формате `ММ-ДД` или `ДД.ММ` (например `05-20` или `20.05`).\n"
            "В этот день я обязательно поздравлю тебя! 🎁",
            [build_main_menu_attachment(user_id)],
        )
        return

    if lower_text in ("мой айди", "мой id", "айди", "id", "/id"):
        attachment = ButtonsPayload(buttons=[
            [ClipboardButton(text="📋 Скопировать мой ID", payload=str(user_id))],
        ]).pack()
        await send_text(
            target,
            f"🆔 Твой цифровой ID в MAX: `{user_id}`\n"
            "Нажми кнопку ниже, чтобы скопировать его, и вставь в `.env` в строку `ADMIN_ID=...`.",
            attachment,
        )
        return

    if is_admin(user_id) and _match(lower_text, ADMIN_STATS_TRIGGERS):
        report = await asyncio.to_thread(get_admin_stats_report)
        await send_text(target, report, [build_admin_panel_attachment(user_id)])
        return

    # /stats — общая статистика пользователей и сообщений (только владелец).
    if is_admin(user_id) and re.match(r"^\s*/stats\b", lower_text):
        report = await asyncio.to_thread(get_limits_stats_report)
        await send_text(target, report, [build_admin_panel_attachment(user_id)])
        return

    # /grant <user_id> <кол-во> — начислить платные запросы пользователю (только владелец).
    grant_match = re.match(r"^\s*/grant\s+(\d+)\s+(\d+)\s*$", lower_text)
    if is_admin(user_id) and grant_match:
        g_uid = int(grant_match.group(1))
        g_count = max(int(grant_match.group(2)), 0)
        with db() as conn:
            conn.execute(
                "UPDATE users SET paid_requests = paid_requests + ? WHERE user_id = ?",
                (g_count, g_uid),
            )
            exists = conn.execute(
                "SELECT user_id FROM users WHERE user_id = ?", (g_uid,)
            ).fetchone()
        if g_count <= 0:
            await send_text(target, "⚠️ Кол-во запросов должно быть больше 0.", [build_admin_panel_attachment(user_id)])
            return
        if not exists:
            await send_text(target, f"❌ Пользователь `{g_uid}` не найден в БД.", [build_admin_panel_attachment(user_id)])
            return
        await send_text(
            target,
            f"✅ Пользователю `{g_uid}` начислено **+{g_count}** платных запросов.",
            [build_admin_panel_attachment(user_id)],
        )
        return

    if is_admin(user_id) and _match(lower_text, ADMIN_VISITS_TRIGGERS):
        report = await asyncio.to_thread(get_admin_visits_report)
        await send_text(target, report, [build_admin_panel_attachment(user_id)])
        return

    if is_admin(user_id) and _match(lower_text, ADMIN_SALES_TRIGGERS):
        report = await asyncio.to_thread(get_admin_sales_report)
        await send_text(target, report, [build_admin_panel_attachment(user_id)])
        return

    # Текстовая команда удаления отзыва «удалить отзыв [ID]» — только владелец.
    if is_admin(user_id):
        del_match = re.match(r"^\s*удал(?:и|ить)\s+отзыв(?:а)?\s+#?(\d+)\s*$", lower_text)
        if del_match:
            rid = int(del_match.group(1))
            deleted = delete_review(rid, user_id)
            if deleted:
                text = f"✅ Отзыв #{rid} удалён."
            else:
                text = f"❌ Отзыв #{rid} не найден или уже удалён."
            items, total = get_reviews_page(1)
            await send_text(target, text, [build_reviews_admin_attachment(user_id, 1, total)])
            return

    if _match(lower_text, TRIAL_ASK_TRIGGERS):
        await send_text(target, get_trial_status_view(user), [build_trial_attachment()])
        return

    if _match(lower_text, TARIFFS_SHOP_TRIGGERS, max_len=30) or lower_text in ("/tariffs", "/buy"):
        await send_text(target, get_requests_shop_text(user), [build_requests_shop_attachment()])
        return

    if _match(lower_text, TARIFF_TRIGGERS, max_len=30):
        await send_tariffs_view(target, user)
        return

    if _match(lower_text, MODES_TRIGGERS) or lower_text == "/modes":
        await send_text(target, get_modes_text(user), [build_modes_attachment(user)])
        return

    if _match(lower_text, FEATURES_TRIGGERS, max_len=24):
        await send_text(target, FEATURES_TEXT, [build_features_attachment(user_id)])
        return

    if _match(lower_text, TEMPLATES_TRIGGERS, max_len=24):
        await send_text(target, TEMPLATES_TEXT, [build_templates_attachment(user_id)])
        return

    if _match(lower_text, LEADERS_TRIGGERS, max_len=20):
        await send_text(target, get_top_leaders(), [build_profile_attachment()])
        return

    if _match(lower_text, REFUND_TRIGGERS, max_len=20):
        payment = get_last_successful_payment(user_id)
        await send_text(
            target,
            get_refund_menu_text(user),
            [build_refund_menu_attachment(user, bool(payment))],
        )
        return

    if _match(lower_text, GAME_TRIGGERS, max_len=20):
        with db() as conn:
            conn.execute("UPDATE users SET active_mode = 'games' WHERE user_id = ?", (user_id,))
        await send_text(
            target,
            "🎮 Включён режим **Игровой мастер**! Во что сыграем: текстовый RPG-квест, викторину, загадки или обсудим видеоигры? Напишите или просто скажите «погнали»!",
            [build_main_menu_attachment(user_id)],
        )
        return

    if _match(lower_text, BUSINESS_TRIGGERS, max_len=40):
        unlocked = json.loads(user.get("unlocked_modes") or "[]")
        if is_admin(user_id) or user["plan"] in ("trial", "premium", "express") or "business" in unlocked:
            with db() as conn:
                conn.execute("UPDATE users SET active_mode = 'business' WHERE user_id = ?", (user_id,))
            await send_text(
                target,
                "💼 Включён режим **PRO: Бизнес и работа**! Напишите, какой документ, письмо, план или расчёт нужно составить.",
                [build_main_menu_attachment(user_id)],
            )
        else:
            await send_tariffs_view(target, user)
        return

    if _match(lower_text, SMM_TRIGGERS, max_len=40):
        unlocked = json.loads(user.get("unlocked_modes") or "[]")
        if is_admin(user_id) or user["plan"] in ("trial", "premium", "express") or "smm_creator" in unlocked:
            with db() as conn:
                conn.execute("UPDATE users SET active_mode = 'smm_creator' WHERE user_id = ?", (user_id,))
            await send_text(
                target,
                "📱 Включён режим **PRO: Контент-мейкер для соцсетей**! Напишите тему или соцсеть, для которой нужен пост.",
                [build_main_menu_attachment(user_id)],
            )
        else:
            await send_tariffs_view(target, user)
        return

    if lower_text in MENU_TRIGGERS:
        # «Начать» и «/start» вызывают то же полное приветствие, что и bot_started.
        if lower_text in ("/start", "старт", "начать", "start"):
            await send_start_greeting(target, user, user_id)
        else:
            await send_text(
                target,
                f"Здравствуй! Я **{BOT_NAME}** от **{DEVELOPER_NAME}**.\nНапиши, что нужно, кнопками ниже или просто обращением:",
                [build_main_menu_attachment(user_id)],
            )
        return

    if lower_text in PROFILE_TRIGGERS:
        await send_text(target, get_profile_text(user), [build_profile_attachment()])
        return

    if lower_text in CLEAR_TRIGGERS:
        with db() as conn:
            conn.execute("DELETE FROM history WHERE user_id = ?", (user_id,))
        await send_text(
            target,
            "🧹 Начинаем новый диалог! Память очищена — можем поговорить с чистого листа.",
            [build_main_menu_attachment(user_id)],
        )
        return

    # Прямые команды на открытки/баннеры: «сделай открытку ...» и т.п.
    design_match = _DESIGN_CMD_RE.match(text)
    if design_match:
        if not feature_enabled("design"):
            await send_text(target, "🔕 Дизайн-студия временно отключена владельцем. Попробуй позже! 🌸", [build_main_menu_attachment(user_id)])
            return
        desc = (design_match.group(1) or "").strip(" .:,")
        if not desc:
            # Команда есть, но темы нет — открываем Дизайн-студию.
            set_ui_state(user_id, {"wait": "design_desc"})
            await send_text(target, (
                "🎨 **Дизайн-студия** — напиши тему/повод для открытки или баннера!\n"
                "Например: «с днём рождения маме», «скидка на технику», "
                "«обложка для TikTok про спорт».\n"
                "Формат можно указать: «для тик тока» (9:16) или «баннер» (16:9). 🌸"
            ), [build_main_menu_attachment(user_id)])
        else:
            # Проверка доступа (триал/подписка/бан) перед работой.
            allowed, deny_reason = check_user_access(user)
            if not allowed:
                await send_text(target, deny_reason, [build_tariffs_attachment(user_id)])
                return
            drawn = await send_design_image(target, desc, requester_id=user_id)
            if drawn:
                await send_text(target, "🖼 Готово! Сделать ещё или что-то поправить?",
                                [build_main_menu_attachment(user_id)])
        return

    # Прямые команды на озвучку: «озвучь ...» / «озвучь текст ...».
    tts_match = _TTS_CMD_RE.match(text)
    if tts_match:
        if not feature_enabled("tts"):
            await send_text(target, "🔕 Озвучка временно отключена владельцем. Попробуй позже! 🌸", [build_main_menu_attachment(user_id)])
            return
        tts_text = (tts_match.group(1) or "").strip(" .:,")
        if not tts_text or tts_text.lower() in ("текст",):
            # Нет текста — открываем выбор голоса.
            await send_text(target, (
                "🎙 **Озвучить текст**\nНе увидел, какой текст озвучить. Сначала выбери "
                "голос 👇, затем напиши текст для озвучки."
            ), [build_tts_attachment()])
        else:
            allowed, deny_reason = check_user_access(user)
            if not allowed:
                await send_text(target, deny_reason, [build_tariffs_attachment(user_id)])
                return
            sent = await send_tts_for_user(target, tts_text, TTS_VOICE_FEMALE)
            if sent:
                set_ui_state(user_id, None)
        return

    # Прямые команды на видео: «сделай видео про ...», «видео: ...» и т.п.
    video_desc = detect_video_request(text)
    if video_desc:
        desc = video_desc.strip(" .")
        if not desc:
            # Команда есть, но описания нет — просим уточнить.
            set_ui_state(user_id, {"wait": "video_desc"})
            await send_text(
                target,
                "🎬 Опишите, какое видео создать? Например: «неоновый спорткар дрифтует "
                "по ночному городу» или «котик играет с лазерной точкой». 🌸",
                [build_main_menu_attachment(user_id)],
            )
        else:
            await _start_video_for_user(target, chat_id, desc, user_id, user)
        return

    # Атомарный арбитр лимита: списываем до запроса к модели.
    # Прозрачный счётчик (таблица users): сначала daily_free_left, затем paid_requests.
    # Владелец и активные VIP (premium/express/поле is_vip_until) не ограничены.

    # Проверка доступа по прозрачному счётчику (кроме владельца — у него безлимит).
    if is_admin(user_id):
        source = "vip"
    else:
        source = reserve_free_message(user)
    if not source:
        # Оба пула пусты — блокируем и показываем меню покупки пакетов через ЮKassa.
        await send_text(
            target,
            "⛔ **Ежедневный бесплатный лимит исчерпан**\n"
            "На сегодня бесплатные ответы закончились. Купите пакет запросов, "
            "чтобы продолжить общение — запросы из пакета не сгорают! 💎",
            [build_free_balance_attachment(user_id)],
        )
        return

    char_info = CHARACTERS.get(user["active_mode"], CHARACTERS[DEFAULT_MODE])

    # При первом диалоге, если пол ещё не выбран — предложить выбор, чтобы бот
    # обращался корректно (имя же). Не владельцу и только новичку/без пола.
    if get_user_gender(user_id) == "" and not is_admin(user_id) and user.get("_is_new_user"):
        await send_text(
            target,
            "Скажи, как к тебе обращаться, чтобы общение было естественным 😊",
            build_gender_attachment(),
        )
        return

    # Просьбу «нарисуй…» распознаём сами и идём в локальную Дизайн-студию сразу:
    # раньше картинки зависели от нестабильного внешнего генератора, теперь 100%
    # надёжный Pillow-движок выдаёт стильную открытку/баннер за ~0,3 секунды.
    draw_prompt = detect_draw_request(text)
    if pending_draw and not draw_prompt:
        draw_prompt = text[:400]

    if draw_prompt:
        drawn = await send_design_image(target, draw_prompt, requester_id=user_id)
        if drawn:
            await send_text(target, "🖼 Готово! Сделать ещё или что-то поправить?",
                            [build_main_menu_attachment(user_id)])
        return

    stop_typing = asyncio.Event()
    typing_task = asyncio.create_task(typing_loop(chat_id, stop_typing))

    try:
        reply = await ask_gigachat(user_id, char_info["prompt"], text)
        # Пост-фильтр: убираем приторную ласковость принудительной перегенерацией.
        reply = await neutral_reply(user_id, char_info["prompt"], text, reply)
        # Финальная 100%-защита имени перед отправкой пользователю: если вдруг
        # в ответе остался «Нейро»/«NeuroBot» — заменяем на «AI Companion».
        reply = _sanitize_bot_name(reply)

        if reply.startswith("DRAW:"):
            prompt_en = reply.replace("DRAW:", "").strip()
            save_history(user_id, "assistant", f"[запрос картинки: {prompt_en}]")
            track_usage(user_id, "kandinsky")
            drawn = await send_design_image(target, prompt_en, requester_id=user_id)
            if not drawn:
                logger.info("Картинка не выдана пользователю %s", user_id)
        else:
            # Каждое FEEDBACK_EVERY-е сообщение просим оценку: так сбор
            # обратной связи не превращается в спам под каждым ответом.
            asked = False
            if FEEDBACK_EVERY > 0 and not is_admin(user_id):
                with db() as conn:
                    conn.execute(
                        "UPDATE users SET answers_count = COALESCE(answers_count, 0) + 1 WHERE user_id = ?",
                        (user_id,),
                    )
                    total = conn.execute(
                        "SELECT answers_count FROM users WHERE user_id = ?", (user_id,)
                    ).fetchone()
                asked = bool(total) and int(total[0] or 0) % FEEDBACK_EVERY == 0
            reply_attach = build_feedback_attachment() if asked else None
            # Компактная строка остатка внизу ответа (кроме владельца — у него ∞).
            if is_admin(user_id):
                balance_footer = "👑 Владелец · Безлимит ∞"
            else:
                balance_footer = build_balance_footer(user_id)
            await send_text(
                target,
                balance_markdown(reply) + "\n\n" + balance_footer,
                [reply_attach] if reply_attach else None,
            )
            # Сохраняем текст ответа для кнопок «Короче»/«Проще» — быстрая
            # переработка без повторного запроса и без нового типинга.
            remember_last_reply(user_id, reply)
            track_usage(user_id, "text")
            # Счётчик триала: показываем, сколько осталось, и не даём упёрнуться
            # в лимит без подписки (не чаще раза в сутки).
            nudge = trial_purchase_nudge(user_id)
            if nudge:
                await send_text(target, nudge, [build_tariffs_attachment(user_id)])
    except Exception as e:  # noqa: BLE001
        logger.error("Ошибка при ответе пользователю %s: %s", user_id, e)
        if not is_admin(user_id):
            refund_free_message(user_id, source)
        await send_text(
            target,
            "⚠️ Сервер нейросети сейчас немного перегружен. Пожалуйста, повторите ваш запрос через 5–10 секунд — я на связи!"
        )
    finally:
        stop_typing.set()
        typing_task.cancel()


# === ЧАСТЬ 7: ВЕБХУКИ ===
def _ip_allowed(request: web.Request) -> bool:
    if not YOOKASSA_IP_ALLOWLIST:
        return True
    try:
        peer = ipaddress.ip_address(request.remote or "")
    except ValueError:
        return False
    for net in YOOKASSA_IP_ALLOWLIST.split(","):
        net = net.strip()
        if not net:
            continue
        try:
            if peer in ipaddress.ip_network(net, strict=False):
                return True
        except ValueError:
            continue
    return False


def _expected_amount(item_type: str) -> int | None:
    if item_type == "basic":
        return get_price_basic()
    if item_type == "premium":
        return get_price_premium()
    if item_type == "express":
        return get_price_express()
    if item_type.startswith("mode:"):
        return get_price_mode()
    if item_type.startswith("pack:"):
        count = item_type.split(":", 1)[1]
        if count == str(PACK_1_COUNT):
            return PACK_1_PRICE
        if count == str(PACK_2_COUNT):
            return PACK_2_PRICE
        if count == str(PACK_3_COUNT):
            return PACK_3_PRICE
        if count == str(TARIFF_START_COUNT):
            return TARIFF_START_PRICE
        if count == str(TARIFF_PRO_COUNT):
            return TARIFF_PRO_PRICE
    if item_type.startswith("vip:"):
        return TARIFF_UNLIM_PRICE
    return None


async def yookassa_webhook(request: web.Request):
    if not _ip_allowed(request):
        logger.warning("ЮKassa webhook отклонён по IP: %s", request.remote)
        return web.Response(status=403, text="forbidden")

    try:
        data = await request.json()
        event_type = data.get("event")
        obj = data.get("object", {}) or {}
        payment_id = obj.get("id")
        if not payment_id:
            return web.Response(status=400, text="bad request")

        if event_type == "payment.canceled":
            with db() as conn:
                conn.execute(
                    "UPDATE payments SET status = 'canceled' WHERE payment_id = ? AND status = 'pending'",
                    (payment_id,),
                )
            return web.Response(text="OK")

        if event_type != "payment.succeeded":
            return web.Response(text="OK")

        # 1. Тело вебхука подделывается тривиально — проверяем платёж в API.
        verified = await verify_yookassa_payment(payment_id)
        if not verified or verified.get("status") != "succeeded":
            logger.warning("ЮKassa: платёж %s не подтверждён API", payment_id)
            return web.Response(status=400, text="invalid payment")

        meta = verified.get("metadata", {}) or {}
        user_id = int(meta.get("user_id", 0) or 0)
        item_type = meta.get("item_type", "") or ""

        expected = _expected_amount(item_type)
        paid_value = str((verified.get("amount") or {}).get("value", ""))
        try:
            paid_amount = int(float(paid_value))
        except ValueError:
            paid_amount = -1

        if user_id <= 0 or expected is None or paid_amount != expected:
            logger.error(
                "ЮKassa: несовпадение данных платежа %s (item=%s, paid=%s, expected=%s, user=%s)",
                payment_id, item_type, paid_amount, expected, user_id,
            )
            return web.Response(status=400, text="mismatch")

        # 2. Идемпотентность: ЮKassa ретраит вебхуки. Право на активацию даёт
        #    только первый переход pending -> succeeded.
        with db() as conn:
            cur = conn.execute(
                "UPDATE payments SET status = 'succeeded' "
                "WHERE payment_id = ? AND status != 'succeeded'", (payment_id,)
            )
            if cur.rowcount != 1:
                logger.info("ЮKassa: повторный вебхук по платежу %s проигнорирован", payment_id)
                return web.Response(text="OK")

            if item_type in ("basic", "premium", "express"):
                plan_days = TARIFF_UNLIM_DAYS if item_type == "express" else _plan_days()
                row = conn.execute("SELECT plan_until FROM users WHERE user_id = ?", (user_id,)).fetchone()
                base = datetime.now()
                if row and row["plan_until"]:
                    try:
                        base = max(base, datetime.fromisoformat(row["plan_until"]))
                    except ValueError:
                        pass
                until = (base + timedelta(days=plan_days)).isoformat()
                conn.execute(
                    "UPDATE users SET plan = ?, plan_until = ? WHERE user_id = ?",
                    (item_type, until, user_id),
                )
            elif item_type.startswith("mode:"):
                m_key = item_type.split(":", 1)[1]
                row = conn.execute("SELECT unlocked_modes FROM users WHERE user_id = ?", (user_id,)).fetchone()
                modes = json.loads(row["unlocked_modes"] or "[]") if row else []
                if m_key not in modes:
                    modes.append(m_key)
                conn.execute(
                    "UPDATE users SET unlocked_modes = ?, active_mode = ? WHERE user_id = ?",
                    (json.dumps(modes), m_key, user_id),
                )
            elif item_type.startswith("pack:"):
                # Куплен пакет запросов (не сгорают): начисляем пользователю.
                count = int(item_type.split(":", 1)[1] or 0)
                if count > 0:
                    conn.execute(
                        "UPDATE users SET paid_requests = paid_requests + ? WHERE user_id = ?",
                        (count, user_id),
                    )
            elif item_type.startswith("vip:"):
                # Куплен безлимит: продлеваем is_vip_until (30 дней по умолчанию).
                try:
                    days = int(item_type.split(":", 1)[1] or 0)
                except ValueError:
                    days = 0
                if days <= 0:
                    days = TARIFF_UNLIM_DAYS
                row = conn.execute(
                    "SELECT is_vip_until FROM users WHERE user_id = ?", (user_id,)
                ).fetchone()
                base = datetime.now()
                if row and row["is_vip_until"]:
                    try:
                        base = max(base, datetime.fromisoformat(row["is_vip_until"]))
                    except ValueError:
                        pass
                until = (base + timedelta(days=days)).isoformat()
                conn.execute(
                    "UPDATE users SET is_vip_until = ? WHERE user_id = ?", (until, user_id),
                )

        # Заявка об оплате уходит и в Google-таблицу (если она настроена).
        log_payment_sheet(payment_id, user_id, item_type, paid_amount, "succeeded")

        user = get_user_by_id(user_id)
        if user:
            try:
                await send_text(
                    delivery_target(user),
                    f"🎉 Благодарю за доверие! Оплата прошла успешно. Подписка или режим в **{BOT_NAME}** уже активированы! 🌸",
                    [build_main_menu_attachment(user_id)],
                )
            except Exception as send_err:  # noqa: BLE001
                logger.error("Не удалось уведомить пользователя %s об оплате: %s", user_id, send_err)

            # Уведомление владельцу о новой покупке (имя + @ник, без числового ID).
            if ADMIN_ID and get_bool_setting("flag_notify_payment", True):
                try:
                    await notify_admin_purchase(user_id, item_type, paid_amount)
                except Exception as notify_err:  # noqa: BLE001
                    logger.debug("Не удалось уведомить админа о покупке: %s", notify_err)

    except Exception as e:  # noqa: BLE001
        logger.error("Ошибка webhook ЮKassa: %s", e)
        return web.Response(status=500, text="error")

    return web.Response(text="OK")


async def success_page(request: web.Request):
    return web.Response(
        content_type="text/html",
        text=(
            "<!doctype html><html lang='ru'><meta charset='utf-8'>"
            "<title>Оплата</title>"
            "<body style='font-family:sans-serif;text-align:center;padding:60px'>"
            "<h1>✅ Спасибо!</h1><p>Оплата принята. Вернитесь в чат с ботом — "
            "подписка активируется автоматически.</p></body></html>"
        ),
    )


# === ЧАСТЬ 8: ЗАПУСК ===
BOT_COMMANDS = [
    BotCommand(name="start", description="Главное меню"),
    BotCommand(name="help", description="Помощь"),
    BotCommand(name="modes", description="Выбрать роль"),
    BotCommand(name="tariffs", description="Тарифы и оплата"),
    BotCommand(name="profile", description="Мой профиль"),
    BotCommand(name="clear", description="Очистить диалог"),
]


# Хук остановки: в maxapi 1.2.4 у Dispatcher нет on_shutdown(), поэтому
# остановка выполняется в finally функции main() и через app.on_cleanup.
async def main():
    logger.info("=== ЗАПУСК ВЕРСИИ NEUROBOT-AI v3 ===")
    init_db()
    seed_default_settings()
    logger.info("БД инициализирована: %s", DB_PATH)

    if not YOOKASSA_IP_ALLOWLIST:
        logger.warning(
            "YOOKASSA_IP_ALLOWLIST не задан: IP-фильтр вебхука отключён. "
            "Добавьте сети ЮKassa для продакшена."
        )

    app = web.Application()
    app.router.add_post("/yookassa/webhook", yookassa_webhook)
    app.router.add_get("/success", success_page)

    if USE_WEBHOOK:
        if not WEBHOOK_URL:
            raise SystemExit("USE_WEBHOOK=1, но WEBHOOK_URL не задан")
        # Ссылки на on_startup/on_cleanup хранит само приложение, объект живёт
        # вместе с ним; отдельная переменная не нужна.
        max_webhook = AiohttpMaxWebhook(dp=dp, bot=bot, secret=WEBHOOK_SECRET)
        app.on_startup.append(max_webhook.on_startup)
        app.on_cleanup.append(max_webhook.on_cleanup)
        max_webhook.setup(app, path=WEBHOOK_PATH)
        logger.info("Режим MAX: webhook %s", WEBHOOK_URL)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", WEB_PORT)
    await site.start()

    watcher_task = asyncio.create_task(background_trial_watcher())
    reminder_task = asyncio.create_task(background_reminder_watcher())
    nurture_task = asyncio.create_task(background_nurture_birthday_worker())
    # Прогрев токена приветственного видео в фоне: к моменту первого /start
    # ролик уже загружен и кэширован, старт сработает мгновенно.
    _spawn(_upload_welcome_video_background() if welcome_video_path() else None)

    try:
        # set_commands принимает *commands, а не список.
        await bot.set_commands(*BOT_COMMANDS)
    except Exception as e:  # noqa: BLE001
        logger.warning("Не удалось зарегистрировать команды бота: %s", e)

    logger.info("%s от %s запущен! Веб-сервер на порту %s", BOT_NAME, DEVELOPER_NAME, WEB_PORT)

    try:
        if USE_WEBHOOK:
            await bot.subscribe_webhook(url=WEBHOOK_URL, secret=WEBHOOK_SECRET)
            logger.info("Подписка на MAX webhook оформлена")
            # События приходят в aiohttp-приложение; здесь только держим процесс.
            # Остановка — Ctrl+C/отмена задачи: тогда сработает finally ниже,
            # runner.cleanup() вызовет on_cleanup, а тот dp.shutdown().
            await _shutdown_event.wait()
        else:
            logger.warning(
                "Long polling: включён. Перед стартом удаляю старый webhook, "
                "чтобы события не дублировались по двум каналам (webhook+longpoll)."
            )
            # При long polling обязательно снимаем старую подписку на webhook,
            # иначе MAX шлёт события и в вебхук, и в polling → тройные ответы.
            try:
                await bot.delete_webhook()
                logger.info("Старый webhook удалён перед запуском long polling")
            except Exception as exc:  # noqa: BLE001
                logger.warning("Не удалось удалить старый webhook: %s", exc)
            await dp.start_polling(bot)
    finally:
        _shutdown_event.set()
        watcher_task.cancel()
        reminder_task.cancel()
        nurture_task.cancel()
        try:
            await watcher_task
        except asyncio.CancelledError:
            pass
        try:
            await reminder_task
        except asyncio.CancelledError:
            pass
        try:
            await nurture_task
        except asyncio.CancelledError:
            pass
        await runner.cleanup()
        await bot.close_session()


if __name__ == "__main__":
    asyncio.run(main())
