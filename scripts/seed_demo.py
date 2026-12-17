"""Генератор демо-данных для «Контроля охраны».

Запуск из корня проекта:

    .\\.venv\\Scripts\\python.exe -m scripts.seed_demo [--days 30]

Что делает:
  * вызывает shared.db.init_db() и очищает все таблицы через DELETE (файл БД не удаляется:
    на Windows его может держать открытым веб-панель), удаляет только свои картинки
    media/selfies/demo_* и media/incidents/demo_*;
  * создаёт 4 объекта с точками обхода, 10 охранников и историю за --days дней:
    смены, отметки точек, проверки бодрствования, происшествия и ленту тревог;
  * готовит «текущий момент» для дашборда:
      A (ТЦ)    — смена идёт, обход в норме                          — зелёный;
      B (склад) — смена идёт, обход просрочен, тревога round_missed  — жёлтый;
      C (БЦ)    — смена идёт, непросмотренная тревога awake_missed   — красный;
      D (ЖК)    — открытой смены нет, последняя смена закрыта недавно — серый.

Скрипт идемпотентен: каждый запуск полностью пересоздаёт данные. Случайность фиксирована
(random.seed(42)), все времена отсчитываются от datetime.now().
"""
from __future__ import annotations

import argparse
import math
import random
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from PIL import Image, ImageDraw, ImageFont

from shared.alerts import SEVERITY
from shared.config import settings
from shared.db import distance_m, fmt, get_conn, init_db, new_code

# ======================================================================
# Справочники (всё вымышленное)
# ======================================================================

OBJECTS = [
    {
        "key": "A",
        "name": "ТЦ «Северный бульвар»",
        "address": "пр. Звёздный, 18",
        "client_name": "АО «Северный бульвар Девелопмент»",
        "client_contact": "Нуртазина Динара Асхатовна, управляющая, +7 700 000 01 01",
        "radius_m": 300,
        "interval": 120,
        "checkpoints": [
            "Главный вход",
            "Служебный вход, зона разгрузки",
            "Парковка, уровень -1",
            "Фуд-корт, 3 этаж",
            "Пожарная лестница, северное крыло",
            "Выход на кровлю",
        ],
    },
    {
        "key": "B",
        "name": "Складской комплекс «Восточный»",
        "address": "ул. Складская, 7/2",
        "client_name": "АО «Восточный логистический терминал»",
        "client_contact": "Ершов Константин Ильич, начальник склада, +7 700 000 01 02",
        "radius_m": 400,
        "interval": 60,
        "checkpoints": [
            "КПП, въезд грузового транспорта",
            "Погрузочная рампа",
            "Ворота склада №2",
            "Периметр, северо-восточный угол",
            "Площадка контейнеров",
            "Котельная",
        ],
    },
    {
        "key": "C",
        "name": "Бизнес-центр «Тополь»",
        "address": "ул. Кленовая, 24",
        "client_name": "АО «Тополь Недвижимость»",
        "client_contact": "Бекмуханов Тимур Ерланович, управляющий, +7 700 000 01 03",
        "radius_m": 200,
        "interval": 90,
        "checkpoints": [
            "Ресепшен, главный вход",
            "Парковка, уровень -1",
            "Серверная, 4 этаж",
            "Электрощитовая",
            "Пожарный выход, тыльная сторона",
        ],
    },
    {
        "key": "D",
        "name": "ЖК «Зелёная долина»",
        "address": "мкр. Зелёная долина, 3",
        "client_name": "АО «Зелёная долина Сервис»",
        "client_contact": "Ковалёва Марина Юрьевна, управляющая КСК, +7 700 000 01 04",
        "radius_m": 250,
        "interval": 180,
        "checkpoints": [
            "КПП, въезд во двор",
            "Детская площадка",
            "Подземный паркинг",
            "Калитка №2",
            "Мусорная площадка",
        ],
    },
]

# ФИО, транслит для tg_username, роль, основной объект, смена (day/night/None = ещё не работает),
# «слабый» охранник, удостоверение (None = через 6–24 месяца, число = через N дней от сегодня)
GUARDS = [
    ("Бектасов Нурлан Серикович", "bektasov", "senior", "A", "day", False, None),
    ("Смирнов Алексей Викторович", "smirnov", "guard", "A", "night", False, 12),
    ("Жумабаев Ерлан Каиратович", "zhumabaev", "guard", "B", "day", False, None),
    ("Кузнецов Дмитрий Олегович", "kuznetsov", "guard", "B", "night", True, None),
    ("Сейткалиев Арман Болатович", "seitkaliev", "senior", "C", "day", False, None),
    ("Петренко Игорь Николаевич", "petrenko", "guard", "C", "night", False, 25),
    ("Оспанов Данияр Маратович", "ospanov", "guard", "D", "day", False, -9),
    ("Волков Сергей Андреевич", "volkov", "guard", "D", "night", True, None),
    ("Абдрахманова Айгерим Тимуровна", "abdrakhmanova", "guard", "A", None, False, None),
    ("Морозов Павел Евгеньевич", "morozov", "guard", "C", None, False, None),
]

# Происшествия: объект, тип, когда (day/night/any/now), статус, есть ли фото, текст, резолюция
INCIDENTS = [
    ("A", "fire", "day", "closed", True,
     "Сработала пожарная сигнализация на 2 этаже — ложное срабатывание, пыль от ремонта "
     "в бутике 214. Эвакуация не потребовалась.",
     "Инженер ТЦ проверил и сбросил датчик. Подрядчику выдано предписание закрывать "
     "датчики на время работ."),
    ("A", "theft", "day", "closed", False,
     "Посетитель пытался вынести наушники из магазина электроники без оплаты, сработали "
     "антикражные ворота. Задержан до приезда полиции.",
     "Наряд полиции составил протокол, товар возвращён магазину."),
    ("A", "sos", "day", "closed", False,
     "SOS: у главного входа группа нетрезвых посетителей ведёт себя агрессивно, угрожают "
     "охраннику.",
     "ГБР прибыла через 7 минут, нарушители выведены с территории, пострадавших нет. "
     "Запись камер передана руководству ТЦ."),
    ("A", "other", "day", "closed", True,
     "У фуд-корта найден рюкзак без присмотра. Зона огорожена, по громкой связи объявлено "
     "о находке.",
     "Владелец нашёлся через 15 минут, рюкзак возвращён под расписку. Ложная тревога."),
    ("B", "damage", "any", "in_work", True,
     "Повреждён шлагбаум на въезде грузовиком, водитель установлен, госномер записан "
     "в журнал. Шлагбаум пока открывается вручную.",
     None),
    ("B", "intruder", "night", "closed", False,
     "Двое посторонних пытались перелезть через забор со стороны железнодорожных путей. "
     "После окрика и включения прожектора убежали.",
     "Сообщено в полицию. Клиенту рекомендовано поставить камеру и дополнительное "
     "освещение на этом участке."),
    ("B", "tech", "night", "closed", False,
     "Погасло освещение периметра у секций 3–5. Обход продолжаю с фонарём.",
     "Дежурный электрик заменил автомат в щитовой, освещение восстановлено."),
    ("B", "other", "day", "closed", False,
     "Номер пломбы на контейнере не совпал с накладной при выезде. Машина задержана "
     "до проверки.",
     "Проверено с кладовщиком: ошибка в накладной, пломба целая. Машина выпущена."),
    ("C", "conflict", "day", "closed", False,
     "Курьер требовал пропустить его к арендатору без пропуска и выражался нецензурно "
     "на ресепшене. Вызван старший смены.",
     "Курьер покинул здание. Арендатору направлено напоминание о правилах заказа пропусков."),
    ("C", "tech", "night", "closed", True,
     "Сработал датчик протечки в серверной на 4 этаже: на полу вода из дренажа кондиционера.",
     "Дежурный инженер перекрыл дренаж и убрал воду, оборудование не пострадало."),
    ("C", "intruder", "now", "new", False,
     "Посторонний без пропуска прошёл за сотрудником через турникет и поднялся на 6 этаж. "
     "Остановлен на лестнице и выведен из здания. Прошу проверить запись камер у турникетов.",
     None),
    ("C", "damage", "night", "closed", True,
     "Разбито стекло входной двери со стороны парковки. Следов проникновения в здание нет.",
     "Стекло заменено на следующий день. Запись камер передана в полицию."),
    ("D", "tech", "any", "in_work", False,
     "Не работает домофон и электрозамок калитки №2 — калитка не закрывается, во двор "
     "проходят посторонние.",
     None),
    ("D", "conflict", "night", "closed", False,
     "Жильцы 3-го подъезда жалуются на громкую музыку в квартире 87 поздно вечером. "
     "Проведена беседа с хозяином квартиры.",
     "Шум прекращён. Информация передана участковому и в управляющую компанию."),
    ("D", "fire", "night", "closed", True,
     "Задымление в мусорокамере 2-го подъезда. Возгорание потушено огнетушителем "
     "до приезда пожарных.",
     "Пожарный расчёт осмотрел мусорокамеру, угрозы нет. Управляющая компания заменит "
     "дверцу мусоропровода."),
]

KIND_LABEL = {
    "sos": "SOS",
    "intruder": "Посторонний на объекте",
    "theft": "Кража",
    "damage": "Повреждение имущества",
    "fire": "Пожар / задымление",
    "conflict": "Конфликт",
    "tech": "Техническая неисправность",
    "other": "Прочее",
}

KIND_COLOR = {
    "sos": (235, 70, 70),
    "intruder": (240, 190, 60),
    "theft": (200, 130, 235),
    "damage": (100, 175, 245),
    "fire": (245, 135, 45),
    "conflict": (240, 105, 150),
    "tech": (80, 200, 170),
    "other": (185, 190, 200),
}

END_NOTES = [
    "Смену сдал, замечаний нет.",
    "Ключи от КПП и рация переданы сменщику.",
    "Не горит фонарь у ворот №2, передано инженеру.",
    "Шлагбаум на въезде заедает, сообщил в службу эксплуатации.",
    "Журнал посетителей заполнен, передан старшему смены.",
    "Камера №4 периодически теряет сигнал.",
    "Обход выполнен полностью, посторонних не было.",
]

SELFIE_COLORS = [
    (52, 101, 164), (46, 139, 87), (176, 82, 52), (123, 82, 171), (0, 128, 128),
    (184, 134, 11), (170, 60, 90), (70, 110, 70), (90, 90, 160), (150, 100, 50),
]

TABLES_DELETE_ORDER = ("incident_events", "dispatch_outbox", "alerts", "awake_checks", "incidents",
                       "checkpoint_scans", "shifts", "checkpoints", "guards", "objects", "fsm_state")

QUIET_HOURS = 26          # в последние сутки (с запасом) никаких аномалий, кроме сценария A/B/C/D
SHIFT_ALERT_HOURS = 48    # shift_started / shift_ended только за последние 2 суток
SEEN_HOURS = 24           # тревоги старше суток просмотрены


# ======================================================================
# Модель
# ======================================================================

@dataclass(eq=False)
class Obj:
    id: int
    key: str
    name: str
    address: str
    client_name: str
    client_contact: str
    lat: float
    lon: float
    radius_m: int
    interval: int
    created_at: datetime
    cps: list = field(default_factory=list)
    guards: dict = field(default_factory=dict)   # 'day' / 'night' -> Guard
    shifts: list = field(default_factory=list)


@dataclass(eq=False)
class Cp:
    id: int
    obj: Obj
    name: str
    code: str
    lat: float
    lon: float
    sort_order: int


@dataclass(eq=False)
class Guard:
    id: int
    full_name: str
    translit: str
    phone: str
    role: str
    obj: Obj
    slot: str | None
    weak: bool
    license_until: date
    created_at: datetime
    invite_code: str = ""
    tg_user_id: int | None = None
    tg_username: str | None = None

    @property
    def initials(self) -> str:
        last, first = self.full_name.split()[:2]
        return first[0] + last[0]

    @property
    def short(self) -> str:
        last, first, middle = self.full_name.split()
        return f"{last} {first[0]}. {middle[0]}."


@dataclass(eq=False)
class Shift:
    guard: Guard
    obj: Obj
    kind: str            # day | night
    slot: datetime       # плановое начало (08:00 / 20:00)
    started_at: datetime
    ended_at: datetime | None = None
    start_lat: float | None = None
    start_lon: float | None = None
    start_distance: float | None = None
    end_lat: float | None = None
    end_lon: float | None = None
    end_note: str | None = None
    quiet: bool = False
    id: int | None = None

    @property
    def selfie(self) -> str:
        return f"selfies/demo_{self.guard.id}.jpg"


@dataclass(eq=False)
class Scan:
    shift: Shift
    cp: Cp
    at: datetime
    lat: float | None
    lon: float | None
    dist: float | None
    verified: int
    id: int | None = None


@dataclass(eq=False)
class Check:
    shift: Shift
    sent_at: datetime
    deadline_at: datetime
    answered_at: datetime | None
    status: str
    tg_message_id: int
    id: int | None = None


@dataclass(eq=False)
class Incident:
    shift: Shift
    created_at: datetime
    kind: str
    text: str
    photo: bool
    lat: float
    lon: float
    status: str
    resolved_at: datetime | None
    resolution: str | None
    id: int | None = None

    @property
    def media_path(self) -> str | None:
        return f"incidents/demo_{self.id}.jpg" if self.photo else None


@dataclass(eq=False)
class Alert:
    created_at: datetime
    kind: str
    text: str
    obj: Obj | None = None
    guard: Guard | None = None
    shift: Shift | None = None
    ref: object | None = None      # Scan / Check / Incident (берётся .id)
    id: int | None = None


# ======================================================================
# Утилиты
# ======================================================================

def ts(dt: datetime | None) -> str | None:
    return fmt(dt) if dt else None


def sec(n: float) -> timedelta:
    return timedelta(seconds=int(n))


def rnd_time(a: datetime, b: datetime) -> datetime:
    """Случайный момент в [a, b] с точностью до секунды."""
    span = int((b - a).total_seconds())
    return a + sec(random.randint(0, span)) if span > 0 else a


def jitter(minutes: float) -> timedelta:
    return sec(random.randint(int(-minutes * 60), int(minutes * 60)))


def offset(lat: float, lon: float, dist: float, bearing: float | None = None) -> tuple[float, float]:
    """Точка в dist метрах от (lat, lon) по азимуту bearing (случайному, если не задан)."""
    b = math.radians(random.uniform(0, 360) if bearing is None else bearing)
    dlat = dist * math.cos(b) / 111_320
    dlon = dist * math.sin(b) / (111_320 * math.cos(math.radians(lat)))
    return round(lat + dlat, 6), round(lon + dlon, 6)


def current_slot(now: datetime) -> datetime:
    """Плановое начало текущей смены: последнее 08:00 или 20:00."""
    if now.hour >= 20:
        return now.replace(hour=20, minute=0, second=0)
    if now.hour >= 8:
        return now.replace(hour=8, minute=0, second=0)
    return (now - timedelta(days=1)).replace(hour=20, minute=0, second=0)


def hm(dt: datetime) -> str:
    return dt.strftime("%d.%m %H:%M")


# ======================================================================
# Генератор
# ======================================================================

class Demo:
    def __init__(self, days: int) -> None:
        self.days = days
        self.now = datetime.now().replace(microsecond=0)
        self.today = self.now.date()
        self.cur_slot = current_slot(self.now)
        self.hist_start = self.cur_slot - timedelta(hours=24 * days)
        self.quiet_from = self.now - timedelta(hours=QUIET_HOURS)
        self.grace = timedelta(minutes=settings.round_grace_min)
        self.timeout = timedelta(minutes=settings.awake_timeout_min)
        self.cp_ok_max = max(5.0, min(60.0, settings.checkpoint_radius_m * 0.9))

        self.objects: list[Obj] = []
        self.by_key: dict[str, Obj] = {}
        self.checkpoints: list[Cp] = []
        self.guards: list[Guard] = []
        self.shifts: list[Shift] = []
        self.scans: list[Scan] = []
        self.checks: list[Check] = []
        self.incidents: list[Incident] = []
        self.alerts: list[Alert] = []
        self.codes: set[str] = set()
        self.scenario: dict[str, str] = {}

    # ---------- общие помощники ----------

    def code(self) -> str:
        while True:
            c = new_code()
            if c not in self.codes:
                self.codes.add(c)
                return c

    def alert(self, at: datetime, kind: str, text: str, *, obj=None, guard=None,
              shift=None, ref=None) -> Alert:
        a = Alert(min(at, self.now), kind, text, obj, guard, shift, ref)
        self.alerts.append(a)
        return a

    # ---------- объекты, точки, охранники ----------

    def build_objects(self) -> None:
        clat, clon = settings.demo_center
        cp_id = 0
        for i, spec in enumerate(OBJECTS, 1):
            # объекты разнесены по сторонам света, 0.8–5 км от центра
            lat, lon = offset(clat, clon, random.uniform(800, 5000),
                              45 + (i - 1) * 90 + random.uniform(-25, 25))
            created = (self.hist_start - timedelta(days=random.randint(60, 400))).replace(
                hour=random.randint(9, 17), minute=random.randint(0, 59), second=random.randint(0, 59))
            o = Obj(i, spec["key"], spec["name"], spec["address"], spec["client_name"],
                    spec["client_contact"], lat, lon, spec["radius_m"], spec["interval"], created)
            for j, name in enumerate(spec["checkpoints"]):
                cp_id += 1
                plat, plon = offset(lat, lon, random.uniform(20, 150))
                cp = Cp(cp_id, o, name, self.code(), plat, plon, j)
                o.cps.append(cp)
                self.checkpoints.append(cp)
            self.objects.append(o)
            self.by_key[o.key] = o

    def build_guards(self) -> None:
        for i, (name, translit, role, okey, slot, weak, lic) in enumerate(GUARDS, 1):
            o = self.by_key[okey]
            if lic is None:
                license_until = self.today + timedelta(days=random.randint(183, 730))
            else:
                license_until = self.today + timedelta(days=lic)
            if slot:
                created = self.hist_start - timedelta(days=random.randint(20, 500))
            else:   # новички: приняты на днях, в Telegram ещё не привязаны
                created = self.now - timedelta(days=random.randint(1, 4))
            created = created.replace(hour=random.randint(9, 17), minute=random.randint(0, 59),
                                      second=random.randint(0, 59))
            g = Guard(i, name, translit, f"+7 700 000 00 {i:02d}", role, o, slot, weak,
                      license_until, created, invite_code=self.code())
            if slot:
                o.guards[slot] = g
            self.guards.append(g)

        # tg_user_id: NULL у тех, кто сейчас на открытой смене (живой бот не должен им писать)
        # и у двух «ещё не привязанных». У остальных — фейковые id 100000001+.
        open_kind = "day" if self.cur_slot.hour == 8 else "night"
        on_duty = {self.by_key[k].guards[open_kind] for k in "ABC"}
        for g in self.guards:
            if g.slot and g not in on_duty:
                g.tg_user_id = 100_000_000 + g.id
                g.tg_username = f"demo_{g.translit}"

    # ---------- смены ----------

    def build_shifts(self) -> None:
        elapsed = self.now - self.cur_slot
        d_has_current = elapsed >= timedelta(minutes=150)
        for o in self.objects:
            slots = [self.cur_slot - timedelta(hours=12 * k) for k in range(2 * self.days, 0, -1)]
            if o.key in "ABC" or (o.key == "D" and d_has_current):
                slots.append(self.cur_slot)
            for slot in slots:
                kind = "day" if slot.hour == 8 else "night"
                start = slot + jitter(20)
                if slot == self.cur_slot:
                    start = min(start, self.now - timedelta(minutes=2))
                    if o.key == "C":
                        # на C в текущей смене нужна пропущенная проверка ~20 минут назад:
                        # если смена только началась, охранник пришёл раньше (в пределах −20 мин)
                        want = self.now - timedelta(minutes=21) - self.timeout
                        start = max(slot - timedelta(minutes=20), min(start, want))
                sh = Shift(o.guards[kind], o, kind, slot, start)
                sh.start_lat, sh.start_lon = offset(o.lat, o.lon, random.uniform(5, 80))
                sh.start_distance = round(distance_m(o.lat, o.lon, sh.start_lat, sh.start_lon), 1)
                o.shifts.append(sh)

            # конец смены = приход сменщика + 3–15 минут на передачу
            for a, b in zip(o.shifts, o.shifts[1:]):
                a.ended_at = min(b.started_at + sec(random.randint(180, 900)), self.now - sec(30))
            last = o.shifts[-1]
            if o.key in "ABC":
                last.ended_at = None
            elif d_has_current:
                last.ended_at = self.now - sec(random.randint(30 * 60, 60 * 60))
                last.end_note = ("Смена сдана досрочно по согласованию со старшим смены "
                                 "(семейные обстоятельства). Замена ещё не прибыла.")
            else:
                last.ended_at = min(self.cur_slot + sec(random.randint(-300, 900)),
                                    self.now - sec(random.randint(180, 480)))
                last.end_note = "Сменщик не прибыл к началу смены, старший смены уведомлён."

            for sh in o.shifts:
                if sh.ended_at:
                    sh.end_lat, sh.end_lon = offset(o.lat, o.lon, random.uniform(5, 80))
                    if sh.end_note is None and random.random() < 0.15:
                        sh.end_note = random.choice(END_NOTES)
                sh.quiet = sh.ended_at is None or sh.ended_at > self.quiet_from
            self.shifts.extend(o.shifts)

        # 3–4 заступления дальше радиуса объекта
        pool = [sh for sh in self.shifts if not sh.quiet]
        for sh in random.sample(pool, min(len(pool), 4 if self.days >= 14 else 3)):
            o = sh.obj
            sh.start_lat, sh.start_lon = offset(o.lat, o.lon, o.radius_m + random.uniform(80, 900))
            sh.start_distance = round(distance_m(o.lat, o.lon, sh.start_lat, sh.start_lon), 1)
            self.alert(sh.started_at + sec(random.randint(3, 20)), "far_from_object",
                       f"{sh.guard.full_name} заступил на смену в {sh.start_distance:.0f} м "
                       f"от объекта {o.name} (допустимо {o.radius_m} м).",
                       obj=o, guard=sh.guard, shift=sh)

        # заступил / сдал смену — только за последние 2 суток
        border = self.now - timedelta(hours=SHIFT_ALERT_HOURS)
        for sh in self.shifts:
            if sh.started_at >= border:
                self.alert(sh.started_at + sec(random.randint(2, 15)), "shift_started",
                           f"{sh.guard.full_name} заступил на смену — {sh.obj.name}, "
                           f"{sh.start_distance:.0f} м от объекта.",
                           obj=sh.obj, guard=sh.guard, shift=sh)
            if sh.ended_at and sh.ended_at >= border:
                note = f" Примечание: {sh.end_note}" if sh.end_note else ""
                self.alert(sh.ended_at + sec(random.randint(2, 15)), "shift_ended",
                           f"{sh.guard.full_name} сдал смену — {sh.obj.name}.{note}",
                           obj=sh.obj, guard=sh.guard, shift=sh)

    # ---------- отметки точек ----------

    def add_scan(self, sh: Shift, cp: Cp, at: datetime) -> None:
        if not sh.quiet and random.random() < 0.03:     # без геолокации
            self.scans.append(Scan(sh, cp, at, None, None, None, 0))
            return
        lat, lon = offset(cp.lat, cp.lon, random.uniform(2, self.cp_ok_max))
        dist = round(distance_m(cp.lat, cp.lon, lat, lon), 1)
        self.scans.append(Scan(sh, cp, at, lat, lon, dist, int(dist <= settings.checkpoint_radius_m)))

    def gen_scans(self, sh: Shift, until: datetime, force_last: bool) -> None:
        """Обходы смены: окна по round_interval_min от фактического начала до until.

        force_last: в окне, где лежит until, идёт обход, последняя отметка ровно в until.
        """
        o = sh.obj
        interval = timedelta(minutes=o.interval)
        p = 0.70 if sh.guard.weak else 0.93
        k = 0
        while True:
            ws = sh.started_at + k * interval
            k += 1
            if ws >= until:
                break
            we = min(ws + interval, until)
            span = int((we - ws).total_seconds())
            last = ws + interval >= until

            if force_last and last:
                # обход идёт прямо сейчас: сколько точек успел пройти к until
                chosen = o.cps[:min(len(o.cps), 1 + span // 150)]
                steps = [random.randint(60, 150) for _ in chosen[1:]]
                t = we - sec(sum(steps))
            else:
                if span < 20 * 60:          # хвост смены перед передачей — без обхода
                    continue
                chosen = [cp for cp in o.cps if random.random() < p]
                if not chosen and sh.quiet:
                    chosen = [random.choice(o.cps)]
                if not chosen:              # целиком пропущенный обход
                    at = ws + interval + self.grace
                    if at < (sh.ended_at or self.now):
                        self.alert(at, "round_missed",
                                   f"Пропущен обход — {o.name}: нет отметок точек больше "
                                   f"{o.interval + settings.round_grace_min} мин. "
                                   f"Охранник {sh.guard.full_name}.",
                                   obj=o, guard=sh.guard, shift=sh)
                    continue
                steps = [random.randint(60, 240) for _ in chosen[1:]]
                if sum(steps) > span - 120:
                    scale = (span - 120) / sum(steps)
                    steps = [max(10, int(s * scale)) for s in steps]
                t = ws + sec(random.randint(0, max(0, span - sum(steps) - 60)))

            times = [t]
            for s in steps:
                t += sec(s)
                times.append(t)
            for cp, at in zip(chosen, times):
                self.add_scan(sh, cp, at)

    def build_scans(self) -> None:
        # последняя отметка на открытых объектах: A — 10–30 мин назад, B — 3+ часа, C — в норме
        cuts = {
            "A": self.now - sec(random.randint(10 * 60, 30 * 60)),
            "B": self.now - sec(random.randint(185 * 60, 215 * 60)),
            "C": self.now - sec(random.randint(5 * 60, 40 * 60)),
        }
        self.last_scan_target = cuts
        for o in self.objects:
            cut = cuts.get(o.key)
            special: dict[Shift, tuple[datetime, bool]] = {}
            if cut is not None:
                cur, prev = o.shifts[-1], o.shifts[-2]
                if cut > cur.started_at + sec(60):
                    special[cur] = (cut, True)
                else:   # смена началась совсем недавно: последняя отметка — у предыдущей смены
                    special[cur] = (cur.started_at, False)
                    special[prev] = (min(cut, prev.ended_at - sec(60)), True)
            for sh in o.shifts:
                until, force = special.get(sh, (sh.ended_at - timedelta(minutes=5)
                                                if sh.ended_at else self.now, False))
                self.gen_scans(sh, until, force)

        # B: обход просрочен — тревога round_missed
        o = self.by_key["B"]
        last_b = max(s.at for s in self.scans if s.shift.obj is o)
        at = last_b + timedelta(minutes=o.interval) + self.grace
        sh = next((s for s in reversed(o.shifts) if s.started_at <= at), o.shifts[-1])
        self.alert(at, "round_missed",
                   f"Пропущен обход — {o.name}: последняя отметка в {last_b:%H:%M}, обход положен "
                   f"раз в {o.interval} мин. Охранник {sh.guard.full_name}.",
                   obj=o, guard=sh.guard, shift=sh)

        # единичные отметки дальше 100 м от точки
        pool = [s for s in self.scans if not s.shift.quiet and s.lat is not None]
        for s in random.sample(pool, min(len(pool), max(2, round(5 * self.days / 30)))):
            far = max(130.0, settings.checkpoint_radius_m + 30.0) + random.uniform(0, 300)
            s.lat, s.lon = offset(s.cp.lat, s.cp.lon, far)
            s.dist = round(distance_m(s.cp.lat, s.cp.lon, s.lat, s.lon), 1)
            s.verified = 0
            self.alert(s.at + sec(random.randint(1, 5)), "checkpoint_far",
                       f"Точка «{s.cp.name}» ({s.shift.obj.name}) отмечена в {s.dist:.0f} м "
                       f"от места установки. Охранник {s.shift.guard.full_name}.",
                       obj=s.shift.obj, guard=s.shift.guard, shift=s.shift, ref=s)

    # ---------- проверки бодрствования ----------

    def add_check(self, sh: Shift, sent: datetime, missed: bool) -> None:
        deadline = sent + self.timeout
        if missed:
            ch = Check(sh, sent, deadline, None, "missed", random.randint(10_000, 99_999))
            self.alert(deadline, "awake_missed",
                       f"{sh.guard.full_name} не ответил на проверку бодрствования "
                       f"(отправлена в {sent:%H:%M}) — {sh.obj.name}.",
                       obj=sh.obj, guard=sh.guard, shift=sh, ref=ch)
        else:
            limit = max(15, min(200, int(self.timeout.total_seconds()) - 5))
            answered = sent + sec(random.randint(10, limit))
            ch = Check(sh, sent, deadline, answered, "ok", random.randint(10_000, 99_999))
        self.checks.append(ch)

    def gen_checks(self, sh: Shift, limit: datetime) -> None:
        if sh.kind != "night":
            return
        h1, h2 = settings.awake_hours
        w0 = sh.slot.replace(hour=0, minute=0, second=0) + timedelta(hours=h1)
        if h1 < 12:
            w0 += timedelta(days=1)
        w1 = w0 + timedelta(hours=(h2 - h1) % 24 or 24)
        end = min(w1, sh.ended_at or limit, limit)
        p_miss = 0.0 if sh.quiet else (0.09 if sh.guard.weak else 0.025)
        t = max(w0, sh.started_at) + timedelta(minutes=random.randint(10, 90))
        while t + self.timeout <= end:
            self.add_check(sh, t, random.random() < p_miss)
            t += timedelta(minutes=random.randint(settings.awake_min_interval_min,
                                                  settings.awake_max_interval_min),
                           seconds=random.randint(0, 59))

    def build_checks(self) -> None:
        # C: непросмотренная тревога awake_missed 20 минут назад
        c_shift = self.by_key["C"].shifts[-1]
        # (если смена началась меньше 25 минут назад — проверка сразу после заступления)
        c_sent = max(self.now - timedelta(minutes=20) - self.timeout, c_shift.started_at + sec(30))
        for sh in self.shifts:
            if sh.ended_at is None:
                limit = c_sent - timedelta(minutes=60) if sh is c_shift else self.now - sec(60)
            else:
                limit = sh.ended_at
            self.gen_checks(sh, limit)
        self.add_check(c_shift, c_sent, missed=True)
        h1, h2 = settings.awake_hours
        in_window = (c_sent.hour >= h1 or c_sent.hour < h2) if h1 > h2 else (h1 <= c_sent.hour < h2)
        self.scenario["C_check"] = "по расписанию" if in_window else "ручная (/awake_now, вне ночного окна)"

    # ---------- происшествия ----------

    def build_incidents(self) -> None:
        used: set[Shift] = set()
        midnight = datetime.combine(self.today, datetime.min.time())
        for okey, kind, when, status, photo, text, resolution in INCIDENTS:
            o = self.by_key[okey]
            if status == "new":     # сегодня, текущая смена
                sh = o.shifts[-1]
                lo = max(sh.started_at + timedelta(minutes=20), midnight)
                hi = self.now - timedelta(minutes=15)
                t = rnd_time(lo, hi) if hi > lo else max(sh.started_at + sec(30), self.now - sec(180))
            else:
                pool = [s for s in o.shifts if not s.quiet]
                if status == "in_work":     # 1–3 суток назад
                    pool = [s for s in pool if s.started_at >= self.now - timedelta(hours=80)] or pool
                fit = [s for s in pool if when in ("any", s.kind)] or pool
                free = [s for s in fit if s not in used] or fit
                sh = random.choice(free)
                used.add(sh)
                t = rnd_time(sh.started_at + timedelta(minutes=30), sh.ended_at - timedelta(minutes=30))
            lat, lon = offset(o.lat, o.lon, random.uniform(10, 120))
            resolved_at = None
            if status == "closed":
                resolved_at = min(t + sec(random.randint(20 * 60, 30 * 3600)), self.now - timedelta(hours=1))
            inc = Incident(sh, t, kind, text, photo, lat, lon, status, resolved_at,
                           resolution if status == "closed" else None)
            self.incidents.append(inc)
            if kind == "sos":
                self.alert(t + sec(random.randint(1, 5)), "sos",
                           f"SOS! {sh.guard.full_name}, {o.name}: {text.removeprefix('SOS: ')}",
                           obj=o, guard=sh.guard, shift=sh, ref=inc)
            else:
                self.alert(t + sec(random.randint(3, 20)), "incident",
                           f"Происшествие «{KIND_LABEL[kind]}» — {o.name}. {text} "
                           f"Сообщил: {sh.guard.full_name}.",
                           obj=o, guard=sh.guard, shift=sh, ref=inc)

    # ---------- удостоверения ----------

    def build_license_alerts(self) -> None:
        for g in self.guards:
            if (g.license_until - self.today).days > 30:
                continue
            at = datetime.combine(g.license_until - timedelta(days=30), datetime.min.time())
            at = max(at, datetime.combine(self.hist_start.date() + timedelta(days=1), datetime.min.time()))
            at = at.replace(hour=settings.digest_hour, minute=random.randint(0, 5), second=random.randint(0, 59))
            at = min(at, self.now - timedelta(hours=1))
            left = (g.license_until - at.date()).days
            when = (f"истекает {g.license_until:%d.%m.%Y} — через {left} дн." if left >= 0
                    else f"истекло {g.license_until:%d.%m.%Y}.")
            self.alert(at, "license_expiring",
                       f"Удостоверение охранника {g.full_name} ({g.obj.name}) {when}",
                       obj=g.obj, guard=g)

    # ---------- сборка ----------

    def build(self) -> None:
        self.build_objects()
        self.build_guards()
        self.build_shifts()
        self.build_scans()
        self.build_checks()
        self.build_incidents()
        self.build_license_alerts()
        self.assign_ids()

    def assign_ids(self) -> None:
        for i, sh in enumerate(sorted(self.shifts, key=lambda s: (s.started_at, s.obj.id)), 1):
            sh.id = i
        self.scans.sort(key=lambda s: (s.at, s.shift.id, s.cp.sort_order))
        for i, s in enumerate(self.scans, 1):
            s.id = i
        self.checks.sort(key=lambda c: (c.sent_at, c.shift.id))
        for i, c in enumerate(self.checks, 1):
            c.id = i
        self.incidents.sort(key=lambda x: x.created_at)
        for i, x in enumerate(self.incidents, 1):
            x.id = i
        self.alerts.sort(key=lambda a: a.created_at)
        for i, a in enumerate(self.alerts, 1):
            a.id = i

    # ---------- картинки ----------

    def write_media(self) -> tuple[int, int]:
        selfies = settings.media_dir / "selfies"
        incidents = settings.media_dir / "incidents"
        for folder in (selfies, incidents):
            folder.mkdir(parents=True, exist_ok=True)
            for p in folder.glob("demo_*"):
                if p.is_file():
                    p.unlink()
        working = {sh.guard for sh in self.shifts}
        for g in self.guards:
            if g in working:
                draw_selfie(selfies / f"demo_{g.id}.jpg", g, SELFIE_COLORS[(g.id - 1) % len(SELFIE_COLORS)])
        photos = [x for x in self.incidents if x.photo]
        for x in photos:
            draw_incident(incidents / f"demo_{x.id}.jpg", x)
        return len(working), len(photos)

    # ---------- запись в БД ----------

    def write_db(self) -> None:
        seen_border = self.now - timedelta(hours=SEEN_HOURS)
        with get_conn() as c:
            for table in TABLES_DELETE_ORDER:
                c.execute(f"DELETE FROM {table}")
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'").fetchone():
                c.execute("DELETE FROM sqlite_sequence")

            c.executemany(
                "INSERT INTO objects (id, name, address, client_name, client_contact, lat, lon,"
                " radius_m, round_interval_min, active, created_at) VALUES (?,?,?,?,?,?,?,?,?,1,?)",
                [(o.id, o.name, o.address, o.client_name, o.client_contact, o.lat, o.lon,
                  o.radius_m, o.interval, ts(o.created_at)) for o in self.objects])
            c.executemany(
                "INSERT INTO checkpoints (id, object_id, name, code, lat, lon, sort_order, active)"
                " VALUES (?,?,?,?,?,?,?,1)",
                [(p.id, p.obj.id, p.name, p.code, p.lat, p.lon, p.sort_order) for p in self.checkpoints])
            c.executemany(
                "INSERT INTO guards (id, full_name, phone, role, object_id, invite_code, tg_user_id,"
                " tg_username, license_until, active, created_at) VALUES (?,?,?,?,?,?,?,?,?,1,?)",
                [(g.id, g.full_name, g.phone, g.role, g.obj.id, g.invite_code, g.tg_user_id,
                  g.tg_username, g.license_until.isoformat(), ts(g.created_at)) for g in self.guards])
            c.executemany(
                "INSERT INTO shifts (id, guard_id, object_id, started_at, ended_at, start_lat, start_lon,"
                " start_distance_m, start_selfie, end_lat, end_lon, end_note)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                [(s.id, s.guard.id, s.obj.id, ts(s.started_at), ts(s.ended_at), s.start_lat, s.start_lon,
                  s.start_distance, s.selfie, s.end_lat, s.end_lon, s.end_note)
                 for s in sorted(self.shifts, key=lambda s: s.id)])
            c.executemany(
                "INSERT INTO checkpoint_scans (id, shift_id, guard_id, checkpoint_id, scanned_at, lat, lon,"
                " distance_m, verified) VALUES (?,?,?,?,?,?,?,?,?)",
                [(s.id, s.shift.id, s.shift.guard.id, s.cp.id, ts(s.at), s.lat, s.lon, s.dist, s.verified)
                 for s in self.scans])
            c.executemany(
                "INSERT INTO awake_checks (id, shift_id, guard_id, sent_at, deadline_at, answered_at,"
                " status, tg_message_id) VALUES (?,?,?,?,?,?,?,?)",
                [(k.id, k.shift.id, k.shift.guard.id, ts(k.sent_at), ts(k.deadline_at), ts(k.answered_at),
                  k.status, k.tg_message_id) for k in self.checks])
            c.executemany(
                "INSERT INTO incidents (id, shift_id, guard_id, object_id, created_at, kind, text,"
                " media_path, media_type, lat, lon, status, resolved_at, resolution)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(x.id, x.shift.id, x.shift.guard.id, x.shift.obj.id, ts(x.created_at), x.kind, x.text,
                  x.media_path, "photo" if x.photo else None, x.lat, x.lon, x.status,
                  ts(x.resolved_at), x.resolution) for x in self.incidents])
            c.executemany(
                "INSERT INTO alerts (id, created_at, kind, severity, object_id, guard_id, shift_id,"
                " ref_id, text, seen) VALUES (?,?,?,?,?,?,?,?,?,?)",
                [(a.id, ts(a.created_at), a.kind, SEVERITY.get(a.kind, "info"),
                  a.obj.id if a.obj else None, a.guard.id if a.guard else None,
                  a.shift.id if a.shift else None, a.ref.id if a.ref is not None else None,
                  a.text, int(a.created_at < seen_border)) for a in self.alerts])

    # ---------- сводка ----------

    def print_summary(self, n_selfies: int, n_photos: int) -> None:
        with get_conn() as c:
            count = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES_DELETE_ORDER}
            open_shifts = c.execute("SELECT COUNT(*) FROM shifts WHERE ended_at IS NULL").fetchone()[0]
            unseen = c.execute("SELECT COUNT(*) FROM alerts WHERE seen = 0").fetchone()[0]
        ok = sum(1 for k in self.checks if k.status == "ok")
        kinds: dict[str, int] = {}
        for a in self.alerts:
            kinds[a.kind] = kinds.get(a.kind, 0) + 1
        statuses: dict[str, int] = {}
        for x in self.incidents:
            statuses[x.status] = statuses.get(x.status, 0) + 1

        print(f"Демо-данные готовы: {settings.db_path}")
        print(f"Сейчас {hm(self.now)}, история с {hm(self.hist_start)} ({self.days} дн.)")
        print(f"  объектов:      {count['objects']}")
        print(f"  точек обхода:  {count['checkpoints']}")
        print(f"  охранников:    {count['guards']}")
        print(f"  смен:          {count['shifts']} (открытых: {open_shifts})")
        print(f"  отметок точек: {count['checkpoint_scans']}")
        print(f"  проверок:      {count['awake_checks']} (ok: {ok}, missed: {len(self.checks) - ok})")
        print(f"  происшествий:  {count['incidents']} "
              f"({', '.join(f'{k}: {v}' for k, v in sorted(statuses.items()))})")
        print(f"  тревог:        {count['alerts']} (непросмотренных: {unseen})")
        print("    " + ", ".join(f"{k}: {v}" for k, v in sorted(kinds.items())))
        print(f"  картинок:      селфи {n_selfies}, фото происшествий {n_photos}")
        print("Текущий момент:")
        for o in self.objects:
            last = o.shifts[-1]
            scans = [s.at for s in self.scans if s.shift.obj is o]
            last_scan = f"последняя отметка {hm(max(scans))}" if scans else "отметок нет"
            if last.ended_at is None:
                state = f"смена идёт с {hm(last.started_at)}, {last.guard.full_name}"
            else:
                state = f"открытой смены нет, последняя закрыта {hm(last.ended_at)}"
            label = {"A": "зелёный", "B": "жёлтый", "C": "красный", "D": "серый"}[o.key]
            print(f"  {o.key} [{label}] {o.name}: {state}; {last_scan}")
        print(f"  проверка бодрствования на C: {self.scenario.get('C_check', '-')}")


# ======================================================================
# Картинки-заглушки (Pillow)
# ======================================================================

_FONTS: dict[tuple[int, bool], ImageFont.ImageFont] = {}


def _font(size: int, bold: bool = True):
    key = (size, bold)
    if key not in _FONTS:
        names = (("arialbd.ttf", "segoeuib.ttf", "calibrib.ttf", "DejaVuSans-Bold.ttf") if bold
                 else ("arial.ttf", "segoeui.ttf", "calibri.ttf", "DejaVuSans.ttf"))
        fnt = None
        for name in names:
            try:
                fnt = ImageFont.truetype(name, size)
                break
            except OSError:
                continue
        if fnt is None:
            try:
                fnt = ImageFont.load_default(size=size)
            except TypeError:
                fnt = ImageFont.load_default()
        _FONTS[key] = fnt
    return _FONTS[key]


def _fit(d: ImageDraw.ImageDraw, text: str, max_w: int, size: int, bold: bool = True):
    while size > 14:
        f = _font(size, bold)
        left, _, right, _ = d.textbbox((0, 0), text, font=f)
        if right - left <= max_w:
            return f
        size -= 2
    return _font(14, bold)


def _center(d: ImageDraw.ImageDraw, xy: tuple[float, float], text: str, fnt, fill) -> None:
    left, top, right, bottom = d.textbbox((0, 0), text, font=fnt)
    d.text((xy[0] - (left + right) / 2, xy[1] - (top + bottom) / 2), text, font=fnt, fill=fill)


def _mix(a: tuple[int, int, int], b: tuple[int, int, int], k: float) -> tuple[int, int, int]:
    return tuple(int(x + (y - x) * k) for x, y in zip(a, b))


def draw_selfie(path, g: Guard, color: tuple[int, int, int]) -> None:
    w, h = 480, 640
    img = Image.new("RGB", (w, h), color)
    d = ImageDraw.Draw(img)
    for y in range(h):      # лёгкий градиент сверху вниз
        d.line((0, y, w, y), fill=_mix(color, (0, 0, 0), 0.30 * y / h))
    light = _mix(color, (255, 255, 255), 0.35)
    dark = _mix(color, (0, 0, 0), 0.45)
    d.ellipse((50, 420, 430, 820), fill=light)        # плечи
    d.rectangle((200, 330, 280, 440), fill=light)     # шея
    d.ellipse((130, 140, 350, 360), fill=light)       # голова
    _center(d, (240, 252), g.initials, _font(104), dark)
    d.rectangle((0, 548, w, h), fill=(18, 18, 22))
    _center(d, (240, 578), "ДЕМО", _font(44), (255, 255, 255))
    _center(d, (240, 618), g.short, _fit(d, g.short, w - 40, 22, bold=False), (205, 205, 210))
    d.text((18, 16), "селфи при заступлении", font=_font(20, False), fill=(255, 255, 255))
    img.save(path, "JPEG", quality=88)


def draw_incident(path, x: Incident) -> None:
    w, h = 800, 600
    img = Image.new("RGB", (w, h), (24, 28, 36))
    d = ImageDraw.Draw(img)
    for i in range(-h, w + h, 46):    # фактура
        d.line((i, h, i + h, 0), fill=(31, 36, 46), width=14)
    accent = KIND_COLOR.get(x.kind, (200, 200, 200))
    d.rectangle((0, 0, w, 10), fill=accent)
    label = KIND_LABEL.get(x.kind, x.kind).upper()
    _center(d, (w / 2, 190), label, _fit(d, label, w - 80, 56), accent)
    _center(d, (w / 2, 315), "ДЕМО", _font(132), (236, 238, 242))
    name = x.shift.obj.name
    _center(d, (w / 2, 425), name, _fit(d, name, w - 80, 30, bold=False), (180, 186, 198))
    f = _font(24, False)
    d.text((32, h - 56), x.created_at.strftime("%d.%m.%Y %H:%M:%S"), font=f, fill=(240, 200, 90))
    tag = f"происшествие №{x.id}"
    left, _, right, _ = d.textbbox((0, 0), tag, font=f)
    d.text((w - 32 - (right - left), h - 56), tag, font=f, fill=(150, 156, 168))
    img.save(path, "JPEG", quality=85)


# ======================================================================

def main(argv: list[str] | None = None) -> None:
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser(description="Пересоздаёт демо-данные «Контроля охраны».")
    ap.add_argument("--days", type=int, default=30,
                    help="за сколько дней строить историю (по умолчанию 30, минимум 3)")
    args = ap.parse_args(argv)
    if args.days < 3:
        ap.error("--days должно быть не меньше 3")

    random.seed(42)
    init_db()
    demo = Demo(args.days)
    demo.build()
    n_selfies, n_photos = demo.write_media()
    demo.write_db()
    demo.print_summary(n_selfies, n_photos)


if __name__ == "__main__":
    main()
