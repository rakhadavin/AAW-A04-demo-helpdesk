import logging
import os
import time
from contextlib import contextmanager

from flask import Flask, jsonify, render_template, request
from opentelemetry import trace
from psycopg import connect
from psycopg.rows import dict_row
from werkzeug.exceptions import HTTPException

from observability import (
    SERVICE_NAME,
    configure_observability,
    log_event,
    log_exception,
    metrics_response,
    observe_db_query,
    record_ticket_created,
    record_ticket_status_update,
    set_ticket_status_snapshot,
)

DATABASE_URL = os.environ.get(
    "DATABASE_URL",
    "postgresql://helpdesk:helpdesk@localhost:5540/helpdesk",
)
PORT = int(os.environ.get("PORT", "5000"))

VALID_PRIORITIES = {"low", "medium", "high"}
VALID_STATUSES = {"open", "in_progress", "resolved"}
TRACER = trace.get_tracer(SERVICE_NAME)

app = Flask(__name__)
configure_observability(app)


def get_connection():
    return connect(DATABASE_URL, row_factory=dict_row)


@contextmanager
def monitored_cursor(operation):
    started_at = time.perf_counter()

    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                yield cur
        observe_db_query(operation, time.perf_counter() - started_at, "success")
    except Exception as error:
        observe_db_query(operation, time.perf_counter() - started_at, "error")
        log_exception("db.operation.failed", error, operation=operation)
        raise


def wait_for_db(max_attempts=30, delay_seconds=2):
    last_error = None

    for _ in range(max_attempts):
        try:
            with get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    cur.fetchone()
            return
        except Exception as error:  # pragma: no cover - startup retry path
            last_error = error
            time.sleep(delay_seconds)

    raise RuntimeError(f"Database is not ready: {last_error}")


def fetch_departments():
    with monitored_cursor("fetch_departments") as cur:
        cur.execute(
            """
            SELECT id, name
            FROM departments
            ORDER BY name ASC
            """
        )
        return cur.fetchall()


def fetch_ticket_summary():
    summary = {"open": 0, "in_progress": 0, "resolved": 0}

    with monitored_cursor("fetch_ticket_summary") as cur:
        cur.execute(
            """
            SELECT status, COUNT(*) AS total
            FROM tickets
            GROUP BY status
            """
        )
        for row in cur.fetchall():
            summary[row["status"]] = row["total"]

    set_ticket_status_snapshot(summary)
    return summary


def fetch_tickets():
    with monitored_cursor("fetch_tickets") as cur:
        cur.execute(
            """
            SELECT
              t.id,
              t.title,
              t.description,
              t.reporter_name AS "reporterName",
              t.priority,
              t.status,
              t.created_at AS "createdAt",
              d.id AS "departmentId",
              d.name AS "departmentName"
            FROM tickets t
            JOIN departments d ON d.id = t.department_id
            ORDER BY t.created_at DESC, t.id DESC
            """
        )
        return cur.fetchall()


def serialize_ticket(ticket):
    serialized = dict(ticket)

    created_at = serialized.get("createdAt")
    if created_at is not None:
        serialized["createdAt"] = created_at.isoformat()

    return serialized


def serialize_tickets(tickets):
    return [serialize_ticket(ticket) for ticket in tickets]


@app.get("/")
def home():
    return render_template("index.html")


@app.get("/metrics")
def metrics():
    return metrics_response()


@app.get("/health")
def health():
    with monitored_cursor("health_ticket_count") as cur:
        cur.execute("SELECT COUNT(*) AS total FROM tickets")
        total = cur.fetchone()["total"]

    return jsonify(
        {
            "status": "ok",
            "service": "helpdesk-backend",
            "ticketCount": total,
        }
    )


@app.get("/api/departments")
def list_departments():
    return jsonify(fetch_departments())


@app.get("/api/tickets/summary")
def ticket_summary():
    return jsonify(fetch_ticket_summary())


@app.get("/api/tickets")
def list_tickets():
    return jsonify(serialize_tickets(fetch_tickets()))


@app.post("/api/tickets")
def create_ticket():
    payload = request.get_json(silent=True) or {}

    title = str(payload.get("title", "")).strip()
    description = str(payload.get("description", "")).strip()
    reporter_name = str(payload.get("reporterName", "")).strip()
    priority = str(payload.get("priority", "medium")).strip().lower()
    department_id = payload.get("departmentId")

    if not title:
        return jsonify({"error": "Title is required"}), 400
    if not reporter_name:
        return jsonify({"error": "Reporter name is required"}), 400
    if priority not in VALID_PRIORITIES:
        return jsonify({"error": "Priority must be low, medium, or high"}), 400
    if not isinstance(department_id, int):
        return jsonify({"error": "Department must be selected"}), 400

    with TRACER.start_as_current_span("ticket.create") as span:
        span.set_attribute("helpdesk.department_id", department_id)
        span.set_attribute("helpdesk.priority", priority)

        with monitored_cursor("create_ticket") as cur:
            cur.execute(
                """
                INSERT INTO tickets (title, description, reporter_name, priority, department_id)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING
                  id,
                  title,
                  description,
                  reporter_name AS "reporterName",
                  priority,
                  status,
                  created_at AS "createdAt",
                  department_id AS "departmentId"
                """,
                (title, description, reporter_name, priority, department_id),
            )
            ticket = cur.fetchone()

            cur.execute(
                """
                SELECT name
                FROM departments
                WHERE id = %s
                """,
                (department_id,),
            )
            department = cur.fetchone()

    ticket["departmentName"] = department["name"] if department else "Unknown"
    record_ticket_created(ticket["departmentName"], priority)
    fetch_ticket_summary()
    log_event(
        logging.INFO,
        "ticket.created",
        ticket_id=ticket["id"],
        department=ticket["departmentName"],
        priority=priority,
        reporter_name=reporter_name,
    )
    return jsonify(serialize_ticket(ticket)), 201


@app.patch("/api/tickets/<int:ticket_id>/status")
def update_ticket_status(ticket_id):
    payload = request.get_json(silent=True) or {}
    status = str(payload.get("status", "")).strip().lower()

    if status not in VALID_STATUSES:
        return jsonify({"error": "Status must be open, in_progress, or resolved"}), 400

    with TRACER.start_as_current_span("ticket.status_update") as span:
        span.set_attribute("helpdesk.ticket_id", ticket_id)
        span.set_attribute("helpdesk.target_status", status)

        with monitored_cursor("update_ticket_status") as cur:
            cur.execute(
                """
                SELECT status, department_id
                FROM tickets
                WHERE id = %s
                """,
                (ticket_id,),
            )
            current_ticket = cur.fetchone()

            if not current_ticket:
                return jsonify({"error": "Ticket not found"}), 404

            cur.execute(
                """
                UPDATE tickets
                SET status = %s
                WHERE id = %s
                RETURNING
                  id,
                  title,
                  description,
                  reporter_name AS "reporterName",
                  priority,
                  status,
                  created_at AS "createdAt",
                  department_id AS "departmentId"
                """,
                (status, ticket_id),
            )
            ticket = cur.fetchone()

            cur.execute(
                """
                SELECT name
                FROM departments
                WHERE id = %s
                """,
                (ticket["departmentId"],),
            )
            department = cur.fetchone()

    ticket["departmentName"] = department["name"] if department else "Unknown"
    record_ticket_status_update(
        ticket["departmentName"], current_ticket["status"], status
    )
    fetch_ticket_summary()
    log_event(
        logging.INFO,
        "ticket.status.updated",
        ticket_id=ticket["id"],
        department=ticket["departmentName"],
        from_status=current_ticket["status"],
        to_status=status,
    )
    return jsonify(serialize_ticket(ticket))


@app.errorhandler(Exception)
def handle_exception(error):
    if isinstance(error, HTTPException):
        return error

    log_exception("http.unhandled_exception", error, path=request.path)

    if request.path.startswith("/api/") or request.path in {"/health", "/metrics"}:
        return jsonify({"error": "Internal server error"}), 500

    return "Internal server error", 500


if __name__ == "__main__":
    wait_for_db()
    log_event(logging.INFO, "application.started", port=PORT)
    app.run(host="0.0.0.0", port=PORT, debug=False)