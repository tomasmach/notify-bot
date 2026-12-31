"""Measures the Python and the Blood version on the same computer with the same data and writes results.json.

Both talk to a fake T3 Code server with 100 open threads of 60 messages each, 20 of them handed over later. The versions take turns.
CPU time is the work of the program itself with the helpers it starts, wall time also contains waiting for the server.

Usage: python3 benchmark/benchmark.py [seconds of the service measurement, default 300]
"""
import ctypes, json, os, platform, shutil, sqlite3, statistics, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BINARY = os.path.join(ROOT, f"build/notify-bot-{platform.system()}-{platform.machine()}")
SCRIPT = os.path.join(ROOT, "python/notify-bot.py")
COMMANDS = {"python": ["/usr/bin/python3", "-I", SCRIPT], "blood": [BINARY]}
LAUNCHER = "blood_through_launcher"
THREADS, MESSAGES, HANDED_OVER, ROUNDS, POLL = 100, 60, 20, 15, 15
WINDOW = 60


def make_threads():
    threads = {}
    for number in range(THREADS):
        name, stamp = f"thread-{number}", "2026-01-01T10:00:00.000Z"
        items = [{
            "type": "assistant_message" if place % 3 else "user_message", "createdBy": "agent",
            "creationSource": "provider" if place % 3 else "mcp", "sourceThreadId": name,
            "messageId": f"message:mcp:client%3A{name}:{place}" if place else f"mcp:launch:{name}",
            "position": place * 3, "updatedAt": stamp, "runId": f"{name}:1",
            "text": ("Spustil: Garden PM\n" if place == 0 or (place == 30 and number < HANDED_OVER) else "") + "Zalévání je hotové, zbývá ověřit čidlo vlhkosti. " * 20,
        } for place in range(MESSAGES)]
        threads[name] = {
            "thread": {
                "threadId": name, "projectId": "garden", "title": f"Záhon {number}", "createdBy": "agent", "creationSource": "mcp",
                "link": f"https://example.com/{name}", "createdAt": stamp, "updatedAt": stamp, "parentThreadId": None,
                "pendingBackgroundTasks": [], "status": "completed", "latestRunId": f"{name}:1", "itemCount": MESSAGES,
            },
            "recentRuns": [{"runId": f"{name}:1", "ordinal": 1, "status": "completed", "startedAt": stamp, "completedAt": stamp}],
            "items": items, "earlierPosition": None,
        }
    return threads


THREAD_DATA = make_threads()
LISTING = json.dumps({"result": {"structuredContent": {"threads": [value["thread"] for value in THREAD_DATA.values()]}}}).encode()
READS = {}
for key, value in THREAD_DATA.items():
    cut = [{**item, "text": item["text"][:200]} for item in value["items"]]
    READS[key] = json.dumps({"result": {"structuredContent": {**value, "items": cut}}}).encode()
calls = {}


class FakeT3(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        call = json.loads(self.rfile.read(int(self.headers["content-length"])))["params"]
        port = self.server.server_port
        calls.setdefault(port, []).append(call["name"])
        raw = LISTING if call["name"] == "t3_thread_list" else READS[call["arguments"]["threadId"]]
        self.send_response(200)
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class Side:
    def __init__(self, name):
        self.name, self.home = name, tempfile.mkdtemp(prefix=f"notify-bot-benchmark-{name}-")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeT3)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        for path in (".config/notify-bot", ".t3/userdata", ".local/state/notify-bot"):
            os.makedirs(os.path.join(self.home, path))
        with sqlite3.connect(os.path.join(self.home, ".t3/userdata/statev2.sqlite")) as database:
            database.execute("CREATE TABLE orchestration_v2_projection_messages (message_id TEXT PRIMARY KEY, payload_json TEXT)")
            database.executemany("INSERT INTO orchestration_v2_projection_messages VALUES (?, '{}')", (
                (item["messageId"],) for value in THREAD_DATA.values() for item in value["items"]))
        t3 = self.write("t3", '#!/bin/sh\necho \'{"token":"t","sessionId":"s","expiresAt":"2099-01-01T00:00:00Z"}\'\n', 0o700)
        self.write(".t3/userdata/server-runtime.json", json.dumps({"origin": f"http://127.0.0.1:{self.server.server_port}"}))
        self.write(".config/notify-bot/bots.json", json.dumps({"Garden PM": {"url": "https://example.com/", "routine": "x"}}))
        self.write(".config/notify-bot/env", f"NOTIFY_MACHINE=benchmark\nT3_BIN={t3}\nNOTIFY_POLL_SECONDS={POLL}\n")
        self.env = {"HOME": self.home, "PATH": "/usr/bin:/bin"}

    def write(self, path, text, mode=0o600):
        full = os.path.join(self.home, path)
        with open(full, "w") as handle:
            handle.write(text)
        os.chmod(full, mode)
        return full

    def install_launcher(self):
        """Bots and other machines start the binary through notify-bot.py, so Python starts first."""
        shutil.copy(BINARY, os.path.join(self.home, "notify-bot"))
        shutil.copy(os.path.join(ROOT, "notify-bot.py"), self.home)
        COMMANDS[LAUNCHER] = ["/usr/bin/python3", "-I", os.path.join(self.home, "notify-bot.py")]

    def once(self, *arguments):
        """Wall and CPU milliseconds of one command, checked output included."""
        started = time.perf_counter()
        process = subprocess.Popen([*COMMANDS[self.name], *arguments], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        output = process.stdout.read().decode()
        _, code, usage = os.wait4(process.pid, 0)
        wall = time.perf_counter() - started
        process.returncode = code
        assert code == 0, output
        return wall * 1000, (usage.ru_utime + usage.ru_stime) * 1000, output


class RusageInfo(ctypes.Structure):
    _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [(name, ctypes.c_uint64) for name in (
        "user_time", "system_time", "pkg_idle_wkups", "interrupt_wkups", "pageins", "wired_size", "resident_size", "phys_footprint",
        "start", "exit", "child_user_time", "child_system_time")]


class Timebase(ctypes.Structure):
    _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]


LIBC = ctypes.CDLL(None)


def usage_of(pid):
    """CPU milliseconds and memory megabytes of a running process (macOS counts CPU in ticks of its own clock)."""
    info, base = RusageInfo(), Timebase()
    assert LIBC.proc_pid_rusage(pid, 1, ctypes.byref(info)) == 0
    LIBC.mach_timebase_info(ctypes.byref(base))
    ticks = info.user_time + info.system_time
    return ticks * base.numer / base.denom / 1e6, info.phys_footprint / 1e6


def summary(values, unit):
    ordered = sorted(values)
    return {"median": round(statistics.median(ordered), 3), "min": round(ordered[0], 3), "max": round(ordered[-1], 3),
            "runs": len(ordered), "unit": unit, "values": [round(value, 3) for value in values]}


def commands(sides, *arguments):
    measured = {name: {"wall": [], "cpu": []} for name in sides}
    outputs = {}
    for number in range(ROUNDS + 2):
        for name, side in sides.items():
            wall, cpu, output = side.once(*arguments)
            outputs[name] = output
            if number >= 2:
                measured[name]["wall"].append(wall)
                measured[name]["cpu"].append(cpu)
    return outputs, {name: {kind: summary(values, "ms") for kind, values in kinds.items()} for name, kinds in measured.items()}


def service(sides, seconds):
    processes = {name: subprocess.Popen([*COMMANDS[name], "run"], env=side.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                 for name, side in sides.items()}
    time.sleep(20)
    cpu, memory = {name: [] for name in sides}, {name: [] for name in sides}
    before = {name: usage_of(process.pid)[0] for name, process in processes.items()}
    lists = {name: calls[side.server.server_port].count("t3_thread_list") for name, side in sides.items()}
    for _ in range(max(1, seconds // WINDOW)):
        time.sleep(WINDOW)
        for name, process in processes.items():
            used, held = usage_of(process.pid)
            cpu[name].append(used - before[name])
            memory[name].append(held)
            before[name] = used
    passes = {name: calls[side.server.server_port].count("t3_thread_list") - lists[name] for name, side in sides.items()}
    for process in processes.values():
        process.terminate()
        process.wait(30)
    return {name: {"cpu_per_minute": summary(cpu[name], "ms"), "memory": summary(memory[name], "MB"), "passes": passes[name]} for name in sides}


def lines(paths):
    return sum(1 for path in paths for line in open(path) if line.strip())


def main():
    seconds = int(sys.argv[1]) if len(sys.argv) > 1 else 300
    sides = {name: Side(name) for name in COMMANDS}
    launched = Side(LAUNCHER)
    launched.install_launcher()
    load = os.getloadavg()
    _, start = commands({**sides, LAUNCHER: launched}, "--help")
    outputs, one_pass = commands(sides, "check")
    rows = {name: sorted(line for line in output.splitlines()[1:]) for name, output in outputs.items()}
    assert rows["python"] == rows["blood"] and sum("POST to Garden PM" in line for line in rows["blood"]) == THREADS + 1, "different answers"
    running = service(sides, seconds)
    blood = [os.path.join(ROOT, "src", name) for name in sorted(os.listdir(os.path.join(ROOT, "src")))
             if not name.endswith("_tests.blood") and name != "version.blood"]
    size = {"python": {"file_bytes": os.path.getsize(SCRIPT), "needs": "Python 3.9 or newer installed", "lines": lines([SCRIPT])},
            "blood": {"file_bytes": os.path.getsize(BINARY), "needs": "sqlite3, and Python for its launcher", "lines": lines(blood)}}
    results = {
        "computer": {"system": f"{platform.system()} {platform.mac_ver()[0] or platform.release()}", "chip": subprocess.run(
            ["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True).stdout.strip() or platform.machine(),
            "python": subprocess.run(["/usr/bin/python3", "--version"], capture_output=True, text=True).stdout.strip(),
            "load_before": [round(value, 1) for value in load], "load_after": [round(value, 1) for value in os.getloadavg()]},
        "data": {"threads": THREADS, "messages_per_thread": MESSAGES, "handed_over": HANDED_OVER, "seconds_between_passes": POLL},
        "start": start, "one_pass": one_pass, "service": running, "size": size,
    }
    with open(os.path.join(HERE, "results.json"), "w") as handle:
        json.dump(results, handle, indent=2)
        handle.write("\n")
    for side in (*sides.values(), launched):
        side.server.shutdown()
        shutil.rmtree(side.home)
    for part in ("start", "one_pass"):
        for name in results[part]:
            print(part, name, {kind: (value["median"], value["min"], value["max"]) for kind, value in results[part][name].items()})
    for name in sides:
        print("service", name, {kind: value if kind == "passes" else (value["median"], value["min"], value["max"]) for kind, value in running[name].items()}, size[name])


main()
