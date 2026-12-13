import asyncio
import html
import json
import logging
import os
import re
import shutil
import sys
import threading
import time
import unicodedata
from datetime import datetime
from pathlib import Path

import phonenumbers
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramAPIError, TelegramBadRequest, TelegramForbiddenError,
    TelegramNetworkError, TelegramRetryAfter,
)
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery, ErrorEvent, InlineKeyboardButton, InlineKeyboardMarkup,
    KeyboardButton, Message, ReplyKeyboardMarkup, ReplyKeyboardRemove,
)
from aiogram.types.input_file import FSInputFile

try:  # на Windows модуля нет — блокировка экземпляра там отключена
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
try:
    ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
except ValueError:
    ADMIN_ID = 0
    _ADMIN_ID_INVALID = True
else:
    _ADMIN_ID_INVALID = False

# Дополнительные админы (Telegram ID, не секрет). Основной админ по-прежнему задаётся переменной ADMIN_ID.
EXTRA_ADMIN_IDS = (1545303154,)

def admin_ids() -> list[int]:
    """Все админы: ADMIN_ID из окружения плюс дополнительные, без повторов."""
    ids: list[int] = []
    for i in (ADMIN_ID, *EXTRA_ADMIN_IDS):
        if i and i not in ids:
            ids.append(i)
    return ids

BASE_DIR = Path(__file__).resolve().parent
IMAGES_DIR = BASE_DIR / "images"
# Заказы лежат на Railway Volume, если он подключён (Railway задаёт RAILWAY_VOLUME_MOUNT_PATH),
# иначе — рядом с bot.py (временный диск: теряется при каждом деплое).
DATA_DIR = Path(os.getenv("DATA_DIR") or os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or BASE_DIR)
ORDERS_FILE = DATA_DIR / "orders.json"
LEGACY_ORDERS_FILE = BASE_DIR / "orders.json"
HAS_PERSISTENT_STORAGE = DATA_DIR != BASE_DIR

TOKEN_RE = re.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}")

class RedactingFormatter(logging.Formatter):
    """Вырезает токен бота и ADMIN_ID из любых строк лога, включая трейсбеки."""
    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        text = TOKEN_RE.sub("[token]", text)
        if BOT_TOKEN:
            text = text.replace(BOT_TOKEN, "[token]")
        for admin in admin_ids():
            if len(str(admin)) >= 6:
                text = text.replace(str(admin), "[admin]")
        return text

_handler = logging.StreamHandler()
_handler.setFormatter(RedactingFormatter("%(asctime)s | %(levelname)s | %(message)s"))
logging.basicConfig(level=logging.INFO, handlers=[_handler], force=True)
log = logging.getLogger("fatpeople")

CUSTOM_EMOJI: dict[str, str] = {}

def ce(key: str, fallback: str = "") -> str:
    eid = CUSTOM_EMOJI.get(key)
    return f'<tg-emoji emoji-id="{eid}">{fallback or "▪"}</tg-emoji>' if eid else fallback

# Пути к фотографиям. Файлы лежат в папке images рядом с bot.py.
PRODUCTS = {
    "t1": {"name": "Футболка «Фк Трудяги»", "price": 1500, "type": "tshirt", "photo": "gray_skull.jpg"},
    "t2": {"name": "Футболка «пацифизм» зелёная", "price": 1500, "type": "tshirt", "photo": "green_peace.jpg"},
    "t3": {"name": "Футболка «пацифизм» серая", "price": 1500, "type": "tshirt", "photo": "gray_peace.jpg"},
    "t4": {"name": "Футболка «мзифицап»", "price": 1500, "type": "tshirt", "photo": "dark_green_peace.jpg"},
    "t5": {"name": "Футболка «трудяга»", "price": 1500, "type": "tshirt", "photo": "purple_trudyaga.jpg"},
    "h1": {"name": "Шапка «пацифизм»", "price": 1250, "type": "hat", "photo": "hat.jpg"},
}
# Объявления на Авито (если у товара нет объявления — только через Ozon)
AVITO_LINKS = {
    "t1": "https://www.avito.ru/sankt-peterburg/odezhda_obuv_aksessuary/futbolka_fk_trudyagi_8309633563",
    "h1": "https://www.avito.ru/sankt-peterburg/sport_i_otdyh/shapka_pravilnoe_pitanie_8496695082",
}
SIZE_LABEL = "ONE SIZE"  # шапка
# Размерная сетка футболок: размер -> (ширина, длина), см
TSHIRT_SIZES = {
    "S": ("S (48)", "48–50", "67–71"),
    "M": ("M (50)", "50–52", "70–73"),
    "L": ("L (52)", "52–54", "72–75"),
    "XL": ("XL (54)", "54–56", "74–77"),
    "2XL": ("2XL (56)", "56–58", "76–80"),
}

def sizes_for(pid: str) -> list[str]:
    return list(TSHIRT_SIZES) if PRODUCTS[pid]["type"] == "tshirt" else [SIZE_LABEL]

CROP_MARK = "c"       # суффикс ключа: футболка кроп (укороченная)
CROP_LABEL = "кроп"

def item_key(pid: str, size: str, crop: bool = False) -> str:
    """Ключ позиции в корзине: у шапки просто id, у футболки id:размер или id:размер:c (кроп)."""
    base = pid if size == SIZE_LABEL else f"{pid}:{size}"
    return f"{base}:{CROP_MARK}" if crop else base

def parse_key(key) -> tuple[str, str, bool] | None:
    """(id, размер, кроп) для верного ключа корзины, иначе None."""
    if not isinstance(key, str):
        return None
    parts = key.split(":")
    if not valid_pid(parts[0]) or len(parts) > 3:
        return None
    pid = parts[0]
    if len(parts) == 1:
        return (pid, SIZE_LABEL, False) if sizes_for(pid) == [SIZE_LABEL] else None
    size = parts[1]
    if size not in sizes_for(pid) or size == SIZE_LABEL:
        return None
    if len(parts) == 3:
        return (pid, size, True) if parts[2] == CROP_MARK else None
    return (pid, size, False)

def size_label(item: dict) -> str:
    """Размер для показа: «XL» или «XL, кроп»."""
    return f"{item['size']}, {CROP_LABEL}" if item.get("crop") else item["size"]

def size_chart_text() -> str:
    rows = ["Размер   Ширина  Длина (см)"]
    for label, w, l in TSHIRT_SIZES.values():
        rows.append(f"{label:<9}{w:<8}{l}")
    return "\n".join(rows)
MAX_QTY = 20
MAX_COMMENT = 500
PID_RE = re.compile(r"^[a-z][0-9]{1,3}$")
CARTS: dict[int, dict] = {}
PROCESSING: set[int] = set()  # пользователи, чей заказ сейчас оформляется

class StorageError(Exception):
    """Файл заказов нельзя прочитать или записать. Заказы при этом не перезаписываются."""

_ORDERS_LOCK = threading.Lock()

def _read_orders_unlocked() -> list:
    if not ORDERS_FILE.exists():
        return []
    try:
        with ORDERS_FILE.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        # Битый файл не затираем: сохраняем копию и отказываем в записи, пока его не починят.
        try:
            shutil.copy2(ORDERS_FILE, ORDERS_FILE.with_name(f"orders.corrupt-{int(time.time())}.json"))
        except OSError:
            pass
        raise StorageError("orders.json не читается") from e
    if not isinstance(data, list):
        raise StorageError("orders.json имеет неверный формат")
    return data

def _write_orders_unlocked(orders: list) -> None:
    """Атомарная запись: временный файл, fsync, затем замена. Прошлая версия остаётся в orders.json.bak."""
    tmp = ORDERS_FILE.with_name(ORDERS_FILE.name + ".tmp")
    try:
        ORDERS_FILE.parent.mkdir(parents=True, exist_ok=True)
        if ORDERS_FILE.exists():
            shutil.copy2(ORDERS_FILE, ORDERS_FILE.with_name(ORDERS_FILE.name + ".bak"))
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(orders, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, ORDERS_FILE)
    except OSError as e:
        raise StorageError("не удалось записать orders.json") from e

def load_orders() -> list:
    with _ORDERS_LOCK:
        return _read_orders_unlocked()

def add_order(fields: dict) -> dict:
    """Выдаёт следующий номер и сохраняет заказ одной операцией под блокировкой."""
    with _ORDERS_LOCK:
        orders = _read_orders_unlocked()
        numbers = [int(o["id"]) for o in orders if str(o.get("id", "")).isdigit()]
        order = {"id": f"{max(numbers, default=0) + 1:04d}", **fields}
        orders.append(order)
        _write_orders_unlocked(orders)
        return order

def update_order(order_id: str, **changes) -> None:
    with _ORDERS_LOCK:
        orders = _read_orders_unlocked()
        for o in orders:
            if o.get("id") == order_id:
                o.update(changes)
                _write_orders_unlocked(orders)
                return

def migrate_legacy_orders() -> None:
    """Если подключён том, а старые заказы остались рядом с bot.py — копируем их. Ничего не перезаписываем."""
    if HAS_PERSISTENT_STORAGE and LEGACY_ORDERS_FILE.exists() and not ORDERS_FILE.exists():
        try:
            ORDERS_FILE.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(LEGACY_ORDERS_FILE, ORDERS_FILE)
            log.info("Старые заказы скопированы на постоянный том")
        except OSError:
            log.exception("Не удалось скопировать старые заказы на том")

_instance_lock_file = None

def acquire_instance_lock(timeout: int = 60) -> None:
    """Не даёт запустить второй polling-процесс с тем же хранилищем."""
    global _instance_lock_file
    if fcntl is None:
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    f = open(DATA_DIR / ".bot.lock", "a+")
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _instance_lock_file = f
            return
        except OSError:
            if time.monotonic() > deadline:
                raise SystemExit("Уже запущен другой экземпляр бота с этим хранилищем.")
            time.sleep(2)

def validate_catalog() -> None:
    for pid, p in PRODUCTS.items():
        if not PID_RE.match(pid):
            raise SystemExit(f"Неверный ID товара: {pid!r}")
        if not isinstance(p.get("price"), int) or isinstance(p["price"], bool) or p["price"] <= 0:
            raise SystemExit(f"Неверная цена у товара {pid}")
        if not (IMAGES_DIR / p["photo"]).is_file():
            log.error("Не найдена фотография товара %s: images/%s", pid, p["photo"])

def get_cart(user_id: int) -> dict:
    return CARTS.setdefault(user_id, {})

def valid_pid(pid) -> bool:
    return isinstance(pid, str) and bool(PID_RE.match(pid)) and pid in PRODUCTS

def cart_total(cart: dict) -> int:
    return sum(PRODUCTS[i["id"]]["price"] * i["qty"] for i in cart.values())

def add_to_cart(user_id: int, pid: str, size: str | None = None, crop: bool = False) -> bool:
    """Добавляет одну штуку. False, если товар или размер неверные, либо достигнут лимит."""
    if not valid_pid(pid):
        return False
    size = size or (SIZE_LABEL if sizes_for(pid) == [SIZE_LABEL] else None)
    if size is None or size not in sizes_for(pid):
        return False
    crop = bool(crop) and PRODUCTS[pid]["type"] == "tshirt"
    key = item_key(pid, size, crop)
    cart = get_cart(user_id)
    item = cart.get(key)
    if item is None:
        cart[key] = {"id": pid, "size": size, "crop": crop, "qty": 1}
        return True
    if item["qty"] >= MAX_QTY:
        return False
    item["qty"] += 1
    return True

def change_qty(user_id: int, key: str, delta: int) -> bool:
    """Меняет количество на delta (с учётом лимитов). False, если изменение невозможно."""
    cart = get_cart(user_id)
    if parse_key(key) is None or key not in cart:
        return False
    new_qty = cart[key]["qty"] + delta
    if new_qty > MAX_QTY:
        return False
    if new_qty <= 0:
        del cart[key]
    else:
        cart[key]["qty"] = new_qty
    return True

def clean_cart(cart: dict) -> dict:
    """Собирает корзину заново, выбрасывая неверные позиции и ограничивая количество."""
    result = {}
    for item in cart.values():
        if not isinstance(item, dict):
            continue
        pid, qty = item.get("id"), item.get("qty")
        if not valid_pid(pid) or not isinstance(qty, int) or isinstance(qty, bool) or qty < 1:
            continue
        size = item.get("size")
        if size not in sizes_for(pid):
            if sizes_for(pid) != [SIZE_LABEL]:
                continue  # у футболки без верного размера позицию не оформляем
            size = SIZE_LABEL
        crop = item.get("crop") is True and PRODUCTS[pid]["type"] == "tshirt"
        key = item_key(pid, size, crop)
        qty = min(qty + result[key]["qty"], MAX_QTY) if key in result else min(qty, MAX_QTY)
        result[key] = {"id": pid, "size": size, "crop": crop, "qty": qty}
    return result

def render_cart(cart: dict) -> str:
    if not cart:
        return "Корзина пуста."
    lines = ["Корзина", ""]
    for item in cart.values():
        p = PRODUCTS[item["id"]]
        lines.append(f"{html.escape(p['name'])}, {size_label(item)} x{item['qty']} — {p['price'] * item['qty']} руб.")
    lines += ["", f"Итого: {cart_total(cart)} руб.", "Брелок в подарок — пока не закончатся."]
    return "\n".join(lines)

# ---------- Проверка данных заказа ----------
NAME_RE = re.compile(r"^[A-Za-zÀ-ÖØ-öø-ſА-Яа-яЁё]+(?:[ \-'’][A-Za-zÀ-ÖØ-öø-ſА-Яа-яЁё]+)*$")
PHONE_RE = re.compile(r"^\+?[\d\s()\-]+$")
PICKUP_WORDS = {"самовывоз", "pickup"}
PICKUP_LABEL = "Самовывоз"
CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
VOWELS = set("аеиоуыэюяaeiouy")
KEYBOARD_MASH = ("йцукенгшщзхъ", "фывапролджэ", "ячсмитьбю", "qwertyuiop", "asdfghjkl", "zxcvbnm")
PLACEHOLDER_NAMES = {"тест", "test", "имя", "name", "ыыы", "xxx", "нет", "аноним", "anonymous"}
# Основы грубой брани. Для кириллицы ищем внутри слова, для латиницы — только в начале слова.
PROFANITY_CYR = ("хуй", "хуе", "хуя", "хуи", "пизд", "бляд", "блят", "мудак", "мудил", "пидор", "пидар",
                 "пидр", "гандон", "залуп", "шлюх", "сучар", "долбоеб", "уебан", "уебок")
PROFANITY_EB = re.compile(
    r"^(?:за|вы|у|по|на|до|от|при|раз|рас|пере|под|об|с|про|из|ис|недо|не)?"
    r"еб(?:ан|ат|ал|уч|ну|ут|ёт|ет|ись|ыс)")
PROFANITY_START = ("сука", "сучка", "fuck", "shit", "bitch", "cunt", "asshole", "nigger", "faggot")

def _norm_word(w: str) -> str:
    """Нижний регистр, ё→е, у латинских букв убираем диакритику (Szczepański → szczepanski)."""
    out = []
    for ch in w.lower().replace("ё", "е"):
        if ord(ch) > 127 and ord(ch) < 0x250:
            ch = "".join(c for c in unicodedata.normalize("NFKD", ch) if not unicodedata.combining(c))
        out.append(ch)
    return "".join(out)

def has_profanity(text: str) -> bool:
    """Грубая брань по основам слов. Работает по словам, поэтому «небанальный» или «хлеб» не срабатывают."""
    words = re.findall(r"[^\W\d_]+", text)
    candidates = [_norm_word(w) for w in words]
    # «х у й» через пробелы: склеиваем серии одиночных букв
    run = ""
    for w in candidates + [""]:
        if len(w) == 1:
            run += w
        else:
            if len(run) >= 3:
                candidates.append(run)
            run = ""
    for w in candidates:
        if any(stem in w for stem in PROFANITY_CYR) or PROFANITY_EB.match(w) or w.startswith(PROFANITY_START):
            return True
    return False

def _word_flags(w: str) -> int:
    """Признаки слова, не похожего на имя. Каждый по отдельности встречается у настоящих имён."""
    flags = 0
    if re.search(r"[жшчщ][ыяю]", w):          # «жы», «шя»: так по-русски не пишут
        flags += 1
    if len(w) >= 5 and sum(c in VOWELS for c in w) / len(w) < 0.3:
        flags += 1                            # слишком мало гласных
    if re.search(r"(?:жж|шш|чч|щщ|цц|хх|йй)$", w):
        flags += 1                            # «…жж» на конце
    if re.search(r"^[ьъы]|[аеиоуыэюяё][ьъ]", w):
        flags += 1
    for cluster in re.findall(r"[бвгджзйклмнпрстфхцчшщ]{4,}", w):
        # «ск», «ств», «стн» и т. п. встречаются в настоящих фамилиях (Дзержинский, Мстиславский)
        rest = re.sub(r"вств|ств|стн|стл|здн|рдц|нтск|нск|ндск|ск|ст", "", cluster)
        if len(rest) >= 4 or (len(cluster) >= 5 and len(rest) >= 3):
            flags += 1                        # «шлбх»: четыре согласных подряд
            break
    return flags

def _name_problem(name: str) -> str | None:
    words = re.split(r"[ \-'’]", name)
    if has_profanity(name):
        return "profanity"
    for raw in words:
        w = _norm_word(raw)
        if re.search("[а-я]", w) and re.search("[a-z]", w):
            return "mixed"            # «Иvан»: кириллица и латиница в одном слове
        if re.search(r"(.)\1\1", w):
            return "gibberish"        # «аааа»
        if len(w) >= 4 and not VOWELS & set(w):
            return "gibberish"        # «Ктрнгк»
        if _word_flags(w) >= 2:
            return "gibberish"        # «шлюжыжж»: сразу несколько признаков
        for row in KEYBOARD_MASH:
            if any(w[i:i + 5] in row for i in range(len(w) - 4)):
                return "gibberish"    # «йцукен», «qwerty»
    if _norm_word(name) in PLACEHOLDER_NAMES or all(_norm_word(w) in PLACEHOLDER_NAMES for w in words):
        return "gibberish"
    return None

def validate_name(raw) -> tuple[str | None, str | None]:
    if not isinstance(raw, str):
        return None, "Имя нужно написать текстом (без стикеров, фото и голосовых). Напиши имя и фамилию ещё раз."
    name = re.sub(r"\s+", " ", raw).strip()
    if not 2 <= len(name) <= 60:
        return None, "Имя должно быть от 2 до 60 символов. Напиши имя и фамилию ещё раз."
    if len(name.split(" ")) < 2 or any(len(re.sub(r"[-'’]", "", w)) < 2 for w in name.split(" ")):
        return None, "Напиши имя и фамилию — два слова, например: Иван Петров."
    if not NAME_RE.match(name):
        return None, "В имени можно использовать только русские и латинские буквы, пробелы, дефисы и апостроф. Напиши ещё раз."
    problem = _name_problem(name)
    if problem == "profanity":
        return None, "Пожалуйста, напиши настоящее имя и фамилию без грубых слов."
    if problem:
        return None, "Не похоже на настоящее имя. Напиши имя и фамилию так, как они указаны в паспорте, например: Иван Петров."
    return name, None

PHONE_HINT = "Например: +7 912 345-67-89 или 8 912 345-67-89. Для другой страны начни с + и кода страны."

def validate_phone(raw, from_contact: bool = False) -> tuple[str | None, str | None]:
    """Возвращает номер в формате E.164 (+79123456789) или ошибку."""
    if not isinstance(raw, str):
        return None, f"Отправь номер текстом или кнопкой «Отправить мой номер». {PHONE_HINT}"
    text = raw.strip()
    digits = re.sub(r"\D", "", text)
    if not text or not PHONE_RE.match(text) or "+" in text[1:] or not 10 <= len(digits) <= 15:
        return None, f"Не получилось распознать номер. Используй только цифры, +, пробелы, скобки и дефисы. {PHONE_HINT}"
    try:
        if from_contact or text.startswith("+"):
            number = phonenumbers.parse("+" + digits, None)
        elif len(digits) == 11 and digits[0] in "78":
            number = phonenumbers.parse(digits, "RU")
        else:
            return None, f"Номер не из России нужно писать с + и кодом страны. {PHONE_HINT}"
    except phonenumbers.NumberParseException:
        return None, f"Не получилось распознать номер. {PHONE_HINT}"
    if not phonenumbers.is_valid_number(number) or (number.country_code == 7 and len(digits) != 11):
        return None, f"Номер не прошёл проверку формата (в России — ровно 11 цифр). {PHONE_HINT}"
    return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164), None

ADDRESS_SERVICE_WORDS = {
    "г", "город", "ул", "улица", "д", "дом", "кв", "квартира", "оф", "офис", "пр", "просп", "проспект",
    "пер", "переулок", "б", "бульвар", "наб", "набережная", "ш", "шоссе", "стр", "строение", "корп",
    "корпус", "к", "п", "пос", "пгт", "с", "обл", "область", "респ", "республика", "край", "район", "р",
    "мкр", "микрорайон", "пл", "площадь", "этаж", "эт", "подъезд", "под", "тел", "street", "st", "str",
    "ave", "avenue", "road", "rd", "apt", "apartment", "house", "building", "bldg", "unit", "city",
    "flat", "floor", "entrance",
}
NOT_HOUSE_PREFIX = {"кв", "квартира", "оф", "офис", "этаж", "эт", "подъезд", "под", "apt", "apartment",
                    "flat", "unit", "floor", "entrance", "тел"}

def validate_address(raw) -> tuple[str | None, str | None]:
    """Нужны населённый пункт, улица и номер дома. Самовывоз — только отдельным вариантом."""
    hint = "Напиши город, улицу и номер дома (квартиру — если есть). Например: Москва, Тверская, 7, кв. 10. Или нажми «Самовывоз»."
    if not isinstance(raw, str):
        return None, f"Адрес нужно написать текстом. {hint}"
    if CTRL_RE.search(raw):
        return None, f"В адресе есть недопустимые символы. {hint}"
    address = re.sub(r"\s+", " ", raw).strip()
    if address.lower().strip(" .!") in PICKUP_WORDS:
        return PICKUP_LABEL, None
    if not 5 <= len(address) <= 200:
        return None, f"Адрес должен быть от 5 до 200 символов. {hint}"
    lower = address.lower().replace("ё", "е")
    if re.search(r"(.)\1\1", lower):
        return None, f"Не похоже на адрес. {hint}"
    words = re.findall(r"[^\W\d_]+(?:[-'][^\W\d_]+)*", lower)
    place_words = {w for w in words if len(w) >= 2 and w not in ADDRESS_SERVICE_WORDS}
    if len(place_words) < 2:
        return None, f"В адресе должны быть и населённый пункт, и улица. {hint}"
    has_house = False
    for m in re.finditer(r"\d+[а-яa-z]?(?:/\d+)?", lower):
        prev = re.search(r"([^\W\d_]+)\.?\s*№?\s*$", lower[:m.start()])
        if not (prev and prev.group(1) in NOT_HOUSE_PREFIX):
            has_house = True
            break
    if not has_house:
        return None, f"В адресе не хватает номера дома. {hint}"
    return address, None

def validate_comment(raw) -> tuple[str | None, str | None]:
    if not isinstance(raw, str):
        return None, "Комментарий нужно написать текстом. Если нечего добавить — напиши «нет»."
    comment = raw.strip()
    if comment.lower() in {"нет", "-", "—", "no"}:
        return "", None
    if CTRL_RE.search(comment):
        return None, "В комментарии есть недопустимые символы. Напиши обычным текстом или «нет»."
    if len(comment) > MAX_COMMENT:
        return None, f"Комментарий слишком длинный ({len(comment)} из {MAX_COMMENT} символов). Сократи его или напиши «нет»."
    if has_profanity(comment):
        return None, "Пожалуйста, без грубых слов и оскорблений. Напиши комментарий ещё раз или «нет»."
    return comment, None

def validate_order_data(data: dict) -> tuple[dict | None, str | None]:
    """Повторная проверка всех полей перед сохранением. Возвращает (данные, название поля с ошибкой)."""
    clean = {}
    for field, fn in (("name", validate_name), ("phone", validate_phone),
                      ("address", validate_address), ("comment", validate_comment)):
        value, err = fn(data.get(field, "" if field == "comment" else None))
        if err:
            return None, field
        clean[field] = value
    return clean, None

def cart_fingerprint(cart: dict) -> str:
    return ",".join(f"{key}={cart[key]['qty']}" for key in sorted(cart))

def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Каталог", callback_data="catalog")],
        [InlineKeyboardButton(text="Корзина", callback_data="cart")],
        [InlineKeyboardButton(text="Доставка и оплата", callback_data="delivery")],
    ])

def catalog_kb() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"{p['name']} — {p['price']} руб.", callback_data=f"add:{pid}")]
        for pid, p in PRODUCTS.items()
    ]
    rows.append([InlineKeyboardButton(text="Корзина", callback_data="cart")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def product_kb(pid: str) -> InlineKeyboardMarkup:
    sizes = sizes_for(pid)
    if sizes == [SIZE_LABEL]:
        rows = [[InlineKeyboardButton(text="Добавить в корзину", callback_data=f"addp:{pid}")]]
    else:
        buttons = [InlineKeyboardButton(text=sz, callback_data=f"size:{pid}:{sz}") for sz in sizes]
        rows = [buttons[:3], buttons[3:]]
    rows.append([InlineKeyboardButton(text="Назад в каталог", callback_data="catalog")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def cart_kb(cart: dict) -> InlineKeyboardMarkup:
    rows = []
    for key, item in cart.items():
        p = PRODUCTS[item["id"]]
        label = p["name"]
        if len(label) > 24:
            label = label[:23] + "…"
        if item["size"] != SIZE_LABEL:
            label += f" {size_label(item)}"
        rows.append([
            InlineKeyboardButton(text="−", callback_data=f"dec:{key}"),
            InlineKeyboardButton(text=f"{label} x{item['qty']}", callback_data="noop"),
            InlineKeyboardButton(text="+", callback_data=f"inc:{key}"),
            InlineKeyboardButton(text="удалить", callback_data=f"del:{key}"),
        ])
    if cart:
        rows += [
            [InlineKeyboardButton(text="Оформить заказ", callback_data="checkout")],
            [InlineKeyboardButton(text="Очистить корзину", callback_data="clear")],
        ]
    rows.append([InlineKeyboardButton(text="Каталог", callback_data="catalog")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def phone_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="Отправить мой номер", request_contact=True)]],
        resize_keyboard=True, one_time_keyboard=True,
    )

async def send_product_photo(bot: Bot, chat_id: int, pid: str) -> None:
    product = PRODUCTS[pid]
    photo_path = IMAGES_DIR / product["photo"]
    if not photo_path.is_file():
        await bot.send_message(chat_id, f"Не найдена фотография: {product['photo']}")
        return
    if sizes_for(pid) == [SIZE_LABEL]:
        caption = html.escape(f"{product['name']}\n\nЦена: {product['price']} руб.\nРазмер: {SIZE_LABEL}")
    else:
        caption = (html.escape(f"{product['name']}\n\nЦена: {product['price']} руб.\nВыбери размер:") +
                   f"\n<pre>{html.escape(size_chart_text())}</pre>")
    await bot.send_photo(chat_id, FSInputFile(photo_path), caption=caption, reply_markup=product_kb(pid))

async def answer_cb(cb: CallbackQuery, text: str, **kwargs) -> None:
    """Отвечает пользователю в личку, даже если исходное сообщение недоступно."""
    await cb.bot.send_message(cb.from_user.id, text, **kwargs)

async def safe_edit(message: Message, text: str, kb: InlineKeyboardMarkup | None = None) -> None:
    try:
        await message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        pass

class OrderForm(StatesGroup):
    name = State()
    phone = State()
    address = State()
    comment = State()
    confirm = State()

router = Router()
router.message.filter(F.chat.type == "private")  # бот работает только в личных сообщениях

@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "ЖИРНЫЕ ЛЮДИ\nКОЛЛЕКЦИЯ «КОНЕЦ»\n\n"
        "Футболки — 1500 руб.\nШапка «пацифизм» — 1250 руб.\n\n"
        "К каждому заказу полагается брелок, пока они не закончатся.",
        reply_markup=main_menu_kb(),
    )

@router.message(Command("help"))
async def cmd_help(message: Message):
    await message.answer(
        "Команды:\n/start — открыть магазин\n/cart — корзина\n"
        "/cancel — отменить оформление\n/id — узнать Telegram ID",
        reply_markup=main_menu_kb(),
    )

@router.message(Command("id"))
async def cmd_id(message: Message):
    await message.answer(f"Твой ID: <code>{message.from_user.id}</code>")

@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Оформление отменено. Корзина сохранена.", reply_markup=main_menu_kb())

@router.message(Command("cart"))
async def cmd_cart(message: Message):
    cart = get_cart(message.from_user.id)
    await message.answer(render_cart(cart), reply_markup=cart_kb(cart))

@router.callback_query(F.data == "catalog")
async def show_catalog(cb: CallbackQuery):
    await answer_cb(cb, "КОЛЛЕКЦИЯ «КОНЕЦ»\n\nВыбери позицию:", reply_markup=catalog_kb())
    await cb.answer()

@router.callback_query(F.data == "delivery")
async def show_delivery(cb: CallbackQuery):
    await answer_cb(cb, 
        "Доставка и оплата\n\nДоставка по России — Ozon Доставкой, в пункт выдачи заказов (ПВЗ) Ozon.\n"
        "Самовывоз — укажи в комментарии к заказу.\n"
        "Оплата после подтверждения заказа, переводом на карту по номеру +7 911 174-67-74 — СТРОГО Озон Банк.\n"
        "Сроки: 1–3 дня на сборку плюс время доставки.\n\n"
        "Брелок в подарок — пока не закончатся.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="В каталог", callback_data="catalog")]
        ]),
    )
    await cb.answer()

@router.callback_query(F.data.startswith("add:"))
async def show_product(cb: CallbackQuery):
    pid = cb.data.split(":", 1)[1]
    if pid not in PRODUCTS:
        await cb.answer("Товар не найден", show_alert=True)
        return
    await send_product_photo(cb.bot, cb.from_user.id, pid)
    await cb.answer()

@router.callback_query(F.data.startswith("size:"))
async def choose_crop(cb: CallbackQuery):
    """После выбора размера футболки спрашиваем: кроп или обычная."""
    key = cb.data.split(":", 1)[1]
    parsed = parse_key(key)
    if parsed is None or parsed[1] == SIZE_LABEL or parsed[2]:
        await cb.answer("Товар или размер не найден. Открой карточку товара ещё раз.", show_alert=True)
        return
    pid, size, _ = parsed
    await answer_cb(
        cb,
        f"{html.escape(PRODUCTS[pid]['name'])}, размер {size}.\nКропнуть футболку (сделать укороченной) или оставить обычной?\nЕсли нужно точное значение длины — напишите его в комментарии к заказу.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Кропнуть", callback_data=f"addp:{pid}:{size}:{CROP_MARK}"),
             InlineKeyboardButton(text="Обычная", callback_data=f"addp:{pid}:{size}")],
            [InlineKeyboardButton(text="Назад в каталог", callback_data="catalog")],
        ]),
    )
    await cb.answer()

@router.callback_query(F.data.startswith("addp:"))
async def add_product(cb: CallbackQuery):
    key = cb.data.split(":", 1)[1]
    parsed = parse_key(key)
    if parsed is None:
        await cb.answer("Товар или размер не найден. Открой карточку товара ещё раз.", show_alert=True)
        return
    pid, size, crop = parsed
    if not add_to_cart(cb.from_user.id, pid, size, crop):
        await cb.answer(f"Максимум {MAX_QTY} шт. одного товара", show_alert=True)
        return
    cart = get_cart(cb.from_user.id)
    await answer_cb(cb, 
        f"{html.escape(PRODUCTS[pid]['name'])}, {size_label({'size': size, 'crop': crop})} — добавлено.\n\n{render_cart(cart)}",
        reply_markup=cart_kb(cart),
    )
    await cb.answer("Добавлено")

@router.callback_query(F.data == "cart")
async def show_cart(cb: CallbackQuery):
    cart = get_cart(cb.from_user.id)
    await answer_cb(cb, render_cart(cart), reply_markup=cart_kb(cart))
    await cb.answer()

@router.callback_query(F.data == "noop")
async def noop(cb: CallbackQuery):
    await cb.answer()

@router.callback_query(F.data.startswith("inc:"))
async def cart_inc(cb: CallbackQuery):
    cart = get_cart(cb.from_user.id)
    pid = cb.data.split(":", 1)[1]
    if not change_qty(cb.from_user.id, pid, +1):
        await cb.answer(f"Максимум {MAX_QTY} шт. одного товара", show_alert=True)
        return
    await answer_cb(cb, render_cart(cart), reply_markup=cart_kb(cart))
    await cb.answer()

@router.callback_query(F.data.startswith("dec:"))
async def cart_dec(cb: CallbackQuery):
    cart = get_cart(cb.from_user.id)
    pid = cb.data.split(":", 1)[1]
    if not change_qty(cb.from_user.id, pid, -1):
        await cb.answer("Этой позиции уже нет в корзине", show_alert=True)
        return
    await answer_cb(cb, render_cart(cart), reply_markup=cart_kb(cart))
    await cb.answer()

@router.callback_query(F.data.startswith("del:"))
async def cart_del(cb: CallbackQuery):
    cart = get_cart(cb.from_user.id)
    pid = cb.data.split(":", 1)[1]
    if parse_key(pid) is None or pid not in cart:
        await cb.answer("Этой позиции уже нет в корзине", show_alert=True)
        return
    del cart[pid]
    await answer_cb(cb, render_cart(cart), reply_markup=cart_kb(cart))
    await cb.answer("Удалено")

@router.callback_query(F.data == "clear")
async def cart_clear(cb: CallbackQuery):
    CARTS[cb.from_user.id] = {}
    await answer_cb(cb, "Корзина очищена.", reply_markup=cart_kb({}))
    await cb.answer("Готово")

@router.callback_query(F.data == "checkout")
async def checkout_choose(cb: CallbackQuery):
    CARTS[cb.from_user.id] = clean_cart(get_cart(cb.from_user.id))
    if not get_cart(cb.from_user.id):
        await cb.answer("Корзина пуста", show_alert=True)
        return
    await cb.answer()
    await answer_cb(cb, "Как оформим заказ?", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Через Ozon (оплата на Озон Банк)", callback_data="pay_ozon")],
        [InlineKeyboardButton(text="Через Авито", callback_data="pay_avito")],
        [InlineKeyboardButton(text="Назад в корзину", callback_data="cart")],
    ]))

@router.callback_query(F.data == "pay_avito")
async def checkout_avito(cb: CallbackQuery):
    cart = get_cart(cb.from_user.id)
    seen, rows, missing = set(), [], []
    for item in cart.values():
        pid = item["id"]
        if pid in seen:
            continue
        seen.add(pid)
        if pid in AVITO_LINKS:
            rows.append([InlineKeyboardButton(text=f"Авито: {PRODUCTS[pid]['name']}", url=AVITO_LINKS[pid])])
        else:
            missing.append(PRODUCTS[pid]["name"])
    text = "Оформите заказ на Авито по ссылкам ниже."
    if missing:
        text += "\n\nДля этих товаров объявления на Авито нет, их можно заказать через Ozon:\n" + "\n".join(missing)
        rows.append([InlineKeyboardButton(text="Оформить через Ozon", callback_data="pay_ozon")])
    rows.append([InlineKeyboardButton(text="Назад", callback_data="checkout")])
    await cb.answer()
    await answer_cb(cb, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

@router.callback_query(F.data == "pay_ozon")
async def checkout(cb: CallbackQuery, state: FSMContext):
    CARTS[cb.from_user.id] = clean_cart(get_cart(cb.from_user.id))
    if not get_cart(cb.from_user.id):
        await cb.answer("Корзина пуста", show_alert=True)
        return
    await cb.answer()
    await answer_cb(cb, FIELD_PROMPTS["name"])
    await state.update_data(review=False)
    await state.set_state(OrderForm.name)

@router.message(OrderForm.name)
async def form_name(message: Message, state: FSMContext):
    name, err = validate_name(message.text)
    if err:
        await message.answer(err)
        return
    await state.update_data(name=name)
    if await back_to_review(message.bot, message.from_user.id, state):
        return
    await ask(message.bot, message.from_user.id, state, "phone")

FIELDS = ("name", "phone", "address", "comment")
FIELD_LABELS = {"name": "Имя", "phone": "Телефон", "address": "Адрес", "comment": "Комментарий"}
FIELD_VALIDATORS = {"name": validate_name, "phone": validate_phone,
                    "address": validate_address, "comment": validate_comment}
FIELD_PROMPTS = {
    "name": "Как тебя зовут? Напиши имя и фамилию.",
    "phone": "Номер телефона для связи. Можно нажать кнопку или ввести вручную.",
    "address": ("Куда доставляем? Напиши город, улицу и номер дома (квартиру — если есть), "
                "например: Москва, Тверская, 7, кв. 10. При доставке Ozon напиши город и адрес ближайшего к тебе пункта выдачи (ПВЗ) Ozon. "
                "Если самовывоз — нажми кнопку «Самовывоз»."),
    "comment": "Комментарий к заказу: пожелания, удобное время. Если хотите, чтобы изделие было укороченным, напишите, насколько сильно, или точную длину изделия в сантиметрах. Если нечего добавить — напиши «нет».",
}

def field_markup(field: str):
    return {"phone": phone_kb, "address": address_kb}.get(field, ReplyKeyboardRemove)()

async def ask(bot: Bot, user_id: int, state: FSMContext, field: str, error: str | None = None) -> None:
    """Возвращает клиента к конкретному полю. Остальные введённые данные не трогаем."""
    await state.set_state(getattr(OrderForm, field))
    text = FIELD_PROMPTS[field] if error is None else f"{error}\n\n{FIELD_PROMPTS[field]}"
    await bot.send_message(user_id, text, reply_markup=field_markup(field))

async def back_to_review(bot: Bot, user_id: int, state: FSMContext) -> bool:
    """Если клиент исправляет поле после итога — проверяем всё и снова показываем итог."""
    data = await state.get_data()
    if not data.get("review"):
        return False
    clean, bad = validate_order_data(data)
    if clean is None:
        _, err = FIELD_VALIDATORS[bad](data.get(bad, "" if bad == "comment" else None))
        await ask(bot, user_id, state, bad, error=err)
        return True
    cart = clean_cart(get_cart(user_id))
    CARTS[user_id] = cart
    if not cart:
        await state.clear()
        await bot.send_message(user_id, "Корзина пуста.", reply_markup=main_menu_kb())
        return True
    await show_review(bot, user_id, state, clean, cart)
    return True

def address_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=PICKUP_LABEL)]], resize_keyboard=True, one_time_keyboard=True,
    )

@router.message(OrderForm.phone)
async def form_phone(message: Message, state: FSMContext):
    if message.contact:
        if message.contact.user_id not in (None, message.from_user.id):
            await message.answer("Это чужой контакт. Нажми «Отправить мой номер» или введи свой номер.", reply_markup=phone_kb())
            return
        phone, err = validate_phone(message.contact.phone_number, from_contact=True)
    else:
        phone, err = validate_phone(message.text)
    if err:
        await message.answer(err, reply_markup=phone_kb())
        return
    await state.update_data(phone=phone)
    if await back_to_review(message.bot, message.from_user.id, state):
        return
    await ask(message.bot, message.from_user.id, state, "address")

@router.message(OrderForm.address)
async def form_address(message: Message, state: FSMContext):
    address, err = validate_address(message.text)
    if err:
        await message.answer(err, reply_markup=address_kb())
        return
    await state.update_data(address=address)
    if await back_to_review(message.bot, message.from_user.id, state):
        return
    await ask(message.bot, message.from_user.id, state, "comment")

async def show_review(bot: Bot, user_id: int, state: FSMContext, data: dict, cart: dict) -> None:
    await state.update_data(cart_fp=cart_fingerprint(cart), review=True)
    await bot.send_message(
        user_id,
        build_order_text(data, cart) + "\n\nПроверь данные. Всё верно?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Подтвердить заказ", callback_data="confirm")],
            [InlineKeyboardButton(text=f"Изменить: {FIELD_LABELS[f].lower()}", callback_data=f"edit:{f}")
             for f in ("name", "phone")],
            [InlineKeyboardButton(text=f"Изменить: {FIELD_LABELS[f].lower()}", callback_data=f"edit:{f}")
             for f in ("address", "comment")],
            [InlineKeyboardButton(text="Отменить", callback_data="cancel_order")],
        ]),
    )
    await state.set_state(OrderForm.confirm)

@router.message(OrderForm.comment)
async def form_comment(message: Message, state: FSMContext):
    comment, err = validate_comment(message.text)
    if err:
        await message.answer(err)
        return
    await state.update_data(comment=comment)
    await state.update_data(review=True)
    if not await back_to_review(message.bot, message.from_user.id, state):
        await state.clear()

@router.callback_query(F.data == "cancel_order")
async def cancel_order(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await answer_cb(cb, "Оформление отменено. Корзина сохранена.", reply_markup=main_menu_kb())
    await cb.answer()

ADMIN_RETRY_DELAYS = (1, 3, 10)

def format_order(lines: list[str], total: int, data: dict) -> str:
    return "\n".join([
        "Заказ", "", *lines,
        "", f"Итого: {total} руб.", "Брелок в подарок", "",
        f"Имя: {html.escape(str(data.get('name', '')))}",
        f"Телефон: {html.escape(str(data.get('phone', '')))}",
        f"Адрес: {html.escape(str(data.get('address', '')))}",
        f"Комментарий: {html.escape(str(data.get('comment') or '—'))}",
    ])

def build_order_text(data: dict, cart: dict) -> str:
    """Текст заказа из корзины. Цены берутся только из каталога."""
    lines = [
        f"{html.escape(PRODUCTS[i['id']]['name'])}, размер: {size_label(i)}, {i['qty']} шт. — "
        f"{PRODUCTS[i['id']]['price'] * i['qty']} руб."
        for i in cart.values()
    ]
    return format_order(lines, cart_total(cart), data)

def build_saved_order_text(order: dict) -> str:
    lines = [
        f"{html.escape(str(i['name']))}, размер: {i.get('size') or SIZE_LABEL}, {i['qty']} шт. — {i['price'] * i['qty']} руб."
        for i in order["items"]
    ]
    return format_order(lines, order["total"], order)

async def _send_to_admin(bot: Bot, admin: int, text: str, order_id) -> bool:
    """Отправляет текст одному админу с повторами. True только при успешной доставке."""
    for attempt, delay in enumerate((0, *ADMIN_RETRY_DELAYS)):
        if delay:
            await asyncio.sleep(delay)
        try:
            await bot.send_message(admin, text)
        except TelegramRetryAfter as e:
            await asyncio.sleep(min(e.retry_after, 30))
        except TelegramForbiddenError:
            log.error("Админ не получает сообщения: нужно открыть бота и нажать /start. Заказ #%s сохранён.", order_id)
            return False
        except (TelegramNetworkError, asyncio.TimeoutError):
            log.warning("Сеть недоступна при отправке заказа #%s админу (попытка %s)", order_id, attempt + 1)
        except TelegramAPIError as e:
            log.error("Telegram отклонил уведомление о заказе #%s: %s", order_id, type(e).__name__)
            return False
        else:
            return True
    log.error("Заказ #%s сохранён, но админу не доставлен; повторю позже", order_id)
    return False

async def notify_admin(bot: Bot, order: dict) -> bool:
    """Отправляет заказ всем админам. Каждому — один раз: уже получившие запоминаются в notified_to.
    Заказ помечается доставленным, только когда его получили все."""
    admins = admin_ids()
    if not admins:
        return False
    text = (f"Новый заказ #{order['id']}\n\n{build_saved_order_text(order)}\n\n"
            f"@{html.escape(order.get('username') or '—')}, ID {order['user_id']}")
    done = [a for a in order.get("notified_to", []) if a in admins]
    for admin in admins:
        if admin not in done and await _send_to_admin(bot, admin, text, order["id"]):
            done.append(admin)
    all_done = len(done) == len(admins)
    try:
        update_order(order["id"], notified_to=done, admin_notified=all_done)
    except StorageError:
        log.exception("Не удалось пометить заказ #%s как доставленный админу", order["id"])
    return all_done

async def retry_pending_notifications(bot: Bot) -> None:
    """Раз в минуту досылает админу заказы, которые не удалось доставить (в том числе после рестарта)."""
    while True:
        try:
            if admin_ids():
                for order in load_orders():
                    if order.get("admin_notified") is False:
                        await notify_admin(bot, order)
        except StorageError:
            log.exception("Не удалось прочитать заказы для повторной отправки")
        except Exception:
            log.exception("Ошибка при повторной отправке уведомлений")
        await asyncio.sleep(60)

@router.callback_query(OrderForm.confirm, F.data.startswith("edit:"))
async def edit_field(cb: CallbackQuery, state: FSMContext):
    field = cb.data.split(":", 1)[1]
    if field not in FIELDS:
        await cb.answer("Эта кнопка устарела", show_alert=True)
        return
    await cb.answer()
    await ask(cb.bot, cb.from_user.id, state, field)

@router.callback_query(OrderForm.confirm, F.data == "confirm")
async def confirm_order(cb: CallbackQuery, state: FSMContext):
    uid = cb.from_user.id
    if uid in PROCESSING:  # повторное нажатие, пока заказ уже оформляется
        await cb.answer()
        return
    PROCESSING.add(uid)
    try:
        data = await state.get_data()
        clean, bad_field = validate_order_data(data)
        if clean is None:
            await cb.answer("Данные не прошли проверку", show_alert=True)
            _, err = FIELD_VALIDATORS[bad_field](data.get(bad_field, "" if bad_field == "comment" else None))
            await ask(cb.bot, uid, state, bad_field, error=f"Поле «{FIELD_LABELS[bad_field]}» не прошло проверку. {err}")
            return
        cart = clean_cart(get_cart(uid))
        CARTS[uid] = cart
        if not cart:
            await cb.answer("Корзина пуста", show_alert=True)
            await state.clear()
            return
        if data.get("cart_fp") != cart_fingerprint(cart):
            # корзину изменили после показа итога — заказ не оформляем, показываем актуальный
            await cb.answer("Корзина изменилась. Проверь заказ ещё раз.", show_alert=True)
            await show_review(cb.bot, uid, state, clean, cart)
            return
        try:
            order = add_order({
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "user_id": uid,
                "username": cb.from_user.username,
                "items": [
                    {"id": i["id"], "name": PRODUCTS[i["id"]]["name"], "size": size_label(i), "crop": i["crop"],
                     "qty": i["qty"], "price": PRODUCTS[i["id"]]["price"]}
                    for i in cart.values()
                ],
                "total": cart_total(cart),
                **clean,
                "gift": "брелок",
                **({"admin_notified": False} if admin_ids() else {}),
            })
        except StorageError:
            log.exception("Не удалось сохранить заказ")
            await cb.answer("Не удалось сохранить заказ", show_alert=True)
            await answer_cb(cb, "Не получилось сохранить заказ. Корзина осталась на месте — попробуй подтвердить ещё раз через минуту.")
            for admin in admin_ids():
                try:
                    await cb.bot.send_message(admin, "Внимание: бот не смог сохранить заказ (ошибка хранилища). Проверь логи.")
                except TelegramAPIError:
                    pass
            return
        CARTS[uid] = {}
        await state.clear()
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except (TelegramBadRequest, AttributeError):
            pass
        await answer_cb(
            cb,
            f"Заказ #{order['id']} принят.\n\nНапишем сюда для подтверждения. Оплата переводом по номеру +7 911 174-67-74 — СТРОГО Озон Банк. Брелок зарезервирован.\nСпасибо.",
            reply_markup=main_menu_kb(),
        )
        await cb.answer("Заказ оформлен")
        await notify_admin(cb.bot, order)
    finally:
        PROCESSING.discard(uid)

def is_admin(message: Message) -> bool:
    return message.from_user is not None and message.from_user.id in admin_ids() \
        and message.chat.type == "private"

@router.message(Command("orders"))
async def admin_orders(message: Message):
    if not is_admin(message):
        return  # обычным пользователям бот не отвечает и ничего не раскрывает
    try:
        orders = load_orders()
    except StorageError:
        log.exception("Не удалось прочитать заказы")
        await message.answer("Не удалось прочитать файл заказов. Он не изменён, подробности в логах.")
        return
    if not orders:
        await message.answer("Заказов пока нет.")
        return
    last = orders[-10:]
    parts = [f"Последние {len(last)} из {len(orders)} заказов"]
    for order in reversed(last):
        flag = " (не доставлен админу)" if order.get("admin_notified") is False else ""
        parts.append(
            f"\n#{html.escape(str(order.get('id', '?')))} · {html.escape(str(order.get('created_at', ''))[:16].replace('T', ' '))} · "
            f"{html.escape(str(order.get('total', '')))} руб.{flag}\n"
            f"{html.escape(str(order.get('name', '')))} · {html.escape(str(order.get('phone', '')))}\n"
            f"@{html.escape(order.get('username') or '—')}"
        )
    await message.answer("\n".join(parts))

@router.callback_query()
async def unknown_callback(cb: CallbackQuery):
    await cb.answer("Эта кнопка устарела. Открой /start", show_alert=True)

@router.errors()
async def on_error(event: ErrorEvent, bot: Bot):
    exc = event.exception
    if isinstance(exc, TelegramBadRequest) and any(
            t in str(exc) for t in ("query is too old", "message is not modified", "query ID is invalid")):
        return True
    if isinstance(exc, TelegramForbiddenError):
        log.info("Пользователь заблокировал бота")
        return True
    log.error("Ошибка в обработчике: %s", type(exc).__name__, exc_info=(type(exc), exc, exc.__traceback__))
    update = event.update
    chat_id = None
    if update.message and update.message.from_user:
        chat_id = update.message.from_user.id
    elif update.callback_query:
        chat_id = update.callback_query.from_user.id
    if chat_id:
        try:
            await bot.send_message(chat_id, "Что-то пошло не так. Попробуй ещё раз или открой /start.")
        except Exception:
            pass
    return True

async def start_bot_with_retry(bot: Bot) -> None:
    for attempt in range(1, 6):
        try:
            await bot.delete_webhook(drop_pending_updates=True)
            return
        except (TelegramNetworkError, asyncio.TimeoutError):
            log.warning("Нет связи с Telegram при запуске (попытка %s из 5)", attempt)
            await asyncio.sleep(min(2 ** attempt, 20))
    raise SystemExit("Не удалось связаться с Telegram при запуске.")

async def main():
    if not BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN. Укажи токен в переменной окружения.")
    if _ADMIN_ID_INVALID:
        raise SystemExit("ADMIN_ID должен быть числом (Telegram ID).")
    if not ADMIN_ID:
        log.warning("ADMIN_ID не задан — заказы сохраняются, но админу уведомления не приходят")
    if not HAS_PERSISTENT_STORAGE:
        log.warning("Постоянный том не подключён: заказы хранятся на временном диске и пропадут при деплое")
    validate_catalog()
    acquire_instance_lock()
    migrate_legacy_orders()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    retry_task = None
    try:
        await start_bot_with_retry(bot)
        retry_task = asyncio.create_task(retry_pending_notifications(bot))
        log.info("Бот запущен")
        await dp.start_polling(bot)
    finally:
        if retry_task:
            retry_task.cancel()
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())

