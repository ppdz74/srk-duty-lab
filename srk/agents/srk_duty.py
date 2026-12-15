"""Старший дежурной смены СРК (оркестратор).

Запуск:
  python srk_duty.py --shift               плановый обход смены
  python srk_duty.py --alerts              разобрать активные алерты мониторинга
  python srk_duty.py "текст от дежурного"  конкретный вопрос / алерт
  добавь -v, чтобы видеть полные выводы проверок
"""
import sys
import shlex
import re
import common
from common import run, on_r2, alerts, gotos, level_of, confirm, audit, client, function_loop, MODEL_ORCH
from specialists import build, ROUTE

LINE = "=" * 70


def orch_system(required, problems):
    req = ", ".join(required) if required else "нет"
    return f"""Ты старший дежурной смены СРК (резервное копирование и восстановление).
У тебя три специалиста, к ним обращаешься функциями:
- ask_jobs — задания, каталог, логи, политики, расписание;
- ask_storage — дисковый пул, лента, NFS/iSCSI;
- ask_clients — доступность клиентов, SSH, firewall.
ТЕКУЩИЕ ПРОБЛЕМЫ (определил код по сводке, это полный список):
{problems}
Инциденты в итоге — только по этим строкам. Всё остальное в сводке и отчётах — контекст:
старые ошибки в каталоге и логах, после которых были успешные задания, — история, не инцидент.
Строка «STATUS: ...» — общий итог сводки, а не проблема клиента.
Ставь каждому специалисту конкретную задачу. Обязательно опроси: {req}. Не опрашивай одного дважды.
Ничего не выдумывай. Если причина одна, а симптомов несколько — так и скажи.
Итог в формате:
1. Статус: OK / WARN / CRIT — одной строкой.
2. Инциденты: для каждого — причина, доказательства, что уже сделано.
3. Черновик заявки ITSM: Заголовок (что сломалось для пользователя), Приоритет (P1 — нет возможности восстановления
   критичных данных; P2 — сбой заданий, риск нарушения RPO; P3 — деградация без прямого влияния; P4 — консультация),
   Влияние, Что проверено, Рекомендация.
4. Передача смены: что следующей смене держать на контроле.
Если проблем нет — ответь коротко, что всё в норме. Команды для перехода к логам не пиши — их добавит система."""


ORCH_FUNCS = [
    {"name": f"ask_{k}", "description": d,
     "parameters": {"type": "object", "properties": {"task": {"type": "string", "description": "Задача специалисту"}},
                    "required": ["task"]}}
    for k, d in [("jobs", "Специалист по заданиям, каталогу, логам, политикам и расписанию"),
                 ("storage", "Специалист по дисковому пулу, ленточной библиотеке, NFS и iSCSI"),
                 ("clients", "Специалист по доступности клиентов, SSH и firewall")]
]


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if "-v" in argv:
        common.VERBOSE = True
        argv.remove("-v")
    mode = argv[0] if argv else "--shift"
    task = {"--shift": "Плановый обход смены: проверь состояние СРК.",
            "--alerts": "Разбери активные алерты мониторинга."}.get(mode, " ".join(argv))

    print(LINE + f"\nДежурный агент СРК | задача: {task}\n" + LINE)
    print("[код] собираю сводку srk-status и алерты мониторинга с rocky2...")
    rc, status = run(on_r2("/srk/bin/srk-status"), timeout=120)
    if rc == 255:
        print(f"Сервер СРК rocky2 недоступен по SSH:\n{status}\nЭто само по себе инцидент — проверь rocky2 вручную.")
        return
    _, active = run(on_r2("cat /srk/monitoring/active 2>/dev/null"))
    lvl = level_of(status, rc)
    al = alerts(status)
    print(f"[код] статус: {lvl}")
    for a_lvl, zone, text in al:
        print(f"      {a_lvl} [{zone}] {text}")

    # Если всё OK и дежурный не задал вопрос — модель не зовём: нет ложных тревог и лишних токенов
    if lvl == "OK" and mode in ("--shift", "--alerts"):
        print("\nСРК в норме, активных проблем нет. Агенты не запускались.")
        return

    required = sorted({ROUTE[z] for _, z, _ in al if z in ROUTE})
    print(f"[код] обязательно опросить: {', '.join(required) or 'нет'}")

    specs = build()
    giga = client()
    found, done, called = list(gotos(status)), [], set()

    def ask(name, args):
        key = name.replace("ask_", "", 1)
        if key not in specs:
            return "ОТКАЗ: такого специалиста нет"
        if key in called:
            return "Этот специалист уже опрошен, используй его прошлый отчёт."
        sub_task = (args or {}).get("task") or "Проверь свою зону ответственности."
        print(f"\n--- старший смены → {specs[key].title}: {sub_task}")
        report, f, d = specs[key].investigate(giga, sub_task)
        found.extend(f)
        done.extend(d)
        called.add(key)
        return report

    with giga:
        problems = "\n".join(f"- {a} [{z}] {t}" for a, z, t in al) or "- нет"
        messages = [{"role": "system", "content": orch_system(required, problems)},
                    {"role": "user", "content": f"{task}\n\nСводка srk-status:\n{status}\n\n"
                                                f"Активные алерты мониторинга:\n{active or 'нет'}"}]
        final = function_loop(giga, MODEL_ORCH, messages, ORCH_FUNCS, ask, max_steps=6)

        missing = [k for k in required if k not in called]
        if missing:   # модель пропустила обязательного специалиста — опрашивает код
            print(f"\n[код] модель не опросила обязательных: {', '.join(missing)} — опрашиваю сам")
            reports = "\n\n".join(f"### {specs[k].title}\n{ask('ask_' + k, {})}" for k in missing)
            messages.append({"role": "user", "content": "Отчёты обязательных специалистов, которых ты не опросил:\n"
                                                        f"{reports}\n\nДай итог в требуемом формате."})
            final = function_loop(giga, MODEL_ORCH, messages, None, None, max_steps=1)
        if not final:
            final = "Лимит шагов исчерпан — эскалация на человека."

    print("\n" + LINE + "\nИТОГ СТАРШЕГО СМЕНЫ\n" + LINE + "\n" + final)

    uniq = list(dict.fromkeys(found))
    if uniq:
        print("\n" + LINE + "\nКУДА ПРОЙТИ (копируй и вставляй на rocky1; сформировано кодом, не моделью)\n" + LINE)
        for g in uniq:
            print("  " + g)
    if done:
        print("\nДействия за смену:")
        for d in done:
            print("  - " + d)

    # ITSM и передача смены — тоже только с подтверждением
    ticket = "-"
    m = re.search(r"Заголовок[^:]*:\s*\**\s*(.+)", final)
    title = (m.group(1).strip(" *") if m else (al[0][2] if al else task))[:120]
    if any(a[0] == "CRIT" for a in al) and confirm("старший смены", "создать заявку в ITSM", title):
        body = final + "\n\nКуда пройти:\n" + "\n".join(uniq) + "\n\nДействия:\n" + "\n".join(done or ["нет"])
        trc, ticket = run(on_r2(f"/srk/bin/srk-ticket new {shlex.quote(title)}"), stdin=body)
        audit("старший смены", "создать заявку", f"{ticket} (код {trc})")
        print(f"Создана заявка {ticket}")
    entry = f"статус {lvl}; заявка {ticket}; действия: {', '.join(done) or 'нет'}; {title}"
    if confirm("старший смены", "запись в журнал передачи смены", entry):
        run(on_r2(f"/srk/bin/srk-handover {shlex.quote(entry)}"))
        audit("старший смены", "журнал передачи смены", "записано")
        print("Записано в журнал передачи смены")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:          # Ctrl+C — выйти без трассировки, ничего не выполняя
        print("\nПрервано дежурным. Действия не выполнялись.")
