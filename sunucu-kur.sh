#!/usr/bin/env bash
# 7 borsa fonlama + fiyat farki (PAPER) - Ubuntu/Debian sunucu kurulumu.
# Ilk kurulum ve guncelleme ayni komuttur. Anahtar, cuzdan veya hesap istemez; disariya port acmaz.
set -euo pipefail
REPO="${REPO:-https://github.com/0xdefimaster/neutralbasis.git}"
BRANCH="${BRANCH:-claude/ecstatic-albattani-uvwjdv}"
APP=/opt/nb-fark
DATA=/var/lib/nb-fark

[ "$(id -u)" = 0 ] || { echo "root ile calistir: sudo bash sunucu-kur.sh"; exit 1; }
command -v apt-get >/dev/null || { echo "Bu kurulum Ubuntu/Debian icindir."; exit 1; }
export DEBIAN_FRONTEND=noninteractive
if ! command -v git >/dev/null || ! command -v python3 >/dev/null; then
  apt-get update -q && apt-get install -y -q git python3
fi
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || { echo "Python 3.10 veya yenisi gerekli (Ubuntu 22.04+)."; exit 1; }

id nbfark >/dev/null 2>&1 || useradd --system --home-dir "$DATA" --shell /usr/sbin/nologin nbfark
install -d -o nbfark -g nbfark "$DATA"
if [ -d "$APP/.git" ]; then
  git -C "$APP" fetch -q --depth 1 origin "$BRANCH"
  git -C "$APP" checkout -q --detach FETCH_HEAD
else
  git clone -q --depth 1 -b "$BRANCH" "$REPO" "$APP"
fi

cat > /etc/systemd/system/nb-fark.service <<UNIT
[Unit]
Description=7 borsa fonlama + fiyat farki (PAPER, emir gondermez)
Wants=network-online.target
After=network-online.target

[Service]
User=nbfark
WorkingDirectory=$APP
Environment=PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
ExecStart=/usr/bin/python3 $APP/cross_gap.py run --db $DATA/cross_gap.sqlite3
Restart=always
RestartSec=95
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ReadWritePaths=$DATA

[Install]
WantedBy=multi-user.target
UNIT

cat > /usr/local/bin/fark <<CMD
#!/bin/sh
# Sonuc ekrani: fark | canli akis: fark izle
if [ "\${1:-}" = izle ]; then exec journalctl -u nb-fark -f -n 20; fi
exec runuser -u nbfark -- env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 $APP/cross_gap.py status --db $DATA/cross_gap.sqlite3
CMD
chmod 755 /usr/local/bin/fark

systemctl daemon-reload
systemctl enable nb-fark
systemctl restart nb-fark
echo
echo "Kuruldu. Sonuc icin: fark   |   canli akis: fark izle"
