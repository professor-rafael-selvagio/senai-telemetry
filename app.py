import atexit
import hmac
import json
import os
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

from flask import (
    Flask,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

from db import (
    get_connection,
    get_simulator_state,
    ingest_machine_json,
    init_db,
    log_audit,
    save_simulator_state,
)
from GeradorDeDados.simulator import SimulatorEngine

SAO_PAULO_TZ = timezone(timedelta(hours=-3))


def create_app(db_path: Path | str | None = None, auto_resume: bool | None = None) -> Flask:
    app = Flask(__name__)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev-secret-key-change-me")
    app.config["DB_PATH"] = db_path
    app.config["API_KEY"] = os.environ.get("API_KEY", "dev-api-key-change-me")

    default_target = (
        os.environ.get("SIMULATOR_TARGET_URL")
        or f"http://127.0.0.1:{os.environ.get('PORT', '5000')}"
    )
    sim_engine = SimulatorEngine(default_target, app.config["API_KEY"])
    app.extensions["simulator"] = sim_engine
    atexit.register(sim_engine.stop)

    init_db(db_path)

    if auto_resume is None:
        if os.environ.get("DISABLE_SIMULATOR_AUTORESUME") == "1":
            auto_resume = False
        elif __name__ == "__main__" and os.environ.get("WERKZEUG_RUN_MAIN") != "true":
            auto_resume = False
        else:
            auto_resume = True

    if auto_resume:
        conn = get_connection(db_path)
        try:
            was_running, saved_interval = get_simulator_state(conn)
            sim_engine.interval = saved_interval
            if was_running:
                sim_engine.start(
                    interval=saved_interval,
                    target_url=default_target,
                    initial_delay=1.5,
                )
                log_audit(
                    conn,
                    user_id=None,
                    user_email="system",
                    action="SIMULATOR_AUTO_RESUME",
                    entity_type="simulator",
                    entity_id="integrated",
                    details={"interval": saved_interval, "target_url": default_target},
                )
                conn.commit()
        finally:
            conn.close()

    @app.before_request
    def load_db_and_user():
        g.db = get_connection(app.config["DB_PATH"])
        user_id = session.get("user_id")
        if user_id:
            g.user = g.db.execute(
                """
                SELECT u.*, un.name AS unit_name, un.code AS unit_code, st.code AS state_code
                FROM users u
                LEFT JOIN units un ON un.id = u.unit_id
                LEFT JOIN states st ON st.id = un.state_id
                WHERE u.id = ? AND u.is_active = TRUE
                """,
                (user_id,),
            ).fetchone()
            if g.user is None:
                session.clear()
        else:
            g.user = None

    @app.teardown_appcontext
    def close_db(_exc):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    def login_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if g.user is None:
                return redirect(url_for("login"))
            return view(*args, **kwargs)

        return wrapped

    def role_required(*roles):
        def decorator(view):
            @wraps(view)
            def wrapped(*args, **kwargs):
                if g.user is None:
                    return redirect(url_for("login"))
                if g.user["role"] not in roles:
                    log_audit(
                        g.db,
                        user_id=g.user["id"],
                        user_email=g.user["email"],
                        action="ACCESS_DENIED",
                        entity_type="route",
                        entity_id=request.path,
                        details={"required_roles": list(roles), "user_role": g.user["role"]},
                        ip_address=request.remote_addr,
                        user_agent=request.headers.get("User-Agent"),
                    )
                    g.db.commit()
                    abort(403)
                return view(*args, **kwargs)

            return wrapped

        return decorator

    def _can_access_machine(machine_row) -> bool:
        if g.user["role"] == "admin":
            return True
        return g.user["unit_id"] is not None and machine_row["unit_id"] == g.user["unit_id"]

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if g.user is not None:
            return redirect(url_for("dashboard"))

        if request.method == "POST":
            email = (request.form.get("email") or "").strip().lower()
            password = request.form.get("password") or ""

            user = g.db.execute(
                "SELECT * FROM users WHERE LOWER(email) = ? AND is_active = TRUE",
                (email,),
            ).fetchone()

            if user and check_password_hash(user["password_hash"], password):
                session["user_id"] = user["id"]
                log_audit(
                    g.db,
                    user_id=user["id"],
                    user_email=user["email"],
                    action="LOGIN_SUCCESS",
                    entity_type="auth",
                    entity_id=user["id"],
                    details={"role": user["role"]},
                    ip_address=request.remote_addr,
                    user_agent=request.headers.get("User-Agent"),
                )
                g.db.commit()
                flash("Login realizado com sucesso.", "success")
                return redirect(url_for("dashboard"))

            log_audit(
                g.db,
                user_id=user["id"] if user else None,
                user_email=email,
                action="LOGIN_FAILED",
                entity_type="auth",
                entity_id=user["id"] if user else None,
                details={"reason": "invalid_credentials"},
                ip_address=request.remote_addr,
                user_agent=request.headers.get("User-Agent"),
            )
            g.db.commit()
            flash("E-mail ou senha inválidos.", "error")

        return render_template("login.html")

    @app.route("/logout", methods=["GET", "POST"])
    def logout():
        if g.user is not None:
            log_audit(
                g.db,
                user_id=g.user["id"],
                user_email=g.user["email"],
                action="LOGOUT",
                entity_type="auth",
                entity_id=g.user["id"],
                ip_address=request.remote_addr,
                user_agent=request.headers.get("User-Agent"),
            )
            g.db.commit()
        session.clear()
        flash("Sessão encerrada.", "info")
        resp = redirect(url_for("login"))
        resp.delete_cookie(app.config.get("SESSION_COOKIE_NAME", "session"))
        return resp

    @app.route("/")
    @login_required
    def dashboard():
        if g.user["role"] == "admin":
            machines = g.db.execute(
                """
                SELECT m.*, sc.name AS sector_name, un.name AS unit_name,
                       st.code AS state_code, mt.name AS type_name,
                       (SELECT COUNT(*) FROM readings r WHERE r.machine_id = m.id) AS reading_count
                FROM machines m
                JOIN sectors sc ON sc.id = m.sector_id
                JOIN units un ON un.id = sc.unit_id
                JOIN states st ON st.id = un.state_id
                LEFT JOIN machine_types mt ON mt.id = m.machine_type_id
                ORDER BY m.created_at DESC, m.id DESC
                """
            ).fetchall()
            sectors = g.db.execute(
                """
                SELECT sc.*, un.name AS unit_name, st.code AS state_code
                FROM sectors sc
                JOIN units un ON un.id = sc.unit_id
                JOIN states st ON st.id = un.state_id
                WHERE sc.is_active = TRUE
                ORDER BY un.name, sc.name
                """
            ).fetchall()
        else:
            machines = g.db.execute(
                """
                SELECT m.*, sc.name AS sector_name, un.name AS unit_name,
                       st.code AS state_code, mt.name AS type_name,
                       (SELECT COUNT(*) FROM readings r WHERE r.machine_id = m.id) AS reading_count
                FROM machines m
                JOIN sectors sc ON sc.id = m.sector_id
                JOIN units un ON un.id = sc.unit_id
                JOIN states st ON st.id = un.state_id
                LEFT JOIN machine_types mt ON mt.id = m.machine_type_id
                WHERE sc.unit_id = ?
                ORDER BY m.created_at DESC, m.id DESC
                """,
                (g.user["unit_id"],),
            ).fetchall()
            sectors = g.db.execute(
                """
                SELECT sc.*, un.name AS unit_name, st.code AS state_code
                FROM sectors sc
                JOIN units un ON un.id = sc.unit_id
                JOIN states st ON st.id = un.state_id
                WHERE sc.unit_id = ? AND sc.is_active = TRUE
                ORDER BY sc.name
                """,
                (g.user["unit_id"],),
            ).fetchall()

        machine_types = g.db.execute("SELECT * FROM machine_types ORDER BY name").fetchall()
        return render_template(
            "dashboard.html",
            machines=machines,
            sectors=sectors,
            machine_types=machine_types,
        )

    @app.route("/machines", methods=["POST"])
    @login_required
    def create_machine():
        code = (request.form.get("code") or "").strip().upper()
        name = (request.form.get("name") or "").strip()
        location = (request.form.get("location") or "").strip()
        machine_type_id = request.form.get("machine_type_id") or None
        sector_id = request.form.get("sector_id", type=int)

        if not code or not name or not sector_id:
            flash("Código, nome e setor são obrigatórios.", "error")
            return redirect(url_for("dashboard"))

        sector = g.db.execute("SELECT * FROM sectors WHERE id = ?", (sector_id,)).fetchone()
        if not sector:
            flash("Setor inválido.", "error")
            return redirect(url_for("dashboard"))

        if g.user["role"] != "admin" and sector["unit_id"] != g.user["unit_id"]:
            abort(403)

        existing = g.db.execute("SELECT id FROM machines WHERE code = ?", (code,)).fetchone()
        if existing:
            flash(f"Já existe uma máquina com o código {code}.", "error")
            return redirect(url_for("dashboard"))

        cur = g.db.execute(
            """
            INSERT INTO machines (sector_id, machine_type_id, code, name, location, created_by)
            VALUES (?, ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (sector_id, machine_type_id, code, name, location, g.user["id"]),
        )
        machine_id = cur.fetchone()["id"]

        log_audit(
            g.db,
            user_id=g.user["id"],
            user_email=g.user["email"],
            action="CREATE_MACHINE",
            entity_type="machine",
            entity_id=machine_id,
            details={"code": code, "name": name, "sector_id": sector_id, "location": location},
            ip_address=request.remote_addr,
            user_agent=request.headers.get("User-Agent"),
        )
        g.db.commit()
        flash(f"Máquina {code} cadastrada com sucesso.", "success")
        return redirect(url_for("machine_detail", machine_id=machine_id))

    @app.route("/machines/<int:machine_id>/edit", methods=["POST"])
    @login_required
    def edit_machine(machine_id: int):
        machine = g.db.execute(
            """
            SELECT m.*, sc.unit_id
            FROM machines m
            JOIN sectors sc ON sc.id = m.sector_id
            WHERE m.id = ?
            """,
            (machine_id,),
        ).fetchone()
        if not machine:
            abort(404)
        if not _can_access_machine(machine):
            abort(403)

        code = (request.form.get("code") or "").strip().upper()
        name = (request.form.get("name") or "").strip()
        location = (request.form.get("location") or "").strip()
        machine_type_id = request.form.get("machine_type_id") or None
        sector_id = request.form.get("sector_id", type=int)

        if not code or not name or not sector_id:
            flash("Código, nome e setor são obrigatórios.", "error")
            return redirect(url_for("dashboard"))

        sector = g.db.execute("SELECT * FROM sectors WHERE id = ?", (sector_id,)).fetchone()
        if not sector:
            flash("Setor inválido.", "error")
            return redirect(url_for("dashboard"))
        if g.user["role"] != "admin" and sector["unit_id"] != g.user["unit_id"]:
            abort(403)

        conflict = g.db.execute(
            "SELECT id FROM machines WHERE code = ? AND id != ?",
            (code, machine_id),
        ).fetchone()
        if conflict:
            flash(f"Já existe outra máquina com o código {code}.", "error")
            return redirect(url_for("dashboard"))

        g.db.execute(
            """
            UPDATE machines
            SET sector_id = ?, machine_type_id = ?, code = ?, name = ?, location = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (sector_id, machine_type_id, code, name, location, machine_id),
        )
        log_audit(
            g.db,
            user_id=g.user["id"],
            user_email=g.user["email"],
            action="UPDATE_MACHINE",
            entity_type="machine",
            entity_id=machine_id,
            details={"code": code, "name": name, "sector_id": sector_id, "location": location},
            ip_address=request.remote_addr,
            user_agent=request.headers.get("User-Agent"),
        )
        g.db.commit()
        flash(f"Máquina {code} atualizada.", "success")
        return redirect(url_for("dashboard"))

    @app.route("/machines/<int:machine_id>/delete", methods=["POST"])
    @login_required
    def delete_machine(machine_id: int):
        machine = g.db.execute(
            """
            SELECT m.*, sc.unit_id
            FROM machines m
            JOIN sectors sc ON sc.id = m.sector_id
            WHERE m.id = ?
            """,
            (machine_id,),
        ).fetchone()
        if not machine:
            abort(404)
        if not _can_access_machine(machine):
            abort(403)

        g.db.execute("DELETE FROM machines WHERE id = ?", (machine_id,))
        log_audit(
            g.db,
            user_id=g.user["id"],
            user_email=g.user["email"],
            action="DELETE_MACHINE",
            entity_type="machine",
            entity_id=machine_id,
            details={"code": machine["code"], "name": machine["name"]},
            ip_address=request.remote_addr,
            user_agent=request.headers.get("User-Agent"),
        )
        g.db.commit()
        flash(f"Máquina {machine['code']} excluída.", "success")
        return redirect(url_for("dashboard"))

    def _to_iso(val) -> str:
        if isinstance(val, datetime):
            return val.isoformat()
        return str(val) if val is not None else ""

    def _order_recorded_at(col: str = "r.recorded_at") -> str:
        return f"{col} DESC" if g.db.is_postgres else f"COALESCE(julianday({col}), 0) DESC"

    def _fmt_ts(iso_val) -> str:
        iso_str = _to_iso(iso_val)
        try:
            dt = datetime.fromisoformat(iso_str)
            if dt.tzinfo is not None:
                dt = dt.astimezone(SAO_PAULO_TZ)
            return dt.strftime("%d/%m/%Y %H:%M:%S")
        except ValueError:
            return iso_str

    def _ts_sort_key(iso_val):
        iso_str = _to_iso(iso_val)
        try:
            dt = datetime.fromisoformat(iso_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=SAO_PAULO_TZ)
            return (1, dt.astimezone(timezone.utc).timestamp(), iso_str)
        except ValueError:
            return (0, 0.0, iso_str)

    def _build_machine_detail_data(machine_id: int, limit: int) -> dict:
        ord_plain = _order_recorded_at("recorded_at")
        ord_r = _order_recorded_at("r.recorded_at")
        readings = g.db.execute(
            f"""
            WITH latest_slots AS (
                SELECT recorded_at, source
                FROM readings
                WHERE machine_id = ?
                GROUP BY recorded_at, source
                ORDER BY {ord_plain}, MAX(id) DESC
                LIMIT ?
            )
            SELECT r.id, r.value, r.unit, r.source, r.recorded_at,
                   mt.code AS metric_code, mt.name AS metric_name
            FROM readings r
            JOIN latest_slots ls ON r.recorded_at = ls.recorded_at AND r.source = ls.source
            JOIN metrics mt ON mt.id = r.metric_id
            WHERE r.machine_id = ?
            ORDER BY {ord_r}, r.id DESC
            """,
            (machine_id, limit, machine_id),
        ).fetchall()

        # Resumo estatístico por métrica (último valor, mín, méd, máx, total)
        metric_stats_rows = g.db.execute(
            """
            SELECT mt.code, mt.name, r.unit,
                   MIN(r.value) AS min_val,
                   AVG(r.value) AS avg_val,
                   MAX(r.value) AS max_val,
                   COUNT(*) AS total
            FROM readings r
            JOIN metrics mt ON mt.id = r.metric_id
            WHERE r.machine_id = ?
            GROUP BY mt.id, mt.code, mt.name, r.unit
            ORDER BY mt.name
            """,
            (machine_id,),
        ).fetchall()

        latest_by_metric = {}
        for r in readings:
            if r["metric_code"] not in latest_by_metric:
                latest_by_metric[r["metric_code"]] = {
                    "value": r["value"],
                    "recorded_at": _fmt_ts(r["recorded_at"]),
                }

        metric_summaries = []
        for row in metric_stats_rows:
            latest = latest_by_metric.get(row["code"], {})
            metric_summaries.append(
                {
                    "code": row["code"],
                    "name": row["name"],
                    "unit": row["unit"],
                    "min_val": round(row["min_val"], 2),
                    "avg_val": round(row["avg_val"], 2),
                    "max_val": round(row["max_val"], 2),
                    "total": row["total"],
                    "latest_val": latest.get("value"),
                    "latest_at": latest.get("recorded_at"),
                }
            )

        # Série temporal (ordem cronológica) para o gráfico interativo
        chart_series = {}
        for r in reversed(readings):
            code = r["metric_code"]
            if code not in chart_series:
                chart_series[code] = {
                    "name": r["metric_name"],
                    "unit": r["unit"],
                    "points": [],
                }
            chart_series[code]["points"].append(
                {
                    "ts": _to_iso(r["recorded_at"]),
                    "label": _fmt_ts(r["recorded_at"]),
                    "value": r["value"],
                }
            )

        # Tabela agrupada por timestamp + origem (1 linha por coleta)
        grouped_columns = [
            {"code": m["code"], "name": m["name"], "unit": m["unit"]}
            for m in metric_summaries
        ]
        grouped_map = {}
        for r in readings:
            r_ts = _to_iso(r["recorded_at"])
            key = (r_ts, r["source"])
            if key not in grouped_map:
                grouped_map[key] = {
                    "recorded_at": r_ts,
                    "formatted_at": _fmt_ts(r_ts),
                    "source": r["source"],
                    "values": {},
                }
            grouped_map[key]["values"][r["metric_code"]] = r["value"]

        grouped_rows = sorted(
            grouped_map.values(),
            key=lambda row: _ts_sort_key(row["recorded_at"]),
            reverse=True,
        )

        raw_readings = [
            {
                "id": r["id"],
                "metric_code": r["metric_code"],
                "metric_name": r["metric_name"],
                "value": r["value"],
                "unit": r["unit"],
                "source": r["source"],
                "recorded_at": _to_iso(r["recorded_at"]),
            }
            for r in readings
        ]

        return {
            "readings": raw_readings,
            "metric_summaries": metric_summaries,
            "chart_series": chart_series,
            "grouped_columns": grouped_columns,
            "grouped_rows": grouped_rows,
            "updated_at": datetime.now(SAO_PAULO_TZ).strftime("%H:%M:%S"),
        }

    def _parse_limit(raw: str | None, default: int = 20) -> int:
        try:
            return max(1, min(500, int(raw or default)))
        except ValueError:
            return default

    @app.route("/machines/<int:machine_id>")
    @login_required
    def machine_detail(machine_id: int):
        machine = g.db.execute(
            """
            SELECT m.*, sc.name AS sector_name, sc.unit_id AS unit_id,
                   un.name AS unit_name, un.code AS unit_code,
                   st.code AS state_code, st.name AS state_name,
                   mt.name AS type_name
            FROM machines m
            JOIN sectors sc ON sc.id = m.sector_id
            JOIN units un ON un.id = sc.unit_id
            JOIN states st ON st.id = un.state_id
            LEFT JOIN machine_types mt ON mt.id = m.machine_type_id
            WHERE m.id = ?
            """,
            (machine_id,),
        ).fetchone()
        if not machine:
            abort(404)
        if not _can_access_machine(machine):
            abort(403)

        limit = _parse_limit(request.args.get("limit"), default=20)
        try:
            refresh = int(request.args.get("refresh", "5"))
        except ValueError:
            refresh = 5
        if refresh not in (0, 3, 5, 10, 30, 60):
            refresh = 5

        metrics = g.db.execute("SELECT * FROM metrics ORDER BY name").fetchall()
        detail_data = _build_machine_detail_data(machine_id, limit)

        return render_template(
            "machine_detail.html",
            machine=machine,
            metrics=metrics,
            limit=limit,
            refresh=refresh,
            readings=detail_data["readings"],
            metric_summaries=detail_data["metric_summaries"],
            chart_series_json=json.dumps(detail_data["chart_series"], ensure_ascii=False),
            grouped_columns=detail_data["grouped_columns"],
            grouped_rows=detail_data["grouped_rows"],
            updated_at=detail_data["updated_at"],
        )

    @app.route("/machines/<int:machine_id>/data")
    @login_required
    def machine_detail_data(machine_id: int):
        machine = g.db.execute(
            """
            SELECT m.id, sc.unit_id
            FROM machines m
            JOIN sectors sc ON sc.id = m.sector_id
            WHERE m.id = ?
            """,
            (machine_id,),
        ).fetchone()
        if not machine:
            return jsonify({"success": False, "error": "Máquina não encontrada"}), 404
        if not _can_access_machine(machine):
            return jsonify({"success": False, "error": "Acesso negado"}), 403

        limit = _parse_limit(request.args.get("limit"), default=20)
        return jsonify({"success": True, **_build_machine_detail_data(machine_id, limit)})

    @app.route("/machines/<int:machine_id>/readings", methods=["POST"])
    @login_required
    def add_reading(machine_id: int):
        machine = g.db.execute(
            """
            SELECT m.*, sc.unit_id
            FROM machines m
            JOIN sectors sc ON sc.id = m.sector_id
            WHERE m.id = ?
            """,
            (machine_id,),
        ).fetchone()
        if not machine:
            abort(404)
        if not _can_access_machine(machine):
            abort(403)

        metric_id = request.form.get("metric_id", type=int)
        value_raw = (request.form.get("value") or "").strip().replace(",", ".")
        source = (request.form.get("source") or "MANUAL").strip()
        recorded_at = (request.form.get("recorded_at") or "").strip()

        if not recorded_at:
            recorded_at = datetime.now(SAO_PAULO_TZ).isoformat()

        metric = g.db.execute("SELECT * FROM metrics WHERE id = ?", (metric_id,)).fetchone()
        if not metric or not value_raw:
            flash("Métrica e valor são obrigatórios.", "error")
            return redirect(url_for("machine_detail", machine_id=machine_id))

        try:
            value = float(value_raw)
        except ValueError:
            flash("Valor numérico inválido.", "error")
            return redirect(url_for("machine_detail", machine_id=machine_id))

        g.db.execute(
            "INSERT INTO machine_metrics (machine_id, metric_id) VALUES (?, ?) ON CONFLICT (machine_id, metric_id) DO NOTHING",
            (machine_id, metric_id),
        )
        cur = g.db.execute(
            """
            INSERT INTO readings (machine_id, metric_id, value, unit, source, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (machine_id, metric_id, value, metric["default_unit"], source, recorded_at),
        )
        reading_id = cur.fetchone()["id"]

        log_audit(
            g.db,
            user_id=g.user["id"],
            user_email=g.user["email"],
            action="CREATE_READING",
            entity_type="reading",
            entity_id=reading_id,
            details={
                "machine_code": machine["code"],
                "metric": metric["code"],
                "value": value,
                "unit": metric["default_unit"],
                "source": source,
            },
            ip_address=request.remote_addr,
            user_agent=request.headers.get("User-Agent"),
        )
        g.db.commit()
        flash("Leitura registrada com sucesso.", "success")
        return redirect(url_for("machine_detail", machine_id=machine_id))

    @app.route("/machines/<int:machine_id>/import-json", methods=["POST"])
    @login_required
    def import_machine_json_route(machine_id: int):
        machine = g.db.execute(
            """
            SELECT m.*, sc.unit_id
            FROM machines m
            JOIN sectors sc ON sc.id = m.sector_id
            WHERE m.id = ?
            """,
            (machine_id,),
        ).fetchone()
        if not machine:
            abort(404)
        if not _can_access_machine(machine):
            abort(403)

        raw_json = (request.form.get("json_payload") or "").strip()
        uploaded_file = request.files.get("json_file")
        if uploaded_file and uploaded_file.filename:
            raw_json = uploaded_file.read().decode("utf-8")

        if not raw_json:
            flash("Envie um arquivo JSON ou cole o conteúdo.", "error")
            return redirect(url_for("machine_detail", machine_id=machine_id))

        try:
            payload = json.loads(raw_json)
            _, inserted = ingest_machine_json(
                g.db,
                payload,
                sector_id=machine["sector_id"],
                user_id=g.user["id"],
                machine_id_override=machine_id,
            )
            log_audit(
                g.db,
                user_id=g.user["id"],
                user_email=g.user["email"],
                action="IMPORT_JSON",
                entity_type="machine",
                entity_id=machine_id,
                details={"machine_code": machine["code"], "readings_inserted": inserted},
                ip_address=request.remote_addr,
                user_agent=request.headers.get("User-Agent"),
            )
            g.db.commit()
            flash(f"JSON importado: {inserted} leitura(s) salva(s).", "success")
        except Exception as exc:
            g.db.rollback()
            flash(f"Erro ao importar JSON: {exc}", "error")

        return redirect(url_for("machine_detail", machine_id=machine_id))

    @app.route("/states", methods=["GET", "POST"])
    @role_required("admin")
    def states():
        if request.method == "POST":
            code = (request.form.get("code") or "").strip().upper()
            name = (request.form.get("name") or "").strip()

            if not code or not name:
                flash("Sigla e nome do estado são obrigatórios.", "error")
                return redirect(url_for("states"))

            existing = g.db.execute("SELECT id FROM states WHERE code = ?", (code,)).fetchone()
            if existing:
                flash(f"Estado {code} já cadastrado.", "error")
                return redirect(url_for("states"))

            cur = g.db.execute("INSERT INTO states (code, name) VALUES (?, ?) RETURNING id", (code, name))
            state_id = cur.fetchone()["id"]

            log_audit(
                g.db,
                user_id=g.user["id"],
                user_email=g.user["email"],
                action="CREATE_STATE",
                entity_type="state",
                entity_id=state_id,
                details={"code": code, "name": name},
                ip_address=request.remote_addr,
                user_agent=request.headers.get("User-Agent"),
            )
            g.db.commit()
            flash(f"Estado {name} ({code}) cadastrado.", "success")
            return redirect(url_for("states"))

        all_states = g.db.execute(
            """
            SELECT st.*,
                   (SELECT COUNT(*) FROM units u WHERE u.state_id = st.id) AS unit_count
            FROM states st
            ORDER BY st.name
            """
        ).fetchall()
        return render_template("states.html", states=all_states)

    @app.route("/states/<int:state_id>/edit", methods=["POST"])
    @role_required("admin")
    def edit_state(state_id: int):
        state = g.db.execute("SELECT * FROM states WHERE id = ?", (state_id,)).fetchone()
        if not state:
            abort(404)

        code = (request.form.get("code") or "").strip().upper()
        name = (request.form.get("name") or "").strip()
        if not code or not name:
            flash("Sigla e nome do estado são obrigatórios.", "error")
            return redirect(url_for("states"))

        conflict = g.db.execute(
            "SELECT id FROM states WHERE code = ? AND id != ?",
            (code, state_id),
        ).fetchone()
        if conflict:
            flash(f"Já existe outro estado com a sigla {code}.", "error")
            return redirect(url_for("states"))

        g.db.execute(
            "UPDATE states SET code = ?, name = ? WHERE id = ?",
            (code, name, state_id),
        )
        log_audit(
            g.db,
            user_id=g.user["id"],
            user_email=g.user["email"],
            action="UPDATE_STATE",
            entity_type="state",
            entity_id=state_id,
            details={"code": code, "name": name},
            ip_address=request.remote_addr,
            user_agent=request.headers.get("User-Agent"),
        )
        g.db.commit()
        flash(f"Estado {code} atualizado.", "success")
        return redirect(url_for("states"))

    @app.route("/states/<int:state_id>/delete", methods=["POST"])
    @role_required("admin")
    def delete_state(state_id: int):
        state = g.db.execute("SELECT * FROM states WHERE id = ?", (state_id,)).fetchone()
        if not state:
            abort(404)

        has_units = g.db.execute(
            "SELECT COUNT(*) FROM units WHERE state_id = ?", (state_id,)
        ).fetchone()[0]
        if has_units:
            flash("Não é possível excluir um estado que possui unidades vinculadas.", "error")
            return redirect(url_for("states"))

        g.db.execute("DELETE FROM states WHERE id = ?", (state_id,))
        log_audit(
            g.db,
            user_id=g.user["id"],
            user_email=g.user["email"],
            action="DELETE_STATE",
            entity_type="state",
            entity_id=state_id,
            details={"code": state["code"], "name": state["name"]},
            ip_address=request.remote_addr,
            user_agent=request.headers.get("User-Agent"),
        )
        g.db.commit()
        flash(f"Estado {state['code']} excluído.", "success")
        return redirect(url_for("states"))

    @app.route("/units", methods=["GET", "POST"])
    @role_required("admin")
    def units():
        if request.method == "POST":
            state_id = request.form.get("state_id", type=int)
            code = (request.form.get("code") or "").strip().upper()
            name = (request.form.get("name") or "").strip()
            city = (request.form.get("city") or "").strip()

            if not state_id or not code or not name:
                flash("Estado, código e nome da unidade são obrigatórios.", "error")
                return redirect(url_for("units"))

            existing = g.db.execute("SELECT id FROM units WHERE code = ?", (code,)).fetchone()
            if existing:
                flash(f"Já existe uma unidade com o código {code}.", "error")
                return redirect(url_for("units"))

            cur = g.db.execute(
                "INSERT INTO units (state_id, code, name, city) VALUES (?, ?, ?, ?) RETURNING id",
                (state_id, code, name, city),
            )
            unit_id = cur.fetchone()["id"]

            log_audit(
                g.db,
                user_id=g.user["id"],
                user_email=g.user["email"],
                action="CREATE_UNIT",
                entity_type="unit",
                entity_id=unit_id,
                details={"state_id": state_id, "code": code, "name": name, "city": city},
                ip_address=request.remote_addr,
                user_agent=request.headers.get("User-Agent"),
            )
            g.db.commit()
            flash(f"Unidade {name} cadastrada.", "success")
            return redirect(url_for("units"))

        all_states = g.db.execute("SELECT * FROM states ORDER BY name").fetchall()
        all_units = g.db.execute(
            """
            SELECT u.*, st.code AS state_code, st.name AS state_name,
                   (SELECT COUNT(*) FROM sectors sc WHERE sc.unit_id = u.id) AS sector_count,
                   (SELECT COUNT(*) FROM users us WHERE us.unit_id = u.id) AS user_count
            FROM units u
            JOIN states st ON st.id = u.state_id
            ORDER BY u.name
            """
        ).fetchall()
        return render_template("units.html", units=all_units, states=all_states)

    @app.route("/units/<int:unit_id>/edit", methods=["POST"])
    @role_required("admin")
    def edit_unit(unit_id: int):
        unit = g.db.execute("SELECT * FROM units WHERE id = ?", (unit_id,)).fetchone()
        if not unit:
            abort(404)

        state_id = request.form.get("state_id", type=int)
        code = (request.form.get("code") or "").strip().upper()
        name = (request.form.get("name") or "").strip()
        city = (request.form.get("city") or "").strip()
        if not state_id or not code or not name:
            flash("Estado, código e nome da unidade são obrigatórios.", "error")
            return redirect(url_for("units"))

        conflict = g.db.execute(
            "SELECT id FROM units WHERE code = ? AND id != ?",
            (code, unit_id),
        ).fetchone()
        if conflict:
            flash(f"Já existe outra unidade com o código {code}.", "error")
            return redirect(url_for("units"))

        g.db.execute(
            "UPDATE units SET state_id = ?, code = ?, name = ?, city = ? WHERE id = ?",
            (state_id, code, name, city, unit_id),
        )
        log_audit(
            g.db,
            user_id=g.user["id"],
            user_email=g.user["email"],
            action="UPDATE_UNIT",
            entity_type="unit",
            entity_id=unit_id,
            details={"state_id": state_id, "code": code, "name": name, "city": city},
            ip_address=request.remote_addr,
            user_agent=request.headers.get("User-Agent"),
        )
        g.db.commit()
        flash(f"Unidade {code} atualizada.", "success")
        return redirect(url_for("units"))

    @app.route("/units/<int:unit_id>/delete", methods=["POST"])
    @role_required("admin")
    def delete_unit(unit_id: int):
        unit = g.db.execute("SELECT * FROM units WHERE id = ?", (unit_id,)).fetchone()
        if not unit:
            abort(404)

        has_sectors = g.db.execute(
            "SELECT COUNT(*) FROM sectors WHERE unit_id = ?", (unit_id,)
        ).fetchone()[0]
        has_users = g.db.execute(
            "SELECT COUNT(*) FROM users WHERE unit_id = ?", (unit_id,)
        ).fetchone()[0]
        if has_sectors or has_users:
            flash("Não é possível excluir uma unidade que possui setores ou usuários vinculados.", "error")
            return redirect(url_for("units"))

        g.db.execute("DELETE FROM units WHERE id = ?", (unit_id,))
        log_audit(
            g.db,
            user_id=g.user["id"],
            user_email=g.user["email"],
            action="DELETE_UNIT",
            entity_type="unit",
            entity_id=unit_id,
            details={"code": unit["code"], "name": unit["name"]},
            ip_address=request.remote_addr,
            user_agent=request.headers.get("User-Agent"),
        )
        g.db.commit()
        flash(f"Unidade {unit['code']} excluída.", "success")
        return redirect(url_for("units"))

    @app.route("/sectors", methods=["GET", "POST"])
    @role_required("admin")
    def sectors():
        if request.method == "POST":
            unit_id = request.form.get("unit_id", type=int)
            code = (request.form.get("code") or "").strip().upper()
            name = (request.form.get("name") or "").strip()

            if not unit_id or not code or not name:
                flash("Unidade, código e nome do setor são obrigatórios.", "error")
                return redirect(url_for("sectors"))

            existing = g.db.execute(
                "SELECT id FROM sectors WHERE unit_id = ? AND code = ?",
                (unit_id, code),
            ).fetchone()
            if existing:
                flash(f"Já existe o setor {code} nesta unidade.", "error")
                return redirect(url_for("sectors"))

            cur = g.db.execute(
                "INSERT INTO sectors (unit_id, code, name) VALUES (?, ?, ?) RETURNING id",
                (unit_id, code, name),
            )
            sector_id = cur.fetchone()["id"]

            log_audit(
                g.db,
                user_id=g.user["id"],
                user_email=g.user["email"],
                action="CREATE_SECTOR",
                entity_type="sector",
                entity_id=sector_id,
                details={"unit_id": unit_id, "code": code, "name": name},
                ip_address=request.remote_addr,
                user_agent=request.headers.get("User-Agent"),
            )
            g.db.commit()
            flash(f"Setor {name} cadastrado.", "success")
            return redirect(url_for("sectors"))

        all_units = g.db.execute(
            """
            SELECT u.*, st.code AS state_code
            FROM units u
            JOIN states st ON st.id = u.state_id
            WHERE u.is_active = TRUE
            ORDER BY u.name
            """
        ).fetchall()
        all_sectors = g.db.execute(
            """
            SELECT sc.*, un.name AS unit_name, un.code AS unit_code, st.code AS state_code,
                   (SELECT COUNT(*) FROM machines m WHERE m.sector_id = sc.id) AS machine_count
            FROM sectors sc
            JOIN units un ON un.id = sc.unit_id
            JOIN states st ON st.id = un.state_id
            ORDER BY un.name, sc.name
            """
        ).fetchall()
        return render_template("sectors.html", sectors=all_sectors, units=all_units)

    @app.route("/sectors/<int:sector_id>/edit", methods=["POST"])
    @role_required("admin")
    def edit_sector(sector_id: int):
        sector = g.db.execute("SELECT * FROM sectors WHERE id = ?", (sector_id,)).fetchone()
        if not sector:
            abort(404)

        unit_id = request.form.get("unit_id", type=int)
        code = (request.form.get("code") or "").strip().upper()
        name = (request.form.get("name") or "").strip()
        if not unit_id or not code or not name:
            flash("Unidade, código e nome do setor são obrigatórios.", "error")
            return redirect(url_for("sectors"))

        conflict = g.db.execute(
            "SELECT id FROM sectors WHERE unit_id = ? AND code = ? AND id != ?",
            (unit_id, code, sector_id),
        ).fetchone()
        if conflict:
            flash(f"Já existe outro setor {code} nesta unidade.", "error")
            return redirect(url_for("sectors"))

        g.db.execute(
            "UPDATE sectors SET unit_id = ?, code = ?, name = ? WHERE id = ?",
            (unit_id, code, name, sector_id),
        )
        log_audit(
            g.db,
            user_id=g.user["id"],
            user_email=g.user["email"],
            action="UPDATE_SECTOR",
            entity_type="sector",
            entity_id=sector_id,
            details={"unit_id": unit_id, "code": code, "name": name},
            ip_address=request.remote_addr,
            user_agent=request.headers.get("User-Agent"),
        )
        g.db.commit()
        flash(f"Setor {code} atualizado.", "success")
        return redirect(url_for("sectors"))

    @app.route("/sectors/<int:sector_id>/delete", methods=["POST"])
    @role_required("admin")
    def delete_sector(sector_id: int):
        sector = g.db.execute("SELECT * FROM sectors WHERE id = ?", (sector_id,)).fetchone()
        if not sector:
            abort(404)

        has_machines = g.db.execute(
            "SELECT COUNT(*) FROM machines WHERE sector_id = ?", (sector_id,)
        ).fetchone()[0]
        if has_machines:
            flash("Não é possível excluir um setor que possui máquinas vinculadas.", "error")
            return redirect(url_for("sectors"))

        g.db.execute("DELETE FROM sectors WHERE id = ?", (sector_id,))
        log_audit(
            g.db,
            user_id=g.user["id"],
            user_email=g.user["email"],
            action="DELETE_SECTOR",
            entity_type="sector",
            entity_id=sector_id,
            details={"code": sector["code"], "name": sector["name"]},
            ip_address=request.remote_addr,
            user_agent=request.headers.get("User-Agent"),
        )
        g.db.commit()
        flash(f"Setor {sector['code']} excluído.", "success")
        return redirect(url_for("sectors"))

    @app.route("/users", methods=["GET", "POST"])
    @role_required("admin")
    def users():
        if request.method == "POST":
            name = (request.form.get("name") or "").strip()
            email = (request.form.get("email") or "").strip().lower()
            password = request.form.get("password") or ""
            role = request.form.get("role") or "operador"
            unit_id = request.form.get("unit_id") or None

            if role not in ("admin", "operador"):
                flash("Nível de usuário inválido.", "error")
                return redirect(url_for("users"))
            if not name or not email or not password:
                flash("Nome, e-mail e senha são obrigatórios.", "error")
                return redirect(url_for("users"))
            if role == "operador" and not unit_id:
                flash("Operadores devem estar vinculados a uma unidade.", "error")
                return redirect(url_for("users"))

            existing = g.db.execute("SELECT id FROM users WHERE LOWER(email) = ?", (email,)).fetchone()
            if existing:
                flash("E-mail já cadastrado.", "error")
                return redirect(url_for("users"))

            cur = g.db.execute(
                """
                INSERT INTO users (unit_id, name, email, password_hash, role)
                VALUES (?, ?, ?, ?, ?)
                RETURNING id
                """,
                (unit_id, name, email, generate_password_hash(password), role),
            )
            new_user_id = cur.fetchone()["id"]

            log_audit(
                g.db,
                user_id=g.user["id"],
                user_email=g.user["email"],
                action="CREATE_USER",
                entity_type="user",
                entity_id=new_user_id,
                details={"name": name, "email": email, "role": role, "unit_id": unit_id},
                ip_address=request.remote_addr,
                user_agent=request.headers.get("User-Agent"),
            )
            g.db.commit()
            flash(f"Usuário {email} criado com sucesso.", "success")
            return redirect(url_for("users"))

        all_users = g.db.execute(
            """
            SELECT u.*, un.name AS unit_name
            FROM users u
            LEFT JOIN units un ON un.id = u.unit_id
            ORDER BY u.created_at DESC
            """
        ).fetchall()
        all_units = g.db.execute("SELECT * FROM units WHERE is_active = TRUE ORDER BY name").fetchall()
        return render_template("users.html", users=all_users, units=all_units)

    @app.route("/users/<int:user_id>/edit", methods=["POST"])
    @role_required("admin")
    def edit_user(user_id: int):
        user = g.db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            abort(404)

        name = (request.form.get("name") or "").strip()
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        role = request.form.get("role") or "operador"
        unit_id = request.form.get("unit_id") or None

        if role not in ("admin", "operador"):
            flash("Nível de usuário inválido.", "error")
            return redirect(url_for("users"))
        if not name or not email:
            flash("Nome e e-mail são obrigatórios.", "error")
            return redirect(url_for("users"))
        if role == "operador" and not unit_id:
            flash("Operadores devem estar vinculados a uma unidade.", "error")
            return redirect(url_for("users"))

        conflict = g.db.execute(
            "SELECT id FROM users WHERE LOWER(email) = ? AND id != ?",
            (email, user_id),
        ).fetchone()
        if conflict:
            flash("E-mail já cadastrado para outro usuário.", "error")
            return redirect(url_for("users"))

        if password:
            g.db.execute(
                """
                UPDATE users
                SET unit_id = ?, name = ?, email = ?, password_hash = ?, role = ?
                WHERE id = ?
                """,
                (unit_id, name, email, generate_password_hash(password), role, user_id),
            )
        else:
            g.db.execute(
                """
                UPDATE users
                SET unit_id = ?, name = ?, email = ?, role = ?
                WHERE id = ?
                """,
                (unit_id, name, email, role, user_id),
            )

        log_audit(
            g.db,
            user_id=g.user["id"],
            user_email=g.user["email"],
            action="UPDATE_USER",
            entity_type="user",
            entity_id=user_id,
            details={"name": name, "email": email, "role": role, "unit_id": unit_id, "password_changed": bool(password)},
            ip_address=request.remote_addr,
            user_agent=request.headers.get("User-Agent"),
        )
        g.db.commit()
        flash(f"Usuário {email} atualizado.", "success")
        return redirect(url_for("users"))

    @app.route("/users/<int:user_id>/delete", methods=["POST"])
    @role_required("admin")
    def delete_user(user_id: int):
        if user_id == g.user["id"]:
            flash("Você não pode excluir seu próprio usuário.", "error")
            return redirect(url_for("users"))

        user = g.db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            abort(404)

        g.db.execute("DELETE FROM users WHERE id = ?", (user_id,))
        log_audit(
            g.db,
            user_id=g.user["id"],
            user_email=g.user["email"],
            action="DELETE_USER",
            entity_type="user",
            entity_id=user_id,
            details={"email": user["email"], "name": user["name"]},
            ip_address=request.remote_addr,
            user_agent=request.headers.get("User-Agent"),
        )
        g.db.commit()
        flash(f"Usuário {user['email']} excluído.", "success")
        return redirect(url_for("users"))

    @app.route("/audit-logs")
    @role_required("admin")
    def audit_logs():
        action_filter = (request.args.get("action") or "").strip()
        if action_filter:
            logs = g.db.execute(
                """
                SELECT * FROM audit_logs
                WHERE action = ?
                ORDER BY created_at DESC, id DESC
                LIMIT 200
                """,
                (action_filter,),
            ).fetchall()
        else:
            logs = g.db.execute(
                """
                SELECT * FROM audit_logs
                ORDER BY created_at DESC, id DESC
                LIMIT 200
                """
            ).fetchall()

        actions = g.db.execute(
            "SELECT DISTINCT action FROM audit_logs ORDER BY action"
        ).fetchall()
        return render_template(
            "audit_logs.html",
            logs=logs,
            actions=[row["action"] for row in actions],
            action_filter=action_filter,
        )

    def api_key_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            provided = request.headers.get("X-API-Key", "")
            expected = app.config["API_KEY"]
            if not provided or not hmac.compare_digest(provided, expected):
                log_audit(
                    g.db,
                    user_id=None,
                    user_email="api-client",
                    action="API_AUTH_FAILED",
                    entity_type="api",
                    entity_id=request.path,
                    details={"reason": "invalid_or_missing_api_key"},
                    ip_address=request.remote_addr,
                    user_agent=request.headers.get("User-Agent"),
                )
                g.db.commit()
                return jsonify({"success": False, "error": "Invalid or missing API key"}), 401
            return view(*args, **kwargs)

        return wrapped

    @app.route("/api/machines", methods=["GET"])
    @api_key_required
    def api_machines():
        rows = g.db.execute(
            """
            SELECT m.id, m.code, m.name, m.sector_id,
                   COALESCE(mt.code, 'DEFAULT') AS type_code
            FROM machines m
            LEFT JOIN machine_types mt ON mt.id = m.machine_type_id
            WHERE m.is_active = TRUE
            ORDER BY m.id
            """
        ).fetchall()
        machines = [
            {
                "id": row["id"],
                "code": row["code"],
                "name": row["name"],
                "sector_id": row["sector_id"],
                "type_code": row["type_code"],
            }
            for row in rows
        ]
        return jsonify({"success": True, "machines": machines})

    def _has_valid_api_key() -> bool:
        provided = request.headers.get("X-API-Key", "")
        expected = app.config["API_KEY"]
        return bool(provided) and hmac.compare_digest(provided, expected)

    def api_or_session_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if _has_valid_api_key() or g.user is not None:
                return view(*args, **kwargs)
            log_audit(
                g.db,
                user_id=None,
                user_email="api-client",
                action="API_AUTH_FAILED",
                entity_type="api",
                entity_id=request.path,
                details={"reason": "invalid_or_missing_api_key"},
                ip_address=request.remote_addr,
                user_agent=request.headers.get("User-Agent"),
            )
            g.db.commit()
            return jsonify({"success": False, "error": "Invalid or missing API key"}), 401

        return wrapped

    def _find_machine_by_ref(machine_ref: str):
        if machine_ref.isdigit():
            return g.db.execute(
                """
                SELECT m.id, m.code, m.name, m.is_active, sc.unit_id
                FROM machines m
                JOIN sectors sc ON sc.id = m.sector_id
                WHERE m.id = ?
                """,
                (int(machine_ref),),
            ).fetchone()
        return g.db.execute(
            """
            SELECT m.id, m.code, m.name, m.is_active, sc.unit_id
            FROM machines m
            JOIN sectors sc ON sc.id = m.sector_id
            WHERE UPPER(m.code) = UPPER(?)
            """,
            (machine_ref,),
        ).fetchone()

    @app.route("/api/machines/<machine_ref>/latest", methods=["GET"])
    @api_or_session_required
    def api_machine_latest(machine_ref: str):
        machine = _find_machine_by_ref(machine_ref)
        if not machine:
            return jsonify({"success": False, "error": "Máquina não encontrada"}), 404
        if not _has_valid_api_key() and not _can_access_machine(machine):
            return jsonify({"success": False, "error": "Acesso negado"}), 403

        ord_r = _order_recorded_at("r.recorded_at")
        rows = g.db.execute(
            f"""
            SELECT metric_code, value, unit, source, recorded_at
            FROM (
                SELECT mt.code AS metric_code, r.value, r.unit, r.source, r.recorded_at,
                       ROW_NUMBER() OVER (
                           PARTITION BY r.metric_id
                           ORDER BY {ord_r}, r.id DESC
                       ) AS rn
                FROM readings r
                JOIN metrics mt ON mt.id = r.metric_id
                WHERE r.machine_id = ?
            ) sub
            WHERE rn = 1
            ORDER BY metric_code
            """,
            (machine["id"],),
        ).fetchall()

        readings = {
            row["metric_code"]: {
                "value": row["value"],
                "unit": row["unit"],
                "source": row["source"],
                "timestamp": _to_iso(row["recorded_at"]),
            }
            for row in rows
        }
        return jsonify(
            {
                "success": True,
                "data": {
                    "machine": machine["code"],
                    "readings": readings,
                },
            }
        )

    @app.route("/api/machines/<machine_ref>/readings", methods=["GET"])
    @api_or_session_required
    def api_machine_readings(machine_ref: str):
        machine = _find_machine_by_ref(machine_ref)
        if not machine:
            return jsonify({"success": False, "error": "Máquina não encontrada"}), 404
        if not _has_valid_api_key() and not _can_access_machine(machine):
            return jsonify({"success": False, "error": "Acesso negado"}), 403

        raw_limit = request.args.get("limit", "100")
        try:
            limit = max(1, min(1000, int(raw_limit)))
        except ValueError:
            limit = 100

        ord_r = _order_recorded_at("r.recorded_at")
        metric_filter = (request.args.get("metric") or "").strip()
        if metric_filter:
            rows = g.db.execute(
                f"""
                SELECT r.id, mt.code AS metric_code, mt.name AS metric_name,
                       r.value, r.unit, r.source, r.recorded_at
                FROM readings r
                JOIN metrics mt ON mt.id = r.metric_id
                WHERE r.machine_id = ? AND mt.code = ?
                ORDER BY {ord_r}, r.id DESC
                LIMIT ?
                """,
                (machine["id"], metric_filter, limit),
            ).fetchall()
        else:
            rows = g.db.execute(
                f"""
                SELECT r.id, mt.code AS metric_code, mt.name AS metric_name,
                       r.value, r.unit, r.source, r.recorded_at
                FROM readings r
                JOIN metrics mt ON mt.id = r.metric_id
                WHERE r.machine_id = ?
                ORDER BY {ord_r}, r.id DESC
                LIMIT ?
                """,
                (machine["id"], limit),
            ).fetchall()

        items = [
            {
                "id": row["id"],
                "metric": row["metric_code"],
                "metric_name": row["metric_name"],
                "value": row["value"],
                "unit": row["unit"],
                "source": row["source"],
                "timestamp": _to_iso(row["recorded_at"]),
            }
            for row in rows
        ]
        return jsonify(
            {
                "success": True,
                "data": {
                    "machine": machine["code"],
                    "count": len(items),
                    "limit": limit,
                    "readings": items,
                },
            }
        )

    @app.route("/api/readings", methods=["POST"])
    @api_key_required
    def api_readings():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"success": False, "error": "JSON inválido ou ausente"}), 400

        data = payload.get("data")
        if not isinstance(data, dict):
            return jsonify({"success": False, "error": "Campo 'data' ausente"}), 400

        machine_code = (data.get("machine") or "").strip()
        readings = data.get("readings")
        if not machine_code or not isinstance(readings, dict) or not readings:
            return jsonify(
                {"success": False, "error": "Campos 'data.machine' e 'data.readings' são obrigatórios"}
            ), 400

        meta = payload.get("meta")
        if isinstance(meta, dict) and meta.get("simulator"):
            is_enabled, _ = get_simulator_state(g.db)
            if not is_enabled:
                return jsonify({"success": False, "error": "Simulador está desligado"}), 409

        machine = g.db.execute(
            "SELECT id, sector_id FROM machines WHERE code = ? AND is_active = TRUE",
            (machine_code,),
        ).fetchone()
        if not machine:
            return jsonify(
                {"success": False, "error": f"Máquina '{machine_code}' não encontrada ou inativa"}
            ), 404

        try:
            machine_id, inserted = ingest_machine_json(
                g.db,
                payload,
                sector_id=machine["sector_id"],
                user_id=None,
                machine_id_override=machine["id"],
            )
            g.db.commit()
            return jsonify(
                {
                    "success": True,
                    "machine_id": machine_id,
                    "readings_inserted": inserted,
                }
            )
        except ValueError as exc:
            g.db.rollback()
            log_audit(
                g.db,
                user_id=None,
                user_email="api-client",
                action="API_INGEST_ERROR",
                entity_type="machine",
                entity_id=machine["id"],
                details={"machine_code": machine_code, "error": str(exc)},
                ip_address=request.remote_addr,
                user_agent=request.headers.get("User-Agent"),
            )
            g.db.commit()
            return jsonify({"success": False, "error": str(exc)}), 400

    @app.route("/health", methods=["GET"])
    def health():
        return jsonify(
            {
                "service": "Senai Telemetry",
                "status": "ok",
                "url": request.url,
                "timestamp": datetime.now(SAO_PAULO_TZ).isoformat(),
            }
        )

    @app.route("/simulator")
    @role_required("admin")
    def simulator():
        sim: SimulatorEngine = app.extensions["simulator"]
        db_running, db_interval = get_simulator_state(g.db)
        if not db_running and sim.status()["running"]:
            sim.stop()
        sim.interval = db_interval
        active_machines = g.db.execute(
            "SELECT id, code, name FROM machines WHERE is_active = TRUE ORDER BY code"
        ).fetchall()
        api_base = request.host_url.rstrip("/")

        return render_template(
            "simulator.html",
            sim_status=sim.status(),
            active_machines=active_machines,
            active_machines_count=len(active_machines),
            api_base=api_base,
        )

    @app.route("/simulator/start", methods=["POST"])
    @role_required("admin")
    def simulator_start():
        sim: SimulatorEngine = app.extensions["simulator"]
        raw_interval = request.form.get("interval", "5")
        try:
            interval = max(1.0, min(3600.0, float(raw_interval)))
        except ValueError:
            interval = 5.0

        port = os.environ.get("PORT")
        target_url = (
            app.config.get("SIMULATOR_TARGET_URL")
            or os.environ.get("SIMULATOR_TARGET_URL")
            or (f"http://127.0.0.1:{port}" if port else request.host_url.rstrip("/"))
        )
        save_simulator_state(g.db, is_running=True, interval_seconds=interval)
        g.db.commit()
        started = sim.start(interval=interval, target_url=target_url)
        if started:
            log_audit(
                g.db,
                user_id=g.user["id"],
                user_email=g.user["email"],
                action="SIMULATOR_START",
                entity_type="simulator",
                entity_id="integrated",
                details={"interval": interval, "target_url": target_url},
                ip_address=request.remote_addr,
                user_agent=request.headers.get("User-Agent"),
            )
            g.db.commit()
            flash(f"Simulador ligado (intervalo de {interval:g}s).", "success")
        else:
            flash("Simulador já está ligado.", "info")
        return redirect(url_for("simulator"))

    @app.route("/simulator/stop", methods=["POST"])
    @role_required("admin")
    def simulator_stop():
        sim: SimulatorEngine = app.extensions["simulator"]
        save_simulator_state(g.db, is_running=False)
        g.db.commit()
        stopped = sim.stop()
        if stopped:
            log_audit(
                g.db,
                user_id=g.user["id"],
                user_email=g.user["email"],
                action="SIMULATOR_STOP",
                entity_type="simulator",
                entity_id="integrated",
                details={},
                ip_address=request.remote_addr,
                user_agent=request.headers.get("User-Agent"),
            )
            g.db.commit()
            flash("Simulador desligado.", "success")
        else:
            flash("Simulador já estava desligado.", "info")
        return redirect(url_for("simulator"))

    @app.route("/simulator/anomalies", methods=["POST"])
    @role_required("admin")
    def simulator_anomalies():
        sim: SimulatorEngine = app.extensions["simulator"]
        machine = (request.form.get("machine") or "").strip().upper()
        anomaly_type = (request.form.get("type") or "").strip()
        mode = (request.form.get("mode") or "").strip()
        raw_value = request.form.get("value", "5")
        try:
            value = float(raw_value)
            sim.set_anomaly(machine, anomaly_type, mode, value)
            log_audit(
                g.db,
                user_id=g.user["id"],
                user_email=g.user["email"],
                action="SIMULATOR_ANOMALY_START",
                entity_type="machine",
                entity_id=machine,
                details={"type": anomaly_type, "mode": mode, "value": value},
                ip_address=request.remote_addr,
                user_agent=request.headers.get("User-Agent"),
            )
            g.db.commit()
            flash(f"Anomalia '{anomaly_type}' aplicada em {machine}.", "success")
        except (TypeError, ValueError) as exc:
            flash(str(exc), "error")
        return redirect(url_for("simulator"))

    @app.route("/simulator/anomalies/clear", methods=["POST"])
    @role_required("admin")
    def simulator_anomalies_clear():
        sim: SimulatorEngine = app.extensions["simulator"]
        machine = (request.form.get("machine") or "").strip().upper() or None
        sim.clear_anomaly(machine)
        log_audit(
            g.db,
            user_id=g.user["id"],
            user_email=g.user["email"],
            action="SIMULATOR_ANOMALY_CLEAR",
            entity_type="machine",
            entity_id=machine or "ALL",
            details={"machine": machine},
            ip_address=request.remote_addr,
            user_agent=request.headers.get("User-Agent"),
        )
        g.db.commit()
        flash("Anomalia removida.", "success")
        return redirect(url_for("simulator"))

    return app


app = create_app()

if __name__ == "__main__":
    app.run(debug=True, port=int(os.environ.get("PORT", "5000")))
