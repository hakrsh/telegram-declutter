# Telegram declutter

Leaves every group/channel and deletes every private chat in your Telegram
account, with a dry-run first and per-action logging.

> There is no official "delete everything" button, and Telegram has no
> bulk-leave. This talks to Telegram's API as **you**, through your own
> login. Nothing runs anywhere except your Mac.

## 1. Get API credentials (2 min)

1. Open <https://my.telegram.org> and log in with your phone number.
2. **API development tools** → create an app (any name/platform works).
3. Copy the `api_id` (a number) and `api_hash` (32 hex chars).

These identify the *app*, not your account. Your login still happens in the
terminal with the code Telegram sends you.

## 2. Credentials (`.env`)

`declutter.py` reads `.env` automatically (from the current directory or
next to the script), or from the path in `TG_ENV_FILE`. Real shell
environment variables win over the file.

```
TG_API_ID=1234567
TG_API_HASH=0123456789abcdef0123456789abcdef
TG_PHONE=+15551234567     # optional, the prompt asks otherwise
```

`.env.example` is the template; `.env` is git-ignored and should stay
`chmod 600` because it holds your API hash and phone number.

## 3. Preview (changes nothing)

Dependencies are managed by `uv` (`pyproject.toml` + `uv.lock`). `uv run`
provisions `.venv/` on first use:

```sh
uv sync                 # optional: pre-create .venv and install Telethon
uv run declutter.py     # preview only
```

You get a table of every dialog with the action that *would* be taken.
Read it before going further.

## 4. Small live test, then the rest

```sh
uv run declutter.py --limit 2 --apply   # try two, check the result in the app
uv run declutter.py --apply             # do the rest
```

`--limit` just caps this run; re-running picks up whatever is left, because
handled dialogs disappear from the list.

### No project files around?

`declutter.py` carries inline PEP 723 metadata, so the single file is enough
anywhere on the machine:

```sh
uv run /path/to/declutter.py --apply
```

Or activate the env and call Python directly:

```sh
source .venv/bin/activate
python declutter.py
```

### Only clean up chats with deleted accounts

If you just want to get rid of the "Deleted Account" conversations that
clutter your list:

```sh
uv run declutter.py --only-deleted-accounts            # preview
uv run declutter.py --only-deleted-accounts --apply    # delete them
```

This selects only 1:1 dialogs where Telegram's peer entity is a deleted
user (`User.deleted`, with a name-based fallback that requires no username).
Everything else — real people, bots, groups, channels — is shown as skipped.

## Interactive picker: choose exactly what to delete

```sh
uv run declutter.py -i              # list first, pick, see the dry-run summary
uv run declutter.py -i --apply      # pick, confirm y/N, then execute
```

The list opens as an arrow-key checklist:

| key | action |
|---|---|
| `↑`/`↓` or `j`/`k` | move |
| `space` | toggle the highlighted dialog |
| `a` | select / deselect all selectable rows |
| `n` | clear selection |
| `s` | show/hide skipped dialogs (deleted-account filter, filters, owned channels…) with the reason they can't be selected |
| `PgUp`/`PgDn`, `g`/`G` | page / jump |
| `enter` | confirm selection |
| `q` / `Esc` | cancel, nothing changed |

Skipped rows are dimmed and can't be ticked. After you hit Enter it prints
the selected list and asks `Proceed with N action(s)? [y/N]` before touching
anything. If stdin/stdout isn't a terminal (or you pass `--plain`), it falls
back to a numbered prompt: `1,3,5-8`, `all`, `none`, `q`.

Combine with the filters: `-i --only-deleted-accounts`, `-i --what channels`,
etc. They narrow the list the picker starts from.

### Only clean up empty chats / channels

For conversations and channels with nothing in them:

```sh
uv run declutter.py --only-empty                     # preview
uv run declutter.py --only-empty --apply             # act on them
uv run declutter.py --only-empty --what channels     # empty channels only
uv run declutter.py -i --only-empty --apply          # review each pick first
```

"Empty" means the dialog's top message is missing or is only a
`MessageService` notice ("You joined", "channel created", title changes,
pins). Any real message — text, photo, sticker, poll — makes it non-empty.
The action is unchanged: private chats get deleted, channels/groups you're
just in get left, owned ones still need `--delete-owned-channels`.

## What each action means

| Dialog | Action | Reversible? |
|---|---|---|
| Private chat (person) | History deleted **for both sides** | No |
| Bot chat | History deleted, chat removed from the list | No |
| Group you're a member of | You leave | Rejoin if public/invited |
| Channel you're a member of | You leave | Rejoin if public |
| Channel/group **you created** | Skipped | Only with `--delete-owned-channels` |
| Saved Messages, id `777000` | Always skipped | — |

## Flags

| Flag | Effect |
|---|---|
| `--counts` | Print totals per kind (private / bot / group / channel) with action breakdown and exit — no listing, no changes. |
| `-i`, `--interactive` | Show the chat list first and pick which dialogs to act on (arrow keys + space, Enter confirms, then asks y/N). Still a dry run unless `--apply`. |
| `--plain` | With `-i`: numbered/range prompt instead of the arrow-key checklist. |
| `--apply` | Actually execute. Without it: preview only. |
| `--only-deleted-accounts` | Act only on 1:1 chats whose peer shows as **Deleted Account**; everything else is skipped. Implies private chats only. |
| `--only-empty` | Act only on dialogs with **no messages of their own** — no top message, or just a service notice like "You joined". Works on chats, groups and channels; combines with `--what`, `--only-deleted-accounts` and `-i`. |
| `--what private\|bots\|groups\|channels\|all` | Limit by kind (default `all`). `private` = 1:1 chats with people, `bots` = bot chats, `groups` includes basic groups and megagroups, `channels` = broadcast channels. |
| `--limit N` | Cap actions this run. |
| `--delay 1.5` | Seconds between actions. Raise it for large cleanups. |
| `--delete-owned-channels` | **Destructive**: deletes channels/groups you own for every member. |
| `--keep-ids 777000,12345` | Never touch these ids. |
| `--skip-archived` | Ignore the Archive folder. |
| `--log declutter.log` | JSONL audit trail (default `declutter.log`). |

## Things worth knowing

- **Private chat deletion is one-way.** The other person loses the history too.
  There is no undo and no export after the fact. If you only want a clean
  inbox, archive instead of delete.
- **Secret chats are invisible to the API.** Delete those in the app.
- **You can't leave a broadcast channel you own** — Telegram only allows
  deleting it or transferring it. That's why owned channels are skipped.
- **Mass actions can be rate-limited.** Telethon auto-waits on `FloodWait`
  (up to 24h here). Going slowly (`--delay 3`, batches of ~100 with `--limit`)
  is the difference between "cleanup" and "temporary restriction".
- **Don't run this on an account you can't afford to lose.** Bulk-leaving is
  not what Telegram's ToS is written around.
- **The session file is your account.** `declutter.session` is a live login
  token. Keep it out of git/sync/backups; delete it when done. If it ever
  leaks: Telegram → Settings → Devices → terminate that session.

## Troubleshooting

- `uv: command not found` → install uv (`brew install uv` or
  `curl -LsSf https://astral.sh/uv/install.sh | sh`).
- `Missing dependency` → run through `uv run declutter.py`, not plain
  `python3` outside the env.
- `Need --api-id and --api-hash` even though `.env` exists → variable names
  must be exactly `TG_API_ID` / `TG_API_HASH` (no spaces around `=` issues
  are handled, but typos aren't); point elsewhere with `TG_ENV_FILE=/path/.env`.
- `AuthKeyUnregisteredError` → session was revoked; delete
  `declutter.session` and log in again.
- `FloodWaitError` in output → the wait exceeded the 24h auto-sleep; just
  re-run later, progress is in the log.
- `ChatAdminRequiredError` on a leave → you're the last owner; handle it in
  the app.
- Some entries fail repeatedly → check `declutter.log` for the error text;
  usually a bot-only chat or a restricted account.
