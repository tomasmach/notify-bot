# notify-bot

One file, `notify-bot.py`, standard library only. It must run on `/usr/bin/python3 -I` of macOS, which is Python 3.9.

- Test: `python3 test_notify_bot.py`. It uses nothing real. Every scenario must pass, also on a busy computer.
- Deploy: `./deploy` on the hub, from a clean and current `main`. It runs the tests, backs up the old version, copies the script, restarts the service and waits until every machine reports the same version. A machine that is off is only announced, `./deploy <machine>` finishes it later. Merging to `main` deploys nothing.
- Bots, OpenBot and other machines call `~/.local/bin/notify-bot.py` by this path. Keep the path, the commands, their output and the webhook fields.
- `state.json` holds the queue of undelivered reports. A new version must read the old file and must not send anything twice.
- Two services on one machine would report twice. The lock in the state directory prevents it, do not remove it.
- A quiet thread must cost T3 Code nothing: only `t3_thread_list` every 15 seconds.
- The repo is public. Real bot and machine names, `env`, `bots.json`, webhook URLs, routine and thread IDs, logs and state never belong here. Use the made-up names from the tests.
