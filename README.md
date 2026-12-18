# Monitoramento de Máquinas (Flask + Supabase)

Sistema minimalista em Flask para cadastro hierárquico (**Estado → Unidade → Setor → Máquina**), autenticação com dois níveis (`admin` e `operador`), logs de auditoria, visualização em tempo real (KPIs + gráfico SVG + tabela agrupada com auto-refresh) e simulador de telemetria integrado em segundo plano (com injeção de anomalias).

## Como executar localmente

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # opcional: configure DATABASE_URL do Supabase
python3 app.py
```

Acesse `http://127.0.0.1:5000`.
- **Banco de dados:** se `DATABASE_URL` (`postgresql://...`) estiver definida no `.env`, conecta ao PostgreSQL (Supabase). Caso contrário, usa SQLite local (`monitoramento.db`).
- **Simulador integrado:** no menu lateral (como `admin`), acesse **Gerenciar → Simulador** para ligar/desligar a geração automática em segundo plano e aplicar anomalias (`sobrecarga`, `pico`, `congelado`, `degradacao`) por número de leituras ou tempo.
- **Conta inicial (apenas se a tabela `users` estiver vazia):** `admin@unidade.local` / `admin123`.

## Endpoints da API (`X-API-Key`)

- `GET /health` — verificação de saúde (`200 OK`)
- `GET /api/machines` — lista máquinas ativas
- `GET /api/machines/<id_ou_codigo>/latest` — última leitura de cada parâmetro *(também aceita sessão logada no navegador)*
- `GET /api/machines/<id_ou_codigo>/readings?limit=100` — histórico de leituras *(aceita `limit` e `metric`, e sessão logada)*
- `POST /api/readings` — envia novo lote de leituras no formato JSON

## Deploy no Render

O projeto inclui [render.yaml](./render.yaml) pronto para deploy com **1 Web Service** (`gunicorn --workers 1 --threads 4`, mantendo o simulador integrado sem duplicar threads):

1. No [Render](https://dashboard.render.com), clique em **New → Blueprint** e selecione `professor-rafael-selvagio/senai-telemetry`.
2. Informe `DATABASE_URL` com a URI do **Session Pooler** (porta `5432`) do Supabase. (`FLASK_SECRET_KEY` e `API_KEY` são geradas automaticamente.)
3. Após o deploy, acesse `/health` ou faça login no painel. Se o simulador estava ligado antes do deploy, ele é retomado automaticamente.

## Documentação e Versões

- **GitHub Pages:** `https://professor-rafael-selvagio.github.io/senai-telemetry/` *(fonte em `docs/`)*
- **Histórico de versões:** [CHANGELOG.md](./CHANGELOG.md) e [docs/changelog.html](./docs/changelog.html)
