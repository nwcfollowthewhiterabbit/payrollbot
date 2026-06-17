from __future__ import annotations

import asyncio
import logging
import textwrap
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Set

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

from .config import load_settings
from .sheets import (
    STATUS_APPROVED,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_TO_PAY,
    DuplicateSubmissionError,
    SheetsClient,
    Submission,
    UserProfile,
)

logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger(__name__)

settings = load_settings()
bot = Bot(token=settings.bot_token)
dp = Dispatcher()
sheets = SheetsClient(sheet_id=settings.sheet_id, credentials_file=settings.credentials_file, tz=settings.timezone)


class SubmitShift(StatesGroup):
    waiting_date = State()
    waiting_hours = State()
    waiting_comment = State()


class FridayOvertime(StatesGroup):
    waiting_date = State()
    waiting_hours = State()
    waiting_comment = State()


@dataclass
class Session:
    profile: Optional[UserProfile]
    is_manager: bool


# runtime caches
sessions: Dict[int, Session] = {}
manager_sessions: Dict[int, Dict[str, object]] = {}


def refresh_session(user_id: int) -> Optional[Session]:
    """
    Reload user profile and manager flag from the sheet so role changes are picked up without restarting the bot.
    """
    session = sessions.get(user_id)
    if not session or not session.profile:
        return session
    fresh = sheets.get_user_by_phone(session.profile.phone)
    if not fresh:
        sessions.pop(user_id, None)
        return None
    is_manager = fresh.name in set(sheets.get_manager_names())
    session.profile = fresh
    session.is_manager = is_manager
    sessions[user_id] = session
    return session


async def request_contact(message: Message) -> None:
    kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="Поділитись контактом", request_contact=True)]], resize_keyboard=True, one_time_keyboard=True
    )
    await message.answer("Будь ласка, поділіться номером телефону для авторизації.", reply_markup=kb)


def employee_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Подати зміну"), KeyboardButton(text="Переробка Пт")],
            [KeyboardButton(text="Відмінити зміну")],
            [KeyboardButton(text="Список очікування")],
        ],
        resize_keyboard=True,
    )


def manager_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="В очікуванні")],
            [KeyboardButton(text="Мої співробітники"), KeyboardButton(text="Відкрити онлайн таблицю")],
        ],
        resize_keyboard=True,
    )


async def ensure_session(message: Message) -> Optional[Session]:
    cached = refresh_session(message.from_user.id)
    if cached:
        return cached
    await request_contact(message)
    return None


@dp.message(CommandStart())
async def handle_start(message: Message) -> None:
    session = refresh_session(message.from_user.id)
    if session:
        await send_welcome(message, session)
        return
    await request_contact(message)


@dp.message(F.contact)
async def handle_contact(message: Message) -> None:
    phone = message.contact.phone_number
    profile = sheets.get_user_by_phone(phone)
    if not profile:
        await message.answer(
            "Не знайшли вас у вкладці 'Користувачі бота'. Додайте номер у таблицю або зверніться до адміністратора."
        )
        return
    manager_names = set(sheets.get_manager_names())
    is_manager = profile.name in manager_names
    session = Session(profile=profile, is_manager=is_manager)
    sessions[message.from_user.id] = session
    sheets.upsert_telegram_id(profile.row, message.from_user.id)
    await send_welcome(message, session)


async def send_welcome(message: Message, session: Session) -> None:
    profile = session.profile
    if profile:
        await message.answer(
            f"Привіт, {profile.name}!", reply_markup=manager_menu() if session.is_manager else employee_menu()
        )
    else:
        await message.answer("Привіт!", reply_markup=manager_menu() if session.is_manager else employee_menu())


@dp.message(F.text == "Подати зміну")
async def handle_submit_shift(message: Message, state: FSMContext) -> None:
    session = await ensure_session(message)
    if not session or not session.profile:
        return
    await state.clear()
    await state.set_state(SubmitShift.waiting_date)
    await message.answer("Оберіть дату зміни:", reply_markup=InlineKeyboardMarkup(inline_keyboard=date_buttons()))


def date_buttons() -> List[List[InlineKeyboardButton]]:
    today = datetime.now().date()
    uk_days = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд"]
    buttons: List[List[InlineKeyboardButton]] = []
    row: List[InlineKeyboardButton] = []
    for delta in range(0, 8):
        day = today - timedelta(days=delta)
        weekday = uk_days[day.weekday()]
        text = f"{day.strftime('%d.%m')} ({weekday})"
        row.append(InlineKeyboardButton(text=text, callback_data=f"date:{day.isoformat()}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton(text="Корекція за минулу п'ятницю", callback_data="last_fri:start")])
    buttons.append([InlineKeyboardButton(text="Скасувати", callback_data="submit:cancel")])
    return buttons


def hours_buttons() -> InlineKeyboardMarkup:
    positives = [str(n) for n in range(10, 0, -1)]
    negatives = [f"-{n}" for n in range(1, 11)]
    grid: List[List[InlineKeyboardButton]] = []
    row: List[InlineKeyboardButton] = []
    for label in positives:
        row.append(InlineKeyboardButton(text=f"+{label}" if not label.startswith("-") else label, callback_data=f"hours:+{label}"))
        if len(row) == 4:
            grid.append(row)
            row = []
    if row:
        grid.append(row)
    grid.append([InlineKeyboardButton(text="Повна зміна", callback_data="hours:full")])
    row = []
    for label in negatives:
        row.append(InlineKeyboardButton(text=label, callback_data=f"hours:{label}"))
        if len(row) == 4:
            grid.append(row)
            row = []
    if row:
        grid.append(row)
    grid.append([InlineKeyboardButton(text="Скасувати", callback_data="submit:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=grid)


def overtime_buttons() -> InlineKeyboardMarkup:
    buttons: List[List[InlineKeyboardButton]] = []
    row: List[InlineKeyboardButton] = []
    for n in range(10, 0, -1):
        row.append(InlineKeyboardButton(text=f"+{n}", callback_data=f"submit:overtime:{n}"))
        if len(row) == 5:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton(text="Скасувати", callback_data="submit:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def previous_friday(today: Optional[date] = None) -> date:
    """
    Повертає минулу п'ятницю (не включаючи поточний день, навіть якщо це п'ятниця).
    """
    if today is None:
        today = datetime.now(sheets.tz).date()
    delta = (today.weekday() - 4) % 7
    delta = 7 if delta == 0 else delta
    return today - timedelta(days=delta)


def last_friday_hours_keyboard(target_date: date) -> InlineKeyboardMarkup:
    buttons: List[List[InlineKeyboardButton]] = []
    row: List[InlineKeyboardButton] = []
    for n in range(10, 0, -1):
        row.append(InlineKeyboardButton(text=f"+{n}", callback_data=f"last_fri_hours:{n}:{target_date.isoformat()}"))
        if len(row) == 5:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton(text="Скасувати", callback_data="last_fri:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def recent_fridays(window_days: int = 7) -> List[date]:
    today = datetime.now().date()
    fridays: List[date] = []
    for delta in range(0, window_days + 1):
        day = today - timedelta(days=delta)
        if day.weekday() == 4:  # Friday
            fridays.append(day)
    return fridays


def friday_date_buttons(fridays: Optional[List[date]] = None) -> List[List[InlineKeyboardButton]]:
    if fridays is None:
        fridays = recent_fridays()
    buttons: List[List[InlineKeyboardButton]] = []
    if not fridays:
        buttons.append([InlineKeyboardButton(text="Скасувати", callback_data="fri:cancel")])
        return buttons
    for day in fridays:
        label = f"{day.strftime('%d.%m')} (Пт)"
        buttons.append([InlineKeyboardButton(text=label, callback_data=f"fri_date:{day.isoformat()}")])
    buttons.append([InlineKeyboardButton(text="Скасувати", callback_data="fri:cancel")])
    return buttons


def friday_hours_keyboard() -> InlineKeyboardMarkup:
    buttons: List[List[InlineKeyboardButton]] = []
    row: List[InlineKeyboardButton] = []
    for n in range(10, 0, -1):
        row.append(InlineKeyboardButton(text=f"+{n}", callback_data=f"fri_hours:{n}"))
        if len(row) == 5:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton(text="Скасувати", callback_data="fri:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


@dp.callback_query(F.data.startswith("date:"))
async def handle_date_choice(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    date_str = call.data.split(":", 1)[1]
    shift_date = datetime.fromisoformat(date_str).date()
    await state.update_data(shift_date=shift_date.isoformat())
    await state.set_state(SubmitShift.waiting_hours)
    await call.message.edit_text(
        f"Дата зміни: {shift_date.strftime('%d.%m.%Y')}\nВкажіть тривалість:",
        reply_markup=hours_buttons(),
    )


@dp.callback_query(F.data == "last_fri:start")
async def start_last_friday_correction(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    session = sessions.get(call.from_user.id)
    if not session or not session.profile:
        await call.message.answer("Спочатку авторизуйтесь через /start")
        return
    target_date = previous_friday()
    await state.clear()
    await call.message.edit_text(
        f"Корекція за минулу п'ятницю ({target_date.strftime('%d.%m.%Y')}). Оберіть години:",
        reply_markup=last_friday_hours_keyboard(target_date),
    )


@dp.callback_query(F.data.startswith("last_fri_hours:"))
async def handle_last_friday_hours(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    session = sessions.get(call.from_user.id)
    if not session or not session.profile:
        await call.message.answer("Спочатку авторизуйтесь через /start")
        return
    try:
        _, hours_str, date_str = call.data.split(":", 2)
        overtime = float(hours_str)
        shift_date = datetime.fromisoformat(date_str).date()
    except ValueError:
        await call.message.answer("Не вдалося обробити вибір. Спробуйте ще раз.")
        return
    try:
        submission = sheets.append_submission(
            name=session.profile.name,
            shift_date=shift_date,
            hours=0.0,
            overtime=overtime,
            user_comment="",
            system_comment="Корекція за минулу п'ятницю",
            allow_duplicate=True,
        )
    except DuplicateSubmissionError as exc:
        dup = exc.submission
        await call.message.edit_text(
            f"Ви вже подали заявку на {dup.shift_date.strftime('%d.%m.%Y')}. №{dup.number} (статус: {dup.status})."
        )
        await state.clear()
        return
    await state.clear()
    await call.message.edit_text(
        textwrap.dedent(
            f"""
            ✅ Корекцію збережено. №{submission.number}
            Дата: {shift_date.strftime('%d.%m.%Y')}
            Переробка: +{overtime} год
            Статус: {STATUS_PENDING}
            """
        ).strip()
    )


@dp.callback_query(F.data == "last_fri:cancel")
async def cancel_last_friday(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer("Скасовано")
    await state.clear()
    await call.message.edit_text("Корекцію скасовано. Повертаємось до меню.")


def compute_hours(choice: str, profile: UserProfile) -> tuple[float, float]:
    if choice == "full":
        return profile.shift_hours, 0.0
    if choice.startswith("+"):
        overtime = abs(int(choice))
        return profile.shift_hours, float(overtime)
    # negative choice
    delta = abs(int(choice))
    return max(profile.shift_hours - delta, 0.0), 0.0


def confirm_keyboard(include_overtime: bool = False) -> InlineKeyboardMarkup:
    buttons = [[InlineKeyboardButton(text="✅ Підтвердити", callback_data="submit:confirm")]]
    if include_overtime:
        buttons.append([InlineKeyboardButton(text="➕ Додати переробку", callback_data="submit:add_overtime")])
    buttons.append([InlineKeyboardButton(text="📝 Додати коментар", callback_data="submit:comment")])
    buttons.append([InlineKeyboardButton(text="❌ Скасувати", callback_data="submit:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def friday_confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Відправити", callback_data="fri:confirm")],
            [InlineKeyboardButton(text="📝 Додати коментар", callback_data="fri:comment")],
            [InlineKeyboardButton(text="❌ Скасувати", callback_data="fri:cancel")],
        ]
    )


@dp.callback_query(F.data.startswith("hours:"))
async def handle_hours_choice(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    session = sessions.get(call.from_user.id)
    if not session or not session.profile:
        await call.message.answer("Спочатку авторизуйтесь через /start")
        return
    choice = call.data.split(":", 1)[1]
    hours, overtime = compute_hours(choice, session.profile)
    data = await state.get_data()
    shift_date_str = data.get("shift_date")
    if not shift_date_str:
        await call.message.answer("Спочатку оберіть дату зміни.")
        await state.set_state(SubmitShift.waiting_date)
        await call.message.edit_text("Оберіть дату зміни:", reply_markup=InlineKeyboardMarkup(inline_keyboard=date_buttons()))
        return
    await state.update_data(hours=hours, overtime=overtime)
    shift_date = datetime.fromisoformat(shift_date_str)
    await call.message.edit_text(
        textwrap.dedent(
            f"""
            Дата: {shift_date.strftime('%d.%m.%Y')}
            Годин: {hours}
            Овертайм: {overtime}
            """
        ).strip(),
        reply_markup=confirm_keyboard(include_overtime=choice.startswith('-')),
    )


@dp.callback_query(F.data == "submit:add_overtime")
async def start_submit_overtime(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    data = await state.get_data()
    shift_date_str = data.get("shift_date")
    if not shift_date_str:
        await call.message.answer("Спочатку оберіть дату зміни.")
        await state.set_state(SubmitShift.waiting_date)
        await call.message.edit_text("Оберіть дату зміни:", reply_markup=InlineKeyboardMarkup(inline_keyboard=date_buttons()))
        return
    await call.message.edit_text("Оберіть години переробки:", reply_markup=overtime_buttons())


@dp.callback_query(F.data.startswith("submit:overtime:"))
async def handle_submit_overtime(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    session = sessions.get(call.from_user.id)
    if not session or not session.profile:
        await call.message.answer("Спочатку авторизуйтесь через /start")
        return
    try:
        overtime = float(call.data.split(":", 2)[2])
    except (ValueError, IndexError):
        await call.message.answer("Не вдалося обробити вибір. Спробуйте ще раз.")
        return
    data = await state.get_data()
    shift_date_str = data.get("shift_date")
    if not shift_date_str:
        await call.message.answer("Спочатку оберіть дату зміни.")
        await state.set_state(SubmitShift.waiting_date)
        await call.message.edit_text("Оберіть дату зміни:", reply_markup=InlineKeyboardMarkup(inline_keyboard=date_buttons()))
        return
    hours = float(data.get("hours", 0))
    await state.update_data(overtime=overtime)
    shift_date = datetime.fromisoformat(shift_date_str)
    await call.message.edit_text(
        textwrap.dedent(
            f"""
            Дата: {shift_date.strftime('%d.%m.%Y')}
            Годин: {hours}
            Овертайм: {overtime}
            """
        ).strip(),
        reply_markup=confirm_keyboard(include_overtime=True),
    )


@dp.callback_query(F.data == "submit:comment")
async def ask_comment(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(SubmitShift.waiting_comment)
    await call.message.answer("Надішліть коментар текстом або напишіть '-' якщо без коментаря.")


@dp.message(SubmitShift.waiting_comment)
async def handle_comment(message: Message, state: FSMContext) -> None:
    comment = message.text.strip()
    if comment == "-":
        comment = ""
    await state.update_data(comment=comment)
    await state.set_state(SubmitShift.waiting_hours)
    data = await state.get_data()
    include_overtime = False
    session = sessions.get(message.from_user.id)
    hours = data.get("hours")
    if session and session.profile and isinstance(hours, (int, float)):
        include_overtime = hours < session.profile.shift_hours
    await message.answer("Коментар додано. Підтвердіть заявку.", reply_markup=confirm_keyboard(include_overtime=include_overtime))


@dp.callback_query(F.data == "submit:cancel")
async def cancel_submit(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer("Скасовано")
    await state.clear()
    await call.message.edit_text("Заявку скасовано. Повертаємось до меню.")


@dp.callback_query(F.data == "submit:confirm")
async def confirm_submit(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    session = sessions.get(call.from_user.id)
    if not session or not session.profile:
        await call.message.answer("Спочатку авторизуйтесь через /start")
        return
    data = await state.get_data()
    shift_date_str = data.get("shift_date")
    if not shift_date_str:
        await call.message.answer("Спочатку оберіть дату зміни.")
        await state.set_state(SubmitShift.waiting_date)
        await call.message.edit_text("Оберіть дату зміни:", reply_markup=InlineKeyboardMarkup(inline_keyboard=date_buttons()))
        return
    shift_date = datetime.fromisoformat(shift_date_str)
    hours = float(data.get("hours", 0))
    overtime = float(data.get("overtime", 0))
    user_comment = data.get("comment", "")
    try:
        submission = sheets.append_submission(
            name=session.profile.name,
            shift_date=shift_date,
            hours=hours,
            overtime=overtime,
            user_comment=user_comment,
        )
    except DuplicateSubmissionError as exc:
        dup = exc.submission
        await call.message.edit_text(
            f"Ви вже подали заявку на {dup.shift_date.strftime('%d.%m.%Y')}. №{dup.number} (статус: {dup.status})."
        )
        await state.clear()
        return
    await state.clear()
    await call.message.edit_text(
        textwrap.dedent(
            f"""
            ✅ Заявку №{submission.number} збережено.
            Дата зміни: {shift_date.strftime('%d.%m.%Y')}
            Години: {hours} / Овертайм: {overtime}
            Статус: {STATUS_PENDING}
            """
        ).strip()
    )


@dp.message(F.text == "Переробка Пт")
async def start_friday_overtime(message: Message, state: FSMContext) -> None:
    session = await ensure_session(message)
    if not session or not session.profile:
        return
    fridays = recent_fridays()
    if not fridays:
        await message.answer("Немає п'ятниць за останні 7 днів.")
        return
    await state.clear()
    await state.set_state(FridayOvertime.waiting_date)
    await message.answer(
        "Оберіть п'ятницю для переробки:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=friday_date_buttons(fridays)),
    )


@dp.callback_query(F.data.startswith("fri_date:"))
async def handle_friday_date(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    date_str = call.data.split(":", 1)[1]
    shift_date = datetime.fromisoformat(date_str).date()
    await state.update_data(shift_date=shift_date.isoformat())
    await state.set_state(FridayOvertime.waiting_hours)
    await call.message.edit_text(
        f"Дата (Пт): {shift_date.strftime('%d.%m.%Y')}\nОберіть години переробки:",
        reply_markup=friday_hours_keyboard(),
    )


@dp.callback_query(F.data.startswith("fri_hours:"))
async def handle_friday_hours(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    session = sessions.get(call.from_user.id)
    if not session or not session.profile:
        await call.message.answer("Спочатку авторизуйтесь через /start")
        return
    data = await state.get_data()
    shift_date_str = data.get("shift_date")
    if not shift_date_str:
        await call.message.answer("Спочатку оберіть дату п'ятниці.")
        return
    overtime = float(call.data.split(":", 1)[1])
    await state.update_data(hours=0.0, overtime=overtime)
    shift_date = datetime.fromisoformat(shift_date_str)
    await call.message.edit_text(
        textwrap.dedent(
            f"""
            Дата (Пт): {shift_date.strftime('%d.%m.%Y')}
            Переробка: +{overtime} год
            """
        ).strip(),
        reply_markup=friday_confirm_keyboard(),
    )


@dp.callback_query(F.data == "fri:comment")
async def ask_friday_comment(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(FridayOvertime.waiting_comment)
    await call.message.answer("Додайте коментар до переробки або '-' якщо без коментаря.")


@dp.message(FridayOvertime.waiting_comment)
async def handle_friday_comment(message: Message, state: FSMContext) -> None:
    comment = message.text.strip()
    if comment == "-":
        comment = ""
    await state.update_data(comment=comment)
    await state.set_state(FridayOvertime.waiting_hours)
    await message.answer("Коментар додано. Підтвердіть переробку.", reply_markup=friday_confirm_keyboard())


@dp.callback_query(F.data == "fri:cancel")
async def cancel_friday(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer("Скасовано")
    await state.clear()
    await call.message.edit_text("Переробку скасовано. Повертаємось до меню.")


@dp.callback_query(F.data == "fri:confirm")
async def confirm_friday(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    session = sessions.get(call.from_user.id)
    if not session or not session.profile:
        await call.message.answer("Спочатку авторизуйтесь через /start")
        return
    data = await state.get_data()
    shift_date_str = data.get("shift_date")
    if not shift_date_str:
        await call.message.answer("Спочатку оберіть дату п'ятниці.")
        return
    shift_date = datetime.fromisoformat(shift_date_str)
    overtime = float(data.get("overtime", 0))
    user_comment = data.get("comment", "")
    try:
        submission = sheets.append_submission(
            name=session.profile.name,
            shift_date=shift_date,
            hours=0.0,
            overtime=overtime,
            user_comment=user_comment,
        )
    except DuplicateSubmissionError as exc:
        dup = exc.submission
        await call.message.edit_text(
            f"Ви вже подали заявку на {dup.shift_date.strftime('%d.%m.%Y')}. №{dup.number} (статус: {dup.status})."
        )
        await state.clear()
        return
    await state.clear()
    await call.message.edit_text(
        textwrap.dedent(
            f"""
            ✅ Переробка Пт збережена. №{submission.number}
            Дата: {shift_date.strftime('%d.%m.%Y')}
            Овертайм: +{overtime}
            Статус: {STATUS_PENDING}
            """
        ).strip()
    )


@dp.message(F.text == "Відмінити зміну")
async def handle_cancel_shift(message: Message) -> None:
    session = await ensure_session(message)
    if not session or not session.profile:
        return
    submissions = sheets.list_user_submissions(
        session.profile.name, allowed_statuses=[STATUS_PENDING], days=7
    )
    if not submissions:
        await message.answer("Немає заявок для відміни (тільки 'На розгляді' до 7 днів).")
        return
    buttons: List[List[InlineKeyboardButton]] = []
    for sub in submissions:
        label = f"🗑️ #{sub.number} {sub.shift_date.strftime('%d.%m')} ({sub.hours}/{sub.overtime})"
        buttons.append([InlineKeyboardButton(text=label, callback_data=f"cancel:{sub.row}")])
    await message.answer("Оберіть заявку для відміни:", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@dp.callback_query(F.data.startswith("cancel:"))
async def cancel_submission(call: CallbackQuery) -> None:
    await call.answer()
    row = int(call.data.split(":", 1)[1])
    submission = sheets.submission_by_row(row)
    if not submission:
        await call.message.answer("Не вдалося знайти заявку.")
        return
    if submission.status != STATUS_PENDING:
        await call.message.answer("Цю заявку вже опрацьовано.")
        return
    cutoff = datetime.now(sheets.tz) - timedelta(days=7)
    if submission.submitted_at < cutoff:
        await call.message.answer("Можна відміняти тільки заявки молодші 7 днів.")
        return
    sheets.update_submission_status(submission, STATUS_REJECTED, "Скасовано співробітником")
    await call.message.edit_text(f"Заявка №{submission.number} скасована.")


@dp.message(F.text == "Список очікування")
async def waiting_list(message: Message) -> None:
    session = await ensure_session(message)
    if not session or not session.profile:
        return
    submissions = sheets.list_user_submissions(
        session.profile.name, allowed_statuses=[STATUS_PENDING, STATUS_REJECTED], days=7
    )
    if not submissions:
        await message.answer("Немає заявок в очікуванні або відхилених за останні 7 днів.")
        return
    lines = ["Список заявок за 7 днів:"]
    for sub in submissions:
        lines.append(
            f"#{sub.number} {sub.shift_date.strftime('%d.%m')} — {sub.hours}/{sub.overtime} — {sub.status}"
        )
    await message.answer("\n".join(lines))


@dp.message(F.text == "В очікуванні")
async def manager_pending(message: Message) -> None:
    session = await ensure_session(message)
    if not session or not session.is_manager:
        await message.answer("Доступно лише для керівників.")
        return
    manager_name = session.profile.name if session.profile else ""
    pending = sheets.pending_for_manager(manager_name)
    if not pending:
        await message.answer("Немає заявок в очікуванні для ваших співробітників.")
        return
    pending = sort_manager_pending(pending)
    manager_sessions[message.from_user.id] = {"entries": pending, "reject": set()}
    await send_manager_table(message, pending, set())


def sort_manager_pending(entries: List[Submission]) -> List[Submission]:
    return sorted(
        entries,
        key=lambda sub: (
            sub.name.casefold(),
            sub.shift_date,
            sub.number,
        ),
    )


def build_manager_table(entries: List[Submission], rejected: Set[int]) -> str:
    lines = [
        "╭─ Погодження змін ─╮",
        "№ │ ПІБ               │ Дата       │ год/овер │ Коментар",
        "─────────────────────────────────────────────────────────",
    ]
    for idx, sub in enumerate(entries, start=1):
        mark = "🚫" if idx in rejected else "⭕"
        lines.append(
            f"{mark} {str(idx).rjust(2)} │ {sub.name:<16.16} │ {sub.shift_date.strftime('%d.%m.%Y')} │ {sub.hours}/{sub.overtime:<5} │ {sub.user_comment or sub.system_comment or '-'}"
        )
    lines.append("╰─────────────────────────────────────────────────────────╯")
    return "\n".join(lines)


def manager_keyboard(entries: List[Submission], rejected: Set[int]) -> InlineKeyboardMarkup:
    buttons: List[List[InlineKeyboardButton]] = []
    row: List[InlineKeyboardButton] = []
    for idx, _ in enumerate(entries, start=1):
        mark = "🚫" if idx in rejected else "⭕"
        row.append(InlineKeyboardButton(text=f"{mark} {idx}", callback_data=f"reject:{idx}"))
        if len(row) == 4:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton(text="✅ Погоджую", callback_data="approve_all")])
    buttons.append([InlineKeyboardButton(text="❌ Закрити", callback_data="close_manager")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


async def send_manager_table(message: Message, entries: List[Submission], rejected: Set[int]) -> None:
    table_text = build_manager_table(entries, rejected)
    await message.answer(table_text, reply_markup=manager_keyboard(entries, rejected))


@dp.callback_query(F.data.startswith("reject:"))
async def toggle_reject(call: CallbackQuery) -> None:
    await call.answer()
    session_data = manager_sessions.get(call.from_user.id)
    if not session_data:
        await call.message.answer("Сесія узгодження не знайдена. Натисніть 'В очікуванні' ще раз.")
        return
    idx = int(call.data.split(":", 1)[1])
    rejected: Set[int] = session_data["reject"]  # type: ignore
    if idx in rejected:
        rejected.remove(idx)
    else:
        rejected.add(idx)
    entries: List[Submission] = session_data["entries"]  # type: ignore
    await call.message.edit_text(
        build_manager_table(entries, rejected), reply_markup=manager_keyboard(entries, rejected)
    )


@dp.callback_query(F.data == "close_manager")
async def close_manager_session(call: CallbackQuery) -> None:
    await call.answer("Закрито")
    manager_sessions.pop(call.from_user.id, None)
    await call.message.edit_text("Сесію узгодження завершено.")


@dp.callback_query(F.data == "approve_all")
async def approve_all(call: CallbackQuery) -> None:
    await call.answer()
    session_data = manager_sessions.get(call.from_user.id)
    if not session_data:
        await call.message.answer("Сесія узгодження не знайдена.")
        return
    entries: List[Submission] = session_data["entries"]  # type: ignore
    rejected: Set[int] = session_data["reject"]  # type: ignore
    approved_count = 0
    rejected_count = 0
    approved_submissions: List[Submission] = []
    rejected_submissions: List[Submission] = []
    payout_rows: List[List[object]] = []
    for idx, sub in enumerate(entries, start=1):
        profile = sheets.get_user_by_name(sub.name)
        if idx in rejected:
            rejected_submissions.append(sub)
            rejected_count += 1
            continue
        approved_submissions.append(sub)
        if profile:
            regular_pay = round(sub.hours * profile.rate, 2)
            overtime_pay = round(sub.overtime * profile.overtime_rate, 2)
            total = regular_pay + overtime_pay
            payout_rows.append(
                [
                    sub.shift_date.strftime("%d.%m.%Y"),
                    sub.name,
                    f"{sub.hours}/{sub.overtime}",
                    f"{profile.rate}/{profile.overtime_rate}",
                    f"{regular_pay}/{overtime_pay}",
                    total,
                ]
            )
        approved_count += 1
    if approved_submissions:
        sheets.update_submissions_status_bulk(approved_submissions, STATUS_APPROVED, "Погоджено керівником")
    if rejected_submissions:
        sheets.update_submissions_status_bulk(rejected_submissions, STATUS_REJECTED, "Відхилено керівником")
    sheets.append_payouts_bulk(payout_rows)
    manager_sessions.pop(call.from_user.id, None)
    await call.message.edit_text(
        f"✅ Погоджено: {approved_count}\n🚫 Відхилено: {rejected_count}"
    )


@dp.message(F.text == "Мої співробітники")
async def my_employees(message: Message) -> None:
    session = await ensure_session(message)
    if not session or not session.is_manager:
        await message.answer("Доступно лише для керівників.")
        return
    manager_name = session.profile.name if session.profile else ""
    employees = sheets.employees_for_manager(manager_name)
    if not employees:
        await message.answer("У вас ще немає підлеглих у таблиці.")
        return
    lines = ["Ваші співробітники:"]
    for emp in employees:
        lines.append(
            f"{emp.name}: зміна {emp.shift_hours} год, ставка {emp.rate}/{emp.overtime_rate}"
        )
    await message.answer("\n".join(lines))


@dp.message(F.text == "Відкрити онлайн таблицю")
async def open_sheet(message: Message) -> None:
    await message.answer(f"Таблиця: https://docs.google.com/spreadsheets/d/{settings.sheet_id}")


@dp.message()
async def fallback(message: Message) -> None:
    await message.answer("Скористайтесь кнопками меню або надішліть /start.")


def next_hour(now: datetime) -> datetime:
    return (now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)


async def manager_sheets_loop() -> None:
    while True:
        now = datetime.now(sheets.tz)
        target = next_hour(now)
        delay = (target - now).total_seconds()
        logger.info("Наступне оновлення вкладок керівників о %s (через %.0f c)", target, delay)
        await asyncio.sleep(delay)
        try:
            await asyncio.to_thread(sheets.update_manager_sheets)
        except Exception:
            logger.exception("Помилка під час оновлення вкладок керівників")
        await asyncio.sleep(1)




def next_friday_9(now: datetime) -> datetime:
    target = now.replace(hour=9, minute=0, second=0, microsecond=0)
    days_ahead = (4 - now.weekday()) % 7  # Friday is 4
    target = target + timedelta(days=days_ahead)
    if target <= now:
        target = target + timedelta(days=7)
    return target


async def notify_managers_pending() -> None:
    manager_names = {name for name in sheets.get_manager_names() if name}
    for manager in manager_names:
        pending = sheets.pending_for_manager(manager)
        if not pending:
            continue
        chat_id = sheets.get_telegram_id_by_name(manager)
        if not chat_id:
            continue
        count = len(pending)
        try:
            await bot.send_message(
                chat_id,
                f"Привіт! У вас {count} заявок на розгляд. Відкрийте меню та натисніть 'В очікуванні'.",
            )
        except Exception:
            logger.exception("Не вдалося надіслати нагадування керівнику %s", manager)


async def manager_reminder_loop() -> None:
    while True:
        now = datetime.now(sheets.tz)
        target = next_friday_9(now)
        delay = (target - now).total_seconds()
        logger.info("Наступне нагадування керівникам о %s (через %.0f c)", target, delay)
        await asyncio.sleep(delay)
        try:
            await notify_managers_pending()
        except Exception:
            logger.exception("Помилка під час нагадування керівникам")
        await asyncio.sleep(60)

async def main() -> None:
    asyncio.create_task(manager_reminder_loop())
    await asyncio.to_thread(sheets.update_manager_sheets)
    asyncio.create_task(manager_sheets_loop())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
