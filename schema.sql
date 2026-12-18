PRAGMA foreign_keys = ON;

-- 1. Estados
CREATE TABLE IF NOT EXISTS states (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    code       TEXT NOT NULL UNIQUE, -- ex: 'SP'
    name       TEXT NOT NULL,        -- ex: 'São Paulo'
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 2. Unidades (antiga tabela escola; vinculada a um estado)
CREATE TABLE IF NOT EXISTS units (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    state_id   INTEGER NOT NULL REFERENCES states(id) ON DELETE RESTRICT,
    code       TEXT NOT NULL UNIQUE,
    name       TEXT NOT NULL,
    city       TEXT,
    is_active  INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 3. Setores (vinculados a uma unidade)
CREATE TABLE IF NOT EXISTS sectors (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    unit_id    INTEGER NOT NULL REFERENCES units(id) ON DELETE RESTRICT,
    code       TEXT NOT NULL,
    name       TEXT NOT NULL,
    is_active  INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (unit_id, code)
);

-- 4. Usuários (dois níveis: 'admin' e 'operador')
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    unit_id       INTEGER REFERENCES units(id) ON DELETE SET NULL,
    name          TEXT NOT NULL,
    email         TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('admin', 'operador')),
    is_active     INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 5. Tipos de Máquina
CREATE TABLE IF NOT EXISTS machine_types (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    description TEXT
);

-- 6. Máquinas (relaciona-se com setor -> unidade -> estado)
CREATE TABLE IF NOT EXISTS machines (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    sector_id       INTEGER NOT NULL REFERENCES sectors(id) ON DELETE RESTRICT,
    machine_type_id INTEGER REFERENCES machine_types(id) ON DELETE SET NULL,
    code            TEXT NOT NULL UNIQUE,
    name            TEXT NOT NULL,
    location        TEXT,
    is_active       INTEGER NOT NULL DEFAULT 1,
    created_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 7. Catálogo de Métricas / Sensores
CREATE TABLE IF NOT EXISTS metrics (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    code         TEXT NOT NULL UNIQUE,
    name         TEXT NOT NULL,
    default_unit TEXT NOT NULL
);

-- 8. Métricas habilitadas por Máquina
CREATE TABLE IF NOT EXISTS machine_metrics (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    machine_id    INTEGER NOT NULL REFERENCES machines(id) ON DELETE CASCADE,
    metric_id     INTEGER NOT NULL REFERENCES metrics(id) ON DELETE RESTRICT,
    min_threshold REAL,
    max_threshold REAL,
    is_active     INTEGER NOT NULL DEFAULT 1,
    UNIQUE (machine_id, metric_id)
);

-- 9. Lotes de Ingestão (envelope JSON)
CREATE TABLE IF NOT EXISTS ingestion_batches (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    machine_id  INTEGER NOT NULL REFERENCES machines(id) ON DELETE CASCADE,
    uploaded_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    success     INTEGER NOT NULL DEFAULT 1,
    meta_json   TEXT NOT NULL DEFAULT '{}',
    received_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 10. Leituras (série temporal)
CREATE TABLE IF NOT EXISTS readings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    machine_id  INTEGER NOT NULL REFERENCES machines(id) ON DELETE CASCADE,
    metric_id   INTEGER NOT NULL REFERENCES metrics(id) ON DELETE RESTRICT,
    batch_id    INTEGER REFERENCES ingestion_batches(id) ON DELETE SET NULL,
    value       REAL NOT NULL,
    unit        TEXT NOT NULL,
    source      TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_readings_machine_metric_time
    ON readings (machine_id, metric_id, recorded_at DESC);

CREATE UNIQUE INDEX IF NOT EXISTS uq_readings_machine_metric_recorded_source
    ON readings (machine_id, metric_id, recorded_at, source);

-- 11. Controles de Auditoria (Logs)
CREATE TABLE IF NOT EXISTS audit_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER REFERENCES users(id) ON DELETE SET NULL,
    user_email  TEXT,
    action      TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id   TEXT,
    details     TEXT NOT NULL DEFAULT '{}',
    ip_address  TEXT,
    user_agent  TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_audit_logs_created_at
    ON audit_logs (created_at DESC);

CREATE INDEX IF NOT EXISTS idx_audit_logs_action
    ON audit_logs (action, entity_type);

-- 12. Estado persistido do simulador (1 linha fixa id = 1)
CREATE TABLE IF NOT EXISTS simulator_state (
    id               INTEGER PRIMARY KEY CHECK (id = 1),
    is_running       INTEGER NOT NULL DEFAULT 0,
    interval_seconds REAL NOT NULL DEFAULT 5.0,
    updated_at       TEXT NOT NULL DEFAULT (datetime('now'))
);
