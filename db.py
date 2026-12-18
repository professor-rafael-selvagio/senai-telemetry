import json
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any
from werkzeug.security import generate_password_hash

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

try:
    import psycopg2
    import psycopg2.extras
    import psycopg2.pool
except ImportError:
    psycopg2 = None  # type: ignore[assignment]

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("APP_DB_PATH", BASE_DIR / "monitoramento.db"))
SCHEMA_PATH = BASE_DIR / "schema.sql"
SCHEMA_POSTGRES_PATH = BASE_DIR / "schema_postgres.sql"

DEFAULT_METRICS = [
    ("corrente", "Corrente Elétrica", "A"),
    ("temperatura", "Temperatura", "°C"),
    ("vibracao", "Vibração", "mm/s"),
    ("rotacao", "Rotação", "rpm"),
    ("potencia", "Potência", "kW"),
    ("pressao", "Pressão", "bar"),
    ("vazao", "Vazão", "L/min"),
    ("ciclos", "Ciclos", "un"),
    ("velocidade", "Velocidade", "m/s"),
    ("tempo_ciclo", "Tempo de Ciclo", "s"),
]

DEFAULT_MACHINE_TYPES = [
    ("BOMBA", "Bomba", "Bomba hidráulica/centrífuga"),
    ("CENTRO_USINAGEM", "Centro de Usinagem", "Centro de usinagem CNC"),
    ("TORNO_CNC", "Torno CNC", "Torno de comando numérico"),
    ("COMPRESSOR", "Compressor", "Compressor de ar"),
    ("ESTEIRA", "Esteira", "Esteira transportadora"),
    ("FURADEIRA", "Furadeira", "Furadeira industrial"),
    ("MOTOR_ELETRICO", "Motor Elétrico", "Motor elétrico trifásico"),
    ("ROBO_INDUSTRIAL", "Robô Industrial", "Braço robótico industrial"),
]


_PG_POOL_LOCK = threading.Lock()
_PG_POOLS: dict[str, Any] = {}


def _get_pg_pool(pg_url: str):
    with _PG_POOL_LOCK:
        pool = _PG_POOLS.get(pg_url)
        if pool is None:
            kwargs: dict[str, Any] = {"connect_timeout": 10}
            if "sslmode=" not in pg_url:
                kwargs["sslmode"] = "require"
            pool = psycopg2.pool.ThreadedConnectionPool(1, 10, pg_url, **kwargs)
            _PG_POOLS[pg_url] = pool
        return pool


class DBConnection:
    """Wrapper mínimo que unifica sqlite3 e psycopg2 (PostgreSQL / Supabase)."""

    def __init__(self, conn: Any, *, is_postgres: bool, pool: Any = None) -> None:
        self._conn = conn
        self.is_postgres = is_postgres
        self._pool = pool

    def execute(self, sql: str, params: tuple | list = ()):
        if self.is_postgres:
            pg_sql = sql.replace("?", "%s")
            cur = self._conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
            cur.execute(pg_sql, params or None)
            return cur
        return self._conn.execute(sql, params)

    def executescript(self, sql: str) -> None:
        if self.is_postgres:
            cur = self._conn.cursor()
            cur.execute(sql)
            cur.close()
        else:
            self._conn.executescript(sql)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        if self._pool is not None:
            try:
                if self._conn.closed:
                    self._pool.putconn(self._conn, close=True)
                else:
                    if not self._conn.autocommit:
                        self._conn.rollback()
                    self._pool.putconn(self._conn)
            except Exception:
                pass
            return
        self._conn.close()


def _resolve_database_url(db_path: Path | str | None = None) -> str | None:
    if isinstance(db_path, str) and db_path.startswith(("postgres://", "postgresql://")):
        return db_path
    if db_path is not None:
        return None
    url = (os.environ.get("DATABASE_URL") or "").strip()
    return url if url.startswith(("postgres://", "postgresql://")) else None


def get_connection(db_path: Path | str | None = None) -> DBConnection:
    pg_url = _resolve_database_url(db_path)
    if pg_url:
        if psycopg2 is None:
            raise RuntimeError(
                "DATABASE_URL está configurada, mas 'psycopg2' não está instalado. "
                "Instale com: pip install psycopg2-binary"
            )
        pool = _get_pg_pool(pg_url)
        conn = pool.getconn()
        if conn.closed:
            pool.putconn(conn, close=True)
            conn = pool.getconn()
        return DBConnection(conn, is_postgres=True, pool=pool)

    target = Path(db_path) if db_path else DB_PATH
    conn = sqlite3.connect(target, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 10000;")
    return DBConnection(conn, is_postgres=False)


def init_db(db_path: Path | str | None = None) -> None:
    conn = get_connection(db_path)
    try:
        if conn.is_postgres:
            schema_file = SCHEMA_POSTGRES_PATH
        else:
            conn.execute("PRAGMA journal_mode = WAL;")
            schema_file = SCHEMA_PATH

        with open(schema_file, "r", encoding="utf-8") as f:
            conn.executescript(f.read())

        _seed_initial_data(conn)
        conn.commit()
    finally:
        conn.close()


def _seed_initial_data(conn: DBConnection) -> None:
    # 1. Estado inicial apenas se a tabela estiver vazia
    existing_states = conn.execute("SELECT COUNT(*) FROM states").fetchone()[0]
    if existing_states == 0:
        conn.execute(
            "INSERT INTO states (code, name) VALUES (?, ?)",
            ("SP", "São Paulo"),
        )

    # 2. Usuário administrador inicial apenas se não houver usuários
    existing_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if existing_users == 0:
        conn.execute(
            """
            INSERT INTO users (unit_id, name, email, password_hash, role)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                None,
                "Administrador Geral",
                "admin@unidade.local",
                generate_password_hash("admin123"),
                "admin",
            ),
        )

    # 3. Tipos de máquina (catálogo)
    for code, name, desc in DEFAULT_MACHINE_TYPES:
        conn.execute(
            """
            INSERT INTO machine_types (code, name, description)
            VALUES (?, ?, ?)
            ON CONFLICT (code) DO NOTHING
            """,
            (code, name, desc),
        )

    # 4. Métricas (catálogo)
    for code, name, unit in DEFAULT_METRICS:
        conn.execute(
            """
            INSERT INTO metrics (code, name, default_unit)
            VALUES (?, ?, ?)
            ON CONFLICT (code) DO NOTHING
            """,
            (code, name, unit),
        )


def get_simulator_state(conn: DBConnection) -> tuple[bool, float]:
    """Retorna (is_running, interval_seconds) persistidos no banco."""
    row = conn.execute(
        "SELECT is_running, interval_seconds FROM simulator_state WHERE id = 1"
    ).fetchone()
    if not row:
        return False, 5.0
    return bool(row["is_running"]), float(row["interval_seconds"])


def save_simulator_state(
    conn: DBConnection,
    *,
    is_running: bool,
    interval_seconds: float | None = None,
) -> None:
    """Salva o estado desejado do simulador (sobrevive a deploys/reinícios)."""
    if interval_seconds is None:
        _, interval_seconds = get_simulator_state(conn)
    conn.execute(
        """
        INSERT INTO simulator_state (id, is_running, interval_seconds, updated_at)
        VALUES (1, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT (id) DO UPDATE SET
            is_running = excluded.is_running,
            interval_seconds = excluded.interval_seconds,
            updated_at = CURRENT_TIMESTAMP
        """,
        (bool(is_running), float(interval_seconds)),
    )


def log_audit(
    conn: DBConnection,
    *,
    user_id: int | None,
    user_email: str | None,
    action: str,
    entity_type: str,
    entity_id: str | int | None = None,
    details: dict | None = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO audit_logs (
            user_id, user_email, action, entity_type, entity_id,
            details, ip_address, user_agent
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            user_id,
            user_email,
            action,
            entity_type,
            str(entity_id) if entity_id is not None else None,
            json.dumps(details or {}, ensure_ascii=False),
            ip_address,
            user_agent,
        ),
    )


def ingest_machine_json(
    conn: DBConnection,
    payload: dict,
    *,
    sector_id: int,
    user_id: int | None,
    machine_id_override: int | None = None,
) -> tuple[int, int]:
    """Ingere um JSON no formato de GeradorDeDados/dados-paulo/*.json.

    Retorna (machine_id, quantidade_leituras_inseridas).
    """
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ValueError("JSON inválido: campo 'data' ausente.")

    machine_code = (data.get("machine") or "").strip()
    readings = data.get("readings")
    if not isinstance(readings, dict) or not readings:
        raise ValueError("JSON inválido: campo 'data.readings' vazio ou ausente.")

    if machine_id_override is not None:
        machine_row = conn.execute(
            "SELECT id, sector_id FROM machines WHERE id = ?",
            (machine_id_override,),
        ).fetchone()
        if not machine_row:
            raise ValueError("Máquina não encontrada.")
        machine_id = machine_row["id"]
    else:
        if not machine_code:
            raise ValueError("JSON inválido: campo 'data.machine' ausente.")
        machine_row = conn.execute(
            "SELECT id FROM machines WHERE code = ?",
            (machine_code,),
        ).fetchone()
        if machine_row:
            machine_id = machine_row["id"]
        else:
            cur = conn.execute(
                """
                INSERT INTO machines (sector_id, code, name, created_by)
                VALUES (?, ?, ?, ?)
                RETURNING id
                """,
                (sector_id, machine_code, machine_code, user_id),
            )
            machine_id = cur.fetchone()["id"]

    success_flag = bool(payload.get("success", True))
    meta_json = json.dumps(payload.get("meta") or {}, ensure_ascii=False)
    batch_cur = conn.execute(
        """
        INSERT INTO ingestion_batches (machine_id, uploaded_by, success, meta_json)
        VALUES (?, ?, ?, ?)
        RETURNING id
        """,
        (machine_id, user_id, success_flag, meta_json),
    )
    batch_id = batch_cur.fetchone()["id"]

    # Carrega o mapa de métricas existentes em 1 única consulta
    metric_rows = conn.execute("SELECT id, code FROM metrics").fetchall()
    metric_map = {row["code"]: row["id"] for row in metric_rows}

    parsed_items = []
    for metric_code, reading in readings.items():
        if not isinstance(reading, dict):
            continue
        value = reading.get("value")
        unit = reading.get("unit") or ""
        source = reading.get("source") or "MANUAL"
        recorded_at = reading.get("timestamp")
        if value is None or not recorded_at:
            continue

        metric_id = metric_map.get(metric_code)
        if metric_id is None:
            m_cur = conn.execute(
                "INSERT INTO metrics (code, name, default_unit) VALUES (?, ?, ?) RETURNING id",
                (metric_code, metric_code.replace("_", " ").title(), unit),
            )
            metric_id = m_cur.fetchone()["id"]
            metric_map[metric_code] = metric_id

        parsed_items.append((metric_id, float(value), unit, source, recorded_at))

    if not parsed_items:
        return machine_id, 0

    mm_values = [(machine_id, item[0]) for item in parsed_items]
    reading_values = [
        (machine_id, item[0], batch_id, item[1], item[2], item[3], item[4])
        for item in parsed_items
    ]

    if conn.is_postgres:
        cur = conn._conn.cursor()
        psycopg2.extras.execute_values(
            cur,
            "INSERT INTO machine_metrics (machine_id, metric_id) VALUES %s ON CONFLICT (machine_id, metric_id) DO NOTHING",
            mm_values,
        )
        psycopg2.extras.execute_values(
            cur,
            "INSERT INTO readings (machine_id, metric_id, batch_id, value, unit, source, recorded_at) VALUES %s ON CONFLICT (machine_id, metric_id, recorded_at, source) DO NOTHING",
            reading_values,
        )
        inserted_count = cur.rowcount if cur.rowcount >= 0 else len(reading_values)
        cur.close()
    else:
        conn._conn.executemany(
            "INSERT INTO machine_metrics (machine_id, metric_id) VALUES (?, ?) ON CONFLICT (machine_id, metric_id) DO NOTHING",
            mm_values,
        )
        r_cur = conn._conn.executemany(
            "INSERT INTO readings (machine_id, metric_id, batch_id, value, unit, source, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (machine_id, metric_id, recorded_at, source) DO NOTHING",
            reading_values,
        )
        inserted_count = r_cur.rowcount if r_cur.rowcount >= 0 else len(reading_values)

    return machine_id, inserted_count
