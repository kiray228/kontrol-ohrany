"""Записать KEY=VALUE в файл .env: заменить строку с этим ключом или дописать в конец.

    python3 set_env.py /srv/kontrol-ohrany/app/.env WEB_PORT 8010
    python3 set_env.py /srv/kontrol-ohrany/app/.env BOT_TOKEN -     # значение — со стандартного ввода

Значение со стандартного ввода не попадает в список процессов и историю команд.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path


def set_key(path: Path, key: str, value: str) -> None:
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
        raise SystemExit(f"Недопустимое имя ключа: {key!r}")
    if "\n" in value or "\r" in value:
        raise SystemExit("Значение не должно содержать переводов строки.")
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    out, done = [], False
    for line in lines:
        if re.match(rf"\s*{key}\s*=", line):
            if not done:
                out.append(f"{key}={value}")
                done = True
            continue
        out.append(line)
    if not done:
        out.append(f"{key}={value}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    path, key, value = Path(argv[0]), argv[1], argv[2]
    if value == "-":
        value = sys.stdin.readline().strip()
    set_key(path, key, value)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
