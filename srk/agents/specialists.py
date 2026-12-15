"""Три агента-специалиста дежурной смены СРК и их белые списки."""
import re
from common import Tool, Specialist, on_r2, run

LOCAL_NFS_ISCSI = "192.168.56.12"


def discover():
    """Списки политик и runbooks берём с сервера СРК — из них строятся enum-аргументы функций."""
    _, out = run(on_r2("ls /srk/etc/policies; echo ---; ls /srk/runbooks"))
    left, _, right = out.partition("---")
    policies = [x[:-5] for x in left.split() if x.endswith(".conf")]
    runbooks = [x[:-3] for x in right.split() if x.endswith(".md")]
    return policies, runbooks


def tape_needs_clean(facts):
    """Известный сбой по runbook tape-drive: привод просит чистку и чистящий картридж ещё жив."""
    if "NEEDS_CLEANING" not in facts:
        return False
    m = re.search(r"осталось чисток (\d+)", facts)
    return bool(m) and int(m.group(1)) > 0


def build():
    policies, runbooks = discover()
    runbook = Tool("read_runbook", "Прочитать инструкцию (runbook) по типу проблемы",
                   lambda n: on_r2(f"cat /srk/runbooks/{n}.md"), arg="name", enum=runbooks)

    jobs = Specialist(
        "jobs", "задания",
        "задания резервного копирования, каталог, логи заданий, политики, расписание (cron на rocky2)",
        [
            Tool("srk_status", "Сводка СРК: последние задания, планировщик, пул, лента, клиенты",
                 lambda _: on_r2("/srk/bin/srk-status"), timeout=90),
            Tool("catalog_tail", "Последние 15 записей каталога заданий",
                 lambda _: on_r2("tail -n 15 /srk/catalog/jobs.csv | column -t -s';'")),
            Tool("last_failed_log", "Последнее неудачное задание: строка каталога, текущий ли сбой, лог",
                 lambda _: on_r2("/srk/bin/srk-joblog --last-failed")),
            Tool("scheduler_state", "Расписание заданий (crontab vagrant на rocky2) и служба crond",
                 lambda _: on_r2("crontab -l; echo; systemctl is-active crond")),
            Tool("job_last", "Последнее задание политики: статус и лог",
                 lambda p: on_r2(f"/srk/bin/srk-joblog --last {p}"), arg="policy", enum=policies),
            Tool("show_policy", "Настройки политики резервного копирования",
                 lambda p: on_r2(f"cat /srk/etc/policies/{p}.conf"), arg="policy", enum=policies),
            runbook,
            Tool("rerun_job", "Перезапустить задание резервного копирования политики",
                 lambda p: on_r2(f"/srk/bin/srk-run {p}"), action=True, arg="policy", enum=policies,
                 postcheck="job_last", timeout=180),
        ],
        mandatory=["catalog_tail", "last_failed_log", "scheduler_state"],
    )

    storage = Specialist(
        "storage", "хранилище",
        "дисковый пул СРК, ленточная библиотека, NFS и iSCSI между rocky1 и rocky2",
        [
            Tool("pool_state", "Дисковый пул: монтирование, заполнение, права, очистка, крупные файлы",
                 lambda _: on_r2("/srk/bin/srk-pool status")),
            Tool("tape_status", "Ленточная библиотека: привод, картриджи, чистящий картридж",
                 lambda _: on_r2("/srk/bin/srk-tape status")),
            Tool("check_mounts", "NFS (/mnt/nfs) и iSCSI (/mnt/iscsi) смонтированы на rocky1",
                 lambda _: ["bash", "-c", "findmnt -t nfs4,xfs; mountpoint -q /mnt/nfs && mountpoint -q /mnt/iscsi"]),
            Tool("check_nfs_port", "Порт NFS 2049 на rocky2. Код 0 = открыт",
                 lambda _: ["timeout", "3", "bash", "-c", f"</dev/tcp/{LOCAL_NFS_ISCSI}/2049"]),
            Tool("check_iscsi_session", "iSCSI-сессия rocky1 к rocky2 (LOGGED_IN = норма). Код 0 = норма",
                 lambda _: ["bash", "-c", "sudo -n iscsiadm -m session -P 1; "
                                          "sudo -n iscsiadm -m session -P 1 | grep -q 'Session State: LOGGED_IN'"]),
            runbook,
            Tool("tape_clean", "Почистить ленточный привод чистящим картриджем",
                 lambda _: on_r2("/srk/bin/srk-tape clean"), action=True, postcheck="tape_status"),
            Tool("prune_pool", "Удалить копии сверх срока хранения (RETENTION) в дисковом пуле",
                 lambda _: on_r2("/srk/bin/srk-prune"), action=True, postcheck="pool_state"),
            Tool("start_nfs_server", "Запустить службу nfs-server на rocky2",
                 lambda _: on_r2("sudo -n systemctl start nfs-server"), action=True, postcheck="check_nfs_port"),
            Tool("mount_nfs", "Смонтировать 192.168.56.12:/export/backup в /mnt/nfs на rocky1",
                 lambda _: ["sudo", "-n", "mount", "-t", "nfs", "192.168.56.12:/export/backup", "/mnt/nfs"],
                 action=True, postcheck="check_mounts"),
            Tool("start_iscsi_target", "Запустить службу target (iSCSI) на rocky2",
                 lambda _: on_r2("sudo -n systemctl start target"), action=True, postcheck="check_iscsi_session"),
        ],
        mandatory=["pool_state", "tape_status", "check_mounts", "check_nfs_port", "check_iscsi_session"],
        known_fixes=[(tape_needs_clean, "tape_clean")],
    )

    clients = Specialist(
        "clients", "клиенты и сеть",
        "доступность клиентов СРК: ping, порт 22, SSH по ключу, sudo, пути из политик, firewall на клиенте",
        [
            Tool("client_check", "Проверка клиентов с сервера СРК: ping, порт 22, SSH+sudo, пути политик",
                 lambda _: on_r2("/srk/bin/srk-client check"), timeout=90),
            Tool("client_local", "На клиенте rocky1: место на дисках и правила firewall",
                 lambda _: ["bash", "-c", "df -hT /srv/data /mnt/files; echo; sudo -n firewall-cmd --list-all"]),
            runbook,
        ],
        mandatory=["client_check", "client_local"],
    )
    return {"jobs": jobs, "storage": storage, "clients": clients}


# Какая зона из srk-status к какому специалисту относится (обязательная маршрутизация — в коде)
ROUTE = {"JOBS": "jobs", "SCHED": "jobs", "POOL": "storage", "TAPE": "storage", "CLIENT": "clients"}
