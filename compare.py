"""Runs the Python and the Blood version side by side over the real T3 Code of this machine and compares what they decide.

Reads only: both get their own state, invented keys and a fake webhook, so no bot hears anything.
Everything of the last year is judged again and every running thread counts as stuck.
Only the Blood version knows captains, so they, their threads and threads from other machines are listed apart.

Usage: python3 compare.py [--titles]
"""
import contextlib, json, os, platform, re, signal, sqlite3, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
COMMANDS = {
    "python": ["/usr/bin/python3", "-I", os.path.join(HERE, "python/notify-bot.py")],
    "blood": [os.path.join(HERE, f"build/notify-bot-{platform.system()}-{platform.machine()}")],
}
REAL = os.path.expanduser("~/.local/state/notify-bot/state.json")
REAL_ENV = os.path.expanduser("~/.config/notify-bot/env")


def private(path, text):
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
        handle.write(text)


def t3_settings():
    with open(REAL_ENV) as handle:
        return "".join(line for line in handle if line.startswith(("T3_BIN=", "T3_HOME=")))


def around_captains():
    home = next((line.split("=", 1)[1].strip() for line in t3_settings().splitlines() if line.startswith("T3_HOME=")), "~/.t3")
    path = os.path.join(os.path.expanduser(home), "userdata/statev2.sqlite")
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as database:
        rows = database.execute("""
            WITH RECURSIVE known(id) AS (
                SELECT thread_id FROM orchestration_v2_projection_threads
                WHERE json_extract(payload_json, '$.captain') IS NOT NULL OR json_extract(payload_json, '$.delegatedFrom') IS NOT NULL
                UNION
                SELECT thread_id FROM orchestration_v2_projection_threads JOIN known ON json_extract(payload_json, '$.lineage.parentThreadId') = id
            ) SELECT id FROM known""")
        return {row[0] for row in rows}


class Side:
    def __init__(self, name, bots):
        self.name, self.received, self.home = name, [], tempfile.mkdtemp(prefix=f"notify-bot-{name}-")
        side = self

        class Webhook(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                side.received.append(json.loads(self.rfile.read(int(self.headers["content-length"])))["data"])
                self.send_response(200)
                self.send_header("content-length", "0")
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Webhook)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        os.makedirs(os.path.join(self.home, "vault/one"))
        private(os.path.join(self.home, "vault/one/WEBHOOK_SECRET_X"), "invented")
        private(os.path.join(self.home, "bots.json"), json.dumps(
            {bot: {"url": f"http://127.0.0.1:{self.server.server_port}/", "routine": "x"} for bot in bots}))
        private(os.path.join(self.home, "env"), "".join(f"{key}={value}\n" for key, value in {
            "NOTIFY_MACHINE": "compare", "NOTIFY_STATE_DIR": self.home, "NOTIFY_VAULT": os.path.join(self.home, "vault"),
            "NOTIFY_QUIET_SECONDS": 0, "NOTIFY_STUCK_MINUTES": 0, "NOTIFY_POLL_SECONDS": 600,
        }.items()) + t3_settings())
        private(os.path.join(self.home, "state.json"), json.dumps({"lastTick": time.time() - 365 * 86400, "threads": {}, "outbox": []}))
        self.log = open(os.path.join(self.home, "log"), "w")

    def start(self):
        self.process = subprocess.Popen([*COMMANDS[self.name], "run"], stdout=self.log, stderr=self.log,
                                        env={**os.environ, "NOTIFY_BOT_ENV": os.path.join(self.home, "env")})

    def state(self):
        with open(os.path.join(self.home, "state.json")) as handle:
            return json.load(handle)

    def finished(self):
        return self.process.poll() is not None or (self.state()["threads"] and not self.state()["outbox"])

    def result(self):
        self.process.send_signal(signal.SIGTERM)
        self.process.wait(60)
        self.server.shutdown()
        reports = {}
        for body in self.received:
            if body["status"] in ("stuck", "waiting"):
                body.pop("eventId")
            reports[f"{body['threadId']} {body['status']}"] = body
        with open(os.path.join(self.home, "log")) as handle:
            silent = sorted(re.sub(r"^\S+ \S+ ", "", line).strip() for line in handle if " not sent " in line)
        entries = {thread: {key: entry.get(key) for key in ("through", "throughRun", "asked", "busyEnds", "looked", "anchor")}
                   for thread, entry in self.state()["threads"].items()}
        return {"reports": reports, "not sent": silent, "state": entries}


def main():
    with open(REAL) as handle:
        bots = json.load(handle)["bots"]
    sides = [Side(name, bots) for name in COMMANDS]
    for side in sides:
        side.start()
    deadline = time.time() + 120
    while not all(side.finished() for side in sides) and time.time() < deadline:
        time.sleep(0.5)
    time.sleep(1)
    results = [side.result() for side in sides]
    apart = around_captains()
    reports = [{key for key in result["reports"] if key.split()[0] in apart} for result in results]
    for result in results:
        result["not sent"] = [line for line in result["not sent"] if not apart & set(line.split())]
        for part in ("reports", "state"):
            result[part] = {key: value for key, value in result[part].items() if key.split()[0] not in apart}
    python, blood = results
    print(f"threads {len(python['state'])}, reports {len(python['reports'])}, decided not to send {len(python['not sent'])}")
    same = bool(python["state"])
    for part in python:
        if python[part] == blood[part]:
            print(f"same {part}")
            continue
        same = False
        print(f"DIFFERENT {part}")
        if isinstance(python[part], dict):
            for key in sorted(set(python[part]) | set(blood[part])):
                if python[part].get(key) != blood[part].get(key):
                    print(f"  {key[:60]}\n    python {python[part].get(key)}\n    blood  {blood[part].get(key)}")
        else:
            print("  python only:", *[line for line in python[part] if line not in blood[part]], sep="\n    ")
            print("  blood only:", *[line for line in blood[part] if line not in python[part]], sep="\n    ")
    print("around captains, only python reports:", *sorted(reports[0] - reports[1]), sep="\n    ")
    print("around captains, only blood reports:", *sorted(reports[1] - reports[0]), sep="\n    ")
    if "--titles" in sys.argv:
        for body in python["reports"].values():
            print(f"  {body['status']:8} {body['spustil']:20} {body['title'][:60]}")
    sys.exit(0 if same else 1)


main()
