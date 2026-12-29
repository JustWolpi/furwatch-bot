"""Перенос данных однопользовательской версии в чат владельца.

Выполняется один раз для каждого бота. Перенесённые файлы убираются в
bot_data/old, чтобы было из чего восстановиться."""
import json
import os

from common import DATA_DIR, log

OLD_DIR = DATA_DIR / "old"


def read_sent(name):
    """ID из старого файла sent_*.txt."""
    try:
        lines = (DATA_DIR / name).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    return [line.strip() for line in lines if line.strip()]


def read_json(name):
    """Словарь из старого JSON-файла, либо None, если его нет или он испорчен."""
    try:
        data = json.loads((DATA_DIR / name).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ValueError:
        log.error("Файл %s повреждён, пропускаю его при переносе", name)
        return None
    return data if isinstance(data, dict) else None


def archive(*names):
    for name in names:
        if (DATA_DIR / name).exists():
            OLD_DIR.mkdir(exist_ok=True)
            os.replace(DATA_DIR / name, OLD_DIR / name)
