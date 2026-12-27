"""Optional Linux host check. Without --mail this only prints the current status."""

import argparse
from email.message import EmailMessage
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
SERVICES = ("db", "web", "worker", "backup")
CHECK_ERRORS = (OSError, ValueError, subprocess.SubprocessError)


def compose(*args):
    return subprocess.run(
        ["sh", str(ROOT / "scripts/server.sh"), *args],
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=True,
    ).stdout.strip()


def check():
    try:
        # Compose v2 emits either a JSON array or one JSON object per line.
        output = compose("ps", "--format", "json")
        rows = (
            json.loads(output)
            if output.startswith("[")
            else [json.loads(s) for s in output.splitlines()]
        )
        healthy = {
            row["Service"]
            for row in rows
            if row["State"] == "running" and row.get("Health") == "healthy"
        }
    except (KeyError, TypeError, *CHECK_ERRORS):
        return "Не удалось проверить контейнеры Docker Compose."

    failures = [f"Проверьте контейнер {name}." for name in SERVICES if name not in healthy]
    if {"db", "web"} <= healthy:
        try:
            ids = json.loads(compose("exec", "-T", "web", "python", "manage.py", "failed_loads"))
            if not isinstance(ids, list) or not all(type(pk) is int and pk > 0 for pk in ids):
                raise ValueError
            if ids:
                failures.append("Ошибка загрузки источников № " + ", ".join(map(str, ids)) + ".")
        except CHECK_ERRORS:
            failures.append("Не удалось проверить журнал загрузок.")
    return " ".join(failures)


def send(recipient, failure):
    message = EmailMessage()
    message["To"] = recipient
    message["Subject"] = "Мониторинг финансовой культуры — " + (
        "сбой" if failure else "проверки снова проходят"
    )
    message.set_content(failure or "Все проверки снова проходят.")
    subprocess.run(
        ["/usr/sbin/sendmail", "-i", "-t"],
        input=message.as_bytes(),
        capture_output=True,
        timeout=30,
        check=True,
    )


def main(args=None):
    parser = argparse.ArgumentParser(
        allow_abbrev=False, description="Проверить контейнеры и загрузки источников."
    )
    parser.add_argument("--mail", metavar="EMAIL", help="Отправлять изменения через sendmail.")
    recipient = parser.parse_args(args).mail
    if recipient is None:
        failure = check()
        print(failure or "Все проверки прошли.")
        return int(bool(failure))

    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.+-]*@[a-zA-Z0-9][a-zA-Z0-9.-]*", recipient):
        parser.error("Нужен один адрес электронной почты.")

    import fcntl

    directory = ROOT / "work" / "alerts"
    state = directory / hashlib.sha256(recipient.encode()).hexdigest()
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (directory / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            failure = check()
            print(failure or "Все проверки прошли.")
            previous = state.read_text(encoding="utf-8") if state.exists() else ""
            if failure != previous:
                send(recipient, failure)
                # Record only successful delivery to the local mail queue.
                temporary = state.with_suffix(".tmp")
                temporary.write_text(failure, encoding="utf-8")
                temporary.replace(state)
            return int(bool(failure))
    except CHECK_ERRORS:
        print("Проверьте локальную почту и права записи в work/alerts/.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
