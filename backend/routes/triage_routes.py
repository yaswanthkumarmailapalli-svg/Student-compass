import re
from flask import Blueprint, g, jsonify, request
from ai import ml_engine
from config import Config
from database.db import fetch_all, fetch_one, get_db
from models.db_models import utc_now
from routes.prediction_routes import serialize_record
from services.email_service import send_email

triage_bp = Blueprint("triage", __name__)


def _resolve_batch_filter(conn, mode: str, batch_param: str):
    """Return (sql_clause, params) for batch filtering: 'latest', 'all', or a specific batch_id."""
    b = (batch_param or "latest").strip()
    if b.lower() == "all":
        return None, []
    if b.lower() == "latest":
        where = "WHERE batch_id IS NOT NULL AND batch_id <> ''"
        params = []
        if mode and mode.lower() != "all":
            where += " AND LOWER(prediction_mode) = LOWER(?)"
            params.append(mode)
        latest = fetch_one(
            conn,
            f"SELECT batch_id FROM prediction_records {where} ORDER BY id DESC LIMIT 1",
            tuple(params),
        )
        if not latest or not latest.get("batch_id"):
            return None, []
        latest_id = latest["batch_id"]
        # Include the latest batch plus any individual predictions created after that batch started
        first_row = fetch_one(
            conn,
            "SELECT MIN(id) AS min_id FROM prediction_records WHERE batch_id = ?",
            (latest_id,),
        )
        min_id = int((first_row or {}).get("min_id") or 0)
        return "(batch_id = ? OR (batch_id IS NULL AND id >= ?))", [latest_id, min_id]
    return "batch_id = ?", [b]


@triage_bp.get("/predictions/batches")
def get_prediction_batches():
    mode = request.args.get("prediction_mode", "").strip()
    filters = ["batch_id IS NOT NULL", "batch_id <> ''"]
    params = []
    if mode and mode.lower() != "all":
        filters.append("LOWER(prediction_mode) = LOWER(?)")
        params.append(mode)
    rows = fetch_all(
        get_db(),
        f"""
        SELECT
          batch_id,
          MIN(prediction_mode) AS prediction_mode,
          COUNT(*) AS student_count,
          SUM(CASE WHEN risk_tier = 'High' THEN 1 ELSE 0 END) AS high_count,
          MAX(created_at) AS uploaded_at,
          MAX(id) AS max_id
        FROM prediction_records
        WHERE {' AND '.join(filters)}
        GROUP BY batch_id
        ORDER BY max_id DESC
        LIMIT 50
        """,
        tuple(params),
    )
    return jsonify([
        {
            "batch_id": r["batch_id"],
            "prediction_mode": r["prediction_mode"],
            "student_count": int(r["student_count"] or 0),
            "high_count": int(r["high_count"] or 0),
            "uploaded_at": r["uploaded_at"].isoformat() if hasattr(r["uploaded_at"], "isoformat") else r["uploaded_at"],
        }
        for r in rows
    ])


@triage_bp.get("/predictions")
def get_predictions():
    conn = get_db()
    filters = []
    params = []
    mode = request.args.get("prediction_mode", "").strip()
    for query_name, column in (
        ("risk_tier", "risk_tier"),
        ("suggested_route", "suggested_route"),
        ("intervention_status", "intervention_status"),
        ("prediction_mode", "prediction_mode"),
    ):
        value = request.args.get(query_name, "").strip()
        if value and value.lower() != "all":
            filters.append(f"LOWER({column}) = LOWER(?)")
            params.append(value)

    batch_clause, batch_params = _resolve_batch_filter(conn, mode, request.args.get("batch_id", "latest"))
    if batch_clause:
        filters.append(batch_clause)
        params.extend(batch_params)

    search = request.args.get("search", "").strip()
    if search:
        filters.append("(LOWER(student_identifier) LIKE LOWER(?) OR LOWER(top_driver) LIKE LOWER(?) OR LOWER(suggested_route) LIKE LOWER(?))")
        params.extend([f"%{search}%"] * 3)

    try:
        limit = min(1000, max(1, int(request.args.get("limit", 250))))
        offset = max(0, int(request.args.get("offset", 0)))
    except ValueError:
        return jsonify({"detail": "Invalid limit or offset."}), 400

    where = " WHERE " + " AND ".join(filters) if filters else ""
    sql = (
        "SELECT * FROM prediction_records" + where
        + " ORDER BY dropout_probability DESC, urgency_level DESC, priority_score DESC, id DESC LIMIT ? OFFSET ?"
    )
    rows = fetch_all(conn, sql, tuple(params + [limit, offset]))
    return jsonify([serialize_record(row) for row in rows])


@triage_bp.get("/predictions/unassigned-high")
def get_unassigned_high_risk():
    conn = get_db()
    mode = request.args.get("prediction_mode", "").strip()
    filters = ["risk_tier = 'High'", "intervention_status = 'Unassigned'"]
    params = []
    if mode and mode.lower() != "all":
        filters.append("LOWER(prediction_mode) = LOWER(?)")
        params.append(mode)
    batch_clause, batch_params = _resolve_batch_filter(conn, mode, request.args.get("batch_id", "latest"))
    if batch_clause:
        filters.append(batch_clause)
        params.extend(batch_params)
    rows = fetch_all(
        conn,
        "SELECT * FROM prediction_records WHERE " + " AND ".join(filters)
        + " ORDER BY dropout_probability DESC, urgency_level DESC, id DESC",
        tuple(params),
    )
    return jsonify([serialize_record(row) for row in rows])


@triage_bp.get("/predictions/summary")
def get_predictions_summary():
    conn = get_db()
    mode = request.args.get("prediction_mode", "").strip()
    filters = []
    params = []
    if mode and mode.lower() != "all":
        filters.append("LOWER(prediction_mode) = LOWER(?)")
        params.append(mode)
    batch_clause, batch_params = _resolve_batch_filter(conn, mode, request.args.get("batch_id", "latest"))
    if batch_clause:
        filters.append(batch_clause)
        params.extend(batch_params)
    where = " WHERE " + " AND ".join(filters) if filters else ""
    row = fetch_one(conn, f"""
        SELECT
          COUNT(*) AS total_assessed,
          SUM(CASE WHEN risk_tier = 'High' THEN 1 ELSE 0 END) AS high_priority_count,
          SUM(CASE WHEN risk_tier = 'Medium' THEN 1 ELSE 0 END) AS medium_priority_count,
          SUM(CASE WHEN risk_tier = 'Low' THEN 1 ELSE 0 END) AS low_priority_count,
          SUM(CASE WHEN risk_tier = 'High' AND intervention_status = 'Unassigned' THEN 1 ELSE 0 END) AS unassigned_high_risk,
          SUM(CASE WHEN intervention_status = 'Assigned' THEN 1 ELSE 0 END) AS assigned_not_started,
          SUM(CASE WHEN intervention_status = 'In Progress' THEN 1 ELSE 0 END) AS in_progress_count,
          SUM(CASE WHEN intervention_status = 'Completed' THEN 1 ELSE 0 END) AS completed_interventions,
          SUM(CASE WHEN risk_tier IN ('High', 'Medium') AND intervention_status = 'Unassigned' THEN 1 ELSE 0 END) AS follow_ups_due,
          SUM(CASE WHEN predicted_outcome = 'Dropout' THEN 1 ELSE 0 END) AS dropout_class_count,
          SUM(CASE WHEN predicted_outcome = 'Enrolled' THEN 1 ELSE 0 END) AS enrolled_monitoring,
          SUM(CASE WHEN predicted_outcome = 'Graduate' THEN 1 ELSE 0 END) AS graduate_class_count
        FROM prediction_records{where}
    """, tuple(params)) or {}
    total = int(row.get("total_assessed") or 0)
    high = int(row.get("high_priority_count") or 0)
    medium = int(row.get("medium_priority_count") or 0)
    low = int(row.get("low_priority_count") or 0)
    assigned = int(row.get("assigned_not_started") or 0)
    progress = int(row.get("in_progress_count") or 0)
    completed = int(row.get("completed_interventions") or 0)
    started = assigned + progress + completed
    return jsonify({
        "total_assessed": total,
        "high_priority_count": high,
        "medium_priority_count": medium,
        "low_priority_count": low,
        "support_completed_pct": int(round(completed / started * 100)) if started else 0,
        "unassigned_high_risk": int(row.get("unassigned_high_risk") or 0),
        "assigned_not_started": assigned,
        "in_progress_count": progress,
        "follow_ups_due": int(row.get("follow_ups_due") or 0),
        "dropout_class_count": int(row.get("dropout_class_count") or 0),
        "enrolled_monitoring": int(row.get("enrolled_monitoring") or 0),
        "graduate_class_count": int(row.get("graduate_class_count") or 0),
        "completed_interventions": completed,
        "risk_distribution": {
            "high_pct": int(round(high / total * 100)) if total else 0,
            "medium_pct": int(round(medium / total * 100)) if total else 0,
            "low_pct": max(0, 100 - int(round(high / total * 100)) - int(round(medium / total * 100))) if total else 0,
        },
    })


@triage_bp.patch("/predictions/<int:record_id>/assign")
def assign_support(record_id: int):
    conn = get_db()
    record = fetch_one(conn, "SELECT * FROM prediction_records WHERE id = ?", (record_id,))
    if not record:
        return jsonify({"detail": f"Prediction record #{record_id} not found."}), 404

    payload = request.get_json(silent=True)
    valid_statuses = {"Unassigned", "Assigned", "In Progress", "Completed"}
    now = utc_now()
    assigned_route = record["assigned_route"]
    verified = record["verified_circumstances"]
    note = record["advisor_note"]
    status = record["intervention_status"] or "Unassigned"

    if isinstance(payload, dict):
        if payload.get("route"):
            assigned_route = str(payload["route"]).strip()
        if payload.get("verified_circumstances") is not None:
            verified = str(payload["verified_circumstances"]).strip()[:500]
        if payload.get("advisor_note") is not None:
            note = str(payload["advisor_note"]).strip()[:200]
        if payload.get("intervention_status"):
            status = str(payload["intervention_status"]).strip()
            if status not in valid_statuses:
                return jsonify({"detail": "Invalid intervention_status."}), 400
        elif status == "Unassigned":
            status = "Assigned"
    elif status == "Unassigned":
        status = "Assigned"

    support_assigned = status != "Unassigned"
    assigned_at = record["assigned_at"] or (now if support_assigned else None)
    try:
        cursor = conn.execute("""
            UPDATE prediction_records
            SET assigned_route = ?, verified_circumstances = ?, advisor_note = ?,
                intervention_status = ?, support_assigned = ?, assigned_at = ?
            WHERE id = ?
        """, (assigned_route, verified, note, status, int(support_assigned), assigned_at, record_id))
        cursor.close()
        conn.commit()
        record = fetch_one(conn, "SELECT * FROM prediction_records WHERE id = ?", (record_id,))
    except Exception as exc:
        conn.rollback()
        return jsonify({"detail": f"Database update failure: {type(exc).__name__}."}), 500

    assigned_time = record["assigned_at"] or now
    return jsonify({
        "id": record["id"],
        "student_identifier": record["student_identifier"],
        "support_assigned": bool(record["support_assigned"]),
        "assigned_route": record["assigned_route"] or record["suggested_route"],
        "intervention_status": record["intervention_status"],
        "verified_circumstances": record["verified_circumstances"],
        "advisor_note": record["advisor_note"],
        "assigned_at": assigned_time.isoformat() if hasattr(assigned_time, "isoformat") else assigned_time,
        "message": f"Intervention updated ({record['intervention_status']}) for {record['student_identifier']}.",
    })


@triage_bp.get("/predictions/<int:record_id>/outreach-preview")
def preview_outreach(record_id: int):
    record = fetch_one(get_db(), "SELECT * FROM prediction_records WHERE id = ?", (record_id,))
    if not record:
        return jsonify({"detail": f"Prediction record #{record_id} not found."}), 404
    return jsonify(ml_engine.build_outreach_templates(record))


@triage_bp.patch("/predictions/<int:record_id>/email")
def update_student_email(record_id: int):
    payload = request.get_json(silent=True) or {}
    email = str(payload.get("student_email", "")).strip()
    if email and (len(email) > 255 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email)):
        return jsonify({"detail": "Enter a valid student email address."}), 400
    conn = get_db()
    if not fetch_one(conn, "SELECT id FROM prediction_records WHERE id = ?", (record_id,)):
        return jsonify({"detail": f"Prediction record #{record_id} not found."}), 404
    try:
        cursor = conn.execute("UPDATE prediction_records SET student_email = ? WHERE id = ?", (email or None, record_id))
        cursor.close()
        conn.commit()
    except Exception:
        conn.rollback()
        return jsonify({"detail": "Could not save student email."}), 500
    return jsonify({"id": record_id, "student_email": email or None, "message": "Student email saved."})


@triage_bp.post("/predictions/<int:record_id>/outreach")
def send_and_log_outreach(record_id: int):
    conn = get_db()
    record = fetch_one(conn, "SELECT * FROM prediction_records WHERE id = ?", (record_id,))
    if not record:
        return jsonify({"detail": f"Prediction record #{record_id} not found."}), 404
    payload = request.get_json(silent=True) or {}
    channel = str(payload.get("channel", "advisor")).strip().lower()
    if channel not in {"advisor", "student"}:
        return jsonify({"detail": "channel must be 'advisor' or 'student'."}), 400
    templates = ml_engine.build_outreach_templates(record)
    message = templates["student_message"] if channel == "student" else templates["advisor_email"]
    if channel == "student":
        recipient = str(record.get("student_email") or "").strip()
        if not recipient:
            return jsonify({"detail": "Save a student email address in the student detail panel before sending student outreach."}), 400
    else:
        recipient = str(payload.get("recipient_email") or Config.COORDINATOR_EMAIL).strip()
    if len(recipient) > 255 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", recipient):
        return jsonify({"detail": "A valid recipient email address is required."}), 400
    try:
        result = send_email(
            connection=conn,
            student_id=record["student_identifier"],
            recipient=recipient,
            subject=message["subject"],
            body=message["body"],
            channel=channel,
            sent_by_role=(getattr(g, "user", None) or {}).get("role", "advisor"),
        )
        stamp = utc_now()
        flag = "student_outreach_sent" if channel == "student" else "advisor_alert_sent"
        cursor = conn.execute(
            f"UPDATE prediction_records SET {flag} = 1, outreach_at = ?, last_outreach_at = ? WHERE id = ?",
            (stamp, stamp, record_id),
        )
        cursor.close()
        conn.commit()
    except Exception as exc:
        conn.rollback()
        return jsonify({"detail": f"Email delivery failed: {str(exc)}"}), 502
    return jsonify({**result, "recipient": recipient, "subject": message["subject"], "channel": channel})


@triage_bp.get("/predictions/outreach-logs")
def outreach_history():
    try:
        limit = min(100, max(1, int(request.args.get("limit", 25))))
    except ValueError:
        return jsonify({"detail": "Invalid limit."}), 400
    student_id = request.args.get("student_id", "").strip()
    if student_id:
        rows = fetch_all(get_db(), "SELECT * FROM outreach_logs WHERE student_id = ? ORDER BY id DESC LIMIT ?", (student_id[:64], limit))
    else:
        rows = fetch_all(get_db(), "SELECT * FROM outreach_logs ORDER BY id DESC LIMIT ?", (limit,))
    return jsonify([{**row, "created_at": row["created_at"].isoformat() if hasattr(row["created_at"], "isoformat") else row["created_at"]} for row in rows])