"""Read the desktop backup format. Only an operator's own SQL dump is trusted."""

import os
import shutil
import stat
import subprocess
import zipfile
from pathlib import PureWindowsPath


def _safe_parts(name):
    parts = name.split("/")
    if any(
        not part
        or part in {".", ".."}
        or part.endswith((".", " "))
        or any(c in '<>:"\\|?*' or ord(c) < 32 for c in part)
        or PureWindowsPath(part).is_reserved()
        for part in parts
    ):
        raise RuntimeError("В копии есть недопустимое имя файла.")
    return parts


def extract_backup(source, stage):
    """Populate an empty, private staging directory. Never overwrite an existing file."""
    with zipfile.ZipFile(source) as archive:
        files = {}
        for info in archive.infolist():
            parts = _safe_parts(info.orig_filename)
            if info.filename != "database.dump" and (parts[0] != "media" or len(parts) < 2):
                raise RuntimeError("Выберите архив, созданный через Backup.cmd.")
            key = info.filename.casefold()
            if key in files or stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG):
                raise RuntimeError("В копии обнаружены повторы или ссылки.")
            files[key] = (info, stage.joinpath(*parts))
        if "database.dump" not in files or not files["database.dump"][0].file_size:
            raise RuntimeError("Архив не содержит копии базы данных.")
        if sum(info.file_size for info, _ in files.values()) > shutil.disk_usage(stage).free:
            raise RuntimeError("Недостаточно места для распаковки архива.")
        for info, target in files.values():
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as reader, target.open("xb") as writer:
                shutil.copyfileobj(reader, writer)


def check_files(connection, media):
    """Check all non-empty file references before declaring a backup or restore complete."""
    paths = connection.execute(
        """SELECT docx_file FROM monitoring_reportsnapshot
        UNION SELECT xlsx_file FROM monitoring_reportsnapshot
        UNION SELECT file FROM monitoring_publication
        UNION SELECT file FROM monitoring_importbatch"""
    )
    for (name,) in paths:
        if not name:
            continue
        path = media.joinpath(*_safe_parts(name))
        if not path.is_file() or not path.resolve().is_relative_to(media.resolve()):
            raise RuntimeError(f"Файл из базы не найден в копии: {name}.")


def restore_database(stage, pg, host, port, user, database):
    import psycopg

    password = (stage / "database.key").read_text("ascii")
    subprocess.run(
        [
            str(pg / "pg_restore.exe"),
            "--exit-on-error",
            "--single-transaction",
            "--no-owner",
            "--no-acl",
            "--no-password",
            "-h",
            host,
            "-p",
            str(port),
            "-U",
            user,
            "-d",
            database,
            str(stage / "database.dump"),
        ],
        check=True,
        env={**os.environ, "PGPASSWORD": password},
    )
    with psycopg.connect(
        host=host, port=port, dbname=database, user=user, password=password, connect_timeout=5
    ) as conn:
        check_files(conn, stage / "media")
        rows = conn.execute("SELECT COUNT(*) FROM monitoring_observation").fetchone()[0]
        reports = conn.execute("SELECT COUNT(*) FROM monitoring_reportsnapshot").fetchone()[0]
    print(f"Проверено наблюдений: {rows}. Выпусков отчётов: {reports}.")
