-- Schema PostgreSQL (Supabase) - Monitoramento de Máquinas

CREATE TABLE IF NOT EXISTS public.states (
    id         BIGSERIAL PRIMARY KEY,
    code       TEXT NOT NULL UNIQUE,
    name       TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS public.units (
    id         BIGSERIAL PRIMARY KEY,
    state_id   BIGINT NOT NULL REFERENCES public.states(id) ON DELETE RESTRICT,
    code       TEXT NOT NULL UNIQUE,
    name       TEXT NOT NULL,
    city       TEXT,
    is_active  BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS public.sectors (
    id         BIGSERIAL PRIMARY KEY,
    unit_id    BIGINT NOT NULL REFERENCES public.units(id) ON DELETE RESTRICT,
    code       TEXT NOT NULL,
    name       TEXT NOT NULL,
    is_active  BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (unit_id, code)
);

CREATE TABLE IF NOT EXISTS public.users (
    id            BIGSERIAL PRIMARY KEY,
    unit_id       BIGINT REFERENCES public.units(id) ON DELETE SET NULL,
    name          TEXT NOT NULL,
    email         TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('admin', 'operador')),
    is_active     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS public.machine_types (
    id          BIGSERIAL PRIMARY KEY,
    code        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    description TEXT
);

CREATE TABLE IF NOT EXISTS public.machines (
    id              BIGSERIAL PRIMARY KEY,
    sector_id       BIGINT NOT NULL REFERENCES public.sectors(id) ON DELETE RESTRICT,
    machine_type_id BIGINT REFERENCES public.machine_types(id) ON DELETE SET NULL,
    code            TEXT NOT NULL UNIQUE,
    name            TEXT NOT NULL,
    location        TEXT,
    is_active       BOOLEAN NOT NULL DEFAULT TRUE,
    created_by      BIGINT REFERENCES public.users(id) ON DELETE SET NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS public.metrics (
    id           BIGSERIAL PRIMARY KEY,
    code         TEXT NOT NULL UNIQUE,
    name         TEXT NOT NULL,
    default_unit TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS public.machine_metrics (
    id            BIGSERIAL PRIMARY KEY,
    machine_id    BIGINT NOT NULL REFERENCES public.machines(id) ON DELETE CASCADE,
    metric_id     BIGINT NOT NULL REFERENCES public.metrics(id) ON DELETE RESTRICT,
    min_threshold DOUBLE PRECISION,
    max_threshold DOUBLE PRECISION,
    is_active     BOOLEAN NOT NULL DEFAULT TRUE,
    UNIQUE (machine_id, metric_id)
);

CREATE TABLE IF NOT EXISTS public.ingestion_batches (
    id          BIGSERIAL PRIMARY KEY,
    machine_id  BIGINT NOT NULL REFERENCES public.machines(id) ON DELETE CASCADE,
    uploaded_by BIGINT REFERENCES public.users(id) ON DELETE SET NULL,
    success     BOOLEAN NOT NULL DEFAULT TRUE,
    meta_json   TEXT NOT NULL DEFAULT '{}',
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS public.readings (
    id          BIGSERIAL PRIMARY KEY,
    machine_id  BIGINT NOT NULL REFERENCES public.machines(id) ON DELETE CASCADE,
    metric_id   BIGINT NOT NULL REFERENCES public.metrics(id) ON DELETE RESTRICT,
    batch_id    BIGINT REFERENCES public.ingestion_batches(id) ON DELETE SET NULL,
    value       DOUBLE PRECISION NOT NULL,
    unit        TEXT NOT NULL,
    source      TEXT NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_units_state_id ON public.units (state_id);
CREATE INDEX IF NOT EXISTS idx_sectors_unit_id ON public.sectors (unit_id);
CREATE INDEX IF NOT EXISTS idx_users_unit_id ON public.users (unit_id);
CREATE INDEX IF NOT EXISTS idx_machines_sector_id ON public.machines (sector_id);
CREATE INDEX IF NOT EXISTS idx_machines_type_id ON public.machines (machine_type_id);
CREATE INDEX IF NOT EXISTS idx_ingestion_batches_machine_id ON public.ingestion_batches (machine_id);
CREATE INDEX IF NOT EXISTS idx_readings_machine_metric_time
    ON public.readings (machine_id, metric_id, recorded_at DESC);
CREATE INDEX IF NOT EXISTS idx_readings_recorded_at
    ON public.readings (recorded_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS uq_readings_machine_metric_recorded_source
    ON public.readings (machine_id, metric_id, recorded_at, source);

CREATE TABLE IF NOT EXISTS public.audit_logs (
    id          BIGSERIAL PRIMARY KEY,
    user_id     BIGINT REFERENCES public.users(id) ON DELETE SET NULL,
    user_email  TEXT,
    action      TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id   TEXT,
    details     TEXT NOT NULL DEFAULT '{}',
    ip_address  TEXT,
    user_agent  TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_audit_logs_created_at
    ON public.audit_logs (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_logs_action
    ON public.audit_logs (action, entity_type);

-- Habilita RLS em todas as tabelas expostas no schema public.
-- Sem políticas para anon/authenticated, o acesso público via Data API fica bloqueado,
-- enquanto o backend Flask conectado via DATABASE_URL (role postgres) opera normalmente.
ALTER TABLE public.states ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.units ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.sectors ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.users ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.machine_types ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.machines ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.metrics ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.machine_metrics ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.ingestion_batches ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.readings ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.audit_logs ENABLE ROW LEVEL SECURITY;

-- 12. Estado persistido do simulador (1 linha fixa id = 1)
CREATE TABLE IF NOT EXISTS public.simulator_state (
    id               INTEGER PRIMARY KEY CHECK (id = 1),
    is_running       BOOLEAN NOT NULL DEFAULT FALSE,
    interval_seconds DOUBLE PRECISION NOT NULL DEFAULT 5.0,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE public.simulator_state ENABLE ROW LEVEL SECURITY;
