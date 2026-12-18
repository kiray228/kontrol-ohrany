"""Сценарии охранника в Telegram. ВЛАДЕЛЕЦ: сессия «Бот охранника». См. CONTRACT.md.

Работа с БД — bot/guard_service.py, тексты — bot/guard_texts.py, брошенные на полпути
шаги (черновик происшествия, незаконченное заступление и сдача смены) — bot/guard_drafts.py.

Порядок обработчиков важен:
  * `router` (любые чаты): /chatid и кнопки диспетчера `inc:*`;
  * `private` (только личка): охранника отключили посреди шага, /start, отмена, SOS,
    кнопки меню (сбрасывают текущий шаг, черновик происшествия сохраняют), callback'и `g:*`,
    шаги сценариев (FSM), без шага: геолокация, «Пропустить», фото/видео/файл (предлагаем
    оформить происшествие), запасной ответ меню;
  * `tail` (любые чаты, последним): прочие callback'и — «Кнопка устарела».
Callback'и `awake:*` и команду /awake_now не перехватываем: это роутер watch.

Ответы на нажатия — через answer_cb (без исключений: нажатие после перезапуска бота Telegram
отвергает), повторные нажатия после завершённого шага узнаются по отметке mark_done.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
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
from bot import watch_service
from shared.config import settings
from shared.db import parse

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


async def answer_cb(cb: CallbackQuery, text: str | None = None, show_alert: bool = False) -> None:
    """Ответ на нажатие кнопки без исключений.

    Нажатие, сделанное пока бот перезапускался, приходит позже, и Telegram отвечает
    «query is too old». Исключение оборвало бы обработчик посередине: шаг уже сменился,
    а охранник не получил бы следующую подсказку (например, «сделайте селфи»).
    """
    try:
        await cb.answer(text, show_alert=show_alert)
    except TelegramAPIError as e:
        log.info("Не удалось ответить на нажатие кнопки: %s", e)


async def answer_unregistered(cb: CallbackQuery) -> None:
    """Кнопку нажал не привязанный или отключённый охранник."""
    former = svc.former_guard_by_tg(cb.from_user.id)
    await answer_cb(cb, T.DISABLED if former else T.NOT_REGISTERED, show_alert=True)


async def reply_safe(message: Message, text: str, **kwargs: Any) -> None:
    """Ответ охраннику, сбой которого не должен сорвать следующий шаг (уведомление диспетчера)."""
    try:
        await message.answer(text, **kwargs)
    except TelegramAPIError:
        log.exception("Не удалось ответить охраннику в чат %s", message.chat.id)


async def notify_dispatcher(bot: Bot, text: str, *, media_path: str | None = None,
                            media_type: str | None = None,
                            loc: tuple[float, float] | None = None) -> bool:
    """Заступление, сдача смены, точка не на месте — в чат диспетчеров (и геолокация, если loc).

    Если чат недоступен (сеть, 429, 5xx), текст ложится в очередь dispatch_outbox: фоновый
    цикл (bot/watch.py) дошлёт его с пометкой о задержке. SOS и происшествия сюда не идут
    (CONTRACT.md): при недоставке охраннику сразу говорят позвонить.
    """
    sent = await common.to_dispatcher(bot, text, media_path=media_path, media_type=media_type)
    if sent is not None:
        if loc:
            await common.location_to_dispatcher(bot, *loc)
        return True
    if settings.dispatcher_chat_id:
        queued = text + (f"\n📍 Геолокация: {loc[0]:.6f}, {loc[1]:.6f} — "
                         f"https://maps.google.com/?q={loc[0]:.6f},{loc[1]:.6f}" if loc else "")
        try:
            watch_service.outbox_add(queued, datetime.now(), "не удалось отправить сразу (см. журнал бота)")
        except Exception:
            log.exception("Не удалось поставить сообщение диспетчеру в очередь")
    return False


# Повторное нажатие после завершённого шага («Пропустить» дважды, вторая геолокация):
# в данных FSM (шага уже нет) остаётся отметка «что сделано», и бот отвечает «уже сделано»,
# а не «начните заново» — иначе охранник повторит и создаст второе происшествие.
DONE_TTL = timedelta(minutes=svc.PENDING_LOCATION_MIN)


async def mark_done(state: FSMContext, text: str, **extra: Any) -> None:
    await state.set_state(None)
    await state.set_data({"done": text, "done_at": svc.as_ts(), **extra})


def recent_done(data: dict[str, Any]) -> dict[str, Any] | None:
    at = parse(data.get("done_at")) if data.get("done") else None
    if at is None:
        return None
    return data if timedelta(0) <= svc.as_dt() - at <= DONE_TTL else None


def _not_awake(message: Message) -> bool:
    """Команды /awake* — это роутер watch, их не трогаем."""
    return not (message.text or "").startswith("/awake")


# ---------- происшествие: сохранение и черновики ----------

async def save_incident(bot: Bot, chat_id: int, guard: dict, data: dict[str, Any],
                        loc: tuple[float, float] | None, at: str | None = None) -> tuple[dict, bool]:
    """Создаёт происшествие из данных сценария и отправляет его диспетчеру.

    Оригиналы, которые бот не сохранил (остальные фото альбома, файл больше 20 МБ),
    копируются диспетчеру следующими сообщениями. at — время происшествия, если не сейчас
    (черновик, отправленный фоновой проверкой). Возвращает (происшествие, доставлено_ли).
    """
    inc = svc.create_incident(
        guard["id"], data["kind"], text=data.get("text"), media_path=data.get("media_path"),
        media_type=data.get("media_type"), lat=loc[0] if loc else None, lon=loc[1] if loc else None,
        now=at,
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
        await answer_cb(cb, "Неизвестная кнопка")
        return
    action = parts[1]
    chat_id = cb.message.chat.id if cb.message else None
    if settings.dispatcher_chat_id and chat_id != settings.dispatcher_chat_id:
        await answer_cb(cb, "Эта кнопка работает только в чате диспетчеров.", show_alert=True)
        return
    # В группе диспетчеров все, кроме охранников с обычной ролью, считаются диспетчерами.
    presser = svc.guard_by_tg(cb.from_user.id)
    if presser is not None and (presser.get("role") or "guard") == "guard":
        await answer_cb(cb, T.DISPATCHER_ONLY, show_alert=True)
        return
    by = who(cb.from_user)
    inc, result = svc.set_incident_status(incident_id, action, by, by_tg_user_id=cb.from_user.id)
    if inc is None:
        await answer_cb(cb, "Происшествие не найдено: возможно, данные очищены. Подробности — в веб-панели.", show_alert=True)
        await _refresh_markup(cb, None)      # кнопки, которые никуда не ведут, убираем
        return
    # Карточка всегда перестраивается из БД: статус и полная история нажатий.
    await _render_card(cb, inc)
    if result != "ok":
        note = {"same": "Уже в работе." if action == "work" else "Уже закрыто.",
                "closed": "Происшествие уже закрыто."}.get(result, "Статус не изменён.")
        await answer_cb(cb, note)
        return
    await answer_cb(cb, "Взято в работу." if action == "work" else "Закрыто.")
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
        text = T.NOTHING_TO_CANCEL
    await message.answer(text, reply_markup=menu_for(guard))


@private.callback_query(F.data == "g:cancel")
async def cb_cancel(cb: CallbackQuery, state: FSMContext, bot: Bot, guard: dict | None,
                    retired: dict | None) -> None:
    await state.clear()
    await edit_callback_text(cb, "Действие отменено.")
    await answer_cb(cb)
    # отключённому на посту — его клавиатуру «Сдать смену / SOS», а не пустую
    await send_to_user(bot, cb.from_user.id, "Главное меню.", reply_markup=menu_for(guard or retired))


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


async def attach_sos_location(message: Message, state: FSMContext, bot: Bot, guard: dict,
                              incident_id: int, loc: tuple[float, float]) -> None:
    try:
        inc = svc.set_incident_location(incident_id, *loc, guard_id=guard["id"])
    except svc.GuardError as e:
        await message.answer(f"⛔️ {T.h(e)}", reply_markup=menu_for(guard))
        return
    sent = await common.to_dispatcher(bot, T.sos_location_dispatcher(inc))
    await common.location_to_dispatcher(bot, *loc)
    await mark_done(state, "📍 Диспетчер уже получил вашу геолокацию к SOS.")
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
        await message.answer(T.already_on_shift(shift), reply_markup=main_menu(True))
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
    await ask_end_confirm(message, shift)


def end_confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Да, сдать смену", callback_data="g:end:yes")],
        [InlineKeyboardButton(text="↩️ Нет, продолжаю", callback_data="g:end:no")],
    ])


async def ask_end_confirm(message: Message, shift: dict) -> None:
    duration = svc.fmt_duration(svc.as_dt() - svc.as_dt(shift["started_at"]))
    await message.answer(T.end_confirm_text(shift, duration), reply_markup=end_confirm_kb())


# ====================================================================
# Callback'и сценариев (g:*)
# ====================================================================

@private.callback_query(F.data == "g:objlist")
async def cb_object_list(cb: CallbackQuery, state: FSMContext, bot: Bot, guard: dict | None) -> None:
    if guard is None:
        await answer_unregistered(cb)
        return
    if svc.open_shift(guard["id"]):
        await answer_cb(cb, "Вы уже на смене.", show_alert=True)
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
    await answer_cb(cb)


@private.callback_query(F.data.startswith("g:obj:"))
async def cb_object_chosen(cb: CallbackQuery, state: FSMContext, bot: Bot, guard: dict | None) -> None:
    if guard is None:
        await answer_unregistered(cb)
        return
    if svc.open_shift(guard["id"]):
        await answer_cb(cb, "Вы уже на смене.", show_alert=True)
        if (await state.get_state() or "").startswith("ShiftStart"):
            await state.clear()        # другие шаги (например, черновик происшествия) не трогаем
        return
    object_id = parse_id((cb.data or "").split(":")[-1])
    obj = svc.get_object(object_id) if object_id is not None else None
    if obj is None or not obj["active"]:
        await answer_cb(cb, "Объект недоступен, выберите другой.", show_alert=True)
        return
    if (await state.get_state() == ShiftStart.selfie.state
            and (await state.get_data()).get("object_id") == obj["id"]):
        # повторное нажатие той же кнопки: второй раз «сделайте селфи» не присылаем
        await answer_cb(cb, "Объект уже выбран — пришлите селфи.")
        return
    await leave_flow(cb, state, bot, guard)
    await enter(state, ShiftStart.selfie, object_id=obj["id"])
    await edit_callback_text(cb, f"🏢 Объект: <b>{T.h(obj['name'])}</b>")
    await answer_cb(cb)
    await send_to_user(bot, cb.from_user.id,
                       "🤳 Сделайте селфи на посту и отправьте его сюда (только фото).",
                       reply_markup=cancel_kb())


@private.callback_query(F.data.startswith("g:inc:"))
async def cb_incident_kind(cb: CallbackQuery, state: FSMContext, bot: Bot, guard: dict | None) -> None:
    if guard is None:
        await answer_unregistered(cb)
        return
    kind = (cb.data or "").split(":")[-1]
    if kind not in svc.INCIDENT_KINDS:
        await answer_cb(cb, "Неизвестная категория.")
        return
    st, data = await state.get_state(), await state.get_data()
    title = T.h(svc.INCIDENT_KINDS[kind])
    if st == IncidentFlow.location.state:
        # Описание уже прислано: меняем только категорию черновика, а не начинаем заново.
        await state.update_data(kind=kind)
        await edit_callback_text(cb, f"⚠️ Категория: <b>{title}</b>")
        await answer_cb(cb, "Категория изменена.")
        await send_to_user(bot, cb.from_user.id, f"Категория изменена на «{title}».\n{T.INCIDENT_LOCATION_ASK}",
                           reply_markup=location_kb(skip=True))
        return
    if st == IncidentFlow.kind.state and data.get("content"):
        # Описание прислали раньше категории (или фото без кнопки «Происшествие»): сразу к геолокации.
        await state.update_data(kind=kind)
        await state.set_state(IncidentFlow.location)
        await edit_callback_text(cb, f"⚠️ Категория: <b>{title}</b>")
        await answer_cb(cb)
        await send_to_user(bot, cb.from_user.id, T.INCIDENT_LOCATION_ASK, reply_markup=location_kb(skip=True))
        return
    if st == IncidentFlow.content.state and data.get("kind") == kind:
        await answer_cb(cb, "Категория уже выбрана — опишите, что произошло.")   # повторное нажатие
        return
    await leave_flow(cb, state, bot, guard)
    await enter(state, IncidentFlow.content, kind=kind)
    await edit_callback_text(cb, f"⚠️ Категория: <b>{title}</b>")
    await answer_cb(cb)
    await send_to_user(bot, cb.from_user.id, T.INCIDENT_DESCRIBE_ASK, reply_markup=cancel_kb())


@private.callback_query(F.data == "g:end:yes")
async def cb_end_yes(cb: CallbackQuery, state: FSMContext, bot: Bot, guard: dict | None,
                     retired: dict | None) -> None:
    guard = guard or retired
    if guard is None:
        await answer_unregistered(cb)
        return
    shift = svc.open_shift(guard["id"])
    if shift is None:
        await leave_flow(cb, state, bot, guard)
        await edit_callback_text(cb, "Смена уже закрыта.")
        await answer_cb(cb)
        return
    if (await state.get_state() in (ShiftEnd.location.state, ShiftEnd.note.state)
            and (await state.get_data()).get("shift_id") == shift["id"]):
        await answer_cb(cb, "Вы уже сдаёте смену — следуйте подсказке ниже.")   # повторное нажатие
        return
    await leave_flow(cb, state, bot, guard)       # старая кнопка посреди черновика происшествия
    await enter(state, ShiftEnd.location, shift_id=shift["id"])
    await edit_callback_text(cb, f"🔴 Сдача смены: <b>{T.h(shift['object_name'])}</b>")
    await answer_cb(cb)
    await send_to_user(bot, cb.from_user.id,
                       f"📍 Отправьте геолокацию кнопкой «{T.BTN_SEND_LOCATION}» или нажмите «{T.BTN_SKIP}».",
                       reply_markup=location_kb(skip=True))


@private.callback_query(F.data == "g:end:no")
async def cb_end_no(cb: CallbackQuery, state: FSMContext, bot: Bot, guard: dict | None,
                    retired: dict | None) -> None:
    guard = guard or retired
    await leave_flow(cb, state, bot, guard)
    await edit_callback_text(cb, "↩️ Смена продолжается.")
    await answer_cb(cb)
    await send_to_user(bot, cb.from_user.id, "Главное меню.", reply_markup=menu_for(guard))


@private.callback_query(F.data.startswith("g:"))
async def cb_stale(cb: CallbackQuery) -> None:
    await answer_cb(cb, "Кнопка устарела. Откройте меню заново.")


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


def location_accuracy(message: Message) -> float | None:
    """Точность геолокации в метрах, если телефон её сообщил."""
    return message.location.horizontal_accuracy if message.location else None


async def finish_scan_location(message: Message, state: FSMContext, bot: Bot, guard: dict,
                               scan_id: int, loc: tuple[float, float]) -> None:
    try:
        res = svc.confirm_scan_location(scan_id, *loc, guard_id=guard["id"])
    except svc.GuardError as e:
        await message.answer(f"⛔️ {T.h(e)}", reply_markup=menu_for(guard))
        return
    name = res["scan"]["checkpoint_name"]
    await mark_done(state, f"✅ Геолокация к точке «{T.h(name)}» уже получена.")
    text = T.scan_location_reply(res)
    shift = svc.open_shift(guard["id"])
    if shift is not None and shift["id"] == res["scan"]["shift_id"]:
        text += "\n" + T.progress_text(svc.round_progress(shift["id"]))
    # Сбой ответа охраннику не должен помешать тревоге «точка не на месте».
    await reply_safe(message, text, reply_markup=menu_for(guard))
    if res["far"]:
        await notify_dispatcher(bot, T.checkpoint_far_dispatcher(res, guard, location_accuracy(message)),
                                loc=loc)


@private.message(ScanFlow.location, F.location)
async def scan_location(message: Message, state: FSMContext, bot: Bot, guard: dict | None) -> None:
    loc = await take_location(message)
    if loc is None or guard is None:
        return
    data = await state.get_data()
    await state.clear()
    await finish_scan_location(message, state, bot, guard, int(data["scan_id"]), loc)


@private.message(ScanFlow.location)
async def scan_location_other(message: Message) -> None:
    await message.answer(T.ask_location_again("Нужна геолокация, чтобы подтвердить отметку точки.", T.BTN_MENU),
                         reply_markup=location_kb(back=T.BTN_MENU))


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


# Картинки, присланные файлом («без сжатия»): их бот сохраняет как фото.
IMAGE_TYPES = {"image/jpeg": "jpg", "image/png": "png"}


def image_document(message: Message) -> tuple[str, str, int | None] | None:
    """(file_id, расширение, размер) для фото, отправленного файлом, иначе None."""
    d = message.document
    ext = IMAGE_TYPES.get((d.mime_type or "").lower()) if d else None
    return (d.file_id, ext, d.file_size) if d and ext else None


@private.message(ShiftStart.selfie, F.photo | F.document)
async def shift_selfie(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.photo:
        file_id, ext = message.photo[-1].file_id, "jpg"
    else:
        doc = image_document(message)
        if doc is None or (doc[2] or 0) > DOWNLOAD_LIMIT:
            await shift_selfie_other(message)
            return
        file_id, ext = doc[0], doc[1]
    if message.forward_origin is not None:
        await message.answer("⛔️ Пересланное фото не подходит. Сделайте новое селфи на посту.")
        return
    try:
        path = await common.save_media(bot, file_id, "selfies", ext)
    except Exception:
        log.exception("Не удалось сохранить селфи")
        await message.answer("Не удалось сохранить фото. Отправьте его ещё раз.")
        return
    await state.update_data(selfie=path)
    await state.set_state(ShiftStart.location)
    await message.answer(T.SHIFT_LOCATION_ASK, reply_markup=location_kb())


@private.message(ShiftStart.selfie)
async def shift_selfie_other(message: Message) -> None:
    await message.answer("🤳 Нужно фото: сделайте селфи на посту камерой телефона и отправьте сюда.",
                         reply_markup=cancel_kb())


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
    await mark_done(state, "✅ Смена уже начата.")
    # Смена уже открыта в БД: сбой ответа охраннику не должен оставить диспетчера без уведомления.
    await reply_safe(message, T.shift_started_guard(res), reply_markup=main_menu(True))
    selfie = data.get("selfie")
    await notify_dispatcher(bot, T.shift_started_dispatcher(res, location_accuracy(message)),
                            media_path=selfie, media_type="photo" if selfie else None,
                            loc=loc if res["far"] else None)


@private.message(ShiftStart.location)
async def shift_location_other(message: Message) -> None:
    await message.answer(T.ask_location_again("Смена начнётся после геолокации.", T.BTN_CANCEL),
                         reply_markup=location_kb())


# ====================================================================
# Происшествие: категория → описание → геолокация
# ====================================================================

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
    doc = image_document(message)
    if doc is not None:                          # фото, отправленное файлом («без сжатия»)
        return doc[0], doc[1], "photo", doc[2], "фото"
    d = message.document
    if d is not None and message.animation is None and (d.mime_type or "").lower() == "video/mp4":
        return d.file_id, "mp4", "video", d.file_size, "видео"
    return None


def incident_attachment(message: Message) -> str | None:
    """Файл, который бот не кладёт в карточку, но пересылает диспетчеру: название для охранника."""
    if message.animation:
        return "анимация"
    if message.audio:
        return "аудиозапись"
    if message.document:
        return "файл"
    return None


def content_label(message: Message) -> str:
    media = incident_media(message)
    return media[4] if media else (incident_attachment(message) or "описание")


def is_incident_content(message: Message) -> bool:
    """Годится ли сообщение в описание происшествия (команды, «Пропустить», геолокация — нет)."""
    if incident_media(message) is not None or incident_attachment(message) is not None:
        return True
    text = message.text or ""
    return bool(text) and not text.startswith("/") and text != T.BTN_SKIP


async def save_incident_media(message: Message, state: FSMContext, bot: Bot,
                              media: tuple[str, str, str, int | None, str]) -> str:
    """Скачивает фото, видео или голосовое в карточку происшествия.

    Если не вышло (больше 20 МБ — лимит Bot API, сбой сети), происшествие будет без файла,
    а оригинал диспетчер получит пересылкой. Возвращает примечание для охранника.
    """
    file_id, ext, media_type, size, label = media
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
            return ""
    data = await state.get_data()
    await state.update_data(media_lost=reason, originals=[*(data.get("originals") or []), message.message_id])
    return T.media_note(label, reason)


async def store_incident_content(message: Message, state: FSMContext, bot: Bot,
                                 next_state: State) -> str | None:
    """Описание происшествия из сообщения — в данные шага; шаг сразу меняется на next_state.

    Возвращает примечание для охранника (обычно пустое) или None, если сообщение
    описанием не годится.
    """
    if not is_incident_content(message):
        return None
    data = await state.get_data()
    keep = {"kind": data["kind"]} if data.get("kind") else {}
    # Сразу на следующий шаг, ещё до скачивания: остальные сообщения альбома
    # попадут в incident_album_extra, а не перезапишут это описание.
    await state.set_state(next_state)
    await state.set_data({**keep, "content": True, "text": message.text or message.caption,
                          "media_group_id": message.media_group_id, "media_path": None,
                          "media_type": None, "media_lost": None, "originals": []})
    media = incident_media(message)
    if media is not None:
        return await save_incident_media(message, state, bot, media)
    if incident_attachment(message) is not None:
        await state.update_data(media_lost="такой файл бот не сохраняет", originals=[message.message_id])
        return "📎 Этот файл диспетчер получит пересылкой.\n\n"
    return ""


async def add_to_draft(message: Message, state: FSMContext, bot: Bot, data: dict[str, Any]) -> str | None:
    """Ещё одно сообщение к описанию, присланному до выбора категории: текст дописываем,
    первое фото или видео кладём в карточку, остальные файлы диспетчер получит пересылкой."""
    if not is_incident_content(message):
        return None
    update: dict[str, Any] = {}
    if message.media_group_id:
        update["media_group_id"] = message.media_group_id
    text = message.text or message.caption
    if text:
        old = data.get("text") or ""
        update["text"] = f"{old}\n{text}" if old else text
    await state.update_data(**update)
    media = incident_media(message)
    if media is not None and not data.get("media_path") and not data.get("media_lost"):
        return await save_incident_media(message, state, bot, media)
    if media is not None or incident_attachment(message) is not None:
        await state.update_data(originals=[*(data.get("originals") or []), message.message_id])
    return ""


@private.message(StateFilter(IncidentFlow.kind, IncidentFlow.location), F.media_group_id)
async def incident_album_extra(message: Message, state: FSMContext, bot: Bot) -> None:
    """Остальные фото/видео альбома: описание не затираем, оригиналы уйдут диспетчеру."""
    data = await state.get_data()
    if message.media_group_id != data.get("media_group_id"):
        if await state.get_state() == IncidentFlow.kind.state:
            await incident_kind_message(message, state, bot)      # первое сообщение альбома
        else:
            await incident_location_other(message)
        return
    update: dict[str, Any] = {"originals": [*(data.get("originals") or []), message.message_id]}
    caption, text = message.caption, data.get("text") or ""
    if caption and caption not in text:
        update["text"] = f"{text}\n{caption}" if text else caption
    await state.update_data(**update)


@private.message(IncidentFlow.kind)
async def incident_kind_message(message: Message, state: FSMContext, bot: Bot) -> None:
    """Описание прислали раньше категории: запоминаем его (а не теряем) и просим категорию."""
    data = await state.get_data()
    if data.get("content"):
        note = await add_to_draft(message, state, bot, data)
        head = "" if note is None else f"{note}✅ Добавлено к описанию.\n"
    else:
        note = await store_incident_content(message, state, bot, IncidentFlow.kind)
        head = "" if note is None else f"{note}✅ Описание получено.\n"
    await message.answer(f"{head}⚠️ Выберите категорию кнопкой:", reply_markup=incident_kinds_kb())


@private.message(IncidentFlow.content)
async def incident_content(message: Message, state: FSMContext, bot: Bot) -> None:
    note = await store_incident_content(message, state, bot, IncidentFlow.location)
    if note is None:
        await message.answer("Пришлите текст, фото, видео или голосовое сообщение.", reply_markup=cancel_kb())
        return
    await message.answer(f"{note}{T.INCIDENT_LOCATION_ASK}", reply_markup=location_kb(skip=True))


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
        done = f"✅ Происшествие №{inc['id']} уже передано диспетчеру."
    else:
        text = f"📝 Происшествие №{inc['id']} сохранено.\n{T.DELIVERY_FAILED}"
        done = f"📝 Происшествие №{inc['id']} уже сохранено."
    await mark_done(state, done, incident_id=inc["id"])
    await message.answer(text, reply_markup=menu_for(guard))


async def attach_incident_location(message: Message, state: FSMContext, bot: Bot, guard: dict,
                                   incident_id: int, loc: tuple[float, float]) -> None:
    """Геолокация, присланная вскоре после происшествия без неё (пропустили шаг или бот
    отправил черновик сам): дополняем происшествие и сообщаем диспетчеру."""
    inc = svc.set_incident_location(incident_id, *loc, guard_id=guard["id"])
    sent = await common.to_dispatcher(bot, T.incident_location_dispatcher(inc))
    if sent is not None:
        await common.location_to_dispatcher(bot, *loc)
    await mark_done(state, f"📍 Геолокация к происшествию №{inc['id']} уже получена.")
    text = (f"📍 Геолокация добавлена к происшествию №{inc['id']} и передана диспетчеру." if sent is not None
            else f"📍 Геолокация добавлена к происшествию №{inc['id']}.\n{T.DELIVERY_FAILED}")
    await message.answer(text, reply_markup=menu_for(guard))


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
    await message.answer(T.ask_location_again("Это последний шаг перед отправкой происшествия.", T.BTN_SKIP),
                         reply_markup=location_kb(skip=True))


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
    await attach_sos_location(message, state, bot, guard, int(data["incident_id"]), loc)


@private.message(SosFlow.location)
async def sos_location_other(message: Message) -> None:
    await message.answer(T.ask_location_again("Геолокация поможет диспетчеру быстрее вас найти.", T.BTN_MENU),
                         reply_markup=location_kb(back=T.BTN_MENU, sos=False))


# ====================================================================
# Сдача смены: подтверждение → геолокация → заметка
# ====================================================================

@private.message(ShiftEnd.confirm)
async def end_confirm_other(message: Message, state: FSMContext, guard: dict | None,
                            retired: dict | None) -> None:
    """Вопрос «Сдать смену?» мог уехать вверх: задаём его ещё раз, с кнопками."""
    guard = guard or retired
    data = await state.get_data()
    shift = svc.get_shift(int(data["shift_id"])) if data.get("shift_id") else None
    if guard is None or shift is None or shift["ended_at"] is not None:
        await state.clear()
        await message.answer("Смена уже закрыта.", reply_markup=menu_for(guard))
        return
    await ask_end_confirm(message, shift)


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
    await message.answer(T.ask_location_again("Смена ещё не сдана.", T.BTN_SKIP),
                         reply_markup=location_kb(skip=True))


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
    await mark_done(state, "✅ Смена уже сдана.")
    # Смена уже закрыта в БД: что бы ни случилось с ответом охраннику, диспетчер узнает.
    try:
        await message.answer(T.summary_text(summary, title="🔴 Смена сдана. Итог смены") +
                             "\n\nСпасибо за работу!", reply_markup=menu_for(guard))
    except TelegramAPIError:
        log.exception("Не удалось отправить охраннику итог смены %s", shift_id)
        await send_to_user(bot, message.chat.id, "🔴 Смена сдана. Спасибо за работу!",
                           reply_markup=menu_for(guard))
    await notify_dispatcher(bot, T.shift_ended_dispatcher(summary))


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
    await message.answer(f"Заметку нужно написать текстом. Или нажмите «{T.BTN_SKIP}».",
                         reply_markup=cancel_kb(skip=True))


# ====================================================================
# Без активного шага
# ====================================================================

@private.message(StateFilter(None), F.location)
async def location_without_step(message: Message, state: FSMContext, bot: Bot, guard: dict | None,
                                retired: dict | None) -> None:
    """Геолокация вне сценария: повторное нажатие, геолокация к только что отправленному
    происшествию, к SOS или отметке точки (если шаг потерялся)."""
    if guard is None and retired is None:
        await show_menu(message, None)
        return
    loc = await take_location(message)
    if loc is None:
        return
    done = recent_done(await state.get_data())
    if guard is not None and done and done.get("incident_id"):
        inc = svc.get_incident(int(done["incident_id"]))
        if inc is not None and inc["lat"] is None and inc["guard_id"] == guard["id"]:
            await attach_incident_location(message, state, bot, guard, inc["id"], loc)
            return
    target = svc.pending_location_target((guard or retired)["id"])  # type: ignore[index]
    if guard is None:              # отключённый на посту: геолокация только к его SOS
        if target and target[0] == "sos":
            await attach_sos_location(message, state, bot, retired, target[1], loc)  # type: ignore[arg-type]
        else:
            await answer_not_registered(message)
        return
    if target and target[0] == "sos":
        await attach_sos_location(message, state, bot, guard, target[1], loc)
    elif target and target[0] == "scan":
        await finish_scan_location(message, state, bot, guard, target[1], loc)
    else:
        text = T.already_done(done["done"]) if done else T.NO_STEP
        await message.answer(text, reply_markup=menu_for(guard))


@private.message(StateFilter(None), F.text == T.BTN_SKIP)
async def skip_without_step(message: Message, state: FSMContext, guard: dict | None) -> None:
    """«Пропустить» без шага: обычно двойное нажатие после завершённого шага."""
    if guard is None:
        await answer_not_registered(message)
        return
    done = recent_done(await state.get_data())
    await message.answer(T.already_done(done["done"]) if done else T.NO_STEP, reply_markup=menu_for(guard))


@private.message(StateFilter(None), F.photo | F.video | F.video_note | F.voice | F.document | F.audio
                 | F.animation)
async def media_without_step(message: Message, state: FSMContext, bot: Bot, guard: dict | None) -> None:
    """Фото, видео, голосовое или файл без кнопки «Происшествие»: не отвергаем, а предлагаем
    оформить происшествие — после выбора категории оно уйдёт диспетчеру."""
    if guard is None:
        await answer_not_registered(message)
        return
    label = content_label(message)
    note = await store_incident_content(message, state, bot, IncidentFlow.kind) or ""
    on_shift = svc.open_shift(guard["id"]) is not None
    await message.answer(T.content_first(label, note, on_shift=on_shift), reply_markup=incident_kinds_kb())


@private.message(_not_awake)
async def fallback(message: Message, guard: dict | None) -> None:
    """Текст без шага (например, «привет» или описание без кнопки): подсказываем меню."""
    if guard is None:
        await show_menu(message, None)
        return
    shift = svc.open_shift(guard["id"])
    hint = T.MENU_HINT
    if shift is not None:
        hint += f"\nЧтобы сообщить о происшествии, нажмите «{T.BTN_INCIDENT}»."
    await show_menu(message, guard, f"{T.welcome(guard, shift)}\n\n{hint}")


# ====================================================================
# Любые чаты, последним: прочие callback'и
# ====================================================================

def _not_awake_cb(cb: CallbackQuery) -> bool:
    """Callback'и awake:* — роутер watch, их не трогаем."""
    return not (cb.data or "").startswith("awake:")


@tail.callback_query(_not_awake_cb)
async def cb_unknown(cb: CallbackQuery) -> None:
    """Подделанная или устаревшая кнопка: отвечаем, чтобы кнопка не «крутилась»."""
    await answer_cb(cb, "Кнопка устарела.")


router.include_router(tail)
