# Changelog

Todas as alterações relevantes do projeto **senai-telemetry** estão documentadas neste arquivo (e publicadas em `docs/changelog.html`).

## [1.3.0] - 2026-12-18
- Adicionado `gunicorn` em `requirements.txt` para execução WSGI em produção.
- Criado `render.yaml` (Blueprint do Render) configurado com `gunicorn --workers 1 --threads 4`, health check em `/health`, geração automática de `FLASK_SECRET_KEY`/`API_KEY` e prompt seguro para `DATABASE_URL`.
- Adicionado guia de deploy no `README.md`.

## [1.2.0] - 2026-12-18 (`bc8506d`)
- Adicionada tabela `simulator_state` (SQLite e PostgreSQL/Supabase com RLS) para persistir `is_running` e `interval_seconds`.
- Retomada automática do simulador após reinício ou deploy (`SIMULATOR_AUTO_RESUME`), com atraso inicial de `1.5s` e proteção contra duplicação no reloader do Flask.
- Suporte à variável de ambiente `PORT` no `app.py`.

## [1.1.0] - 2026-12-18 (`e3d2f73`)
- Adicionado pool de conexões PostgreSQL (`ThreadedConnectionPool`) em `db.py`.
- Otimizada `ingest_machine_json()` com inserção em lote (`execute_values` / `executemany`) e busca única de métricas.
- Corrigido agendamento do simulador para taxa fixa sem deriva (`next_tick = cycle_start + interval`) e timeout HTTP de `15s`.

## [1.0.0] - 2026-12-18 (`1a8068e`)
- Sistema unificado em Flask com hierarquia `Estado -> Unidade -> Setor -> Máquina`, CRUD completo, autenticação em 2 níveis (`admin` e `operador`), menu lateral e auditoria (`audit_logs`).
- Suporte dual-backend: PostgreSQL (Supabase com RLS) e fallback SQLite.
- Página da máquina com KPIs, gráfico SVG interativo, tabela agrupada, ordenação por instante real em fusos mistos, filtro de coletas e auto-refresh.
- Endpoints REST: `/health`, `/api/machines`, `/api/machines/<ref>/latest`, `/api/machines/<ref>/readings` e `/api/readings`.
- Simulador integrado em segundo plano (UTC-3) com 8 perfis industriais e injeção de anomalias (`sobrecarga`, `pico`, `congelado`, `degradacao`) por contagem ou duração.
