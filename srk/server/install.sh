#!/bin/bash
# Установка мини-СРК на rocky2. Запуск: sudo bash /vagrant/srk/server/install.sh
# Повторный запуск безопасен: каталог, политики и ленту не затирает, скрипты обновляет.
set -e
[ "$(id -u)" = 0 ] || { echo "Запусти через sudo"; exit 1; }
SRC=$(dirname "$(readlink -f "$0")")

echo "[1/7] Каталоги /srk"
mkdir -p /srk/{bin,etc/policies,catalog,logs/jobs,pools/disk,pools/tape/slots,itsm/tickets,monitoring,runbooks}

echo "[2/7] Скрипты, настройки, runbooks"
install -m 755 "$SRC"/bin/srk-* /srk/bin/
cp -n "$SRC"/etc/srk.conf /srk/etc/ 2>/dev/null || true
cp -n "$SRC"/etc/policies/*.conf /srk/etc/policies/ 2>/dev/null || true
cp "$SRC"/runbooks/*.md /srk/runbooks/
[ -f /srk/catalog/jobs.csv ] || echo "id;policy;pool;client;start;end;status;bytes;file;message" > /srk/catalog/jobs.csv

echo "[3/7] Дисковый пул: файл-образ 600M -> xfs -> /srk/pools/disk (через fstab, переживает перезагрузку)"
mkdir -p /srk-disks
if [ ! -f /srk-disks/pool.img ]; then
  truncate -s 600M /srk-disks/pool.img      # разреженный файл: место на диске занимается по мере записи
  mkfs.xfs -q /srk-disks/pool.img
fi
grep -q 'pool.img' /etc/fstab || echo "/srk-disks/pool.img /srk/pools/disk xfs loop,nofail 0 0" >> /etc/fstab
systemctl daemon-reload
mountpoint -q /srk/pools/disk || mount /srk/pools/disk

echo "[4/7] Ленточная библиотека (эмуляция)"
T=/srk/pools/tape
if [ ! -f "$T/drive0" ]; then
  echo "READY 0" > "$T/drive0"
  echo 10 > "$T/cleaning"
  i=1
  for spec in "full 150" "full 149" "append 120" "scratch 0" "scratch 0" "scratch 0"; do
    s=$(printf '%s/slots/slot%02d' "$T" "$i"); mkdir -p "$s"
    printf 'SRK%03dL8\n' "$i" > "$s/label"
    set -- $spec; echo "$1" > "$s/state"; echo "$2" > "$s/used"
    i=$((i + 1))
  done
fi

echo "[5/7] Права: СРК работает от пользователя vagrant"
chown -R vagrant:vagrant /srk

echo "[6/7] SSH-ключ сервера СРК (им rocky2 забирает бэкапы с клиентов)"
sudo -u vagrant bash -c '[ -f ~/.ssh/id_ed25519 ] || ssh-keygen -q -t ed25519 -N "" -f ~/.ssh/id_ed25519'

echo "[7/7] Расписание (cron пользователя vagrant) и PATH"
{ sudo -u vagrant crontab -l 2>/dev/null | grep -v '/srk/bin/' || true
  cat << 'EOF'
*/10 * * * * /srk/bin/srk-run rocky1-data >/dev/null 2>&1
*/15 * * * * /srk/bin/srk-run rocky1-files >/dev/null 2>&1
*/30 * * * * /srk/bin/srk-run rocky2-srkconf >/dev/null 2>&1
5 * * * * /srk/bin/srk-copy-tape >/dev/null 2>&1
*/5 * * * * /srk/bin/srk-check >/dev/null 2>&1
EOF
} | sudo -u vagrant crontab -
echo 'export PATH=$PATH:/srk/bin' > /etc/profile.d/srk.sh

echo
echo "Готово. Дальше: установка агентов на rocky1 (bash /vagrant/srk/agents/install.sh),"
echo "потом здесь: srk-run rocky1-data && srk-status"
