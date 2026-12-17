"""Тестовые данные для веб-панели: объекты, точки, охранники, смены, отметки, проверки, происшествия, тревоги.

Используется smoke-тестами (tests/web/test_web_smoke.py) и для ручной проверки вёрстки,
пока нет scripts/seed_demo.py:

    $env:DB_PATH = "$env:TEMP\\oxrana_web\\demo.db"; $env:MEDIA_DIR = "$env:TEMP\\oxrana_web\\media"
    .\\.venv\\Scripts\\python.exe tests\\web\\fixtures.py

Без явно заданного DB_PATH скрипт ничего не делает, чтобы не испортить рабочую базу data/oxrana.db.
Ожидаемые статусы объектов «сейчас»: 1 — зелёный, 2 — жёлтый, 3 — красный, 4 — серый.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def _img(path: Path, color: tuple[int, int, int], label: str) -> None:
    """Небольшая картинка-заглушка вместо селфи/фото (Pillow)."""
    from PIL import Image, ImageDraw

    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", (480, 640), color)
    d = ImageDraw.Draw(im)
    d.ellipse((150, 130, 330, 310), fill=(235, 220, 205))
    d.rounded_rectangle((90, 340, 390, 640), radius=90, fill=(40, 52, 75))
    d.text((20, 20), label, fill=(255, 255, 255))
    im.save(path, "JPEG", quality=82)


def populate(at: datetime | None = None) -> dict:
    from shared.config import settings
    from shared.db import execute, fmt

    at = at or datetime.now()
    T = lambda **kw: fmt(at - timedelta(**kw))  # noqa: E731
    lat0, lon0 = settings.demo_center
    media = settings.media_dir

    objects = [
        ("Торговый центр «Меридиан»", "ул. Абая, 52", "ТОО «Меридиан Девелопмент»", "Сергей Ким, +7 701 555 12 34", 0.004, 0.006, 300, 120),
        ("Склад «Восток-Логистик»", "Северное кольцо, 9/2", "ТОО «Восток-Логистик»", "Айгерим Сейтказы, +7 702 111 22 33", -0.012, 0.018, 400, 90),
        ("Бизнес-центр «Горизонт»", "пр. Достык, 105", "АО «Горизонт Пропертиз»", "Дмитрий Орлов, +7 705 700 70 70", 0.015, -0.010, 250, 60),
        ("Автостоянка №3", "ул. Сатпаева, 30а", "ИП Бекова А. С.", "+7 777 300 30 30", -0.006, -0.016, 200, 120),
        ("Детский сад «Солнышко»", "мкр. Орбита-2, 14", "ГККП «Ясли-сад №5»", "", 0.020, 0.025, 200, 120),
    ]
    obj_ids = []
    for i, (name, addr, client, contact, dlat, dlon, radius, interval) in enumerate(objects):
        obj_ids.append(execute(
            "INSERT INTO objects (name, address, client_name, client_contact, lat, lon, radius_m,"
            " round_interval_min, active) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (name, addr, client, contact, lat0 + dlat, lon0 + dlon, radius, interval, 0 if i == 4 else 1),
        ))
    cp_names = [
        ["Главный вход", "Парковка P1", "Погрузочная зона", "Крыша, выход", "Серверная"],
        ["Ворота КПП", "Склад А, рампа", "Склад Б, торец", "Периметр, северный угол"],
        ["Ресепшн", "Паркинг −1", "Пожарная лестница"],
        ["Шлагбаум", "Дальний ряд"],
        ["Калитка"],
    ]
    cps: dict[int, list[int]] = {}
    for oid, names, (_, _, _, _, dlat, dlon, _, _) in zip(obj_ids, cp_names, objects):
        cps[oid] = []
        for n, name in enumerate(names):
            cps[oid].append(execute(
                "INSERT INTO checkpoints (object_id, name, code, lat, lon, sort_order) VALUES (?, ?, ?, ?, ?, ?)",
                (oid, name, f"t{oid:02d}{n:02d}{os.urandom(2).hex()}", lat0 + dlat + 0.0004 * (n - 1),
                 lon0 + dlon + 0.0005 * (n % 3 - 1), (n + 1) * 10),
            ))
    execute("UPDATE checkpoints SET active = 0 WHERE id = ?", (cps[obj_ids[0]][-1],))  # одна точка выключена

    today = at.date()
    guards = [
        ("Ахметов Ерлан Серикович", "+7 701 100 10 01", "senior", obj_ids[0], 1001, "erlan_a", today + timedelta(days=400)),
        ("Петренко Виктор Иванович", "+7 702 200 20 02", "guard", obj_ids[1], 1002, "petrenko_v", today + timedelta(days=12)),
        ("Жумабаев Нурлан Канатович", "+7 705 300 30 03", "guard", obj_ids[2], 1003, None, today - timedelta(days=5)),
        ("Ли Константин Олегович", "+7 707 400 40 04", "guard", obj_ids[0], 1004, "k_li", today + timedelta(days=200)),
        ("Сидорова Марина Павловна", "+7 708 500 50 05", "guard", None, None, None, None),
        ("Ким Артур Владимирович", "+7 700 600 60 06", "guard", obj_ids[3], None, None, today + timedelta(days=90)),
    ]
    g_ids = []
    for n, (name, phone, role, oid, tg, tgu, lic) in enumerate(guards):
        g_ids.append(execute(
            "INSERT INTO guards (full_name, phone, role, object_id, invite_code, tg_user_id, tg_username,"
            " license_until, active) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (name, phone, role, oid, f"inv{n}{os.urandom(3).hex()}", tg, tgu,
             lic.isoformat() if lic else None, 0 if n == 5 else 1),
        ))

    def selfie(name: str, color) -> str:
        rel = f"selfies/{name}.jpg"
        _img(media / rel, color, name)
        return rel

    def shift(gid, oid, started, ended=None, dist=35.0, note=None, photo=None):
        o = objects[obj_ids.index(oid)]
        return execute(
            "INSERT INTO shifts (guard_id, object_id, started_at, ended_at, start_lat, start_lon, start_distance_m,"
            " start_selfie, end_lat, end_lon, end_note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (gid, oid, started, ended, lat0 + o[4] + 0.0002, lon0 + o[5], dist, photo,
             (lat0 + o[4]) if ended else None, (lon0 + o[5]) if ended else None, note),
        )

    def scan(sid, gid, cp_id, when, verified=1, dist=18.0):
        execute(
            "INSERT INTO checkpoint_scans (shift_id, guard_id, checkpoint_id, scanned_at, lat, lon, distance_m, verified)"
            " SELECT ?, ?, id, ?, lat + 0.00005, lon, ?, ? FROM checkpoints WHERE id = ?",
            (sid, gid, when, dist, verified, cp_id),
        )

    # --- открытые смены ---
    s_green = shift(g_ids[0], obj_ids[0], T(hours=5), photo=selfie("s_green", (70, 110, 160)))
    for k, cp in enumerate(cps[obj_ids[0]][:4]):
        scan(s_green, g_ids[0], cp, T(hours=3, minutes=50 - k * 3))
        scan(s_green, g_ids[0], cp, T(minutes=40 - k * 4), verified=0 if k == 2 else 1, dist=160 if k == 2 else 12)
    s_yellow = shift(g_ids[1], obj_ids[1], T(hours=4), dist=520.0, photo=selfie("s_yellow", (120, 90, 60)))
    scan(s_yellow, g_ids[1], cps[obj_ids[1]][0], T(hours=3, minutes=10))
    s_red = shift(g_ids[2], obj_ids[2], T(hours=2), photo=selfie("s_red", (90, 120, 90)))
    scan(s_red, g_ids[2], cps[obj_ids[2]][0], T(minutes=30))
    execute("INSERT INTO awake_checks (shift_id, guard_id, sent_at, deadline_at, status) VALUES (?, ?, ?, ?, 'missed')",
            (s_red, g_ids[2], T(minutes=25), T(minutes=20)))
    execute("INSERT INTO awake_checks (shift_id, guard_id, sent_at, deadline_at, answered_at, status)"
            " VALUES (?, ?, ?, ?, ?, 'ok')", (s_red, g_ids[2], T(minutes=100), T(minutes=95), T(minutes=98)))

    # --- закрытые смены за неделю ---
    closed = []
    for day in range(1, 7):
        for gi, oi in ((0, 0), (3, 0), (1, 1), (2, 2)):
            if (day + gi) % 3 == 0:
                continue
            start = at - timedelta(days=day, hours=12 if gi == 3 else 0) - timedelta(hours=(gi * 2) % 5)
            sid = shift(g_ids[gi], obj_ids[oi], fmt(start), fmt(start + timedelta(hours=12)),
                        dist=40.0 + 30 * gi if day != 3 else 780.0, note="Без происшествий" if day % 2 else None)
            closed.append(sid)
            for r in range(0, 12, 2):
                for k, cp in enumerate(cps[obj_ids[oi]][:3]):
                    scan(sid, g_ids[gi], cp, fmt(start + timedelta(hours=r, minutes=10 + k * 4)),
                         verified=0 if (r + k + day) % 7 == 0 else 1)
            execute("INSERT INTO awake_checks (shift_id, guard_id, sent_at, deadline_at, answered_at, status)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (sid, g_ids[gi], fmt(start + timedelta(hours=8)), fmt(start + timedelta(hours=8, minutes=5)),
                     None if day == 2 else fmt(start + timedelta(hours=8, minutes=2)),
                     "missed" if day == 2 else "ok"))

    # --- происшествия ---
    _img(media / "incidents/sos_photo.jpg", (150, 60, 50), "SOS")
    _img(media / "incidents/damage.jpg", (60, 60, 70), "damage")
    i_sos = execute(
        "INSERT INTO incidents (shift_id, guard_id, object_id, created_at, kind, text, media_path, media_type, lat, lon, status)"
        " VALUES (?, ?, ?, ?, 'sos', ?, 'incidents/sos_photo.jpg', 'photo', ?, ?, 'new')",
        (s_red, g_ids[2], obj_ids[2], T(minutes=15), "Посторонний пытается пройти на паркинг, ведёт себя агрессивно",
         lat0 + objects[2][4], lon0 + objects[2][5]),
    )
    i_dmg = execute(
        "INSERT INTO incidents (shift_id, guard_id, object_id, created_at, kind, text, media_path, media_type, lat, lon, status)"
        " VALUES (?, ?, ?, ?, 'damage', ?, 'incidents/damage.jpg', 'photo', ?, ?, 'in_work')",
        (closed[0], g_ids[0], obj_ids[0], T(days=1, hours=3), "Разбито стекло двери у погрузочной зоны",
         lat0 + objects[0][4], lon0 + objects[0][5]),
    )
    execute(
        "INSERT INTO incidents (shift_id, guard_id, object_id, created_at, kind, text, media_path, media_type, status,"
        " resolved_at, resolution) VALUES (?, ?, ?, ?, 'tech', ?, 'incidents/voice_note.ogg', 'voice', 'closed', ?, ?)",
        (closed[2], g_ids[1], obj_ids[1], T(days=2, hours=5), "Не работает освещение на рампе",
         T(days=2, hours=1), "Вызвали электрика, лампы заменены"),
    )
    execute(
        "INSERT INTO incidents (guard_id, object_id, created_at, kind, text, status) VALUES (?, ?, ?, 'intruder', ?, 'new')",
        (g_ids[3], obj_ids[0], T(days=4), "Подростки на крыше, ушли после замечания"),
    )

    # --- тревоги ---
    from shared.alerts import add_alert  # пишет created_at = сейчас; ниже сдвигаем время

    def alert(kind, text, minutes_ago, seen=0, **kw):
        aid = add_alert(kind, text, **kw)
        execute("UPDATE alerts SET created_at = ?, seen = ? WHERE id = ?", (T(minutes=minutes_ago), seen, aid))
        return aid

    alert("shift_started", "Ахметов Е. С. заступил на смену: ТЦ «Меридиан»", 300, seen=1,
          object_id=obj_ids[0], guard_id=g_ids[0], shift_id=s_green)
    alert("far_from_object", "Петренко В. И. заступил в 520 м от объекта «Восток-Логистик»", 240,
          object_id=obj_ids[1], guard_id=g_ids[1], shift_id=s_yellow)
    alert("round_missed", "Склад «Восток-Логистик»: обход просрочен на 1 ч 10 мин", 20,
          object_id=obj_ids[1], guard_id=g_ids[1], shift_id=s_yellow)
    alert("awake_missed", "Жумабаев Н. К. не ответил на проверку «Вы на посту?»", 20,
          object_id=obj_ids[2], guard_id=g_ids[2], shift_id=s_red)
    alert("sos", "SOS! Посторонний на паркинге БЦ «Горизонт»", 15,
          object_id=obj_ids[2], guard_id=g_ids[2], shift_id=s_red, ref_id=i_sos)
    alert("incident", "Повреждение: разбито стекло двери", 60 * 27, seen=1,
          object_id=obj_ids[0], guard_id=g_ids[0], ref_id=i_dmg)
    alert("license_expiring", "У Петренко В. И. удостоверение истекает через 12 дней", 60 * 9,
          guard_id=g_ids[1])
    return {"objects": obj_ids, "guards": g_ids, "shifts": {"green": s_green, "yellow": s_yellow, "red": s_red},
            "closed": closed, "incidents": {"sos": i_sos, "damage": i_dmg}, "checkpoints": cps}


if __name__ == "__main__":
    if not os.environ.get("DB_PATH"):
        sys.exit("Задайте DB_PATH (временный файл), чтобы не перезаписать рабочую базу.")
    from shared.config import settings
    from shared.db import init_db

    if settings.db_path.exists():
        sys.exit(f"Файл {settings.db_path} уже есть — укажите новый путь в DB_PATH.")
    init_db()
    info = populate()
    print(f"Готово: {settings.db_path}  объектов {len(info['objects'])}, охранников {len(info['guards'])}")
