"""Тексты бота охранника (Telegram HTML). Чистые функции без aiogram и без БД.

ВЛАДЕЛЕЦ: сессия «Бот охранника».
"""
from __future__ import annotations

import re
from datetime import datetime
from html import escape, unescape

from shared.config import settings
from shared.db import parse

from bot.guard_service import (
    INCIDENT_STATUS,
    KIND_TITLES,
    ScanResult,
    fmt_distance,
    fmt_duration,
)

# ---------- кнопки главного меню ----------

BTN_START_SHIFT = "🟢 Заступить на смену"
BTN_HELP = "ℹ️ Помощь"
BTN_HOW_SCAN = "📍 Как отметить точку"
BTN_INCIDENT = "⚠️ Происшествие"
BTN_SOS = "🆘 SOS"
BTN_MY_SHIFT = "📋 Моя смена"
BTN_END_SHIFT = "🔴 Сдать смену"
BTN_SEND_LOCATION = "📍 Отправить геолокацию"
BTN_SKIP = "⏭ Пропустить"
BTN_CANCEL = "❌ Отмена"
BTN_MENU = "⬅️ В меню"


# ---------- длина сообщений ----------

MESSAGE_LIMIT = 4096        # текст сообщения Telegram
CAPTION_LIMIT = 1024        # подпись к фото/видео/голосовому
INCIDENT_TEXT_MAX = 3000    # описание происшествия в сообщении диспетчеру
# Подпись к медиа происшествия: с запасом под строки «🛠 Взял(а) в работу…» и «✅ Закрыто…».
CAPTION_BUDGET = 800
NOTE_MAX = 1000             # заметка при сдаче смены
NAME_MAX = 100              # имена, названия объектов и точек в сводках
LEFT_POINTS_MAX = 10        # сколько непройденных точек перечислять


def h(value) -> str:
    """Экранирует значение для parse_mode=HTML."""
    return "" if value is None else escape(str(value), quote=False)


def html_to_plain(text: str) -> str:
    """Видимый текст HTML-сообщения (без тегов и сущностей)."""
    return unescape(re.sub(r"<[^>]+>", "", text))


def tg_len(text: str) -> int:
    """Длина в единицах UTF-16: так Telegram считает лимиты (эмодзи — 2)."""
    return len(text.encode("utf-16-le")) // 2


def _cost(text: str) -> int:
    return max(len(h(text)), tg_len(text))


def clip(value, limit: int) -> str:
    """Обрезает обычный текст (до экранирования) с «…» в конце.

    После обрезки и экранированный HTML, и длина в UTF-16 не больше limit.
    """
    text = "" if value is None else str(value)
    if _cost(text) <= limit:
        return text
    lo, hi = 0, len(text)          # самый длинный префикс, который влезает вместе с «…»
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _cost(text[:mid]) <= limit - 1:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + "…"


def hc(value, limit: int = NAME_MAX) -> str:
    """Обрезанное и экранированное значение."""
    return h(clip(value, limit))


def hm(ts: str | None) -> str:
    dt = parse(ts)
    return dt.strftime("%H:%M") if dt else "—"


def dmhm(ts: str | None) -> str:
    dt = parse(ts)
    return dt.strftime("%d.%m %H:%M") if dt else "—"


def when(ts: str | None, now: datetime | None = None) -> str:
    """'08:16', а если не сегодня — '16.12 20:00' (ночная смена, забытая смена)."""
    dt = parse(ts)
    if dt is None:
        return "—"
    today = (now or datetime.now()).date()
    return dt.strftime("%H:%M") if dt.date() == today else dt.strftime("%d.%m %H:%M")


def guard_contact(name: str | None, phone: str | None = None, username: str | None = None) -> str:
    parts = [f"<b>{hc(name)}</b>"]
    if username:
        parts.append(f"@{hc(username, 40)}")
    if phone:
        parts.append(f"тел. {hc(phone, 40)}")
    return ", ".join(parts)


# ---------- общие тексты ----------

NOT_REGISTERED = (
    "⛔️ Вы не зарегистрированы в системе.\n"
    "Попросите у руководителя ссылку-приглашение и откройте её."
)

HELP_TEXT = (
    "<b>Как пользоваться ботом</b>\n\n"
    f"{BTN_START_SHIFT} — выберите объект, сделайте селфи и отправьте геолокацию.\n\n"
    "📍 <b>Обход</b> — на каждой точке наведите камеру телефона на QR-код "
    "(или приложите телефон к NFC-метке) и откройте ссылку. Бот отметит точку, "
    "затем нажмите «📍 Отправить геолокацию».\n\n"
    f"{BTN_INCIDENT} — выберите категорию, пришлите текст, фото, видео или голосовое. "
    "Можно сразу прислать фото или видео — бот спросит категорию.\n\n"
    f"{BTN_SOS} — мгновенный сигнал диспетчеру. Потом отправьте геолокацию.\n\n"
    f"{BTN_MY_SHIFT} — сводка по текущей смене.\n"
    f"{BTN_END_SHIFT} — завершение смены с итогом.\n\n"
    "Ночью бот может спрашивать «Вы на посту?» — отвечайте кнопкой сразу.\n"
    "Геолокацию отправляйте только кнопкой, пересланную бот не примет. Если кнопка не срабатывает, "
    "включите на телефоне геолокацию (GPS) и разрешите её для Telegram.\n"
    f"«{BTN_CANCEL}» или /cancel — прервать текущее действие."
)

# Шаг сценария не найден: данные шага потерялись или сообщение пришло не к месту.
NO_STEP = "🤷 Бот сейчас этого не ждёт. Если действие не завершилось, начните его заново кнопкой в меню."

NOTHING_TO_CANCEL = "Отменять нечего — вы в главном меню."

MENU_HINT = "Выберите действие кнопкой внизу экрана 👇"

DELIVERY_FAILED = "⚠️ Не удалось доставить диспетчеру — позвоните по телефону."

# Что делать, если геолокация не отправляется (охранник застрял на шаге с геолокацией).
LOCATION_HELP = (
    "Если кнопка не срабатывает: включите на телефоне геолокацию (GPS), разрешите её для Telegram "
    "и нажмите кнопку ещё раз. С компьютера геолокацию не отправить — только с телефона."
)

SHIFT_LOCATION_ASK = f"📍 Теперь отправьте геолокацию кнопкой «{BTN_SEND_LOCATION}» — после этого смена начнётся."

INCIDENT_LOCATION_ASK = (f"📍 Последний шаг: отправьте геолокацию места кнопкой «{BTN_SEND_LOCATION}» "
                         f"или нажмите «{BTN_SKIP}» — после этого происшествие уйдёт диспетчеру.")

INCIDENT_DESCRIBE_ASK = ("✍️ Опишите, что произошло, одним сообщением: текст, фото с подписью, "
                         "видео или голосовое.")


def ask_location_again(what: str, alternative: str) -> str:
    """Охранник прислал не геолокацию на шаге с геолокацией: что нажать и что делать, если не выходит."""
    return f"📍 {what} Нажмите «{BTN_SEND_LOCATION}» внизу экрана или «{alternative}».\n\n{LOCATION_HELP}"


def already_done(text: str) -> str:
    """Повторное нажатие («Пропустить», геолокация) после завершённого шага."""
    return f"{text} Повторять не нужно."


def content_first(label: str, note: str = "", *, on_shift: bool = True) -> str:
    """Фото/видео/текст без начатого происшествия: предлагаем оформить его происшествием."""
    text = (f"{note}📎 Получено: {label}. Если это происшествие, выберите категорию — "
            f"и оно уйдёт диспетчеру. Если нет, нажмите «{BTN_CANCEL}».")
    if label == "фото" and not on_shift:
        text += f"\nСелфи для заступления на смену отправляют после кнопки «{BTN_START_SHIFT}»."
    return text


def media_note(label: str, reason: str) -> str:
    """Файл не сохранён в карточку происшествия: диспетчер получит его пересылкой."""
    why = f"{reason} — это лимит Telegram для ботов" if "20 МБ" in reason else reason
    return (f"⚠️ {label.capitalize()} не сохранено в карточку ({why}). "
            "Диспетчер получит оригинал пересылкой.\n\n")


def draft_autosent(inc_id: int, delivered: bool, minutes: int) -> str:
    """Черновик происшествия отправлен фоновой проверкой: охранник не завершил последний шаг."""
    if delivered:
        head = f"⚠️ Происшествие №{inc_id} отправлено диспетчеру без геолокации: вы не ответили {minutes} мин."
    else:
        head = f"⚠️ Происшествие №{inc_id} сохранено без геолокации, но не дошло до диспетчера.\n{DELIVERY_FAILED}"
    return head + "\nЕсли нужно, отправьте геолокацию места сейчас — она добавится к происшествию."


DRAFT_SAVE_FAILED = ("⚠️ Происшествие, которое вы начали описывать, не удалось сохранить. "
                     "Позвоните диспетчеру и расскажите, что случилось.")


REMIND_SHIFT_SELFIE = "⏳ Смена ещё не начата: пришлите селфи на посту (фото с камеры телефона)."
REMIND_SHIFT_START = ("⏳ Смена ещё не начата: бот ждёт вашу геолокацию.\n"
                      f"Нажмите «{BTN_SEND_LOCATION}» внизу экрана.\n\n{LOCATION_HELP}")
REMIND_SHIFT_END_LOCATION = (f"⏳ Смена ещё не сдана: нажмите «{BTN_SEND_LOCATION}» "
                             f"или «{BTN_SKIP}».")
REMIND_SHIFT_END_NOTE = f"⏳ Смена ещё не сдана: напишите заметку о смене или нажмите «{BTN_SKIP}»."


DISABLED = "⛔️ Ваш профиль в системе отключён. Обратитесь к руководителю."

DISPATCHER_ONLY = "⛔️ Эта кнопка для диспетчера."


def retired_text(shift: dict) -> str:
    """Охранник отключён, но смена осталась открытой: можно сдать её и подать SOS."""
    return ("⛔️ Вы отключены в системе, но у вас осталась открытая смена на объекте "
            f"<b>{hc(shift['object_name'])}</b> с {dmhm(shift['started_at'])}.\n"
            f"Сдайте её кнопкой «{BTN_END_SHIFT}». В экстренной ситуации нажмите «{BTN_SOS}». "
            "Другие действия недоступны.")


def note_too_long(length: int) -> str:
    return (f"✂️ Заметка слишком длинная ({length} символов). Сократите её до {NOTE_MAX} символов "
            f"и отправьте ещё раз или нажмите «{BTN_SKIP}».")


def how_scan_text() -> str:
    return (
        "📍 <b>Как отметить точку обхода</b>\n\n"
        "1. Наведите камеру телефона на QR-код на точке (или приложите телефон к NFC-метке).\n"
        "2. Откройте ссылку — откроется этот бот, нажмите «Старт», если попросит.\n"
        "3. Бот сразу отметит точку и попросит геолокацию — нажмите «📍 Отправить геолокацию».\n\n"
        f"Если вы дальше {settings.checkpoint_radius_m} м от точки, отметка не подтвердится "
        "и диспетчер получит уведомление."
    )


def welcome(guard: dict, shift: dict | None) -> str:
    text = f"👋 Здравствуйте, <b>{hc(guard['full_name'])}</b>!\n"
    if shift:
        text += f"🟢 Вы на смене: <b>{hc(shift['object_name'])}</b> с {when(shift['started_at'])}."
    else:
        text += f"Сейчас вы не на смене. Чтобы начать, нажмите «{BTN_START_SHIFT}»."
    return text


def bind_text(status: str, guard: dict | None, other: dict | None = None) -> str:
    if status == "ok" and guard:
        obj = f"\nОсновной объект: <b>{h(guard['object_name'])}</b>." if guard.get("object_name") else ""
        return (f"✅ Готово! Вы зарегистрированы как <b>{h(guard['full_name'])}</b>.{obj}\n"
                f"Чтобы начать работу, нажмите «{BTN_START_SHIFT}».")
    if status == "already" and guard:
        return f"✅ Вы уже зарегистрированы как <b>{h(guard['full_name'])}</b>."
    if status == "taken":
        return ("⛔️ Это приглашение уже использовано другим аккаунтом Telegram.\n"
                "Если это ошибка, попросите у руководителя новую ссылку.")
    if status == "old_shift_open" and other:
        return (f"⛔️ У вашего прежнего профиля <b>{hc(other['full_name'])}</b> осталась открытая смена "
                f"на объекте «{hc(other.get('open_shift_object'))}».\n"
                f"Сначала сдайте её кнопкой «{BTN_END_SHIFT}», затем откройте приглашение ещё раз.")
    if status == "tg_taken" and other:
        return (f"⛔️ Ваш Telegram уже привязан к охраннику <b>{h(other['full_name'])}</b>.\n"
                "Обратитесь к руководителю.")
    return "⛔️ Приглашение не найдено или больше не действует. Попросите у руководителя новую ссылку."


# ---------- обходы ----------

def _names(points: list[dict]) -> str:
    names = [hc(c["name"], 60) for c in points[:LEFT_POINTS_MAX]]
    rest = len(points) - len(names)
    return ", ".join(names) + (f" и ещё {rest}" if rest > 0 else "")


def progress_text(p: dict, *, hint: bool = True) -> str:
    """Обход: засчитываются только отметки, подтверждённые геолокацией (как у watch).

    hint — подсказать, что делать с неподтверждёнными (не нужно сразу после отметки:
    там бот и так просит геолокацию).
    """
    if not p["n"]:
        return "На объекте пока нет точек обхода."
    if p["k"] >= p["n"]:
        return f"🔄 Обход: <b>{p['k']} из {p['n']}</b> подтверждено — все точки пройдены ✅"
    lines = [f"🔄 Обход: <b>{p['k']} из {p['n']}</b> подтверждено (за последние {p['interval_min']} мин)"]
    unconfirmed = p.get("unconfirmed") or []
    if unconfirmed:
        line = f"⏳ Отмечены, но не подтверждены геолокацией: {_names(unconfirmed)}"
        if hint:
            line += (". Такие точки в обход не засчитываются: отсканируйте метку у точки "
                     f"и сразу нажмите «{BTN_SEND_LOCATION}»")
        lines.append(line)
    if p["left"]:
        lines.append(f"Осталось: {_names(p['left'])}")
    return "\n".join(lines)


def scan_error(res: ScanResult) -> str:
    if res.status == "no_shift":
        return f"⛔️ Чтобы отметить точку, сначала заступите на смену: «{BTN_START_SHIFT}»."
    if res.status == "wrong_object" and res.checkpoint and res.shift:
        return (f"⛔️ Точка «{h(res.checkpoint['name'])}» относится к объекту "
                f"«{h(res.checkpoint['object_name'])}», а вы на смене на объекте "
                f"«{h(res.shift['object_name'])}».")
    return "⛔️ Точка не найдена или отключена. Сообщите руководителю."


def scan_reply(res: ScanResult, progress: dict) -> str:
    scan = res.scan or {}
    name = h(scan.get("checkpoint_name") or (res.checkpoint or {}).get("name"))
    if res.status == "duplicate":
        head = f"ℹ️ Точка «{name}» уже отмечена в {hm(scan.get('scanned_at'))}."
    else:
        head = f"✅ Точка «{name}» отмечена в {hm(scan.get('scanned_at'))}."
    tail = ""
    if res.needs_location:
        tail = "\n\n📍 Теперь нажмите «Отправить геолокацию», чтобы подтвердить, что вы на месте."
    return f"{head}\n{progress_text(progress, hint=not res.needs_location)}{tail}"


def scan_location_reply(res: dict) -> str:
    name = h(res["scan"]["checkpoint_name"])
    if res["verified"]:
        return f"✅ Точка «{name}» подтверждена ({fmt_distance(res['distance_m'])} от точки)."
    if res["far"]:
        return (f"⚠️ Вы в {fmt_distance(res['distance_m'])} от точки «{name}» "
                f"(допустимо {res['radius_m']} м). Отметка не подтверждена, диспетчер уведомлён.\n"
                "Если вы у точки, подождите полминуты, чтобы телефон точнее определил место, "
                "и отсканируйте метку ещё раз.")
    return (f"📍 Геолокация получена, но у точки «{name}» и объекта не заданы координаты: "
            "отметка сохранена без проверки и в обход не засчитана. Сообщите руководителю.")


def accuracy_note(accuracy: float | None) -> str:
    """Точность GPS телефона, если Telegram её сообщил: диспетчеру проще отличить сбой GPS от обмана."""
    if not accuracy:
        return ""
    return f", точность GPS ±{fmt_distance(accuracy)}"


def checkpoint_far_dispatcher(res: dict, guard: dict, accuracy: float | None = None) -> str:
    scan = res["scan"]
    ref = "точки" if res["ref"] == "checkpoint" else "объекта"
    return (f"⚠️ <b>Точка отмечена не на месте</b>\n"
            f"{guard_contact(guard['full_name'], guard.get('phone'), guard.get('tg_username'))}\n"
            f"🏢 {h(scan['object_name'])}, точка «{h(scan['checkpoint_name'])}»\n"
            f"📏 {fmt_distance(res['distance_m'])} от {ref} (допустимо {res['radius_m']} м"
            f"{accuracy_note(accuracy)}), {hm(scan['scanned_at'])}")


# ---------- смена ----------

def shift_started_guard(res: dict) -> str:
    s = res["shift"]
    text = f"✅ Смена начата: <b>{h(s['object_name'])}</b>, {hm(s['started_at'])}."
    if res["distance_m"] is not None:
        text += f"\n📏 До объекта: {fmt_distance(res['distance_m'])}."
    if res["far"]:
        text += (f"\n⚠️ Это дальше допустимых {res['radius_m']} м. Диспетчер уведомлён. "
                 "Если вы на месте, сообщите диспетчеру.")
    text += "\n\nНе забывайте отмечать точки обхода. Удачной смены!"
    return text


def shift_started_dispatcher(res: dict, accuracy: float | None = None) -> str:
    s = res["shift"]
    text = (f"🟢 <b>Заступление на смену</b>\n"
            f"{guard_contact(s['guard_name'], s['guard_phone'], s['guard_username'])}\n"
            f"🏢 {h(s['object_name'])}\n"
            f"🕐 {dmhm(s['started_at'])}\n"
            f"📏 До объекта: {fmt_distance(res['distance_m'])}")
    if res["far"]:
        text += f"\n⚠️ <b>Далеко от объекта</b> (допустимо {res['radius_m']} м{accuracy_note(accuracy)})"
    return text


def already_on_shift(shift: dict) -> str:
    """«Заступить на смену», а смена уже открыта (возможно, прошлую забыли сдать)."""
    text = f"Вы уже на смене: <b>{hc(shift['object_name'])}</b> с {when(shift['started_at'])}."
    started = parse(shift["started_at"])
    if started is not None and started.date() != datetime.now().date():
        text += f"\nЕсли прошлую смену забыли сдать, нажмите «{BTN_END_SHIFT}», затем заступите заново."
    return text


def end_confirm_text(shift: dict, duration: str) -> str:
    return (f"🔴 Сдать смену на объекте <b>{hc(shift['object_name'])}</b>?\n"
            f"Смена идёт с {when(shift['started_at'])} ({duration}).")


def summary_text(sm: dict, title: str = "📋 Моя смена") -> str:
    s = sm["shift"]
    lines = [f"<b>{title}</b>", f"🏢 Объект: <b>{hc(s['object_name'])}</b>"]
    if sm["is_open"]:
        lines.append(f"🕐 Начало: {dmhm(s['started_at'])} (идёт {fmt_duration(sm['duration'])})")
    else:
        lines.append(f"🕐 {dmhm(s['started_at'])} — {dmhm(s['ended_at'])} "
                     f"({fmt_duration(sm['duration'])})")
    lines.append(f"📍 Отметок точек: {sm['scans_total']} (разных точек: {sm['scans_unique']}, "
                 f"подтверждено: {sm['scans_verified']})")
    if sm["scans_far"]:
        lines.append(f"⚠️ Отмечено не на месте: {sm['scans_far']}")
    if sm["progress"] is not None:
        lines.append(progress_text(sm["progress"]))
    if sm["last_scan"]:
        ls = sm["last_scan"]
        lines.append(f"⏱ Последняя отметка: {hm(ls['scanned_at'])}, «{hc(ls['checkpoint_name'], 60)}»")
    else:
        lines.append("⏱ Отметок пока нет")
    if sm["incidents"]:
        items = "; ".join(
            f"№{i['id']} {h(KIND_TITLES.get(i['kind'], i['kind']))} ({INCIDENT_STATUS.get(i['status'], i['status'])})"
            for i in sm["incidents"][-5:]
        )
        lines.append(f"⚠️ Происшествия: {len(sm['incidents'])} — {items}")
    else:
        lines.append("⚠️ Происшествий нет")
    aw = sm["awake"]
    awake = f"😴 Проверки на посту: ✅ {aw['ok']}, ❌ {aw['missed']}"
    if aw.get("pending"):
        awake += f", ждут ответа: {aw['pending']}"
    lines.append(awake)
    if not sm["is_open"]:
        if sm["end_distance_m"] is not None:
            lines.append(f"📏 Сдача смены: {fmt_distance(sm['end_distance_m'])} от объекта")
        if s.get("end_note"):
            lines.append(f"📝 Заметка: {hc(s['end_note'], NOTE_MAX)}")
    return "\n".join(lines)


def shift_ended_dispatcher(sm: dict) -> str:
    s = sm["shift"]
    head = (f"🔴 <b>Смена сдана</b>\n"
            f"{guard_contact(s['guard_name'], s['guard_phone'], s['guard_username'])}\n")
    return head + summary_text(sm, title="Итог смены")


# ---------- происшествия и SOS ----------

def incident_dispatcher(inc: dict, *, caption: bool = False, attachments: int = 0,
                        media_lost: str | None = None) -> str:
    """Карточка происшествия для диспетчера.

    caption — текст пойдёт подписью к медиа: описание обрезается так, чтобы вся подпись
    уложилась в CAPTION_BUDGET; иначе описание обрезается до INCIDENT_TEXT_MAX.
    attachments — сколько оригиналов (альбом, большой файл) уйдут следующими сообщениями.
    media_lost — почему файл не сохранён в карточку (например, больше 20 МБ).
    """
    kind = h(KIND_TITLES.get(inc["kind"], inc["kind"]))
    head = [
        f"⚠️ <b>Происшествие №{inc['id']}: {kind}</b>",
        guard_contact(inc["guard_name"], inc["guard_phone"], inc["guard_username"]),
        f"🏢 {hc(inc['object_name'] or 'объект не указан')}",
        f"🕐 {dmhm(inc['created_at'])}",
    ]
    tail = []
    if media_lost:
        tail.append(f"📎 Файл не сохранён: {h(media_lost)}")
    if attachments:
        tail.append(f"📎 Вложения ({attachments}) — следующими сообщениями")
    if inc["lat"] is not None:
        tail.append("📍 Геолокация — следующим сообщением")
    if inc["text"]:
        if caption:
            rest = "\n".join(head + tail) + "\n📝 "     # уже HTML: считаем как есть
            used = max(len(rest), tg_len(rest))
            limit = max(CAPTION_BUDGET - used, 50)
        else:
            limit = INCIDENT_TEXT_MAX
        head.append(f"📝 {hc(inc['text'], limit)}")
    return "\n".join(head + tail)


def sos_dispatcher(inc: dict, repeat: bool) -> str:
    title = "🆘 <b>SOS (повторно)</b>" if repeat else "🆘 <b>SOS</b>"
    obj = hc(inc["object_name"] or "объект не указан")
    if inc.get("object_address"):
        obj += f", {hc(inc['object_address'], 200)}"
    return "\n".join([
        title,
        f"👤 <b>{hc(inc['guard_name'])}</b>" + (f" @{hc(inc['guard_username'], 40)}" if inc["guard_username"] else ""),
        f"📞 {hc(inc['guard_phone'] or 'телефон не указан', 40)}",
        f"🏢 {obj}",
        f"🕐 {dmhm(inc['created_at'])}, происшествие №{inc['id']}",
    ])


def sos_location_dispatcher(inc: dict) -> str:
    return f"📍 Геолокация SOS №{inc['id']}: <b>{h(inc['guard_name'])}</b>"


def incident_location_dispatcher(inc: dict) -> str:
    kind = h(KIND_TITLES.get(inc["kind"], inc["kind"]))
    return f"📍 Геолокация происшествия №{inc['id']} ({kind}): <b>{h(inc['guard_name'])}</b>"


STATUS_LINE_PREFIXES = ("🛠 Взял(а) в работу:", "✅ Закрыто:")


def incident_status_line(action: str, by: str, ts: str) -> str:
    if action == "work":
        return f"🛠 Взял(а) в работу: {hc(by)}, {dmhm(ts)}"
    return f"✅ Закрыто: {hc(by)}, {dmhm(ts)}"


def with_history(card_html: str, events: list[dict]) -> str:
    """Карточка диспетчера с историей из БД вместо строк, дописанных раньше.

    Старые строки «взял / закрыл» срезаются с конца карточки, история строится заново
    по incident_events: одновременные нажатия двух диспетчеров не теряют друг друга.
    """
    lines = card_html.split("\n")
    while lines and lines[-1].startswith(STATUS_LINE_PREFIXES):
        lines.pop()
    lines += [incident_status_line(e["action"], e["by_name"], e["created_at"]) for e in events]
    return "\n".join(lines)
