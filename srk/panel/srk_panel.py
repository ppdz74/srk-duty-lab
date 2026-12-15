"""Веб-панель дежурного СРК + Telegram-бот уведомлений и согласований.

Один процесс: Flask (панель), поток опроса Telegram, поток обновления статуса,
поток прогона агента. Действия агента подтверждаются человеком в панели или в Telegram
(кто первый ответил — того и решение; таймаут = отказ, fail-safe как в CLI).

Запуск: ~/agent/venv/bin/python ~/srk-panel/srk_panel.py  (порт 8080)
Токен бота: панель -> Настройки -> вставить токен от BotFather; владелец привязывается по /start.
"""
import os
import sys
import json
import re
import time
import uuid
import asyncio
import threading
import traceback
import contextlib
import urllib.request
import urllib.error
from datetime import datetime

HOME = os.path.expanduser("~")
sys.path.insert(0, os.path.join(HOME, "srk-agents"))
import common          # noqa: E402  (агенты дежурного)
import srk_duty        # noqa: E402
from flask import Flask, request, jsonify, Response   # noqa: E402

PANEL_DIR = os.path.join(HOME, "srk-panel")
STATE_FILE = os.path.join(PANEL_DIR, "state.json")
ENV_FILE = os.path.join(HOME, ".srk_panel_env")
PORT = 8080
APPROVAL_TIMEOUT = 300          # секунд на решение; таймаут = отказ
STATUS_PERIOD = 15              # период обновления сводки с rocky2
LOG_CAP = 2000                  # строк лога прогона в ответе API

STATE_LOCK = threading.Lock()
STATE = {"tg_owner": None, "tg_offset": 0}


def load_state():
    global STATE
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            STATE.update(json.load(fh))
    except (OSError, ValueError):
        pass


def save_state():
    with STATE_LOCK:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(STATE, fh, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)


def read_token():
    try:
        with open(ENV_FILE, encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("SRK_TG_TOKEN="):
                    return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return None


def write_token(token):
    fd = os.open(ENV_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(f"SRK_TG_TOKEN={token}\n")


# Telegram из РФ напрямую не ходит: HTTPS_PROXY ведёт через релей на хосте -> локальный прокси VPN
_proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("SRK_HTTP_PROXY")
OPENER = (urllib.request.build_opener(urllib.request.ProxyHandler({"https": _proxy, "http": _proxy}))
          if _proxy else urllib.request.build_opener())


def tg_api(token, method, payload=None, timeout=40):
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with OPENER.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


# ---------------------------------------------------------------- Telegram-бот

class Bot:
    def __init__(self):
        self.token = None
        self.me = None
        self.last_error = None
        self.polling = False
        self.reload_token()

    def reload_token(self):
        tok = read_token()
        if tok == self.token:
            return
        self.token = tok
        self.me = None
        self.last_error = None
        STATE["tg_offset"] = 0   # у нового бота своя нумерация update_id
        if tok:
            try:
                self.me = tg_api(tok, "getMe")["result"]["username"]
            except Exception as e:
                self.last_error = f"getMe: {e}"[:200]

    def enabled(self):
        return bool(self.token)

    def owner(self):
        return STATE.get("tg_owner")

    def send(self, chat_id, text, keyboard=None):
        """Отправка с разбивкой на куски <= 4000 символов. Возврат message_id последнего."""
        msg_id = None
        chunks = [text[i:i + 4000] for i in range(0, len(text), 4000)] or ["(пусто)"]
        for i, chunk in enumerate(chunks):
            payload = {"chat_id": chat_id, "text": chunk}
            if keyboard is not None and i == len(chunks) - 1:
                payload["reply_markup"] = {"inline_keyboard": keyboard}
            r = tg_api(self.token, "sendMessage", payload)
            msg_id = r["result"]["message_id"]
        return msg_id

    def notify(self, text):
        if self.enabled() and self.owner():
            try:
                self.send(self.owner(), text)
            except Exception as e:
                self.last_error = f"notify: {e}"[:200]

    def send_approval(self, a):
        if not (self.enabled() and self.owner()):
            return
        text = (f"🔧 Агент [{a.agent}] предлагает ДЕЙСТВИЕ:\n{a.what}\n\n{a.details}\n\n"
                f"Выполнить? (таймаут {APPROVAL_TIMEOUT // 60} мин = отказ)")
        keyboard = [[{"text": "✅ Выполнить", "callback_data": f"y:{a.id}"},
                     {"text": "❌ Отклонить", "callback_data": f"n:{a.id}"}]]
        try:
            a.msg_id = self.send(self.owner(), text, keyboard)
        except Exception as e:
            self.last_error = f"approval: {e}"[:200]

    def edit_decision(self, a):
        if not (self.enabled() and self.owner() and a.msg_id):
            return
        mark = "✅ ВЫПОЛНЕНО" if a.decision else "❌ ОТКЛОНЕНО"
        text = (f"🔧 Агент [{a.agent}] предлагал: {a.what}\n\n"
                f"Решение: {mark} ({a.by})")
        try:
            tg_api(self.token, "editMessageText",
                   {"chat_id": self.owner(), "message_id": a.msg_id, "text": text})
        except Exception:
            pass   # сообщение уже отредактировано/удалено — не критично

    def handle(self, u):
        msg = u.get("message")
        if msg:
            chat = msg["chat"]["id"]
            text = (msg.get("text") or "").strip()
            if text.startswith("/start"):
                if self.owner() is None:
                    STATE["tg_owner"] = chat
                    save_state()
                    self.send(chat, "Привязал тебя как дежурного СРК. Сюда приходят новые алерты, "
                                    "запросы на действия агента и итоги прогонов.\n\n"
                                    "/status — сводка стенда\nЛюбой текст — вопрос агенту "
                                    "(действия подтверждаются кнопками).")
                elif self.owner() == chat:
                    self.send(chat, "Ты уже привязан как дежурный. /status — сводка, текст — вопрос агенту.")
                else:
                    self.send(chat, "Бот уже привязан к другому дежурному. Доступ закрыт.")
            elif self.owner() != chat:
                pass   # чужие сообщения игнорируем
            elif text.startswith("/status"):
                with STATUS_LOCK:
                    st = dict(STATUS)
                al = "\n".join(f"{a['lvl']} [{a['zone']}] {a['text']}" for a in st["alerts"]) or "нет"
                self.send(chat, f"СРК: {st['level']}\nАлерты:\n{al}\n\nЗадания:\n" +
                          "\n".join(f"{j['policy']}: {j['st']} ({j['age']} мин назад)" for j in st["jobs"]))
            elif text:
                run = start_run("question", text[:500])
                if run is None:
                    self.send(chat, "Агент уже работает — дождись итога, потом задавай вопрос.")
                else:
                    self.send(chat, f"Запустил агента с вопросом: {text}\nИтог пришлю сюда. "
                                    "Если агент предложит действие — придут кнопки.")
        cq = u.get("callback_query")
        if cq:
            chat = cq["message"]["chat"]["id"]
            if chat != self.owner():
                tg_api(self.token, "answerCallbackQuery", {"callback_query_id": cq["id"], "text": "Нет прав"})
                return
            m = re.match(r"^([yn]):(\w+)$", cq.get("data") or "")
            if m:
                a = resolve(m.group(2), m.group(1) == "y", "telegram")
                ans = "Принято" if a else "Запрос уже закрыт"
            else:
                ans = "Непонятный ответ"
            tg_api(self.token, "answerCallbackQuery", {"callback_query_id": cq["id"], "text": ans})

    def poll_loop(self):
        while True:
            self.reload_token()
            if not self.token:
                self.polling = False
                time.sleep(5)
                continue
            try:
                self.polling = True
                r = tg_api(self.token, "getUpdates",
                           {"offset": STATE.get("tg_offset", 0), "timeout": 25,
                            "allowed_updates": ["message", "callback_query"]}, timeout=35)
                for u in r.get("result", []):
                    STATE["tg_offset"] = u["update_id"] + 1
                    try:
                        self.handle(u)
                    except Exception:
                        traceback.print_exc()
                save_state()
                self.last_error = None
            except Exception as e:
                self.polling = False
                self.last_error = str(e)[:200]
                time.sleep(5)


BOT = Bot()


# ---------------------------------------------------------------- Согласования

class Approval:
    def __init__(self, agent, what, details, run_id):
        self.id = uuid.uuid4().hex[:8]
        self.agent, self.what, self.details = agent, what, details
        self.run_id = run_id
        self.ts = time.time()
        self.event = threading.Event()
        self.decision = None
        self.by = None
        self.msg_id = None

    def to_dict(self):
        return {"id": self.id, "agent": self.agent, "what": self.what, "details": self.details,
                "ts": self.ts, "timeout": APPROVAL_TIMEOUT,
                "decision": self.decision, "by": self.by}


APPROVALS = {}
APPROVALS_LOCK = threading.Lock()


def confirm_hook(agent, what, details):
    run = CURRENT_RUN
    a = Approval(agent, what, details, run.id if run else "-")
    with APPROVALS_LOCK:
        APPROVALS[a.id] = a
    if run:
        with run.lock:
            run.approvals.append(a)
    BOT.send_approval(a)
    if not a.event.wait(APPROVAL_TIMEOUT):
        a.decision = False
        a.by = "таймаут (fail-safe)"
    return bool(a.decision)


def resolve(appr_id, ok, by):
    with APPROVALS_LOCK:
        a = APPROVALS.get(appr_id)
    if not a or a.decision is not None:
        return None
    a.decision = bool(ok)
    a.by = by
    a.event.set()
    BOT.edit_decision(a)
    return a


# ---------------------------------------------------------------- Прогон агента

class Run:
    def __init__(self, task, argv):
        self.id = uuid.uuid4().hex[:8]
        self.task, self.argv = task, argv
        self.lines = []
        self.lock = threading.Lock()
        self.started = time.time()
        self.finished = False
        self.error = None
        self.final = None
        self.approvals = []

    def to_dict(self):
        with self.lock:
            return {"id": self.id, "task": self.task, "active": not self.finished,
                    "started": self.started, "finished": self.finished,
                    "error": self.error, "final": self.final,
                    "lines": self.lines[-LOG_CAP:],
                    "approvals": [a.to_dict() for a in self.approvals]}


class LineWriter:
    """Перехват print() агента в лог прогона (построчно)."""
    def __init__(self, run):
        self.run = run
        self.buf = ""

    def write(self, s):
        with self.run.lock:
            self.buf += s
            while "\n" in self.buf:
                line, self.buf = self.buf.split("\n", 1)
                self.run.lines.append(line)

    def flush(self):
        pass


CURRENT_RUN = None
RUN_LOCK = threading.Lock()


def extract_final(lines):
    idx = None
    for i, l in enumerate(lines):
        if "ИТОГ СТАРШЕГО СМЕНЫ" in l:
            idx = i
    if idx is None:
        return None
    out = []
    for l in lines[idx + 2:]:
        if "КУДА ПРОЙТИ" in l:
            break
        out.append(l)
    return "\n".join(out).strip() or None


def worker(run, argv):
    # Python 3.9: asyncio.Lock внутри GigaChat берёт текущий event loop потока — в рабочем потоке его нет
    asyncio.set_event_loop(asyncio.new_event_loop())
    common.VERBOSE = True
    common.CONFIRM_HOOK = confirm_hook
    w = LineWriter(run)
    try:
        with contextlib.redirect_stdout(w):
            srk_duty.main(argv)
    except Exception:
        err = traceback.format_exc()
        with run.lock:
            run.error = err
            run.lines.append(err)
    finally:
        common.CONFIRM_HOOK = None
        common.VERBOSE = False
        with run.lock:
            run.finished = True
            run.final = extract_final(run.lines)
        head = "❌ Прогон агента завершился ошибкой" if run.error else "📋 Итог прогона агента"
        body = run.final or "\n".join(run.lines[-15:])
        BOT.notify(f"{head}: {run.task}\n\n{body}"[:3900])


def start_run(mode, text=""):
    global CURRENT_RUN
    with RUN_LOCK:
        if CURRENT_RUN is not None and not CURRENT_RUN.finished:
            return None
        if mode == "shift":
            argv, task = ["--shift"], "Плановый обход смены"
        elif mode == "alerts":
            argv, task = ["--alerts"], "Разбор активных алертов"
        else:
            argv, task = [text], text
        run = Run(task, argv)
        CURRENT_RUN = run
        threading.Thread(target=worker, args=(run, argv), daemon=True).start()
        return run


# ---------------------------------------------------------------- Сводка стенда

STATUS_LOCK = threading.Lock()
STATUS = {"ts": 0, "level": "?", "raw": "", "jobs": [], "alerts": [], "tape": "", "tape_extra": "",
          "pool": "", "scheduler": "", "clients": "", "active": "", "tickets": [], "handover": [], "audit": []}
PREV_ALERTS = None
PREV_LEVEL = None

JOB_RE = re.compile(r"^(\S+)\s+(OK|FAIL)\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+(\d+)\s+(.*)$")


def parse_jobs(raw):
    jobs = []
    for line in raw.splitlines():
        m = JOB_RE.match(line)
        if m:
            jobs.append({"policy": m.group(1), "st": m.group(2), "en": m.group(3),
                         "age": int(m.group(4)), "msg": m.group(5)})
        elif line.endswith("заданий ещё не было"):
            jobs.append({"policy": line.split()[0], "st": "NONE", "en": "-", "age": -1, "msg": "заданий ещё не было"})
    return jobs


def section(raw, title):
    out, on = [], False
    for line in raw.splitlines():
        if line.startswith("== "):
            on = line[3:].strip().startswith(title)
            continue
        if line.startswith("STATUS:"):
            on = False
        if on:
            out.append(line)
    return "\n".join(out).strip()


def refresh_status():
    global PREV_ALERTS, PREV_LEVEL
    rc, raw = common.run(common.on_r2("/srk/bin/srk-status"), timeout=120)
    level = common.level_of(raw, rc)
    al = [{"lvl": l, "zone": z, "text": t} for l, z, t in common.alerts(raw)]
    tape = ""
    tape_extra = ""
    for line in raw.splitlines():
        if line.startswith("Привод "):
            tape = line
        if line.startswith("Картриджей "):
            tape_extra = line
    pool = ""
    for line in raw.splitlines():
        if line.startswith("/dev/"):
            pool = line
            break
    sched = ""
    for line in raw.splitlines():
        if line.startswith("активных строк"):
            sched = line
            break
    _, active = common.run(common.on_r2("cat /srk/monitoring/active 2>/dev/null"))
    _, tickets = common.run(common.on_r2("/srk/bin/srk-ticket list"))
    _, handover = common.run(common.on_r2("/srk/bin/srk-handover"))
    audit = []
    try:
        with open(common.AUDIT_LOG, encoding="utf-8") as fh:
            audit = fh.read().splitlines()[-15:]
    except OSError:
        pass
    with STATUS_LOCK:
        STATUS.update({"ts": time.time(), "level": level, "raw": raw, "jobs": parse_jobs(raw),
                       "alerts": al, "tape": tape, "tape_extra": tape_extra, "pool": pool,
                       "scheduler": sched, "clients": section(raw, "Клиенты"),
                       "active": active, "tickets": tickets.splitlines(),
                       "handover": handover.splitlines(), "audit": audit})
    # уведомления о новых CRIT и смене уровня — в Telegram
    cur = {(a["lvl"], a["zone"], a["text"]) for a in al}
    if PREV_ALERTS is not None:
        new_crit = [t for t in cur - PREV_ALERTS if t[0] == "CRIT"]
        for lvl, zone, text in sorted(new_crit):
            BOT.notify(f"🚨 Новый алерт СРК\n{lvl} [{zone}] {text}")
        if PREV_LEVEL != "OK" and level == "OK":
            BOT.notify("✅ СРК в норме: активных проблем нет.")
    PREV_ALERTS = cur
    PREV_LEVEL = level


def status_loop():
    while True:
        try:
            refresh_status()
        except Exception as e:
            with STATUS_LOCK:
                STATUS.update({"ts": time.time(), "level": "FAIL", "raw": f"Ошибка обновления: {e}"})
        time.sleep(STATUS_PERIOD)


# ---------------------------------------------------------------- HTTP

app = Flask(__name__)


@app.get("/")
def index():
    return Response(HTML, mimetype="text/html")


@app.get("/api/state")
def api_state():
    with STATUS_LOCK:
        st = dict(STATUS)
    run = CURRENT_RUN
    return jsonify({"t": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "status": st,
                    "run": run.to_dict() if run else None,
                    "bot": {"enabled": BOT.enabled(), "me": BOT.me, "owner": BOT.owner(),
                            "polling": BOT.polling, "last_error": BOT.last_error}})


@app.post("/api/run")
def api_run():
    data = request.get_json(force=True, silent=True) or {}
    mode = data.get("mode")
    if mode not in ("shift", "alerts", "question"):
        return jsonify({"error": "неизвестный режим"}), 400
    text = (data.get("text") or "").strip()[:500]
    if mode == "question" and not text:
        return jsonify({"error": "пустой вопрос"}), 400
    run = start_run(mode, text)
    if run is None:
        return jsonify({"error": "агент уже работает"}), 409
    return jsonify({"id": run.id})


@app.post("/api/approve")
def api_approve():
    data = request.get_json(force=True, silent=True) or {}
    a = resolve(data.get("id"), bool(data.get("ok")), "панель")
    if a is None:
        return jsonify({"error": "запрос не найден или уже закрыт"}), 404
    return jsonify({"id": a.id, "decision": a.decision, "by": a.by})


@app.post("/api/bot/token")
def api_bot_token():
    data = request.get_json(force=True, silent=True) or {}
    token = (data.get("token") or "").strip()
    if not re.match(r"^\d{6,}:[\w-]{30,}$", token):
        return jsonify({"error": "токен не похож на токен BotFather"}), 400
    try:
        me = tg_api(token, "getMe")["result"]["username"]
    except Exception as e:
        return jsonify({"error": f"Telegram не принял токен: {e}"}), 400
    write_token(token)
    BOT.reload_token()
    return jsonify({"ok": True, "me": me})


@app.post("/api/bot/test")
def api_bot_test():
    if not BOT.enabled():
        return jsonify({"error": "токен не задан"}), 400
    if not BOT.owner():
        return jsonify({"error": "владелец не привязан: отправь боту /start"}), 400
    BOT.notify("🔔 Тестовое уведомление: панель СРК на связи.")
    return jsonify({"ok": True})


@app.get("/api/ticket/<tid>")
def api_ticket(tid):
    if not re.match(r"^INC-\d{4}$", tid):
        return jsonify({"error": "неверный ID"}), 400
    rc, out = common.run(common.on_r2(f"/srk/bin/srk-ticket show {tid}"))
    return jsonify({"id": tid, "text": out, "rc": rc})


# ---------------------------------------------------------------- UI

HTML = r"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>СРК — дежурная смена</title>
<style>
:root{--bg:#0f1420;--card:#171e2e;--line:#26304a;--tx:#d7deef;--dim:#8494b3;--acc:#4da3ff;--ok:#3ddc84;--warn:#ffb020;--crit:#ff5c5c}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--tx);font:14px/1.45 "Segoe UI",system-ui,sans-serif}
header{display:flex;align-items:center;gap:14px;padding:12px 18px;border-bottom:1px solid var(--line);position:sticky;top:0;background:var(--bg);z-index:5}
header h1{font-size:17px;margin:0;font-weight:600}
.badge{padding:3px 12px;border-radius:20px;font-weight:700;font-size:13px}
.OK{background:#123524;color:var(--ok)}.WARN{background:#3a2c10;color:var(--warn)}.CRIT,.FAIL{background:#3d1518;color:var(--crit)}
.dot{width:9px;height:9px;border-radius:50%;display:inline-block;margin-right:5px}
.dot.on{background:var(--ok)}.dot.off{background:var(--crit)}
main{display:grid;grid-template-columns:2fr 1fr;gap:14px;padding:14px 18px;max-width:1500px;margin:0 auto}
@media(max-width:1000px){main{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin-bottom:14px}
.card h2{font-size:13px;text-transform:uppercase;letter-spacing:.6px;color:var(--dim);margin:0 0 8px}
pre{margin:0;white-space:pre-wrap;word-break:break-word;font:12.5px/1.5 Consolas,monospace;color:#b9c6de}
table{width:100%;border-collapse:collapse;font-size:13px}
td,th{padding:4px 8px;text-align:left;border-bottom:1px solid var(--line)}
th{color:var(--dim);font-weight:500;font-size:12px}
.st-OK{color:var(--ok);font-weight:700}.st-FAIL{color:var(--crit);font-weight:700}.st-NONE{color:var(--warn)}
.alert{padding:6px 10px;border-radius:6px;margin:4px 0;font-size:13px}
.alert.CRIT{background:#2a1215;border-left:3px solid var(--crit)}
.alert.WARN{background:#2a2210;border-left:3px solid var(--warn)}
button{background:#1d2a44;color:var(--tx);border:1px solid var(--line);border-radius:7px;padding:7px 14px;font-size:13px;cursor:pointer}
button:hover{border-color:var(--acc)}
button:disabled{opacity:.45;cursor:default}
button.go{background:#123524;border-color:#1d5c38;color:var(--ok)}
button.no{background:#3d1518;border-color:#6b272c;color:var(--crit)}
button.primary{background:#173a5e;border-color:#2b6cb0;color:#cfe6ff}
input[type=text],input[type=password]{background:#101728;border:1px solid var(--line);border-radius:7px;color:var(--tx);padding:7px 10px;font-size:13px;width:100%}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.log{max-height:420px;overflow-y:auto;background:#0b101c;border:1px solid var(--line);border-radius:8px;padding:10px}
.appr{border:1px solid var(--warn);border-radius:8px;padding:10px;margin:8px 0;background:#201a10}
.appr.done{border-color:var(--line);background:#141b2b;opacity:.85}
.appr .what{font-weight:700;color:var(--warn)}
.appr.done .what{color:var(--tx)}
.dim{color:var(--dim);font-size:12px}
.ticket{cursor:pointer;padding:5px 8px;border-radius:6px;font-size:12.5px}
.ticket:hover{background:#1d2a44}
.spin{display:inline-block;width:10px;height:10px;border:2px solid var(--acc);border-top-color:transparent;border-radius:50%;animation:sp 1s linear infinite;margin-right:6px}
@keyframes sp{to{transform:rotate(360deg)}}
footer{padding:10px 18px;color:var(--dim);font-size:12px;border-top:1px solid var(--line)}
details summary{cursor:pointer;color:var(--dim);font-size:12.5px;margin:6px 0}
</style>
</head>
<body>
<header>
  <h1>СРК — дежурная смена</h1>
  <span id="lvl" class="badge FAIL">…</span>
  <span class="dim" id="clock"></span>
  <span style="margin-left:auto" class="dim"><span id="botdot" class="dot off"></span>Telegram: <span id="botstate">выключен</span></span>
</header>
<main>
<div>
  <div class="card">
    <h2>Задания резервного копирования</h2>
    <table><thead><tr><th>Политика</th><th>Статус</th><th>Завершено</th><th>Мин назад</th><th>Сообщение</th></tr></thead><tbody id="jobs"></tbody></table>
    <div class="dim" id="sched" style="margin-top:6px"></div>
  </div>
  <div class="card">
    <h2>Активные алерты</h2>
    <div id="alerts"><span class="dim">нет</span></div>
    <details><summary>Мониторинг /srk/monitoring/active</summary><pre id="active"></pre></details>
  </div>
  <div class="card">
    <h2>Хранилище и клиенты</h2>
    <pre id="storage"></pre>
    <details><summary>Сводка srk-status целиком</summary><pre id="raw"></pre></details>
  </div>
  <div class="card">
    <h2>Агент дежурного</h2>
    <div class="row" style="margin-bottom:8px">
      <button class="primary" id="btn-shift" onclick="run('shift')">Плановый обход</button>
      <button class="primary" id="btn-alerts" onclick="run('alerts')">Разобрать алерты</button>
      <input type="text" id="qtext" placeholder="Свой вопрос агенту…" style="flex:1;min-width:180px" onkeydown="if(event.key==='Enter')run('question')">
      <button onclick="run('question')">Спросить</button>
    </div>
    <div id="runhead" class="dim">Агент не запущен.</div>
    <div id="appr"></div>
    <div class="log" id="log" style="display:none"><pre id="logpre"></pre></div>
    <div id="final" style="display:none;margin-top:8px"><h2 style="font-size:12px;color:var(--dim)">ИТОГ СТАРШЕГО СМЕНЫ</h2><pre id="finalpre" style="color:#d7deef"></pre></div>
  </div>
</div>
<div>
  <div class="card">
    <h2>Заявки ITSM</h2>
    <div id="tickets"></div>
    <pre id="ticketview" style="display:none;margin-top:8px;background:#0b101c;padding:10px;border-radius:8px;max-height:300px;overflow-y:auto"></pre>
  </div>
  <div class="card">
    <h2>Журнал передачи смены</h2>
    <pre id="handover"></pre>
  </div>
  <div class="card">
    <h2>Аудит действий агентов</h2>
    <pre id="audit"></pre>
  </div>
  <div class="card">
    <h2>Telegram-бот</h2>
    <div id="botinfo" class="dim" style="margin-bottom:8px"></div>
    <details>
      <summary>Настройка: токен от BotFather</summary>
      <div class="dim" style="margin:6px 0">1. В Telegram: @BotFather → /newbot → имя бота.<br>2. Вставь токен сюда и сохрани.<br>3. Открой бота и отправь /start — привяжешься как дежурный.</div>
      <div class="row"><input type="password" id="token" placeholder="123456:ABC-DEF…"><button onclick="saveToken()">Сохранить</button></div>
      <div class="row" style="margin-top:8px"><button onclick="testBot()">Тестовое уведомление</button></div>
      <div id="tokenmsg" class="dim" style="margin-top:6px"></div>
    </details>
  </div>
</div>
</main>
<footer>Код собирает факты → модель анализирует → действия только с подтверждения человека (панель / Telegram) → повторная проверка кодом. Таймаут подтверждения = отказ.</footer>
<script>
let S=null, stick=true;
const $=id=>document.getElementById(id);
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
async function api(path,body){const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});return r.json();}
async function run(mode){
  const text=$('qtext').value.trim();
  if(mode==='question'&&!text)return;
  const r=await api('/api/run',{mode,text});
  if(r.error){alert(r.error);return;}
  if(mode==='question')$('qtext').value='';
  poll();
}
async function appr(id,ok){await api('/api/approve',{id,ok});poll();}
async function saveToken(){
  const r=await api('/api/bot/token',{token:$('token').value.trim()});
  $('tokenmsg').textContent=r.error?('Ошибка: '+r.error):('Бот @'+r.me+' подключён. Отправь ему /start.');
  $('token').value='';poll();
}
async function testBot(){const r=await api('/api/bot/test');$('tokenmsg').textContent=r.error?('Ошибка: '+r.error):'Отправлено.';}
async function ticket(id){
  const r=await fetch('/api/ticket/'+id);const j=await r.json();
  $('ticketview').style.display='block';$('ticketview').textContent=j.text||j.error;
}
$('log').addEventListener('scroll',e=>{const el=e.target;stick=el.scrollTop+el.clientHeight>=el.scrollHeight-40;});
function render(){
  if(!S)return;
  const st=S.status;
  $('lvl').textContent=st.level;$('lvl').className='badge '+st.level;
  $('clock').textContent=S.t;
  $('jobs').innerHTML=st.jobs.map(j=>`<tr><td>${esc(j.policy)}</td><td class="st-${esc(j.st)}">${esc(j.st)}</td><td>${esc(j.en)}</td><td>${j.age<0?'—':j.age}</td><td>${esc(j.msg)}</td></tr>`).join('')||'<tr><td colspan="5" class="dim">нет данных</td></tr>';
  $('sched').textContent=st.scheduler;
  $('alerts').innerHTML=st.alerts.map(a=>`<div class="alert ${esc(a.lvl)}"><b>${esc(a.lvl)} [${esc(a.zone)}]</b> ${esc(a.text)}</div>`).join('')||'<span class="dim">нет активных алертов</span>';
  $('active').textContent=st.active||'пусто';
  $('storage').textContent=[st.tape,st.tape_extra,st.pool,'',st.clients].filter(Boolean).join('\n');
  $('raw').textContent=st.raw;
  $('tickets').innerHTML=st.tickets.map(t=>{const m=t.match(/INC-\d{4}/);return m?`<div class="ticket" onclick="ticket('${m[0]}')">${esc(t)}</div>`:`<div class="dim">${esc(t)}</div>`;}).join('')||'<span class="dim">заявок нет</span>';
  $('handover').textContent=st.handover.join('\n')||'пуст';
  $('audit').textContent=st.audit.join('\n')||'пуст';
  const b=S.bot;
  $('botdot').className='dot '+(b.enabled&&b.owner?'on':'off');
  $('botstate').textContent=!b.enabled?'выключен':(b.owner?('привязан'+(b.polling?'':' (ожидание)')):'ждёт /start');
  $('botinfo').innerHTML=b.enabled?(`Бот: <b>@${esc(b.me||'?')}</b><br>Владелец: ${b.owner?esc(b.owner):'не привязан (отправь /start)'}<br>Опрос: ${b.polling?'активен':'остановлен'}${b.last_error?'<br>Ошибка: '+esc(b.last_error):''}`):'Токен не задан. Алерты и согласования пока только в панели.';
  const r=S.run;
  $('btn-shift').disabled=$('btn-alerts').disabled=!!(r&&r.active);
  if(!r){$('runhead').textContent='Агент не запущен.';$('appr').innerHTML='';$('log').style.display='none';$('final').style.display='none';return;}
  $('runhead').innerHTML=(r.active?'<span class="spin"></span>':'')+'Прогон: <b>'+esc(r.task)+'</b> <span class="dim">'+(r.active?'выполняется…':(r.error?'ошибка':'завершён'))+'</span>';
  $('appr').innerHTML=r.approvals.map(a=>{
    const left=Math.max(0,Math.round(a.ts+a.timeout-Date.now()/1000));
    if(a.decision===null)return `<div class="appr"><div class="what">🔧 [${esc(a.agent)}] предлагает: ${esc(a.what)}</div><pre>${esc(a.details)}</pre><div class="row"><button class="go" onclick="appr('${a.id}',true)">✅ Выполнить</button><button class="no" onclick="appr('${a.id}',false)">❌ Отклонить</button><span class="dim">таймаут ${left} с → отказ; можно ответить в Telegram</span></div></div>`;
    return `<div class="appr done"><div class="what">${a.decision?'✅':'❌'} [${esc(a.agent)}] ${esc(a.what)}</div><span class="dim">${a.decision?'выполнено':'отклонено'} (${esc(a.by)})</span></div>`;
  }).join('');
  $('log').style.display='block';
  $('logpre').textContent=r.lines.join('\n');
  if(stick)$('log').scrollTop=$('log').scrollHeight;
  if(r.final){$('final').style.display='block';$('finalpre').textContent=r.final;}else{$('final').style.display='none';}
}
async function poll(){try{const r=await fetch('/api/state');S=await r.json();render();}catch(e){}}
setInterval(poll,2500);poll();
</script>
</body>
</html>
"""


def main():
    os.makedirs(PANEL_DIR, exist_ok=True)
    load_state()
    BOT.reload_token()
    threading.Thread(target=BOT.poll_loop, daemon=True).start()
    threading.Thread(target=status_loop, daemon=True).start()
    print(f"Панель СРК: http://0.0.0.0:{PORT} | Telegram: {'@' + BOT.me if BOT.me else 'токен не задан'}", flush=True)
    app.run(host="0.0.0.0", port=PORT, threaded=True, use_reloader=False, debug=False)


if __name__ == "__main__":
    main()
