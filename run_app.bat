@echo off
setlocal
cd /d "%~dp0"
set "APP_ENV=development"
set "DATABASE_URL="
set "RATELIMIT_STORAGE_URI=memory://"
set "FLASK_SECRET_KEY="

if not exist "instance" mkdir "instance"
if exist "instance\dev_secret_key" (
    set /p "FLASK_SECRET_KEY="<"instance\dev_secret_key"
) else (
    for /f "delims=" %%i in ('python -c "import secrets; print(secrets.token_hex(32))"') do (
        set "FLASK_SECRET_KEY=%%i"
        >"instance\dev_secret_key" echo %%i
    )
)

if not defined FLASK_SECRET_KEY (
    echo Could not create the Flask secret key. Check that Python is installed and available as "python".
    pause
    exit /b 1
)

python attendence.py
if errorlevel 1 (
    echo.
    echo The app stopped because of an error. Read the message above.
    pause
)

endlocal
