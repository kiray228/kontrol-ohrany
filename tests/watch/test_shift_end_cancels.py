"""Связка guard ↔ watch: сдача смены отменяет неотвеченную проверку бодрствования."""
from tests.watch.base import (  # noqa: I001 — base первым: настраивает временную БД
    WatchTestCase, add_check, add_guard, add_object, add_shift, at,
)

from types import SimpleNamespace
from unittest import mock

from bot import guard_service, watch, watch_service as svc


class ShiftEndCancelsCheck(WatchTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.obj = add_object()
        self.guard = add_guard(tg_user_id=555)
        self.shift = add_shift(self.guard, self.obj, at("2026-12-16 20:00"))
        self.chk = add_check(self.shift, self.guard, at("2026-12-17 01:00"), tg_message_id=77)

    def test_end_shift_marks_pending_check_cancelled(self) -> None:
        guard_service.end_shift(self.shift, now=at("2026-12-17 01:02"))
        self.assertEqual(self.check(self.chk)["status"], "cancelled")

    def test_cancelled_check_never_becomes_missed_alert(self) -> None:
        guard_service.end_shift(self.shift, now=at("2026-12-17 01:02"))
        self.assertEqual(svc.expired_checks(at("2026-12-17 02:00")), [])
        self.assertEqual(self.alerts("awake_missed"), [])

    async def test_button_after_shift_end_says_cancelled(self) -> None:
        guard_service.end_shift(self.shift, now=at("2026-12-17 01:02"))
        cb = SimpleNamespace(data=f"awake:{self.chk}", from_user=SimpleNamespace(id=555),
                             message=SimpleNamespace(chat=SimpleNamespace(id=555), message_id=77),
                             answer=mock.AsyncMock())
        bot = SimpleNamespace(edit_message_text=mock.AsyncMock())
        result = await watch.handle_awake_callback(cb, bot, at("2026-12-17 01:03"))
        self.assertEqual(result, svc.ANSWER_CANCELLED)
        self.assertEqual(self.alerts("awake_missed"), [])
        self.assertIn("Смена уже сдана", cb.answer.call_args.args[0])
