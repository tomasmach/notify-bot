# notify-bot

Tells a bot in [OpenBot](https://github.com/openbot-hub/openbot) when its [T3 Code](https://t3.codes) thread is done, waits for an answer, failed or got stuck. The bot does not have to poll its threads.

It is for you if you run T3 Code on one or more of your own machines (macOS or Linux) and let OpenBot bots start threads there. It is one binary written in [Blood](https://github.com/anomalyco/blood). The older Python version is in [python/](python/notify-bot.py) and the two can replace each other at any time, but it [does not know captains](#captains).

Blood is early pre-alpha. Webhook signatures and HTTPS use AWS-LC, but the Blood bindings around it have not been audited.

## Which bot gets the report

The last bot named in a line `Spustil: <bot name>` ("Started by") in a message that a bot or a person wrote to the thread. The line must be the first line of the message:

```
Spustil: Garden PM

Fix the watering schedule.
```

To take a thread over, a bot sends it a message that begins with its own line. It works for threads started by a person too, and it applies to the next report. A person can hand a thread over the same way.

- A thread without the line is not reported to anyone.
- A message without the line changes nothing. An unknown or misspelled name is skipped, the last known bot stays.
- Answers of the agent, quotes and sample prompts inside a message and messages from other T3 Code threads do not count.
- A child thread without its own line belongs to the bot that owns its parent now.

T3 Code does not say in its API that a message came from a thread on another machine, so notify-bot looks it up in the T3 Code database, read-only. If a T3 Code update makes that impossible, the log says `cannot tell bots from threads on other machines` and such messages count as written by a bot. When a thread moves to another machine, T3 Code forgets who wrote its older messages, so every older message that begins with the line counts.

## What is reported

| `status` | When |
|---|---|
| `done` | The run is completed. If another run follows at once, only the last one is reported. |
| `error` | The run failed or was cancelled, and T3 Code did not continue it within 3 minutes. |
| `waiting` | The thread asks a question. |
| `stuck` | Nothing has changed for 30 minutes. |

Threads that wait for a build, CI or another thread are not reported. The end of a child thread is not reported either, its parent gets the result. When a person wrote last, `done` and `error` come after 3 quiet minutes with `machWroteLast: true` (the field is named after the author), `waiting` and `stuck` do not come at all.

## Captains

A captain (T3 Code, Settings, Labs) is a thread that only starts and runs other threads. `notify-bot.py captain <threadId>` makes one from a thread that a bot started. On the hub it finds the thread on any machine. It takes a permission for 2 minutes, revokes it at once and checks the result in T3 Code. When T3 Code refuses, it says why and exits with a non-zero code.

The bot of a captain hears:

- `done` once, after all its threads are finished and all its questions are answered, on the card or by a message. What it writes meanwhile is not reported.
- `waiting` at once when the captain asks, with the question in `lastMessage`, even if its threads still work.
- `error` and `stuck` of the captain itself. Waiting for its threads is not `stuck`. An `error` waits for its threads too, because T3 Code wakes the captain when they end.

Threads under a captain are silent, also on another machine and with their own `Spustil:` line. T3 Code tells the captain when they end, fail or ask. The rest goes to the bot of the captain:

- a stuck thread and a request for approval,
- a question that nobody has answered for 30 minutes, because a captain leaves questions for a person open and says nothing,
- on another machine, the end of a run that somebody else than the captain started.

A run that another T3 Code thread starts in a thread of a captain is not reported, it is up to that thread. When the machine of a captain is off, a thread that it may have delegated waits with its reports until the machine is back.

A captain without a bot, and its threads, are not reported to anyone. A captain that was settled after its work and got more is not watched until it writes or asks, because T3 Code keeps it settled. If it fails before that, nobody hears it.

T3 Code tells only its database who is a captain. If a T3 Code update makes that impossible, the log says `cannot tell which threads have a captain` and all threads are reported as if they had none.

The Python version has no `captain` command, reports the end of a thread that a captain took over to the bot in its own line too, sends questions of its threads to the bot at once, sends `done` next to an open question, misses a question asked while another one is open or after an answered card, and does not pass on what the captain cannot hear.

## Webhook

The webhook gets signed JSON of type `t3.thread`. Its `data` has `machine`, `threadId`, `projectId`, `title`, `status`, `t3Status`, `lastMessage` (300 characters), `machWroteLast`, `spustil` (the bot), `link` and `eventId`.

## Setup

One machine is the hub. Only the hub calls webhooks, the others hand their reports to it over ssh.

1. Build with `./build.sh` (see [Development](#development)). Copy the binary to `~/.local/bin/notify-bot` and `notify-bot.py`, a small launcher, next to it on every machine. The machines also need `/usr/bin/python3` for the launcher and the `sqlite3` command.
2. Create `~/.config/notify-bot/env` with mode 600: [hub](config/hub.env.example), [other machines](config/machine.env.example). The hub and the other machines must reach each other over ssh without a password.
3. In OpenBot create a routine with a webhook for every bot. On the hub run `notify-bot.py add-bot "<name>" <url> <routineId>`. It writes `bots.json` ([example](config/bots.json.example)). The signing key stays in OpenBot and is read for every delivery.
4. Install the service: [macOS](service/notify-bot.plist) to `~/Library/LaunchAgents/`, [Linux](service/notify-bot.service) to `~/.config/systemd/user/`. Change the paths and the label in the macOS file.
5. Run `notify-bot.py test --bot "<name>"` on the hub.

Other settings for `env`: `NOTIFY_POLL_SECONDS` (15), `NOTIFY_QUIET_SECONDS` (180), `NOTIFY_STUCK_MINUTES` (30), `NOTIFY_ALERT_MINUTES` (30), `NOTIFY_VAULT`, `T3_HOME`, `T3_BIN`.

## Commands

```
notify-bot.py check     which open threads it watches and who gets the report
notify-bot.py alerts    what is broken now (hub only)
notify-bot.py wake      the same for an OpenBot check script: prints new alerts and {"wakeAgent": true|false}
notify-bot.py captain <threadId>
notify-bot.py test --bot "<name>"
notify-bot.py add-bot "<name>" <url> <routineId>
```

## When something breaks

A report that cannot be delivered stays in a queue on disk until it can. After 30 minutes the hub tells `NOTIFY_ALERT_BOT`, once, about undelivered reports, a stopped watcher, a watcher that cannot work and a machine with a different version. A machine that is off is not a problem. The alert texts are in Czech.

## Development

You need Blood 0.0.28, pinned in [package.blood](package.blood): `curl -fsSL https://blood-lang.org/install.sh | sh -s -- --version 0.0.28`. Building for Linux on a Mac also needs Docker.

```
./build.sh                          build/notify-bot-<system>-<processor> for this machine
./build.sh Linux-x86_64             the Linux binary, built in a container
blood test                          unit tests
python3 test_notify_bot.py          three fake machines with fake T3 Code servers and webhooks, about a minute
python3 test_notify_bot.py python   the same scenarios for the Python version, without captains
python3 compare.py                  both versions over the real T3 Code of this machine, reads only, tells no bot; captains apart
python3 benchmark/benchmark.py      speed and size of both versions
./deploy                            put main on all machines
./deploy --python                   go back to the Python version
```

![Python and Blood compared](benchmark/results.png)

MIT license.
