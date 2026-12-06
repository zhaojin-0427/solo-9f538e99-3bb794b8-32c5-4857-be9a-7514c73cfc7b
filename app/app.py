"""Flask 调校页：建单、排程、逐步回填与异常续排。"""

from __future__ import annotations

import os

from flask import Flask, flash, jsonify, redirect, render_template, request, url_for

from . import db, planner, service


def _step_json(step: dict, labels: dict) -> dict:
    return {
        "seq": step["seq"],
        "action": step["action"],
        "action_label": labels.get(step["action"], step["action"]),
        "hours": step["hours"],
        "planned_strikes": step["planned_strikes"],
        "from_hand": step["from_hand"],
        "from_next": step["from_next"],
        "to_hand": step["to_hand"],
        "to_next": step["to_next"],
        "status": step["status"],
        "actual_hand": step["actual_hand"],
        "actual_next": step["actual_next"],
        "actual_strikes": step["actual_strikes"],
        "mismatched": bool(step["mismatched"]),
    }


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("CLOCK_SECRET", "clock-hall-demo-key")
    if db_path:
        os.environ["CLOCK_DB"] = db_path
    db.ensure_db()

    status_labels = {
        "active": "进行中",
        "completed": "已完工",
        "stalled": "已停工",
    }
    step_labels = {
        "pending": "待回填",
        "confirmed": "已确认",
        "superseded": "已收起",
    }

    @app.template_global()
    def status_label(value):
        return status_labels.get(value, value)

    @app.template_global()
    def step_label(value):
        return step_labels.get(value, value)

    @app.get("/")
    def index():
        sessions = service.list_sessions()
        return render_template(
            "index.html",
            sessions=sessions,
            strategies=planner.STRATEGY_LABELS,
        )

    @app.post("/sessions")
    def create_session():
        try:
            session_id = service.create_session(request.form)
        except service.ServiceError as exc:
            flash(str(exc), "error")
            return render_template(
                "index.html",
                sessions=service.list_sessions(),
                strategies=planner.STRATEGY_LABELS,
                form=request.form,
            ), 400
        flash("已建单并排出步骤。", "ok")
        return redirect(url_for("session_detail", session_id=session_id))

    @app.get("/sessions/<int:session_id>")
    def session_detail(session_id: int):
        try:
            session = service.get_session(session_id)
        except service.ServiceError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))
        return render_template("session.html", session=session,
                               strategies=planner.STRATEGY_LABELS)

    @app.post("/sessions/<int:session_id>/confirm")
    def confirm(session_id: int):
        try:
            result = service.confirm_step(session_id, request.form)
        except service.ServiceError as exc:
            flash(str(exc), "error")
            try:
                session = service.get_session(session_id)
            except service.ServiceError:
                return redirect(url_for("index"))
            return render_template("session.html", session=session,
                                   strategies=planner.STRATEGY_LABELS), 400
        flash(result["message"], "warn" if result["mismatch"] else "ok")
        return redirect(url_for("session_detail", session_id=session_id))

    @app.post("/sessions/<int:session_id>/replan")
    def replan(session_id):
        try:
            result = service.resume_replan(session_id)
        except service.ServiceError as exc:
            flash(str(exc), "error")
            try:
                session = service.get_session(session_id)
            except service.ServiceError:
                return redirect(url_for("index"))
            return render_template("session.html", session=session,
                                   strategies=planner.STRATEGY_LABELS), 400
        flash(result["message"], "warn")
        return redirect(url_for("session_detail", session_id=session_id))

    @app.post("/sessions/<int:session_id>/delete")
    def delete(session_id: int):
        service.delete_session(session_id)
        flash("已删除该调校记录。", "ok")
        return redirect(url_for("index"))

    @app.get("/api/sessions/<int:session_id>")
    def api_session(session_id: int):
        try:
            session = service.get_session(session_id)
        except service.ServiceError as exc:
            return jsonify({"error": str(exc)}), 404
        payload = dict(session)
        payload.pop("action_labels", None)
        payload["steps"] = [_step_json(s, session["action_labels"])
                            for s in payload["steps"]]
        payload["history"] = [
            {**_step_json(s, session["action_labels"]), "revision": s["revision"]}
            for s in payload["history"]
        ]
        return jsonify(payload)

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True})

    return app
