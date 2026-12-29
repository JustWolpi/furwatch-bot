#!/bin/bash
# Ставит ботов как службы systemd. Повторный запуск обновляет зависимости и
# перезапускает ботов.
#
#   sudo deploy/install.sh                  # все три бота
#   sudo deploy/install.sh e621 inkbunny    # только выбранные
#
# Пользователя служб можно задать так: sudo BOT_USER=имя deploy/install.sh
set -euo pipefail

DIR="$(cd "$(dirname "$0")/.." && pwd)"
BOT_USER="${BOT_USER:-bots}"
UNIT_DIR=/etc/systemd/system
BOTS=("$@")
[ "${#BOTS[@]}" -gt 0 ] || BOTS=(e621 inkbunny pawchive)

die() { echo "Ошибка: $*" >&2; exit 1; }
for bot in "${BOTS[@]}"; do
    [ -f "$DIR/${bot}_updater.py" ] || die "нет файла ${bot}_updater.py"
done

[ "$(id -u)" -eq 0 ] || die "запусти через sudo"
[ -f "$DIR/.env" ] || die "нет файла .env. Скопируй .env.example в .env и заполни его"
command -v systemctl >/dev/null || die "нужен systemd"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' || die "нужен Python 3.9 или новее"
python3 -c 'import ensurepip' 2>/dev/null || die "нет модуля venv. Поставь его: apt install python3-venv"

id "$BOT_USER" >/dev/null 2>&1 || useradd --system --shell /usr/sbin/nologin "$BOT_USER"
runuser -u "$BOT_USER" -- test -r "$DIR/README.md" \
    || die "пользователь $BOT_USER не может прочитать $DIR. Перенеси проект, например, в /opt"

[ -x "$DIR/venv/bin/python" ] || python3 -m venv "$DIR/venv"
"$DIR/venv/bin/pip" install --quiet --upgrade -r "$DIR/requirements.txt"

# Боту нужны только данные и настройки, код остаётся за владельцем
mkdir -p "$DIR/bot_data"
chown -R "$BOT_USER" "$DIR/bot_data" "$DIR/.env"
chmod 600 "$DIR/.env"

sed -e "s|@DIR@|$DIR|g" -e "s|@USER@|$BOT_USER|g" \
    "$DIR/deploy/art-updater@.service" > "$UNIT_DIR/art-updater@.service"
systemctl daemon-reload
for bot in "${BOTS[@]}"; do
    systemctl enable --quiet "art-updater@$bot"
    systemctl restart "art-updater@$bot"
done
echo "Готово. Логи: journalctl -u art-updater@${BOTS[0]} -f"
