"""Copia os dados do SQLite local (monitoramento.db) para o PostgreSQL (Supabase).

Uso:
    cp .env.example .env   # preencha DATABASE_URL
    python3 migrate_to_supabase.py
"""

import os
import sqlite3
import sys
from pathlib import Path

from dotenv import load_dotenv
import psycopg2
import psycopg2.extras

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
SQLITE_PATH = Path(os.environ.get("APP_DB_PATH", BASE_DIR / "monitoramento.db"))
DATABASE_URL = (os.environ.get("DATABASE_URL") or "").strip()

BOOL_COLS = {"is_active", "success"}
TABLES = [
    ("states", ["id", "code", "name", "created_at"]),
    ("units", ["id", "state_id", "code", "name", "city", "is_active", "created_at"]),
    ("sectors", ["id", "unit_id", "code", "name", "is_active", "created_at"]),
    ("users", ["id", "unit_id", "name", "email", "password_hash", "role", "is_active", "created_at"]),
    ("machine_types", ["id", "code", "name", "description"]),
    ("machines", ["id", "sector_id", "machine_type_id", "code", "name", "location", "is_active", "created_by", "created_at", "updated_at"]),
    ("metrics", ["id", "code", "name", "default_unit"]),
    ("machine_metrics", ["id", "machine_id", "metric_id", "min_threshold", "max_threshold", "is_active"]),
    ("ingestion_batches", ["id", "machine_id", "uploaded_by", "success", "meta_json", "received_at"]),
    ("readings", ["id", "machine_id", "metric_id", "batch_id", "value", "unit", "source", "recorded_at", "created_at"]),
    ("audit_logs", ["id", "user_id", "user_email", "action", "entity_type", "entity_id", "details", "ip_address", "user_agent", "created_at"]),
]


def main() -> None:
    if not DATABASE_URL.startswith(("postgres://", "postgresql://")):
        print("ERRO: defina DATABASE_URL no arquivo .env antes de rodar.", file=sys.stderr)
        sys.exit(1)
    if not SQLITE_PATH.exists():
        print(f"ERRO: banco SQLite não encontrado em {SQLITE_PATH}.", file=sys.stderr)
        sys.exit(1)

    sq = sqlite3.connect(SQLITE_PATH)
    sq.row_factory = sqlite3.Row

    kwargs = {"connect_timeout": 15}
    if "sslmode=" not in DATABASE_URL:
        kwargs["sslmode"] = "require"
    pg = psycopg2.connect(DATABASE_URL, **kwargs)
    pg_cur = pg.cursor()

    try:
        for tbl, cols in TABLES:
            rows = sq.execute(f"SELECT {', '.join(cols)} FROM {tbl} ORDER BY id").fetchall()
            if not rows:
                print(f"[skip] {tbl}: 0 linhas")
                continue

            values = [
                tuple(bool(r[c]) if c in BOOL_COLS else r[c] for c in cols)
                for r in rows
            ]
            sql = (
                f"INSERT INTO public.{tbl} ({', '.join(cols)}) VALUES %s "
                "ON CONFLICT (id) DO NOTHING"
            )
            psycopg2.extras.execute_values(pg_cur, sql, values, page_size=500)
            pg_cur.execute(
                f"SELECT setval(pg_get_serial_sequence('public.{tbl}', 'id'), "
                f"COALESCE((SELECT MAX(id) FROM public.{tbl}), 1), "
                f"(SELECT COUNT(*) > 0 FROM public.{tbl}));"
            )
            print(f"[ok]   {tbl}: {len(rows)} linha(s) sincronizada(s)")

        pg.commit()
        print("Migração concluída com sucesso!")
    except Exception:
        pg.rollback()
        raise
    finally:
        pg_cur.close()
        pg.close()
        sq.close()


if __name__ == "__main__":
    main()
