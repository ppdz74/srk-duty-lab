# srk-lib.sh — общие функции мини-СРК. Подключается в каждом скрипте: . /srk/bin/srk-lib.sh
SRK=${SRK:-/srk}
. "$SRK/etc/srk.conf"
CAT=$SRK/catalog/jobs.csv            # каталог заданий: id;policy;pool;client;start;end;status;bytes;file;message
SSH_OPTS="-o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new"

now() { date '+%Y-%m-%d %H:%M:%S'; }

# Уникальный номер задания. flock — блокировка, чтобы два задания из cron не взяли один номер
next_id() {
  ( flock 9
    n=$(cat "$SRK/catalog/next_id" 2>/dev/null || echo 1000)
    echo $((n + 1)) > "$SRK/catalog/next_id"
    printf 'J%05d' "$n"
  ) 9>"$SRK/catalog/.lock"
}

catalog_add() { ( flock 9; echo "$*" >> "$CAT" ) 9>"$SRK/catalog/.lock"; }

policy_names() { ls "$SRK/etc/policies" 2>/dev/null | sed -n 's/\.conf$//p'; }

load_policy() {
  CLIENT=; PATHS=; INTERVAL_MIN=60; RETENTION=3; TAPE_COPY=no
  . "$SRK/etc/policies/$1.conf"
}

# Выполнить команду на клиенте (local = на самом сервере СРК)
remote() {
  if [ "$1" = local ]; then bash -c "$2"; else ssh $SSH_OPTS "vagrant@$1" "$2"; fi
}

# Подсказка «куда пройти»: готовая команда для копирования (с точки зрения rocky1)
goto() { echo "GOTO [$1] $2"; }

# Уровень сводки: OK < WARN < CRIT
LEVEL=OK
bump() {
  if [ "$1" = CRIT ]; then LEVEL=CRIT
  elif [ "$1" = WARN ] && [ "$LEVEL" = OK ]; then LEVEL=WARN; fi
}
