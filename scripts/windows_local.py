"""Start a private Windows workspace with its own PostgreSQL data directory.

The system PostgreSQL service, its password and the project's .env are not used.
Run Start.cmd from an unpacked copy of the project, without elevation.
"""

import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.request
import webbrowser
import zipfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"
DB_PORT = 55438
SITE = f"http://{HOST}:8000"
USER = "fc_app"
DATABASE = "finculture"
OWNER = "fc_owner"


def run(*args, **kwargs):
    return subprocess.run([str(x) for x in args], check=True, **kwargs)


def environment(home):
    files = [ROOT / f for f in ("requirements.txt", "requirements-windows.txt")]
    key = hashlib.sha256(sys.executable.encode() + b"".join(f.read_bytes() for f in files))
    folder = home / ("env-" + key.hexdigest()[:12])
    python = folder / "Scripts" / "python.exe"
    ready = folder / "installed"
    if not (python.is_file() and ready.is_file()):
        print(
            "Первый запуск этой версии. Подготавливаю окружение Python. "
            "Установка займёт несколько минут, понадобится интернет.",
            flush=True,
        )
        run(sys.executable, "-I", "-m", "venv", folder)
        print("Устанавливаю библиотеки. Оставьте это окно открытым.", flush=True)
        run(
            python,
            "-I",
            "-m",
            "pip",
            "--disable-pip-version-check",
            "install",
            "--only-binary=:all:",
            "--no-input",
            "--quiet",
            "-r",
            files[1],
        )
        print("Проверяю установленные библиотеки.", flush=True)
        run(python, "-I", "-m", "pip", "check")
        ready.touch()
    return python


def binaries(data):
    version = data / "PG_VERSION"
    major = version.read_text().strip() if version.exists() else None
    if major and major not in {"16", "17"}:
        raise RuntimeError(f"Данные PostgreSQL {major} требуют отдельного обновления.")
    paths = []
    if os.environ.get("FINCULTURE_PG_BIN"):
        paths.append(Path(os.environ["FINCULTURE_PG_BIN"]))
    base = Path(os.environ["ProgramFiles"]) / "PostgreSQL"
    paths.extend(base / ver / "bin" for ver in ([major] if major else ["17", "16"]))
    for folder in paths:
        if not folder.is_absolute() or not all(
            (folder / (name + ".exe")).is_file()
            for name in ("initdb", "pg_ctl", "postgres", "pg_dump", "pg_restore")
        ):
            continue
        result = run(folder / "postgres.exe", "--version", stdout=subprocess.PIPE)
        installed = result.stdout.decode("ascii", "ignore").strip().split()[-1].split(".")[0]
        if installed in ("16", "17") and (not major or installed == major):
            return folder
    raise RuntimeError(
        f"Не найдены программы PostgreSQL {major or '17 или 16'} x64. "
        "См. раздел «Подготовка» в docs/install-windows.md."
    )


def ensure_port(number):
    with socket.socket() as test:
        try:
            test.bind((HOST, number))
        except OSError as exc:
            raise RuntimeError(
                f"Порт {number} занят. Проверьте, не запущена ли другая копия."
            ) from exc


def configure(home, data):
    for key in list(os.environ):
        if key.startswith(("POSTGRES_", "DJANGO_", "OPENAI_", "PG")) or key in (
            "PYTHONPATH",
            "PYTHONHOME",
        ):
            os.environ.pop(key)
    for name in ("owner.key", "database.key", "django.key"):
        key = home / name
        if not key.exists() and not (data / "PG_VERSION").exists():
            with key.open("x", encoding="ascii") as output:
                output.write(secrets.token_urlsafe(54))
        if not key.is_file() or not key.read_text("ascii").strip():
            raise RuntimeError(f"Отсутствует {key}. Восстановите файл из копии этой установки.")
    os.environ.update(
        DJANGO_SETTINGS_MODULE="config.settings",
        DJANGO_SECRET_KEY_FILE=str(home / "django.key"),
        DJANGO_DEBUG="0",
        DJANGO_ALLOWED_HOSTS="127.0.0.1,localhost",
        DJANGO_CSRF_TRUSTED_ORIGINS=SITE,
        DJANGO_HTTPS="0",
        TRUST_PROXY="0",
        DJANGO_STATIC_ROOT=str(home / "static"),
        DJANGO_MANIFEST_STATIC="1",
        MEDIA_ROOT=str(home / "media"),
        IMPORT_WATCH_DIR=str(home / "incoming"),
        POSTGRES_HOST=HOST,
        POSTGRES_USER=USER,
        POSTGRES_DB=DATABASE,
        POSTGRES_PORT=str(DB_PORT),
        POSTGRES_PASSWORD_FILE=str(home / "database.key"),
        OPENAI_ENABLED="0",
    )
    for folder in ("media", "incoming"):
        (home / folder).mkdir(exist_ok=True)


def provision(home):
    import psycopg
    from psycopg import sql

    with psycopg.connect(
        host=HOST,
        port=DB_PORT,
        user=OWNER,
        dbname="postgres",
        autocommit=True,
        connect_timeout=5,
        password=(home / "owner.key").read_text("ascii"),
    ) as conn:
        if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (USER,)).fetchone():
            conn.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(USER), sql.Literal((home / "database.key").read_text("ascii"))
                )
            )
        if not conn.execute("SELECT 1 FROM pg_database WHERE datname=%s", (DATABASE,)).fetchone():
            conn.execute(
                sql.SQL("CREATE DATABASE {} OWNER {}").format(
                    sql.Identifier(DATABASE), sql.Identifier(USER)
                )
            )


@contextmanager
def database(home, data, pg):
    def control(*args):
        return run(pg / "pg_ctl.exe", "-D", data, *args)

    if not (data / "PG_VERSION").exists():
        ensure_port(DB_PORT)
        print("Создаю отдельную базу для мониторинга.", flush=True)
        run(
            pg / "initdb.exe",
            "-D",
            data,
            "-U",
            OWNER,
            "--encoding=UTF8",
            "--locale=C",
            "--locale-provider=icu",
            "--icu-locale=ru-RU",
            "--auth=scram-sha-256",
            "--pwfile",
            home / "owner.key",
            stdout=subprocess.DEVNULL,
        )
    status = subprocess.run(
        [str(pg / "pg_ctl.exe"), "-D", str(data), "status"], stdout=subprocess.DEVNULL
    )
    if status.returncode == 3:
        ensure_port(DB_PORT)
        control(
            "-w", "-t", "90", "-l", home / "postgres.log", "-o", f"-h {HOST} -p {DB_PORT}", "start"
        )
    elif status.returncode:
        raise RuntimeError("Не удалось проверить состояние локальной базы. См. postgres.log.")
    try:
        provision(home)
        yield
    finally:
        control("-m", "fast", "-w", "stop")


def backup(home, pg):
    import psycopg
    from scripts.desktop_backup import check_files

    folder = home / "backups"
    folder.mkdir(exist_ok=True)
    name = "finculture-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".zip"
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        dump = Path(temp) / "database.dump"
        env = dict(os.environ, PGPASSWORD=(home / "database.key").read_text("ascii"))
        with psycopg.connect(
            host=HOST,
            port=DB_PORT,
            user=USER,
            dbname=DATABASE,
            password=env["PGPASSWORD"],
            connect_timeout=5,
        ) as connection:
            check_files(connection, home / "media")
        run(
            pg / "pg_dump.exe",
            "-h",
            HOST,
            "-p",
            DB_PORT,
            "-U",
            USER,
            "-w",
            "-Fc",
            "-f",
            dump,
            DATABASE,
            env=env,
        )
        run(pg / "pg_restore.exe", "--list", dump, stdout=subprocess.DEVNULL)
        target = Path(temp) / name
        with zipfile.ZipFile(target, "x", zipfile.ZIP_DEFLATED) as archive:
            archive.write(dump, dump.name)
            for path in (home / "media").rglob("*"):
                if path.is_file() and path.resolve().is_relative_to((home / "media").resolve()):
                    archive.write(path, path.relative_to(home))
        with zipfile.ZipFile(target) as archive:
            if archive.testzip() is not None:
                raise RuntimeError("Не удалось проверить архив резервной копии.")
        target.rename(folder / name)
    print(f"Копия базы и файлов создана. Храните её в защищённом месте.\n{folder / name}")


def restore(home, pg):
    """Only restore the operator's own backup into an unused local workspace."""
    from scripts.desktop_backup import extract_backup, restore_database

    destinations = ("owner.key", "database.key", "django.key", "media", "pgdata")
    if any((home / name).exists() for name in destinations):
        raise RuntimeError(
            "В этой папке уже есть данные. Ничего не заменено. "
            "Восстанавливать можно только в пустую папку."
        )
    print("Восстанавливайте только свой архив из Backup.cmd. Не используйте чужие файлы.")
    source = Path(input("Полный путь к ZIP с копией: ").strip().strip('"'))
    if not source.is_file() or source.suffix.lower() != ".zip":
        raise RuntimeError("Укажите полный путь к существующему архиву ZIP из Backup.cmd.")
    with tempfile.TemporaryDirectory(dir=home) as tmp:
        stage = Path(tmp)
        extract_backup(source, stage)
        data = stage / "pgdata"
        configure(stage, data)
        with database(stage, data, pg):
            restore_database(stage, pg, HOST, DB_PORT, USER, DATABASE)
        moved = []
        try:
            for name in destinations:
                (stage / name).rename(home / name)
                moved.append(name)
        except OSError:
            for name in reversed(moved):
                (home / name).rename(stage / name)
            raise
    print("Копия восстановлена. Откройте Start.cmd и войдите под прежней учётной записью.")


def web_loop(channels, closing):
    """Keep select() and socket shutdown separate on Windows."""
    from waitress import wasyncore

    while channels and not closing.is_set():
        wasyncore.loop(timeout=0.25, map=channels, count=1)


def serve(home):
    from django.core.wsgi import get_wsgi_application
    from monitoring.management.commands.runworker import Command
    from waitress import create_server, wasyncore

    stop = threading.Event()
    worker = threading.Thread(
        target=Command().run_loop, kwargs={"interval": 2, "stop": stop}, name="worker", daemon=True
    )
    channels = {}
    closing = threading.Event()
    server = create_server(get_wsgi_application(), map=channels, host=HOST, port=8000, threads=6)
    web = threading.Thread(target=web_loop, args=(channels, closing), name="web", daemon=True)
    web.start()
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(SITE + "/health/", timeout=10) as response:
            if json.load(response) != {"status": "ok"}:
                raise RuntimeError("Приложение не прошло проверку готовности.")
        worker.start()
        print(
            f"\nПриложение работает на этом компьютере. Откройте {SITE}\nДанные хранятся в {home}",
            flush=True,
        )
        if os.environ.get("FINCULTURE_OPEN_BROWSER", "1") != "0":
            webbrowser.open(SITE)
        input("Оставьте это окно открытым. Чтобы завершить работу, нажмите Enter.\n")
    finally:
        stop.set()
        print("Завершаю обработку заданий и закрываю базу.", flush=True)
        server.accepting = False
        server.task_dispatcher.shutdown(timeout=60)
        closing.set()
        web.join()
        wasyncore.close_all(channels)
        if worker.is_alive():
            worker.join()


def session(home, mode):
    data = home / "pgdata"
    pg = binaries(data)
    sys.path.insert(0, str(ROOT))
    if mode == "--restore":
        restore(home, pg)
        return
    if not mode:
        ensure_port(8000)
    if mode and not (data / "PG_VERSION").is_file():
        raise RuntimeError("Сначала запустите Start.cmd и создайте первую учётную запись.")
    configure(home, data)
    import django
    from django.core.management import call_command
    from django.db import connections

    with database(home, data, pg):
        if mode == "--backup":
            backup(home, pg)
            return
        django.setup()
        try:
            from django.contrib.auth import get_user_model

            if mode == "--password":
                user = input("Имя пользователя для смены пароля: ").strip()
                if not user:
                    raise RuntimeError("Укажите имя пользователя.")
                call_command("changepassword", user)
                return
            print("Проверяю базу, справочники и оформление.", flush=True)
            call_command("migrate", interactive=False, verbosity=0)
            call_command("bootstrap")
            call_command("collectstatic", interactive=False, verbosity=0)
            if not get_user_model().objects.filter(is_superuser=True, is_active=True).exists():
                print(
                    "Первый запуск. Придумайте логин и пароль администратора. Почту можно пропустить. "
                    "При вводе пароля символы скрыты.",
                    flush=True,
                )
                call_command("createsuperuser", interactive=True)
                if not get_user_model().objects.filter(is_superuser=True, is_active=True).exists():
                    raise RuntimeError(
                        "Не создан администратор. Повторите запуск в обычном окне терминала."
                    )
            serve(home)
        finally:
            connections.close_all()


def main():
    if os.name != "nt" or not (3, 12) <= sys.version_info[:2] <= (3, 14) or sys.maxsize < 2**32:
        raise RuntimeError("Локальный запуск требует Windows x64 и Python 3.12–3.14 x64.")
    import msvcrt

    os.chdir(ROOT)
    home = Path(os.environ["LOCALAPPDATA"]) / "FinCulture" / "desktop"
    home.mkdir(parents=True, exist_ok=True)
    mode = next((x for x in sys.argv if x in {"--backup", "--restore", "--password"}), "")
    if "--ready" in sys.argv:
        session(home, mode)
        return 0
    with (home / "start.lock").open("a+b") as lock:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError(
                f"Приложение уже запущено. Откройте {SITE}. "
                "Чтобы завершить работу, нажмите Enter в первом окне."
            ) from exc
        binaries(home / "pgdata")
        python = environment(home)
        return subprocess.call(
            [str(python), "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()), "--ready", mode]
        )


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        print("Запуск остановлен.")
        sys.exit(1)
    except (OSError, RuntimeError, subprocess.CalledProcessError, zipfile.BadZipFile) as error:
        print(
            f"\nНе удалось завершить операцию. {error}\nСм. docs/install-windows.md.",
            file=sys.stderr,
        )
        sys.exit(1)
