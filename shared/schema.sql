-- Схема БД «Контроль охраны». SQLite, общий файл для бота и веб-панели.
-- Время везде: локальное, строка 'YYYY-MM-DD HH:MM:SS' (shared.db.now()).
-- Пути к медиа: относительно MEDIA_DIR, через '/', например 'selfies/20261217_ab12cd34.jpg'.

PRAGMA foreign_keys = ON;

-- Охраняемые объекты (у каждого объекта есть клиент)
CREATE TABLE IF NOT EXISTS objects (
    id                 INTEGER PRIMARY KEY,
    name               TEXT    NOT NULL,
    address            TEXT,
    client_name        TEXT,
    client_contact     TEXT,
    lat                REAL,
    lon                REAL,
    radius_m           INTEGER NOT NULL DEFAULT 300,  -- допустимое расстояние до объекта при заступлении
    round_interval_min INTEGER NOT NULL DEFAULT 120,  -- обход нужен не реже, чем раз в N минут
    active             INTEGER NOT NULL DEFAULT 1,
    created_at         TEXT    NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- Точки обхода. На точке висит QR-код или NFC-метка со ссылкой
-- https://t.me/<BOT_USERNAME>?start=cp_<code>
CREATE TABLE IF NOT EXISTS checkpoints (
    id         INTEGER PRIMARY KEY,
    object_id  INTEGER NOT NULL REFERENCES objects(id) ON DELETE CASCADE,
    name       TEXT    NOT NULL,
    code       TEXT    NOT NULL UNIQUE,
    lat        REAL,
    lon        REAL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    active     INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS ix_checkpoints_object ON checkpoints(object_id, active);

-- Охранники. Привязка к Telegram по ссылке https://t.me/<BOT_USERNAME>?start=inv_<invite_code>
CREATE TABLE IF NOT EXISTS guards (
    id            INTEGER PRIMARY KEY,
    full_name     TEXT    NOT NULL,
    phone         TEXT,
    role          TEXT    NOT NULL DEFAULT 'guard',      -- guard | senior
    object_id     INTEGER REFERENCES objects(id) ON DELETE SET NULL,  -- основной объект (можно NULL)
    invite_code   TEXT    UNIQUE,
    tg_user_id    INTEGER UNIQUE,                        -- заполняется при привязке
    tg_username   TEXT,
    license_until TEXT,                                  -- срок удостоверения охранника, 'YYYY-MM-DD'
    active        INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT    NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- Смены. ended_at IS NULL = смена идёт сейчас. У охранника не больше одной открытой смены.
CREATE TABLE IF NOT EXISTS shifts (
    id               INTEGER PRIMARY KEY,
    guard_id         INTEGER NOT NULL REFERENCES guards(id),
    object_id        INTEGER NOT NULL REFERENCES objects(id),
    started_at       TEXT    NOT NULL,
    ended_at         TEXT,
    start_lat        REAL,
    start_lon        REAL,
    start_distance_m REAL,      -- расстояние до объекта при заступлении (NULL, если координат нет)
    start_selfie     TEXT,      -- путь к фото относительно MEDIA_DIR
    end_lat          REAL,
    end_lon          REAL,
    end_note         TEXT
);
CREATE INDEX IF NOT EXISTS ix_shifts_open   ON shifts(ended_at);
CREATE INDEX IF NOT EXISTS ix_shifts_object ON shifts(object_id, started_at);
CREATE INDEX IF NOT EXISTS ix_shifts_guard  ON shifts(guard_id, started_at);

-- Отметки точек обхода
CREATE TABLE IF NOT EXISTS checkpoint_scans (
    id            INTEGER PRIMARY KEY,
    shift_id      INTEGER REFERENCES shifts(id) ON DELETE CASCADE,
    guard_id      INTEGER NOT NULL REFERENCES guards(id),
    checkpoint_id INTEGER NOT NULL REFERENCES checkpoints(id) ON DELETE CASCADE,
    scanned_at    TEXT    NOT NULL,
    lat           REAL,
    lon           REAL,
    distance_m    REAL,               -- расстояние до точки (NULL, если координат нет)
    verified      INTEGER NOT NULL DEFAULT 0   -- 1 = геолокация подтвердила присутствие
);
CREATE INDEX IF NOT EXISTS ix_scans_shift ON checkpoint_scans(shift_id, scanned_at);
CREATE INDEX IF NOT EXISTS ix_scans_cp    ON checkpoint_scans(checkpoint_id, scanned_at);

-- Происшествия (включая SOS)
CREATE TABLE IF NOT EXISTS incidents (
    id          INTEGER PRIMARY KEY,
    shift_id    INTEGER REFERENCES shifts(id) ON DELETE SET NULL,
    guard_id    INTEGER NOT NULL REFERENCES guards(id),
    object_id   INTEGER REFERENCES objects(id),
    created_at  TEXT    NOT NULL,
    kind        TEXT    NOT NULL,     -- sos | intruder | theft | damage | fire | conflict | tech | other
    text        TEXT,
    media_path  TEXT,                 -- относительно MEDIA_DIR
    media_type  TEXT,                 -- photo | video | voice | NULL
    lat         REAL,
    lon         REAL,
    status      TEXT    NOT NULL DEFAULT 'new',   -- new | in_work | closed
    resolved_at TEXT,
    resolution  TEXT
);
CREATE INDEX IF NOT EXISTS ix_incidents_object ON incidents(object_id, created_at);

-- Проверки бодрствования («Подтвердите, что вы на посту»)
CREATE TABLE IF NOT EXISTS awake_checks (
    id          INTEGER PRIMARY KEY,
    shift_id    INTEGER NOT NULL REFERENCES shifts(id) ON DELETE CASCADE,
    guard_id    INTEGER NOT NULL REFERENCES guards(id),
    sent_at     TEXT    NOT NULL,
    deadline_at TEXT    NOT NULL,
    answered_at TEXT,
    status      TEXT    NOT NULL DEFAULT 'pending',   -- pending | ok | missed | cancelled (смена сдана до ответа)
    tg_message_id INTEGER                           -- id сообщения с кнопкой, чтобы его отредактировать
);
CREATE INDEX IF NOT EXISTS ix_awake_shift ON awake_checks(shift_id, status);

-- Лента тревог/событий для диспетчера и веб-панели
CREATE TABLE IF NOT EXISTS alerts (
    id         INTEGER PRIMARY KEY,
    created_at TEXT    NOT NULL,
    kind       TEXT    NOT NULL,
    -- sos | incident | awake_missed | round_missed | far_from_object | shift_started
    -- | shift_ended | license_expiring | checkpoint_far
    severity   TEXT    NOT NULL DEFAULT 'info',   -- info | warning | critical
    object_id  INTEGER REFERENCES objects(id) ON DELETE SET NULL,
    guard_id   INTEGER REFERENCES guards(id) ON DELETE SET NULL,
    shift_id   INTEGER REFERENCES shifts(id) ON DELETE SET NULL,
    ref_id     INTEGER,                           -- id связанной записи (incidents / awake_checks / ...)
    text       TEXT    NOT NULL,
    seen       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_alerts_created ON alerts(created_at);

-- Очередь сообщений в чат диспетчеров, которые фоновый контроль (bot/watch.py) не смог
-- отправить сразу (чат недоступен, 5xx, таймаут). Каждый тик бот повторяет отправку по порядку,
-- пока не уйдёт, но не дольше суток после события. SOS и происшествия сюда не попадают.
CREATE TABLE IF NOT EXISTS dispatch_outbox (
    id         INTEGER PRIMARY KEY,
    created_at TEXT    NOT NULL,                  -- время события (когда сообщение должно было уйти)
    text       TEXT    NOT NULL,                  -- HTML, как для обычной отправки
    status     TEXT    NOT NULL DEFAULT 'pending', -- pending | sent | expired (сутки не ушло) | failed (Telegram отверг текст)
    attempts   INTEGER NOT NULL DEFAULT 1,        -- сколько раз пытались отправить, включая первую
    last_error TEXT,
    sent_at    TEXT                               -- когда наконец ушло
);
CREATE INDEX IF NOT EXISTS ix_outbox_status ON dispatch_outbox(status, id);

-- История кнопок диспетчера по происшествию: кто и когда взял в работу или закрыл.
-- Карточка в группе диспетчеров перерисовывается из этой таблицы (bot/guard_service.py).
CREATE TABLE IF NOT EXISTS incident_events (
    id            INTEGER PRIMARY KEY,
    incident_id   INTEGER NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    action        TEXT    NOT NULL,               -- work | close
    by_name       TEXT    NOT NULL,               -- имя диспетчера в Telegram
    by_tg_user_id INTEGER,
    created_at    TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_incident_events ON incident_events(incident_id, created_at);

-- Шаги диалогов бота (FSM aiogram): переживают перезапуск. Пишет только bot/storage.py.
CREATE TABLE IF NOT EXISTS fsm_state (
    key        TEXT PRIMARY KEY,                  -- fsm:<chat>:<user>:<destiny>
    state      TEXT,                              -- например 'IncidentFlow:location'; NULL — нет шага
    data       TEXT NOT NULL DEFAULT '{}',        -- JSON с данными шага
    updated_at TEXT NOT NULL
);
