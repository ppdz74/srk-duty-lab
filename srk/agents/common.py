"""Общие части агентов дежурного СРК: запуск команд, подтверждение человеком, аудит, цикл агента."""
import os
import re
import json
import subprocess
from datetime import datetime
from gigachat import GigaChat

HOME = os.path.expanduser("~")
AUDIT_LOG = os.path.join(HOME, "srk-agents", "audit.log")
MODEL_ORCH = os.environ.get("SRK_MODEL_ORCH", "GigaChat-2-Pro")   # оркестратор
MODEL_SPEC = os.environ.get("SRK_MODEL_SPEC", "GigaChat-2-Pro")   # специалисты
VERBOSE = False                                                    # -v: печатать полные выводы проверок

SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]

GOTO_RE = re.compile(r"^GOTO \[\w+\] (.+)$", re.M)            # «куда пройти» из скриптов СРК
ALERT_RE = re.compile(r"^(CRIT|WARN) \[(\w+)\] (.+)$", re.M)    # текущие проблемы
STATUS_RE = re.compile(r"^STATUS: (\w+)", re.M)


def on_r2(command):
    """Команда на сервере СРК rocky2 (алиас rocky2 из ~/.ssh/config)."""
    return SSH + ["rocky2", command]


def run(cmd, timeout=60, stdin=None):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=stdin)
        return p.returncode, (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired:
        return 124, f"ТАЙМАУТ {timeout} с: команда зависла"


def gotos(text):
    return GOTO_RE.findall(text)


def alerts(text):
    return ALERT_RE.findall(text)


def level_of(text, rc):
    m = STATUS_RE.findall(text)
    if m:
        return m[-1]
    return "OK" if rc == 0 else "FAIL"


def clip(text, n=1800):
    return text if len(text) <= n else text[:n] + "\n…(обрезано)"


def audit(agent, what, status):
    with open(AUDIT_LOG, "a") as fh:
        fh.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} UTC | {agent} | {what} | {status}\n")


CONFIRM_HOOK = None   # панель подменяет: fn(agent, what, details) -> bool; CLI остаётся на input()


def confirm(agent, what, details):
    """Человек в контуре: любое изменение только по явному 'y'. Пустой Enter = нет (fail-safe)."""
    if CONFIRM_HOOK is not None:
        return bool(CONFIRM_HOOK(agent, what, details))
    ans = input(f"\n>>> [{agent}] предлагает: {what}\n    {details}\n    Выполнить? [y/N] ").strip().lower()
    return ans == "y"


def client():
    return GigaChat(
        credentials=os.environ["GIGACHAT_CREDENTIALS"],
        scope="GIGACHAT_API_PERS",
        base_url="https://api.giga.chat/v1",
        ca_bundle_file=os.path.join(HOME, "agent", "russian_trusted_root_ca.crt"),
        model=MODEL_ORCH,
        timeout=120,
    )


class Tool:
    """Инструмент из белого списка.
    cmd(значение_аргумента) -> список для subprocess. Аргумент (если есть) — только из enum."""

    def __init__(self, name, desc, cmd, action=False, arg=None, enum=None, postcheck=None, timeout=60):
        self.name, self.desc, self.cmd = name, desc, cmd
        self.action, self.arg, self.enum = action, arg, enum
        self.postcheck, self.timeout = postcheck, timeout

    def schema(self):
        params = {"type": "object", "properties": {}}
        if self.arg:
            params["properties"][self.arg] = {"type": "string", "enum": self.enum or [], "description": self.arg}
            params["required"] = [self.arg]
        kind = "ДЕЙСТВИЕ (выполнится только после подтверждения человека). " if self.action else "Проверка (только чтение). "
        return {"name": self.name, "description": kind + self.desc, "parameters": params}


def function_loop(giga, model, messages, funcs, on_call, max_steps):
    """Цикл function calling: модель просит функцию -> код выполняет on_call -> результат в историю.
    Возвращает итоговый текст модели или None, если лимит шагов исчерпан."""
    for _ in range(max_steps):
        payload = {"model": model, "messages": messages}
        if funcs:
            payload.update(functions=funcs, function_call="auto")
        msg = giga.chat(payload).choices[0].message
        fc = msg.function_call
        if not fc:
            messages.append({"role": "assistant", "content": msg.content})
            return msg.content
        args = fc.arguments or {}
        result = on_call(fc.name, args)
        am = {"role": "assistant", "content": "", "function_call": {"name": fc.name, "arguments": args}}
        if getattr(msg, "functions_state_id", None):
            am["functions_state_id"] = msg.functions_state_id
        messages.append(am)
        messages.append({"role": "function", "name": fc.name,
                         "content": json.dumps({"result": result}, ensure_ascii=False)})
    return None


class Specialist:
    """Агент-специалист: свой белый список, свои обязательные проверки (runbook в коде)."""

    def __init__(self, key, title, zone, tools, mandatory, known_fixes=None):
        self.key, self.title, self.zone = key, title, zone
        self.tools = {t.name: t for t in tools}
        self.mandatory = mandatory
        self.known_fixes = known_fixes or []   # (условие по фактам, имя действия): известный сбой — предложение кодом

    def system(self):
        return f"""Ты специалист дежурной смены СРК: {self.title}. Зона ответственности: {self.zone}.
Тебе уже даны результаты обязательных проверок — их выполнил код, это факты.
Правила:
- Опирайся только на факты из проверок. Не упоминай проверки, которых не было.
- Строки CRIT/WARN — текущие проблемы. Старые ошибки, после которых были успешные задания, — история, не текущий сбой.
- Отличай симптом от причины. При необходимости вызови дополнительную проверку или прочитай runbook.
- Исправлять можно только вызовом функции-ДЕЙСТВИЯ и только когда причина подтверждена. Подтверждает человек;
  результат повторной проверки придёт в ответе. Если человек отказал — не повторяй это действие.
- Не предлагай удалять данные, перезагружать серверы или менять настройки — это решает человек через заявку.
- Не пиши команды для перехода к логам — их добавит система.
Ответ до 10 строк: Причина / Доказательства / Что сделано / Рекомендация человеку.
Если в твоей зоне проблем нет — так и напиши одной строкой."""

    def investigate(self, giga, task):
        found, done = [], []
        tag = f"  [{self.title}]"

        def exec_tool(name, args):
            t = self.tools.get(name)
            if not t:
                print(f"{tag} {name} → ОТКАЗ: функции нет в белом списке")
                return "ОТКАЗ: функции нет в белом списке"
            val = None
            if t.arg:
                val = (args or {}).get(t.arg)
                if val not in (t.enum or []):
                    print(f"{tag} {name}({val!r}) → ОТКАЗ: значения нет в белом списке")
                    return f"ОТКАЗ: недопустимое значение {t.arg}={val!r}"
            label = f"{name}({val})" if val else name
            cmd = t.cmd(val)
            if t.action:
                if not confirm(self.title, label, " ".join(cmd)):
                    audit(self.title, label, "ОТКЛОНЕНО дежурным")
                    done.append(f"{label}: отклонено дежурным")
                    print(f"{tag} {label} → отклонено")
                    return "Дежурный отказал в выполнении действия."
                rc, out = run(cmd, t.timeout)
                audit(self.title, label, f"ВЫПОЛНЕНО, код {rc}")
                done.append(f"{label}: выполнено, код {rc}")
                if t.postcheck:                       # повторная проверка — кодом, всегда
                    pc = self.tools[t.postcheck]
                    prc, pout = run(pc.cmd(val if pc.arg else None), pc.timeout)
                    out += f"\nПовторная проверка {t.postcheck}: {level_of(pout, prc)}\n{pout}"
            else:
                rc, out = run(cmd, t.timeout)
            found.extend(gotos(out))
            print(f"{tag} {label} → {level_of(out, rc)}")
            if VERBOSE:
                print("\n".join("      " + line for line in out.splitlines()))
            return clip(f"код возврата {rc}\n{out}")

        facts = [f"### {n}\n{exec_tool(n, {})}" for n in self.mandatory]
        for cond, tool_name in self.known_fixes:
            if cond("\n".join(facts)):
                print(f"{tag} известный сбой по runbook — действие предлагает код, подтверждает человек")
                facts.append(f"### {tool_name} (известный сбой, предложение кодом)\n{exec_tool(tool_name, {})}")
        messages = [{"role": "system", "content": self.system()},
                    {"role": "user", "content": f"Задача от старшего смены: {task}\n\n"
                                                "Результаты обязательных проверок:\n" + "\n\n".join(facts)}]
        funcs = [t.schema() for t in self.tools.values()]
        report = function_loop(giga, MODEL_SPEC, messages, funcs, exec_tool, max_steps=8)
        if report is None:
            report = "Лимит шагов исчерпан — нужна ручная диагностика."
        print(f"{tag} отчёт готов")
        return report, found, done
