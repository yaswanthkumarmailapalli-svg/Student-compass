import logging
from pathlib import Path

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parent
BACKEND_ENV = BACKEND_DIR / ".env"
load_dotenv(BACKEND_ENV, override=True)
if not BACKEND_ENV.is_file():
    load_dotenv(BACKEND_DIR.parent / ".env", override=True)

from flask import Flask, g, jsonify, request, send_from_directory
from flask_cors import CORS
from config import Config
from database.db import close_db, fetch_one, get_db, init_db
from models.db_models import utc_now
from routes.governance_routes import governance_bp
from routes.prediction_routes import prediction_bp
from routes.scholarship_routes import scholarship_bp
from routes.triage_routes import triage_bp

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("student_compass")
FRONTEND_DIR = BACKEND_DIR.parent / "frontend"


def create_app() -> Flask:
    app = Flask(__name__, static_folder=str(FRONTEND_DIR), static_url_path="")
    app.config.from_object(Config)
    CORS(
        app,
        origins=Config.SC_CORS_ORIGINS,
        supports_credentials=False,
        allow_headers=["Content-Type", "Authorization", "Accept"],
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    )

    try:
        init_db()
        logger.info("Student Compass (Flask): SQL tables verified/created successfully.")
    except Exception as exc:
        logger.warning("Could not initialize SQL database (%s). Check the configured database.", type(exc).__name__)

    @app.get("/health")
    def health_check():
        try:
            fetch_one(get_db(), "SELECT 1 AS ok")
            db_status = "connected"
        except Exception as exc:
            db_status = f"unavailable ({type(exc).__name__})"
        return jsonify({"status": "healthy", "service": "Student Compass", "database": db_status})

    @app.teardown_appcontext
    def shutdown_database(exception=None):
        close_db(exception)

    @app.errorhandler(404)
    def handle_not_found(err):
        return jsonify({"detail": "Resource not found."}), 404

    @app.errorhandler(500)
    def handle_server_error(err):
        conn = g.get("sql_connection")
        if conn is not None:
            conn.rollback()
        return jsonify({"detail": "Internal server error."}), 500

    app.register_blueprint(prediction_bp)
    app.register_blueprint(triage_bp)
    app.register_blueprint(governance_bp)
    app.register_blueprint(scholarship_bp)

    @app.get("/")
    def serve_frontend():
        return send_from_directory(FRONTEND_DIR, "index.html")

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8000, debug=False)
