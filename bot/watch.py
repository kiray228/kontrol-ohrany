"""Фоновые проверки (бодрствование, пропущенные обходы, удостоверения, утренняя сводка).

ВЛАДЕЛЕЦ: сессия «Контроль и проверки». См. CONTRACT.md.

Здесь только цикл и обработчики Telegram. Запросы к БД, расчёты времени и тексты —
в bot/watch_service.py.

Роутер подключается первым и ловит только:
  * callback'и с префиксом `awake:` (кнопка «✅ Я на посту»);
  * команду /awake_now (демонстрация: прислать проверку себе прямо сейчас).
Всё остальное проходит дальше, в сценарии охранника (bot/guard.py).
"""
from __future__ import annotations

import asyncio
import logging
import random
import re
from datetime import datetime, timedelta

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramMigrateToChat
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot import common
from bot import watch_service as svc
from bot.common import guard_by_tg
from shared import health
from shared.config import Settings, settings
from shared.db import parse

log = logging.getLogger(__name__)

router = Router(name="watch")

CALLBACK_PREFIX = "awake:"
BUTTON_TEXT = "✅ Я на посту"

# Первые секунды после старта фоновый цикл не отмечает просроченные проверки, а кнопка
# принимает ответы на проверки, истёкшие, пока бот лежал: первый тик идёт раньше первого
# getUpdates, и нажатие, ждущее в очереди Telegram, иначе стало бы ложной тревогой.
STARTUP_GRACE_SEC = 60

_sleep = asyncio.sleep  # подменяется в тестах
_started_at: datetime | None = None  # когда запущен run_background (None — цикл не запущен)


def _now() -> datetime:
    """Текущее локальное время (подменяется в тестах)."""
    return datetime.now()


def in_startup_grace(now: datetime, started_at: datetime | None) -> bool:
    return started_at is not None and now - started_at < timedelta(seconds=STARTUP_GRACE_SEC)


# Ошибки BadRequest, после которых повтор бессмысленен: чата нет, бот у охранника не запущен.
_UNREACHABLE_MARKERS = ("chat not found", "user not found", "peer_id_invalid", "user is deactivated")


def is_undeliverable(exc: Exception) -> bool:
    """True, если охранник недоступен (заблокировал бота, чата нет). Таймауты, 429, 5xx
    и прочие ошибки считаются временными: проверку повторим на следующем тике."""
    if isinstance(exc, TelegramForbiddenError):
        return True
    if isinstance(exc, TelegramBadRequest):
        return any(m in str(exc).lower() for m in _UNREACHABLE_MARKERS)
    return False


def is_rejected_text(exc: Exception) -> bool:
    """Telegram отверг само сообщение (разметка, длина): повтор не поможет."""
    return isinstance(exc, TelegramBadRequest) and not is_undeliverable(exc)


# ---------- сообщения диспетчеру ----------

async def _send_dispatcher(bot: Bot, chat_id: int, text: str) -> None:
    try:
        await bot.send_message(chat_id=chat_id, text=text)
    except TelegramMigrateToChat as exc:  # группа стала супергруппой — пишем в новую
        new_id = common.follow_migration(exc)
        await bot.send_message(chat_id=new_id, text=text)
        await common.notice_migration(bot, new_id)


async def notify_dispatcher(bot: Bot, text: str, event_at: datetime) -> bool:
    """Сообщение в чат диспетчеров от фонового контроля. Длинный текст режется на части.

    В отличие от bot.common.to_dispatcher, неотправленное не теряется: части уходят в очередь
    dispatch_outbox, и шаг «повторная отправка» досылает их на следующих тиках. Пока в очереди
    что-то есть, новые сообщения сразу встают за ним, чтобы диспетчер видел события по порядку.
    Возвращает True, если всё ушло сразу.
    """
    chat_id = common.settings.dispatcher_chat_id
    if not chat_id:
        log.warning("DISPATCHER_CHAT_ID не задан, сообщение диспетчеру не отправлено: %s", text)
        return False
    delivered = True
    for part in svc.split_message(text):
        if svc.outbox_has_pending():
            svc.outbox_add(part, event_at, "в очереди уже есть неотправленные сообщения")
            delivered = False
            continue
        try:
            await _send_dispatcher(bot, chat_id, part)
        except Exception as exc:  # noqa: BLE001
            rejected = is_rejected_text(exc)
            svc.outbox_add(part, event_at, str(exc), failed=rejected)
            delivered = False
            if rejected:
                log.error("Telegram отверг сообщение диспетчеру, повторять не будем: %s", exc)
            else:
                log.warning("Чат диспетчеров недоступен, сообщение отложено: %s", exc)
    return delivered


async def flush_outbox(bot: Bot, now: datetime) -> int:
    """Досылает отложенные сообщения по порядку. На первой временной ошибке останавливается
    до следующего тика. Сообщения старше суток помечаются expired. Возвращает число отправленных."""
    expired = svc.outbox_expire(now)
    if expired:
        log.warning("Не доставлено диспетчеру за сутки, больше не повторяем: %s сообщ.", expired)
    chat_id = common.settings.dispatcher_chat_id
    if not chat_id:
        return 0
    sent = 0
    for item in svc.outbox_due():
        text = svc.delayed_text(item["text"], parse(item["created_at"]), now)
        try:
            await _send_dispatcher(bot, chat_id, text)
        except Exception as exc:  # noqa: BLE001
            if is_rejected_text(exc):
                svc.outbox_mark_error(item["id"], str(exc), failed=True)
                log.error("Telegram отверг отложенное сообщение %s, пропускаем: %s", item["id"], exc)
                continue
            svc.outbox_mark_error(item["id"], str(exc))
            break  # чат всё ещё недоступен
        svc.outbox_mark_sent(item["id"], now)
        sent += 1
    if sent:
        log.info("Доставлено отложенных сообщений диспетчеру: %s", sent)
    return sent


def check_keyboard(check_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=BUTTON_TEXT, callback_data=f"{CALLBACK_PREFIX}{check_id}"),
    ]])


# ---------- действия ----------

async def send_check(bot: Bot, cand: dict, now: datetime, timeout_min: int | None = None) -> int | None:
    """Создаёт проверку в БД и отправляет охраннику сообщение с кнопкой.

    Возвращает None, ничего не отправив, если:
      * смену уже сдали (кандидаты берутся заранее, а между отправками идут await)
        или у смены уже есть проверка без ответа;
      * Telegram ответил временной ошибкой (таймаут, 429, 5xx): проверка удаляется без
        тревоги, план не сдвигается, и следующий тик пробует снова.
    Если охранник недоступен (заблокировал бота, чата нет), проверка сразу становится
    missed и уходит тревога. Иначе возвращает id проверки.
    """
    timeout = settings.awake_timeout_min if timeout_min is None else timeout_min
    check_id = svc.create_check(cand["shift_id"], cand["guard_id"], now, timeout)
    if check_id is None:
        log.info("Смена %s закрыта или уже ждёт ответа на проверку, новую не отправляем", cand["shift_id"])
        return None
    try:
        msg = await bot.send_message(chat_id=cand["tg_user_id"], text=svc.awake_question_text(timeout),
                                     reply_markup=check_keyboard(check_id))
    except Exception as exc:  # noqa: BLE001
        if not is_undeliverable(exc):
            svc.discard_check(check_id)
            log.warning("Проверку для смены %s не отправить (временная ошибка, повторим): %s",
                        cand["shift_id"], exc)
            return None
        log.warning("Проверку %s не доставить охраннику %s: %s", check_id, cand["guard_id"], exc)
        chk = svc.check_details(check_id)
        if chk:
            await process_missed(bot, chk, now, undelivered=True)
        return check_id
    svc.set_message_id(check_id, msg.message_id)
    log.info("Проверка %s отправлена охраннику %s (смена %s)", check_id, cand["guard_id"], cand["shift_id"])
    if svc.check_status(check_id) == "cancelled":
        # смену сдали, пока сообщение уходило: убираем кнопку, чтобы не висел лишний вопрос
        try:
            await bot.edit_message_text(text=svc.AWAKE_CANCELLED_TEXT, chat_id=cand["tg_user_id"],
                                        message_id=msg.message_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("Не удалось изменить сообщение отменённой проверки %s: %s", check_id, exc)
    return check_id


async def process_missed(bot: Bot, chk: dict, now: datetime, *, undelivered: bool = False) -> bool:
    """pending -> missed, тревога awake_missed, сообщение диспетчеру, правка сообщения охраннику.

    Возвращает False, если проверку уже обработали раньше (повторной тревоги не будет).
    """
    if not svc.mark_missed(chk["id"]):
        return False
    alert_text, disp_text = svc.awake_missed_texts(chk, now, undelivered=undelivered)
    svc.raise_alert("awake_missed", alert_text, now, object_id=chk["object_id"],
                    guard_id=chk["guard_id"], shift_id=chk["shift_id"], ref_id=chk["id"])
    await notify_dispatcher(bot, disp_text, now)
    if not undelivered and chk.get("tg_message_id") and chk.get("tg_user_id"):
        try:
            await bot.edit_message_text(text=svc.AWAKE_TIMEOUT_TEXT, chat_id=chk["tg_user_id"],
                                        message_id=chk["tg_message_id"])
        except Exception as exc:  # noqa: BLE001
            log.warning("Не удалось изменить сообщение проверки %s: %s", chk["id"], exc)
    log.info("Проверка %s пропущена (%s)", chk["id"], "не доставлена" if undelivered else "нет ответа")
    return True


# Напоминание охраннику, не ушедшее из-за временной ошибки (сеть, 429, 5xx), повторяем
# на следующих тиках, но не дольше этого: потом оно уже неактуально.
GUARD_RETRY_MAX = timedelta(minutes=15)


async def notify_round_missed(bot: Bot, item: dict, now: datetime,
                              retry: list[dict] | None = None) -> None:
    """Тревога round_missed (сначала в БД — это и есть защита от повторов), диспетчеру, охраннику.

    retry — очередь повторов (Watcher.guard_retry): туда ложится напоминание охраннику,
    не ушедшее из-за временной ошибки.
    """
    svc.record_round_missed(item, now)
    _, disp_text, guard_text = svc.round_texts(item, now)
    await notify_dispatcher(bot, disp_text, now)
    if item.get("tg_user_id"):
        try:
            await bot.send_message(chat_id=item["tg_user_id"], text=guard_text)
        except Exception as exc:  # noqa: BLE001
            log.warning("Не удалось напомнить охраннику %s об обходе: %s", item["guard_id"], exc)
            if retry is not None and not is_undeliverable(exc):
                retry.append({"chat_id": item["tg_user_id"], "text": guard_text, "until": now + GUARD_RETRY_MAX})
    log.info("Пропущен обход: смена %s", item["shift_id"])


# ---------- фоновый цикл ----------

class Watcher:
    """Состояние фонового контроля между тиками. Один вызов tick(now) = один проход всех проверок."""

    def __init__(self, bot: Bot, cfg: Settings | None = None, *, rng: random.Random | None = None,
                 state: svc.DailyState | None = None, started_at: datetime | None = None) -> None:
        self.bot = bot
        self.cfg = cfg or settings
        self.started_at = started_at  # задан — первые STARTUP_GRACE_SEC просроченные не трогаем
        self.planner = svc.AwakePlanner(rng)
        self.state = state or svc.DailyState()
        self.license_day: str | None = None      # когда уже проверяли удостоверения
        self.digest_tried_day: str | None = None  # когда пытались отправить сводку (в т. ч. неудачно)
        self.guard_retry: list[dict] = []          # напоминания охранникам, не ушедшие с первого раза

    async def tick(self, now: datetime) -> None:
        steps = (
            ("повторная отправка диспетчеру", self.step_outbox),  # первой: старое раньше нового
            ("повтор напоминаний охранникам", self.step_guard_retry),
            ("проверка бодрствования", self.step_awake),
            ("просроченные проверки", self.step_expired),
            ("пропущенные обходы", self.step_rounds),
            ("незавершённые шаги охранников", self.step_drafts),
            ("удостоверения", self.step_licenses),
            ("утренняя сводка", self.step_digest),
        )
        for name, step in steps:
            try:
                await step(now)
            except Exception:  # noqa: BLE001 — цикл никогда не падает
                log.exception("Фоновая проверка «%s» завершилась ошибкой", name)

    async def step_outbox(self, now: datetime) -> None:
        await flush_outbox(self.bot, now)

    async def step_guard_retry(self, now: datetime) -> None:
        """Повторяет напоминания охранникам, не ушедшие из-за временной ошибки Telegram."""
        for item in list(self.guard_retry):
            if now > item["until"]:
                self.guard_retry.remove(item)
                log.warning("Напоминание охраннику %s так и не доставлено, больше не повторяем", item["chat_id"])
                continue
            try:
                await self.bot.send_message(chat_id=item["chat_id"], text=item["text"])
            except Exception as exc:  # noqa: BLE001
                if is_undeliverable(exc):
                    self.guard_retry.remove(item)
                log.warning("Повтор напоминания охраннику %s не удался: %s", item["chat_id"], exc)
                continue
            self.guard_retry.remove(item)

    async def step_drafts(self, now: datetime) -> None:
        """Черновик происшествия, брошенный на последнем шаге, — диспетчеру; незаконченное
        заступление или сдача смены — напоминание охраннику (bot/guard_drafts.py)."""
        from bot import guard_drafts  # сценарии охранника; импорт здесь, чтобы watch от них не зависел
        await guard_drafts.process_stale_steps(self.bot, now)

    async def step_awake(self, now: datetime) -> None:
        cfg = self.cfg
        if not cfg.awake_enabled or not svc.in_window(now, cfg.awake_hours):
            return
        due = self.planner.due(svc.awake_candidates(), now, cfg.awake_hours,
                               cfg.awake_min_interval_min, cfg.awake_max_interval_min)
        for cand in due:
            try:
                await send_check(self.bot, cand, now, cfg.awake_timeout_min)
            except Exception:  # noqa: BLE001 — одна смена не должна мешать остальным
                log.exception("Не удалось провести проверку для смены %s", cand["shift_id"])

    async def step_expired(self, now: datetime) -> None:
        try:
            cancelled = svc.cancel_after_shift_end()
            if cancelled:
                log.info("Отменено проверок закрытых смен: %s", cancelled)
        except Exception:  # noqa: BLE001 — просроченные проверки всё равно обрабатываем
            log.exception("Не удалось отменить проверки закрытых смен")
        if in_startup_grace(now, self.started_at):
            return  # даём боту сначала забрать нажатия, накопившиеся, пока он лежал
        for chk in svc.expired_checks(now):
            try:
                await process_missed(self.bot, chk, now)
            except Exception:  # noqa: BLE001
                log.exception("Не удалось обработать просроченную проверку %s", chk["id"])

    async def step_rounds(self, now: datetime) -> None:
        for item in svc.find_missed_rounds(now, self.cfg.round_grace_min):
            try:
                await notify_round_missed(self.bot, item, now, self.guard_retry)
            except Exception:  # noqa: BLE001
                log.exception("Не удалось обработать пропущенный обход, смена %s", item["shift_id"])

    async def step_licenses(self, now: datetime) -> None:
        today = now.date().isoformat()
        if now.hour < svc.LICENSE_CHECK_HOUR or self.license_day == today:
            return
        self.license_day = today
        items = svc.find_expiring_licenses(now)
        if not items:
            return
        for item in items:
            svc.record_license_alert(item, now)
        await notify_dispatcher(self.bot, svc.license_summary_text(items), now)  # режет на части сама
        log.info("Удостоверения: тревог %s", len(items))

    async def step_digest(self, now: datetime) -> None:
        today = now.date().isoformat()
        if now.hour < self.cfg.digest_hour:
            return
        if self.state.get("digest_sent") == today or self.digest_tried_day == today:
            return
        self.digest_tried_day = today  # при ошибке не повторяем каждый тик, только после перезапуска
        yesterday = (now.date() - timedelta(days=1)).isoformat()
        try:
            from reports.build import daily_digest_text  # модуль другой сессии, импорт ленивый
            text = await asyncio.to_thread(daily_digest_text, yesterday)
        except (ImportError, NotImplementedError) as exc:
            log.info("Утренняя сводка пропущена: модуль отчётов ещё не готов (%s)", type(exc).__name__)
            return
        if text and text.strip():
            await notify_dispatcher(self.bot, text.strip(), now)  # не ушло — дошлёт очередь
        self.state.set("digest_sent", today)
        log.info("Утренняя сводка за %s отправлена", yesterday)


async def run_background(bot: Bot) -> None:
    """Бесконечный цикл фоновых проверок. Запускается из bot/main.py."""
    global _started_at
    _started_at = _now()
    watcher = Watcher(bot, started_at=_started_at)
    tick = max(1, settings.watch_tick_sec)
    log.info("Фоновые проверки запущены, шаг %s с", tick)
    while True:
        try:
            await watcher.tick(_now())
        except Exception:  # noqa: BLE001
            log.exception("Сбой фоновых проверок")
        health.beat()  # сигнал жизни для /health веб-панели
        await _sleep(tick)


# ---------- обработчики ----------

async def _edit_callback_message(bot: Bot, cb: CallbackQuery, text: str) -> None:
    msg = cb.message
    if msg is None:
        return
    try:
        await bot.edit_message_text(text=text, chat_id=msg.chat.id, message_id=msg.message_id)
    except Exception as exc:  # noqa: BLE001 — например, «message is not modified»
        log.debug("Не удалось изменить сообщение проверки: %s", exc)


async def _answer(cb: CallbackQuery, text: str, show_alert: bool = False) -> None:
    """Ответ на нажатие без исключений: нажатие, пролежавшее в очереди, пока бот перезапускался,
    Telegram отвергает («query is too old»), а статус проверки к этому моменту уже записан."""
    try:
        if show_alert:
            await cb.answer(text, show_alert=True)
        else:
            await cb.answer(text)
    except Exception as exc:  # noqa: BLE001
        log.info("Не удалось ответить на нажатие кнопки проверки: %s", exc)


async def _answer_current_instead(cb: CallbackQuery, bot: Bot, now: datetime, pressed: str) -> bool:
    """Нажата старая кнопка, а есть текущая проверка без ответа: засчитываем текущую.

    Так бывает, если правка старого сообщения не прошла (кнопка осталась) или проверку удалили
    после сбоя отправки, а сообщение всё же дошло. Без этого охранник видит «Уже подтверждено»,
    а новая проверка через несколько минут уходит диспетчеру ложной тревогой.
    """
    current = svc.answer_current_check(cb.from_user.id, now)
    if current is None:
        return False
    ok_text = svc.awake_ok_text(now)
    await _edit_callback_message(bot, cb, pressed or ok_text)
    if current.get("tg_message_id") and current.get("tg_user_id"):
        try:
            await bot.edit_message_text(text=ok_text, chat_id=current["tg_user_id"],
                                        message_id=current["tg_message_id"])
        except Exception as exc:  # noqa: BLE001
            log.debug("Не удалось изменить сообщение проверки %s: %s", current["id"], exc)
    await _answer(cb, "Спасибо, принято!")
    log.info("Проверка %s подтверждена старой кнопкой", current["id"])
    return True


async def handle_awake_callback(cb: CallbackQuery, bot: Bot, now: datetime) -> str:
    """Нажатие «✅ Я на посту». Возвращает результат (svc.ANSWER_*), удобно для тестов."""
    raw_id = (cb.data or "")[len(CALLBACK_PREFIX):]
    if not re.fullmatch(r"[0-9]{1,18}", raw_id):  # 19+ цифр не влезут в INTEGER SQLite
        await _answer(cb, "Кнопка устарела.")
        return svc.ANSWER_NOT_FOUND
    check_id = int(raw_id)
    grace_from = _started_at if in_startup_grace(now, _started_at) else None
    result, chk = svc.answer_check(check_id, cb.from_user.id, now, accept_expired_before=grace_from)
    if result in (svc.ANSWER_NOT_FOUND, svc.ANSWER_ALREADY_OK, svc.ANSWER_MISSED, svc.ANSWER_CANCELLED):
        # старая кнопка: если есть текущая проверка без ответа — засчитываем её
        pressed = {svc.ANSWER_ALREADY_OK: svc.awake_ok_text(parse(chk["answered_at"]) or now) if chk else "",
                   svc.ANSWER_MISSED: svc.AWAKE_TIMEOUT_TEXT,
                   svc.ANSWER_CANCELLED: svc.AWAKE_CANCELLED_TEXT}.get(result, "")
        if await _answer_current_instead(cb, bot, now, pressed):
            return svc.ANSWER_OK
    if result == svc.ANSWER_OK:
        await _edit_callback_message(bot, cb, svc.awake_ok_text(now))
        await _answer(cb, "Спасибо, принято!")
    elif result == svc.ANSWER_ALREADY_OK:
        await _answer(cb, "Уже подтверждено.")
    elif result == svc.ANSWER_NOT_OWNER:
        await _answer(cb, "Эта проверка адресована другому охраннику.", show_alert=True)
    elif result == svc.ANSWER_NOT_FOUND:
        await _answer(cb, "Проверка не найдена.", show_alert=True)
    elif result == svc.ANSWER_CANCELLED:
        await _edit_callback_message(bot, cb, svc.AWAKE_CANCELLED_TEXT)
        await _answer(cb, "Смена уже сдана, проверка не нужна.")
    else:
        if result == svc.ANSWER_LATE:  # дедлайн прошёл, а фоновый цикл ещё не успел — поднимаем тревогу сами
            await process_missed(bot, chk, now)
        else:
            await _edit_callback_message(bot, cb, svc.AWAKE_TIMEOUT_TEXT)
        await _answer(cb, "Время вышло, диспетчер уже уведомлён.", show_alert=True)
    return result


async def handle_awake_now(message: Message, bot: Bot, now: datetime) -> int | None:
    """/awake_now: проверка себе прямо сейчас, даже вне ночного окна. Возвращает id проверки.

    Доступна, только если включены демо-команды (ALLOW_DEMO_COMMANDS) или охранник старший
    (role = 'senior'). Иначе рядовой охранник сам управлял бы расписанием проверок.
    """
    user = message.from_user
    guard = guard_by_tg(user.id) if user else None
    if not guard:
        await message.answer("Команда доступна только охранникам, подключённым к боту.")
        return None
    if not (settings.allow_demo_commands or guard.get("role") == "senior"):
        await message.answer("Команда отключена.")
        return None
    cands = svc.awake_candidates(guard_id=guard["id"])
    if not cands:
        await message.answer("У вас нет открытой смены. Сначала заступите на смену.")
        return None
    cand = cands[0]
    if cand["has_pending"]:
        await message.answer(f"У вас уже есть проверка без ответа — нажмите «{BUTTON_TEXT}» в сообщении выше.")
        return None
    check_id = await send_check(bot, cand, now)
    if check_id is None:
        fresh = svc.awake_candidates(guard_id=guard["id"])
        if not fresh:  # смену сдали между поиском и созданием проверки
            await message.answer("У вас нет открытой смены. Сначала заступите на смену.")
        elif fresh[0]["has_pending"]:  # плановая проверка ушла одновременно с командой
            await message.answer(f"У вас уже есть проверка без ответа — нажмите «{BUTTON_TEXT}» в сообщении выше.")
        else:
            await message.answer("Не удалось отправить проверку, попробуйте ещё раз через минуту.")
    return check_id


@router.callback_query(F.data.startswith(CALLBACK_PREFIX))
async def on_awake_button(cb: CallbackQuery, bot: Bot) -> None:
    await handle_awake_callback(cb, bot, _now())


@router.message(Command("awake_now"))
async def on_awake_now(message: Message, bot: Bot) -> None:
    await handle_awake_now(message, bot, _now())
