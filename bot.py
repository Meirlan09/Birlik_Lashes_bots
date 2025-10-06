#!/usr/bin/env python3
"""
Birlik_Lashes Booking Bot v2
Features:
- Slots: 16:30, 18:30, 20:30 (workday 16:30-22:00, 2h interval)
- Prevents double-booking by hiding occupied slots
- Saves bookings to SQLite with 'reminded' flag
- Sends admin notifications on new bookings (ADMIN_ID env)
- Sends user reminder 1 hour before appointment (uses Asia/Almaty timezone)
- Designed to run 24/7 on Render/Railway
"""
import os
import logging
from datetime import datetime, timedelta, time as dtime
import asyncio
import aiosqlite

from aiogram import Bot, Dispatcher, types, executor
from aiogram.contrib.fsm_storage.memory import MemoryStorage
from aiogram.dispatcher import FSMContext
from aiogram.dispatcher.filters.state import State, StatesGroup

# timezone
try:
    from zoneinfo import ZoneInfo
    LOCAL_TZ = ZoneInfo("Asia/Almaty")
except Exception:
    # fallback to UTC if zoneinfo not available (not recommended)
    from datetime import timezone
    LOCAL_TZ = timezone.utc

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "8309186253"))
DB_FILE = "bookings.db"

if not BOT_TOKEN:
    raise SystemExit("Set BOT_TOKEN env variable before starting the bot")

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(bot, storage=MemoryStorage())

# services
SERVICES = [
    "Ламинирование ресниц",
    "Ламинирование бровей",
    "Комбо ЛАМИ"
]

# fixed slots (2-hour interval starting 16:30)
TIMESLOTS = ["16:30", "18:30", "20:30"]

# ---------- DB ----------
async def init_db():
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS bookings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                user_name TEXT,
                phone TEXT,
                service TEXT,
                date TEXT,
                time TEXT,
                status TEXT,
                reminded INTEGER DEFAULT 0,
                created_at TEXT
            )
        """)
        await db.commit()

# run init
asyncio.get_event_loop().run_until_complete(init_db())

async def add_booking(user_id, user_name, phone, service, date, time_):
    created = datetime.utcnow().isoformat()
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute(
            "INSERT INTO bookings (user_id, user_name, phone, service, date, time, status, reminded, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (user_id, user_name, phone, service, date, time_, "confirmed", 0, created)
        )
        await db.commit()
        return cur.lastrowid

async def is_slot_taken(date_iso, time_):
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute("SELECT COUNT(1) FROM bookings WHERE date = ? AND time = ? AND status = 'confirmed'", (date_iso, time_))
        row = await cur.fetchone()
        return row[0] > 0

async def get_user_bookings(user_id):
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute("SELECT id, service, date, time, status FROM bookings WHERE user_id = ? ORDER BY date, time", (user_id,))
        rows = await cur.fetchall()
        return rows

async def get_booking_by_id(booking_id):
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute("SELECT id, user_id, user_name, phone, service, date, time, status, reminded FROM bookings WHERE id = ?", (booking_id,))
        row = await cur.fetchone()
        return row

async def cancel_booking(booking_id):
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("UPDATE bookings SET status = ? WHERE id = ?", ("cancelled", booking_id))
        await db.commit()

async def mark_reminded(booking_id):
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("UPDATE bookings SET reminded = 1 WHERE id = ?", (booking_id,))
        await db.commit()

async def list_all_bookings():
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute("SELECT id, user_id, user_name, phone, service, date, time, status, reminded, created_at FROM bookings ORDER BY date, time")
        rows = await cur.fetchall()
        return rows

# ---------- FSM ----------
class BookingStates(StatesGroup):
    choose_service = State()
    choose_date = State()
    choose_time = State()
    enter_name = State()
    enter_phone = State()

# ---------- Keyboards ----------
def services_kb():
    kb = types.InlineKeyboardMarkup()
    for s in SERVICES:
        kb.add(types.InlineKeyboardButton(s, callback_data=f"service|{s}"))
    kb.add(types.InlineKeyboardButton("Отмена", callback_data="cancel_flow"))
    return kb

def dates_kb(days=14):
    kb = types.InlineKeyboardMarkup(row_width=3)
    today = datetime.now(LOCAL_TZ).date()
    for i in range(days):
        d = today + timedelta(days=i)
        label = d.strftime("%d.%m (%a)")
        kb.insert(types.InlineKeyboardButton(label, callback_data=f"date|{d.isoformat()}"))
    kb.add(types.InlineKeyboardButton("Назад", callback_data="back_to_services"))
    kb.add(types.InlineKeyboardButton("Отмена", callback_data="cancel_flow"))
    return kb

async def times_kb_async(date_iso):
    kb = types.InlineKeyboardMarkup(row_width=3)
    for t in TIMESLOTS:
        taken = await is_slot_taken(date_iso, t)
        if not taken:
            kb.insert(types.InlineKeyboardButton(t, callback_data=f"time|{date_iso}|{t}"))
    if not any(True for _ in kb.inline_keyboard):
        kb.add(types.InlineKeyboardButton("Нет доступных слотов", callback_data="no_slots"))
    kb.add(types.InlineKeyboardButton("Назад", callback_data="back_to_dates"))
    kb.add(types.InlineKeyboardButton("Отмена", callback_data="cancel_flow"))
    return kb

def booking_action_kb(booking_id):
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("Отменить запись", callback_data=f"cancel|{booking_id}"))
    return kb

# ---------- Handlers ----------
@dp.message_handler(commands=["start", "help"])
async def cmd_start(message: types.Message):
    text = (
        "Привет! Это бот записи студии <b>Birlik_Lashes</b>.\n\n"
        "Команды:\n"
        "/book — записаться\n"
        "/mybookings — мои записи\n"
    )
    await message.answer(text, parse_mode="HTML")

@dp.message_handler(commands=["book"])
async def cmd_book(message: types.Message):
    await BookingStates.choose_service.set()
    await message.answer("Выберите услугу:", reply_markup=services_kb())

@dp.callback_query_handler(lambda c: c.data and c.data.startswith("service|"), state=BookingStates.choose_service)
async def process_service_cb(callback: types.CallbackQuery, state: FSMContext):
    service = callback.data.split("|", 1)[1]
    await state.update_data(service=service)
    await BookingStates.choose_date.set()
    await callback.message.edit_text(f"Услуга: <b>{service}</b>\nВыберите дату:", parse_mode="HTML", reply_markup=dates_kb())
    await callback.answer()

@dp.callback_query_handler(lambda c: c.data == "back_to_services", state="*")
async def back_to_services(callback: types.CallbackQuery, state: FSMContext):
    await BookingStates.choose_service.set()
    await callback.message.edit_text("Выберите услугу:", reply_markup=services_kb())
    await callback.answer()

@dp.callback_query_handler(lambda c: c.data and c.data.startswith("date|"), state=BookingStates.choose_date)
async def process_date_cb(callback: types.CallbackQuery, state: FSMContext):
    date_iso = callback.data.split("|", 1)[1]
    await state.update_data(date=date_iso)
    await BookingStates.choose_time.set()
    kb = await times_kb_async(date_iso)
    await callback.message.edit_text(f"Дата: <b>{date_iso}</b>\nВыберите время:", parse_mode="HTML", reply_markup=kb)
    await callback.answer()

@dp.callback_query_handler(lambda c: c.data and c.data.startswith("time|"), state=BookingStates.choose_time)
async def process_time_cb(callback: types.CallbackQuery, state: FSMContext):
    _, date_iso, time_ = callback.data.split("|")
    data = await state.get_data()
    service = data.get("service")
    await state.update_data(time=time_)
    await BookingStates.enter_name.set()
    await callback.message.edit_text(f"Подтвердите:\nУслуга: <b>{service}</b>\nДата: <b>{date_iso}</b>\nВремя: <b>{time_}</b>\n\nВведите ваше имя:", parse_mode="HTML")
    await callback.answer()

@dp.message_handler(state=BookingStates.enter_name, content_types=types.ContentTypes.TEXT)
async def process_name(message: types.Message, state: FSMContext):
    name = message.text.strip()
    if len(name) < 1 or len(name) > 100:
        await message.reply("Имя должно быть от 1 до 100 символов. Повторите.")
        return
    await state.update_data(user_name=name)
    await BookingStates.enter_phone.set()
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    kb.add(types.KeyboardButton("Отправить контакт", request_contact=True))
    await message.answer("Отправьте, пожалуйста, ваш номер телефона (формат +7... или 8...). Вы можете нажать кнопку 'Отправить контакт' или ввести номер вручную.", reply_markup=kb)

@dp.message_handler(content_types=types.ContentTypes.CONTACT, state=BookingStates.enter_phone)
async def contact_received(message: types.Message, state: FSMContext):
    phone = message.contact.phone_number
    await state.update_data(phone=phone)
    await finalize_booking(message, state)

@dp.message_handler(state=BookingStates.enter_phone, content_types=types.ContentTypes.TEXT)
async def phone_text(message: types.Message, state: FSMContext):
    phone = message.text.strip()
    digits = "".join([c for c in phone if c.isdigit()])
    if len(digits) < 6:
        await message.reply("Похоже, номер неверный. Введите корректный номер.")
        return
    await state.update_data(phone=phone)
    await finalize_booking(message, state)

async def finalize_booking(message_or_cb, state: FSMContext):
    data = await state.get_data()
    user = message_or_cb.from_user
    user_id = user.id
    user_name = data.get("user_name")
    phone = data.get("phone")
    service = data.get("service")
    date_iso = data.get("date")
    time_ = data.get("time")

    # Safety: re-check slot availability before saving
    taken = await is_slot_taken(date_iso, time_)
    if taken:
        # inform user and let them pick another
        await message_or_cb.answer("К сожалению, этот слот уже заняли. Выберите другую дату/время: /book")
        await state.finish()
        return

    booking_id = await add_booking(user_id, user_name, phone, service, date_iso, time_)

    # notify user
    text = (
        f"✅ Ваша запись подтверждена!\n\n"
        f"Номер записи: <b>{booking_id}</b>\n"
        f"Студия: Birlik_Lashes\n"
        f"Услуга: {service}\n"
        f"Дата: {date_iso}\n"
        f"Время: {time_}\n"
        f"Имя: {user_name}\n"
        f"Телефон: {phone}\n\n"
        "Если нужно отменить — нажмите кнопку ниже или используйте /mybookings"
    )
    if isinstance(message_or_cb, types.CallbackQuery):
        await message_or_cb.message.edit_text(text, parse_mode="HTML", reply_markup=booking_action_kb(booking_id))
        await message_or_cb.answer()
    else:
        await message_or_cb.answer(text, parse_mode="HTML", reply_markup=booking_action_kb(booking_id))

    # notify admin
    if ADMIN_ID:
        try:
            admin_text = f"Новая запись #{booking_id}\nСтудия: Birlik_Lashes\nУслуга: {service}\nДата: {date_iso} {time_}\nИмя: {user_name}\nТелефон: {phone}\nПользователь: @{user.username if user.username else user.id}"
            await bot.send_message(ADMIN_ID, admin_text)
        except Exception as e:
            logging.exception("Failed to notify admin: %s", e)

    await state.finish()

@dp.callback_query_handler(lambda c: c.data == "no_slots", state="*")
async def no_slots_cb(callback: types.CallbackQuery):
    await callback.answer("На эту дату нет доступных слотов. Выберите другую дату.", show_alert=True)

@dp.callback_query_handler(lambda c: c.data == "cancel_flow", state="*")
async def cancel_flow(callback: types.CallbackQuery, state: FSMContext):
    await state.finish()
    await callback.message.edit_text("Запись отменена. Если хотите — можно начать заново: /book")
    await callback.answer()

@dp.callback_query_handler(lambda c: c.data == "back_to_dates", state=BookingStates.choose_time)
async def back_to_dates(callback: types.CallbackQuery, state: FSMContext):
    await BookingStates.choose_date.set()
    await callback.message.edit_text("Выберите дату:", reply_markup=dates_kb())
    await callback.answer()

@dp.message_handler(commands=["mybookings"])
async def cmd_mybookings(message: types.Message):
    rows = await get_user_bookings(message.from_user.id)
    if not rows:
        await message.reply("У вас пока нет записей.")
        return
    for r in rows:
        bid, service, date, time, status = r
        text = f"#{bid} — {service}\n{date} {time}\nСтатус: {status}"
        await message.reply(text, reply_markup=booking_action_kb(bid))

@dp.callback_query_handler(lambda c: c.data and c.data.startswith("cancel|"))
async def process_cancel(callback: types.CallbackQuery):
    _, bid = callback.data.split("|", 1)
    bid = int(bid)
    booking = await get_booking_by_id(bid)
    if not booking:
        await callback.answer("Запись не найдена.", show_alert=True)
        return
    if callback.from_user.id != booking[1] and callback.from_user.id != ADMIN_ID:
        await callback.answer("Вы не можете отменить эту запись.", show_alert=True)
        return
    await cancel_booking(bid)
    await callback.message.edit_text(f"Запись #{bid} была отменена.")
    await callback.answer("Запись отменена.")

# ---------- Admin commands ----------
@dp.message_handler(commands=["listbookings"])
async def cmd_listbookings(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        await message.reply("Команда доступна только администратору.")
        return
    rows = await list_all_bookings()
    if not rows:
        await message.reply("Записей нет.")
        return
    text = "Всe записи:\n"
    for r in rows:
        bid, user_id, user_name, phone, service, date, time_, status, reminded, created = r
        text += f"#{bid} {date} {time_} {service} — {user_name} ({phone}) [{status}] reminded={reminded}\n"
    for chunk in [text[i:i+3500] for i in range(0, len(text), 3500)]:
        await message.reply(chunk)

@dp.message_handler(commands=["exportcsv"])
async def cmd_exportcsv(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        await message.reply("Команда доступна только администратору.")
        return
    rows = await list_all_bookings()
    fname = "bookings_export.csv"
    with open(fname, "w", newline="", encoding="utf-8") as f:
        import csv
        writer = csv.writer(f)
        writer.writerow(["id","user_id","user_name","phone","service","date","time","status","reminded","created_at"])
        for r in rows:
            writer.writerow(r)
    await message.reply_document(open(fname, "rb"))

# ---------- reminder loop ----------
async def reminder_loop():
    await asyncio.sleep(5)  # wait for bot to start
    while True:
        try:
            now = datetime.now(LOCAL_TZ)
            window_start = now
            window_end = now + timedelta(hours=1, minutes=0)
            async with aiosqlite.connect(DB_FILE) as db:
                cur = await db.execute("SELECT id, user_id, user_name, phone, service, date, time FROM bookings WHERE status = 'confirmed' AND reminded = 0")
                rows = await cur.fetchall()
                for r in rows:
                    bid, user_id, user_name, phone, service, date_iso, time_ = r
                    # parse booking datetime in local tz
                    try:
                        bdate = datetime.fromisoformat(date_iso)
                        hh, mm = [int(x) for x in time_.split(":")]
                        booking_dt = datetime(bdate.year, bdate.month, bdate.day, hh, mm, tzinfo=LOCAL_TZ)
                    except Exception:
                        continue
                    # if booking is within (now, now+1h]
                    if window_start < booking_dt <= window_end:
                        # send reminder to user
                        try:
                            text = f"⏰ Напоминание от Birlik_Lashes: у вас запись сегодня в {time_} — {service}. До записи ~1 час."
                            await bot.send_message(user_id, text)
                            # mark reminded
                            await mark_reminded(bid)
                        except Exception as e:
                            logging.exception("Failed to send reminder: %s", e)
        except Exception as e:
            logging.exception("Reminder loop error: %s", e)
        await asyncio.sleep(60)

# start background task on startup
async def on_startup(dp):
    asyncio.create_task(reminder_loop())

# ---------- misc ----------
@dp.message_handler()
async def fallback(message: types.Message):
    await message.reply("Не понял. Используйте /book чтобы записаться или /help.")

# ---------- start ----------
if __name__ == "__main__":
    print("Birlik_Lashes Booking Bot v2 starting...")
    executor.start_polling(dp, skip_updates=True, on_startup=on_startup)
