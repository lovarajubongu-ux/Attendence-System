from contextlib import contextmanager
from datetime import datetime
import json
import os
import platform
import re
import secrets
import sqlite3
import threading
import webbrowser

import click
from flask import Flask, flash, redirect, render_template, request, session, url_for
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFProtect
from sqlalchemy import CheckConstraint, ForeignKey, Index, event, inspect, text
from sqlalchemy.engine import Engine, URL
from sqlalchemy.exc import IntegrityError
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
JSON_FILE = os.path.join(PROJECT_DIR, "database.json")
MIN_PASSWORD_LENGTH = 4
APP_ENV = os.environ.get("APP_ENV", "").lower()
IS_PRODUCTION = APP_ENV == "production"

if APP_ENV not in ("development", "production"):
    raise RuntimeError(
        "Set APP_ENV explicitly to either 'development' or 'production'."
    )

secret_key = os.environ.get("FLASK_SECRET_KEY", "")
if len(secret_key) < 32:
    raise RuntimeError(
        "Set FLASK_SECRET_KEY to a persistent random value of at least 32 characters."
    )

database_url = os.environ.get("DATABASE_URL")
rate_limit_storage_uri = os.environ.get("RATELIMIT_STORAGE_URI")
trusted_hosts = [
    host.strip()
    for host in os.environ.get("ALLOWED_HOSTS", "").split(",")
    if host.strip()
]
if IS_PRODUCTION:
    if not database_url or not database_url.startswith(
        ("postgresql://", "postgresql+psycopg://", "postgres://")
    ):
        raise RuntimeError(
            "Production requires DATABASE_URL pointing to PostgreSQL."
        )
    if not rate_limit_storage_uri or not rate_limit_storage_uri.startswith(
        ("redis://", "rediss://")
    ):
        raise RuntimeError(
            "Production requires RATELIMIT_STORAGE_URI pointing to shared Redis."
        )
    if os.environ.get("TRUST_PROXY_HEADERS") != "1":
        raise RuntimeError(
            "Set TRUST_PROXY_HEADERS=1 when deployed behind a trusted reverse proxy."
        )
    if not trusted_hosts:
        raise RuntimeError(
            "Set ALLOWED_HOSTS to the public host names served by this deployment."
        )

if database_url and database_url.startswith("postgres://"):
    database_url = database_url.replace("postgres://", "postgresql+psycopg://", 1)
elif database_url and database_url.startswith("postgresql://"):
    database_url = database_url.replace(
        "postgresql://", "postgresql+psycopg://", 1
    )

app = Flask(__name__)
app.config.update(
    SECRET_KEY=secret_key,
    SQLALCHEMY_DATABASE_URI=database_url
    or URL.create(
        "sqlite",
        database=os.environ.get(
            "ATTENDANCE_DB_PATH", os.path.join(PROJECT_DIR, "attendance.db")
        ),
    ),
    SQLALCHEMY_TRACK_MODIFICATIONS=False,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=IS_PRODUCTION,
    WTF_CSRF_SSL_STRICT=IS_PRODUCTION,
    TRUSTED_HOSTS=trusted_hosts or None,
    PREFERRED_URL_SCHEME="https" if IS_PRODUCTION else "http",
)

if database_url and database_url.startswith("postgresql+psycopg://"):
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True}
else:
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
        "connect_args": {"check_same_thread": False}
    }

db = SQLAlchemy(app)
csrf = CSRFProtect(app)
limiter = Limiter(
    key_func=get_remote_address,
    storage_uri=rate_limit_storage_uri or "memory://",
    default_limits=[],
)
limiter.init_app(app)

if IS_PRODUCTION:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


@event.listens_for(Engine, "connect")
def enable_sqlite_foreign_keys(connection, connection_record):
    del connection_record
    if isinstance(connection, sqlite3.Connection):
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


class Student(db.Model):
    __tablename__ = "students"

    student_id = db.Column(db.Integer, primary_key=True)
    student_name = db.Column(db.String(200), nullable=False)
    department = db.Column(db.String(100), nullable=False)
    year = db.Column(db.Integer, nullable=False)


class User(db.Model):
    __tablename__ = "users"

    username = db.Column(db.String(150), primary_key=True)
    password_hash = db.Column(db.String(255), nullable=False)
    student_id = db.Column(db.Integer, ForeignKey("students.student_id"))
    must_change_password = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )


class Subject(db.Model):
    __tablename__ = "subjects"

    subject_id = db.Column(db.Integer, primary_key=True)
    subject_name = db.Column(db.String(200), nullable=False, unique=True)


class Department(db.Model):
    __tablename__ = "departments"

    department = db.Column(db.String(100), primary_key=True)


class AcademicYear(db.Model):
    __tablename__ = "academic_years"

    year = db.Column(db.Integer, primary_key=True)


class AttendanceRecord(db.Model):
    __tablename__ = "attendance_records"
    __table_args__ = (
        CheckConstraint(
            "status IN ('Present', 'Absent')", name="ck_attendance_status"
        ),
        Index("attendance_student_subject", "student_id", "subject_id"),
    )

    attendance_id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(
        db.Integer, ForeignKey("students.student_id"), nullable=False
    )
    subject_id = db.Column(
        db.Integer, ForeignKey("subjects.subject_id"), nullable=False
    )
    attendance_date = db.Column(db.String(10), nullable=False)
    status = db.Column(db.String(10), nullable=False)


class AppMetadata(db.Model):
    __tablename__ = "app_metadata"

    key = db.Column(db.String(100), primary_key=True)
    value = db.Column(db.String(255), nullable=False)


@contextmanager
def database_connection():
    with db.engine.begin() as connection:
        yield connection


def _bind_statement(statement, parameters):
    parameter_values = tuple(parameters)
    index = 0
    bindings = {}

    def replace_placeholder(_match):
        del _match
        nonlocal index
        key = f"p{index}"
        bindings[key] = parameter_values[index]
        index += 1
        return f":{key}"

    statement = re.sub(r"\?", replace_placeholder, statement)
    if index != len(parameter_values):
        raise ValueError("SQL parameter count does not match its placeholders.")
    return text(statement), bindings


def _execute(connection, statement, parameters=()):
    if isinstance(parameters, dict):
        return connection.execute(text(statement), parameters)
    sql_statement, bindings = _bind_statement(statement, parameters)
    return connection.execute(sql_statement, bindings)


def _execute_many(connection, statement, parameter_rows):
    parameter_rows = list(parameter_rows)
    if not parameter_rows:
        return None

    first_statement, _ = _bind_statement(statement, parameter_rows[0])
    parameter_count = len(parameter_rows[0])
    bindings = []
    for row in parameter_rows:
        if len(row) != parameter_count:
            raise ValueError("SQL parameter rows have inconsistent lengths.")
        bindings.append({f"p{index}": value for index, value in enumerate(row)})
    return connection.execute(first_statement, bindings)


def _ensure_password_reset_column():
    columns = {
        column["name"] for column in inspect(db.engine).get_columns("users")
    }
    if "must_change_password" not in columns:
        with db.engine.begin() as connection:
            connection.exec_driver_sql(
                "ALTER TABLE users ADD COLUMN "
                "must_change_password BOOLEAN NOT NULL DEFAULT TRUE"
            )


def _sync_postgresql_sequences(connection):
    if db.engine.dialect.name != "postgresql":
        return
    for table, column in (
        ("students", "student_id"),
        ("subjects", "subject_id"),
        ("attendance_records", "attendance_id"),
    ):
        connection.exec_driver_sql(
            f"""
            SELECT setval(
                pg_get_serial_sequence('{table}', '{column}'),
                COALESCE((SELECT MAX({column}) FROM {table}), 0) + 1,
                false
            )
            """
        )


def initialize_database(json_path=None, sqlite_path=None):
    if json_path and sqlite_path:
        raise ValueError("Choose only one legacy data source.")

    with app.app_context():
        db.create_all()
        _ensure_password_reset_column()

        with database_connection() as connection:
            imported = _execute(
                connection,
                "SELECT value FROM app_metadata WHERE key = ?",
                ("json_imported",),
            ).mappings().first()
            if imported:
                if json_path or sqlite_path:
                    raise ValueError(
                        "This database is already initialized; refusing to import "
                        "the legacy data a second time."
                    )
                return

            source_json = json_path
            if (
                source_json is None
                and sqlite_path is None
                and not IS_PRODUCTION
                and os.path.exists(JSON_FILE)
            ):
                source_json = JSON_FILE

            if sqlite_path:
                _import_sqlite_data(connection, sqlite_path)
            elif source_json:
                with open(source_json, "r", encoding="utf-8") as file:
                    data = json.load(file)
                _import_json_data(connection, data)
            else:
                _create_initial_data(connection)

            _sync_postgresql_sequences(connection)
            _execute(
                connection,
                "INSERT INTO app_metadata (key, value) VALUES (?, ?)",
                ("json_imported", "1"),
            )


def _import_sqlite_data(connection, sqlite_path):
    source = sqlite3.connect(sqlite_path)
    source.row_factory = sqlite3.Row
    try:
        tables = {
            row["name"]
            for row in source.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        required_tables = {"students", "users", "subjects", "attendance_records"}
        missing_tables = required_tables - tables
        if missing_tables:
            raise ValueError(
                "The SQLite source is missing required tables: "
                + ", ".join(sorted(missing_tables))
            )

        for student in source.execute(
            "SELECT student_id, student_name, department, year FROM students"
        ):
            _execute(
                connection,
                """
                INSERT INTO students (student_id, student_name, department, year)
                VALUES (?, ?, ?, ?)
                """,
                tuple(student),
            )

        for subject in source.execute(
            "SELECT subject_id, subject_name FROM subjects"
        ):
            _execute(
                connection,
                "INSERT INTO subjects (subject_id, subject_name) VALUES (?, ?)",
                tuple(subject),
            )

        if "departments" in tables:
            departments = [
                row["department"]
                for row in source.execute(
                    "SELECT department FROM departments"
                ).fetchall()
            ]
        else:
            departments = ["CSE", "ECE", "MECH", "IT"]
        for department in departments:
            _execute(
                connection,
                "INSERT INTO departments (department) VALUES (?)",
                (department,),
            )

        if "academic_years" in tables:
            years = [
                row["year"]
                for row in source.execute(
                    "SELECT year FROM academic_years"
                ).fetchall()
            ]
        else:
            years = [1, 2, 3, 4]
        for year in years:
            _execute(
                connection,
                "INSERT INTO academic_years (year) VALUES (?)",
                (year,),
            )

        user_columns = {
            row["name"] for row in source.execute("PRAGMA table_info(users)")
        }
        username_column = (
            "username" if "username" in user_columns else "usernarne"
        )
        password_column = (
            "password_hash" if "password_hash" in user_columns else "password"
        )
        if username_column not in user_columns or password_column not in user_columns:
            raise ValueError("The SQLite users table has no supported credentials.")

        for user in source.execute(
            f"SELECT {username_column}, {password_column}, student_id FROM users"
        ):
            stored_password = str(user[password_column])
            if not stored_password.startswith(("scrypt:", "pbkdf2:")):
                stored_password = generate_password_hash(stored_password)
            _execute(
                connection,
                """
                INSERT INTO users
                    (username, password_hash, student_id, must_change_password)
                VALUES (?, ?, ?, ?)
                """,
                (user[username_column], stored_password, user["student_id"], True),
            )

        attendance_columns = {
            row["name"]
            for row in source.execute("PRAGMA table_info(attendance_records)")
        }
        date_column = (
            "attendance_date" if "attendance_date" in attendance_columns else "date"
        )
        for record in source.execute(
            "SELECT student_id, subject_id, "
            f"{date_column} AS attendance_date, status FROM attendance_records"
        ):
            _execute(
                connection,
                """
                INSERT INTO attendance_records
                    (student_id, subject_id, attendance_date, status)
                VALUES (?, ?, ?, ?)
                """,
                tuple(record),
            )
    finally:
        source.close()


def _import_json_data(connection, data):
    for student in data.get("students", []):
        _execute(
            connection,
            """
            INSERT INTO students (student_id, student_name, department, year)
            VALUES (?, ?, ?, ?)
            """,
            (
                student["student_id"],
                student["student_name"],
                student["department"],
                student["year"],
            ),
        )

    for subject in data.get("subjects", []):
        _execute(
            connection,
            "INSERT INTO subjects (subject_id, subject_name) VALUES (?, ?)",
            (subject["subject_id"], subject["subject_name"]),
        )

    for department in data.get("departments", ["CSE", "ECE", "MECH", "IT"]):
        _execute(
            connection,
            "INSERT INTO departments (department) VALUES (?)",
            (department,),
        )

    for year in data.get("years", [1, 2, 3, 4]):
        _execute(connection, "INSERT INTO academic_years (year) VALUES (?)", (year,))

    for user in data.get("users", []):
        username = user.get("username", user.get("usernarne"))
        if not username:
            raise ValueError("A user in the JSON file is missing a username.")
        password = user.get("password")
        if password is None:
            raise ValueError(f"User {username!r} is missing a password.")
        _execute(
            connection,
            """
            INSERT INTO users
                (username, password_hash, student_id, must_change_password)
            VALUES (?, ?, ?, ?)
            """,
            (
                username,
                generate_password_hash(str(password)),
                user.get("student_id"),
                True,
            ),
        )

    _execute_many(
        connection,
        """
        INSERT INTO attendance_records
            (student_id, subject_id, attendance_date, status)
        VALUES (?, ?, ?, ?)
        """,
        [
            (
                record["student_id"],
                record["subject_id"],
                record["date"],
                record["status"],
            )
            for record in data.get("attendance_records", [])
        ],
    )


def _create_initial_data(connection):
    for department in ("CSE", "ECE", "MECH", "IT"):
        _execute(
            connection,
            "INSERT INTO departments (department) VALUES (?) ON CONFLICT DO NOTHING",
            (department,),
        )
    for year in (1, 2, 3, 4):
        _execute(
            connection,
            "INSERT INTO academic_years (year) VALUES (?) ON CONFLICT DO NOTHING",
            (year,),
        )
    for subject_id, subject_name in ((1, "Mathematics"), (2, "Physics")):
        _execute(
            connection,
            """
            INSERT INTO subjects (subject_id, subject_name)
            VALUES (?, ?)
            ON CONFLICT DO NOTHING
            """,
            (subject_id, subject_name),
        )

    if not IS_PRODUCTION:
        initial_password = secrets.token_urlsafe(24)
        _execute(
            connection,
            """
            INSERT INTO users
                (username, password_hash, student_id, must_change_password)
            VALUES (?, ?, ?, ?)
            """,
            ("admin", generate_password_hash(initial_password), None, False),
        )
        print(
            "Initial admin account created. "
            f"Username: admin  Password: {initial_password}"
        )


def load_db():
    with database_connection() as connection:
        return {
            "students": [
                dict(row)
                for row in _execute(
                    connection,
                    "SELECT student_id, student_name, department, year "
                    "FROM students ORDER BY student_id",
                ).mappings().all()
            ],
            "subjects": [
                dict(row)
                for row in _execute(
                    connection,
                    "SELECT subject_id, subject_name FROM subjects ORDER BY subject_id",
                ).mappings().all()
            ],
            "departments": [
                row["department"]
                for row in _execute(
                    connection,
                    "SELECT department FROM departments ORDER BY department",
                ).mappings().all()
            ],
            "years": [
                row["year"]
                for row in _execute(
                    connection,
                    "SELECT year FROM academic_years ORDER BY year",
                ).mappings().all()
            ],
            "attendance_records": [
                {
                    "student_id": row["student_id"],
                    "subject_id": row["subject_id"],
                    "date": row["attendance_date"],
                    "status": row["status"],
                }
                for row in _execute(
                    connection,
                    """
                    SELECT student_id, subject_id, attendance_date, status
                    FROM attendance_records
                    ORDER BY attendance_id
                    """,
                ).mappings().all()
            ],
        }


@app.cli.command("init-db")
@click.option(
    "--json-path",
    type=click.Path(exists=True, dir_okay=False, readable=True),
    help="Import existing attendance data from a private JSON backup.",
)
@click.option(
    "--sqlite-path",
    type=click.Path(exists=True, dir_okay=False, readable=True),
    help="Import existing attendance data from a private SQLite database.",
)
def init_db_command(json_path, sqlite_path):
    """Create the schema and optionally import legacy attendance data."""
    try:
        initialize_database(json_path=json_path, sqlite_path=sqlite_path)
    except ValueError as error:
        raise click.ClickException(str(error)) from error
    with database_connection() as connection:
        user_count = _execute(
            connection, "SELECT COUNT(*) AS count FROM users"
        ).mappings().one()["count"]

    if not user_count:
        username = os.environ.get("INITIAL_ADMIN_USERNAME", "").strip()
        password = os.environ.get("INITIAL_ADMIN_PASSWORD", "")
        if not username or len(password) < MIN_PASSWORD_LENGTH:
            raise click.ClickException(
                f"Set INITIAL_ADMIN_USERNAME and an {MIN_PASSWORD_LENGTH}+ character "
                "INITIAL_ADMIN_PASSWORD before initializing an empty database."
            )
        with database_connection() as connection:
            _execute(
                connection,
                """
                INSERT INTO users
                    (username, password_hash, student_id, must_change_password)
                VALUES (?, ?, ?, ?)
                """,
                (username, generate_password_hash(password), None, True),
            )

    click.echo("Database initialized. Existing accounts must change passwords.")
    if json_path or sqlite_path:
        click.echo(
            "Legacy data was imported. Move the source backup outside the "
            "deployed application directory before starting the web app."
        )


@app.before_request
def ensure_database_initialized():
    if app.config.get("DATABASE_INITIALIZED"):
        return None

    if IS_PRODUCTION:
        if os.path.exists(JSON_FILE):
            raise RuntimeError(
                "database.json contains plaintext passwords. Import it with "
                "'flask --app wsgi init-db --json-path ...', then move it "
                "outside the deployed application directory."
            )
        inspector = inspect(db.engine)
        required_tables = {
            "users",
            "students",
            "subjects",
            "departments",
            "academic_years",
            "attendance_records",
            "app_metadata",
        }
        if not required_tables.issubset(set(inspector.get_table_names())):
            raise RuntimeError(
                "Production database is not initialized. Run "
                "'flask --app wsgi init-db' before starting the web workers."
            )
        columns = {
            column["name"] for column in inspector.get_columns("users")
        }
        if "must_change_password" not in columns:
            raise RuntimeError(
                "Production database schema is outdated. Run "
                "'flask --app wsgi init-db' before starting the web workers."
            )
        with database_connection() as connection:
            user_count = _execute(
                connection, "SELECT COUNT(*) AS count FROM users"
            ).mappings().one()["count"]
        if not user_count:
            raise RuntimeError(
                "Production database has no users. Initialize it with "
                "'flask --app wsgi init-db' before starting the web workers."
            )
    else:
        initialize_database()

    app.config["DATABASE_INITIALIZED"] = True
    return None


@app.before_request
def require_password_change():
    if (
        session.get("must_change_password")
        and request.endpoint not in ("change_password", "logout", "static")
    ):
        return redirect(url_for("change_password"))
    return None


def attendance_percentage(records):
    if not records:
        return 0
    return sum(record["status"] == "Present" for record in records) / len(records) * 100


@app.route("/", methods=["GET", "POST"])
@limiter.limit("5 per minute", methods=["POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        with database_connection() as connection:
            user = _execute(
                connection,
                """
                SELECT username, password_hash, student_id, must_change_password
                FROM users WHERE username = ?
                """,
                (username,),
            ).mappings().first()

        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session["user"] = user["username"]
            session["student_id"] = user["student_id"]
            if user["must_change_password"]:
                session["must_change_password"] = True
                return redirect(url_for("change_password"))
            if user["student_id"] is None:
                return redirect(url_for("dashboard"))
            return redirect(url_for("student_dashboard"))
        return "Invalid login.", 401

    return render_template("login.html")


@app.route("/dashboard", methods=["GET", "POST"])
def dashboard():
    if "user" not in session or session.get("student_id") is not None:
        return redirect("/")

    data = load_db()
    selected_department = request.args.get("department", "all")
    if selected_department not in data["departments"] and selected_department != "all":
        selected_department = "all"

    selected_year = request.args.get("year", "all")
    valid_years = {str(year) for year in data["years"]}
    if selected_year not in valid_years and selected_year != "all":
        selected_year = "all"

    dashboard_url = url_for(
        "dashboard", department=selected_department, year=selected_year
    )

    if request.method == "POST":
        if "add_student_trigger" in request.form:
            name = request.form.get("new_student_name", "").strip()
            username = request.form.get("new_student_username", "").strip()
            password = request.form.get("new_student_password", "")
            department = request.form.get("new_student_dept", "")
            try:
                year = int(request.form.get("new_student_year", ""))
            except ValueError:
                year = None

            if not name or not username:
                flash("Enter the student's name and username.", "error")
            elif len(password) < MIN_PASSWORD_LENGTH:
                flash(
                    f"The initial password must be at least {MIN_PASSWORD_LENGTH} characters.",
                    "error",
                )
            elif department not in data["departments"] or year not in data["years"]:
                flash("Choose a valid department and academic year.", "error")
            else:
                try:
                    with database_connection() as connection:
                        student_id = _execute(
                            connection,
                            """
                            INSERT INTO students (student_name, department, year)
                            VALUES (?, ?, ?)
                            RETURNING student_id
                            """,
                            (name, department, year),
                        ).scalar_one()
                        _execute(
                            connection,
                            """
                            INSERT INTO users
                                (username, password_hash, student_id, must_change_password)
                            VALUES (?, ?, ?, ?)
                            """,
                            (
                                username,
                                generate_password_hash(password),
                                student_id,
                                False,
                            ),
                        )
                    flash(f"Student {name} and login account {username} were added.", "success")
                except IntegrityError:
                    flash("That username is already in use.", "error")

        elif "add_subject_trigger" in request.form:
            subject_name = request.form.get("new_subject_name", "").strip()
            if subject_name:
                try:
                    with database_connection() as connection:
                        _execute(
                            connection,
                            "INSERT INTO subjects (subject_name) VALUES (?)",
                            (subject_name,),
                        )
                    flash("Subject added.", "success")
                except IntegrityError:
                    flash("That subject already exists.", "error")

        elif "add_dept_trigger" in request.form:
            department = request.form.get("new_dept_name", "").upper().strip()
            if department:
                with database_connection() as connection:
                    _execute(
                        connection,
                        "INSERT INTO departments (department) VALUES (?) "
                        "ON CONFLICT DO NOTHING",
                        (department,),
                    )
                flash("Department added.", "success")

        elif "add_year_trigger" in request.form:
            try:
                year = int(request.form.get("new_year_num", ""))
            except ValueError:
                year = None
            if year is None or year < 1:
                flash("Enter a valid academic year.", "error")
            else:
                with database_connection() as connection:
                    _execute(
                        connection,
                        "INSERT INTO academic_years (year) VALUES (?) "
                        "ON CONFLICT DO NOTHING",
                        (year,),
                    )
                flash("Academic year added.", "success")

        elif "bulk_attendance_trigger" in request.form:
            try:
                subject_id = int(request.form.get("subject_id", ""))
                student_ids = [
                    int(student_id) for student_id in request.form.getlist("student_ids")
                ]
            except ValueError:
                flash("Select a valid subject and student list.", "error")
                return redirect(dashboard_url)

            attendance = []
            for student_id in student_ids:
                status = request.form.get(f"status_{student_id}")
                if status not in ("Present", "Absent"):
                    flash("Choose Present or Absent for every student.", "error")
                    return redirect(dashboard_url)
                attendance.append(
                    (
                        student_id,
                        subject_id,
                        datetime.now().strftime("%Y-%m-%d"),
                        status,
                    )
                )

            try:
                with database_connection() as connection:
                    _execute_many(
                        connection,
                        """
                        INSERT INTO attendance_records
                            (student_id, subject_id, attendance_date, status)
                        VALUES (?, ?, ?, ?)
                        """,
                        attendance,
                    )
                flash("Attendance saved.", "success")
            except IntegrityError:
                flash("The selected subject or student is no longer available.", "error")

        return redirect(dashboard_url)

    year_groups = {}
    for student in data["students"]:
        if (
            selected_department != "all"
            and student["department"] != selected_department
        ):
            continue
        if selected_year != "all" and str(student["year"]) != selected_year:
            continue

        student_records = [
            record
            for record in data["attendance_records"]
            if record["student_id"] == student["student_id"]
        ]
        subject_percentages = []
        for subject in data["subjects"]:
            subject_records = [
                record
                for record in student_records
                if record["subject_id"] == subject["subject_id"]
            ]
            subject_percentages.append(
                {
                    "name": subject["subject_name"],
                    "percent": attendance_percentage(subject_records),
                }
            )

        year_label = f"Year {student['year']}"
        year_groups.setdefault(year_label, []).append(
            {
                **student,
                "overall_percent": attendance_percentage(student_records),
                "subject_percentages": subject_percentages,
            }
        )

    return render_template(
        "dashboard.html",
        year_groups=year_groups,
        subjects=data["subjects"],
        departments=data["departments"],
        years=data["years"],
        selected_department=selected_department,
        selected_year=selected_year,
        username=session["user"],
    )


@app.route("/student_dashboard")
def student_dashboard():
    student_id = session.get("student_id")
    if student_id is None:
        return redirect("/")

    data = load_db()
    student = next(
        (item for item in data["students"] if item["student_id"] == student_id),
        None,
    )
    if student is None:
        session.clear()
        return redirect("/")

    student_records = [
        record
        for record in data["attendance_records"]
        if record["student_id"] == student_id
    ]
    subject_names = {
        subject["subject_id"]: subject["subject_name"]
        for subject in data["subjects"]
    }
    attendance_history = [
        {
            "date": record["date"],
            "subject": subject_names.get(record["subject_id"], "Unknown subject"),
            "status": record["status"],
        }
        for record in student_records
    ]
    attendance_history.sort(
        key=lambda record: (record["date"], record["subject"]),
        reverse=True,
    )

    subject_percentages = []
    for subject in data["subjects"]:
        subject_records = [
            record
            for record in student_records
            if record["subject_id"] == subject["subject_id"]
        ]
        subject_percentages.append(
            {
                "name": subject["subject_name"],
                "percent": attendance_percentage(subject_records),
                "present": sum(
                    record["status"] == "Present" for record in subject_records
                ),
                "total": len(subject_records),
            }
        )

    return render_template(
        "student_dashboard.html",
        data={
            "name": student["student_name"],
            "overall_percent": attendance_percentage(student_records),
            "subjects": subject_percentages,
            "attendance_history": attendance_history,
        },
    )


@app.route("/change-password", methods=["GET", "POST"])
def change_password():
    username = session.get("user")
    if not username:
        return redirect("/")

    if request.method == "GET":
        return render_template("change_password.html")

    current_password = request.form.get("current_password", "")
    new_password = request.form.get("new_password", "")
    confirmation = request.form.get("confirm_password", "")

    with database_connection() as connection:
        user = _execute(
            connection,
            """
            SELECT password_hash, student_id
            FROM users WHERE username = ?
            """,
            (username,),
        ).mappings().first()
        if not user:
            session.clear()
            return redirect("/")
        if not check_password_hash(user["password_hash"], current_password):
            flash("Current password is incorrect.", "error")
        elif len(new_password) < MIN_PASSWORD_LENGTH:
            flash(
                f"New password must be at least {MIN_PASSWORD_LENGTH} characters.",
                "error",
            )
        elif new_password != confirmation:
            flash("The new passwords do not match.", "error")
        elif check_password_hash(user["password_hash"], new_password):
            flash("Choose a password you have not used before.", "error")
        else:
            _execute(
                connection,
                """
                UPDATE users
                SET password_hash = ?, must_change_password = ?
                WHERE username = ?
                """,
                (generate_password_hash(new_password), False, username),
            )
            flash("Password changed successfully.", "success")
            session.pop("must_change_password", None)

    if user["student_id"] is None:
        return redirect(url_for("dashboard"))
    return redirect(url_for("student_dashboard"))


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect("/")


@app.errorhandler(429)
def rate_limit_exceeded(_error):
    del _error
    return "Too many login attempts. Please wait a minute and try again.", 429


@app.after_request
def set_production_security_headers(response):
    if IS_PRODUCTION:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault(
            "Referrer-Policy", "strict-origin-when-cross-origin"
        )
    return response


def open_in_edge(url):
    if platform.system() == "Windows":
        edge_paths = [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        ]
        edge_exe = next((path for path in edge_paths if os.path.exists(path)), None)
        if edge_exe:
            webbrowser.register("edge", None, webbrowser.BackgroundBrowser(edge_exe))
            webbrowser.get("edge").open(url)
            return
    webbrowser.open(url)


if __name__ == "__main__":
    if IS_PRODUCTION:
        raise SystemExit(
            "Do not use the Flask development server in production. "
            "Run the WSGI app with Gunicorn."
        )
    port = 5000
    url = f"http://127.0.0.1:{port}"
    threading.Timer(1.0, lambda: open_in_edge(url)).start()
    app.run(debug=True, port=port)
