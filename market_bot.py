"""
Telegram-бот: безопасная площадка перепродажи (продажа / аукцион)

Установка:  pip install "aiogram>=3.7" aiosqlite
Запуск:     BOT_TOKEN=... ADMIN_IDS=123,456 SALT=любая_длинная_строка python market_bot.py
Токен берётся у @BotFather, свой ID можно узнать у @userinfobot.
"""
import asyncio, hashlib, html, logging, os, re, time

import aiosqlite
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           KeyboardButton, Message, ReplyKeyboardMarkup)

TOKEN = os.environ["BOT_TOKEN"]
ADMINS = {int(x) for x in os.environ.get("ADMIN_IDS", "").split(",") if x.strip()}
SALT = os.environ.get("SALT", "change-me")
CUR = "₽"
CATS = {"clothes": "👕 Одежда", "tech": "📱 Техника"}
# у каждой категории свой уточняющий вопрос
EXTRA_Q = {"clothes": "Размер и состояние (например: M, как новое):",
           "tech": "Модель, состояние и гарантия (например: iPhone 13 128 ГБ, без царапин, гарантия 3 мес.):"}
MAX_STRIKES = 3            # после 3 нарушений — бан
NEWBIE_DEALS = 3           # сколько успешных сделок нужно для снятия лимита
NEWBIE_MAX_PRICE = 30000   # лимит цены для новых продавцов
SNIPE_WINDOW = 120         # ставка в последние 2 минуты продлевает аукцион на 2 минуты
# действие: (макс. раз, окно в секундах) — превышение = нарушение
LIMITS = {"item": (5, 3600), "bid": (10, 60), "buy": (5, 600), "report": (10, 3600), "bad": (3, 3600), "edit": (10, 3600)}
# ссылки, контакты, предоплата, крипта — типичные признаки мошенников
BAD = re.compile(
    r"(https?://|t\.me/|www\.|@\w{3,}|\+?\d[\d\s\-()]{8,}|предоплат|на карт[уы]|вне (бота|площадки)|"
    r"в личк|whatsapp|ватсап|usdt|крипт|western union)", re.I)

bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
router = Router()
db: aiosqlite.Connection
last_msg: dict[int, float] = {}

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
 id INTEGER PRIMARY KEY, username TEXT, verified INTEGER DEFAULT 0, phone_hash TEXT UNIQUE,
 rating_sum INTEGER DEFAULT 0, rating_cnt INTEGER DEFAULT 0, strikes INTEGER DEFAULT 0,
 frozen_until INTEGER DEFAULT 0, banned INTEGER DEFAULT 0, created INTEGER);
CREATE TABLE IF NOT EXISTS items(
 id INTEGER PRIMARY KEY AUTOINCREMENT, seller_id INTEGER, title TEXT, descr TEXT, photo TEXT,
 kind TEXT, price INTEGER, step INTEGER DEFAULT 0, end_ts INTEGER DEFAULT 0,
 cur_bid INTEGER, cur_bidder INTEGER, status TEXT DEFAULT 'active', created INTEGER,
 category TEXT DEFAULT 'clothes', extra TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS deals(
 id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER, buyer_id INTEGER, seller_id INTEGER,
 price INTEGER, status TEXT DEFAULT 'open', created INTEGER);
CREATE TABLE IF NOT EXISTS reports(item_id INTEGER, reporter_id INTEGER, PRIMARY KEY(item_id, reporter_id));
CREATE TABLE IF NOT EXISTS events(user_id INTEGER, kind TEXT, ts INTEGER);
"""


# ───────────── БД-помощники ─────────────
async def fetch(sql, args=()):
    cur = await db.execute(sql, args)
    return await cur.fetchall()


async def one(sql, args=()):
    rows = await fetch(sql, args)
    return rows[0] if rows else None


async def run(sql, args=()):
    cur = await db.execute(sql, args)
    await db.commit()
    return cur


async def get_user(tg):
    r = await one("SELECT * FROM users WHERE id=?", (tg.id,))
    if not r:
        await run("INSERT INTO users(id,username,created) VALUES(?,?,?)", (tg.id, tg.username, int(time.time())))
        return await one("SELECT * FROM users WHERE id=?", (tg.id,))
    if r["username"] != tg.username:
        await run("UPDATE users SET username=? WHERE id=?", (tg.username, tg.id))
    return r


async def is_verified(uid):
    u = await one("SELECT verified, username FROM users WHERE id=?", (uid,))
    return bool(u and u["verified"] and u["username"])


async def is_newbie(uid):
    r = await one("SELECT COUNT(*) c FROM deals WHERE seller_id=? AND status IN ('done','rated')", (uid,))
    return r["c"] < NEWBIE_DEALS


async def notify_admins(text):
    for a in ADMINS:
        try:
            await bot.send_message(a, text)
        except Exception:
            pass


# ───────────── Защита от мошенников ─────────────
async def add_strike(uid, reason, hours=1):
    """Нарушение: заморозка аккаунта, а после MAX_STRIKES — бан."""
    await run("UPDATE users SET strikes=strikes+1 WHERE id=?", (uid,))
    u = await one("SELECT strikes FROM users WHERE id=?", (uid,))
    if u["strikes"] >= MAX_STRIKES:
        await run("UPDATE users SET banned=1 WHERE id=?", (uid,))
        action = "БАН"
    else:
        await run("UPDATE users SET frozen_until=? WHERE id=?", (int(time.time() + hours * 3600), uid))
        action = f"заморозка на {hours} ч"
    await notify_admins(f"⚠️ user {uid}: {reason} → {action} (нарушений: {u['strikes']})")


async def too_many(uid, kind):
    """Считает действия пользователя; при превышении лимита — нарушение."""
    n, window = LIMITS[kind]
    now = int(time.time())
    await run("INSERT INTO events VALUES(?,?,?)", (uid, kind, now))
    r = await one("SELECT COUNT(*) c FROM events WHERE user_id=? AND kind=? AND ts>?", (uid, kind, now - window))
    if r["c"] > n:
        await add_strike(uid, f"подозрительная активность: {kind}")
        return True
    return False


async def bad_content(m: Message):
    await too_many(m.from_user.id, "bad")
    await m.answer("🚫 Нельзя указывать ссылки, телефоны, @username, просить предоплату или уводить сделку "
                   "из бота. Перепишите текст.")


class Guard(BaseMiddleware):
    """Антифлуд + блокировка забаненных и замороженных."""

    async def __call__(self, handler, event, data):
        user = event.from_user
        if user is None or user.id in ADMINS:
            return await handler(event, data)
        now = time.time()
        is_cb = isinstance(event, CallbackQuery)
        if now - last_msg.get(user.id, 0) < 0.6:
            if is_cb:
                await event.answer()
            return
        last_msg[user.id] = now
        u = await get_user(user)
        if u["banned"]:
            return
        if u["frozen_until"] > now:
            txt = f"⏳ Аккаунт временно ограничен из-за подозрительной активности. Осталось ~{int((u['frozen_until'] - now) // 60) + 1} мин."
            if is_cb:
                await event.answer(txt, show_alert=True)
            else:
                await event.answer(txt)
            return
        return await handler(event, data)


# ───────────── Интерфейс ─────────────
MENU = ReplyKeyboardMarkup(resize_keyboard=True, keyboard=[
    [KeyboardButton(text="🛍 Лента"), KeyboardButton(text="➕ Продать")],
    [KeyboardButton(text="👤 Профиль"), KeyboardButton(text="🛡 Верификация")],
    [KeyboardButton(text="📦 Мои объявления")]])


def stars(u):
    return f"{u['rating_sum'] / u['rating_cnt']:.1f}⭐ ({u['rating_cnt']})" if u["rating_cnt"] else "нет отзывов"


def card(it, seller):
    if it["kind"] == "sale":
        price = f"💰 {it['price']} {CUR}"
    else:
        left = max(0, it["end_ts"] - int(time.time())) // 60
        price = (f"🔨 Аукцион\nТекущая цена: {it['cur_bid'] or it['price']} {CUR} (шаг {it['step']} {CUR})\n"
                 f"До конца: {left // 60} ч {left % 60} мин")
    return (f"{CATS.get(it['category'], '')}\n<b>{html.escape(it['title'])}</b>\n"
            f"{html.escape(it['descr'])}\n📋 {html.escape(it['extra'] or '—')}\n\n{price}\n"
            f"✅ Продавец верифицирован · {stars(seller)}")


def num(text):
    t = (text or "").strip().replace(" ", "")
    return int(t) if t.isdigit() and 0 < int(t) <= 10_000_000 else None


# ───────────── Старт, профиль, верификация ─────────────
@router.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Привет! Это безопасная площадка для перепродажи вещей: верификация, рейтинг продавцов, "
                   "защита от мошенников. Продавать и покупать можно после верификации.", reply_markup=MENU)


@router.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Отменено.", reply_markup=MENU)


@router.message(F.text == "👤 Профиль")
async def profile(m: Message, state: FSMContext):
    await state.clear()
    u = await one("SELECT * FROM users WHERE id=?", (m.from_user.id,))
    d = await one("SELECT COUNT(*) c FROM deals WHERE (seller_id=? OR buyer_id=?) AND status IN ('done','rated')",
                  (u["id"], u["id"]))
    await m.answer(f"👤 Ваш профиль\nВерификация: {'✅' if u['verified'] else '❌'}\nРейтинг: {stars(u)}\n"
                   f"Успешных сделок: {d['c']}\nНарушений: {u['strikes']}/{MAX_STRIKES}")


@router.message(F.text == "🛡 Верификация")
async def verify(m: Message, state: FSMContext):
    await state.clear()
    if await is_verified(m.from_user.id):
        return await m.answer("✅ Вы уже верифицированы.")
    if not m.from_user.username:
        return await m.answer("Сначала задайте @username в настройках Telegram — по нему участники сделки "
                              "связываются друг с другом. Потом вернитесь сюда.")
    kb = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True,
                             keyboard=[[KeyboardButton(text="📱 Отправить мой номер", request_contact=True)]])
    await m.answer("Нажмите кнопку, чтобы подтвердить номер. Один номер — один аккаунт. "
                   "Номер не хранится, только его хэш.", reply_markup=kb)


@router.message(F.contact)
async def got_contact(m: Message):
    uid, ct = m.from_user.id, m.contact
    if ct.user_id != uid:
        await add_strike(uid, "отправил чужой контакт при верификации")
        return await m.answer("Нужно отправить именно свой контакт.", reply_markup=MENU)
    h = hashlib.sha256((SALT + ct.phone_number.lstrip("+")).encode()).hexdigest()
    if await one("SELECT id FROM users WHERE phone_hash=? AND id!=?", (h, uid)):
        await notify_admins(f"⚠️ user {uid} пытался верифицироваться по номеру, уже занятому другим аккаунтом")
        return await m.answer("Этот номер уже привязан к другому аккаунту.", reply_markup=MENU)
    await run("UPDATE users SET verified=1, phone_hash=? WHERE id=?", (h, uid))
    await m.answer("✅ Верификация пройдена! Теперь можно покупать и продавать.", reply_markup=MENU)


# ───────────── Лента ─────────────
async def send_feed(target: Message, cat="all", offset=0):
    rows = await fetch("SELECT * FROM items WHERE status='active' AND (kind='sale' OR end_ts>?) "
                       "AND (?='all' OR category=?) ORDER BY id DESC LIMIT 5 OFFSET ?",
                       (int(time.time()), cat, cat, offset))
    if not rows:
        return await target.answer("Пока объявлений нет.")
    for it in rows:
        seller = await one("SELECT * FROM users WHERE id=?", (it["seller_id"],))
        main = (InlineKeyboardButton(text="🛒 Купить", callback_data=f"buy:{it['id']}") if it["kind"] == "sale"
                else InlineKeyboardButton(text="🔨 Сделать ставку", callback_data=f"bid:{it['id']}"))
        kb = InlineKeyboardMarkup(inline_keyboard=[[main, InlineKeyboardButton(text="🚩", callback_data=f"rep:{it['id']}")]])
        await target.answer_photo(it["photo"], caption=card(it, seller), reply_markup=kb)
    if len(rows) == 5:
        await target.answer("Показать ещё?", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬇️ Ещё", callback_data=f"feed:{cat}:{offset + 5}")]]))


@router.message(F.text == "🛍 Лента")
async def feed(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Выберите категорию:", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Все", callback_data="feed:all:0"),
        *[InlineKeyboardButton(text=t, callback_data=f"feed:{k}:0") for k, t in CATS.items()]]]))


@router.callback_query(F.data.startswith("feed:"))
async def feed_more(c: CallbackQuery):
    await c.answer()
    _, cat, off = c.data.split(":")
    await send_feed(c.message, cat, int(off))


# ───────────── Создание объявления ─────────────
class New(StatesGroup):
    title = State(); descr = State(); extra = State(); photo = State(); price = State(); step = State(); hours = State()


class EditExtra(StatesGroup):
    extra = State()


@router.message(F.text == "➕ Продать")
async def sell(m: Message, state: FSMContext):
    await state.clear()
    if not await is_verified(m.from_user.id):
        return await m.answer("Сначала пройдите верификацию: 🛡 Верификация")
    await m.answer("Как продаём?", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="💰 Продажа", callback_data="new:sale"),
        InlineKeyboardButton(text="🔨 Аукцион", callback_data="new:auction")]]))


@router.callback_query(F.data.startswith("new:"))
async def new_kind(c: CallbackQuery, state: FSMContext):
    await c.answer()
    if await too_many(c.from_user.id, "item"):
        return
    await state.update_data(kind=c.data[4:])
    await c.message.answer("Категория:", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t, callback_data=f"ncat:{k}") for k, t in CATS.items()]]))


@router.callback_query(F.data.startswith("ncat:"))
async def new_cat(c: CallbackQuery, state: FSMContext):
    await c.answer()
    if "kind" not in await state.get_data() or c.data[5:] not in CATS:
        return
    await state.update_data(category=c.data[5:])
    await state.set_state(New.title)
    await c.message.answer("Название товара (3–60 символов). Отмена: /cancel")


@router.message(New.title, F.text)
async def n_title(m: Message, state: FSMContext):
    t = m.text.strip()
    if not 3 <= len(t) <= 60:
        return await m.answer("От 3 до 60 символов.")
    if BAD.search(t):
        return await bad_content(m)
    await state.update_data(title=t)
    await state.set_state(New.descr)
    await m.answer("Описание: состояние, комплект, дефекты (до 600 символов):")


@router.message(New.descr, F.text)
async def n_descr(m: Message, state: FSMContext):
    t = m.text.strip()
    if not 10 <= len(t) <= 600:
        return await m.answer("От 10 до 600 символов.")
    if BAD.search(t):
        return await bad_content(m)
    await state.update_data(descr=t)
    d = await state.get_data()
    await state.set_state(New.extra)
    await m.answer(EXTRA_Q[d["category"]])


@router.message(New.extra, F.text)
async def n_extra(m: Message, state: FSMContext):
    t = m.text.strip()
    if not 2 <= len(t) <= 100:
        return await m.answer("От 2 до 100 символов.")
    if BAD.search(t):
        return await bad_content(m)
    await state.update_data(extra=t)
    await state.set_state(New.photo)
    await m.answer("Пришлите одно реальное фото товара:")


@router.message(New.photo, F.photo)
async def n_photo(m: Message, state: FSMContext):
    await state.update_data(photo=m.photo[-1].file_id)
    data = await state.get_data()
    await state.set_state(New.price)
    await m.answer(f"{'Цена' if data['kind'] == 'sale' else 'Стартовая цена'} в {CUR} (число):")


@router.message(New.price, F.text)
async def n_price(m: Message, state: FSMContext):
    p = num(m.text)
    if not p:
        return await m.answer("Введите целое число.")
    if p > NEWBIE_MAX_PRICE and await is_newbie(m.from_user.id):
        return await m.answer(f"Пока у вас меньше {NEWBIE_DEALS} успешных сделок, лимит цены — {NEWBIE_MAX_PRICE} {CUR}.")
    await state.update_data(price=p)
    if (await state.get_data())["kind"] == "sale":
        return await finish_item(m, state)
    await state.set_state(New.step)
    await m.answer(f"Шаг ставки в {CUR}:")


@router.message(New.step, F.text)
async def n_step(m: Message, state: FSMContext):
    s = num(m.text)
    if not s:
        return await m.answer("Введите целое число.")
    await state.update_data(step=s)
    await state.set_state(New.hours)
    await m.answer("Длительность аукциона в часах (1–168):")


@router.message(New.hours, F.text)
async def n_hours(m: Message, state: FSMContext):
    h = num(m.text)
    if not h or h > 168:
        return await m.answer("Число от 1 до 168.")
    await state.update_data(hours=h)
    await finish_item(m, state)


async def finish_item(m: Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    end = int(time.time()) + d.get("hours", 0) * 3600 if d["kind"] == "auction" else 0
    cur = await run("INSERT INTO items(seller_id,title,descr,photo,kind,price,step,end_ts,created,category,extra) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (m.from_user.id, d["title"], d["descr"], d["photo"], d["kind"], d["price"],
                     d.get("step", 0), end, int(time.time()), d["category"], d["extra"]))
    await m.answer(f"✅ Объявление #{cur.lastrowid} опубликовано.", reply_markup=MENU)


# ───────────── Мои объявления / смена категории ─────────────
@router.message(F.text == "📦 Мои объявления")
async def my_items(m: Message, state: FSMContext):
    await state.clear()
    rows = await fetch("SELECT * FROM items WHERE seller_id=? AND status='active' ORDER BY id DESC LIMIT 10",
                       (m.from_user.id,))
    if not rows:
        return await m.answer("У вас нет активных объявлений.")
    for it in rows:
        await m.answer(f"#{it['id']} <b>{html.escape(it['title'])}</b>\nКатегория: {CATS[it['category']]}",
                       reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                           InlineKeyboardButton(text="🔄 Сменить категорию", callback_data=f"chcat:{it['id']}"),
                           InlineKeyboardButton(text="❌ Снять", callback_data=f"del:{it['id']}")]]))


async def own_active(c: CallbackQuery, iid):
    it = await one("SELECT * FROM items WHERE id=?", (iid,))
    if not it or it["seller_id"] != c.from_user.id or it["status"] != "active":
        await c.answer("Недоступно.", show_alert=True)
        return None
    return it


@router.callback_query(F.data.startswith("chcat:"))
async def change_cat(c: CallbackQuery):
    iid = int(c.data[6:])
    if not await own_active(c, iid):
        return
    await c.answer()
    await c.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t, callback_data=f"setcat:{iid}:{k}") for k, t in CATS.items()]]))


@router.callback_query(F.data.startswith("setcat:"))
async def set_cat(c: CallbackQuery, state: FSMContext):
    _, iid, cat = c.data.split(":")
    it = await own_active(c, int(iid))
    if not it or cat not in CATS or await too_many(c.from_user.id, "edit"):
        return
    await run("UPDATE items SET category=? WHERE id=?", (cat, it["id"]))
    await c.answer("Категория изменена.")
    await c.message.edit_text(f"#{it['id']} <b>{html.escape(it['title'])}</b>\nКатегория: {CATS[cat]}")
    await state.set_state(EditExtra.extra)
    await state.update_data(iid=it["id"])
    await c.message.answer("Обновите уточнение под новую категорию.\n" + EXTRA_Q[cat])


@router.message(EditExtra.extra, F.text)
async def edit_extra(m: Message, state: FSMContext):
    t = m.text.strip()
    if not 2 <= len(t) <= 100:
        return await m.answer("От 2 до 100 символов.")
    if BAD.search(t):
        return await bad_content(m)
    iid = (await state.get_data())["iid"]
    await run("UPDATE items SET extra=? WHERE id=? AND seller_id=?", (t, iid, m.from_user.id))
    await state.clear()
    await m.answer("✅ Обновлено.", reply_markup=MENU)


@router.callback_query(F.data.startswith("del:"))
async def del_item(c: CallbackQuery):
    it = await own_active(c, int(c.data[4:]))
    if not it:
        return
    if it["cur_bidder"]:
        return await c.answer("Нельзя снять лот, на который уже есть ставки.", show_alert=True)
    await run("UPDATE items SET status='removed' WHERE id=?", (it["id"],))
    await c.answer("Снято.")
    await c.message.edit_text(f"#{it['id']} снято с публикации.")


# ───────────── Покупка ─────────────
async def create_deal(it, buyer_id, price):
    cur = await run("INSERT INTO deals(item_id,buyer_id,seller_id,price,created) VALUES(?,?,?,?,?)",
                    (it["id"], buyer_id, it["seller_id"], price, int(time.time())))
    did = cur.lastrowid
    b = await one("SELECT username FROM users WHERE id=?", (buyer_id,))
    s = await one("SELECT username FROM users WHERE id=?", (it["seller_id"],))
    tips = ("🛡 Безопасность: встречайтесь в людных местах, проверяйте товар до оплаты, не отправляйте "
            "предоплату и не переходите по чужим ссылкам. При проблемах жмите «Проблема».")
    title = html.escape(it["title"])
    await bot.send_message(it["seller_id"], f"🎉 «{title}» куплен за {price} {CUR}.\nПокупатель: @{b['username']}\n\n{tips}")
    await bot.send_message(buyer_id, f"🛒 «{title}» — {price} {CUR}.\nПродавец: @{s['username']}\n\n{tips}",
                           reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                               InlineKeyboardButton(text="✅ Получил(а), всё ок", callback_data=f"dok:{did}"),
                               InlineKeyboardButton(text="⚠️ Проблема", callback_data=f"dbad:{did}")]]))


@router.callback_query(F.data.startswith("buy:"))
async def buy(c: CallbackQuery):
    uid, iid = c.from_user.id, int(c.data[4:])
    if not await is_verified(uid):
        return await c.answer("Сначала пройдите верификацию.", show_alert=True)
    if await too_many(uid, "buy"):
        return await c.answer("Слишком много покупок подряд.", show_alert=True)
    it = await one("SELECT * FROM items WHERE id=?", (iid,))
    if not it or it["status"] != "active" or it["kind"] != "sale":
        return await c.answer("Товар недоступен.", show_alert=True)
    if it["seller_id"] == uid:
        return await c.answer("Это ваше объявление.", show_alert=True)
    r = await run("UPDATE items SET status='sold' WHERE id=? AND status='active'", (iid,))
    if r.rowcount == 0:
        return await c.answer("Товар уже купили.", show_alert=True)
    await c.answer("Готово! Детали в личном сообщении.")
    await create_deal(it, uid, it["price"])


@router.callback_query(F.data.startswith("dok:"))
async def deal_ok(c: CallbackQuery):
    d = await one("SELECT * FROM deals WHERE id=?", (int(c.data[4:]),))
    if not d or d["buyer_id"] != c.from_user.id or d["status"] != "open":
        return await c.answer("Недоступно.", show_alert=True)
    await run("UPDATE deals SET status='done' WHERE id=?", (d["id"],))
    await c.answer()
    await c.message.edit_text("Оцените продавца:", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=f"{n}⭐", callback_data=f"rate:{d['id']}:{n}") for n in range(1, 6)]]))


@router.callback_query(F.data.startswith("rate:"))
async def rate(c: CallbackQuery):
    _, did, n = c.data.split(":")
    d = await one("SELECT * FROM deals WHERE id=?", (int(did),))
    if not d or d["buyer_id"] != c.from_user.id or d["status"] != "done":
        return await c.answer("Недоступно.", show_alert=True)
    await run("UPDATE deals SET status='rated' WHERE id=?", (d["id"],))
    await run("UPDATE users SET rating_sum=rating_sum+?, rating_cnt=rating_cnt+1 WHERE id=?", (int(n), d["seller_id"]))
    await c.answer()
    await c.message.edit_text(f"Спасибо! Оценка: {n}⭐")


@router.callback_query(F.data.startswith("dbad:"))
async def deal_bad(c: CallbackQuery):
    d = await one("SELECT * FROM deals WHERE id=?", (int(c.data[5:]),))
    if not d or d["buyer_id"] != c.from_user.id or d["status"] != "open":
        return await c.answer("Недоступно.", show_alert=True)
    await run("UPDATE deals SET status='dispute' WHERE id=?", (d["id"],))
    await notify_admins(f"⚠️ Спор по сделке #{d['id']}: покупатель {d['buyer_id']}, продавец {d['seller_id']}, "
                        f"товар #{d['item_id']}. Решение: /ban ID или /freeze ID часы")
    await c.answer()
    await c.message.edit_text("Жалоба передана модераторам. Мы разберёмся.")


# ───────────── Аукцион ─────────────
class Bid(StatesGroup):
    amount = State()


def min_bid(it):
    return it["cur_bid"] + it["step"] if it["cur_bid"] else it["price"]


@router.callback_query(F.data.startswith("bid:"))
async def bid_start(c: CallbackQuery, state: FSMContext):
    uid, iid = c.from_user.id, int(c.data[4:])
    if not await is_verified(uid):
        return await c.answer("Сначала пройдите верификацию.", show_alert=True)
    it = await one("SELECT * FROM items WHERE id=?", (iid,))
    if not it or it["status"] != "active" or it["end_ts"] <= time.time():
        return await c.answer("Аукцион завершён.", show_alert=True)
    if it["seller_id"] == uid:
        return await c.answer("Нельзя делать ставки на свой лот.", show_alert=True)
    await c.answer()
    await state.set_state(Bid.amount)
    await state.update_data(iid=iid)
    await c.message.answer(f"Минимальная ставка: {min_bid(it)} {CUR}. Введите сумму (отмена: /cancel):")


@router.message(Bid.amount, F.text)
async def bid_amount(m: Message, state: FSMContext):
    uid = m.from_user.id
    a = num(m.text)
    if not a:
        return await m.answer("Введите целое число.")
    iid = (await state.get_data())["iid"]
    it = await one("SELECT * FROM items WHERE id=?", (iid,))
    if not it or it["status"] != "active" or it["end_ts"] <= time.time():
        await state.clear()
        return await m.answer("Аукцион уже завершён.", reply_markup=MENU)
    if await too_many(uid, "bid"):
        await state.clear()
        return
    lo = min_bid(it)
    if a < lo:
        return await m.answer(f"Минимум {lo} {CUR}.")
    if a > lo * 10:
        return await m.answer("Ставка более чем в 10 раз выше минимальной — проверьте сумму.")
    new_end = it["end_ts"] + SNIPE_WINDOW if it["end_ts"] - time.time() < SNIPE_WINDOW else it["end_ts"]
    r = await run("UPDATE items SET cur_bid=?, cur_bidder=?, end_ts=? WHERE id=? AND status='active' "
                  "AND IFNULL(cur_bid,0)=IFNULL(?,0)", (a, uid, new_end, iid, it["cur_bid"]))
    await state.clear()
    if r.rowcount == 0:
        return await m.answer("Кто-то успел раньше. Попробуйте снова.", reply_markup=MENU)
    await m.answer(f"✅ Ваша ставка {a} {CUR} принята.", reply_markup=MENU)
    if it["cur_bidder"] and it["cur_bidder"] != uid:
        try:
            await bot.send_message(it["cur_bidder"], f"Вашу ставку на «{html.escape(it['title'])}» перебили: теперь {a} {CUR}.")
        except Exception:
            pass


async def closer():
    """Фоновая задача: закрывает завершённые аукционы."""
    while True:
        try:
            for it in await fetch("SELECT * FROM items WHERE kind='auction' AND status='active' AND end_ts<=?",
                                  (int(time.time()),)):
                if it["cur_bidder"]:
                    r = await run("UPDATE items SET status='sold' WHERE id=? AND status='active'", (it["id"],))
                    if r.rowcount:
                        await create_deal(it, it["cur_bidder"], it["cur_bid"])
                else:
                    await run("UPDATE items SET status='closed' WHERE id=? AND status='active'", (it["id"],))
                    await bot.send_message(it["seller_id"], f"Аукцион «{html.escape(it['title'])}» завершён без ставок.")
        except Exception:
            logging.exception("closer")
        await asyncio.sleep(20)


# ───────────── Жалобы и админка ─────────────
@router.callback_query(F.data.startswith("rep:"))
async def report(c: CallbackQuery):
    uid, iid = c.from_user.id, int(c.data[4:])
    if not await is_verified(uid):
        return await c.answer("Жаловаться могут верифицированные пользователи.", show_alert=True)
    if await too_many(uid, "report"):
        return
    it = await one("SELECT * FROM items WHERE id=?", (iid,))
    if not it or it["seller_id"] == uid:
        return await c.answer("Недоступно.", show_alert=True)
    await run("INSERT OR IGNORE INTO reports VALUES(?,?)", (iid, uid))
    n = (await one("SELECT COUNT(*) c FROM reports WHERE item_id=?", (iid,)))["c"]
    await c.answer("Жалоба принята.", show_alert=True)
    if n >= 3 and it["status"] == "active":
        await run("UPDATE items SET status='removed' WHERE id=?", (iid,))
        await add_strike(it["seller_id"], f"3 жалобы на объявление #{iid}", hours=24)


def admin_only(m: Message):
    return m.from_user.id in ADMINS


@router.message(Command("ban"), admin_only)
async def a_ban(m: Message, command: CommandObject):
    await run("UPDATE users SET banned=1 WHERE id=?", (int(command.args),))
    await m.answer("Забанен.")


@router.message(Command("unban"), admin_only)
async def a_unban(m: Message, command: CommandObject):
    await run("UPDATE users SET banned=0, frozen_until=0, strikes=0 WHERE id=?", (int(command.args),))
    await m.answer("Разбанен.")


@router.message(Command("freeze"), admin_only)
async def a_freeze(m: Message, command: CommandObject):
    uid, hours = command.args.split()
    await run("UPDATE users SET frozen_until=? WHERE id=?", (int(time.time() + float(hours) * 3600), int(uid)))
    await m.answer("Заморожен.")


@router.message(Command("remove"), admin_only)
async def a_remove(m: Message, command: CommandObject):
    await run("UPDATE items SET status='removed' WHERE id=?", (int(command.args),))
    await m.answer("Объявление снято.")


@router.message(Command("stats"), admin_only)
async def a_stats(m: Message):
    u = (await one("SELECT COUNT(*) c FROM users WHERE verified=1"))["c"]
    i = (await one("SELECT COUNT(*) c FROM items WHERE status='active'"))["c"]
    d = (await one("SELECT COUNT(*) c FROM deals"))["c"]
    await m.answer(f"Верифицировано: {u}\nАктивных объявлений: {i}\nСделок: {d}")


async def main():
    global db
    logging.basicConfig(level=logging.INFO)
    db = await aiosqlite.connect("market.db")
    db.row_factory = aiosqlite.Row
    await db.executescript(SCHEMA)
    for col in ("category TEXT DEFAULT 'clothes'", "extra TEXT DEFAULT ''"):  # миграция старой базы
        try:
            await db.execute(f"ALTER TABLE items ADD COLUMN {col}")
            await db.commit()
        except Exception:
            pass
    dp = Dispatcher(storage=MemoryStorage())
    dp.message.outer_middleware(Guard())
    dp.callback_query.outer_middleware(Guard())
    dp.include_router(router)
    asyncio.create_task(closer())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
