"""Тесты бота. Запуск: python -m pytest tests -q  (токен ненастоящий, сеть не нужна)."""
import asyncio
import importlib
import json
import logging
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

os.environ["BOT_TOKEN"] = "123456:TEST_TOKEN_NOT_REAL"
os.environ["ADMIN_ID"] = "999"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery, EditMessageReplyMarkup, SendMessage, SendPhoto
from aiogram.types import CallbackQuery, Chat, Contact, Message, Update, User

import bot as b


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def close(self): ...
    async def stream_content(self, *a, **k): yield b""

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, (AnswerCallbackQuery, EditMessageReplyMarkup)):
            return True
        cid = getattr(method, "chat_id", 1)
        return Message(message_id=len(self.calls), date=datetime.now(), chat=Chat(id=cid, type="private"))

    def texts(self, chat_id=None):
        out = []
        for c in self.calls:
            if isinstance(c, SendMessage) and (chat_id is None or c.chat_id == chat_id):
                out.append(c.text)
        return out


class Harness:
    def __init__(self, tmp_path, monkeypatch, uid=5):
        monkeypatch.setattr(b, "ORDERS_FILE", tmp_path / "orders.json")
        monkeypatch.setattr(b, "ADMIN_ID", 999)
        b.CARTS.clear()
        b.PROCESSING.clear()
        self.session = FakeSession()
        self.bot = Bot("123456:TEST_TOKEN_NOT_REAL", session=self.session)
        b.router._parent_router = None  # роутер один на модуль, а диспетчер на каждый тест новый
        self.dp = Dispatcher(storage=MemoryStorage())
        self.dp.include_router(b.router)
        self.uid = uid
        self.user = User(id=uid, is_bot=False, first_name="T", username="tester")
        self.chat = Chat(id=uid, type="private")
        self.n = 0

    async def _feed(self, **kw):
        self.n += 1
        await self.dp.feed_update(self.bot, Update(update_id=self.n, **kw))

    def _msg(self, **kw):
        return Message(message_id=100 + self.n, date=datetime.now(), chat=self.chat, from_user=self.user, **kw)

    async def say(self, text):
        await self._feed(message=self._msg(text=text))

    async def send_other(self, **kw):  # стикер / фото / голос и т.п.
        await self._feed(message=self._msg(**kw))

    async def contact(self, phone):
        await self._feed(message=self._msg(contact=Contact(phone_number=phone, first_name="T", user_id=self.uid)))

    async def tap(self, data):
        msg = Message(message_id=1, date=datetime.now(), chat=self.chat, from_user=User(id=1, is_bot=True, first_name="bot"), text="x")
        await self._feed(callback_query=CallbackQuery(id=str(self.n), from_user=self.user, chat_instance="c", message=msg, data=data))

    def last_alert(self):
        calls = [c for c in self.session.calls if isinstance(c, AnswerCallbackQuery)]
        return calls[-1].text if calls else None


@pytest.fixture
def h(tmp_path, monkeypatch):
    return Harness(tmp_path, monkeypatch)


# ---------- проверка полей ----------
@pytest.mark.parametrize("v", ["Ян Ли", "Иван Петров", "Анна-Мария Ли", "John Smith", "  Иван   Петров  ", "Ольга Д'Арси",
                               "Мария Ивановна Сидорова", "Хусаинов Рустам", "Ксения Мстиславская", "Ли Ван", "Lynn Smyth",
                               "Скуратов Иван", "Артём Ёлкин", "Jean-Luc Picard", "Шамсутдинов Альберт", "Удалов Тамерлан"])
def test_name_valid(v):
    assert b.validate_name(v)[1] is None, v

@pytest.mark.parametrize("v", ["", " ", "И", "а" * 61, "Иван1", "Ivan_Petrov", "Иван!", "-Иван", "Иван-", "<b>x</b>", None,
                               "аааааа", "йцукен", "qwerty asdfg", "Ктрнгк", "Иvан", "тест", "test", "х у й", "Иван Хуев",
                               "Пиздец", "fuckyou", "Shit", "😀", "12345"])
def test_name_invalid(v):
    assert b.validate_name(v)[1] is not None, v

@pytest.mark.parametrize("v,norm", [
    ("+7 912 345-67-89", "+79123456789"), ("8 (912) 345-67-89", "+79123456789"), ("89123456789", "+79123456789"),
    ("79123456789", "+79123456789"), ("+7(912)345-67-89", "+79123456789"), ("+79697226105", "+79697226105"),
    ("+49 30 123456", "+4930123456"), ("+44 20 7946 0958", "+442079460958"), ("+1 (415) 555-2671", "+14155552671"),
    ("+7 701 123 45 67", "+77011234567")])
def test_phone_valid_and_normalized(v, norm):
    assert b.validate_phone(v) == (norm, None)

@pytest.mark.parametrize("v", ["123456789", "1" * 16, "abc", "+7 900 abc 00 00", "79001234567+", "7+9001234567", "", None,
                               "+7 111 111 11 11", "8 800", "+7 (912) 345-67", "441234567890", "+999 123 456 789", "+0 123 456 7890",
                               "9123456789", "+7 912 345-67-890", "+7 912 345-67-8", "8 912 345-67-8"])
def test_phone_invalid(v):
    assert b.validate_phone(v)[1] is not None, v

def test_phone_from_contact_without_plus():
    assert b.validate_phone("79123456789", from_contact=True) == ("+79123456789", None)
    assert b.validate_phone("4930123456", from_contact=True) == ("+4930123456", None)

@pytest.mark.parametrize("v", ["Москва, ул. Ленина, д. 5, кв. 10", "Москва, Тверская, 7", "Санкт-Петербург Невский проспект 1",
                               "г. Казань, ул. Баумана, 5/2", "Нижний Новгород, Рождественская 12А", "Екатеринбург, Ленина, 5, офис 3"])
def test_address_valid(v):
    assert b.validate_address(v)[1] is None, v

@pytest.mark.parametrize("v", ["", "abc", "ул 1", "aaaaaaaaaa", "!!!!!!!!!!", "12345678", "а" * 201, None, "..... .....",
                               "Москва", "Москва, Тверская", "Москва, ул. Тверская", "Тверская 7", "Москва 5", "ул. Ленина, 5",
                               "Москва, Тверская, кв. 7", "aaa bbb 5", "ааа ббб ввв 5", "🙂🙂🙂🙂🙂"])
def test_address_invalid(v):
    assert b.validate_address(v)[1] is not None, v

def test_pickup_is_explicit_and_exact():
    assert b.validate_address("Самовывоз") == ("Самовывоз", None)
    assert b.validate_address(" самовывоз! ")[0] == "Самовывоз"
    assert b.validate_address("pickup")[0] == "Самовывоз"
    assert b.validate_address("самовывоз из Москвы asdf asdf")[1] is not None

def test_comment():
    assert b.validate_comment("") == ("", None)
    assert b.validate_comment("нет") == ("", None)
    assert b.validate_comment("Позвоните после 18:00")[1] is None
    assert b.validate_comment("а" * 500)[1] is None
    assert b.validate_comment("а" * 501)[1] is not None
    assert b.validate_comment(None)[1] is not None


# ---------- размеры ----------
def test_tshirt_sizes_and_hat_one_size():
    assert list(b.TSHIRT_SIZES) == ["S", "M", "L", "XL", "2XL"]
    for pid, p in b.PRODUCTS.items():
        assert b.sizes_for(pid) == (list(b.TSHIRT_SIZES) if p["type"] == "tshirt" else ["ONE SIZE"])
    chart = b.size_chart_text()
    for row in ("S (48)", "48–50", "67–71", "2XL (56)", "56–58", "76–80", "XL (54)", "74–77"):
        assert row in chart

def test_tshirt_requires_size_hat_does_not():
    b.CARTS.clear()
    assert not b.add_to_cart(1, "t1")            # футболка без размера
    assert not b.add_to_cart(1, "t1", "ONE SIZE")
    assert not b.add_to_cart(1, "t1", "3XL")
    assert not b.add_to_cart(1, "h1", "XL")
    assert b.add_to_cart(1, "t1", "XL") and b.add_to_cart(1, "t1", "M") and b.add_to_cart(1, "h1")
    assert set(b.get_cart(1)) == {"t1:XL", "t1:M", "h1"}
    text = b.render_cart(b.get_cart(1))
    assert "XL x1" in text and "M x1" in text and "ONE SIZE x1" in text

# ---------- корзина ----------
def test_cart_quantities():
    b.CARTS.clear()
    assert b.add_to_cart(1, "t1", "L") and b.get_cart(1)["t1:L"]["qty"] == 1
    assert b.change_qty(1, "t1:L", +1) and b.get_cart(1)["t1:L"]["qty"] == 2
    assert b.change_qty(1, "t1:L", -1) and b.get_cart(1)["t1:L"]["qty"] == 1
    assert b.change_qty(1, "t1:L", -1) and "t1:L" not in b.get_cart(1)
    assert not b.change_qty(1, "t1:L", -1)  # уже нет

def test_cart_limit_20():
    b.CARTS.clear()
    for _ in range(25):
        b.add_to_cart(1, "t2", "M")
    assert b.get_cart(1)["t2:M"]["qty"] == 20
    assert not b.change_qty(1, "t2:M", +1)
    assert b.get_cart(1)["t2:M"]["qty"] == 20

def test_invalid_pids_and_clean():
    b.CARTS.clear()
    for bad in ["zz", "", "t1|S", "../x", "t99", None, "T1"]:
        assert not b.add_to_cart(1, bad, "M")
    assert b.get_cart(1) == {}
    dirty = {"a": {"id": "t1", "qty": -3, "size": "M"}, "b": {"id": "nope", "qty": 2}, "c": {"id": "t2", "qty": 500, "size": "XL"},
             "d": {"id": "h1", "qty": True}, "e": "x", "f": {"id": "t3", "qty": 2, "size": "2XL"},
             "g": {"id": "t4", "qty": 1, "size": "3XL"}, "h": {"id": "t4", "qty": 1}, "i": {"id": "h1", "qty": 2, "size": "XL"}}
    assert b.clean_cart(dirty) == {"t2:XL": {"id": "t2", "size": "XL", "crop": False, "qty": 20},
                                   "t3:2XL": {"id": "t3", "size": "2XL", "crop": False, "qty": 2},
                                   "h1": {"id": "h1", "size": "ONE SIZE", "crop": False, "qty": 2}}

@pytest.mark.asyncio
async def test_bad_callbacks_do_not_crash(h):
    for data in ["inc:", "inc:zzz", "dec:t1|M", "del:", "del:../..", "addp:", "addp:x9", "add:zzz", "size:t1:M",
                 "addhat:h1", "garbage", "inc:t1", "addp:t1", "addp:t1:3XL", "addp:t1:ONE SIZE", "addp:h1:XL"]:
        await h.tap(data)
    assert b.get_cart(h.uid) == {}

@pytest.mark.asyncio
async def test_tap_inc_dec_del_via_handlers(h):
    await h.tap("addp:t1:XL")
    await h.tap("inc:t1:XL")
    assert b.get_cart(h.uid)["t1:XL"]["qty"] == 2
    await h.tap("dec:t1:XL")
    assert b.get_cart(h.uid)["t1:XL"]["qty"] == 1
    await h.tap("del:t1:XL")
    assert b.get_cart(h.uid) == {}
    for _ in range(30):
        await h.tap("addp:h1")
    assert b.get_cart(h.uid)["h1"]["qty"] == 20


# ---------- фото ----------
def test_all_photos_exist_in_images_dir():
    assert b.IMAGES_DIR == Path(b.__file__).parent / "images"
    for pid, p in b.PRODUCTS.items():
        f = b.IMAGES_DIR / p["photo"]
        assert f.is_file() and f.stat().st_size > 0, (pid, p["photo"])
        head = f.read_bytes()[:12]
        is_jpeg = head[:3] == b"\xff\xd8\xff"
        is_webp = head[:4] == b"RIFF" and head[8:12] == b"WEBP"
        assert is_jpeg or is_webp or head[:4] == b"\x89PNG", f"{f.name}: формат Telegram не примет"

@pytest.mark.asyncio
async def test_product_card_sends_photo(h):
    for pid in b.PRODUCTS:
        await h.tap(f"add:{pid}")
    photos = [c for c in h.session.calls if isinstance(c, SendPhoto)]
    assert len(photos) == len(b.PRODUCTS)
    for c in photos:
        if "Шапка" in c.caption:
            assert "ONE SIZE" in c.caption
        else:
            assert "S (48)" in c.caption and "2XL (56)" in c.caption and "76–80" in c.caption
        buttons = [x.text for row in c.reply_markup.inline_keyboard for x in row]
        assert (["S", "M", "L", "XL", "2XL"] if "Шапка" not in c.caption else ["Добавить в корзину"]) == buttons[:-1]


# ---------- оформление ----------
async def start_checkout(h):
    await h.tap("addp:t1:XL")
    await h.tap("addp:t1:XL")
    await h.tap("addp:h1")
    await h.tap("checkout")

@pytest.mark.asyncio
async def test_full_checkout_saves_and_notifies_admin(h):
    await start_checkout(h)
    await h.say("Иван Петров")
    await h.contact("+7 912 345-67-89")
    await h.say("Москва, ул. Ленина, д. 5")
    await h.say("<b>позвонить</b> & не стучать")
    summary = h.session.texts(h.uid)[-1]
    for part in ["ONE SIZE", "XL", "2 шт.", "3000 руб.", "1250 руб.", "Итого: 4250", "Иван Петров",
                 "+79123456789", "Москва, ул. Ленина, д. 5", "&lt;b&gt;позвонить&lt;/b&gt; &amp; не стучать"]:
        assert part in summary, part
    await h.tap("confirm")
    orders = b.load_orders()
    assert len(orders) == 1
    o = orders[0]
    assert o["total"] == 4250 and o["name"] == "Иван Петров" and o["phone"] == "+79123456789"
    assert sorted(i["size"] for i in o["items"]) == ["ONE SIZE", "XL"] and len(o["items"]) == 2
    for admin_id in (999, 1545303154):            # оба админа получают заказ
        admin = h.session.texts(admin_id)
        assert len(admin) == 1 and "размер: XL" in admin[0] and "&lt;b&gt;" in admin[0] and "Новый заказ #0001" in admin[0]
    assert o["admin_notified"] is True and sorted(o["notified_to"]) == [999, 1545303154]
    assert b.get_cart(h.uid) == {}

@pytest.mark.asyncio
async def test_invalid_input_is_rejected_with_retry(h):
    await start_checkout(h)
    await h.say("1")
    await h.say("Иван1")
    await h.send_other(sticker={"file_id": "x", "file_unique_id": "x", "type": "regular", "width": 1, "height": 1, "is_animated": False, "is_video": False})
    await h.send_other(photo=[{"file_id": "x", "file_unique_id": "x", "width": 1, "height": 1}])
    await h.send_other(voice={"file_id": "x", "file_unique_id": "x", "duration": 1})
    await h.say("Иван Петров")  # дошли до телефона
    await h.say("12345")
    await h.send_other(voice={"file_id": "x", "file_unique_id": "x", "duration": 1})
    await h.say("+7 912 345-67-89")
    await h.say("ааа")
    await h.send_other(photo=[{"file_id": "x", "file_unique_id": "x", "width": 1, "height": 1}])
    await h.say("Казань, Баумана 1")
    await h.say("а" * 501)
    await h.send_other(sticker={"file_id": "x", "file_unique_id": "x", "type": "regular", "width": 1, "height": 1, "is_animated": False, "is_video": False})
    assert b.load_orders() == []
    st = await h.dp.storage.get_state(__import__("aiogram.fsm.storage.base", fromlist=["StorageKey"]).StorageKey(h.bot.id, h.uid, h.uid))
    assert st == "OrderForm:comment"
    await h.say("нет")
    await h.tap("confirm")
    assert len(b.load_orders()) == 1 and b.load_orders()[0]["comment"] == ""

@pytest.mark.asyncio
async def test_double_tap_confirm_creates_one_order(h):
    await start_checkout(h)
    await h.say("Иван Петров"); await h.say("+79123456789"); await h.say("Самовывоз"); await h.say("нет")
    await asyncio.gather(h.tap("confirm"), h.tap("confirm"), h.tap("confirm"))
    await h.tap("confirm")
    assert len(b.load_orders()) == 1
    assert len(h.session.texts(999)) == 1

@pytest.mark.asyncio
async def test_server_side_revalidation_on_confirm(h, monkeypatch):
    from aiogram.fsm.storage.base import StorageKey
    await start_checkout(h)
    await h.say("Иван Петров"); await h.say("+79123456789"); await h.say("Самовывоз"); await h.say("нет")
    key = StorageKey(h.bot.id, h.uid, h.uid)
    await h.dp.storage.update_data(key, {"name": "<script>1</script>", "phone": "12"})  # подменённые данные
    await h.tap("confirm")
    assert b.load_orders() == []
    assert h.last_alert() and "проверку" in h.last_alert()

@pytest.mark.asyncio
async def test_tampered_cart_is_not_submitted_then_sanitized(h):
    await start_checkout(h)
    await h.say("Иван Петров"); await h.say("+79123456789"); await h.say("Самовывоз"); await h.say("нет")
    b.CARTS[h.uid]["t1:XL"]["qty"] = 9999
    b.CARTS[h.uid]["bad"] = {"id": "zzz", "qty": 1}
    await h.tap("confirm")
    assert b.load_orders() == []                       # итог изменился после показа — заказ не создан
    assert "Корзина изменилась" in h.last_alert()
    await h.tap("confirm")                             # повторное подтверждение уже по актуальному итогу
    o = b.load_orders()[0]
    assert [i["qty"] for i in o["items"] if i["id"] == "t1"] == [20]
    assert all(i["id"] in b.PRODUCTS for i in o["items"])
    assert o["total"] == 20 * 1500 + 1250

@pytest.mark.asyncio
async def test_cart_changed_after_review_requires_new_confirmation(h):
    await start_checkout(h)
    await h.say("Иван Петров"); await h.say("+79123456789"); await h.say("Самовывоз"); await h.say("нет")
    await h.tap("inc:h1")                              # старая кнопка корзины, пока открыт итог
    await h.tap("confirm")
    assert b.load_orders() == []
    assert "Итого: 5500" in h.session.texts(h.uid)[-1]  # показан новый итог: 3000 + 2*1250
    await h.tap("confirm")
    assert b.load_orders()[0]["total"] == 5500


# ---------- цены ----------
def test_prices_come_from_catalog_only():
    b.CARTS.clear()
    b.CARTS[1] = {"t1": {"id": "t1", "qty": 3, "price": 1, "size": "XL"}, "h1": {"id": "h1", "qty": 2, "price": -5}}
    assert b.cart_total(b.CARTS[1]) == 3 * 1500 + 2 * 1250
    assert b.cart_total(b.clean_cart(b.CARTS[1])) == 3 * 1500 + 2 * 1250

def test_catalog_is_valid_and_prices_unchanged():
    b.validate_catalog()
    assert {p: v["price"] for p, v in b.PRODUCTS.items()} == {"t1": 1500, "t2": 1500, "t3": 1500, "t4": 1500, "t5": 1500, "h1": 1250}

def test_catalog_rejects_bad_price(monkeypatch):
    monkeypatch.setitem(b.PRODUCTS, "t9", {"name": "x", "price": -1, "type": "tshirt", "photo": "hat.jpg"})
    with pytest.raises(SystemExit):
        b.validate_catalog()
    monkeypatch.setitem(b.PRODUCTS, "t9", {"name": "x", "price": True, "type": "tshirt", "photo": "hat.jpg"})
    with pytest.raises(SystemExit):
        b.validate_catalog()


# ---------- админ ----------
@pytest.mark.asyncio
async def test_orders_command_only_for_admin(tmp_path, monkeypatch):
    admin = Harness(tmp_path, monkeypatch, uid=999)
    b.add_order({"created_at": "2026-01-01T10:00:00", "user_id": 5, "username": "u", "items": [], "total": 1500,
                 "name": "Иван <b>", "phone": "+79123456789", "address": "x", "comment": ""})
    await admin.say("/orders")
    out = admin.session.texts(999)
    assert len(out) == 1 and "#0001" in out[0] and "Иван &lt;b&gt;" in out[0]
    stranger = Harness(tmp_path, monkeypatch, uid=5)
    await stranger.say("/orders")
    assert stranger.session.texts(5) == []            # ни ответа, ни данных чужих заказов
    zero = Harness(tmp_path, monkeypatch, uid=0)
    monkeypatch.setattr(b, "ADMIN_ID", 0)
    await zero.say("/orders")
    assert zero.session.calls == []

@pytest.mark.asyncio
async def test_orders_command_not_in_group_chat(tmp_path, monkeypatch):
    admin = Harness(tmp_path, monkeypatch, uid=999)
    admin.chat = Chat(id=-100, type="supergroup")
    await admin.say("/orders")
    assert admin.session.calls == []


# ---------- надёжность ----------
@pytest.mark.asyncio
async def test_admin_notification_retried_and_marked(h, monkeypatch):
    monkeypatch.setattr(b, "ADMIN_RETRY_DELAYS", (0, 0, 0))
    from aiogram.exceptions import TelegramNetworkError
    real = h.session.make_request
    fail = {"n": 2}
    async def flaky(bot, method, timeout=None):
        if isinstance(method, SendMessage) and method.chat_id == 999 and fail["n"] > 0:
            fail["n"] -= 1
            raise TelegramNetworkError(method=method, message="boom")
        return await real(bot, method, timeout)
    h.session.make_request = flaky
    await start_checkout(h)
    await h.say("Иван Петров"); await h.say("+79123456789"); await h.say("Самовывоз"); await h.say("нет")
    await h.tap("confirm")
    assert b.load_orders()[0]["admin_notified"] is True and len(h.session.texts(999)) == 1

@pytest.mark.asyncio
async def test_admin_notification_failure_is_not_silent_and_is_retried_later(h, monkeypatch):
    monkeypatch.setattr(b, "ADMIN_RETRY_DELAYS", (0, 0, 0))
    from aiogram.exceptions import TelegramNetworkError
    real = h.session.make_request
    state = {"down": True}
    async def down(bot, method, timeout=None):
        if isinstance(method, SendMessage) and method.chat_id == 999 and state["down"]:
            raise TelegramNetworkError(method=method, message="down")
        return await real(bot, method, timeout)
    h.session.make_request = down
    await start_checkout(h)
    await h.say("Иван Петров"); await h.say("+79123456789"); await h.say("Самовывоз"); await h.say("нет")
    await h.tap("confirm")
    o = b.load_orders()[0]
    assert o["admin_notified"] is False                       # заказ сохранён, но помечен недоставленным
    assert any("Заказ #0001 принят" in t for t in h.session.texts(h.uid))   # клиент заказ получил
    state["down"] = False
    assert await b.notify_admin(h.bot, o) is True
    assert b.load_orders()[0]["admin_notified"] is True

@pytest.mark.asyncio
async def test_storage_failure_keeps_cart_and_creates_no_order(h, monkeypatch):
    await start_checkout(h)
    await h.say("Иван Петров"); await h.say("+79123456789"); await h.say("Самовывоз"); await h.say("нет")
    def boom(fields): raise b.StorageError("disk full")
    monkeypatch.setattr(b, "add_order", boom)
    await h.tap("confirm")
    assert b.get_cart(h.uid)
    assert any("Не получилось сохранить" in t for t in h.session.texts(h.uid))
    assert any("не смог сохранить" in t for t in h.session.texts(999))

@pytest.mark.asyncio
async def test_handler_exception_is_caught_and_user_informed(h, monkeypatch):
    async def bad(*a, **k): raise RuntimeError("boom")
    monkeypatch.setattr(b, "send_product_photo", bad)
    await h.tap("add:t1")
    assert any("Что-то пошло не так" in t for t in h.session.texts(h.uid))


# ---------- хранение ----------
def test_orders_survive_restart_and_ids_are_unique(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "ORDERS_FILE", tmp_path / "orders.json")
    ids = [b.add_order({"user_id": 1, "total": 1})["id"] for _ in range(3)]
    assert ids == ["0001", "0002", "0003"]
    importlib.reload(b)                                       # «перезапуск»: модуль загружается заново
    monkeypatch.setattr(b, "ORDERS_FILE", tmp_path / "orders.json")
    assert [o["id"] for o in b.load_orders()] == ids
    assert b.add_order({"user_id": 2, "total": 2})["id"] == "0004"

def test_concurrent_writes_do_not_lose_or_duplicate(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "ORDERS_FILE", tmp_path / "orders.json")
    with ThreadPoolExecutor(16) as ex:
        list(ex.map(lambda i: b.add_order({"user_id": i, "total": i}), range(60)))
    orders = b.load_orders()
    assert len(orders) == 60 and len({o["id"] for o in orders}) == 60

def test_corrupt_orders_file_is_never_overwritten(tmp_path, monkeypatch):
    f = tmp_path / "orders.json"
    monkeypatch.setattr(b, "ORDERS_FILE", f)
    f.write_text("[{\"id\": \"0001\", \"name\": \"Иван\"", encoding="utf-8")  # оборванная запись
    before = f.read_bytes()
    with pytest.raises(b.StorageError):
        b.add_order({"user_id": 1})
    assert f.read_bytes() == before
    assert list(tmp_path.glob("orders.corrupt-*.json"))       # копия сохранена

def test_write_keeps_backup_and_no_tmp_left(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "ORDERS_FILE", tmp_path / "orders.json")
    b.add_order({"user_id": 1}); b.add_order({"user_id": 2})
    assert (tmp_path / "orders.json.bak").exists() and not (tmp_path / "orders.json.tmp").exists()
    assert len(json.loads((tmp_path / "orders.json.bak").read_text(encoding="utf-8"))) == 1

def test_legacy_orders_copied_to_volume_not_overwritten(tmp_path, monkeypatch):
    legacy, vol = tmp_path / "old.json", tmp_path / "vol" / "orders.json"
    legacy.write_text(json.dumps([{"id": "0007"}]), encoding="utf-8")
    monkeypatch.setattr(b, "LEGACY_ORDERS_FILE", legacy); monkeypatch.setattr(b, "ORDERS_FILE", vol)
    monkeypatch.setattr(b, "HAS_PERSISTENT_STORAGE", True)
    b.migrate_legacy_orders()
    assert b.load_orders() == [{"id": "0007"}]
    legacy.write_text(json.dumps([{"id": "0001"}]), encoding="utf-8")
    b.migrate_legacy_orders()                                 # том уже содержит заказы — не трогаем
    assert b.load_orders() == [{"id": "0007"}]

def test_second_instance_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "DATA_DIR", tmp_path)
    code = ("import os,sys;os.environ['BOT_TOKEN']='1:x';sys.path.insert(0,%r);import bot;"
            "from pathlib import Path;bot.DATA_DIR=Path(%r);bot.acquire_instance_lock(timeout=1)") % (str(Path(b.__file__).parent), str(tmp_path))
    b.acquire_instance_lock()
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert r.returncode != 0 and "другой экземпляр" in (r.stderr + r.stdout)


# ---------- секреты ----------
def test_logs_never_contain_token_or_admin_id(monkeypatch):
    monkeypatch.setattr(b, "BOT_TOKEN", "9012345678:AAEabcdefghijklmnopqrstuvwxyz012345")
    monkeypatch.setattr(b, "ADMIN_ID", 8070468875)
    rec = logging.LogRecord("x", logging.ERROR, "f", 1, "url https://api.telegram.org/bot%s/getMe admin %s",
                            (b.BOT_TOKEN, b.ADMIN_ID), None)
    out = b.RedactingFormatter("%(message)s").format(rec)
    assert "AAEabcdef" not in out and "8070468875" not in out and "[token]" in out

@pytest.mark.asyncio
async def test_bad_admin_id_env_fails_clearly(monkeypatch):
    monkeypatch.setattr(b, "_ADMIN_ID_INVALID", True)
    monkeypatch.setattr(b, "BOT_TOKEN", "1:x")
    with pytest.raises(SystemExit) as e:
        await b.main()
    assert "ADMIN_ID" in str(e.value)

@pytest.mark.asyncio
async def test_confirm_without_state_is_ignored(h):
    await h.tap("addp:t1:M")
    await h.tap("confirm")
    assert b.load_orders() == []


# ---------- регрессия: провалившийся реальный заказ ----------
def test_real_world_failed_order_fields():
    assert b.validate_name("шлюжыжж")[1] is not None            # одно слово, не имя и фамилия
    assert b.validate_name("шлюжыжж Иванов")[1] is not None     # и с фамилией это не имя
    assert b.validate_phone("+79697226105") == ("+79697226105", None)
    assert b.validate_address("Самовывоз") == ("Самовывоз", None)
    assert b.validate_comment("пидор")[1] is not None

@pytest.mark.parametrize("v", ["Иван", "Анна", "Ян", "Шлюжыжж Иванов", "Иван Шлюжыжж", "Ыыы Ыыы", "Аььь Бвгдж",
                               "ывапролдж Иванов", "Иван qwerty", "Иван Пидоров", "Иван Хуев", "Дмитрий  Ебанько",
                               "а б", "Иван Пётр1"])
def test_name_requires_first_and_last_and_rejects_gibberish(v):
    assert b.validate_name(v)[1] is not None, v

@pytest.mark.parametrize("v", ["Анна-Мария Ли", "Иван Петров-Водкин", "Ким Чен", "Ли Ян", "Шамсутдинов Альберт Рамильевич",
                               "Ксения Мстиславская", "Хрущёв Никита", "Жуков Георгий", "Чжан Вэй", "Ткачук Олег",
                               "Прохоров Михаил", "Борщев Андрей", "Иван Небаев", "Хлебников Артём", "Мария Д'Арси",
                               "Jean-Luc Picard", "Krzysztof Szczepański", "Schmidt Hans", "José García", "Zoë Müller", "Smith John", "Нурсултан Назарбаев",
                               "Жылкыбай Нурпеисов", "Чингиз Айтматов", "Светлана Жжёнова"])
def test_legitimate_names_are_accepted(v):
    assert b.validate_name(v)[1] is None, v

@pytest.mark.parametrize("v", ["пидор", "Ты пидор", "хуй", "иди нахуй", "ЕБАНЫЙ магазин", "бляд", "fuck you", "Shit", "шлюха",
                               "п и д о р", "заебись", "мудак"])
def test_comment_rejects_profanity(v):
    assert b.validate_comment(v)[1] is not None, v

@pytest.mark.parametrize("v", ["нет", "Нет", "", "   ", "Позвоните после 18:00", "Оставьте у консьержа", "Небанальный подарок, пожалуйста",
                               "Хлеб не нужен, нужна футболка", "Требуется подарочная упаковка", "Звоните на WhatsApp",
                               "Много строк\nвторая строка", "а" * 500])
def test_comment_accepts_normal_text_unchanged(v):
    value, err = b.validate_comment(v)
    assert err is None
    if v.strip().lower() != "нет":
        assert value == v.strip()                              # текст клиента не меняется

def test_comment_control_chars_rejected_not_deleted():
    assert b.validate_comment("ок\x00плохо")[1] is not None
    assert b.validate_comment("а" * 501)[1] is not None

def test_phone_errors_do_not_claim_number_is_checked_or_active():
    err = b.validate_phone("+7 111 111 11 11")[1]
    assert "активн" not in err and "не существует" not in err

async def fill(h, name="Иван Петров", phone="+79697226105", address="Самовывоз", comment="нет"):
    await start_checkout(h)
    await h.say(name); await h.say(phone); await h.say(address); await h.say(comment)

async def current_state(h):
    from aiogram.fsm.storage.base import StorageKey
    return await h.dp.storage.get_state(StorageKey(h.bot.id, h.uid, h.uid))

@pytest.mark.asyncio
async def test_exact_failed_order_is_not_created_and_user_can_retry(h):
    await start_checkout(h)
    await h.say("шлюжыжж")                                      # имя отклонено, остаёмся на имени
    assert await current_state(h) == "OrderForm:name"
    await h.say("Иван Петров")
    await h.contact("+79697226105") if False else await h.say("+79697226105")
    await h.say("Самовывоз")
    await h.say("пидор")                                        # комментарий отклонён, остаёмся на комментарии
    assert await current_state(h) == "OrderForm:comment"
    assert "грубых слов" in h.session.texts(h.uid)[-1]
    assert b.load_orders() == []
    await h.say("нет")                                          # исправили — снова итог, заказ ещё не создан
    assert await current_state(h) == "OrderForm:confirm"
    summary = h.session.texts(h.uid)[-1]
    assert all(x in summary for x in ["ONE SIZE", "XL", "Итого: 4250", "Иван Петров", "+79697226105", "Самовывоз"])
    assert b.load_orders() == []
    await h.tap("confirm")
    assert len(b.load_orders()) == 1

@pytest.mark.asyncio
async def test_invalid_field_at_confirm_returns_to_that_field_and_keeps_data(h):
    from aiogram.fsm.storage.base import StorageKey
    await fill(h)
    key = StorageKey(h.bot.id, h.uid, h.uid)
    await h.dp.storage.update_data(key, {"comment": "пидор"})   # подменённый комментарий
    await h.tap("confirm")
    assert b.load_orders() == []
    assert await current_state(h) == "OrderForm:comment"        # именно комментарий, а не имя
    data = await h.dp.storage.get_data(key)
    assert data["name"] == "Иван Петров" and data["phone"] == "+79697226105" and data["address"] == "Самовывоз"
    assert b.get_cart(h.uid)["t1:XL"]["qty"] == 2 and b.get_cart(h.uid)["h1"]["qty"] == 1   # корзина цела
    await h.say("Оставьте у двери")
    assert await current_state(h) == "OrderForm:confirm"
    assert "Оставьте у двери" in h.session.texts(h.uid)[-1] and "Итого: 4250" in h.session.texts(h.uid)[-1]
    assert b.load_orders() == []
    await h.tap("confirm")
    assert b.load_orders()[0]["comment"] == "Оставьте у двери" and b.load_orders()[0]["total"] == 4250

@pytest.mark.asyncio
async def test_bad_name_at_confirm_returns_to_name_only(h):
    from aiogram.fsm.storage.base import StorageKey
    await fill(h)
    key = StorageKey(h.bot.id, h.uid, h.uid)
    await h.dp.storage.update_data(key, {"name": "шлюжыжж"})
    await h.tap("confirm")
    assert await current_state(h) == "OrderForm:name" and b.load_orders() == []
    await h.say("Пётр Сидоров")
    assert await current_state(h) == "OrderForm:confirm"       # дальше не переспрашиваем телефон и адрес
    assert "Пётр Сидоров" in h.session.texts(h.uid)[-1]

@pytest.mark.asyncio
async def test_edit_buttons_change_one_field_and_reshow_summary(h):
    await fill(h, comment="Позвонить")
    for field, new, shown in [("comment", "нет", "Комментарий: —"), ("name", "Пётр Сидоров", "Пётр Сидоров"),
                              ("phone", "8 (912) 345-67-89", "+79123456789"), ("address", "Москва, Тверская, 7", "Москва, Тверская, 7")]:
        await h.tap(f"edit:{field}")
        assert await current_state(h) == f"OrderForm:{field}"
        await h.say(new)
        assert await current_state(h) == "OrderForm:confirm" and shown in h.session.texts(h.uid)[-1]
    await h.tap("edit:bogus")
    assert await current_state(h) == "OrderForm:confirm"
    assert b.load_orders() == []
    await h.tap("confirm")
    o = b.load_orders()[0]
    assert (o["name"], o["phone"], o["address"], o["comment"]) == ("Пётр Сидоров", "+79123456789", "Москва, Тверская, 7", "")

@pytest.mark.asyncio
async def test_total_recalculated_from_catalog_after_correction(h):
    from aiogram.fsm.storage.base import StorageKey
    await fill(h)
    b.CARTS[h.uid]["t1:XL"]["price"] = 1                          # подмена цены в корзине
    await h.dp.storage.update_data(StorageKey(h.bot.id, h.uid, h.uid), {"comment": "мудак"})
    await h.tap("confirm")
    await h.say("нет")
    assert "Итого: 4250" in h.session.texts(h.uid)[-1]
    await h.tap("confirm")
    assert b.load_orders()[0]["total"] == 4250


# ---------- админы ----------
def test_second_admin_added_and_deduplicated(monkeypatch):
    monkeypatch.setattr(b, "ADMIN_ID", 999)
    assert b.admin_ids() == [999, 1545303154]
    monkeypatch.setattr(b, "ADMIN_ID", 1545303154)
    assert b.admin_ids() == [1545303154]
    monkeypatch.setattr(b, "ADMIN_ID", 0)
    assert b.admin_ids() == [1545303154]

@pytest.mark.asyncio
async def test_second_admin_can_use_orders_command_and_strangers_cannot(h):
    b.add_order({"created_at": "2026-01-01T10:00:00", "user_id": 5, "username": "u", "items": [], "total": 1500,
                 "name": "Иван Петров", "phone": "+79123456789", "address": "x", "comment": ""})
    h.uid, h.user, h.chat = 1545303154, User(id=1545303154, is_bot=False, first_name="A"), Chat(id=1545303154, type="private")
    await h.say("/orders")
    assert any("Иван" in t for t in h.session.texts(1545303154))
    h.uid, h.user, h.chat = 4242, User(id=4242, is_bot=False, first_name="X"), Chat(id=4242, type="private")
    await h.say("/orders")
    assert h.session.texts(4242) == []

@pytest.mark.asyncio
async def test_failed_admin_delivery_is_retried_only_for_that_admin(h, monkeypatch):
    sent, fail = [], {"on": True}
    async def send(bot, admin, text, order_id):
        if admin == 1545303154 and fail["on"]:
            return False
        sent.append(admin)
        return True
    monkeypatch.setattr(b, "_send_to_admin", send)
    order = b.add_order({"created_at": "2026-01-01T10:00:00", "user_id": 5, "username": "u", "items": [], "total": 1,
                         "name": "A B", "phone": "1", "address": "x", "comment": "", "admin_notified": False})
    assert await b.notify_admin(h.bot, order) is False
    order = b.load_orders()[0]
    assert order["admin_notified"] is False and order["notified_to"] == [999]
    fail["on"] = False
    assert await b.notify_admin(h.bot, order) is True
    assert sent == [999, 1545303154] and b.load_orders()[0]["admin_notified"] is True


# ---------- кроп ----------
def test_crop_is_a_separate_cart_line_and_hat_cannot_be_cropped():
    b.CARTS.clear()
    assert b.add_to_cart(1, "t1", "L") and b.add_to_cart(1, "t1", "L", crop=True) and b.add_to_cart(1, "t1", "L", crop=True)
    cart = b.get_cart(1)
    assert cart["t1:L"]["qty"] == 1 and cart["t1:L:c"]["qty"] == 2 and cart["t1:L:c"]["crop"] is True
    assert "L, кроп x2" in b.render_cart(cart) and "L x1" in b.render_cart(cart)
    assert b.add_to_cart(1, "h1", crop=True) and "h1:c" not in b.get_cart(1) and b.get_cart(1)["h1"]["crop"] is False
    assert b.change_qty(1, "t1:L:c", -1) and b.get_cart(1)["t1:L:c"]["qty"] == 1
    assert b.parse_key("t1:L:x") is None and b.parse_key("h1:c") is None and b.parse_key("t1:L:c:c") is None
    assert b.clean_cart(cart)["t1:L:c"]["crop"] is True

@pytest.mark.asyncio
async def test_size_button_asks_crop_then_adds_and_order_records_it(h):
    await h.tap("size:t1:XL")
    assert b.get_cart(h.uid) == {}                          # пока только вопрос
    q = h.session.texts(h.uid)[-1]
    assert "Кропнуть" in q and "XL" in q
    await h.tap("addp:t1:XL:c")
    await h.tap("addp:t1:XL")
    assert set(b.get_cart(h.uid)) == {"t1:XL:c", "t1:XL"}
    await h.tap("checkout")
    await h.say("Иван Петров"); await h.say("+79123456789"); await h.say("Самовывоз"); await h.say("нет")
    assert "XL, кроп" in h.session.texts(h.uid)[-1]
    await h.tap("confirm")
    o = b.load_orders()[0]
    assert sorted((i["size"], i["crop"]) for i in o["items"]) == [("XL", False), ("XL, кроп", True)]
    assert o["total"] == 3000
    assert "размер: XL, кроп" in h.session.texts(999)[0]

@pytest.mark.asyncio
async def test_bad_size_callbacks_do_not_crash(h):
    for data in ["size:", "size:t1", "size:t1:3XL", "size:h1", "size:h1:ONE SIZE", "size:t1:XL:c", "addp:t1:XL:x"]:
        await h.tap(data)
    assert b.get_cart(h.uid) == {}

# --- Регрессия: «ридор шлбха» (заказ с мусорным именем прошёл проверку) ---
@pytest.mark.parametrize("v", ["ридор шлбха", "Ридор Шлбха"])
def test_regression_gibberish_name_rejected(v):
    value, err = b.validate_name(v)
    assert value is None and "имя" in err.lower()


@pytest.mark.parametrize("v", [
    "Иван Иванов", "Анна-Мария Петрова", "John Smith", "Дмитрий Шпрехер", "Айгуль Хайруллина",
    "Ли Си", "Мария Нгуен", "Игорь Мцыри", "Иван Ткачук", "Пётр Дзержинский", "Ярослав Мстиславский",
    "Анна Христофорова", "Ольга Вздорнова", "Szczepański Łukasz",
])
def test_regression_legitimate_names_accepted(v):
    assert b.validate_name(v)[1] is None, v


def test_regression_phone_pickup_comment():
    assert b.validate_phone("+79697226205") == ("+79697226205", None)
    assert b.validate_phone("+7 (969) 722-62-05")[0] == "+79697226205"
    assert b.validate_address("Самовывоз") == ("Самовывоз", None)
    for c in ("—", "-", "нет", "", "  "):
        assert b.validate_comment(c) == ("", None), c
    assert b.validate_comment("Позвоните заранее") == ("Позвоните заранее", None)


@pytest.mark.asyncio
async def test_regression_exact_failed_order_returns_to_name(h):
    await start_checkout(h)
    await h.say("ридор шлбха")
    assert b.load_orders() == []
    await h.say("Иван Иванов")
    assert await current_state(h) == "OrderForm:phone"
