import argparse
import hmac
import json
import os
import random
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PROFILES_PATH = Path(__file__).resolve().parent / "profiles.json"
SAO_PAULO_TZ = timezone(timedelta(hours=-3))
VALID_ANOMALY_TYPES = ("sobrecarga", "pico", "congelado", "degradacao")
VALID_ANOMALY_MODES = ("count", "duration")
DEGRADATION_METRICS = {"temperatura", "vibracao", "corrente", "potencia"}


def _clamp(val: float, low: float, high: float) -> float:
    return max(low, min(high, val))


def load_profiles() -> dict:
    with open(PROFILES_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def _urlopen(req: urllib.request.Request, timeout: int = 15):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(req, timeout=timeout)


def fetch_machines(base_url: str, api_key: str) -> list[dict]:
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/machines",
        headers={"X-API-Key": api_key},
        method="GET",
    )
    with _urlopen(req, timeout=15) as resp:
        body = json.loads(resp.read().decode("utf-8"))
        return body.get("machines") or []


def post_reading(base_url: str, api_key: str, payload: dict) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/readings",
        data=data,
        headers={
            "Content-Type": "application/json",
            "X-API-Key": api_key,
        },
        method="POST",
    )
    with _urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


class MachineSimulator:
    """Mantém o estado contínuo de cada máquina para gerar séries realistas (normais ou com anomalia)."""

    def __init__(self, profiles: dict) -> None:
        self.profiles = profiles
        self.state: dict[str, dict] = {}

    def step_machine(
        self,
        machine: dict,
        elapsed_sec: float,
        anomaly: dict | None = None,
    ) -> dict:
        code = machine["code"].upper()
        type_code = (machine.get("type_code") or "DEFAULT").upper()
        profile = self.profiles.get(type_code) or self.profiles["DEFAULT"]

        if code not in self.state:
            initial_values = {}
            for metric_code, cfg in profile.items():
                if cfg.get("mode") == "cumulative":
                    initial_values[metric_code] = float(cfg.get("start", 0.0))
                else:
                    initial_values[metric_code] = float(cfg["baseline"])
            self.state[code] = {
                "load": random.uniform(-0.3, 0.3),
                "values": initial_values,
            }

        m_state = self.state[code]
        load = _clamp(
            m_state["load"] + (-0.15 * m_state["load"]) + random.gauss(0.0, 0.25),
            -1.0,
            1.0,
        )
        m_state["load"] = load

        now_iso = datetime.now(SAO_PAULO_TZ).isoformat()
        anomaly_type = anomaly["type"] if anomaly else None
        readings = {}

        for metric_code, cfg in profile.items():
            current = m_state["values"].get(metric_code)
            if current is None:
                current = float(cfg.get("start", cfg.get("baseline", 0.0)))

            if cfg.get("mode") == "cumulative":
                rate = float(cfg.get("rate_per_sec", 0.1))
                delta = max(0.0, elapsed_sec * rate * random.uniform(0.92, 1.08))
                new_val = round(current + delta, 2)
            else:
                baseline = float(cfg["baseline"])
                load_sens = float(cfg.get("load_sens", 0.1))
                theta = float(cfg.get("theta", 0.2))
                noise = float(cfg.get("noise", 0.1))
                min_v = float(cfg["min"])
                max_v = float(cfg["max"])

                if anomaly_type == "congelado":
                    new_val = round(current, 2)
                elif anomaly_type == "sobrecarga":
                    target = baseline * 1.38 * (1.0 + abs(load) * load_sens)
                    raw_val = current + theta * (target - current) + random.gauss(0.0, noise * 1.5)
                    new_val = round(_clamp(raw_val, min_v, max_v * 1.6), 2)
                elif anomaly_type == "pico":
                    spike = baseline * random.uniform(1.55, 1.85) + random.gauss(0.0, noise)
                    new_val = round(_clamp(spike, min_v, max_v * 2.0), 2)
                elif anomaly_type == "degradacao" and metric_code in DEGRADATION_METRICS:
                    drift = anomaly["step"] * 0.08 * baseline
                    target = baseline * (1.0 + load * load_sens) + drift
                    raw_val = current + theta * (target - current) + random.gauss(0.0, noise * 1.2)
                    new_val = round(_clamp(raw_val, min_v, max_v * 2.0), 2)
                else:
                    target = baseline * (1.0 + load * load_sens)
                    raw_val = current + theta * (target - current) + random.gauss(0.0, noise)
                    new_val = round(_clamp(raw_val, min_v, max_v), 2)

            m_state["values"][metric_code] = new_val
            readings[metric_code] = {
                "source": "SENSOR_SIMULADO",
                "timestamp": now_iso,
                "unit": cfg["unit"],
                "value": new_val,
            }

        meta = (
            {"mode": "anomaly", "anomaly_type": anomaly_type, "simulator": "v2"}
            if anomaly_type
            else {"mode": "normal", "simulator": "v2"}
        )

        return {
            "data": {
                "machine": machine["code"],
                "readings": readings,
            },
            "meta": meta,
            "success": True,
        }


class SimulatorEngine:
    """Controla a thread de geração em segundo plano e anomalias por máquina."""

    def __init__(self, target_url: str, api_key: str, default_interval: float = 5.0) -> None:
        self.target_url = target_url.rstrip("/")
        self.api_key = api_key
        self.interval = max(1.0, float(default_interval))
        self._lock = threading.Lock()
        self._stop_event: threading.Event | None = None
        self._thread: threading.Thread | None = None
        self._started_at: str | None = None
        self._anomalies: dict[str, dict] = {}
        self._sim = MachineSimulator(load_profiles())

    def _prune_expired_unlocked(self, now_mono: float | None = None) -> None:
        now_m = now_mono if now_mono is not None else time.monotonic()
        expired = [
            code
            for code, cfg in self._anomalies.items()
            if cfg["mode"] == "duration" and now_m >= cfg["expires_mono"]
        ]
        for code in expired:
            del self._anomalies[code]

    def start(
        self,
        interval: float | None = None,
        target_url: str | None = None,
        initial_delay: float = 0.0,
    ) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            if interval is not None:
                self.interval = max(1.0, min(3600.0, float(interval)))
            if target_url:
                self.target_url = target_url.rstrip("/")
            stop_event = threading.Event()
            self._stop_event = stop_event
            self._started_at = datetime.now(SAO_PAULO_TZ).strftime("%d/%m/%Y %H:%M:%S")
            self._thread = threading.Thread(
                target=self._loop,
                args=(stop_event, max(0.0, float(initial_delay))),
                daemon=True,
            )
            self._thread.start()
            return True

    def stop(self) -> bool:
        with self._lock:
            if self._stop_event is not None:
                self._stop_event.set()
            if self._thread is None or not self._thread.is_alive():
                self._thread = None
                self._stop_event = None
                self._started_at = None
                return False
            thread = self._thread
            self._thread = None
            self._stop_event = None
            self._started_at = None

        thread.join(timeout=3)
        return True

    def set_anomaly(self, machine_code: str, anomaly_type: str, mode: str, value: float) -> dict:
        code = (machine_code or "").strip().upper()
        if not code:
            raise ValueError("Campo 'machine' é obrigatório.")
        if anomaly_type not in VALID_ANOMALY_TYPES:
            raise ValueError(f"Tipo inválido. Use: {', '.join(VALID_ANOMALY_TYPES)}.")
        if mode not in VALID_ANOMALY_MODES:
            raise ValueError("Modo inválido. Use 'count' ou 'duration'.")

        num = float(value)
        if num < 1:
            raise ValueError("Valor deve ser maior ou igual a 1.")

        with self._lock:
            if mode == "count":
                entry = {
                    "type": anomaly_type,
                    "mode": "count",
                    "remaining": int(round(num)),
                    "step": 0,
                    "expires_mono": None,
                    "expires_at": None,
                }
            else:
                now_m = time.monotonic()
                expires_dt = datetime.now(SAO_PAULO_TZ) + timedelta(seconds=num)
                entry = {
                    "type": anomaly_type,
                    "mode": "duration",
                    "remaining": None,
                    "step": 0,
                    "expires_mono": now_m + num,
                    "expires_at": expires_dt.strftime("%d/%m/%Y %H:%M:%S"),
                }
            self._anomalies[code] = entry
        return self.status()

    def clear_anomaly(self, machine_code: str | None = None) -> dict:
        with self._lock:
            if machine_code:
                self._anomalies.pop(machine_code.strip().upper(), None)
            else:
                self._anomalies.clear()
        return self.status()

    def status(self) -> dict:
        with self._lock:
            now_m = time.monotonic()
            self._prune_expired_unlocked(now_m)
            running = self._thread is not None and self._thread.is_alive()
            active_anomalies = {}
            for code, cfg in self._anomalies.items():
                rem_sec = None
                if cfg["mode"] == "duration" and cfg["expires_mono"] is not None:
                    rem_sec = max(0, int(round(cfg["expires_mono"] - now_m)))
                active_anomalies[code] = {
                    "type": cfg["type"],
                    "mode": cfg["mode"],
                    "remaining": cfg["remaining"],
                    "remaining_seconds": rem_sec,
                    "expires_at": cfg["expires_at"],
                }
            return {
                "running": running,
                "interval": self.interval,
                "started_at": self._started_at if running else None,
                "target_url": self.target_url,
                "active_anomalies": active_anomalies,
            }

    def _next_payload(self, machine: dict, elapsed_sec: float) -> dict:
        code = machine["code"].upper()
        with self._lock:
            self._prune_expired_unlocked()
            anomaly_cfg = self._anomalies.get(code)
            anomaly_snapshot = None
            if anomaly_cfg is not None:
                anomaly_cfg["step"] += 1
                anomaly_snapshot = {
                    "type": anomaly_cfg["type"],
                    "step": anomaly_cfg["step"],
                }
                if anomaly_cfg["mode"] == "count":
                    anomaly_cfg["remaining"] -= 1
                    if anomaly_cfg["remaining"] <= 0:
                        del self._anomalies[code]

            return self._sim.step_machine(machine, elapsed_sec, anomaly=anomaly_snapshot)

    def _loop(self, stop_event: threading.Event, initial_delay: float = 0.0) -> None:
        if initial_delay > 0 and stop_event.wait(initial_delay):
            return
        last_tick = time.monotonic()
        next_tick = last_tick
        while not stop_event.is_set():
            cycle_start = time.monotonic()
            elapsed = max(0.5, cycle_start - last_tick)
            last_tick = cycle_start
            next_tick = cycle_start + self.interval
            try:
                machines = fetch_machines(self.target_url, self.api_key)
                for machine in machines:
                    if stop_event.is_set():
                        break
                    payload = self._next_payload(machine, elapsed)
                    post_reading(self.target_url, self.api_key, payload)
            except urllib.error.HTTPError as exc:
                if exc.code == 409:
                    # Simulador foi desligado no banco por outro worker/instância
                    stop_event.set()
                    break
                print(f"[simulator] aviso na comunicacao com Flask: {exc}", file=sys.stderr, flush=True)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                print(f"[simulator] aviso na comunicacao com Flask: {exc}", file=sys.stderr, flush=True)

            wait_time = next_tick - time.monotonic()
            if wait_time > 0:
                stop_event.wait(wait_time)


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


def make_control_handler(engine: SimulatorEngine, api_key: str):
    class ControlHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send_json(self, code: int, body: dict) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            provided = self.headers.get("X-API-Key", "")
            if not provided or not hmac.compare_digest(provided, api_key):
                self._send_json(401, {"success": False, "error": "Invalid or missing API key"})
                return False
            return True

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8")
            try:
                parsed = json.loads(raw)
                return parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                return {}

        def do_GET(self):
            if not self._check_auth():
                return
            if self.path == "/status":
                self._send_json(200, {"success": True, **engine.status()})
            else:
                self._send_json(404, {"success": False, "error": "Not found"})

        def do_POST(self):
            if not self._check_auth():
                return
            body = self._read_json()

            if self.path == "/start":
                interval = body.get("interval")
                try:
                    interval_val = float(interval) if interval is not None else None
                except (TypeError, ValueError):
                    self._send_json(400, {"success": False, "error": "Intervalo inválido"})
                    return
                started = engine.start(interval_val)
                self._send_json(200, {"success": True, "started": started, **engine.status()})
            elif self.path == "/stop":
                stopped = engine.stop()
                self._send_json(200, {"success": True, "stopped": stopped, **engine.status()})
            elif self.path == "/anomalies":
                try:
                    status = engine.set_anomaly(
                        machine_code=body.get("machine", ""),
                        anomaly_type=body.get("type", ""),
                        mode=body.get("mode", ""),
                        value=body.get("value", 0),
                    )
                    self._send_json(200, {"success": True, **status})
                except (TypeError, ValueError) as exc:
                    self._send_json(400, {"success": False, "error": str(exc)})
            elif self.path == "/anomalies/clear":
                machine = body.get("machine") or None
                status = engine.clear_anomaly(machine)
                self._send_json(200, {"success": True, **status})
            else:
                self._send_json(404, {"success": False, "error": "Not found"})

    return ControlHandler


def main() -> None:
    parser = argparse.ArgumentParser(description="Gerador de dados simulados (projeto independente)")
    parser.add_argument("--target-url", default=os.environ.get("TARGET_URL", "http://127.0.0.1:5000"))
    parser.add_argument("--control-host", default="127.0.0.1")
    parser.add_argument("--control-port", type=int, default=int(os.environ.get("CONTROL_PORT", "5001")))
    parser.add_argument("--api-key", default=os.environ.get("API_KEY", "dev-api-key-change-me"))
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("--autostart", action="store_true", help="Inicia enviando dados automaticamente")
    args = parser.parse_args()

    engine = SimulatorEngine(args.target_url, args.api_key, default_interval=args.interval)
    if args.autostart:
        engine.start(args.interval)

    server = ReusableThreadingHTTPServer(
        (args.control_host, args.control_port),
        make_control_handler(engine, args.api_key),
    )

    def _shutdown(_signum, _frame):
        engine.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    print(
        f"[simulator] Controle HTTP em http://{args.control_host}:{args.control_port} -> "
        f"Flask em {args.target_url} (autostart={args.autostart})",
        flush=True,
    )
    try:
        server.serve_forever()
    finally:
        engine.stop()
        server.server_close()


if __name__ == "__main__":
    main()
