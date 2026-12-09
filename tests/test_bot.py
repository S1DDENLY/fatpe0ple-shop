"""Тесты бота. Запуск: python -m pytest tests -q  (токен ненастоящий, сеть не нужна)."""
import asyncio
import os
import sys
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
@pytest.mark.parametrize("v", ["Ян", "Иван Петров", "Анна-Мария Ли", "John Smith", "  Иван   Петров  ", "а" * 60])
def test_name_valid(v):
    assert b.validate_name(v)[1] is None

@pytest.mark.parametrize("v", ["", " ", "И", "а" * 61, "Иван1", "Ivan_Petrov", "Иван!", "-Иван", "Иван-", "<b>x</b>", None])
def test_name_invalid(v):
    assert b.validate_name(v)[1] is not None

@pytest.mark.parametrize("v", ["+7 900 000-00-00", "8 (900) 123-45-67", "9001234567", "+1 (415) 555-2671", "+" + "1" * 15])
def test_phone_valid(v):
    assert b.validate_phone(v)[1] is None

@pytest.mark.parametrize("v", ["123456789", "1" * 16, "abc", "+7 900 abc 00 00", "79001234567+", "7+9001234567", "", None, "+7900123456a"])
def test_phone_invalid(v):
    assert b.validate_phone(v)[1] is not None

@pytest.mark.parametrize("v", ["Москва, ул. Ленина, д. 5, кв. 10", "самовывоз", "Самовывоз", "Pickup", "Санкт-Петербург Невский 1"])
def test_address_valid(v):
    assert b.validate_address(v)[1] is None

@pytest.mark.parametrize("v", ["", "abc", "ул 1", "aaaaaaaaaa", "!!!!!!!!!!", "12345678", "а" * 201, None, "..... ....."])
def test_address_invalid(v):
    assert b.validate_address(v)[1] is not None

def test_comment():
    assert b.validate_comment("") == ("", None)
    assert b.validate_comment("нет") == ("", None)
    assert b.validate_comment("Позвоните после 18:00")[1] is None
    assert b.validate_comment("а" * 500)[1] is None
    assert b.validate_comment("а" * 501)[1] is not None
    assert b.validate_comment(None)[1] is not None


# ---------- один размер ----------
def test_one_size_everywhere():
    assert not hasattr(b, "SIZES")
    cart = {}
    b.CARTS[1] = cart
    for pid in b.PRODUCTS:
        assert b.add_to_cart(1, pid)
    text = b.render_cart(b.get_cart(1))
    assert text.count("ONE SIZE") == len(b.PRODUCTS)
    for s in ("S,", " M,", " L,", "XL", "XXL"):
        assert s not in text


# ---------- корзина ----------
def test_cart_quantities():
    b.CARTS.clear()
    assert b.add_to_cart(1, "t1") and b.get_cart(1)["t1"]["qty"] == 1
    assert b.change_qty(1, "t1", +1) and b.get_cart(1)["t1"]["qty"] == 2
    assert b.change_qty(1, "t1", -1) and b.get_cart(1)["t1"]["qty"] == 1
    assert b.change_qty(1, "t1", -1) and "t1" not in b.get_cart(1)
    assert not b.change_qty(1, "t1", -1)  # уже нет

def test_cart_limit_20():
    b.CARTS.clear()
    for _ in range(25):
        b.add_to_cart(1, "t2")
    assert b.get_cart(1)["t2"]["qty"] == 20
    assert not b.change_qty(1, "t2", +1)
    assert b.get_cart(1)["t2"]["qty"] == 20

def test_invalid_pids_and_clean():
    b.CARTS.clear()
    for bad in ["zz", "", "t1|S", "../x", "t99", None, "T1"]:
        assert not b.add_to_cart(1, bad)
    assert b.get_cart(1) == {}
    dirty = {"a": {"id": "t1", "qty": -3}, "b": {"id": "nope", "qty": 2}, "c": {"id": "t2", "qty": 500},
             "d": {"id": "h1", "qty": True}, "e": "x", "f": {"id": "t3", "qty": 2}}
    assert b.clean_cart(dirty) == {"t2": {"id": "t2", "size": "ONE SIZE", "qty": 20},
                                   "t3": {"id": "t3", "size": "ONE SIZE", "qty": 2}}

@pytest.mark.asyncio
async def test_bad_callbacks_do_not_crash(h):
    for data in ["inc:", "inc:zzz", "dec:t1|M", "del:", "del:../..", "addp:", "addp:x9", "add:zzz", "size:t1:M",
                 "addhat:h1", "garbage", "inc:t1"]:
        await h.tap(data)
    assert b.get_cart(h.uid) == {}

@pytest.mark.asyncio
async def test_tap_inc_dec_del_via_handlers(h):
    await h.tap("addp:t1")
    await h.tap("inc:t1")
    assert b.get_cart(h.uid)["t1"]["qty"] == 2
    await h.tap("dec:t1")
    assert b.get_cart(h.uid)["t1"]["qty"] == 1
    await h.tap("del:t1")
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
    assert all("ONE SIZE" in c.caption for c in photos)


# ---------- оформление ----------
async def start_checkout(h):
    await h.tap("addp:t1")
    await h.tap("addp:t1")
    await h.tap("addp:h1")
    await h.tap("checkout")

@pytest.mark.asyncio
async def test_full_checkout_saves_and_notifies_admin(h):
    await start_checkout(h)
    await h.say("Иван Петров")
    await h.contact("+7 900 000-00-00")
    await h.say("Москва, ул. Ленина, д. 5")
    await h.say("<b>позвонить</b> & не стучать")
    summary = h.session.texts(h.uid)[-1]
    for part in ["ONE SIZE", "2 шт.", "3000 руб.", "1250 руб.", "Итого: 4250", "Иван Петров",
                 "+7 900 000-00-00", "Москва, ул. Ленина, д. 5", "&lt;b&gt;позвонить&lt;/b&gt; &amp; не стучать"]:
        assert part in summary, part
    await h.tap("confirm")
    orders = b.load_orders()
    assert len(orders) == 1
    o = orders[0]
    assert o["total"] == 4250 and o["name"] == "Иван Петров" and o["phone"] == "+7 900 000-00-00"
    assert all(i["size"] == "ONE SIZE" for i in o["items"]) and len(o["items"]) == 2
    admin = h.session.texts(999)
    assert len(admin) == 1 and "ONE SIZE" in admin[0] and "&lt;b&gt;" in admin[0] and "Новый заказ #0001" in admin[0]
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
    await h.say("+7 900 000-00-00")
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
    await h.say("Иван Петров"); await h.say("+79000000000"); await h.say("самовывоз"); await h.say("нет")
    await asyncio.gather(h.tap("confirm"), h.tap("confirm"), h.tap("confirm"))
    await h.tap("confirm")
    assert len(b.load_orders()) == 1
    assert len(h.session.texts(999)) == 1

@pytest.mark.asyncio
async def test_server_side_revalidation_on_confirm(h, monkeypatch):
    from aiogram.fsm.storage.base import StorageKey
    await start_checkout(h)
    await h.say("Иван Петров"); await h.say("+79000000000"); await h.say("самовывоз"); await h.say("нет")
    key = StorageKey(h.bot.id, h.uid, h.uid)
    await h.dp.storage.update_data(key, {"name": "<script>1</script>", "phone": "12"})  # подменённые данные
    await h.tap("confirm")
    assert b.load_orders() == []
    assert h.last_alert() and "проверку" in h.last_alert()

@pytest.mark.asyncio
async def test_confirm_with_tampered_cart_is_sanitized(h):
    await start_checkout(h)
    await h.say("Иван Петров"); await h.say("+79000000000"); await h.say("самовывоз"); await h.say("нет")
    b.CARTS[h.uid]["t1"]["qty"] = 9999
    b.CARTS[h.uid]["bad"] = {"id": "zzz", "qty": 1}
    await h.tap("confirm")
    o = b.load_orders()[0]
    assert [i["qty"] for i in o["items"] if i["id"] == "t1"] == [20]
    assert all(i["id"] in b.PRODUCTS for i in o["items"])

@pytest.mark.asyncio
async def test_confirm_without_state_is_ignored(h):
    await h.tap("addp:t1")
    await h.tap("confirm")
    assert b.load_orders() == []
