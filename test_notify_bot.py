"""Dry run of notify-bot.py: three fake machines, fake T3 servers, fake webhooks and fake ssh. Touches nothing real.

Usage: python3 test_notify_bot.py [blood | python]   (about a minute, independent parts at once)
"""
import base64, hashlib, hmac, json, os, platform, shutil, signal, sqlite3, stat, subprocess, sys, tempfile, threading, time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
BINARY = f"build/notify-bot-{platform.system()}-{platform.machine()}"
VERSIONS = {"blood": {"notify-bot.py": "notify-bot.py", BINARY: "notify-bot"}, "python": {"python/notify-bot.py": "notify-bot.py"}}
TESTED = sys.argv[1] if len(sys.argv) > 1 else "blood"
ROOT = tempfile.mkdtemp(prefix="notify-bot-test-")
HUB, SPOKES = "hub", ["spoke1", "spoke2"]
BOTS = {"Alarm Bot": "aaaa-1", "Garden PM": "bbbb-2", "Žížala Cofounder": "cccc-3"}
keys = {bot: f"key-{index}-old" for index, bot in enumerate(BOTS)}
received, refused, down = [], [], set()
machines = {}


def iso(moment):
    return datetime.fromtimestamp(moment, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class Quiet(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def answer(self, code, payload):
        raw = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class Webhook(Quiet):
    def do_POST(self):
        raw = self.rfile.read(int(self.headers["content-length"]))
        bot = list(BOTS)[int(self.path.rsplit("/", 1)[1])]
        signed = f"{self.headers['x-openbot-timestamp']}.{self.headers['x-openbot-delivery-id']}.".encode() + raw
        good = "sha256=" + hmac.new(keys[bot].encode(), signed, hashlib.sha256).hexdigest()
        if "all" in down or bot in down:
            refused.append(bot)
            return self.answer(503, {})
        if self.headers["x-openbot-signature"] != good or (bot, 401) in down:
            refused.append(bot)
            return self.answer(401, {})
        received.append((bot, json.loads(raw)["data"]))
        self.answer(200, {})


UNTYPED_SQLITE = '''#!/usr/bin/python3 -I
"""sqlite3 that gives JSON out of functions and subqueries as plain text, as some versions do."""
import sqlite3, sys
plain, database = sqlite3.connect(":memory:"), sqlite3.connect(f"file:{sys.argv[-2]}?mode=ro", uri=True)
database.create_function("json_extract", 2, lambda value, path: plain.execute("SELECT json_extract(?, ?)", (value, path)).fetchone()[0])
for row in database.execute(sys.argv[-1].replace("(SELECT json_group_array(", "(SELECT '' || json_group_array(")):
    print(*("" if value is None else value for value in row), sep="|")
'''


class T3Handler(Quiet):
    def do_POST(self):
        if self.path == "/api/auth/websocket-ticket/rpc":
            allowed = self.server.machine.mode != "no access" and self.headers["authorization"] == "Bearer operate"
            return self.answer(200, {"ticket": "one+time/ticket"}) if allowed else self.answer(404, {})
        call = json.loads(self.rfile.read(int(self.headers["content-length"])))["params"]
        with self.server.guard:
            self.server.machine.calls.append(call["name"])
            result = getattr(self.server.machine, call["name"])(call["arguments"])
        if result is None or isinstance(result, str):
            return self.answer(200, {"result": {"isError": True, "content": result or "thread_not_found"}})
        self.answer(200, {"result": {"structuredContent": result}})

    def do_GET(self):
        machine = self.server.machine
        assert self.path == "/ws?orchestrationProtocol=2&wsTicket=one%2Btime%2Fticket", self.path
        accept = base64.b64encode(hashlib.sha1((self.headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
        self.wfile.write(b"HTTP/1.1 101 Switching Protocols\r\nupgrade: websocket\r\nconnection: Upgrade\r\nsec-websocket-accept: " + accept + b"\r\n\r\n")
        size = self.rfile.read(2)[1] & 127
        size = int.from_bytes(self.rfile.read(2), "big") if size == 126 else size
        mask = self.rfile.read(4)
        request = json.loads(bytes(byte ^ mask[at % 4] for at, byte in enumerate(self.rfile.read(size))))
        machine.commands.append(request["payload"])
        exit = {"_tag": "Success", "value": {"sequence": 1}}
        if machine.mode == "refuses":
            exit = {"_tag": "Failure", "cause": [{"_tag": "Fail", "error": {"message": "A subagent cannot be a captain."}}]}
        elif machine.mode == "works":
            with self.server.guard:
                machine.make_captain(request["payload"]["threadId"])
        reply = json.dumps({"new": "protocol"} if machine.mode == "changed" else [{"_tag": "Exit", "requestId": request["id"], "exit": exit}]).encode()
        self.wfile.write(bytes([0x81, 126]) + len(reply).to_bytes(2, "big") + reply)
        self.close_connection = True


class Machine:
    def __init__(self, name):
        self.name, self.threads, self.process, self.calls = name, {}, None, []
        self.mode, self.commands, self.unreachable = "works", [], {}
        self.home = os.path.join(ROOT, "hosts", name)
        for path in (".local/bin", ".config/notify-bot", ".t3/userdata", ".local/state/notify-bot"):
            os.makedirs(os.path.join(self.home, path))
        self.database = os.path.join(self.home, ".t3/userdata/statev2.sqlite")
        with sqlite3.connect(self.database) as database:
            database.execute("CREATE TABLE orchestration_v2_projection_messages "
                             "(message_id TEXT PRIMARY KEY, thread_id TEXT, run_id TEXT, role TEXT, created_at TEXT, payload_json TEXT)")
            database.execute("CREATE TABLE orchestration_v2_projection_turn_items (thread_id TEXT, type TEXT, status TEXT, payload_json TEXT)")
            database.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, payload_json TEXT)")
        self.script = os.path.join(self.home, ".local/bin/notify-bot.py")
        self.install(TESTED)
        t3 = os.path.join(self.home, ".local/bin/t3")
        with open(t3, "w") as handle:
            handle.write('#!/bin/sh\necho "$@" >>"$HOME/t3-calls"\ncase "$*" in *operate*) name=operate;; *) name=read;; esac\n'
                         'echo "{\\"token\\":\\"$name\\",\\"sessionId\\":\\"$name\\",\\"expiresAt\\":\\"2099-01-01T00:00:00Z\\"}"\n')
        os.chmod(t3, 0o755)
        env = {
            "NOTIFY_MACHINE": name, "NOTIFY_POLL_SECONDS": "0.3", "NOTIFY_QUIET_SECONDS": "2", "NOTIFY_WATCH_SECONDS": "0.5",
            "NOTIFY_RETRY_SECONDS": "0.5", "NOTIFY_ALERT_MINUTES": "0.05", "T3_BIN": t3,
        }
        if name == HUB:
            env.update(NOTIFY_PEERS=" ".join(SPOKES), NOTIFY_ALERT_BOT="Alarm Bot", NOTIFY_VAULT=os.path.join(ROOT, "vault"))
        else:
            env["NOTIFY_HUB"] = HUB
        self.configure(env)
        self.write(".t3/userdata/settings.json", '{"captainsEnabled": true}')
        self.start_t3()

    def configure(self, env):
        self.settings = env
        self.write(".config/notify-bot/env", "".join(f"{key}={value}\n" for key, value in env.items()))

    def install(self, version):
        for path, name in VERSIONS[version].items():
            target = os.path.join(os.path.dirname(self.script), name)
            shutil.copy(os.path.join(HERE, path), target + ".new")
            os.replace(target + ".new", target)

    def write(self, path, text):
        full = os.path.join(self.home, path)
        with open(full, "w") as handle:
            handle.write(text)
        os.chmod(full, stat.S_IRUSR | stat.S_IWUSR)

    def path(self, *parts):
        return os.path.join(self.home, ".local/state/notify-bot", *parts)

    def log(self):
        with open(self.path("log")) as handle:
            return handle.read()

    def start_t3(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), T3Handler)
        self.server.machine, self.server.guard = self, threading.Lock()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.write(".t3/userdata/server-runtime.json", json.dumps({"origin": f"http://127.0.0.1:{self.server.server_port}"}))

    def stop_t3(self):
        os.remove(os.path.join(self.home, ".t3/userdata/server-runtime.json"))
        self.server.shutdown()
        self.server.server_close()

    def untype_sqlite(self):
        os.makedirs(os.path.join(self.home, "bin"))
        path = os.path.join(self.home, "bin/sqlite3")
        with open(path, "w") as handle:
            handle.write(UNTYPED_SQLITE)
        os.chmod(path, 0o755)

    def env(self):
        return {"HOME": self.home, "PATH": os.path.join(self.home, "bin") + ":" + os.path.join(ROOT, "bin") + ":/usr/bin:/bin", "FAKE_HOSTS": os.path.join(ROOT, "hosts")}

    def start(self):
        with open(self.path("log"), "a") as output:
            self.process = subprocess.Popen(["/usr/bin/python3", "-I", self.script, "run"], env=self.env(), stdout=output, stderr=output)

    def stop(self):
        self.process.send_signal(signal.SIGTERM)
        self.process.wait(90)

    def command(self, *arguments):
        done = self.attempt(*arguments)
        assert done.returncode == 0, done.stderr
        return done.stdout

    def attempt(self, *arguments):
        return subprocess.run(["/usr/bin/python3", "-I", self.script, *arguments], env=self.env(), capture_output=True, text=True, timeout=90)

    def t3_thread_list(self, arguments):
        return {"threads": [self.public(thread) for thread in list(self.threads.values()) if thread["runs"] and not thread.get("settled")]}

    def public(self, thread):
        runs = thread["runs"]
        state = {key: value for key, value in thread.items() if key not in ("runs", "items", "captain", "takenOver")}
        status = runs[-1]["status"]
        if state["pendingBackgroundTasks"] and status == "completed":
            status = "waiting"
        return {**state, "status": status, "latestRunId": runs[-1]["runId"], "itemCount": len(thread["items"])}

    def t3_thread_read(self, arguments):
        if arguments.get("environmentId") not in (None, self.name):
            if arguments["environmentId"] in self.unreachable:
                return self.unreachable[arguments["environmentId"]]
            return machines[arguments["environmentId"]].t3_thread_read({**arguments, "environmentId": None})
        thread = self.threads.get(arguments["threadId"])
        if thread is None:
            return None
        kinds = ("user_message", "assistant_message")
        items = [item for item in thread["items"] if arguments.get("view") == "activity" or item["type"] in kinds]
        before = arguments.get("beforePosition")
        earlier = [item for item in items if before is None or item["position"] < before]
        chosen = earlier[-arguments.get("limit", 100):]
        cut = arguments.get("maxCharsPerItem", 4000)
        while sum(len(item["text"][:cut]) + 300 for item in chosen) > 30_000:
            chosen = chosen[1:]
        return {
            "thread": self.public(thread), "recentRuns": list(reversed(thread["runs"])),
            "items": [{**item, "text": item["text"][:cut]} for item in chosen],
            "earlierPosition": chosen[0]["position"] if len(chosen) < len(earlier) else None,
        }

    def add(self, name, kind, text, by="agent", source="provider", moment=None, **fields):
        items = self.threads[name]["items"]
        items.append({"type": kind, "createdBy": by, "creationSource": source, "updatedAt": iso(moment or time.time()), "text": text,
                      "position": items[-1]["position"] + 3 if items else 0, "sourceThreadId": name, **fields})

    def write_message(self, name, text, by="agent", sender="bot", run=None):
        number = len(self.threads[name]["items"])
        ids = {"bot": f"message:mcp:client%3A{name}:thread-send:{number}", "linked": f"message:mcp:client%3A{name}:thread-send:{number}",
               "thread": f"message:mcp:{name}:thread-send:{number}", "launch": f"mcp:launch:{name}"}
        fields = {"messageId": f"{name}-{number}" if by == "user" else ids[sender], "runId": run or self.threads[name]["runs"][-1]["runId"]}
        if sender == "thread":
            fields["senderThreadId"] = "somewhere"
        if sender == "linked":
            fields["linkedSender"] = {"threadId": "somewhere"}
        self.store_message(name, text, by, "web" if by == "user" else "mcp", **fields)

    def store_message(self, name, text, by, source, **fields):
        now = iso(time.time())
        with sqlite3.connect(self.database) as database:
            database.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, 'user', ?, ?)", (
                fields["messageId"], name, fields["runId"], now, json.dumps({"createdBy": by, "creationSource": source, **fields})))
        fields.pop("linkedSender", None)
        self.add(name, "user_message", text, by, source, **fields)

    def thread(self, name, author="Garden PM", parent=None, by="agent"):
        now = time.time()
        self.threads[name] = {
            "threadId": name, "projectId": "p", "title": name, "createdBy": by, "creationSource": "mcp" if by == "agent" else "web",
            "createdAt": iso(now), "parentThreadId": parent, "relationshipToParent": parent and "subagent",
            "pendingBackgroundTasks": [], "runs": [], "items": [],
        }
        self.store(name)
        first = f"Spustil: {author}\nudělej" if author else "udělej"
        return self.run(name, first, by=by, sender="launch")

    def store(self, name):
        thread = self.threads[name]
        payload = {key: thread.get(key) for key in ("createdBy", "captain", "takenOver", "delegatedFrom")}
        payload["lineage"] = {key: thread[key] for key in ("parentThreadId", "relationshipToParent")}
        with sqlite3.connect(self.database) as database:
            database.execute("INSERT OR REPLACE INTO orchestration_v2_projection_threads VALUES (?, ?)", (name, json.dumps(payload)))

    def make_captain(self, name):
        self.threads[name]["captain"] = {"promotedAt": iso(time.time())}
        self.add(name, "system_notice", "Became a captain", itemId="turn-item:captain-role:1")
        self.store(name)

    def captain(self, name, **fields):
        self.thread(name, **fields)
        self.make_captain(name)
        return name

    def take_over(self, name, captain, machine=None):
        """A captain on `machine`, or on this one, runs the thread from now on."""
        if machine:
            self.threads[name]["delegatedFrom"] = {"environmentId": machine.name, "threadId": captain, "title": captain, "claimId": "claim"}
        else:
            self.threads[name].update(parentThreadId=captain, relationshipToParent="subagent")
        self.threads[name]["takenOver"] = {"at": iso(time.time())}
        self.store(name)

    def says(self, name, text):
        self.add(name, "dynamic_tool", json.dumps({"toolName": "mcp__t3-code__message_user", "input": {"message": text}}, separators=(",", ":")))

    def asks(self, name, text, kind="user_input_request"):
        self.threads[name]["pendingRequestCount"] = 1
        questions = [{"id": "question", "question": text}]
        stored = {"questions": questions} if kind == "user_input_request" else {"prompt": text}
        with sqlite3.connect(self.database) as database:
            database.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES (?, ?, 'waiting', ?)",
                             (name, kind, json.dumps({"startedAt": iso(time.time()), **stored})))
        self.add(name, kind, json.dumps(questions, separators=(",", ":"), ensure_ascii=False), status="waiting")

    def answered(self, name):
        self.threads[name]["pendingRequestCount"] = 0
        with sqlite3.connect(self.database) as database:
            database.execute("UPDATE orchestration_v2_projection_turn_items SET status = 'completed' WHERE thread_id = ?", (name,))
        for item in self.threads[name]["items"]:
            if item.get("status") == "waiting":
                item["status"] = "completed"

    def answer_card(self, name, text):
        self.answered(name)
        self.run(name)
        self.store_message(name, text, "user", "server", runId=self.threads[name]["runs"][-1]["runId"],
                           messageId=f"async-answer:runtime-request:captain:{len(self.threads[name]['items'])}")

    def waits_for(self, name, *children):
        self.threads[name]["pendingBackgroundTasks"] = [{"kind": "subagent", "childThreadId": child} for child in children]

    def run(self, name, text=None, by="agent", status="running", sender="bot"):
        thread, now = self.threads[name], time.time()
        run = {"runId": f"{name}:{len(thread['runs']) + 1}", "ordinal": len(thread["runs"]) + 1, "status": status, "requestedAt": iso(now),
               "startedAt": None if status == "queued" else iso(now), "completedAt": None}
        if text:
            self.write_message(name, text, by, sender, run["runId"])
        thread["runs"].append(run)
        return name

    def end(self, name, status="completed", text="hotovo", at=None, index=-1):
        run, moment = self.threads[name]["runs"][index], at or time.time()
        if text and run["startedAt"]:
            self.add(name, "assistant_message", text, moment=moment, runId=run["runId"])
        run.update(status=status, completedAt=iso(moment))


def got(name, status=None):
    return [data for _, data in list(received) if data.get("threadId") == name and status in (None, data["status"])]


def told(name):
    return [bot for bot, data in list(received) if data.get("threadId") == name]


def alerts():
    return [data["lastMessage"] for bot, data in list(received) if data.get("t3Status") == "notify-bot-alert"]


def wait(condition, what, limit=90):
    deadline = time.time() + limit
    while time.time() < deadline:
        if condition():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out: {what}")


def write_key(bot):
    folder = os.path.join(ROOT, "vault", f"agent-{BOTS[bot]}")
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "WEBHOOK_SECRET_" + BOTS[bot].replace("-", "").upper()), "w") as handle:
        handle.write(keys[bot])


def switch(name, on):
    path = os.path.join(ROOT, "hosts", name, "off")
    os.remove(path) if on else open(path, "w").close()


def passed(text):
    print(f"ok  {text}", flush=True)


def threads_and_keys(hub, one, two):
    for machine in machines.values():
        machine.thread(f"plain-{machine.name}")
        machine.thread(f"mine-{machine.name}", author=None, by="user")
        machine.thread(f"child-{machine.name}", author=None, parent=f"plain-{machine.name}")
        machine.thread(f"ci-{machine.name}")
    time.sleep(1)
    for machine in machines.values():
        for kind in ("plain", "mine", "child"):
            machine.end(f"{kind}-{machine.name}")
        machine.threads[f"ci-{machine.name}"]["pendingBackgroundTasks"] = [{"kind": "monitor", "awaited": True}]
        machine.end(f"ci-{machine.name}", text="čekám na CI")
    wait(lambda: all(got(f"plain-{name}") for name in machines), "plain done")
    time.sleep(3)
    for name in machines:
        assert [data["machWroteLast"] for data in got(f"plain-{name}")] == [False]
        assert not got(f"mine-{name}") and not got(f"child-{name}") and not got(f"ci-{name}")
    for machine in machines.values():
        machine.threads[f"ci-{machine.name}"]["pendingBackgroundTasks"] = []
        machine.run(f"ci-{machine.name}")
        machine.end(f"ci-{machine.name}", text="CI prošlo")
    wait(lambda: all(got(f"ci-{name}") for name in machines), "after CI")
    assert all([data["lastMessage"] for data in got(f"ci-{name}")] == ["CI prošlo"] for name in machines)
    passed("bot's thread is reported once; a person's thread, child thread and waiting for CI are not")

    refused.clear()
    keys["Garden PM"] = "key-new"
    write_key("Garden PM")
    for machine in machines.values():
        machine.end(machine.thread(f"rotated-{machine.name}"))
    wait(lambda: all(got(f"rotated-{name}") for name in machines), "after key change")
    assert not refused
    passed("changed key works on all three machines at once, without a single 401")

    switch("spoke2", False)
    two.stop()
    two.thread("weekend")
    state = json.load(open(two.path("state.json")))
    state["lastTick"] = time.time() - 3 * 86400
    two.write(".local/state/notify-bot/state.json", json.dumps(state))
    two.threads["weekend"].update(createdAt=iso(time.time() - 2.9 * 86400))
    two.end("weekend", at=time.time() - 2.8 * 86400)
    keys["Garden PM"] = "key-newer"
    write_key("Garden PM")
    time.sleep(4)
    assert not alerts(), alerts()
    switch("spoke2", True)
    two.start()
    wait(lambda: got("weekend"), "machine back after three days")
    assert not refused
    passed("machine off for 3 days, key changed meanwhile: report arrives after start, no alert about the off machine")


def restart_and_mach(hub, one, two):
    one.thread("restart")
    one.thread("finished")
    one.run("finished", "ještě tohle", status="queued")
    one.thread("dies")
    time.sleep(1)
    one.stop_t3()
    one.end("restart", "cancelled", text=None)
    one.end("finished", text="celé hotovo", index=0)
    one.end("finished", "cancelled")
    one.end("dies", "cancelled", text=None)
    time.sleep(1)
    one.start_t3()
    time.sleep(1.2)
    one.run("restart")
    time.sleep(1.5)
    one.end("restart", text="po restartu hotovo")
    wait(lambda: got("restart") and got("finished") and got("dies"), "after T3 restart")
    time.sleep(2.5)
    assert [(d["status"], d["lastMessage"]) for d in got("restart")] == [("done", "po restartu hotovo")]
    assert [(d["status"], d["lastMessage"]) for d in got("finished")] == [("done", "celé hotovo")]
    assert [d["status"] for d in got("dies")] == ["error"]
    passed("T3 restart: continued thread is one done, finished thread is done, only the really dead one is error")

    hub.end(hub.thread("person"))
    wait(lambda: got("person"), "first end")
    for text in ("a ještě", "a tohle"):
        hub.run("person", text, by="user")
        time.sleep(0.5)
        hub.end("person", text=f"odpověď na {text}")
        time.sleep(0.7)
    wait(lambda: len(got("person")) == 2, "end after a person")
    hub.run("person", "Spustil: Garden PM\npokračuj")
    hub.end("person", text="další")
    wait(lambda: len(got("person")) == 3, "end after the bot")
    time.sleep(2.5)
    assert [(d["machWroteLast"], d["lastMessage"]) for d in got("person")] == [
        (False, "hotovo"), (True, "odpověď na a tohle"), (False, "další")]
    passed("a person writes in the thread: one report after a person is quiet, marked machWroteLast")

    one.thread("double")
    one.end("double", text="první")
    one.run("double", "Spustil: Garden PM\nzměna")
    time.sleep(1)
    one.end("double", text="druhý")
    wait(lambda: got("double"), "double")
    time.sleep(1)
    assert [d["lastMessage"] for d in got("double")] == ["druhý"]
    passed("next message sent right after the end: one done instead of two")


def handovers(hub, one, two):
    old, new = "Garden PM", "Žížala Cofounder"

    hub.end(hub.thread("passed on"))
    wait(lambda: told("passed on") == [old], "end of the first bot")
    hub.run("passed on", f"Spustil: {new}\npřebírám")
    hub.end("passed on")
    hub.thread("while running")
    time.sleep(1)
    hub.write_message("while running", f"Spustil: {new}\npřebírám za běhu")
    hub.end("while running")
    wait(lambda: told("passed on") == [old, new] and told("while running") == [new], "ends after the handover")
    hub.run("passed on", "ještě drobnost")
    hub.end("passed on")
    wait(lambda: told("passed on") == [old, new, new], "message without the line changes nothing")
    passed("handover to another bot: the very next end goes to the new bot, also in the middle of a run")

    one.end(one.thread("by person", author=None, by="user"))
    one.end(one.thread("by person, typo", author="Nikdo", by="user"))
    one.end(one.thread("by person for a bot", author=new, by="user"))
    wait(lambda: told("by person for a bot") == [new], "a person starts a thread for a bot")
    time.sleep(1)
    assert not told("by person") and not told("by person, typo")
    one.run("by person", f"Spustil: {old}\npřebírám")
    one.end("by person")
    wait(lambda: told("by person") == [old], "bot takes over a person's thread")
    one.run("by person", f"Spustil: {new}", by="user")
    one.end("by person")
    wait(lambda: told("by person") == [old, new], "a person hands their thread over")
    one.run("by person", "a ještě tohle", by="user")
    one.end("by person")
    wait(lambda: told("by person") == [old, new, new], "a person writes after the handover")
    assert [data["machWroteLast"] for data in got("by person")] == [False, False, True]
    passed("a person's thread: silent until a bot or a person writes the line; the handover itself is not 'a person wrote last'")

    two.thread("asks", by="user", author=None)
    two.write_message("asks", f"spustil: {new} ať to dodělá", by="user")
    two.threads["asks"]["pendingRequestCount"] = 1
    two.add("asks", "user_input_request", '{"questions": ["A, nebo B?"]}', status="waiting")
    wait(lambda: got("asks", "waiting"), "question after a person's handover")
    assert told("asks") == [new]
    passed("question in a thread a person has just handed over reaches the new bot")

    sample = f"Spustil: {new}\n\nProblém: něco"
    others = {
        "typo": ("Spustil: Gardn PM\noprav to", "agent", "bot"), "typo by a person": ("Spustil: Žížalka", "user", "bot"),
        "empty": ("Spustil:\noprav to", "agent", "bot"), "quote": (f"> Spustil: {new}\n\nco to je?", "agent", "bot"),
        "sample": (f"Prompt má vypadat takhle:\n\n{sample}", "agent", "bot"), "fenced": (f"```\n{sample}\n```", "agent", "bot"),
        "other thread": (sample, "agent", "thread"), "thread on another machine": (sample, "agent", "linked"),
    }
    for name, (text, by, sender) in others.items():
        two.thread(name)
        two.write_message(name, text, by, sender)
        two.end(name)
    two.thread("answer")
    two.end("answer", text=sample)
    two.run("answer", "díky")
    two.end("answer", text=sample)
    two.thread("fork", author=None, by="user")
    two.threads["fork"]["items"].insert(0, {**two.threads["typo"]["items"][0], "position": -3})
    two.end("fork")
    wait(lambda: all(told(name) for name in others) and told("answer"), "nothing lost")
    time.sleep(2.5)
    assert all(told(name) == [old] for name in others), {name: told(name) for name in others}
    assert set(told("answer")) == {old} and not told("fork")
    passed("typo, quote, sample prompt, agent's answer, other threads and a fork do not change the bot and lose nothing")

    hub.thread("parent")
    hub.thread("child", author=None, parent="parent")
    hub.thread("own child", author=old, parent="parent")
    time.sleep(1)
    hub.write_message("parent", f"Spustil: {new}\npřebírám")
    hub.threads["child"]["pendingRequestCount"] = 1
    hub.add("child", "user_input_request", '{"questions": ["Smím?"]}', status="waiting")
    wait(lambda: told("child") == [new], "question of a child")
    hub.threads["child"]["pendingRequestCount"] = 0
    hub.end("child")
    hub.end("own child")
    wait(lambda: told("own child") == [old], "child with its own line")
    time.sleep(1)
    assert told("child") == [new] and got("child")[0]["status"] == "waiting"
    passed("child thread: its end belongs to the parent, its question goes to the bot that owns the parent now")

    one.thread("long")
    for number in range(450):
        one.add("long", "assistant_message", f"zpráva {number}", runId="long:1")
    one.end("long")
    wait(lambda: told("long") == [old], "first end of a long thread")
    time.sleep(1)
    one.calls.clear()
    one.run("long", "a ještě")
    time.sleep(1)
    one.end("long")
    wait(lambda: told("long") == [old, old], "second end of a long thread")
    time.sleep(1)
    reads = one.calls.count("t3_thread_read")
    assert reads <= 4, reads
    one.calls.clear()
    time.sleep(1.5)
    assert not one.calls.count("t3_thread_read") and one.calls
    passed(f"thread with 450 messages: the bot is found, next run costs {reads} reads, a quiet thread none")

    before = len(received)
    for machine in machines.values():
        machine.stop()
        machine.start()
    time.sleep(3)
    assert len(received) == before, received[before:]
    passed("restart sends nothing again")


def outages(hub, one, two):
    for case, failure in enumerate(("Garden PM", ("Garden PM", 401))):
        received.clear()
        down.add(failure)
        one.end(one.thread(f"broken1-{case}"))
        hub.end(hub.thread(f"broken2-{case}"))
        for number in range(9):
            two.end(two.thread(f"other-{case}-{number}", author="Žížala Cofounder"))
            time.sleep(0.8)
        assert len(alerts()) == 1 and "Garden PM" in alerts()[0], alerts()
        one.stop()
        one.start()
        down.clear()
        wait(lambda: got(f"broken1-{case}") and got(f"broken2-{case}"), "delivered after the outage")
        time.sleep(1)
        assert len(alerts()) == 1 and len(got(f"broken1-{case}")) == len(got(f"broken2-{case}")) == 1
        wait(lambda: all(got(f"other-{case}-{number}") for number in range(9)), "other bots' reports")
    passed("one bot's webhook refuses or is down: one alert to Alarm Bot, other bots go on, reports arrive afterwards")

    received.clear()
    down.add("all")
    one.end(one.thread("outage"))
    time.sleep(5)
    woken = hub.command("wake")
    assert json.loads(woken.splitlines()[-1]) == {"wakeAgent": True} and "neodpovídají" in woken, woken
    assert json.loads(hub.command("wake").splitlines()[-1]) == {"wakeAgent": False}
    down.clear()
    wait(lambda: got("outage"), "delivered after total outage")
    time.sleep(1.5)
    assert not alerts(), alerts()
    passed("all webhooks down: Alarm Bot gets it once through the check script, not again later")


def watchers(hub, one, two):
    one.stop()
    one.install("python" if TESTED == "blood" else "blood")
    one.start()
    wait(alerts, "version alert")
    time.sleep(3)
    assert len(alerts()) == 1 and "spoke1 běží jiná verze" in alerts()[0], alerts()
    one.stop()
    one.install(TESTED)
    one.start()
    passed("different version: one alert")

    received.clear()
    for machine in (two, hub):
        machine.stop()
        beat = json.load(open(machine.path("heartbeat.json")))
        beat["at"] -= 1000
        machine.write(".local/state/notify-bot/heartbeat.json", json.dumps(beat))
        wait(lambda: any(f"{machine.name} stojí" in text for text in alerts()), f"{machine.name} stopped")
        time.sleep(3)
        assert sum(f"{machine.name} stojí" in text for text in alerts()) == 1, alerts()
        machine.start()
        time.sleep(2)
    passed("stopped watcher: one alert, also when it is the one on the hub")


def nothing_leaked(*_):
    for machine in machines.values():
        text = machine.log()
        assert not any(crash in text for crash in ("Traceback", "blood trap", "blood failure")), text[-3000:]
    for folder, _, files in os.walk(os.path.join(ROOT, "hosts")):
        for name in files:
            with open(os.path.join(folder, name), errors="replace") as handle:
                assert "key-" not in handle.read(), os.path.join(folder, name)
    passed("no crash, no key in any log, state or config of the machines")


def swap(hub, one, two):
    every = list(machines.values())
    first, second = ("python", "blood") if TESTED == "blood" else ("blood", "python")

    def replace(version):
        for machine in every:
            machine.stop()
            machine.install(version)
            machine.start()

    replace(first)
    for machine in every:
        machine.end(machine.thread(f"before-{machine.name}"))
        machine.thread(f"question-{machine.name}")
        machine.threads[f"question-{machine.name}"]["pendingRequestCount"] = 1
        machine.add(f"question-{machine.name}", "user_input_request",
                    '{"questions": [{"b": 1, "a": "Žluťoučký \\"kůň\\"\\n\\u0001\\ud83d\\ude00", "c": [1.5, null, true]}]}', status="waiting")
        machine.thread(f"runs-{machine.name}")
    wait(lambda: all(got(f"before-{m.name}") and got(f"question-{m.name}") for m in every), "reports of the first version")
    down.add("all")
    for machine in every:
        machine.end(machine.thread(f"queued-{machine.name}"))
    wait(lambda: all(json.load(open(m.path("state.json"))).get("outbox") for m in every), "a queue on every machine")
    for version in (second, first, second):
        replace(version)
        time.sleep(1.5)
        assert all(json.load(open(m.path("state.json"))).get("outbox") for m in every), f"{version} lost the queue"
    down.clear()
    wait(lambda: all(got(f"queued-{m.name}") for m in every), "the queue after the swap")
    for machine in every:
        machine.add(f"question-{machine.name}", "assistant_message", "same question, one more item")
        machine.write_message(f"runs-{machine.name}", "Spustil: Žížala Cofounder\npřebírám")
        machine.end(f"runs-{machine.name}")
    wait(lambda: all(told(f"runs-{m.name}") == ["Žížala Cofounder"] for m in every), "run that ended after the swap")
    time.sleep(2)
    for machine in every:
        counts = [len(got(f"{kind}-{machine.name}")) for kind in ("before", "question", "queued", "runs")]
        assert counts == [1, 1, 1, 1], (machine.name, counts)
    passed("swapping the versions there and back: the queue survives, nothing is lost or sent twice")

    for running, other in ((second, first), (first, second)):
        starts = hub.log().count("started on")
        replace(running)
        wait(lambda: hub.log().count("started on") > starts, "the first service")
        hub.install(other)
        refused_start = subprocess.run(["/usr/bin/python3", "-I", hub.script, "run"], env=hub.env(), capture_output=True, text=True, timeout=90)
        assert refused_start.returncode == 1 and "already uses" in refused_start.stderr, refused_start
    passed("a second service refuses to start, whichever version runs")


def captain_command(hub, one, two):
    hub.thread("on-the-hub")
    two.thread("on-a-spoke")
    hub.thread("by-a-person", by="user", author=None)
    one.thread("refused")
    assert "on-the-hub is a captain now on hub" in hub.command("captain", "on-the-hub")
    assert "on-a-spoke is a captain now on spoke2" in hub.command("captain", "on-a-spoke")
    assert "already is a captain" in hub.command("captain", "on-the-hub") and "already is a captain" in hub.command("captain", "on-a-spoke")
    assert [(command["type"], command["threadId"], command["captain"]) for command in hub.commands + two.commands] == [
        ("thread.captain.set", "on-the-hub", True), ("thread.captain.set", "on-a-spoke", True)]
    passed("captain: works from the hub for a thread on any machine, a finished captain is not an error")

    def refusal(machine, *arguments):
        done = machine.attempt("captain", *arguments)
        assert done.returncode not in (0, 2) and not done.stdout, done
        return done.stderr

    assert "a person started the thread" in refusal(hub, "by-a-person")
    for mode, reason in (("refuses", "A subagent cannot be a captain."), ("no access", "HTTP 404"), ("changed", "protocol"), ("lies", "protocol")):
        one.mode = mode
        text = refusal(hub, "refused")
        assert text.startswith("spoke1: ") and reason in text and "operate" not in text and "ticket" not in text, text
    one.mode = "works"
    one.write(".t3/userdata/settings.json", '{"captainsEnabled": false}')
    assert "captains are off" in refusal(hub, "refused")
    assert not one.threads["refused"].get("captain")
    assert "the thread was not found" in refusal(hub, "unknown") and "run this on hub" in refusal(one, "on-a-spoke")
    assert "is not a thread ID" in refusal(hub, "x'; touch y")
    switch("spoke2", False)
    assert "spoke2 cannot be reached" in refusal(hub, "on-a-spoke")
    switch("spoke2", True)
    for machine, count in ((hub, 1), (one, 4), (two, 1)):
        with open(os.path.join(machine.home, "t3-calls")) as handle:
            calls = [line.split() for line in handle if "operate" in line]
        assert [call[2] for call in calls] == ["issue", "revoke"] * count and all("2m" in call for call in calls[::2]), calls
    passed("captain: clear refusals with a non-zero exit code, the permission is revoked every time")


def captain_reports(hub, one, two):
    old, new = "Garden PM", "Žížala Cofounder"
    hub.captain("captain")
    hub.thread("taken", author=new)
    hub.thread("delegated", author=None, parent="captain")
    time.sleep(1)
    hub.take_over("taken", "captain")
    hub.waits_for("captain", "taken", "delegated")
    hub.says("captain", "Oba běží.")
    hub.end("captain", text="průběžně")
    hub.run("captain", "jak to jde?")
    hub.says("captain", "Dobře.")
    hub.end("captain", text="pořád průběžně")
    time.sleep(3)
    hub.end("taken")
    hub.waits_for("captain", "delegated")
    hub.run("captain")
    hub.says("captain", "První je hotový.")
    hub.end("captain", text="zbývá jeden")
    time.sleep(3)
    assert not any(told(name) for name in ("captain", "taken", "delegated")), received
    hub.end("delegated")
    hub.waits_for("captain")
    time.sleep(1)
    hub.run("captain")
    hub.says("captain", "Vše hotovo.")
    hub.end("captain", text="konec")
    wait(lambda: told("captain"), "end of all work")
    time.sleep(3)
    assert told("captain") == [old] and [(d["status"], d["lastMessage"]) for d in got("captain")] == [("done", "konec")]
    assert not told("taken") and not told("delegated")
    passed("captain: its messages and runs wake nobody while its threads work, one done after all of it, its threads are silent")

    hub.thread("worker", author=None, parent="captain")
    hub.run("captain", "ještě tohle")
    hub.waits_for("captain", "worker")
    hub.asks("captain", "Můžu nasadit?")
    wait(lambda: got("captain", "waiting"), "question while a thread works")
    for number in range(20):
        hub.add("captain", "dynamic_tool", "výstup " * 600)
    hub.end("captain", text="čekám")
    hub.end("worker")
    hub.waits_for("captain")
    hub.run("captain")
    hub.end("captain", text="čekám na odpověď")
    time.sleep(4)
    assert [(d["status"], d["lastMessage"]) for d in got("captain")] == [("done", "konec"), ("waiting", "Můžu nasadit?")], got("captain")
    hub.calls.clear()
    time.sleep(1.5)
    assert set(hub.calls) == {"t3_thread_list"}, hub.calls
    hub.answered("captain")
    hub.run("captain", "ano")
    hub.end("captain", text="nasazeno")
    wait(lambda: len(got("captain", "done")) == 2, "end after the answer")
    time.sleep(1)
    assert len(got("captain")) == 3 and got("captain")[-1]["lastMessage"] == "nasazeno"

    hub.captain("talks")
    hub.asks("talks", "První?")
    wait(lambda: len(got("talks")) == 1, "first question")
    hub.asks("talks", "Druhá?")
    wait(lambda: len(got("talks")) == 2, "second question while the first is open")
    hub.end("talks", text="čekám")
    time.sleep(3)
    hub.run("talks", "Spustil: Garden PM\nano, obojí")
    for number in range(130):
        hub.add("talks", "assistant_message", f"krok {number}", runId="talks:2")
    hub.end("talks", text="obojí hotovo")
    wait(lambda: got("talks", "done"), "answer written as a message, T3 leaves the questions open")
    hub.run("talks", "a ještě")
    hub.asks("talks", "První?")
    wait(lambda: len(got("talks", "waiting")) == 3, "the same question again")
    hub.end("talks", text="čekám")
    hub.answer_card("talks", "ano")
    hub.asks("talks", "Čtvrtá?")
    wait(lambda: len(got("talks", "waiting")) == 4, "question after an answered card")
    hub.end("talks", text="čekám")
    hub.answer_card("talks", "ano")
    hub.end("talks", text="úplně vše")
    wait(lambda: len(got("talks", "done")) == 2, "end after an answered card")
    time.sleep(3)
    assert [(d["status"], d["lastMessage"], d["machWroteLast"]) for d in got("talks")] == [
        ("waiting", "První?", False), ("waiting", "Druhá?", False), ("done", "obojí hotovo", False),
        ("waiting", "První?", False), ("waiting", "Čtvrtá?", False), ("done", "úplně vše", False)], got("talks")
    passed("captain: more questions, each once, answered by a message or on the card, never lose the end")

    down.add("Garden PM")
    hub.captain("quick")
    hub.asks("quick", "Smím?")
    time.sleep(1)
    for number in range(20):
        hub.add("quick", "dynamic_tool", "výstup " * 600)
    hub.end("quick", text="čekám")
    time.sleep(2)
    down.clear()
    wait(lambda: got("quick"), "question after an outage")
    hub.write_message("quick", "ano, a pokračuj")
    time.sleep(3)
    assert [(d["status"], d["lastMessage"]) for d in got("quick")] == [("waiting", "Smím?"), ("done", "čekám")], got("quick")
    passed("captain: a question is not lost when the webhook is down and the captain works on")

    down.add("Garden PM")
    hub.captain("late")
    hub.asks("late", "Smím?")
    time.sleep(1)
    hub.run("late", "ano")
    hub.end("late", index=0, text=None)
    hub.end("late", text="hotovo i tak")
    time.sleep(2)
    down.clear()
    wait(lambda: got("late", "done"), "end after an outage")
    hub.says("late", "Ještě dodám detaily.")
    time.sleep(3)
    assert [d["status"] for d in got("late")] == ["done"], got("late")
    passed("captain: a question answered by a message is not reported afterwards")

    hub.captain("needs approval")
    hub.asks("needs approval", "Spustit deploy?", kind="approval_request")
    wait(lambda: got("needs approval"), "approval a captain needs")
    hub.answered("needs approval")
    hub.end("needs approval")
    wait(lambda: got("needs approval", "done"), "end after the approval")
    assert [(d["status"], d["lastMessage"]) for d in got("needs approval")] == [("waiting", "Spustit deploy?"), ("done", "hotovo")]
    passed("captain: a request for approval is reported like a question")

    hub.end(hub.run("captain", "a dál"), "failed", text=None)
    wait(lambda: got("captain", "error"), "failed captain")
    passed("captain: question at once and once, no done while it is open, then one done; its own failure is reported")

    hub.threads["captain"]["settled"] = True
    time.sleep(4)
    hub.run("captain", "nová práce")
    hub.asks("captain", "Jak dál?")
    hub.threads["captain"]["settled"] = False
    wait(lambda: len(got("captain", "waiting")) == 2, "question of a captain that was settled")
    passed("captain: a settled one comes back with a question and the question is reported")

    hub.captain("captain of a person", author=None, by="user")
    hub.thread("taken by a person", author=new)
    hub.take_over("taken by a person", "captain of a person")
    hub.asks("captain of a person", "Co teď?")
    hub.asks("taken by a person", "Smím?", kind="approval_request")
    time.sleep(1)
    for name in ("captain of a person", "taken by a person"):
        hub.answered(name)
        hub.end(name)
    time.sleep(3)
    assert not told("captain of a person") and not told("taken by a person")
    passed("captain of a person: neither it nor its threads tell any bot")


def captains_elsewhere(hub, one, two):
    old, new = "Garden PM", "Žížala Cofounder"
    hub.captain("captain")
    hub.thread("parent")
    one.thread("taken", author=new)
    one.thread("delegated", author=new)
    one.thread("delegated by a thread", author=new)
    one.threads["delegated"]["delegatedFrom"] = {"environmentId": "hub", "threadId": "captain", "title": "captain"}
    one.threads["delegated by a thread"]["delegatedFrom"] = {"environmentId": "hub", "threadId": "parent", "title": "parent"}
    one.store("delegated")
    one.store("delegated by a thread")
    for number in range(150):
        hub.add("captain", "reasoning", f"krok {number}")
    time.sleep(1)
    one.take_over("taken", "captain", hub)
    one.asks("taken", "A, nebo B?")
    time.sleep(1.5)
    one.answered("taken")
    for name in ("taken", "delegated", "delegated by a thread"):
        one.end(name)
    wait(lambda: told("delegated by a thread") == [new], "thread without a captain")
    time.sleep(3)
    assert not told("taken") and not told("delegated"), received
    one.run("taken", "Spustil: Žížala Cofounder\noprav ještě tohle")
    one.end("taken", text="opraveno")
    wait(lambda: told("taken") == [old], "a run its captain does not hear about")
    one.run("taken", "od kapitána", sender="linked")
    one.end("taken")
    time.sleep(3)
    assert told("taken") == [old]
    passed("captain on another machine: its threads are silent, only what T3 does not tell it goes to its bot")

    for name, problem in (("off", '{"code":"orchestration_error"}'), ("unlinked", '{"code":"invalid_request"}')):
        two.thread(name, author=new)
        two.threads[name]["delegatedFrom"] = {"environmentId": name, "threadId": "captain", "title": "captain"}
        two.store(name)
        two.unreachable[name] = problem
    time.sleep(1)
    two.end("off")
    two.end("unlinked")
    wait(lambda: told("unlinked") == [new], "thread from a machine that is not linked any more")
    two.calls.clear()
    time.sleep(2)
    assert not told("off") and set(two.calls) == {"t3_thread_list"}, (told("off"), two.calls)
    passed("machine of a possible captain is off: nobody is told before it is clear whose the thread is")

    two.stop()
    two.untype_sqlite()
    two.start()
    two.captain("asks there")
    two.asks("asks there", "Kam s tím?")
    two.end("asks there", text="čekám")
    two.thread("delegated there", author=new)
    two.threads["delegated there"]["delegatedFrom"] = {"environmentId": "hub", "threadId": "captain", "title": "captain"}
    two.store("delegated there")
    two.end("delegated there")
    wait(lambda: got("asks there"), "question read by another sqlite3")
    time.sleep(3)
    assert [(d["status"], d["lastMessage"]) for d in got("asks there")] == [("waiting", "Kam s tím?")], got("asks there")
    assert not told("delegated there") and "its captain gets the result" in two.log(), received
    two.answered("asks there")
    wait(lambda: got("asks there", "done"), "end after the answer")
    passed("sqlite3 that forgets what is JSON: questions and captains on other machines are still read")

    two.stop()
    two.configure({**two.settings, "NOTIFY_STUCK_MINUTES": "0.1"})
    two.start()
    for name in ("captain 2", "captain 3"):
        two.captain(name)
    for name, captain in (("busy", "captain 2"), ("asks", "captain 3"), ("approval", "captain 2")):
        two.thread(name, author=new)
        two.take_over(name, captain)
    two.thread("nested", author=None, parent="busy")
    two.waits_for("captain 2", "busy", "approval")
    two.waits_for("captain 3", "asks")
    two.end("captain 2")
    two.end("captain 3")
    two.asks("asks", "Kterou barvu?")
    two.asks("approval", "rm -rf build", kind="approval_request")
    wait(lambda: told("approval") == [old], "approval, T3 does not tell a captain")
    wait(lambda: "its captain was asked" in two.log(), "question left to the captain")
    wait(lambda: told("asks") and told("busy") and told("nested"), "a stuck thread and a question nobody answers")
    two.calls.clear()
    time.sleep(4)
    assert set(two.calls) == {"t3_thread_list"}, two.calls
    for name, status in (("asks", "waiting"), ("busy", "stuck"), ("nested", "stuck"), ("approval", "waiting")):
        assert [(told(name), d["status"]) for d in got(name)] == [([old], status)], (name, got(name))
    assert not told("captain 2") and not told("captain 3")
    passed("stuck thread, approval and a question left without an answer go to the bot of the captain, a waiting captain is not stuck")

    one.captain("asks before the update")
    one.asks("asks before the update", "Stará otázka?")
    wait(lambda: got("asks before the update"), "question before the update")
    before = len(received)
    for version in ("python", "blood"):
        one.stop()
        if version == "python":
            one.thread("old", author=new)
            one.take_over("old", "captain", hub)
            one.says("old", "stará zpráva")
        one.install(version)
        one.start()
        time.sleep(2)
        if version == "python":
            one.end("old")
            wait(lambda: told("old") == [new], "the older version reports it")
    time.sleep(3)
    assert [data["threadId"] for _, data in received[before:] if data["threadId"] != "notify-bot"] == ["old"], received[before:]
    one.asks("asks before the update", "Nová otázka?")
    wait(lambda: [d["lastMessage"] for d in got("asks before the update")] == ["Stará otázka?", "Nová otázka?"], "question after the update")
    passed("after an update from the older version nothing old is sent, a new question is")


PARTS = [threads_and_keys, restart_and_mach, handovers, outages, watchers, swap]
if TESTED == "blood":
    PARTS += [captain_command, captain_reports, captains_elsewhere]


def main(part):
    os.makedirs(os.path.join(ROOT, "bin"))
    fake = os.path.join(ROOT, "bin", "ssh")
    with open(fake, "w") as handle:
        handle.write('#!/bin/sh\nwhile [ "$1" = -o ]; do shift 2; done\nhome="$FAKE_HOSTS/$1"\n[ -e "$home/off" ] && exit 255\n'
                     'cd "$home" && HOME="$home" exec sh -c "$2"\n')
    os.chmod(fake, 0o755)
    hook = ThreadingHTTPServer(("127.0.0.1", 0), Webhook)
    threading.Thread(target=hook.serve_forever, daemon=True).start()
    for bot in BOTS:
        write_key(bot)
    for name in [HUB, *SPOKES]:
        machines[name] = Machine(name)
    machines[HUB].write(".config/notify-bot/bots.json", json.dumps({
        bot: {"url": f"http://127.0.0.1:{hook.server_port}/{index}", "routine": routine} for index, (bot, routine) in enumerate(BOTS.items())}))
    try:
        for machine in machines.values():
            machine.start()
        for machine in machines.values():
            wait(lambda: os.path.exists(machine.path("state.json")), "first round")
        part(*machines.values())
        for machine in machines.values():
            machine.stop()
        nothing_leaked()
        shutil.rmtree(ROOT)
    except BaseException:
        for machine in machines.values():
            print(f"--- {machine.name}\n{machine.log()[-1800:]}")
        print("received:", json.dumps(received[-12:], ensure_ascii=False)[:3000], "\nkept:", ROOT)
        raise
    finally:
        for machine in machines.values():
            if machine.process.poll() is None:
                machine.process.kill()


if len(sys.argv) > 2:
    main(PARTS[int(sys.argv[2])])
else:
    running = [subprocess.Popen([sys.executable, os.path.abspath(__file__), TESTED, str(number)]) for number in range(len(PARTS))]
    failed = [PARTS[number].__name__ for number, process in enumerate(running) if process.wait()]
    sys.exit(f"FAILED: {', '.join(failed)}" if failed else print("all scenarios passed"))
