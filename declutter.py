#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = ["telethon>=1.30"]
# ///
"""
declutter.py - leave/delete every Telegram dialog you no longer want.

SAFETY MODEL
  * Dry-run by default. Nothing is touched until you pass --apply.
  * Private chats: history is revoked for BOTH sides. Irreversible.
  * Groups/channels you are only a member of: you leave them.
  * Channels/groups you OWN: skipped by default, because deleting them
    wipes them for every member. Opt in with --delete-owned-channels.
  * Saved Messages and ids in --keep-ids (default: 777000 = Telegram
    service notifications) are always skipped.

USAGE  (uv provisions Telethon automatically; no pip/venv needed)
  Put TG_API_ID / TG_API_HASH (and optionally TG_PHONE) in .env next to the
  script, or export them in your shell (shell exports win over .env).

  uv run declutter.py --counts                 # preview only
  uv run declutter.py --counts --only-empty    # how many empty dialogs per kind
  uv run declutter.py --limit 2 --apply        # small live test
  uv run declutter.py --apply                  # the real thing
  uv run declutter.py --what channels --apply  # only channels
  uv run declutter.py --what bots --apply      # only chats with bots
  uv run declutter.py --only-deleted-accounts --apply  # only chats with deleted accounts
  uv run declutter.py --only-empty --apply             # only chats/channels with no messages

INTERACTIVE PICKER
  uv run declutter.py -i                             # list first, then dry run on your picks
  uv run declutter.py -i --apply                     # pick, confirm y/N, then execute
  uv run declutter.py -i --plain --apply             # numbered prompt instead of arrow keys
  keys: up/down move, space toggle, a all/none, n none, s show skipped, enter confirm, q cancel
  # or with an activated env:  source .venv/bin/activate && python declutter.py

Get API_ID / API_HASH at https://my.telegram.org -> API development tools.
The first run asks for the login code Telegram sends you (and your 2FA
password if you have one). The session file it creates is a full login
token: keep it private, never commit it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path

try:
    from telethon import TelegramClient, errors, functions, types, utils
    from telethon.tl.types import Channel, Chat, User

    TELEGRAM_IMPORT_ERROR = None
except ModuleNotFoundError as exc:  # keep --help usable without the dependency
    TELEGRAM_IMPORT_ERROR = exc

DEFAULT_KEEP_IDS = "777000"  # Telegram's own service-notification account


def load_env_file(path: Path) -> int:
    """Load KEY=VALUE pairs from a .env file into os.environ.

    Minimal, dependency-free syntax: blank lines and # comments are ignored,
    an optional leading 'export ' is allowed, values may be wrapped in single
    or double quotes, and trailing ' # ...' comments on unquoted values are
    stripped. Real environment variables that are already set (and non-empty)
    take precedence over the file. Returns how many keys were applied.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return 0
    applied = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not key or any(ch.isspace() for ch in key) or not key.replace("_", "").isalnum():
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
            value = value[1:-1]
        else:
            # Strip a trailing comment only when there's whitespace before '#'.
            for marker in (" #", "\t#"):
                if marker in value:
                    value = value.split(marker, 1)[0].rstrip()
                    break
        if not os.environ.get(key):
            os.environ[key] = value
            applied += 1
    return applied


def load_dotenv() -> None:
    """Pick up .env from $TG_ENV_FILE, the current directory, or next to the script."""
    explicit = os.environ.get("TG_ENV_FILE")
    candidates = [Path(explicit)] if explicit else [
        Path.cwd() / ".env",
        Path(__file__).resolve().parent / ".env",
    ]
    for path in candidates:
        load_env_file(path)


ACTION_LABELS = {
    "delete_private": "delete chat (both sides)",
    "leave_group": "leave group",
    "leave_channel": "leave channel",
    "delete_owned": "DELETE for everyone",
    "skip": "skip",
}


def action_label(item: "PlanItem") -> str:
    if item.action == "delete_private" and item.kind == "bot":
        return "delete bot chat"
    return ACTION_LABELS[item.action]


@dataclass
class PlanItem:
    dialog: object
    kind: str
    action: str
    name: str
    reason: str = ""


def display_name(entity) -> str:
    try:
        name = utils.get_display_name(entity) or ""
    except Exception:
        name = ""
    if not name:
        name = getattr(entity, "title", None) or getattr(entity, "username", None) or "(no name)"
    username = getattr(entity, "username", None)
    return f"{name} (@{username})" if username else name


def is_deleted_account(entity) -> bool:
    """True for the placeholder User Telegram keeps when someone deleted their account."""
    if getattr(entity, "deleted", False):
        return True
    # Fallback for layers where the flag is missing: Deleted Account has no
    # last name and no username.
    return (
        getattr(entity, "first_name", None) == "Deleted Account"
        and not getattr(entity, "last_name", None)
        and not getattr(entity, "username", None)
    )


def is_empty_dialog(dialog) -> bool:
    """True when the dialog has no real messages (only a service notice at most)."""
    message = getattr(dialog, "message", None)
    if message is None:
        return True
    # "You joined", "channel created", pinned-message notices etc. are not content.
    return isinstance(message, types.MessageService)


def plan_for(dialog, me_id: int, want: set[str], keep_ids: set[int], delete_owned: bool,
             only_deleted: bool = False, only_empty: bool = False) -> PlanItem:
    ent = dialog.entity
    ident = dialog.id
    name = display_name(ent)

    if isinstance(ent, User):
        if ent.is_self or ident == me_id:
            return PlanItem(dialog, "private", "skip", name, "Saved Messages")
        kind = "bot" if getattr(ent, "bot", False) else "private"
    elif isinstance(ent, Chat):
        kind = "group"
    elif isinstance(ent, Channel):
        kind = "group" if ent.megagroup else "channel"
    else:
        return PlanItem(dialog, "other", "skip", name, f"unsupported entity: {type(ent).__name__}")

    if ident in keep_ids:
        return PlanItem(dialog, kind, "skip", name, "protected by --keep-ids")
    if only_deleted and not (isinstance(ent, User) and is_deleted_account(ent)):
        return PlanItem(dialog, kind, "skip", name, "not a Deleted Account")
    if only_empty and not is_empty_dialog(dialog):
        return PlanItem(dialog, kind, "skip", name, "has messages (not empty)")
    if kind not in want:
        return PlanItem(dialog, kind, "skip", name, f"{kind} not selected by --what")

    if kind in ("private", "bot"):
        return PlanItem(dialog, kind, "delete_private", name)

    if isinstance(ent, Channel) and getattr(ent, "creator", False):
        if not delete_owned:
            return PlanItem(
                dialog, kind, "skip", name,
                "you own it - add --delete-owned-channels to delete for everyone",
            )
        return PlanItem(dialog, kind, "delete_owned", name, "you own it")

    if isinstance(ent, Channel):
        # Megagroups are groups to the user but channels to the API; leaving
        # them must go through channels.LeaveChannelRequest, not DeleteChatUser.
        return PlanItem(dialog, kind, "leave_channel", name)
    return PlanItem(dialog, kind, "leave_group", name)


async def collect_dialogs(client, skip_archived: bool):
    seen = {}
    folders = [0] if skip_archived else [0, 1]
    for folder in folders:
        try:
            async for dialog in client.iter_dialogs(folder=folder):
                seen.setdefault(dialog.id, dialog)
        except errors.RPCError as exc:
            # The archive folder does not exist on every account.
            if folder == 1:
                print(f"  (could not read archive folder: {exc})", file=sys.stderr)
                continue
            raise
    return list(seen.values())


async def perform(client, item: PlanItem) -> None:
    ent = item.dialog.entity
    if item.action == "delete_private":
        # revoke=True removes the history for the other side too.
        await client(functions.messages.DeleteHistoryRequest(peer=ent, max_id=0, revoke=True))
    elif item.action in ("leave_group", "leave_channel"):
        # Dispatch on the entity, not the label: megagroups are groups in the
        # UI but Channel objects in the API, and DeleteChatUserRequest rejects
        # them with ChatIdInvalidError.
        if isinstance(ent, Channel):
            await client(functions.channels.LeaveChannelRequest(channel=ent))
        else:
            await client(
                functions.messages.DeleteChatUserRequest(
                    chat_id=ent.id, user_id=types.InputUserSelf()
                )
            )
    elif item.action == "delete_owned":
        if isinstance(ent, Chat):
            await client(functions.messages.DeleteChatRequest(chat_id=ent.id))
        else:
            await client(functions.channels.DeleteChannelRequest(channel=ent))
    else:
        raise ValueError(f"cannot perform action {item.action!r}")


def print_preview(plan: list[PlanItem]) -> None:
    todo = [p for p in plan if p.action != "skip"]
    print(f"\n{'TYPE':<8} {'ACTION':<24} {'ID':<14} NAME")
    print("-" * 96)
    for item in plan:
        print(
            f"{item.kind:<8} {action_label(item):<24} "
            f"{item.dialog.id:<14} {item.name}"
            + (f"  [{item.reason}]" if item.reason else "")
        )
    print("-" * 96)
    counts = {}
    for item in todo:
        label = action_label(item)
        counts[label] = counts.get(label, 0) + 1
    summary = ", ".join(f"{label}: {n}" for label, n in sorted(counts.items())) or "nothing to do"
    print(f"{len(plan)} dialogs, {len(todo)} actionable -> {summary}")


SELECT_HELP = "up/down move | space toggle | a all/none | n none | s skipped | enter confirm | q cancel"


def _cell_width(ch: str) -> int:
    """Terminal cells one character occupies (0, 1 or 2)."""
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _fit_cells(text: str, width: int) -> str:
    """Clip/pad text to exactly `width` terminal cells, replacing unprintables.

    curses limits addstr by characters while the terminal draws in cells, so
    emoji and wide glyphs can push a row past the right margin; ncurses then
    returns ERR (addnwstr() returned ERR) or wraps badly. Fit by cell width and
    every row stays strictly inside the window.
    """
    if width <= 0:
        return ""
    enc = sys.stdout.encoding or "utf-8"
    out: list[str] = []
    used = 0
    for ch in text:
        if ch in "\r\n\t" or ord(ch) < 32 or ord(ch) == 127:
            ch = " "
        try:
            ch.encode(enc)
        except (UnicodeEncodeError, LookupError):
            ch = "?"
        w = _cell_width(ch)
        if w == 0:
            continue  # drop combining marks rather than mis-align the row
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(out) + " " * (width - used)


def _select_curses(plan: list[PlanItem]) -> list[PlanItem] | None:
    """Arrow-key checklist over the plan. Returns selected items or None if cancelled."""
    import curses

    chosen: set[int] = set()  # indices into plan
    actionable = [i for i, p in enumerate(plan) if p.action != "skip"]

    def _ui(stdscr):
        nonlocal chosen
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        stdscr.keypad(True)
        use_color = False
        try:
            if curses.has_colors():
                curses.start_color()
                try:
                    curses.use_default_colors()
                except curses.error:
                    pass
                curses.init_pair(1, curses.COLOR_GREEN, -1)
                use_color = True
        except curses.error:
            use_color = False

        show_skipped = False
        cursor = 0
        offset = 0
        status = ""

        def visible():
            return list(range(len(plan))) if show_skipped else list(actionable)

        def draw():
            nonlocal offset
            h, w = stdscr.getmaxyx()
            stdscr.erase()
            cols = max(0, w - 1)

            def put(y, text, attr=0):
                if not (0 <= y < h) or cols <= 0:
                    return
                try:
                    stdscr.addstr(y, 0, _fit_cells(text, cols), attr)
                except curses.error:
                    pass  # never let one bad row kill the picker

            if h < 6 or w < 30:
                put(0, "Terminal too small (need 30x6). Press q.")
                try:
                    stdscr.refresh()
                except curses.error:
                    pass
                return 3
            vis = visible()
            rows = h - 3
            cur = min(max(cursor, 0), max(0, len(vis) - 1)) if vis else 0
            if cur < offset:
                offset = cur
            elif cur >= offset + rows:
                offset = cur - rows + 1
            offset = max(0, min(offset, max(0, len(vis) - rows)))
            hidden = len(plan) - len(actionable)
            title = (
                f" Telegram declutter - {len(actionable)} selectable of {len(plan)} dialogs"
                f" | {len(chosen)} selected"
                + ("" if show_skipped else f" | {hidden} skipped hidden (press s)")
            )
            put(0, title, curses.A_BOLD)
            put(1, " " + SELECT_HELP, curses.A_DIM)
            for slot, pos in enumerate(range(offset, min(len(vis), offset + rows))):
                idx = vis[pos]
                item = plan[idx]
                if item.action == "skip":
                    box = "[-]"
                elif idx in chosen:
                    box = "[x]"
                else:
                    box = "[ ]"
                text = f" {box} {item.kind:<8} {action_label(item):<24} {item.name}"
                attr = curses.A_DIM if item.action == "skip" else (
                    curses.color_pair(1) if (idx in chosen and use_color) else 0)
                if pos == cur:
                    attr = curses.A_REVERSE | (curses.A_BOLD if idx in chosen else 0)
                put(2 + slot, text, attr)
            if status:
                msg = " " + status
            elif vis:
                it = plan[vis[cur]]
                msg = (f" {it.name}: cannot select - {it.reason}" if it.action == "skip"
                       else f" {it.name}: {action_label(it)}")
            else:
                msg = " Nothing selectable."
            put(h - 2, "-" * cols, curses.A_DIM)
            put(h - 1, msg, curses.A_BOLD)
            try:
                stdscr.refresh()
            except curses.error:
                pass
            return rows

        while True:
            rows = draw()
            try:
                ch = stdscr.getch()
            except KeyboardInterrupt:
                return False, []
            if ch == -1:
                continue
            vis = visible()
            status = ""
            if ch in (curses.KEY_UP, ord("k")):
                cursor = max(0, cursor - 1)
            elif ch in (curses.KEY_DOWN, ord("j")):
                cursor = min(len(vis) - 1, cursor + 1) if vis else 0
            elif ch == curses.KEY_PPAGE:
                cursor = max(0, cursor - max(1, rows - 1))
            elif ch == curses.KEY_NPAGE:
                cursor = min(len(vis) - 1, cursor + max(1, rows - 1)) if vis else 0
            elif ch in (curses.KEY_HOME, ord("g")):
                cursor = 0
            elif ch in (curses.KEY_END, ord("G")):
                cursor = max(0, len(vis) - 1)
            elif ch == ord(" "):
                if vis:
                    idx = vis[cursor]
                    if plan[idx].action == "skip":
                        status = f"{plan[idx].name}: cannot select - {plan[idx].reason}"
                    elif idx in chosen:
                        chosen.discard(idx)
                    else:
                        chosen.add(idx)
            elif ch == ord("a"):
                act = [i for i in vis if plan[i].action != "skip"]
                if act and all(i in chosen for i in act):
                    chosen.difference_update(act)
                else:
                    chosen.update(act)
            elif ch == ord("n"):
                chosen.clear()
            elif ch == ord("s"):
                cur_item = vis[cursor] if vis else None
                show_skipped = not show_skipped
                nvis = visible()
                cursor = nvis.index(cur_item) if cur_item in nvis else 0
                offset = 0
            elif ch in (10, 13, curses.KEY_ENTER):
                if not chosen:
                    status = "Nothing selected yet - space toggles, a selects all, q quits."
                    continue
                return True, sorted(chosen)
            elif ch in (ord("q"), 27):
                return False, []

    ok, picked = curses.wrapper(_ui)
    return [plan[i] for i in picked] if ok else None


def _select_plain(plan: list[PlanItem]) -> list[PlanItem] | None:
    """Number/range prompt fallback for non-TTY terminals."""
    selectable = [p for p in plan if p.action != "skip"]
    hidden = len(plan) - len(selectable)
    print(f"\n{len(selectable)} selectable dialog(s)"
          + (f", {hidden} skipped hidden" if hidden else ""))
    if not selectable:
        return []
    print(f"{'#':>4}  {'TYPE':<8} {'ACTION':<24} NAME")
    print("-" * 80)
    for n, p in enumerate(selectable, 1):
        print(f"{n:>4}  {p.kind:<8} {action_label(p):<24} {p.name}")
    while True:
        try:
            raw = input("\nSelect #s (e.g. 1,3,5-8 | all | none | q to cancel): ").strip().lower()
        except EOFError:
            return None
        if raw in ("q", "quit", "cancel"):
            return None
        if raw in ("", "none", "0"):
            return []
        if raw in ("all", "*"):
            return selectable
        picked: set[int] = set()
        ok = True
        for part in raw.replace(" ", "").split(","):
            if not part:
                continue
            lo_s, sep, hi_s = part.partition("-")
            if not lo_s.isdigit() or (sep and not hi_s.isdigit()):
                ok = False
                break
            lo = int(lo_s)
            hi = int(hi_s) if sep else lo
            if lo > hi:
                lo, hi = hi, lo
            for n in range(lo, hi + 1):
                if 1 <= n <= len(selectable):
                    picked.add(n - 1)
                else:
                    ok = False
            if not ok:
                break
        if not ok or not picked:
            print("  Invalid selection - use numbers from the list, e.g. 1,4,7-9.")
            continue
        return [selectable[i] for i in sorted(picked)]


def interactive_select(plan: list[PlanItem], plain: bool = False) -> list[PlanItem] | None:
    """Show the list and let the user pick what to act on. None means cancelled."""
    if plain or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return _select_plain(plan)
    try:
        return _select_curses(plan)
    except Exception as exc:  # no curses support / unusable TERM
        print(f"\n(interactive picker unavailable: {type(exc).__name__}: {exc}; "
              "falling back to the numbered prompt)", file=sys.stderr)
        return _select_plain(plan)


def print_counts(plan: list[PlanItem]) -> None:
    """Summary table: dialogs per kind with action breakdown."""
    kinds = ["private", "bot", "group", "channel", "other"]
    rows = []
    for kind in kinds:
        items = [p for p in plan if p.kind == kind]
        if not items:
            continue
        acts: dict[str, int] = {}
        for p in items:
            label = action_label(p)
            acts[label] = acts.get(label, 0) + 1
        actionable = sum(1 for p in items if p.action != "skip")
        rows.append((kind, len(items), actionable,
                     ", ".join(f"{k}: {v}" for k, v in sorted(acts.items()))))
    if not rows:
        print("\nNo dialogs.")
        return
    width = max(8, max(len(r[0]) for r in rows))
    print(f"\n{'KIND':<{width}} {'TOTAL':>6} {'ACTIONABLE':>10}  ACTIONS")
    print("-" * 96)
    for kind, total, actionable, acts in rows:
        print(f"{kind:<{width}} {total:>6} {actionable:>10}  {acts}")
    print("-" * 96)
    print(f"{'TOTAL':<{width}} {sum(r[1] for r in rows):>6} {sum(r[2] for r in rows):>10}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Leave/delete Telegram chats, groups and channels. Dry-run unless --apply.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("USAGE", 1)[1] if "USAGE" in __doc__ else None,
    )
    p.add_argument("--api-id", type=int, default=os.environ.get("TG_API_ID"))
    p.add_argument("--api-hash", default=os.environ.get("TG_API_HASH"))
    p.add_argument("--phone", default=os.environ.get("TG_PHONE"),
                   help="phone number incl. country code; you can also let the prompt ask")
    p.add_argument("--session", default="declutter.session",
                   help="Telethon session file (default: declutter.session)")
    p.add_argument("--what", choices=["all", "private", "bots", "groups", "channels"], default="all",
                   help="which kinds to act on: private = 1:1 chats with people, "
                        "bots = chats with bots (default: all)")
    p.add_argument("--only-deleted-accounts", action="store_true",
                   help="only delete 1:1 chats whose peer is a Deleted Account "
                        "(implies private chats only)")
    p.add_argument("--only-empty", action="store_true",
                   help="only act on dialogs with no messages of their own "
                        "(an optional service notice like 'You joined' still counts as empty)")
    p.add_argument("--counts", action="store_true",
                   help="print how many dialogs there are per kind/action and exit "
                        "(no listing, no changes)")
    p.add_argument("-i", "--interactive", action="store_true",
                   help="show the chat list first and pick which dialogs to act on "
                        "(arrow keys + space, enter to confirm, then asks y/N)")
    p.add_argument("--plain", action="store_true",
                   help="with -i: use a numbered prompt instead of the arrow-key checklist")
    p.add_argument("--apply", action="store_true",
                   help="actually do it; without this flag only a preview is printed")
    p.add_argument("--delete-owned-channels", action="store_true",
                   help="also delete channels/groups you created, for every member")
    p.add_argument("--keep-ids", default=DEFAULT_KEEP_IDS,
                   help=f"comma-separated ids to never touch (default: {DEFAULT_KEEP_IDS})")
    p.add_argument("--skip-archived", action="store_true", help="do not read the archive folder")
    p.add_argument("--limit", type=int, default=0, help="act on at most N dialogs this run")
    p.add_argument("--delay", type=float, default=1.5,
                   help="seconds to sleep between actions (default: 1.5)")
    p.add_argument("--log", default="declutter.log", help="JSONL log of what was done")
    return p


async def run(args) -> int:
    want = {"private", "bot", "group", "channel"} if args.what == "all" else {
        {"private": "private", "bots": "bot", "groups": "group", "channels": "channel"}[args.what]
    }
    if args.only_deleted_accounts:
        want = {"private"}
    keep_ids = {int(x) for x in args.keep_ids.split(",") if x.strip().lstrip("-").isdigit()}

    if not args.api_id or not args.api_hash:
        print("Need --api-id and --api-hash (or TG_API_ID / TG_API_HASH in the environment or .env).", file=sys.stderr)
        print("Create them at https://my.telegram.org -> API development tools.", file=sys.stderr)
        return 2

    client = TelegramClient(
        args.session,
        int(args.api_id),
        args.api_hash,
        flood_sleep_threshold=24 * 60 * 60,  # auto-wait on FloodWait up to a day
    )
    await client.start(phone=args.phone or None)
    me = await client.get_me()
    print(f"Logged in as {display_name(me)} (id {me.id})")

    dialogs = await collect_dialogs(client, args.skip_archived)
    plan = [
        plan_for(d, me.id, want, keep_ids, args.delete_owned_channels,
                 only_deleted=args.only_deleted_accounts, only_empty=args.only_empty)
        for d in dialogs
    ]
    plan.sort(key=lambda i: (i.action == "skip", i.kind, i.name.lower()))

    if args.counts:
        print_counts(plan)
        await client.disconnect()
        return 0

    if args.interactive:
        selected = interactive_select(plan, plain=args.plain)
        if selected is None:
            print("\nCancelled - nothing changed.")
            await client.disconnect()
            return 0
        todo = selected
        if args.limit:
            todo = todo[: args.limit]
        if not todo:
            print("\nNothing selected - nothing changed.")
            await client.disconnect()
            return 0
        print(f"\nSelected {len(todo)} dialog(s):")
        for item in todo:
            print(f"  {item.action:<15} {item.kind:<8} {item.name}")
        if not args.apply:
            print("\nDRY RUN - nothing changed. Re-run with --apply to execute.")
            await client.disconnect()
            return 0
        try:
            answer = input(f"\nProceed with {len(todo)} action(s)? [y/N] ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in ("y", "yes"):
            print("Cancelled - nothing changed.")
            await client.disconnect()
            return 0
    else:
        print_preview(plan)
        todo = [p for p in plan if p.action != "skip"]
        if args.limit:
            todo = todo[: args.limit]

        if not args.apply:
            print("\nDRY RUN - nothing changed. Re-run with --apply to execute.")
            await client.disconnect()
            return 0

        if not todo:
            print("\nNothing to do.")
            await client.disconnect()
            return 0

    if args.delete_owned_channels:
        print("\n!! --delete-owned-channels is ON: owned channels/groups will be wiped for everyone.")
    print(f"\nApplying {len(todo)} action(s)...\n")

    done = failed = 0
    log_path = Path(args.log)
    with log_path.open("a", encoding="utf-8") as logf:
        for idx, item in enumerate(todo, 1):
            print(f"[{idx}/{len(todo)}] {item.action:<15} {item.name}", end=" ... ", flush=True)
            record = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "action": item.action,
                "kind": item.kind,
                "id": item.dialog.id,
                "name": item.name,
            }
            try:
                await perform(client, item)
                done += 1
                record["status"] = "ok"
                print("ok")
            except errors.FloodWaitError as exc:
                # Normally Telethon sleeps for us; this is the >threshold case.
                print(f"flood wait {exc.seconds}s")
                await asyncio.sleep(exc.seconds + 5)
                try:
                    await perform(client, item)
                    done += 1
                    record["status"] = "ok-after-wait"
                    print(f"        retried {item.name}: ok")
                except Exception as retry_exc:  # noqa: BLE001
                    failed += 1
                    record.update(status="error", error=f"{type(retry_exc).__name__}: {retry_exc}")
                    print(f"        retry failed: {retry_exc}")
            except Exception as exc:  # noqa: BLE001 - keep going on per-chat failures
                failed += 1
                record.update(status="error", error=f"{type(exc).__name__}: {exc}")
                print(f"FAILED: {type(exc).__name__}: {exc}")
            logf.write(json.dumps(record, ensure_ascii=False) + "\n")
            logf.flush()
            if args.delay and idx < len(todo):
                await asyncio.sleep(args.delay)

    print(f"\nDone. {done} succeeded, {failed} failed. Log: {log_path.resolve()}")
    if failed:
        print("Failed items are still in your chat list; re-run to retry them.")
    await client.disconnect()
    return 1 if failed else 0


def main() -> int:
    load_dotenv()  # must happen before build_parser reads env-backed defaults
    args = build_parser().parse_args()
    if TELEGRAM_IMPORT_ERROR is not None:
        print(
            'Missing dependency. Install it with:  pip install "telethon>=1.30"',
            file=sys.stderr,
        )
        return 2
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        print("\nInterrupted. Anything already done stays done.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
