# GeradorDeDados (Simulador Independente)

Projeto separado que gera telemetria realista (sem anomalias por padrão, em UTC-3 / São Paulo) e expõe uma API HTTP local para o painel Flask controlar **ligar**, **desligar** e **injeção de anomalias** por máquina.

## Como executar no terminal

```bash
cd /Users/rafael.selvagio/Projetos/MyApps/POS-IA/PROJETO/GeradorDeDados
python3 simulator.py
```

Por padrão:
- O servidor de controle do simulador sobe em `http://127.0.0.1:5001` (`CONTROL_PORT`).
- Envia leituras para o Flask em `http://127.0.0.1:5000` (`TARGET_URL`).
- Inicia em modo **DESLIGADO** aguardando o comando pelo painel Flask (`/simulator`), a menos que você passe `--autostart`.

## Variáveis de ambiente / Flags

- `TARGET_URL` / `--target-url`: URL base da API Flask (padrão `http://127.0.0.1:5000`).
- `CONTROL_PORT` / `--control-port`: porta do servidor de controle do simulador (padrão `5001`).
- `API_KEY` / `--api-key`: chave compartilhada no cabeçalho `X-API-Key` (padrão `dev-api-key-change-me`).
- `--interval`: intervalo padrão em segundos entre coletas (padrão `5.0`).
- `--autostart`: inicia a geração imediatamente ao abrir no terminal.

## Endpoints de Controle (`X-API-Key` obrigatório)

- `GET /status` — retorna estado (`running`, `interval`, `started_at`, `active_anomalies`).
- `POST /start` — inicia a geração (`{"interval": 5}`).
- `POST /stop` — interrompe a geração.
- `POST /anomalies` — aplica anomalia em uma máquina (`{"machine": "TORNO-CNC-01", "type": "pico", "mode": "count", "value": 5}`).
  - Tipos: `sobrecarga`, `pico`, `congelado`, `degradacao`.
  - Modos: `count` (número de leituras) ou `duration` (tempo em segundos).
- `POST /anomalies/clear` — remove anomalia de uma máquina (`{"machine": "TORNO-CNC-01"}`) ou de todas (`{}`).
