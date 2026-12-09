import asyncio
import html
import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
    KeyboardButton, Message, ReplyKeyboardMarkup, ReplyKeyboardRemove,
)
from aiogram.types.input_file import FSInputFile

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)

BASE_DIR = Path(__file__).resolve().parent
IMAGES_DIR = BASE_DIR / "images"
ORDERS_FILE = BASE_DIR / "orders.json"

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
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
SIZE_LABEL = "ONE SIZE"
MAX_QTY = 20
MAX_COMMENT = 500
PID_RE = re.compile(r"^[a-z][0-9]{1,3}$")
CARTS: dict[int, dict] = {}
PROCESSING: set[int] = set()  # пользователи, чей заказ сейчас оформляется

def load_orders() -> list:
    if not ORDERS_FILE.exists():
        return []
    try:
        with ORDERS_FILE.open("r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        log.exception("Не удалось прочитать orders.json")
        return []

def save_order(order: dict) -> None:
    orders = load_orders()
    orders.append(order)
    with ORDERS_FILE.open("w", encoding="utf-8") as f:
        json.dump(orders, f, ensure_ascii=False, indent=2)

def next_order_number() -> str:
    return f"{len(load_orders()) + 1:04d}"

def get_cart(user_id: int) -> dict:
    return CARTS.setdefault(user_id, {})

def valid_pid(pid) -> bool:
    return isinstance(pid, str) and bool(PID_RE.match(pid)) and pid in PRODUCTS

def cart_total(cart: dict) -> int:
    return sum(PRODUCTS[i["id"]]["price"] * i["qty"] for i in cart.values())

def add_to_cart(user_id: int, pid: str) -> bool:
    """Добавляет одну штуку. False, если товар неизвестен или достигнут лимит."""
    if not valid_pid(pid):
        return False
    cart = get_cart(user_id)
    item = cart.get(pid)
    if item is None:
        cart[pid] = {"id": pid, "size": SIZE_LABEL, "qty": 1}
        return True
    if item["qty"] >= MAX_QTY:
        return False
    item["qty"] += 1
    return True

def change_qty(user_id: int, pid: str, delta: int) -> bool:
    """Меняет количество на delta (с учётом лимитов). False, если изменение невозможно."""
    cart = get_cart(user_id)
    if not valid_pid(pid) or pid not in cart:
        return False
    new_qty = cart[pid]["qty"] + delta
    if new_qty > MAX_QTY:
        return False
    if new_qty <= 0:
        del cart[pid]
    else:
        cart[pid]["qty"] = new_qty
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
        result[pid] = {"id": pid, "size": SIZE_LABEL, "qty": min(qty, MAX_QTY)}
    return result

def render_cart(cart: dict) -> str:
    if not cart:
        return "Корзина пуста."
    lines = ["Корзина", ""]
    for item in cart.values():
        p = PRODUCTS[item["id"]]
        lines.append(f"{html.escape(p['name'])}, {SIZE_LABEL} x{item['qty']} — {p['price'] * item['qty']} руб.")
    lines += ["", f"Итого: {cart_total(cart)} руб.", "Брелок в подарок — пока не закончатся."]
    return "\n".join(lines)

# ---------- Проверка данных заказа ----------
NAME_RE = re.compile(r"^[^\W\d_]+(?:[ \-][^\W\d_]+)*$")
PHONE_RE = re.compile(r"^\+?[\d\s()\-]+$")
PICKUP_RE = re.compile(r"самовывоз|pickup", re.IGNORECASE)
CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

def validate_name(raw) -> tuple[str | None, str | None]:
    if not isinstance(raw, str):
        return None, "Имя нужно написать текстом (без стикеров, фото и голосовых). Напиши имя ещё раз."
    name = re.sub(r"\s+", " ", raw).strip()
    if not 2 <= len(name) <= 60:
        return None, "Имя должно быть от 2 до 60 символов. Напиши ещё раз."
    if not NAME_RE.match(name):
        return None, "В имени можно использовать только буквы, пробелы и дефисы. Напиши ещё раз."
    return name, None

def validate_phone(raw) -> tuple[str | None, str | None]:
    if not isinstance(raw, str):
        return None, "Отправь номер текстом или кнопкой «Отправить мой номер». Например: +7 900 000-00-00"
    phone = raw.strip()
    digits = re.sub(r"\D", "", phone)
    if not PHONE_RE.match(phone) or "+" in phone[1:] or not 10 <= len(digits) <= 15:
        return None, "Номер должен содержать от 10 до 15 цифр (можно + пробелы, скобки и дефисы). Например: +7 900 000-00-00"
    return phone, None

def validate_address(raw) -> tuple[str | None, str | None]:
    if not isinstance(raw, str):
        return None, "Адрес нужно написать текстом. Город, улица, дом — или «самовывоз»."
    address = re.sub(r"\s+", " ", CTRL_RE.sub("", raw)).strip()
    if PICKUP_RE.search(address) and len(address) <= 200:
        return address, None
    if not 5 <= len(address) <= 200:
        return None, "Адрес должен быть от 5 до 200 символов. Напиши город, улицу и дом — или «самовывоз»."
    alnum = re.sub(r"[\W_]", "", address)
    if (not re.search(r"[^\W\d_]", address)) or len(alnum) < 4 or len(set(alnum.lower())) < 3:
        return None, "Не похоже на адрес. Напиши город, улицу и дом — или «самовывоз»."
    return address, None

def validate_comment(raw) -> tuple[str | None, str | None]:
    if not isinstance(raw, str):
        return None, "Комментарий нужно написать текстом. Если нечего добавить — напиши «нет»."
    comment = CTRL_RE.sub("", raw).strip()
    if comment.lower() in {"нет", "-", "—", "no"}:
        comment = ""
    if len(comment) > MAX_COMMENT:
        return None, f"Комментарий слишком длинный ({len(comment)} из {MAX_COMMENT} символов). Сократи его."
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
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Добавить в корзину", callback_data=f"addp:{pid}")],
        [InlineKeyboardButton(text="Назад в каталог", callback_data="catalog")],
    ])

def cart_kb(cart: dict) -> InlineKeyboardMarkup:
    rows = []
    for key, item in cart.items():
        p = PRODUCTS[item["id"]]
        label = p["name"]
        if len(label) > 24:
            label = label[:23] + "…"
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
    caption = f"{product['name']}\n\nЦена: {product['price']} руб.\nРазмер: {SIZE_LABEL}"
    await bot.send_photo(chat_id, FSInputFile(photo_path), caption=html.escape(caption), reply_markup=product_kb(pid))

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
    await cb.message.answer("КОЛЛЕКЦИЯ «КОНЕЦ»\n\nВыбери позицию:", reply_markup=catalog_kb())
    await cb.answer()

@router.callback_query(F.data == "delivery")
async def show_delivery(cb: CallbackQuery):
    await cb.message.answer(
        "Доставка и оплата\n\nДоставка по России: Почта, СДЭК или курьер по договорённости.\n"
        "Самовывоз — укажи в комментарии к заказу.\n"
        "Оплата после подтверждения заказа, переводом на карту.\n"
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

@router.callback_query(F.data.startswith("addp:"))
async def add_product(cb: CallbackQuery):
    pid = cb.data.split(":", 1)[1]
    if not valid_pid(pid):
        await cb.answer("Товар не найден", show_alert=True)
        return
    if not add_to_cart(cb.from_user.id, pid):
        await cb.answer(f"Максимум {MAX_QTY} шт. одного товара", show_alert=True)
        return
    cart = get_cart(cb.from_user.id)
    await cb.message.answer(
        f"{html.escape(PRODUCTS[pid]['name'])}, {SIZE_LABEL} — добавлено.\n\n{render_cart(cart)}",
        reply_markup=cart_kb(cart),
    )
    await cb.answer("Добавлено")

@router.callback_query(F.data == "cart")
async def show_cart(cb: CallbackQuery):
    cart = get_cart(cb.from_user.id)
    await cb.message.answer(render_cart(cart), reply_markup=cart_kb(cart))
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
    await cb.message.answer(render_cart(cart), reply_markup=cart_kb(cart))
    await cb.answer()

@router.callback_query(F.data.startswith("dec:"))
async def cart_dec(cb: CallbackQuery):
    cart = get_cart(cb.from_user.id)
    pid = cb.data.split(":", 1)[1]
    if not change_qty(cb.from_user.id, pid, -1):
        await cb.answer("Этой позиции уже нет в корзине", show_alert=True)
        return
    await cb.message.answer(render_cart(cart), reply_markup=cart_kb(cart))
    await cb.answer()

@router.callback_query(F.data.startswith("del:"))
async def cart_del(cb: CallbackQuery):
    cart = get_cart(cb.from_user.id)
    pid = cb.data.split(":", 1)[1]
    if not valid_pid(pid) or pid not in cart:
        await cb.answer("Этой позиции уже нет в корзине", show_alert=True)
        return
    del cart[pid]
    await cb.message.answer(render_cart(cart), reply_markup=cart_kb(cart))
    await cb.answer("Удалено")

@router.callback_query(F.data == "clear")
async def cart_clear(cb: CallbackQuery):
    CARTS[cb.from_user.id] = {}
    await cb.message.answer("Корзина очищена.", reply_markup=cart_kb({}))
    await cb.answer("Готово")

@router.callback_query(F.data == "checkout")
async def checkout(cb: CallbackQuery, state: FSMContext):
    CARTS[cb.from_user.id] = clean_cart(get_cart(cb.from_user.id))
    if not get_cart(cb.from_user.id):
        await cb.answer("Корзина пуста", show_alert=True)
        return
    await cb.answer()
    await cb.message.answer("Как тебя зовут? Напиши имя и фамилию.")
    await state.set_state(OrderForm.name)

@router.message(OrderForm.name)
async def form_name(message: Message, state: FSMContext):
    name, err = validate_name(message.text)
    if err:
        await message.answer(err)
        return
    await state.update_data(name=name)
    await message.answer("Номер телефона для связи. Можно нажать кнопку или ввести вручную.", reply_markup=phone_kb())
    await state.set_state(OrderForm.phone)

@router.message(OrderForm.phone)
async def form_phone(message: Message, state: FSMContext):
    raw = message.contact.phone_number if message.contact else message.text
    phone, err = validate_phone(raw)
    if err:
        await message.answer(err, reply_markup=phone_kb())
        return
    await state.update_data(phone=phone)
    await message.answer("Куда доставляем? Город и адрес. Если самовывоз — так и напиши.", reply_markup=ReplyKeyboardRemove())
    await state.set_state(OrderForm.address)

@router.message(OrderForm.address)
async def form_address(message: Message, state: FSMContext):
    address, err = validate_address(message.text)
    if err:
        await message.answer(err)
        return
    await state.update_data(address=address)
    await message.answer("Комментарий к заказу: пожелания, удобное время. Если нечего добавить — напиши «нет».")
    await state.set_state(OrderForm.comment)

@router.message(OrderForm.comment)
async def form_comment(message: Message, state: FSMContext):
    comment, err = validate_comment(message.text)
    if err:
        await message.answer(err)
        return
    await state.update_data(comment=comment)
    data = await state.get_data()
    cart = clean_cart(get_cart(message.from_user.id))
    CARTS[message.from_user.id] = cart
    if not cart:
        await state.clear()
        await message.answer("Корзина пуста.", reply_markup=main_menu_kb())
        return
    await message.answer(
        build_order_text(data, cart) + "\n\nПроверь данные. Всё верно?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Подтвердить заказ", callback_data="confirm")],
            [InlineKeyboardButton(text="Отменить", callback_data="cancel_order")],
        ]),
    )
    await state.set_state(OrderForm.confirm)

@router.callback_query(F.data == "cancel_order")
async def cancel_order(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.message.answer("Оформление отменено. Корзина сохранена.", reply_markup=main_menu_kb())
    await cb.answer()

@router.callback_query(OrderForm.confirm, F.data == "confirm")
async def confirm_order(cb: CallbackQuery, state: FSMContext):
    uid = cb.from_user.id
    if uid in PROCESSING:  # повторное нажатие, пока заказ ещё оформляется
        await cb.answer()
        return
    PROCESSING.add(uid)
    try:
        data = await state.get_data()
        clean, bad_field = validate_order_data(data)
        if clean is None:
            await cb.answer("Данные не прошли проверку", show_alert=True)
            await state.set_state(OrderForm.name)
            await cb.message.answer("Данные заказа не прошли проверку. Давай заполним заново. Как тебя зовут?")
            return
        cart = clean_cart(get_cart(uid))
        CARTS[uid] = cart
        if not cart:
            await cb.answer("Корзина пуста", show_alert=True)
            await state.clear()
            return
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
        order_id = next_order_number()
        order = {
            "id": order_id,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "user_id": uid,
            "username": cb.from_user.username,
            "items": [
                {"id": i["id"], "name": PRODUCTS[i["id"]]["name"], "size": SIZE_LABEL,
                 "qty": i["qty"], "price": PRODUCTS[i["id"]]["price"]}
                for i in cart.values()
            ],
            "total": cart_total(cart),
            **clean,
            "gift": "брелок",
        }
        save_order(order)
        CARTS[uid] = {}
        await state.clear()
        if ADMIN_ID:
            admin_text = (f"Новый заказ #{order_id}\n\n{build_order_text(clean, cart)}\n\n"
                          f"@{html.escape(cb.from_user.username or '—')}, ID {uid}")
            try:
                await cb.bot.send_message(ADMIN_ID, admin_text)
            except Exception:
                log.exception("Не смог отправить заказ админу")
        await cb.message.answer(
            f"Заказ #{order_id} принят.\n\nНапишем сюда для подтверждения и оплаты. Брелок зарезервирован.\nСпасибо.",
            reply_markup=main_menu_kb(),
        )
        await cb.answer("Заказ оформлен")
    finally:
        PROCESSING.discard(uid)

def build_order_text(data: dict, cart: dict) -> str:
    lines = ["Заказ", ""]
    for item in cart.values():
        p = PRODUCTS[item["id"]]
        lines.append(f"{html.escape(p['name'])}, размер: {SIZE_LABEL}, {item['qty']} шт. — {p['price'] * item['qty']} руб.")
    lines += [
        "", f"Итого: {cart_total(cart)} руб.", "Брелок в подарок", "",
        f"Имя: {html.escape(str(data.get('name', '')))}",
        f"Телефон: {html.escape(str(data.get('phone', '')))}",
        f"Адрес: {html.escape(str(data.get('address', '')))}",
        f"Комментарий: {html.escape(str(data.get('comment') or '—'))}",
    ]
    return "\n".join(lines)

@router.message(Command("orders"))
async def admin_orders(message: Message):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID:
        return
    orders = load_orders()
    if not orders:
        await message.answer("Заказов пока нет.")
        return
    last = orders[-10:]
    parts = [f"Последние {len(last)} из {len(orders)} заказов"]
    for order in reversed(last):
        parts.append(
            f"\n#{order['id']} · {order['created_at'][:16].replace('T', ' ')} · {order['total']} руб.\n"
            f"{html.escape(order.get('name', ''))} · {html.escape(str(order.get('phone', '')))}\n"
            f"@{html.escape(order.get('username') or '—')}"
        )
    await message.answer("\n".join(parts))

@router.callback_query()
async def unknown_callback(cb: CallbackQuery):
    await cb.answer("Эта кнопка устарела. Открой /start", show_alert=True)

async def main():
    if not BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN. Укажи новый токен в переменной окружения.")
    if not ADMIN_ID:
        log.warning("ADMIN_ID не задан — заказы сохраняются только в orders.json")
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=True)
    log.info("Бот запущен")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
