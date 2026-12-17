"""Сценарии охранника в Telegram. ВЛАДЕЛЕЦ: сессия «Бот охранника». См. CONTRACT.md.

Работа с БД — bot/guard_service.py, тексты — bot/guard_texts.py.

Порядок обработчиков важен:
  * `router` (любые чаты): /chatid и кнопки диспетчера `inc:*`;
  * `private` (только личка): охранника отключили посреди шага, /start, отмена, SOS,
    кнопки меню (сбрасывают текущий шаг, черновик происшествия сохраняют), callback'и `g:*`,
    шаги сценариев (FSM), геолокация без шага, запасной ответ меню;
  * `tail` (любые чаты, последним): прочие callback'и — «Кнопка устарела».
Callback'и `awake:*` и команду /awake_now не перехватываем: это роутер watch.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    TelegramObject,
    User,
)

from bot import common
from bot import guard_service as svc
from bot import guard_texts as T
from shared.config import settings

log = logging.getLogger(__name__)

router = Router(name="guard")
private = Router(name="guard_private")
private.message.filter(F.chat.type == "private")
private.callback_query.filter(F.message.chat.type == "private")
router.include_router(private)
tail = Router(name="guard_tail")        # подключается последним, в конце модуля

# id из callback_data: только ASCII-цифры и не длиннее 18 (влезает в SQLite INTEGER).
_ID = re.compile(r"[0-9]{1,18}")


def parse_id(raw: str) -> int | None:
    return int(raw) if _ID.fullmatch(raw) else None


# ---------- состояния ----------

class ShiftStart(StatesGroup):
    object = State()
    selfie = State()
    location = State()


class ScanFlow(StatesGroup):
    location = State()      # data: scan_id


class IncidentFlow(StatesGroup):
    kind = State()
    content = State()       # data: kind
    location = State()      # data: kind, text, media_path, media_type


class SosFlow(StatesGroup):
    location = State()      # data: incident_id


class ShiftEnd(StatesGroup):
    confirm = State()
    location = State()      # data: shift_id
    note = State()          # data: shift_id, lat, lon


# ---------- охранник в данных обработчика ----------

class GuardMiddleware(BaseMiddleware):
    """Кладёт в данные обработчика `guard` — привязанного активного охранника или None —
    и `retired` — отключённого охранника с открытой сменой (ему можно сдать смену и подать SOS)."""

    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                       event: TelegramObject, data: dict[str, Any]) -> Any:
        user: User | None = data.get("event_from_user")
        guard = svc.guard_by_tg(user.id) if user else None
        data["guard"] = guard
        data["retired"] = svc.retired_guard_with_shift(user.id) if user and guard is None else None
        return await handler(event, data)


private.message.middleware(GuardMiddleware())
private.callback_query.middleware(GuardMiddleware())


# ---------- клавиатуры ----------

def _reply_kb(rows: list[list[KeyboardButton]]) -> ReplyKeyboardMarkup:
    # is_persistent: кнопки остаются на экране, даже если охранник набрал команду вручную.
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=True)


def main_menu(on_shift: bool) -> ReplyKeyboardMarkup:
    if on_shift:
        rows = [[T.BTN_HOW_SCAN], [T.BTN_INCIDENT, T.BTN_SOS], [T.BTN_MY_SHIFT, T.BTN_END_SHIFT]]
    else:
        rows = [[T.BTN_START_SHIFT], [T.BTN_HELP]]
    return _reply_kb([[KeyboardButton(text=t) for t in r] for r in rows])


def location_kb(*, skip: bool = False, back: str = T.BTN_CANCEL, sos: bool = True) -> ReplyKeyboardMarkup:
    second = [KeyboardButton(text=T.BTN_SKIP)] if skip else []
    second.append(KeyboardButton(text=back))
    rows = [[KeyboardButton(text=T.BTN_SEND_LOCATION, request_location=True)], second]
    if sos:
        rows.append([KeyboardButton(text=T.BTN_SOS)])
    return _reply_kb(rows)


def cancel_kb(*, skip: bool = False) -> ReplyKeyboardMarkup:
    first = [KeyboardButton(text=T.BTN_SKIP)] if skip else []
    first.append(KeyboardButton(text=T.BTN_CANCEL))
    return _reply_kb([first, [KeyboardButton(text=T.BTN_SOS)]])


def objects_kb(objects: list[dict]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=f"🏢 {o['name']}", callback_data=f"g:obj:{o['id']}")]
            for o in objects]
    rows.append([InlineKeyboardButton(text=T.BTN_CANCEL, callback_data="g:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def incident_kinds_kb() -> InlineKeyboardMarkup:
    items = [InlineKeyboardButton(text=title, callback_data=f"g:inc:{kind}")
             for kind, title in svc.INCIDENT_KINDS.items()]
    rows = [items[i:i + 2] for i in range(0, len(items), 2)]
    rows.append([InlineKeyboardButton(text=T.BTN_CANCEL, callback_data="g:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def incident_kb(incident_id: int, status: str = "new") -> InlineKeyboardMarkup | None:
    """Кнопки диспетчера под сообщением о происшествии."""
    row: list[InlineKeyboardButton] = []
    if status == "new":
        row.append(InlineKeyboardButton(text="🛠 Взять в работу", callback_data=f"inc:work:{incident_id}"))
    if status != "closed":
        row.append(InlineKeyboardButton(text="✅ Закрыть", callback_data=f"inc:close:{incident_id}"))
    return InlineKeyboardMarkup(inline_keyboard=[row]) if row else None


# ---------- помощники ----------

def retired_kb() -> ReplyKeyboardMarkup:
    """Клавиатура отключённого охранника с открытой сменой."""
    return _reply_kb([[KeyboardButton(text=T.BTN_END_SHIFT)], [KeyboardButton(text=T.BTN_SOS)]])


def menu_for(guard: dict | None) -> ReplyKeyboardMarkup | ReplyKeyboardRemove:
    if guard is None:
        return ReplyKeyboardRemove()
    on_shift = svc.open_shift(guard["id"]) is not None
    if not guard.get("active", 1):
        return retired_kb() if on_shift else ReplyKeyboardRemove()
    return main_menu(on_shift)


async def answer_not_registered(message: Message) -> None:
    """«Не зарегистрированы»; отключённому — «профиль отключён», а если у него открыта смена,
    предложение сдать её (и SOS)."""
    user = message.from_user
    retired = svc.retired_guard_with_shift(user.id) if user else None
    shift = svc.open_shift(retired["id"]) if retired else None
    if shift is not None:
        await message.answer(T.retired_text(shift), reply_markup=retired_kb())
    elif user and svc.former_guard_by_tg(user.id):
        await message.answer(T.DISABLED, reply_markup=ReplyKeyboardRemove())
    else:
        await message.answer(T.NOT_REGISTERED, reply_markup=ReplyKeyboardRemove())


async def show_menu(message: Message, guard: dict | None, text: str | None = None) -> None:
    if guard is None:
        await answer_not_registered(message)
        return
    shift = svc.open_shift(guard["id"])
    await message.answer(text or T.welcome(guard, shift), reply_markup=main_menu(shift is not None))


async def enter(state: FSMContext, new_state: State, **data: Any) -> None:
    """Переход на шаг сценария с новыми данными (старые данные стираются)."""
    await state.set_data(data)
    await state.set_state(new_state)


async def take_location(message: Message) -> tuple[float, float] | None:
    """Координаты из сообщения. Пересланную геолокацию и выбранное на карте место не принимаем."""
    if message.location is None:
        return None
    if message.forward_origin is not None:
        await message.answer("⛔️ Пересланная геолокация не принимается. "
                             f"Нажмите кнопку «{T.BTN_SEND_LOCATION}».")
        return None
    if message.venue is not None:
        await message.answer("⛔️ Нужна ваша текущая геолокация, а не выбранное место. "
                             f"Нажмите кнопку «{T.BTN_SEND_LOCATION}».")
        return None
    return message.location.latitude, message.location.longitude


def who(user: User | None) -> str:
    if user is None:
        return "диспетчер"
    return user.full_name + (f" (@{user.username})" if user.username else "")


async def send_to_user(bot: Bot, chat_id: int, text: str, **kwargs: Any) -> None:
    try:
        await bot.send_message(chat_id, text, **kwargs)
    except TelegramAPIError:
        log.exception("Не удалось отправить сообщение в чат %s", chat_id)


async def edit_callback_text(cb: CallbackQuery, text: str) -> None:
    """Заменяет текст сообщения с inline-кнопками (кнопки убираются)."""
    if isinstance(cb.message, Message):
        try:
            await cb.message.edit_text(text, reply_markup=None)
        except TelegramAPIError:
            log.debug("Не удалось отредактировать сообщение", exc_info=True)


def _not_awake(message: Message) -> bool:
    """Команды /awake* — это роутер watch, их не трогаем."""
    return not (message.text or "").startswith("/awake")


# ---------- происшествие: сохранение и черновики ----------

async def save_incident(bot: Bot, chat_id: int, guard: dict, data: dict[str, Any],
                        loc: tuple[float, float] | None) -> tuple[dict, bool]:
    """Создаёт происшествие из данных сценария и отправляет его диспетчеру.

    Оригиналы, которые бот не сохранил (остальные фото альбома, файл больше 20 МБ),
    копируются диспетчеру следующими сообщениями. Возвращает (происшествие, доставлено_ли).
    """
    inc = svc.create_incident(
        guard["id"], data["kind"], text=data.get("text"), media_path=data.get("media_path"),
        media_type=data.get("media_type"), lat=loc[0] if loc else None, lon=loc[1] if loc else None,
    )
    originals = [int(m) for m in data.get("originals") or []]
    card = T.incident_dispatcher(inc, caption=bool(inc["media_path"]), attachments=len(originals),
                                 media_lost=data.get("media_lost"))
    sent = await common.to_dispatcher(bot, card, media_path=inc["media_path"],
                                      media_type=inc["media_type"], reply_markup=incident_kb(inc["id"]))
    if sent is not None and settings.dispatcher_chat_id:
        for message_id in originals:
            try:
                await bot.copy_message(settings.dispatcher_chat_id, chat_id, message_id)
            except TelegramAPIError:
                log.exception("Не удалось переслать диспетчеру вложение происшествия №%s", inc["id"])
    if loc:
        await common.location_to_dispatcher(bot, *loc)
    return inc, sent is not None


async def rescue_incident_draft(bot: Bot, chat_id: int, guard: dict, st: str | None,
                                data: dict[str, Any], loc: tuple[float, float] | None = None) -> None:
    """Описание происшествия уже прислано, а охранник ушёл из сценария (SOS, отметка точки,
    кнопка меню, /start, старая кнопка) или его отключили: сохраняем происшествие
    (без геолокации, если её не прислали) и предупреждаем, а не теряем молча."""
    if st != IncidentFlow.location.state or not data.get("kind"):
        return
    inc, delivered = await save_incident(bot, chat_id, guard, data, loc)
    text = f"⚠️ Происшествие №{inc['id']} сохранено" + ("" if loc else " без геолокации")
    text += " и передано диспетчеру." if delivered else f".\n{T.DELIVERY_FAILED}"
    await send_to_user(bot, chat_id, text)


def chat_of(event: Message | CallbackQuery) -> int:
    if isinstance(event, CallbackQuery):
        return event.message.chat.id if event.message else event.from_user.id
    return event.chat.id


async def leave_flow(event: Message | CallbackQuery, state: FSMContext, bot: Bot,
                     guard: dict | None) -> None:
    """Сбрасывает текущий шаг; начатое происшествие с описанием сохраняется."""
    st, data = await state.get_state(), await state.get_data()
    await state.clear()
    if guard is not None:
        await rescue_incident_draft(bot, chat_of(event), guard, st, data)


# ====================================================================
# Любые чаты: /chatid и кнопки диспетчера
# ====================================================================

@router.message(Command("chatid"))
async def cmd_chatid(message: Message) -> None:
    text = f"ID этого чата: <code>{message.chat.id}</code>"
    if message.chat.type != "private":
        text += "\nЧтобы бот слал сюда тревоги, впишите его в .env как DISPATCHER_CHAT_ID и перезапустите бота."
    await message.answer(text)


@router.callback_query(F.data.startswith("inc:"))
async def incident_action(cb: CallbackQuery, bot: Bot) -> None:
    parts = (cb.data or "").split(":")
    incident_id = parse_id(parts[2]) if len(parts) == 3 else None
    if incident_id is None or parts[1] not in ("work", "close"):
        await cb.answer("Неизвестная кнопка")
        return
    action = parts[1]
    chat_id = cb.message.chat.id if cb.message else None
    if settings.dispatcher_chat_id and chat_id != settings.dispatcher_chat_id:
        await cb.answer("Эта кнопка работает только в чате диспетчеров.", show_alert=True)
        return
    # В группе диспетчеров все, кроме охранников с обычной ролью, считаются диспетчерами.
    presser = svc.guard_by_tg(cb.from_user.id)
    if presser is not None and (presser.get("role") or "guard") == "guard":
        await cb.answer(T.DISPATCHER_ONLY, show_alert=True)
        return
    by = who(cb.from_user)
    inc, result = svc.set_incident_status(incident_id, action, by, by_tg_user_id=cb.from_user.id)
    if inc is None:
        await cb.answer("Происшествие не найдено.", show_alert=True)
        return
    # Карточка всегда перестраивается из БД: статус и полная история нажатий.
    await _render_card(cb, inc)
    if result != "ok":
        note = {"same": "Уже в работе." if action == "work" else "Уже закрыто.",
                "closed": "Происшествие уже закрыто."}.get(result, "Статус не изменён.")
        await cb.answer(note)
        return
    await cb.answer("Взято в работу." if action == "work" else "Закрыто.")
    if inc.get("guard_tg_user_id"):
        kind = T.h(svc.KIND_TITLES.get(inc["kind"], inc["kind"]))
        text = (f"🛠 Диспетчер взял в работу происшествие №{inc['id']} ({kind})."
                if action == "work" else f"✅ Происшествие №{inc['id']} ({kind}) закрыто диспетчером.")
        await send_to_user(bot, inc["guard_tg_user_id"], text)


async def _refresh_markup(cb: CallbackQuery, markup: InlineKeyboardMarkup | None) -> None:
    if not isinstance(cb.message, Message):
        return
    try:
        await cb.message.edit_reply_markup(reply_markup=markup)
    except TelegramAPIError:
        log.debug("Кнопки не изменились", exc_info=True)


async def _render_card(cb: CallbackQuery, inc: dict) -> None:
    """Перерисовывает карточку диспетчера: кнопки по статусу из БД, внизу история нажатий
    из БД (кто и когда взял, кто закрыл), а не из снимка старого текста сообщения."""
    msg = cb.message
    if not isinstance(msg, Message):
        return
    markup = incident_kb(inc["id"], inc["status"])
    events = svc.incident_history(inc["id"])
    try:
        if msg.text is not None:
            await msg.edit_text(T.with_history(msg.html_text, events), reply_markup=markup)
            return
        caption = T.with_history(msg.html_text or "", events).strip("\n")
        if T.tg_len(T.html_to_plain(caption)) <= T.CAPTION_LIMIT:
            await msg.edit_caption(caption=caption, reply_markup=markup)
            return
    except TelegramBadRequest as e:
        if "not modified" in str(e).lower():
            return
        log.exception("Не удалось отредактировать сообщение диспетчера")
    except TelegramAPIError:
        log.exception("Не удалось отредактировать сообщение диспетчера")
    await _refresh_markup(cb, markup)


# ====================================================================
# Личка: охранника отключили посреди сценария
# ====================================================================

# Шаги, которые отключённому охраннику с открытой сменой можно продолжать, и его команды.
_RETIRED_STATES = (SosFlow.location.state, ShiftEnd.confirm.state, ShiftEnd.location.state,
                   ShiftEnd.note.state)
_RETIRED_COMMANDS = {T.BTN_SOS, "/sos", T.BTN_END_SHIFT, "/shift_end"}


def lost_access(message: Message, raw_state: str | None) -> bool:
    """Шаг сценария ещё сохранён, а охранник уже не активен (отключили или отвязали)."""
    if raw_state is None or message.from_user is None:
        return False
    uid = message.from_user.id
    if svc.guard_by_tg(uid) is not None:
        return False
    if svc.retired_guard_with_shift(uid) is not None:
        word = (message.text or "").split(maxsplit=1)[0].split("@")[0] if message.text else ""
        if raw_state in _RETIRED_STATES or word in _RETIRED_COMMANDS or message.text in _RETIRED_COMMANDS:
            return False
    return True


@private.message(lost_access)
async def lost_access_mid_flow(message: Message, state: FSMContext, bot: Bot,
                               raw_state: str | None) -> None:
    """Сбрасываем шаг и объясняем; уже присланное описание происшествия не теряем."""
    data = await state.get_data()
    await state.clear()
    assert message.from_user is not None
    former = svc.former_guard_by_tg(message.from_user.id)
    if former is not None:
        loc = None
        if message.location is not None and message.forward_origin is None and message.venue is None:
            loc = (message.location.latitude, message.location.longitude)
        await rescue_incident_draft(bot, message.chat.id, former, raw_state, data, loc)
    await answer_not_registered(message)


# ====================================================================
# Личка: команды
# ====================================================================

@private.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, state: FSMContext, bot: Bot,
                    guard: dict | None) -> None:
    args = (command.args or "").strip()
    user = message.from_user
    assert user is not None
    if args.startswith("inv_"):
        await leave_flow(message, state, bot, guard)
        res = svc.bind_by_invite(args[4:], user.id, user.username)
        text = T.bind_text(res.status, res.guard, res.other)
        if res.status in ("ok", "already"):
            bound = res.guard
        elif res.status == "old_shift_open":
            bound = res.other          # отключённый профиль с открытой сменой: «Сдать смену»
        else:
            bound = guard
        await message.answer(text, reply_markup=menu_for(bound))
        if res.status == "ok" and res.guard:
            log.info("Охранник %s привязан к tg %s", res.guard["id"], user.id)
        return
    if args.startswith("cp_"):
        await handle_scan(message, state, bot, guard, args[3:])
        return
    await leave_flow(message, state, bot, guard)
    if guard is not None and (guard.get("tg_username") or None) != (user.username or None):
        svc.update_username(guard["id"], user.username)
    await show_menu(message, guard)


@private.message(Command("help"))
@private.message(F.text == T.BTN_HELP)
async def cmd_help(message: Message, state: FSMContext, guard: dict | None) -> None:
    in_flow = await state.get_state() is not None
    await message.answer(T.HELP_TEXT, reply_markup=None if in_flow else menu_for(guard))


@private.message(Command("cancel"))
@private.message(F.text.in_({T.BTN_CANCEL, T.BTN_MENU}))
async def cmd_cancel(message: Message, state: FSMContext, guard: dict | None) -> None:
    had_flow = await state.get_state() is not None
    await state.clear()
    if guard is None:
        await answer_not_registered(message)
        return
    if had_flow:
        text = "Действие отменено."
    elif message.text == T.BTN_MENU:
        text = "Главное меню."
    else:
        text = T.NO_STEP          # «Отмена» без шага: например, бот перезапускался
    await message.answer(text, reply_markup=menu_for(guard))


@private.callback_query(F.data == "g:cancel")
async def cb_cancel(cb: CallbackQuery, state: FSMContext, bot: Bot, guard: dict | None) -> None:
    await state.clear()
    await edit_callback_text(cb, "Действие отменено.")
    await cb.answer()
    await send_to_user(bot, cb.from_user.id, "Главное меню.", reply_markup=menu_for(guard))


# ====================================================================
# SOS — работает с любого шага
# ====================================================================

@private.message(Command("sos"))
@private.message(F.text == T.BTN_SOS)
async def sos_pressed(message: Message, state: FSMContext, bot: Bot, guard: dict | None,
                      retired: dict | None) -> None:
    guard = guard or retired       # отключённый, но ещё на посту: SOS разрешён
    if guard is None:
        await show_menu(message, None)
        return
    # Сначала сигнал, потом всё остальное: черновик происшествия сохраним после.
    prev_state, prev_data = await state.get_state(), await state.get_data()
    inc, created = svc.sos(guard["id"])
    sent = await common.to_dispatcher(bot, T.sos_dispatcher(inc, repeat=not created),
                                      reply_markup=incident_kb(inc["id"], inc["status"]))
    if inc["lat"] is not None:
        await common.location_to_dispatcher(bot, inc["lat"], inc["lon"])
        await state.clear()
        if sent is not None:
            text = "🆘 Повторный сигнал SOS отправлен диспетчеру вместе с геолокацией. Оставайтесь на связи."
        else:
            text = f"🆘 Повторный сигнал SOS записан.\n{T.DELIVERY_FAILED}"
        await message.answer(text, reply_markup=menu_for(guard))
    else:
        await enter(state, SosFlow.location, incident_id=inc["id"])
        if sent is not None:
            head = "🆘 Сигнал SOS отправлен диспетчеру!" if created else "🆘 Повторный сигнал SOS отправлен диспетчеру!"
        else:
            head = f"🆘 Сигнал SOS записан, но не дошёл до диспетчера.\n{T.DELIVERY_FAILED}"
        await message.answer(f"{head}\nНажмите «{T.BTN_SEND_LOCATION}», чтобы вас быстрее нашли.",
                             reply_markup=location_kb(back=T.BTN_MENU, sos=False))
    await rescue_incident_draft(bot, message.chat.id, guard, prev_state, prev_data)


async def attach_sos_location(message: Message, bot: Bot, guard: dict, incident_id: int,
                              loc: tuple[float, float]) -> None:
    try:
        inc = svc.set_incident_location(incident_id, *loc, guard_id=guard["id"])
    except svc.GuardError as e:
        await message.answer(f"⛔️ {T.h(e)}", reply_markup=menu_for(guard))
        return
    sent = await common.to_dispatcher(bot, T.sos_location_dispatcher(inc))
    await common.location_to_dispatcher(bot, *loc)
    text = ("📍 Диспетчер получил вашу геолокацию. Оставайтесь на связи." if sent is not None
            else f"📍 Геолокация записана.\n{T.DELIVERY_FAILED}")
    await message.answer(text, reply_markup=menu_for(guard))


# ====================================================================
# Кнопки главного меню (сбрасывают текущий шаг)
# ====================================================================

@private.message(Command("shift_start"))
@private.message(F.text == T.BTN_START_SHIFT)
async def start_shift_pressed(message: Message, state: FSMContext, bot: Bot, guard: dict | None) -> None:
    await leave_flow(message, state, bot, guard)
    if guard is None:
        await show_menu(message, None)
        return
    shift = svc.open_shift(guard["id"])
    if shift:
        await message.answer(f"Вы уже на смене: <b>{T.h(shift['object_name'])}</b> "
                             f"с {T.hm(shift['started_at'])}.", reply_markup=main_menu(True))
        return
    await ask_object(message, state, guard)


async def ask_object(message: Message, state: FSMContext, guard: dict) -> None:
    objects = svc.active_objects()
    if not objects:
        await message.answer("Нет активных объектов. Обратитесь к руководителю.",
                             reply_markup=main_menu(False))
        return
    await enter(state, ShiftStart.object)
    main = next((o for o in objects if o["id"] == guard.get("object_id")), None)
    if main is not None:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"✅ Да, {main['name']}", callback_data=f"g:obj:{main['id']}")],
            [InlineKeyboardButton(text="🔄 Другой объект", callback_data="g:objlist")],
            [InlineKeyboardButton(text=T.BTN_CANCEL, callback_data="g:cancel")],
        ])
        await message.answer(f"🏢 Ваш объект: <b>{T.h(main['name'])}</b>. Заступаете на него?",
                             reply_markup=kb)
    else:
        await message.answer("🏢 Выберите объект, на который заступаете:", reply_markup=objects_kb(objects))


@private.message(F.text == T.BTN_HOW_SCAN)
async def how_scan_pressed(message: Message, state: FSMContext, bot: Bot, guard: dict | None) -> None:
    await leave_flow(message, state, bot, guard)
    if guard is None:
        await show_menu(message, None)
        return
    text = T.how_scan_text()
    shift = svc.open_shift(guard["id"])
    if shift:
        text += "\n\n" + T.progress_text(svc.round_progress(shift["id"]))
    await message.answer(text, reply_markup=main_menu(shift is not None))


@private.message(Command("incident"))
@private.message(F.text == T.BTN_INCIDENT)
async def incident_pressed(message: Message, state: FSMContext, bot: Bot, guard: dict | None) -> None:
    await leave_flow(message, state, bot, guard)
    if guard is None:
        await show_menu(message, None)
        return
    await enter(state, IncidentFlow.kind)
    await message.answer("⚠️ Что случилось? Выберите категорию:", reply_markup=incident_kinds_kb())


@private.message(Command("myshift"))
@private.message(F.text == T.BTN_MY_SHIFT)
async def my_shift_pressed(message: Message, state: FSMContext, bot: Bot, guard: dict | None) -> None:
    await leave_flow(message, state, bot, guard)
    if guard is None:
        await show_menu(message, None)
        return
    shift = svc.open_shift(guard["id"])
    if shift is None:
        await message.answer(f"Вы сейчас не на смене. Чтобы начать, нажмите «{T.BTN_START_SHIFT}».",
                             reply_markup=main_menu(False))
        return
    await message.answer(T.summary_text(svc.shift_summary(shift["id"])), reply_markup=main_menu(True))


@private.message(Command("shift_end"))
@private.message(F.text == T.BTN_END_SHIFT)
async def end_shift_pressed(message: Message, state: FSMContext, bot: Bot, guard: dict | None,
                            retired: dict | None) -> None:
    guard = guard or retired       # отключённый охранник может только сдать открытую смену
    await leave_flow(message, state, bot, guard)
    if guard is None:
        await show_menu(message, None)
        return
    shift = svc.open_shift(guard["id"])
    if shift is None:
        await message.answer("Вы сейчас не на смене.", reply_markup=main_menu(False))
        return
    await enter(state, ShiftEnd.confirm, shift_id=shift["id"])
    duration = svc.fmt_duration(svc.as_dt() - svc.as_dt(shift["started_at"]))
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Да, сдать смену", callback_data="g:end:yes")],
        [InlineKeyboardButton(text="↩️ Нет, продолжаю", callback_data="g:end:no")],
    ])
    await message.answer(f"🔴 Сдать смену на объекте <b>{T.h(shift['object_name'])}</b>?\n"
                         f"Смена идёт с {T.hm(shift['started_at'])} ({duration}).", reply_markup=kb)


# ====================================================================
# Callback'и сценариев (g:*)
# ====================================================================

@private.callback_query(F.data == "g:objlist")
async def cb_object_list(cb: CallbackQuery, state: FSMContext, bot: Bot, guard: dict | None) -> None:
    if guard is None:
        await cb.answer(T.NOT_REGISTERED, show_alert=True)
        return
    if svc.open_shift(guard["id"]):
        await cb.answer("Вы уже на смене.", show_alert=True)
        return
    await leave_flow(cb, state, bot, guard)
    await state.set_state(ShiftStart.object)
    objects = svc.active_objects()
    if isinstance(cb.message, Message):
        try:
            await cb.message.edit_text("🏢 Выберите объект, на который заступаете:",
                                       reply_markup=objects_kb(objects))
        except TelegramAPIError:
            log.debug("Не удалось показать список объектов", exc_info=True)
    await cb.answer()


@private.callback_query(F.data.startswith("g:obj:"))
async def cb_object_chosen(cb: CallbackQuery, state: FSMContext, bot: Bot, guard: dict | None) -> None:
    if guard is None:
        await cb.answer(T.NOT_REGISTERED, show_alert=True)
        return
    if svc.open_shift(guard["id"]):
        await cb.answer("Вы уже на смене.", show_alert=True)
        if (await state.get_state() or "").startswith("ShiftStart"):
            await state.clear()        # другие шаги (например, черновик происшествия) не трогаем
        return
    object_id = parse_id((cb.data or "").split(":")[-1])
    obj = svc.get_object(object_id) if object_id is not None else None
    if obj is None or not obj["active"]:
        await cb.answer("Объект недоступен, выберите другой.", show_alert=True)
        return
    await leave_flow(cb, state, bot, guard)
    await enter(state, ShiftStart.selfie, object_id=obj["id"])
    await edit_callback_text(cb, f"🏢 Объект: <b>{T.h(obj['name'])}</b>")
    await cb.answer()
    await send_to_user(bot, cb.from_user.id,
                       "🤳 Сделайте селфи на посту и отправьте его сюда (только фото).",
                       reply_markup=cancel_kb())


@private.callback_query(F.data.startswith("g:inc:"))
async def cb_incident_kind(cb: CallbackQuery, state: FSMContext, bot: Bot, guard: dict | None) -> None:
    if guard is None:
        await cb.answer(T.NOT_REGISTERED, show_alert=True)
        return
    kind = (cb.data or "").split(":")[-1]
    if kind not in svc.INCIDENT_KINDS:
        await cb.answer("Неизвестная категория.")
        return
    if await state.get_state() == IncidentFlow.location.state:
        # Описание уже прислано: меняем только категорию черновика, а не начинаем заново.
        await state.update_data(kind=kind)
        await edit_callback_text(cb, f"⚠️ Категория: <b>{T.h(svc.INCIDENT_KINDS[kind])}</b>")
        await cb.answer("Категория изменена.")
        await send_to_user(bot, cb.from_user.id,
                           f"Категория изменена на «{T.h(svc.INCIDENT_KINDS[kind])}». "
                           f"📍 Отправьте геолокацию места или нажмите «{T.BTN_SKIP}».",
                           reply_markup=location_kb(skip=True))
        return
    await leave_flow(cb, state, bot, guard)
    await enter(state, IncidentFlow.content, kind=kind)
    await edit_callback_text(cb, f"⚠️ Категория: <b>{T.h(svc.INCIDENT_KINDS[kind])}</b>")
    await cb.answer()
    await send_to_user(bot, cb.from_user.id,
                       "✍️ Опишите, что произошло, одним сообщением: текст, фото с подписью, "
                       "видео или голосовое.", reply_markup=cancel_kb())


@private.callback_query(F.data == "g:end:yes")
async def cb_end_yes(cb: CallbackQuery, state: FSMContext, bot: Bot, guard: dict | None,
                     retired: dict | None) -> None:
    guard = guard or retired
    if guard is None:
        await cb.answer(T.NOT_REGISTERED, show_alert=True)
        return
    shift = svc.open_shift(guard["id"])
    if shift is None:
        await leave_flow(cb, state, bot, guard)
        await edit_callback_text(cb, "Смена уже закрыта.")
        await cb.answer()
        return
    await leave_flow(cb, state, bot, guard)       # старая кнопка посреди черновика происшествия
    await enter(state, ShiftEnd.location, shift_id=shift["id"])
    await edit_callback_text(cb, f"🔴 Сдача смены: <b>{T.h(shift['object_name'])}</b>")
    await cb.answer()
    await send_to_user(bot, cb.from_user.id,
                       f"📍 Отправьте геолокацию кнопкой «{T.BTN_SEND_LOCATION}» или нажмите «{T.BTN_SKIP}».",
                       reply_markup=location_kb(skip=True))


@private.callback_query(F.data == "g:end:no")
async def cb_end_no(cb: CallbackQuery, state: FSMContext, bot: Bot, guard: dict | None,
                    retired: dict | None) -> None:
    guard = guard or retired
    await leave_flow(cb, state, bot, guard)
    await edit_callback_text(cb, "↩️ Смена продолжается.")
    await cb.answer()
    await send_to_user(bot, cb.from_user.id, "Главное меню.", reply_markup=menu_for(guard))


@private.callback_query(F.data.startswith("g:"))
async def cb_stale(cb: CallbackQuery) -> None:
    await cb.answer("Кнопка устарела. Откройте меню заново.")


# ====================================================================
# Отметка точки (/start cp_<code>)
# ====================================================================

_INCIDENT_STARTED = (IncidentFlow.kind.state, IncidentFlow.content.state)
_SHIFT_ENDING = (ShiftEnd.confirm.state, ShiftEnd.location.state, ShiftEnd.note.state)


async def handle_scan(message: Message, state: FSMContext, bot: Bot, guard: dict | None,
                      code: str) -> None:
    if guard is None:
        await show_menu(message, None)
        return
    st = await state.get_state()
    # Отметка посреди другого сценария не должна молча стереть его.
    if st in _INCIDENT_STARTED:
        await message.answer("⛔️ Точка не отмечена: вы оформляете происшествие. Закончите его "
                             f"(или нажмите «{T.BTN_CANCEL}») и отсканируйте метку ещё раз.")
        return
    if st in _SHIFT_ENDING:
        await message.answer("⛔️ Точка не отмечена: вы сдаёте смену. Если смена продолжается, "
                             f"нажмите «{T.BTN_CANCEL}» (или /cancel) и отсканируйте метку ещё раз.")
        return
    res = svc.scan_checkpoint(guard["id"], code)
    if not res.ok:
        await message.answer(T.scan_error(res), reply_markup=menu_for(guard) if st is None else None)
        return
    assert res.scan is not None and res.shift is not None
    # Описание происшествия уже прислано (ждали геолокацию) — сохраняем его без геолокации.
    await leave_flow(message, state, bot, guard)
    progress = svc.round_progress(res.shift["id"])
    if res.needs_location:
        await enter(state, ScanFlow.location, scan_id=res.scan["id"])
        kb: ReplyKeyboardMarkup = location_kb(back=T.BTN_MENU)
    else:
        kb = main_menu(True)
    await message.answer(T.scan_reply(res, progress), reply_markup=kb)


async def finish_scan_location(message: Message, bot: Bot, guard: dict, scan_id: int,
                               loc: tuple[float, float]) -> None:
    try:
        res = svc.confirm_scan_location(scan_id, *loc, guard_id=guard["id"])
    except svc.GuardError as e:
        await message.answer(f"⛔️ {T.h(e)}", reply_markup=menu_for(guard))
        return
    text = T.scan_location_reply(res)
    shift = svc.open_shift(guard["id"])
    if shift is not None and shift["id"] == res["scan"]["shift_id"]:
        text += "\n" + T.progress_text(svc.round_progress(shift["id"]))
    await message.answer(text, reply_markup=menu_for(guard))
    if res["far"]:
        await common.to_dispatcher(bot, T.checkpoint_far_dispatcher(res, guard))
        await common.location_to_dispatcher(bot, *loc)


@private.message(ScanFlow.location, F.location)
async def scan_location(message: Message, state: FSMContext, bot: Bot, guard: dict | None) -> None:
    loc = await take_location(message)
    if loc is None or guard is None:
        return
    data = await state.get_data()
    await state.clear()
    await finish_scan_location(message, bot, guard, int(data["scan_id"]), loc)


@private.message(ScanFlow.location)
async def scan_location_other(message: Message) -> None:
    await message.answer(f"📍 Нажмите «{T.BTN_SEND_LOCATION}», чтобы подтвердить отметку, "
                         f"или «{T.BTN_MENU}».")


# ====================================================================
# Заступление на смену: объект → селфи → геолокация
# ====================================================================

@private.message(ShiftStart.object)
async def shift_object_other(message: Message, state: FSMContext, guard: dict | None) -> None:
    if guard is None:
        await state.clear()
        await show_menu(message, None)
        return
    await ask_object(message, state, guard)


@private.message(ShiftStart.selfie, F.photo)
async def shift_selfie(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.forward_origin is not None:
        await message.answer("⛔️ Пересланное фото не подходит. Сделайте новое селфи на посту.")
        return
    assert message.photo
    try:
        path = await common.save_media(bot, message.photo[-1].file_id, "selfies", "jpg")
    except Exception:
        log.exception("Не удалось сохранить селфи")
        await message.answer("Не удалось сохранить фото. Отправьте его ещё раз.")
        return
    await state.update_data(selfie=path)
    await state.set_state(ShiftStart.location)
    await message.answer(f"📍 Теперь отправьте геолокацию кнопкой «{T.BTN_SEND_LOCATION}».",
                         reply_markup=location_kb())


@private.message(ShiftStart.selfie)
async def shift_selfie_other(message: Message) -> None:
    await message.answer("🤳 Нужно фото: сделайте селфи на посту камерой телефона и отправьте сюда.")


@private.message(ShiftStart.location, F.location)
async def shift_location(message: Message, state: FSMContext, bot: Bot, guard: dict | None) -> None:
    loc = await take_location(message)
    if loc is None or guard is None:
        return
    data = await state.get_data()
    await state.clear()
    if not data.get("object_id"):
        await message.answer(T.NO_STEP, reply_markup=main_menu(False))
        return
    try:
        res = svc.start_shift(guard["id"], int(data["object_id"]), lat=loc[0], lon=loc[1],
                              selfie=data.get("selfie"))
    except svc.GuardError as e:
        await message.answer(f"⛔️ {T.h(e)}", reply_markup=menu_for(guard))
        return
    await message.answer(T.shift_started_guard(res), reply_markup=main_menu(True))
    selfie = data.get("selfie")
    await common.to_dispatcher(bot, T.shift_started_dispatcher(res), media_path=selfie,
                               media_type="photo" if selfie else None)
    if res["far"]:
        await common.location_to_dispatcher(bot, *loc)


@private.message(ShiftStart.location)
async def shift_location_other(message: Message) -> None:
    await message.answer(f"📍 Отправьте геолокацию кнопкой «{T.BTN_SEND_LOCATION}» "
                         f"или нажмите «{T.BTN_CANCEL}».")


# ====================================================================
# Происшествие: категория → описание → геолокация
# ====================================================================

@private.message(IncidentFlow.kind)
async def incident_kind_other(message: Message) -> None:
    await message.answer("Выберите категорию кнопкой выше:", reply_markup=incident_kinds_kb())


# Больше этого Bot API не отдаёт боту файл (getFile): такой файл пересылаем диспетчеру как есть.
DOWNLOAD_LIMIT = 20 * 1024 * 1024


def incident_media(message: Message) -> tuple[str, str, str, int | None, str] | None:
    """(file_id, расширение, media_type, размер, название для охранника) или None."""
    if message.photo:
        p = message.photo[-1]
        return p.file_id, "jpg", "photo", p.file_size, "фото"
    if message.video:
        return message.video.file_id, "mp4", "video", message.video.file_size, "видео"
    if message.video_note:
        return message.video_note.file_id, "mp4", "video", message.video_note.file_size, "видеосообщение"
    if message.voice:
        return message.voice.file_id, "ogg", "voice", message.voice.file_size, "голосовое"
    return None


@private.message(IncidentFlow.content)
async def incident_content(message: Message, state: FSMContext, bot: Bot) -> None:
    media = incident_media(message)
    if media is None and (not message.text or message.text.startswith("/") or message.text == T.BTN_SKIP):
        await message.answer("Пришлите текст, фото, видео или голосовое сообщение.")
        return
    data = await state.get_data()
    # Сразу на следующий шаг, ещё до скачивания: остальные сообщения альбома
    # попадут в incident_album_extra, а не перезапишут это описание.
    await state.set_state(IncidentFlow.location)
    await state.update_data(text=message.text or message.caption or data.get("text"),
                            media_group_id=message.media_group_id, media_path=None, media_type=None,
                            media_lost=None, originals=[])
    note = ""
    if media is not None:
        file_id, ext, media_type, size, label = media
        reason = None
        if size and size > DOWNLOAD_LIMIT:
            reason = "файл больше 20 МБ"
        else:
            try:
                path = await common.save_media(bot, file_id, "incidents", ext)
            except Exception as e:      # getFile отказал (в т.ч. «file is too big») или сеть
                log.exception("Не удалось сохранить медиа происшествия")
                reason = "файл больше 20 МБ" if "too big" in str(e).lower() else "не удалось скачать файл"
            else:
                await state.update_data(media_path=path, media_type=media_type)
        if reason is not None:
            # Происшествие создаём без файла, а оригинал диспетчер получит пересылкой.
            await state.update_data(media_lost=reason, originals=[message.message_id])
            why = f"{reason} — это лимит Telegram для ботов" if "20 МБ" in reason else reason
            note = (f"⚠️ {label.capitalize()} не сохранено в карточку ({why}). "
                    "Диспетчер получит оригинал пересылкой.\n\n")
    await message.answer(f"{note}📍 Отправьте геолокацию места или нажмите «{T.BTN_SKIP}».",
                         reply_markup=location_kb(skip=True))


async def finish_incident(message: Message, state: FSMContext, bot: Bot, guard: dict,
                          loc: tuple[float, float] | None) -> None:
    data = await state.get_data()
    await state.clear()
    if not data.get("kind"):
        await message.answer(T.NO_STEP, reply_markup=menu_for(guard))
        return
    inc, delivered = await save_incident(bot, message.chat.id, guard, data, loc)
    if delivered:
        text = f"✅ Происшествие №{inc['id']} передано диспетчеру."
    else:
        text = f"📝 Происшествие №{inc['id']} сохранено.\n{T.DELIVERY_FAILED}"
    await message.answer(text, reply_markup=menu_for(guard))


@private.message(IncidentFlow.location, F.media_group_id)
async def incident_album_extra(message: Message, state: FSMContext) -> None:
    """Остальные фото/видео альбома: описание не затираем, оригиналы уйдут диспетчеру."""
    data = await state.get_data()
    if message.media_group_id != data.get("media_group_id"):
        await incident_location_other(message)
        return
    update: dict[str, Any] = {"originals": [*(data.get("originals") or []), message.message_id]}
    caption, text = message.caption, data.get("text") or ""
    if caption and caption not in text:
        update["text"] = f"{text}\n{caption}" if text else caption
    await state.update_data(**update)


@private.message(IncidentFlow.location, F.location)
async def incident_location(message: Message, state: FSMContext, bot: Bot, guard: dict | None) -> None:
    loc = await take_location(message)
    if loc is None or guard is None:
        return
    await finish_incident(message, state, bot, guard, loc)


@private.message(IncidentFlow.location, F.text == T.BTN_SKIP)
async def incident_location_skip(message: Message, state: FSMContext, bot: Bot, guard: dict | None) -> None:
    if guard is None:
        return
    await finish_incident(message, state, bot, guard, None)


@private.message(IncidentFlow.location)
async def incident_location_other(message: Message) -> None:
    await message.answer(f"📍 Отправьте геолокацию кнопкой или нажмите «{T.BTN_SKIP}».")


# ====================================================================
# SOS: геолокация
# ====================================================================

@private.message(SosFlow.location, F.location)
async def sos_location(message: Message, state: FSMContext, bot: Bot, guard: dict | None,
                       retired: dict | None) -> None:
    guard = guard or retired
    loc = await take_location(message)
    if loc is None or guard is None:
        return
    data = await state.get_data()
    await state.clear()
    await attach_sos_location(message, bot, guard, int(data["incident_id"]), loc)


@private.message(SosFlow.location)
async def sos_location_other(message: Message) -> None:
    await message.answer(f"📍 Нажмите «{T.BTN_SEND_LOCATION}», чтобы диспетчер увидел, где вы.")


# ====================================================================
# Сдача смены: подтверждение → геолокация → заметка
# ====================================================================

@private.message(ShiftEnd.confirm)
async def end_confirm_other(message: Message) -> None:
    await message.answer("Подтвердите сдачу смены кнопкой выше или нажмите «↩️ Нет, продолжаю».")


async def ask_end_note(message: Message, state: FSMContext, loc: tuple[float, float] | None) -> None:
    await state.update_data(lat=loc[0] if loc else None, lon=loc[1] if loc else None)
    await state.set_state(ShiftEnd.note)
    await message.answer("📝 Напишите заметку о смене (замечания, что передать сменщику) "
                         f"или нажмите «{T.BTN_SKIP}».", reply_markup=cancel_kb(skip=True))


@private.message(ShiftEnd.location, F.location)
async def end_location(message: Message, state: FSMContext) -> None:
    loc = await take_location(message)
    if loc is None:
        return
    await ask_end_note(message, state, loc)


@private.message(ShiftEnd.location, F.text == T.BTN_SKIP)
async def end_location_skip(message: Message, state: FSMContext) -> None:
    await ask_end_note(message, state, None)


@private.message(ShiftEnd.location)
async def end_location_other(message: Message) -> None:
    await message.answer(f"📍 Отправьте геолокацию кнопкой или нажмите «{T.BTN_SKIP}».")


async def finish_end_shift(message: Message, state: FSMContext, bot: Bot, guard: dict,
                           note: str | None) -> None:
    data = await state.get_data()
    await state.clear()
    shift_id = data.get("shift_id")
    if not shift_id:
        await message.answer(T.NO_STEP, reply_markup=menu_for(guard))
        return
    try:
        summary = svc.end_shift(int(shift_id), lat=data.get("lat"), lon=data.get("lon"), note=note)
    except svc.GuardError as e:
        await message.answer(f"⛔️ {T.h(e)}", reply_markup=menu_for(guard))
        return
    # Смена уже закрыта в БД: что бы ни случилось с ответом охраннику, диспетчер узнает.
    try:
        await message.answer(T.summary_text(summary, title="🔴 Смена сдана. Итог смены") +
                             "\n\nСпасибо за работу!", reply_markup=menu_for(guard))
    except TelegramAPIError:
        log.exception("Не удалось отправить охраннику итог смены %s", shift_id)
        await send_to_user(bot, message.chat.id, "🔴 Смена сдана. Спасибо за работу!",
                           reply_markup=menu_for(guard))
    await common.to_dispatcher(bot, T.shift_ended_dispatcher(summary))


@private.message(ShiftEnd.note, F.text == T.BTN_SKIP)
async def end_note_skip(message: Message, state: FSMContext, bot: Bot, guard: dict | None,
                        retired: dict | None) -> None:
    guard = guard or retired
    if guard is None:
        return
    await finish_end_shift(message, state, bot, guard, None)


@private.message(ShiftEnd.note, F.text)
async def end_note(message: Message, state: FSMContext, bot: Bot, guard: dict | None,
                   retired: dict | None) -> None:
    guard = guard or retired
    if guard is None:
        return
    text = message.text or ""
    if text.startswith("/"):
        await message.answer(f"Напишите заметку текстом или нажмите «{T.BTN_SKIP}».")
        return
    if len(text) > T.NOTE_MAX:
        await message.answer(T.note_too_long(len(text)))
        return
    await finish_end_shift(message, state, bot, guard, text)


@private.message(ShiftEnd.note)
async def end_note_other(message: Message) -> None:
    await message.answer(f"Заметку нужно написать текстом. Или нажмите «{T.BTN_SKIP}».")


# ====================================================================
# Без активного шага
# ====================================================================

@private.message(StateFilter(None), F.location)
async def location_without_step(message: Message, bot: Bot, guard: dict | None,
                                retired: dict | None) -> None:
    """Геолокация вне сценария: например, шаг потерялся."""
    if guard is None and retired is None:
        await show_menu(message, None)
        return
    loc = await take_location(message)
    if loc is None:
        return
    target = svc.pending_location_target((guard or retired)["id"])  # type: ignore[index]
    if guard is None:              # отключённый на посту: геолокация только к его SOS
        if target and target[0] == "sos":
            await attach_sos_location(message, bot, retired, target[1], loc)  # type: ignore[arg-type]
        else:
            await answer_not_registered(message)
        return
    if target and target[0] == "sos":
        await attach_sos_location(message, bot, guard, target[1], loc)
    elif target and target[0] == "scan":
        await finish_scan_location(message, bot, guard, target[1], loc)
    else:
        await message.answer(T.NO_STEP, reply_markup=menu_for(guard))


@private.message(StateFilter(None), F.text == T.BTN_SKIP)
@private.message(StateFilter(None), F.photo | F.video | F.video_note | F.voice | F.document)
async def action_without_step(message: Message, guard: dict | None) -> None:
    """«Пропустить» или файл вне сценария: шаг потерян (например, бот перезапускался)."""
    if guard is None:
        await answer_not_registered(message)
        return
    await message.answer(T.NO_STEP, reply_markup=menu_for(guard))


@private.message(_not_awake)
async def fallback(message: Message, guard: dict | None) -> None:
    await show_menu(message, guard)


# ====================================================================
# Любые чаты, последним: прочие callback'и
# ====================================================================

def _not_awake_cb(cb: CallbackQuery) -> bool:
    """Callback'и awake:* — роутер watch, их не трогаем."""
    return not (cb.data or "").startswith("awake:")


@tail.callback_query(_not_awake_cb)
async def cb_unknown(cb: CallbackQuery) -> None:
    """Подделанная или устаревшая кнопка: отвечаем, чтобы кнопка не «крутилась»."""
    await cb.answer("Кнопка устарела.")


router.include_router(tail)
