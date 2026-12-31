#!/usr/bin/env python3
"""notify-bot: one signed JSON POST to the bot that owns a T3 Code thread when the thread is done,
waiting, failed or stuck.

Usage:
  notify-bot.py run
  notify-bot.py check
  notify-bot.py alerts
  notify-bot.py add-bot <name> <url> <routineId>
  notify-bot.py test --bot <name>
  notify-bot.py post | watch | wake   (called by the other machines and by OpenBot)

Configuration and how it works: ~/.config/notify-bot/README.md
"""

import argparse
import contextlib
import fcntl
import glob
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime

PROTOCOL = "2026-07-28"
ACTIVE = {"preparing", "queued", "starting", "running"}
TERMINAL = {"completed", "failed", "interrupted", "cancelled", "rolled_back"}
QUESTIONS = {"user_input_request", "approval_request"}
SPUSTIL = re.compile(r"\s*Spustil:[ \t]*(\S.*?)[ \t\r.]*(?:\n|$)", re.IGNORECASE)
HEAD_CHARS = 200
PAGE = 100
MAX_LINEAGE = 20
RUN_LIMIT = 50
SEND = "send"
HOLD = "hold"
PAUSE_SECONDS = 300
STALE_SECONDS = 900
T3_OFF = "T3 server is not running"
REMOTE = "/usr/bin/python3 -I .local/bin/notify-bot.py"
NOBODY = "no Spustil: line in it or its parents"


with open(os.path.abspath(__file__), "rb") as source:
    VERSION = hashlib.sha256(source.read()).hexdigest()[:12]


class T3Unavailable(Exception):
    pass


class ConfigProblem(Exception):
    pass


class Unauthorized(Exception):
    pass


def log(message):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), message, flush=True)


def private_file(path):
    if os.stat(path).st_mode & 0o077:
        raise ConfigProblem(f"{path} must be readable only by you: chmod 600 {path}")


def write_private_json(path, data):
    temporary = path + ".tmp"
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(temporary, path)


def read_env(path):
    if not os.path.exists(path):
        return {}
    private_file(path)
    values = {}
    with open(path) as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            values[key.strip().removeprefix("export ").strip()] = value
    return values


def load_config():
    home = os.path.expanduser("~")
    env_path = os.environ.get("NOTIFY_BOT_ENV", os.path.join(home, ".config/notify-bot/env"))
    config_dir = os.path.dirname(env_path)
    env = read_env(env_path)
    t3_home = env.get("T3_HOME")
    return {
        "bots_path": os.path.join(config_dir, "bots.json"),
        "vault": env.get("NOTIFY_VAULT", os.path.join(home, "Library/Application Support/OpenBot/agent-api-keys/.vault")),
        "hub": env.get("NOTIFY_HUB"),
        "peers": env.get("NOTIFY_PEERS", "").split(),
        "watch": float(env.get("NOTIFY_WATCH_SECONDS", "300")),
        "retry": float(env.get("NOTIFY_RETRY_SECONDS", "60")),
        "quiet": float(env.get("NOTIFY_QUIET_SECONDS", "180")),
        "alert_bot": env.get("NOTIFY_ALERT_BOT"),
        "alert_after": float(env.get("NOTIFY_ALERT_MINUTES", "30")) * 60,
        "machine": env.get("NOTIFY_MACHINE") or socket.gethostname().removesuffix(".local"),
        "poll": float(env.get("NOTIFY_POLL_SECONDS", "15")),
        "stuck": float(env.get("NOTIFY_STUCK_MINUTES", "30")) * 60,
        "t3_home": t3_home,
        "runtime": os.path.join(t3_home or os.path.join(home, ".t3"), "userdata/server-runtime.json"),
        "t3_bin": env.get("T3_BIN") or shutil.which("t3") or os.path.join(home, ".local/bin/t3"),
        "state_dir": env.get("NOTIFY_STATE_DIR", os.path.join(home, ".local/state/notify-bot")),
    }


def read_bots_file(config):
    path = config["bots_path"]
    if not os.path.exists(path):
        return {}
    private_file(path)
    try:
        with open(path) as handle:
            bots = json.load(handle)
    except ValueError as error:
        raise ConfigProblem(f"{path} is not valid JSON: {error}")
    if not isinstance(bots, dict) or not all(
        isinstance(entry, dict) and isinstance(entry.get("url"), str) for entry in bots.values()
    ):
        raise ConfigProblem(f'{path} must look like {{"Some Bot": {{"url": "https://..."}}}}')
    return bots


def bot_key(config, entry):
    name = "WEBHOOK_SECRET_" + entry.get("routine", "").replace("-", "").upper()
    found = glob.glob(os.path.join(glob.escape(config["vault"]), "*", name))
    if not found:
        return ""
    with open(max(found, key=os.path.getmtime)) as handle:
        return handle.read().strip()


def match_bot(name, bots):
    folded = unicodedata.normalize("NFC", name).casefold()
    for known in sorted(bots, key=len, reverse=True):
        prefix = unicodedata.normalize("NFC", known).casefold()
        if folded == prefix or (folded.startswith(prefix) and not folded[len(prefix)].isalnum()):
            return known
    return None


def named_bot(text):
    match = SPUSTIL.match(text or "")
    return match.group(1) if match else None


class T3:
    def __init__(self, config):
        self.config = config
        self.token = None
        self.session_id = None
        self.expires_at = 0
        self.claims_seen = {}
        self.senders_unreadable = False

    def t3_cli(self, *args):
        base = ["--base-dir", self.config["t3_home"]] if self.config["t3_home"] else []
        try:
            result = subprocess.run(
                [self.config["t3_bin"], *args, *base], capture_output=True, text=True, timeout=120
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise T3Unavailable(f"t3 {args[0]} {args[1]} {args[2]} failed: {error}")
        if result.returncode != 0:
            raise T3Unavailable(f"t3 {args[0]} {args[1]} {args[2]} failed: {result.stderr.strip()[:300]}")
        return result.stdout

    def issue_token(self):
        output = self.t3_cli(
            "auth", "session", "issue",
            "--subject", "mcp-client",
            "--scope", "orchestration:read",
            "--ttl", "24h",
            "--label", f"notify-bot {self.config['machine']}",
            "--json",
        )
        try:
            issued = json.loads(output)
        except ValueError:
            raise T3Unavailable("t3 auth session issue did not print JSON")
        previous = self.session_id
        self.token = issued["token"]
        self.session_id = issued["sessionId"]
        self.expires_at = parse_time(issued["expiresAt"])
        if previous:
            self.revoke(previous)

    def revoke(self, session_id=None):
        target = session_id or self.session_id
        if not target:
            return
        try:
            self.t3_cli("auth", "session", "revoke", target)
        except (T3Unavailable, OSError, subprocess.TimeoutExpired) as error:
            log(f"could not revoke T3 session {target}: {error}")

    def origin(self):
        try:
            with open(self.config["runtime"]) as handle:
                return json.load(handle)["origin"]
        except (OSError, ValueError, KeyError) as error:
            raise T3Unavailable(f"{T3_OFF} ({error})")

    def call(self, tool, arguments):
        if self.token is None or self.expires_at - time.time() < 3600:
            self.issue_token()
        try:
            return self.post_tool(tool, arguments)
        except Unauthorized:
            self.issue_token()
            return self.post_tool(tool, arguments)

    def post_tool(self, tool, arguments):
        meta = {
            "io.modelcontextprotocol/protocolVersion": PROTOCOL,
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": {"name": "notify-bot", "version": "1"},
        }
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments, "_meta": meta},
        }
        request = urllib.request.Request(
            self.origin() + "/mcp",
            data=json.dumps(body).encode(),
            headers={
                "content-type": "application/json",
                "accept": "application/json, text/event-stream",
                "authorization": f"Bearer {self.token}",
                "mcp-method": "tools/call",
                "mcp-name": tool,
                "mcp-protocol-version": PROTOCOL,
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = json.loads(response.read())
        except urllib.error.HTTPError as error:
            if error.code == 401:
                raise Unauthorized()
            raise T3Unavailable(f"T3 MCP answered HTTP {error.code}")
        except (urllib.error.URLError, OSError, ValueError) as error:
            raise T3Unavailable(f"T3 MCP unreachable ({error})")
        result = payload.get("result") or {}
        if "error" in payload or result.get("isError"):
            raise T3Unavailable(f"{tool} failed: {json.dumps(payload.get('error') or result.get('content'))[:300]}")
        return result["structuredContent"]

    def unsettled_threads(self):
        threads, cursor = [], 0
        while cursor is not None:
            page = self.call(
                "t3_thread_list",
                {"allProjects": True, "settled": False, "limit": 100, "cursor": cursor},
            )
            threads.extend(page["threads"])
            cursor = page.get("nextCursor")
        return threads

    def read(self, thread_id, environment=None, **arguments):
        where = {"environmentId": environment} if environment else {}
        return self.call("t3_thread_read", {"threadId": thread_id, **where, **arguments})

    def message_text(self, thread_id):
        items = self.read(thread_id, limit=1, maxCharsPerItem=4000).get("items") or []
        return (items[0].get("text") or "") if items else ""

    def from_linked_thread(self, message_id):
        # T3 does not return linkedSender from t3_thread_read, only its database tells a bot from a thread on another machine.
        path = os.path.join(os.path.dirname(self.config["runtime"]), "statev2.sqlite")
        try:
            with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)) as database:
                row = database.execute(
                    "SELECT json_extract(payload_json, '$.linkedSender') FROM orchestration_v2_projection_messages"
                    " WHERE message_id = ?",
                    (message_id,),
                ).fetchone()
        except sqlite3.Error as error:
            if not self.senders_unreadable:
                log(f"cannot tell bots from threads on other machines, treating both as bots: {error}")
            self.senders_unreadable = True
            return False
        return bool(row and row[0])

    def written_by_person_or_bot(self, item, environment):
        if item.get("createdBy") == "user":
            return True
        message_id = item.get("messageId") or ""
        if item.get("creationSource") != "mcp" or item.get("senderThreadId") or not message_id.startswith("message:mcp:"):
            return False
        return environment is not None or not self.from_linked_thread(message_id)

    def claims(self, snap):
        key = (snap.environment, snap.thread_id)
        newest_seen, known = self.claims_seen.get(key, (-1, []))
        page = snap.pages[0].get("items") or []
        rest_seen = bool(page) and page[0]["position"] <= newest_seen
        found, opening = [], None
        for item in reversed(page) if rest_seen else snap.items():
            if item.get("type") != "user_message" or item.get("sourceThreadId", snap.thread_id) != snap.thread_id:
                continue
            opening = (item["position"], named_bot(item.get("text")))
            if opening[1] and self.written_by_person_or_bot(item, snap.environment):
                found.append(opening)
        if rest_seen and snap.pages[0].get("earlierPosition") is not None:
            found += [claim for claim in known if claim[0] < page[0]["position"]]
        elif opening and opening[1] and opening not in found:
            found.append(opening)
        self.claims_seen[key] = (page[-1]["position"] if page else -1, found)
        return [name for _, name in found]

    def own_bot(self, snap, bots):
        names = self.claims(snap)
        return next(filter(None, (match_bot(name, bots) for name in names)), None), names

    def owner(self, snap, bots):
        unknown = None
        for _ in range(MAX_LINEAGE):
            bot, names = self.own_bot(snap, bots)
            if bot:
                return bot, None
            unknown = unknown or (names and f"{names[0]} is not in bots.json")
            if snap.thread.get("createdBy") == "user":
                return None, unknown or "started by a person"
            delegated = snap.thread.get("delegatedFrom")
            environment = delegated["environmentId"] if delegated else snap.environment
            parent = delegated["threadId"] if delegated else snap.thread.get("parentThreadId")
            if not parent:
                return None, unknown or NOBODY
            try:
                snap = Snapshot(self, parent, environment)
            except T3Unavailable as error:
                if "thread_not_found" in str(error):
                    return None, f"parent {parent} not found"
                raise
        return None, "lineage too deep"

    def reports_to_parent(self, snap, bots):
        has_parent = snap.thread.get("delegatedFrom") or snap.thread.get("parentThreadId")
        return bool(has_parent) and not self.own_bot(snap, bots)[0]

    def pending_question(self, thread_id):
        for item in self.read(thread_id, limit=30, maxCharsPerItem=4000, view="activity").get("items") or []:
            if item.get("type") in QUESTIONS and item.get("status") == "waiting":
                text = item.get("text") or ""
                try:
                    return json.dumps(json.loads(text).get("questions", text), ensure_ascii=False, sort_keys=True)
                except (ValueError, AttributeError):
                    return text
        return self.message_text(thread_id)

    def run_text(self, thread_id, run_id):
        position = {}
        for _ in range(5):
            read = self.read(thread_id, limit=20, maxCharsPerItem=4000, **position)
            for item in reversed(read.get("items") or []):
                if item.get("type") == "assistant_message" and item.get("runId") == run_id:
                    return item.get("text") or ""
            earlier = read.get("earlierPosition")
            if earlier is None or position.get("beforePosition") == earlier:
                break
            position = {"beforePosition": earlier}
        return ""


def post_webhook(url, secret, body):
    timestamp = str(int(time.time()))
    delivery = body.get("eventId") or secrets.token_hex(16)
    envelope = {
        "type": "t3.thread",
        "occurredAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "data": body,
    }
    raw = json.dumps(envelope, ensure_ascii=False).encode()
    signed = timestamp.encode() + b"." + delivery.encode() + b"." + raw
    signature = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    request = urllib.request.Request(
        url,
        data=raw,
        headers={
            "content-type": "application/json",
            "user-agent": "notify-bot",
            "x-openbot-timestamp": timestamp,
            "x-openbot-delivery-id": delivery,
            "x-openbot-signature": f"sha256={signature}",
        },
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        response.read(1024)
        return response.status


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def is_owner(item):
    return item.get("createdBy") == "user" or item.get("creationSource") == "mcp"


def completed_at(run, now):
    return parse_time(run["completedAt"]) if run.get("completedAt") else now


def read_json(path):
    try:
        with open(path) as handle:
            return json.load(handle)
    except (FileNotFoundError, ValueError):
        return None


@contextlib.contextmanager
def ledger(config):
    os.makedirs(config["state_dir"], mode=0o700, exist_ok=True)
    path = os.path.join(config["state_dir"], "alerts.json")
    with open(path + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        alerts = read_json(path) or {}
        before = json.dumps(alerts)
        yield alerts
        if json.dumps(alerts) != before:
            write_private_json(path, alerts)


def is_due(config, alert):
    return not alert["sent"] and time.time() - alert["since"] >= config["alert_after"]


def note(config, alerts, key, text, **details):
    if text:
        alert = alerts.setdefault(key, {"since": time.time(), "sent": None})
        alert.update(text=text, **details)
        alert.pop("over", None)
    elif key in alerts and is_due(config, alerts[key]):
        alerts[key].setdefault("over", time.time())
    else:
        alerts.pop(key, None)


def set_alert(config, key, text):
    with ledger(config) as alerts:
        note(config, alerts, key, text)


def forget_alerts(config, machine):
    with ledger(config) as alerts:
        for key in [key for key in alerts if key.endswith(f":{machine}") and not alerts[key]["sent"]]:
            if not is_due(config, alerts[key]):
                del alerts[key]


def take_alerts(config, alerts):
    taken = []
    for key in [key for key in alerts if is_due(config, alerts[key])]:
        alert = alerts[key]
        since = time.strftime("%d. %m. %H:%M", time.localtime(alert["since"]))
        taken.append(f"{alert['text']} (od {since}{', už je to v pořádku' if 'over' in alert else ''})")
        alert["sent"] = time.time()
        if "over" in alert:
            del alerts[key]
    return taken


def flush_alerts(config):
    if not config["alert_bot"]:
        return
    with ledger(config) as alerts:
        attempted = json.loads(json.dumps(alerts))
        texts = take_alerts(config, attempted)
        if not texts:
            return
        text = " ".join(texts)
        body = {
            "eventId": hashlib.sha256(text.encode()).hexdigest()[:32],
            "machine": config["machine"], "threadId": "notify-bot", "projectId": None,
            "title": "notify-bot: porucha hlášení", "status": "error", "t3Status": "notify-bot-alert",
            "lastMessage": text, "machWroteLast": False, "spustil": config["alert_bot"], "link": None,
        }
        reason, _ = post(config, config["alert_bot"], body)
        if reason:
            return
        alerts.clear()
        alerts.update(attempted)
    log(f"alert sent to {config['alert_bot']}: {text}")


def post(config, bot, body):
    entry = read_bots_file(config).get(bot)
    if not entry:
        return "not in bots.json", False
    secret = bot_key(config, entry)
    if not secret:
        return "no key in the OpenBot vault", False
    try:
        post_webhook(entry["url"], secret, body)
    except urllib.error.HTTPError as error:
        return f"HTTP {error.code}", error.code >= 500 or error.code == 429
    except (urllib.error.URLError, OSError) as error:
        return type(error).__name__, True
    return None, False


def deliver(config, bot, body):
    reason, everyone = post(config, bot, body)
    refused = reason and not everyone
    with ledger(config) as alerts:
        silent = set(alerts.get("delivery", {}).get("bots", [])) - {bot}
        if everyone:
            silent.add(bot)
        names = sorted(silent)
        text = f"Webhooky OpenBotu neodpovídají, hlášení čekají ve frontě ({', '.join(names)})."
        note(config, alerts, "delivery", names and text, bots=names)
        text = f"Hlášení pro bota {bot} nejdou doručit ({reason}), čekají ve frontě."
        note(config, alerts, f"delivery:{bot}", refused and text)
    return reason


def ssh(host, command, **options):
    try:
        return subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, command],
            capture_output=True, text=True, timeout=60, **options,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def ask_hub(config, command, **options):
    result = ssh(config["hub"], f"{REMOTE} {command}", **options)
    try:
        return json.loads(result.stdout.splitlines()[-1])
    except (AttributeError, IndexError, ValueError):
        return None


def judge(config, machine, heartbeat):
    stopped = heartbeat is None or time.time() - heartbeat["at"] > STALE_SECONDS
    other = not stopped and heartbeat["version"] != VERSION
    problem = None if stopped else heartbeat["problem"]
    set_alert(config, f"stopped:{machine}", stopped and f"Hlídač na stroji {machine} stojí.")
    set_alert(config, f"version:{machine}", other and f"Na stroji {machine} běží jiná verze notify-bot.")
    set_alert(config, f"problem:{machine}", problem and f"Hlídač na stroji {machine} nemůže pracovat: {problem[:150]}")


def heartbeat_path(config):
    return os.path.join(config["state_dir"], "heartbeat.json")


def watch(config):
    judge(config, config["machine"], read_json(heartbeat_path(config)))
    flush_alerts(config)


def watch_peers(config):
    for peer in config["peers"]:
        result = ssh(peer, "cat .local/state/notify-bot/heartbeat.json")
        if result is None or result.returncode == 255:
            refused = result is not None and re.search("denied|verification failed", result.stderr)
            set_alert(config, f"refused:{peer}", refused and f"Stroj {peer} odmítá ssh, hlídač na něm nejde zkontrolovat.")
            if not refused:
                forget_alerts(config, peer)
            continue
        set_alert(config, f"refused:{peer}", None)
        try:
            judge(config, peer, json.loads(result.stdout))
        except ValueError:
            judge(config, peer, None)


def wake(config):
    watch(config)
    with ledger(config) as alerts:
        texts = take_alerts(config, alerts)
    print("\n".join(texts))
    print(json.dumps({"wakeAgent": bool(texts)}))


class Snapshot:
    def __init__(self, t3, thread_id, environment=None):
        first = t3.read(thread_id, environment, limit=PAGE, maxCharsPerItem=HEAD_CHARS, runLimit=RUN_LIMIT)
        self.t3, self.thread_id, self.environment, self.thread = t3, thread_id, environment, first["thread"]
        begun = [run for run in first.get("recentRuns") or [] if run.get("startedAt") or run["status"] != "cancelled"]
        self.runs = sorted(begun, key=lambda run: run.get("ordinal", 0))
        self.pages = [first]

    def items(self):
        index = 0
        while True:
            if index == len(self.pages):
                earlier = self.pages[-1].get("earlierPosition")
                if earlier is None or (len(self.pages) > 1 and earlier == self.pages[-2].get("earlierPosition")):
                    return
                self.pages.append(self.t3.read(
                    self.thread_id, self.environment, limit=PAGE, maxCharsPerItem=HEAD_CHARS, beforePosition=earlier,
                ))
            yield from reversed(self.pages[index].get("items") or [])
            index += 1

    def person_wrote_last(self, moment):
        for item in self.items():
            if item.get("type") == "user_message" and is_owner(item) and parse_time(item["updatedAt"]) <= moment:
                return item.get("createdBy") == "user" and not named_bot(item.get("text"))
        return False


def busy(thread):
    return bool(thread.get("pendingBackgroundTasks")) or bool(thread.get("blockedOnThreadWait"))


def asks(thread):
    return bool(thread.get("waitingForInput") or thread.get("pendingRequestCount"))


def classify(thread, unchanged, config):
    status = thread["status"]
    if asks(thread):
        return "waiting"
    if thread.get("blockedOnThreadWait"):
        return "running"
    if status in ACTIVE or (status in TERMINAL and busy(thread)):
        return "stuck" if unchanged >= config["stuck"] else "running"
    if status == "waiting":
        return "running"
    if status in TERMINAL:
        return "done" if status == "completed" else "error"
    return "idle"


def note_busy_end(entry, thread):
    latest = thread.get("latestRunId")
    if thread["status"] not in ACTIVE and busy(thread) and latest not in entry["busyEnds"]:
        entry["busyEnds"].append(latest)


def new_entry(thread, last_tick, now):
    entry = {"marker": None, "since": now, "sent": None, "asked": None, "through": None, "throughRun": None}
    created = parse_time(thread["createdAt"])
    if last_tick is not None and created > last_tick:
        entry["through"] = 0
    else:
        entry["anchor"] = {"after": now if last_tick is None else last_tick}
    if (last_tick is None or created < last_tick) and asks(thread):
        entry["asked"] = f"run:{thread.get('latestRunId')}"
    return entry


def resolve(anchor, runs):
    if "after" in anchor:
        decided = [run["ordinal"] for run in runs if run.get("completedAt") and parse_time(run["completedAt"]) <= anchor["after"]]
    else:
        decided = [run["ordinal"] - (0 if anchor["inclusive"] else 1) for run in runs if run["runId"] == anchor["afterRun"]]
    return max(decided) if decided else (runs[0]["ordinal"] - 1 if runs else 0)


class Bot:
    def __init__(self, config):
        self.config = config
        self.t3 = T3(config)
        os.makedirs(config["state_dir"], mode=0o700, exist_ok=True)
        self.state_path = os.path.join(config["state_dir"], "state.json")
        self.lock = open(os.path.join(config["state_dir"], "lock"), "w")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            sys.exit(f"another notify-bot already uses {config['state_dir']}")
        try:
            with open(self.state_path) as handle:
                self.state = json.load(handle)
        except FileNotFoundError:
            self.state = {"lastTick": None, "threads": {}}
        self.outbox = self.state.setdefault("outbox", [])
        self.bots = self.state.get("bots") or []
        self.watched_at = 0
        self.hub_problem = None
        self.retry_at = {}
        self.failures = {}

    def save(self):
        temporary = self.state_path + ".tmp"
        with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
            json.dump(self.state, handle)
        os.replace(temporary, self.state_path)

    def tick(self):
        now = time.time()
        if not self.bots:
            raise ConfigProblem("no list of bots yet")
        listed = {thread["threadId"]: thread for thread in self.t3.unsettled_threads()}
        entries = self.state["threads"]
        pause = now - (self.state["lastTick"] or now)
        if pause > PAUSE_SECONDS:
            for entry in entries.values():
                entry["since"] += pause
        for thread_id, thread in listed.items():
            if thread_id not in entries:
                entries[thread_id] = new_entry(thread, self.state["lastTick"], now)
        for thread_id in list(entries):
            entry = entries[thread_id]
            try:
                if thread_id in listed:
                    self.track(listed[thread_id], entry, now)
                    continue
                snap = Snapshot(self.t3, thread_id)
                if snap.thread.get("archived"):
                    del entries[thread_id]
                    continue
                status = self.track(snap.thread, entry, now, snap)
            except T3Unavailable as error:
                if "thread_not_found" in str(error):
                    del entries[thread_id]
                continue
            settled = "anchor" not in entry and entry["throughRun"] == snap.thread.get("latestRunId")
            if settled and status in ("done", "error", "idle"):
                del entries[thread_id]
        self.state["lastTick"] = now
        self.save()

    def track(self, thread, entry, now, snap=None):
        latest = thread.get("latestRunId")
        marker = [latest, thread["status"], thread.get("itemCount"), bool(thread.get("pendingBackgroundTasks"))]
        if entry["marker"] != marker:
            entry["marker"] = marker
            entry["since"] = now
        entry.setdefault("busyEnds", [])
        note_busy_end(entry, thread)
        look = [latest, thread["status"], busy(thread)]
        if "anchor" in entry or (latest != entry["throughRun"] and look != entry.get("looked")):
            try:
                snap = snap or Snapshot(self.t3, thread["threadId"])
                note_busy_end(entry, snap.thread)
                if self.decide(thread, entry, now, snap) and snap.thread["status"] == thread["status"]:
                    entry["looked"] = look
                entry.pop("problem", None)
            except T3Unavailable as error:
                if entry.get("problem") != str(error):
                    log(f"runs of {thread['threadId']} not checked yet: {error}")
                entry["problem"] = str(error)
        status = classify(thread, now - entry["since"], self.config)
        if status == "running":
            entry["sent"] = None
        if status == "waiting":
            self.notify_question(thread, entry, now)
        key = [status, latest]
        if status == "stuck" and entry["sent"] != key:
            # A provider subagent can wait a long time for a free slot; its parent thread watches it.
            if thread["threadId"].startswith("thread:subagent:") and thread.get("parentThreadId"):
                log(f"not sent stuck {thread['threadId']} {thread['title'][:60]}: its parent thread watches it")
                entry["sent"] = key
            elif self.notify_state(thread, entry, status, now):
                entry["sent"] = key
        return status

    def notify_question(self, thread, entry, now):
        if entry.get("questionSeen") == entry["marker"]:
            return
        try:
            asked = hashlib.sha256(self.t3.pending_question(thread["threadId"]).encode()).hexdigest()[:32]
        except T3Unavailable as error:
            log(f"question of {thread['threadId']} not read yet: {error}")
            return
        if entry.get("asked") == f"run:{thread.get('latestRunId')}":
            entry["asked"] = asked
        if entry.get("asked") != asked and not self.notify_state(thread, entry, "waiting", now):
            return
        entry["asked"] = asked
        entry["questionSeen"] = entry["marker"]

    def decide(self, thread, entry, now, snap):
        if self.t3.reports_to_parent(snap, self.bots):
            bot, reason = None, "its parent thread gets the result"
        else:
            bot, reason = self.destination(thread, entry, now, snap)
        if bot is None and reason is None:
            return False
        if "anchor" in entry:
            entry["through"] = resolve(entry.pop("anchor"), snap.runs)
            entry["throughRun"] = next((run["runId"] for run in snap.runs if run["ordinal"] == entry["through"]), None)
        for index, run in enumerate(snap.runs):
            if run["ordinal"] <= entry["through"]:
                continue
            following = snap.runs[index + 1] if index + 1 < len(snap.runs) else None
            by_person = following is None and not reason and snap.person_wrote_last(completed_at(run, now))
            why = self.verdict(thread, snap, entry, run, following, now, reason, by_person)
            if why == HOLD:
                return False
            if why is None:
                return True
            status = "done" if run["status"] == "completed" else "error"
            if why == SEND:
                text = self.t3.run_text(thread["threadId"], run["runId"])
                event = f"{thread['threadId']}|{run['runId']}|{status}"
                self.outbox.append({"bot": bot, "body": self.body(thread, bot, status, run["status"], text, event, by_person)})
            elif why:
                log(f"not sent {status} {thread['threadId']} {thread['title'][:60]}: {why}")
            entry["through"], entry["throughRun"] = run["ordinal"], run["runId"]
            if run["runId"] in entry["busyEnds"]:
                entry["busyEnds"].remove(run["runId"])
        entry["throughRun"] = snap.thread.get("latestRunId")
        return True

    def verdict(self, thread, snap, entry, run, following, now, reason, by_person):
        if run.get("status") not in TERMINAL:
            return None
        if following is not None:
            return "" if following.get("startedAt") else None
        if busy(thread) or busy(snap.thread) or snap.thread["status"] == "waiting":
            return None
        if reason:
            return reason
        may_go_on = by_person or run["status"] != "completed" or run["runId"] in entry["busyEnds"]
        if may_go_on and now - entry["since"] < self.config["quiet"]:
            return HOLD
        return SEND

    def deliver_outbox(self):
        blocked = set()
        for item in list(self.outbox):
            bot = item["bot"]
            if bot in blocked or time.time() < self.retry_at.get(bot, 0):
                blocked.add(bot)
            elif self.send(bot, item["body"]):
                self.outbox.remove(item)
                self.save()
            else:
                blocked.add(bot)

    def destination(self, thread, entry, now, snap):
        if now < entry.get("retryStarter", 0):
            return None, None
        try:
            bot, reason = self.t3.owner(snap, self.bots)
        except T3Unavailable as error:
            entry["retryStarter"] = now + 300
            log(f"cannot tell whose {thread['threadId']} is yet, trying again in 5 min: {error}")
            return None, None
        entry.pop("retryStarter", None)
        return bot, reason

    def notify_state(self, thread, entry, status, now):
        thread_id = thread["threadId"]
        snap = Snapshot(self.t3, thread_id)
        bot, reason = self.destination(thread, entry, now, snap)
        if bot is None and reason is None:
            return False
        if not reason and now < self.retry_at.get(bot, 0):
            return False
        if not reason and snap.person_wrote_last(float("inf")):
            reason = "a person wrote last"
        if reason:
            log(f"not sent {status} {thread_id} {thread['title'][:60]}: {reason}")
            return True
        event = f"{thread_id}|{thread.get('latestRunId')}|{status}|{entry['since']}"
        text = self.t3.message_text(thread_id)
        return self.send(bot, self.body(thread, bot, status, thread["status"], text, event, False))

    def body(self, thread, bot, status, t3_status, text, event, by_person):
        last = " ".join(text.split())
        return {
            "eventId": hashlib.sha256(f"{self.config['machine']}|{event}".encode()).hexdigest()[:32],
            "machine": self.config["machine"],
            "threadId": thread["threadId"],
            "projectId": thread["projectId"],
            "title": thread["title"],
            "status": status,
            "t3Status": t3_status,
            "lastMessage": last[:300] + ("…" if len(last) > 300 else ""),
            "machWroteLast": by_person,
            "spustil": bot,
            "link": thread.get("link"),
        }

    def send(self, bot, body):
        if self.config["hub"]:
            answer = ask_hub(self.config, "post", input=json.dumps({"bot": bot, "body": body}))
            reason = answer["failed"] if answer else f"{self.config['hub']} did not take it"
        else:
            reason = deliver(self.config, bot, body)
        what = f"{body['status']} {body['threadId']} {body['title'][:60]}"
        if reason:
            failures = self.failures[bot] = self.failures.get(bot, 0) + 1
            wait = min(self.config["retry"] * 2 ** min(failures - 1, 9), 300)
            self.retry_at[bot] = time.time() + wait
            log(f"{what} not delivered to {bot} yet ({reason}), retry in {wait:.0f} s")
            return False
        self.failures.pop(bot, None)
        self.retry_at.pop(bot, None)
        log(f"sent {what} to {bot}{', a person wrote last' if body['machWroteLast'] else ''}")
        return True

    def look_around(self):
        if self.config["hub"]:
            if time.time() - self.watched_at < self.config["watch"] and self.bots:
                return
            answer = ask_hub(self.config, "watch")
            self.hub_problem = None if answer else f"{self.config['hub']} neodpovídá přes ssh"
            self.bots = answer["bots"] if answer else self.bots
        else:
            self.bots = list(read_bots_file(self.config))
            if time.time() - self.watched_at < self.config["watch"]:
                return
            watch_peers(self.config)
            watch(self.config)
        self.state["bots"] = self.bots
        self.watched_at = time.time()

    def beat(self, problem):
        shown = self.hub_problem or (None if (problem or "").startswith(T3_OFF) else problem)
        write_private_json(heartbeat_path(self.config), {"at": time.time(), "version": VERSION, "problem": shown})

    def run(self):
        stopping = []

        def stop(*_):
            stopping.append(True)

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        log(f"notify-bot {VERSION} started on {self.config['machine']}")
        problem = None
        self.beat(None)
        try:
            while not stopping:
                try:
                    self.look_around()
                    self.deliver_outbox()
                    self.tick()
                    self.deliver_outbox()
                    if problem:
                        log("working again")
                    problem = None
                except (T3Unavailable, ConfigProblem) as error:
                    if str(error) != problem:
                        log(str(error))
                    problem = str(error)
                self.beat(problem)
                deadline = time.time() + self.config["poll"]
                while not stopping and time.time() < deadline:
                    time.sleep(min(0.5, self.config["poll"]))
        finally:
            self.save()
            self.t3.revoke()
            log("notify-bot stopped")


def check(config):
    bots = (read_json(os.path.join(config["state_dir"], "state.json")) or {}).get("bots") or list(read_bots_file(config))
    t3 = T3(config)
    counts = {}
    try:
        threads = t3.unsettled_threads()
        print(f"{config['machine']}: {len(threads)} unsettled T3 threads on {t3.origin()}; bots: {', '.join(bots) or 'none'}")
        for thread in threads:
            try:
                bot, reason = t3.owner(Snapshot(t3, thread["threadId"]), bots)
            except T3Unavailable as error:
                bot, reason = None, f"cannot tell ({error})"
            outcome = f"POST to {bot}" if bot else f"no POST: {reason}"
            counts[outcome] = counts.get(outcome, 0) + 1
            print(f"  {outcome[:60]:60} {thread['threadId'][:24]:24} {thread['title'][:50]}")
    finally:
        t3.revoke()
    print("summary:")
    for outcome, count in sorted(counts.items(), key=lambda item: -item[1]):
        print(f"  {count:4}  {outcome}")


def on_hub(config):
    if config["hub"]:
        sys.exit(f"run this on {config['hub']}")


def show_alerts(config):
    with ledger(config) as alerts:
        for key, alert in alerts.items():
            since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(alert["since"]))
            print(f"{key}: {alert['text']} (since {since}, {'reported' if alert['sent'] else 'not reported yet'})")
        if not alerts:
            print("no alerts")


def add_bot(config, name, url, routine):
    name = " ".join(name.split())
    if not re.match(r"https?://", url):
        sys.exit("the url must start with https://")
    bots = read_bots_file(config)
    bots[name] = {"url": url, "routine": routine}
    if not bot_key(config, bots[name]):
        sys.exit(f"the OpenBot vault has no key of routine {routine}")
    write_private_json(config["bots_path"], bots)


def send_test(config, name):
    bot = match_bot(name, read_bots_file(config))
    if not bot:
        sys.exit(f"{name} is not in {config['bots_path']}")
    body = {"test": True, "machine": config["machine"], "note": "notify-bot test"}
    print(f"webhook of {bot}: {post(config, bot, body)[0] or 'delivered'}")


def main():
    parser = argparse.ArgumentParser(prog="notify-bot.py", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("run")
    commands.add_parser("check")
    for name in ("alerts", "post", "watch", "wake"):
        commands.add_parser(name)
    adding = commands.add_parser("add-bot")
    adding.add_argument("name")
    adding.add_argument("url")
    adding.add_argument("routine")
    testing = commands.add_parser("test")
    testing.add_argument("--bot", required=True)
    arguments = parser.parse_args()
    try:
        config = load_config()
        if arguments.command == "check":
            check(config)
        elif arguments.command in ("run", None):
            Bot(config).run()
        else:
            on_hub(config)
            if arguments.command == "alerts":
                show_alerts(config)
            elif arguments.command == "wake":
                wake(config)
            elif arguments.command == "watch":
                watch(config)
                print(json.dumps({"bots": list(read_bots_file(config))}))
            elif arguments.command == "post":
                wanted = json.load(sys.stdin)
                print(json.dumps({"failed": deliver(config, wanted["bot"], wanted["body"])}))
            elif arguments.command == "add-bot":
                add_bot(config, arguments.name, arguments.url, arguments.routine)
            else:
                send_test(config, arguments.bot)
    except ConfigProblem as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
