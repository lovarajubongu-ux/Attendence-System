import json
import os
import re
import sqlite3
import tempfile
import unittest

TEST_DIRECTORY = tempfile.TemporaryDirectory(prefix="attendance-tests-")
os.environ["APP_ENV"] = "development"
os.environ["FLASK_SECRET_KEY"] = "test-key-" + ("x" * 48)
os.environ.pop("DATABASE_URL", None)
os.environ["ATTENDANCE_DB_PATH"] = os.path.join(TEST_DIRECTORY.name, "test.db")

import attendence
from attendence import app, db


class SecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.json_path = os.path.join(TEST_DIRECTORY.name, "fixture.json")
        with open(cls.json_path, "w", encoding="utf-8") as file:
            json.dump(
                {
                    "users": [
                        {
                            "usernarne": "admin",
                            "password": "123",
                            "student_id": None,
                        },
                        {
                            "usernarne": "raju",
                            "password": "123",
                            "student_id": 1,
                        },
                    ],
                    "students": [
                        {
                            "student_id": 1,
                            "student_name": "Raju",
                            "department": "CSE",
                            "year": 1,
                        }
                    ],
                    "subjects": [{"subject_id": 1, "subject_name": "Math"}],
                    "departments": ["CSE"],
                    "years": [1],
                    "attendance_records": [
                        {
                            "student_id": 1,
                            "subject_id": 1,
                            "date": "2026-01-01",
                            "status": "Present",
                        }
                    ],
                },
                file,
            )
        attendence.JSON_FILE = cls.json_path
        app.config.update(
            TESTING=True,
            WTF_CSRF_ENABLED=True,
            RATELIMIT_ENABLED=True,
        )

    @classmethod
    def tearDownClass(cls):
        with app.app_context():
            db.engine.dispose()
        TEST_DIRECTORY.cleanup()

    def setUp(self):
        with app.app_context():
            db.drop_all()
        app.config["DATABASE_INITIALIZED"] = False
        attendence.initialize_database()

    @staticmethod
    def csrf_token(client, remote_addr):
        response = client.get(
            "/", environ_overrides={"REMOTE_ADDR": remote_addr}
        )
        match = re.search(
            rb'name="csrf_token" value="([^"]+)"', response.data
        )
        if not match:
            raise AssertionError("Login form did not contain a CSRF token.")
        return match.group(1).decode()

    def test_legacy_accounts_must_change_password(self):
        client = app.test_client()
        remote_addr = "192.0.2.20"
        token = self.csrf_token(client, remote_addr)
        login = client.post(
            "/",
            data={
                "csrf_token": token,
                "username": "admin",
                "password": "123",
            },
            environ_overrides={"REMOTE_ADDR": remote_addr},
        )
        self.assertEqual(login.status_code, 302)
        self.assertTrue(login.location.endswith("/change-password"))

        page = client.get("/change-password")
        token_match = re.search(
            rb'name="csrf_token" value="([^"]+)"', page.data
        )
        self.assertIsNotNone(token_match)
        changed = client.post(
            "/change-password",
            data={
                "csrf_token": token_match.group(1).decode(),
                "current_password": "123",
                "new_password": "abcd",
                "confirm_password": "abcd",
            },
            environ_overrides={"REMOTE_ADDR": remote_addr},
        )
        self.assertEqual(changed.status_code, 302)
        self.assertTrue(changed.location.endswith("/dashboard"))
        self.assertEqual(client.get("/dashboard").status_code, 200)

    def test_csrf_blocks_post_without_token(self):
        client = app.test_client()
        response = client.post(
            "/",
            data={"username": "admin", "password": "123"},
            environ_overrides={"REMOTE_ADDR": "192.0.2.21"},
        )
        self.assertEqual(response.status_code, 400)

    def test_password_change_rejects_fewer_than_four_characters(self):
        client = app.test_client()
        remote_addr = "192.0.2.23"
        token = self.csrf_token(client, remote_addr)
        client.post(
            "/",
            data={"csrf_token": token, "username": "admin", "password": "123"},
            environ_overrides={"REMOTE_ADDR": remote_addr},
        )
        page = client.get("/change-password")
        token_match = re.search(
            rb'name="csrf_token" value="([^"]+)"', page.data
        )
        response = client.post(
            "/change-password",
            data={
                "csrf_token": token_match.group(1).decode(),
                "current_password": "123",
                "new_password": "abc",
                "confirm_password": "abc",
            },
            environ_overrides={"REMOTE_ADDR": remote_addr},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(client.get("/dashboard").location, "/change-password")

    def test_login_is_rate_limited(self):
        client = app.test_client()
        remote_addr = "192.0.2.22"
        token = self.csrf_token(client, remote_addr)
        for _ in range(5):
            response = client.post(
                "/",
                data={
                    "csrf_token": token,
                    "username": "unknown",
                    "password": "incorrect",
                },
                environ_overrides={"REMOTE_ADDR": remote_addr},
            )
            self.assertEqual(response.status_code, 401)

        response = client.post(
            "/",
            data={
                "csrf_token": token,
                "username": "unknown",
                "password": "incorrect",
            },
            environ_overrides={"REMOTE_ADDR": remote_addr},
        )
        self.assertEqual(response.status_code, 429)

    def test_sqlite_import_preserves_records_and_requires_password_reset(self):
        source_path = os.path.join(TEST_DIRECTORY.name, "legacy.db")
        source = sqlite3.connect(source_path)
        with source:
            source.executescript(
                """
                CREATE TABLE students (
                    student_id INTEGER PRIMARY KEY,
                    student_name TEXT NOT NULL,
                    department TEXT NOT NULL,
                    year INTEGER NOT NULL
                );
                CREATE TABLE users (
                    username TEXT PRIMARY KEY,
                    password_hash TEXT NOT NULL,
                    student_id INTEGER
                );
                CREATE TABLE subjects (
                    subject_id INTEGER PRIMARY KEY,
                    subject_name TEXT NOT NULL
                );
                CREATE TABLE departments (department TEXT PRIMARY KEY);
                CREATE TABLE academic_years (year INTEGER PRIMARY KEY);
                CREATE TABLE attendance_records (
                    attendance_id INTEGER PRIMARY KEY,
                    student_id INTEGER NOT NULL,
                    subject_id INTEGER NOT NULL,
                    attendance_date TEXT NOT NULL,
                    status TEXT NOT NULL
                );
                """
            )
            source.execute(
                "INSERT INTO students VALUES (1, 'Legacy', 'CSE', 1)"
            )
            source.execute(
                "INSERT INTO users VALUES ('legacy-admin', 'legacy-hash', NULL)"
            )
            source.execute("INSERT INTO subjects VALUES (1, 'Math')")
            source.execute("INSERT INTO departments VALUES ('CSE')")
            source.execute("INSERT INTO academic_years VALUES (1)")
            source.execute(
                "INSERT INTO attendance_records "
                "VALUES (1, 1, 1, '2026-01-02', 'Present')"
            )
        source.close()

        with app.app_context():
            db.drop_all()
        app.config["DATABASE_INITIALIZED"] = False
        attendence.initialize_database(sqlite_path=source_path)
        with app.app_context():
            data = attendence.load_db()
            with attendence.database_connection() as connection:
                user = attendence._execute(
                    connection,
                    "SELECT must_change_password FROM users WHERE username = ?",
                    ("legacy-admin",),
                ).mappings().one()
        self.assertEqual(data["attendance_records"][0]["date"], "2026-01-02")
        self.assertTrue(user["must_change_password"])
        with self.assertRaises(ValueError):
            attendence.initialize_database(sqlite_path=source_path)

    def test_admin_attendance_workflow_still_works(self):
        app.config.update(WTF_CSRF_ENABLED=False, RATELIMIT_ENABLED=False)
        admin = app.test_client()
        login = admin.post(
            "/",
            data={"username": "admin", "password": "123"},
            environ_overrides={"REMOTE_ADDR": "192.0.2.30"},
        )
        self.assertTrue(login.location.endswith("/change-password"))
        admin.post(
            "/change-password",
            data={
                "current_password": "123",
                "new_password": "A-Long-Unique-Password-123",
                "confirm_password": "A-Long-Unique-Password-123",
            },
            environ_overrides={"REMOTE_ADDR": "192.0.2.30"},
        )
        added = admin.post(
            "/dashboard",
            data={
                "add_student_trigger": "1",
                "new_student_name": "New Student",
                "new_student_username": "newstudent",
                "new_student_password": "abcd",
                "new_student_dept": "CSE",
                "new_student_year": "1",
            },
            environ_overrides={"REMOTE_ADDR": "192.0.2.30"},
        )
        self.assertEqual(added.status_code, 302)
        admin.post(
            "/dashboard",
            data={
                "add_subject_trigger": "1",
                "new_subject_name": "Science",
            },
            environ_overrides={"REMOTE_ADDR": "192.0.2.30"},
        )
        admin.post(
            "/dashboard",
            data={
                "bulk_attendance_trigger": "1",
                "subject_id": "2",
                "student_ids": "2",
                "status_2": "Present",
            },
            environ_overrides={"REMOTE_ADDR": "192.0.2.30"},
        )

        with app.app_context():
            data = attendence.load_db()
        self.assertEqual(data["students"][-1]["student_name"], "New Student")
        self.assertEqual(data["attendance_records"][-1]["student_id"], 2)

        student = app.test_client()
        login = student.post(
            "/",
            data={
                "username": "newstudent",
                "password": "abcd",
            },
            environ_overrides={"REMOTE_ADDR": "192.0.2.31"},
        )
        self.assertTrue(login.location.endswith("/student_dashboard"))
        page = student.get("/student_dashboard").get_data(as_text=True)
        self.assertIn("Science", page)
        self.assertIn("Present", page)
        self.assertNotIn("2026-01-01", page)
        app.config.update(WTF_CSRF_ENABLED=True, RATELIMIT_ENABLED=True)


if __name__ == "__main__":
    unittest.main()
