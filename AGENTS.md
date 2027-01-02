# notify-bot

Written in Blood, `src/`. `notify-bot.py` is only a launcher that starts the binary next to it. `python/notify-bot.py` is the older version, kept for `./deploy --python`: standard library only, Python 3.9. It gets no new features, README says what it lacks.

- Blood is pinned to 0.0.28 in `package.blood` and never updates itself. For an update change the pin, the version in `service/linux-build/Dockerfile`, run `blood pkg update` and then all the tests below.
- Build: `./build.sh`. It writes `src/version.blood` with a hash of the sources, so run it once before `blood check`, `blood lint` or `blood test`.
- Test: `blood test`, then `python3 test_notify_bot.py`, which uses the built binary and nothing real. Every scenario must pass, also on a busy computer. After a change of what is reported run `python3 compare.py` too. It lists captains and their threads apart, there the versions differ on purpose.
- Deploy: `./deploy` on the hub, from a clean and current `main`. It builds, tests, backs up the old version, copies the binary and the launcher, restarts the service and waits until every machine reports the same version. When a machine does not, it puts its previous version back. A machine that is off is only announced, `./deploy <machine>` finishes it later. Merging to `main` deploys nothing.
- Go back: `./deploy --python`. Both versions use the same state, queue and configuration.
- Bots, OpenBot and other machines call `/usr/bin/python3 -I ~/.local/bin/notify-bot.py` by this path. Keep the path, the commands, their output and the webhook fields.
- `state.json` holds the queue of undelivered reports. A new version must read the old file, write it so that the Python version can read it, and must not send anything twice. The hashes in it depend on JSON written the way Python writes it (`dump`).
- Two services on one machine would report twice. The lock in the state directory prevents it, do not remove it.
- A quiet thread must cost T3 Code nothing: only `t3_thread_list` every 15 seconds.
- Signatures and HTTPS go through `crypto.awslc` and `tls.awslc`, never through the `Unaudited` layers.
- Only the Blood version knows captains. They are in `T3.place`: the database of this machine says who is a captain, for a thread delegated from another machine the claim or the items of its parent do. What T3 Code tells a captain by itself is in `T3.captain_hears`. Questions of a captain are read from the database too (`T3.captain_talk`): it works on after it asks and a page of `t3_thread_read` holds only 30 kB. After a T3 Code update that changes captains check both against its source.
- SQLite versions differ in whether JSON from a function or a subquery is still JSON inside `json_object`. Wrap it in `json(...)`, and text that only looks like JSON in `... || ''`. Check the shape of the answer and log an unexpected one, never read it as empty. Run the captain scenarios on Linux too.
- `captain` is the only command that writes to T3 Code. Keep its permission short, revoked on every path and out of every message.
- The repo is public. Real bot and machine names, `env`, `bots.json`, webhook URLs, routine and thread IDs, logs and state never belong here. Use the made-up names from the tests.
