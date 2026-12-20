# Attendance App

## Local development on Windows

Install the packages once:

```powershell
python -m pip install -r requirements.txt
```

Double-click `run_app.bat` or run `.\run_app.bat` from PowerShell. This local-only launcher uses SQLite, in-memory rate limiting, a persistent local development secret in the ignored `instance/` folder, and Flask's development server. Do not use it for deployment.

## Multi-instance production deployment

Production requires PostgreSQL, Redis, a persistent shared secret, and a trusted HTTPS reverse proxy. Configure these environment variables on every app instance:

- `APP_ENV=production`
- `FLASK_SECRET_KEY`: the same randomly generated value of at least 32 characters on every instance; keep it in a secret manager.
- `DATABASE_URL`: a PostgreSQL connection URL, for example `postgresql+psycopg://user:password@db-host:5432/attendance`.
- `RATELIMIT_STORAGE_URI`: the same shared Redis URL on every instance, for example `rediss://user:password@redis-host:6379/0`.
- `ALLOWED_HOSTS`: comma-separated public host names, for example `attendance.example.com`.
- `TRUST_PROXY_HEADERS=1`: only when requests arrive through a trusted proxy that overwrites forwarded headers. The app trusts one proxy hop.

Terminate TLS at the reverse proxy and do not expose the app workers directly to the internet. Production cookies are marked `Secure`, `HttpOnly`, and `SameSite=Lax`. Login POSTs are CSRF-protected and limited to five per minute using shared Redis.

### Initialize the database once per deployment

Install `requirements.txt` on the deployment host, set the production variables above, then run one of these commands **once**, before starting workers:

Generate `FLASK_SECRET_KEY` with a cryptographically secure random value (for example, `python -c "import secrets; print(secrets.token_hex(32))"`), and store it in the deployment platform's secret manager. All workers must use the same value.

For a new database, also temporarily set `INITIAL_ADMIN_USERNAME` and `INITIAL_ADMIN_PASSWORD` (at least 4 characters):

```sh
flask --app wsgi init-db
```

To import existing data, use the current SQLite database if it has newer attendance than the original JSON file. Make the source available through a private, read-only path and run one of these commands:

```sh
flask --app wsgi init-db --sqlite-path /secure/path/attendance.db
```

Or, to import directly from the JSON backup:

```sh
flask --app wsgi init-db --json-path /secure/path/database.json
```

The import preserves attendance data, hashes plaintext passwords if necessary, and requires every existing account to change its password at next login. Move the source backup outside the deployed application directory afterward. Remove `INITIAL_ADMIN_USERNAME` and `INITIAL_ADMIN_PASSWORD` from the web workers' environment after initialization.

The app allows 4-character passwords at the administrator's request. Such short passwords are weak; use longer passwords for any public deployment.

Never deploy `database.json`: it may contain plaintext passwords. The Docker and Git ignore files exclude it; keep the original only in a protected backup location.

Start each instance behind the HTTPS proxy with a production WSGI server, for example:

```sh
gunicorn --workers 4 --bind 0.0.0.0:8000 wsgi:app
```

Use the same PostgreSQL and Redis services for all workers. Back up PostgreSQL and test restore procedures. Production requests fail closed if PostgreSQL, Redis configuration, the initialized schema, the persistent secret, allowed hosts, proxy configuration, or the JSON-backup check is not satisfied.
