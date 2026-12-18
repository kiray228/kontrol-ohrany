"""Полевые сценарии: охранник ночью с телефоном. По одному классу на найденную проблему.

В докстроке класса — как проблема воспроизводилась до исправления.
"""
from __future__ import annotations

from tests.guard import _setup as S  # noqa: I001  (должен быть первым: подменяет DB_PATH)

import asyncio
import json
from datetime import datetime, timedelta
from typing import Any

from aiogram.exceptions import TelegramBadRequest

from bot import guard, guard_drafts, guard_service as svc, guard_texts as T
from shared.db import fmt
from tests.guard.test_handlers import OTHER, USER, ReviewTestCase, _bot, _photo, _session


def _doc(file_id: str, mime: str, name: str = "file", size: int = 1000) -> dict:
    return {"file_id": file_id, "file_unique_id": file_id + "u", "file_name": name,
            "mime_type": mime, "file_size": size}


class StaleCallbackTests(ReviewTestCase):
    """Нажатие, пришедшее после перезапуска бота (обновление с GitHub, сбой сети): Telegram
    отвечает на answerCallbackQuery «query is too old». Раньше исключение обрывало обработчик:
    шаг уже сменился, а подсказка («сделайте селфи», «опишите», «отправьте геолокацию») не приходила."""

    def setUp(self) -> None:
        super().setUp()
        original = type(_session).make_request

        async def make_request(bot: Any, method: Any, timeout: int | None = None) -> Any:
            if type(method).__name__ == "AnswerCallbackQuery":
                _session.calls.append(method)
                raise TelegramBadRequest(method=method, message="Bad Request: query is too old and response "
                                                                "timeout expired or query ID is invalid")
            return await original(_session, bot, method, timeout)

        _session.make_request = make_request  # type: ignore[method-assign]
        self.addCleanup(delattr, _session, "make_request")

    async def test_next_prompt_still_sent(self) -> None:
        await self.send(T.BTN_START_SHIFT)
        await self.click(f"g:obj:{self.obj}")
        self.assertIn("селфи", self.last_text())
        self.assertEqual(await self.state(), guard.ShiftStart.selfie.state)
        await self.send(T.BTN_INCIDENT)
        await self.click("g:inc:theft")
        self.assertEqual(self.last_text(), T.INCIDENT_DESCRIBE_ASK)

    async def test_end_shift_prompt(self) -> None:
        await self.open_shift_via_bot()
        await self.send(T.BTN_END_SHIFT)
        await self.click("g:end:yes")
        self.assertIn(T.BTN_SKIP, self.last_keyboard())
        self.assertEqual(await self.state(), guard.ShiftEnd.location.state)


class ReplyFailureTests(ReviewTestCase):
    """Сбой ответа охраннику (сеть) после записи в БД. Раньше исключение в message.answer
    срывало следующее за ним уведомление диспетчера: смена начата, а диспетчер не знает,
    точка отмечена далеко — тревога не ушла."""

    async def test_shift_start_reaches_dispatcher(self) -> None:
        await self.send(T.BTN_START_SHIFT)
        await self.click(f"g:obj:{self.obj}")
        await self.send(photo=_photo("selfie"))
        _session.fail_chats.add(USER)
        await self.location(S.LAT + 2000 * S.M, S.LON)
        self.assertIsNotNone(svc.open_shift(self.guard))
        [photo] = self.calls("SendPhoto", S.DISPATCHER)
        self.assertIn("Заступление на смену", photo.caption)
        self.assertEqual(len(self.calls("SendLocation", S.DISPATCHER)), 1)

    async def test_far_scan_reaches_dispatcher(self) -> None:
        await self.open_shift_via_bot()
        await self.send("/start cp_cpstore")
        _session.fail_chats.add(USER)
        await self.location(S.LAT, S.LON)
        self.assertTrue(any("не на месте" in t for t in self.dispatcher_texts()))
        self.assertEqual(len(S.alerts("checkpoint_far")), 1)


class ScanRetryTests(ReviewTestCase):
    """Отметка далеко (сбой GPS) — подсказка «отсканируйте метку ещё раз». Раньше повторный
    скан в течение 2 минут давал «уже отмечена» без запроса геолокации: тупик."""

    async def test_rescan_right_after_far_location(self) -> None:
        await self.open_shift_via_bot()
        await self.send("/start cp_cpstore")
        await self.location(S.LAT, S.LON)                              # 500 м — не подтверждена
        self.assertIn("отсканируйте метку ещё раз", self.last_text())
        await self.send("/start cp_cpstore")                            # сразу же
        self.assertIn("Точка «Склад» отмечена", self.last_text())
        self.assertEqual(await self.state(), guard.ScanFlow.location.state)
        await self.location(S.LAT + 500 * S.M, S.LON)
        self.assertIn("подтверждена", self.last_text())
        self.assertEqual([r["verified"] for r in S.rows("SELECT verified FROM checkpoint_scans ORDER BY id")],
                         [0, 1])

    def test_verified_or_waiting_scan_is_still_duplicate(self) -> None:
        sid = svc.start_shift(self.guard, self.obj, lat=S.LAT, lon=S.LON, now="2026-12-17 10:00:00")["shift"]["id"]
        first = svc.scan_checkpoint(self.guard, "cpgate", now="2026-12-17 10:05:00")
        self.assertEqual(svc.scan_checkpoint(self.guard, "cpgate", now="2026-12-17 10:05:30").status, "duplicate")
        svc.confirm_scan_location(first.scan["id"], S.LAT, S.LON, now="2026-12-17 10:05:40")
        self.assertEqual(svc.scan_checkpoint(self.guard, "cpgate", now="2026-12-17 10:06:00").status, "duplicate")
        self.assertEqual(S.row("SELECT COUNT(*) AS n FROM checkpoint_scans WHERE shift_id = ?", (sid,))["n"], 1)


class DocumentTests(ReviewTestCase):
    """Фото, отправленное файлом («без сжатия»). Раньше селфи-файл отвергался («нужно фото»),
    а в происшествии — «Пришлите текст, фото, видео…», хотя охранник прислал фото."""

    async def test_selfie_sent_as_file(self) -> None:
        await self.send(T.BTN_START_SHIFT)
        await self.click(f"g:obj:{self.obj}")
        await self.send(document=_doc("selfiedoc", "image/jpeg", "IMG_1.jpg"))
        self.assertEqual(await self.state(), guard.ShiftStart.location.state)
        await self.location(S.LAT, S.LON)
        self.assertTrue(svc.open_shift(self.guard)["start_selfie"].endswith(".jpg"))

    async def test_selfie_pdf_rejected(self) -> None:
        await self.send(T.BTN_START_SHIFT)
        await self.click(f"g:obj:{self.obj}")
        await self.send(document=_doc("pdf", "application/pdf", "a.pdf"))
        self.assertIn("Нужно фото", self.last_text())
        self.assertEqual(await self.state(), guard.ShiftStart.selfie.state)

    async def test_incident_photo_as_file(self) -> None:
        await self.open_shift_via_bot()
        await self.send(T.BTN_INCIDENT)
        await self.click("g:inc:damage")
        await self.send(document=_doc("dmg", "image/png", "scr.png"), caption="Трещина в витрине")
        await self.send(T.BTN_SKIP)
        inc = self.incidents()[0]
        self.assertEqual((inc["media_type"], inc["text"]), ("photo", "Трещина в витрине"))
        self.assertTrue(inc["media_path"].endswith(".png"))
        self.assertEqual(len(self.calls("SendPhoto", S.DISPATCHER)), 1)

    async def test_other_file_is_forwarded(self) -> None:
        await self.open_shift_via_bot()
        await self.send(T.BTN_INCIDENT)
        await self.click("g:inc:other")
        await self.send(document=_doc("act", "application/pdf", "Акт.pdf"), caption="Акт о вскрытии")
        self.assertIn("получит пересылкой", self.last_text())
        await self.send(T.BTN_SKIP)
        inc = self.incidents()[0]
        self.assertEqual((inc["media_path"], inc["text"]), (None, "Акт о вскрытии"))
        self.assertEqual(len(self.calls("CopyMessage", S.DISPATCHER)), 1)
        self.assertTrue(any("Вложения (1)" in t for t in self.dispatcher_texts()))


class DoubleTapTests(ReviewTestCase):
    """Двойное нажатие на медленной сети. Раньше второе «Пропустить» после отправки
    происшествия отвечало «Действие не найдено — начните заново», и охранник отправлял
    происшествие второй раз; повторные инлайн-кнопки присылали шаг заново."""

    async def test_skip_twice_after_incident(self) -> None:
        await self.open_shift_via_bot()
        await self.incident_until_location()
        await self.send(T.BTN_SKIP)
        await self.send(T.BTN_SKIP)
        self.assertEqual(len(self.incidents()), 1)
        self.assertIn("уже передано диспетчеру", self.last_text())
        self.assertIn("Повторять не нужно", self.last_text())

    async def test_location_twice_at_shift_start(self) -> None:
        await self.send(T.BTN_START_SHIFT)
        await self.click(f"g:obj:{self.obj}")
        await self.send(photo=_photo("s"))
        await self.location(S.LAT, S.LON)
        await self.location(S.LAT, S.LON)
        self.assertEqual(self.last_text(), T.already_done("✅ Смена уже начата."))
        self.assertEqual(S.row("SELECT COUNT(*) AS n FROM shifts")["n"], 1)

    async def test_skip_twice_at_shift_end(self) -> None:
        await self.open_shift_via_bot()
        await self.send(T.BTN_END_SHIFT)
        await self.click("g:end:yes")
        for _ in range(3):
            await self.send(T.BTN_SKIP)
        self.assertEqual(self.last_text(), T.already_done("✅ Смена уже сдана."))

    async def test_object_button_twice(self) -> None:
        await self.send(T.BTN_START_SHIFT)
        await self.click(f"g:obj:{self.obj}")
        await self.click(f"g:obj:{self.obj}")
        self.assertEqual(sum("селфи" in t for t in self.guard_texts()), 1)
        self.assertEqual(self.calls("AnswerCallbackQuery")[-1].text, "Объект уже выбран — пришлите селфи.")

    async def test_category_button_twice(self) -> None:
        await self.send(T.BTN_INCIDENT)
        await self.click("g:inc:theft")
        await self.click("g:inc:theft")
        self.assertEqual(self.guard_texts().count(T.INCIDENT_DESCRIBE_ASK), 1)
        self.assertEqual(await self.state(), guard.IncidentFlow.content.state)

    async def test_end_yes_twice(self) -> None:
        await self.open_shift_via_bot()
        await self.send(T.BTN_END_SHIFT)
        await self.click("g:end:yes")
        await self.send(T.BTN_SKIP)                       # уже на шаге заметки
        await self.click("g:end:yes")
        self.assertEqual(await self.state(), guard.ShiftEnd.note.state)   # шаг не сброшен назад
        self.assertEqual(self.calls("AnswerCallbackQuery")[-1].text, "Вы уже сдаёте смену — следуйте подсказке ниже.")


class ContentFirstTests(ReviewTestCase):
    """Охранник шлёт фото или пишет описание, не нажав «Происшествие» / не выбрав категорию.
    Раньше фото без шага получало «Действие не найдено — начните заново», а текст на шаге
    выбора категории терялся: после выбора приходилось присылать его ещё раз."""

    async def test_photo_without_step_becomes_incident(self) -> None:
        await self.open_shift_via_bot()
        await self.send(photo=_photo("p1"), caption="Окно разбито")
        self.assertIn("Если это происшествие", self.last_text())
        self.assertIn("g:inc:damage", self.last_keyboard())
        self.assertEqual(await self.state(), guard.IncidentFlow.kind.state)
        await self.click("g:inc:damage")
        self.assertEqual(await self.state(), guard.IncidentFlow.location.state)
        self.assertEqual(self.last_text(), T.INCIDENT_LOCATION_ASK)
        await self.send(T.BTN_SKIP)
        inc = self.incidents()[0]
        self.assertEqual((inc["kind"], inc["media_type"], inc["text"]), ("damage", "photo", "Окно разбито"))

    async def test_description_before_category(self) -> None:
        await self.open_shift_via_bot()
        await self.send(T.BTN_INCIDENT)
        await self.send("Во дворе посторонний")
        self.assertIn("Описание получено", self.last_text())
        await self.send(photo=_photo("p2"))
        self.assertIn("Добавлено к описанию", self.last_text())
        await self.click("g:inc:intruder")
        await self.send(T.BTN_SKIP)
        inc = self.incidents()[0]
        self.assertEqual((inc["kind"], inc["text"], inc["media_type"]), ("intruder", "Во дворе посторонний", "photo"))

    async def test_album_without_step_gets_one_prompt(self) -> None:
        await self.open_shift_via_bot()
        await asyncio.gather(
            self.send(photo=_photo("a1"), caption="Следы взлома", media_group_id="g7"),
            self.send(photo=_photo("a2"), media_group_id="g7"),
            self.send(photo=_photo("a3"), media_group_id="g7"),
        )
        self.assertEqual(sum("Если это происшествие" in t for t in self.guard_texts()), 1)
        await self.click("g:inc:theft")
        await self.send(T.BTN_SKIP)
        self.assertEqual(self.incidents()[0]["text"], "Следы взлома")
        self.assertEqual(len(self.calls("CopyMessage", S.DISPATCHER)), 2)

    async def test_selfie_hint_and_cancel(self) -> None:
        await self.send(photo=_photo("p3"))                               # не на смене
        self.assertIn("Селфи для заступления", self.last_text())
        await self.click("g:cancel")
        self.assertIsNone(await self.state())
        self.assertEqual(self.incidents(), [])

    async def test_scan_refused_while_choosing_category(self) -> None:
        await self.open_shift_via_bot()
        await self.send(photo=_photo("p4"))
        await self.send("/start cp_cpgate")
        self.assertIn("Точка не отмечена", self.last_text())
        self.assertEqual(await self.state(), guard.IncidentFlow.kind.state)


class LateLocationTests(ReviewTestCase):
    """Геолокация вскоре после «Пропустить». Раньше: «Действие не найдено — начните заново»,
    геолокация терялась. Теперь она добавляется к только что отправленному происшествию."""

    async def test_location_after_skip_is_attached(self) -> None:
        await self.open_shift_via_bot()
        await self.incident_until_location()
        await self.send(T.BTN_SKIP)
        _session.calls.clear()
        await self.location(S.LAT, S.LON)
        self.assertEqual(self.incidents()[0]["lat"], S.LAT)
        self.assertIn("Геолокация добавлена к происшествию", self.last_text())
        self.assertTrue(any("Геолокация происшествия" in t for t in self.dispatcher_texts()))
        self.assertEqual(len(self.calls("SendLocation", S.DISPATCHER)), 1)
        await self.location(S.LAT, S.LON)
        self.assertIn("уже получена", self.last_text())
        self.assertEqual(len(self.calls("SendLocation", S.DISPATCHER)), 1)


class OutboxFallbackTests(ReviewTestCase):
    """Чат диспетчеров недоступен (сеть, 429 при пересменке, 5xx). Раньше уведомления
    о заступлении, сдаче смены и точке не на месте терялись; теперь они встают в очередь
    dispatch_outbox и фоновый цикл досылает их. SOS и происшествия — как прежде, напрямую."""

    async def test_shift_events_are_queued(self) -> None:
        _session.fail_chats.add(S.DISPATCHER)
        await self.send(T.BTN_START_SHIFT)
        await self.click(f"g:obj:{self.obj}")
        await self.send(photo=_photo("s"))
        await self.location(S.LAT + 2000 * S.M, S.LON)
        await self.send(T.BTN_END_SHIFT)
        await self.click("g:end:yes")
        await self.send(T.BTN_SKIP)
        await self.send(T.BTN_SKIP)
        queued = S.rows("SELECT * FROM dispatch_outbox ORDER BY id")
        self.assertEqual([q["status"] for q in queued], ["pending", "pending"])
        self.assertIn("Заступление на смену", queued[0]["text"])
        self.assertIn("📍 Геолокация:", queued[0]["text"])                   # далеко — координаты в тексте
        self.assertIn("Смена сдана", queued[1]["text"])

    async def test_sos_is_not_queued(self) -> None:
        _session.fail_chats.add(S.DISPATCHER)
        await self.send(T.BTN_SOS)
        self.assertIn(T.DELIVERY_FAILED, self.last_text())
        self.assertEqual(S.rows("SELECT * FROM dispatch_outbox"), [])

    async def test_no_queue_when_chat_not_configured(self) -> None:
        import dataclasses
        from unittest import mock
        with mock.patch("bot.guard.settings", dataclasses.replace(S.settings, dispatcher_chat_id=None)), \
                mock.patch("bot.common.settings", dataclasses.replace(S.settings, dispatcher_chat_id=None)):
            await self.open_shift_via_bot()
        self.assertEqual(S.rows("SELECT * FROM dispatch_outbox"), [])


class LocationHelpTests(ReviewTestCase):
    """Геолокация не отправляется (выключен GPS, запрет для Telegram, компьютер). Раньше бот
    повторял «Отправьте геолокацию кнопкой» без объяснения, и охранник застревал."""

    async def test_text_instead_of_location(self) -> None:
        await self.send(T.BTN_START_SHIFT)
        await self.click(f"g:obj:{self.obj}")
        await self.send(photo=_photo("s"))
        await self.send("не получается")
        self.assertIn(T.LOCATION_HELP, self.last_text())
        self.assertIn(T.BTN_SEND_LOCATION, self.last_keyboard())
        self.assertEqual(await self.state(), guard.ShiftStart.location.state)

    async def test_every_location_step_explains(self) -> None:
        await self.open_shift_via_bot()
        await self.incident_until_location()
        await self.send("а как?")
        self.assertIn(T.LOCATION_HELP, self.last_text())
        await self.send(T.BTN_SKIP)
        await self.send("/start cp_cpgate")
        await self.send("?")
        self.assertIn(T.LOCATION_HELP, self.last_text())


class AccuracyTests(ReviewTestCase):
    """Точность GPS в тревоге «точка не на месте»: диспетчеру видно, сбой это или обман."""

    async def test_far_scan_shows_accuracy(self) -> None:
        await self.open_shift_via_bot()
        await self.send("/start cp_cpstore")
        await self.send(location={"latitude": S.LAT, "longitude": S.LON, "horizontal_accuracy": 350})
        self.assertTrue(any("точность GPS ±350 м" in t for t in self.dispatcher_texts()))

    async def test_no_accuracy_no_note(self) -> None:
        await self.open_shift_via_bot()
        await self.send("/start cp_cpstore")
        await self.location(S.LAT, S.LON)
        self.assertFalse(any("точность GPS" in t for t in self.dispatcher_texts()))


class SmallUxTests(ReviewTestCase):
    async def test_confirm_question_repeated_with_buttons(self) -> None:
        """Текст вместо кнопки «Да, сдать смену»: раньше — «кнопкой выше» (а она уехала вверх)."""
        await self.open_shift_via_bot()
        await self.send(T.BTN_END_SHIFT)
        await self.send("да")
        self.assertEqual(self.last_keyboard(), ["g:end:yes", "g:end:no"])

    async def test_deleted_incident_buttons_removed(self) -> None:
        """Кнопки карточки удалённого происшествия раньше оставались и вели в никуда."""
        await self.click("inc:work:999999", uid=8001, chat_id=S.DISPATCHER, chat_type="supergroup")
        self.assertIn("не найдено", self.calls("AnswerCallbackQuery")[-1].text)
        [edit] = self.calls("EditMessageReplyMarkup")
        self.assertIsNone(edit.reply_markup)

    async def test_disabled_guard_old_button(self) -> None:
        """Отключённому охраннику раньше отвечало «Вы не зарегистрированы» — неправда."""
        S.execute("UPDATE guards SET active = 0 WHERE id = ?", (self.guard,))
        await self.click("g:inc:theft")
        self.assertEqual(self.calls("AnswerCallbackQuery")[-1].text, T.DISABLED)

    async def test_retired_cancel_keeps_keyboard(self) -> None:
        """Отключённый с открытой сменой: «Отмена» раньше убирала его кнопки «Сдать смену / SOS»."""
        await self.open_shift_via_bot()
        await self.send(T.BTN_INCIDENT)
        S.execute("UPDATE guards SET active = 0 WHERE id = ?", (self.guard,))
        await self.click("g:cancel")
        self.assertEqual(self.last_keyboard(), [T.BTN_END_SHIFT, T.BTN_SOS])

    async def test_fallback_hint(self) -> None:
        await self.open_shift_via_bot()
        await self.send("здравствуйте")
        self.assertIn(T.MENU_HINT, self.last_text())
        self.assertIn(T.BTN_INCIDENT, self.last_text())

    async def test_forgotten_shift_hint(self) -> None:
        """Смена со вчера не сдана: раньше «Вы уже на смене … с 20:00» без даты и подсказки."""
        yesterday = datetime.now() - timedelta(days=1)
        S.execute("INSERT INTO shifts (guard_id, object_id, started_at) VALUES (?, ?, ?)",
                  (self.guard, self.obj, fmt(yesterday.replace(hour=20, minute=0, second=0))))
        await self.send(T.BTN_START_SHIFT)
        self.assertIn(yesterday.strftime("%d.%m") + " 20:00", self.last_text())
        self.assertIn("забыли сдать", self.last_text())

    async def test_unregistered_photo(self) -> None:
        await self.send(photo=_photo("x"), uid=OTHER)
        self.assertIn("не зарегистрированы", self.last_text(OTHER))


# ====================================================================
# Незавершённые шаги (bot/guard_drafts.py, вызывается фоновым циклом)
# ====================================================================

class DraftsBase(ReviewTestCase):
    def age_steps(self, minutes: float) -> None:
        S.execute("UPDATE fsm_state SET updated_at = ?", (fmt(datetime.now() - timedelta(minutes=minutes)),))

    async def run_drafts(self) -> int:
        return await guard_drafts.process_stale_steps(_bot, datetime.now())


class DraftAutosendTests(DraftsBase):
    """Охранник описал происшествие и убрал телефон, не нажав «Пропустить»: раньше
    происшествие навсегда оставалось черновиком и диспетчер о нём не узнавал."""

    async def test_forgotten_draft_is_sent(self) -> None:
        await self.open_shift_via_bot()
        await self.incident_until_location(text="Открыта дверь склада")
        self.age_steps(4)
        self.assertEqual(await self.run_drafts(), 0)
        self.age_steps(6)
        described_at = S.row("SELECT updated_at FROM fsm_state")["updated_at"]
        self.assertEqual(await self.run_drafts(), 1)
        inc = self.incidents()[0]
        self.assertEqual((inc["text"], inc["lat"], inc["created_at"]), ("Открыта дверь склада", None, described_at))
        self.assertIsNone(await self.state())
        self.assertIn("отправлено диспетчеру без геолокации", self.last_text())
        self.assertTrue(any("Открыта дверь склада" in t for t in self.dispatcher_texts()))
        self.assertEqual(await self.run_drafts(), 0)                       # второй раз не отправляется
        await self.send(T.BTN_SKIP)                                         # поздний «Пропустить»
        self.assertIn("уже передано", self.last_text())
        self.assertEqual(len(self.incidents()), 1)
        await self.location(S.LAT, S.LON)                                  # поздняя геолокация
        self.assertEqual(self.incidents()[0]["lat"], S.LAT)

    async def test_guard_acting_at_the_same_time_wins(self) -> None:
        await self.open_shift_via_bot()
        await self.incident_until_location()
        self.age_steps(6)
        [stale] = guard_drafts._stale(datetime.now())
        await self.send(T.BTN_SKIP)                                         # охранник успел сам
        self.assertFalse(await guard_drafts.autosend_draft(_bot, stale, json.loads(stale["data"]), USER,
                                                           datetime.now()))
        self.assertEqual(len(self.incidents()), 1)

    async def test_database_error_keeps_draft(self) -> None:
        """База ответила ошибкой при сохранении: черновик возвращается и отправляется следующим
        проходом; если ошибка повторяется, охранника просят позвонить, дублей нет."""
        from unittest import mock
        import sqlite3
        await self.open_shift_via_bot()
        await self.incident_until_location(text="Разбито окно")
        self.age_steps(6)
        broken = mock.patch.object(svc, "create_incident", side_effect=sqlite3.OperationalError("database is locked"))
        with broken:   # ошибки в журнале (в тестах журнал ошибок выключен)
            self.assertEqual(await self.run_drafts(), 0)
        self.assertEqual(await self.state(), guard.IncidentFlow.location.state)   # черновик на месте
        self.assertEqual(self.incidents(), [])
        self.assertEqual(await self.run_drafts(), 1)                              # база ожила
        self.assertEqual([i["text"] for i in self.incidents()], ["Разбито окно"])

        await self.incident_until_location(text="Второе")
        self.age_steps(6)
        with broken:   # ошибки в журнале (в тестах журнал ошибок выключен)
            for _ in range(guard_drafts.AUTOSEND_TRIES):
                await self.run_drafts()
        self.assertEqual(self.last_text(), T.DRAFT_SAVE_FAILED)
        self.assertIsNone(await self.state())
        self.assertEqual(await self.run_drafts(), 0)
        await self.send(T.BTN_SKIP)                                               # не «уже отправляется»
        self.assertEqual(self.last_text(), T.NO_STEP)
        self.assertEqual(len(self.incidents()), 1)

    async def test_same_second_incident_is_not_mistaken_for_saved_draft(self) -> None:
        """На быстром сервере прошлое происшествие того же вида могло быть создано в ту же секунду,
        что и черновик: проверка «уже сохранено?» по времени и виду находила его, черновик
        пропадал без сообщения охраннику. Теперь смотрим только записи, созданные после попытки."""
        from unittest import mock
        import sqlite3
        await self.open_shift_via_bot()
        await self.incident_until_location(text="Первое")
        self.age_steps(6)
        self.assertEqual(await self.run_drafts(), 1)
        first_at = self.incidents()[0]["created_at"]
        await self.incident_until_location(text="Второе")
        S.execute("UPDATE fsm_state SET updated_at = ? WHERE state IS NOT NULL", (first_at,))   # та же секунда
        broken = mock.patch.object(svc, "create_incident", side_effect=sqlite3.OperationalError("database is locked"))
        with broken:
            for _ in range(guard_drafts.AUTOSEND_TRIES):
                await self.run_drafts()
        self.assertEqual(self.last_text(), T.DRAFT_SAVE_FAILED)
        self.assertEqual([i["text"] for i in self.incidents()], ["Первое"])

    async def test_other_steps_and_keys_ignored(self) -> None:
        await self.send(T.BTN_INCIDENT)
        await self.click("g:inc:theft")                                     # описания ещё нет
        S.execute("INSERT INTO fsm_state (key, state, data, updated_at) VALUES"
                  " ('fsm:-100:5:default', 'IncidentFlow:location', '{\"kind\": \"theft\"}', '2000-01-01 00:00:00'),"
                  " ('странный ключ', 'IncidentFlow:location', '{}', '2000-01-01 00:00:00')")
        self.age_steps(30)
        self.assertEqual(await self.run_drafts(), 0)
        self.assertEqual(self.incidents(), [])


class ShiftStepReminderTests(DraftsBase):
    """Селфи прислано, а геолокация нет — смена не начата; «Да, сдать смену» нажато, а дальше
    нет — смена не сдана (ночью придут проверки). Раньше охранник об этом не узнавал."""

    async def test_shift_start_reminded_once(self) -> None:
        await self.send(T.BTN_START_SHIFT)
        await self.click(f"g:obj:{self.obj}")
        await self.send(photo=_photo("s"))
        self.age_steps(6)
        self.assertEqual(await self.run_drafts(), 1)
        self.assertEqual(self.last_text(), T.REMIND_SHIFT_START)
        self.assertIn(T.BTN_SEND_LOCATION, self.last_keyboard())
        self.age_steps(60)
        self.assertEqual(await self.run_drafts(), 0)
        self.assertEqual(await self.state(), guard.ShiftStart.location.state)
        await self.location(S.LAT, S.LON)
        self.assertIsNotNone(svc.open_shift(self.guard))

    async def test_selfie_step_reminded(self) -> None:
        await self.send(T.BTN_START_SHIFT)
        await self.click(f"g:obj:{self.obj}")
        self.age_steps(6)
        self.assertEqual(await self.run_drafts(), 1)
        self.assertEqual(self.last_text(), T.REMIND_SHIFT_SELFIE)

    async def test_shift_end_reminded(self) -> None:
        await self.open_shift_via_bot()
        await self.send(T.BTN_END_SHIFT)
        await self.click("g:end:yes")
        self.age_steps(6)
        self.assertEqual(await self.run_drafts(), 1)
        self.assertEqual(self.last_text(), T.REMIND_SHIFT_END_LOCATION)

    async def test_no_reminder_if_shift_closed_elsewhere(self) -> None:
        sid = await self.open_shift_via_bot()
        await self.send(T.BTN_END_SHIFT)
        await self.click("g:end:yes")
        S.execute("UPDATE shifts SET ended_at = ? WHERE id = ?", (fmt(datetime.now()), sid))  # закрыли в панели
        self.age_steps(6)
        self.assertEqual(await self.run_drafts(), 0)


if __name__ == "__main__":
    import unittest
    unittest.main()
