"""
NYE party game server.

Run it:   python app.py
TV:       http://<your-ip>:5000/tv
Phones:   scan the QR code on the TV (goes to /play)
Host:     http://<your-ip>:5000/host?key=<HOST_KEY>   (set HOST_KEY in .env)

Everything that guests see is driven by cards.json. State is saved to
state.json after every change, so a restart does not lose the game.

Map of this file (top to bottom):
  Cards        load_cards(): cards.json, re-read when edited, validated
  State        one dict (`state`) guarded by `lock`, saved with save()
  Archive      archive_game() / reset_game(): a finished game moves to archive/<date>/
               (the Past games page reads those folders: /api/host/archive)
  Time         hours_to_midnight() / current_phase() drive card weights
  Dealing      pick_card() chooses the next card, finish() records the result
  Pages + QR   the HTML pages and generated QR images
  Player API   what phones call (/api/me, /api/card/*, ...)
  TV API       /api/tv: everything the big screen shows, in one response
  Host API     /api/host/*: finale, photo hiding, players
               (the midnight finale also switches itself on: check_midnight())

Adding a card type (full checklist in DEVELOPMENT.md):
  1. tools/check_cards.py  add the name to CARD_TYPES (and any new fields)
  2. pages/play.html       add a handler function and list it in drawCard()
  3. app.py                api_respond() / api_photo() decide how it is scored
  4. cards.json            use it, then run: python tools/check_cards.py
  5. tests/test_game.py    add a test for it
"""

import io
import json
import math
import os
import random
import re
import secrets
import shutil
import socket
import sys
import threading
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import qrcode
from flask import Flask, abort, jsonify, request, send_file, send_from_directory
from PIL import Image, ImageOps
from werkzeug.middleware.proxy_fix import ProxyFix

from tools.check_cards import validate as validate_cards

BASE = os.path.dirname(os.path.abspath(__file__))
PAGES = os.path.join(BASE, "pages")
ASSETS = os.path.join(PAGES, "assets")  # pictures (sprites) the pages can show
# Everything the game writes while running (state.json, uploads/) goes in
# DATA_DIR. Override with GAME_DATA_DIR; the tests point it at a temp folder
# so they can never touch a real game.
DATA_DIR = os.environ.get("GAME_DATA_DIR", BASE)
UPLOADS = os.path.join(DATA_DIR, "uploads")
STATE_FILE = os.path.join(DATA_DIR, "state.json")
# A copy of the save from up to a minute ago, in case state.json gets damaged.
BACKUP_FILE = os.path.join(DATA_DIR, "state.backup.json")
# Finished games are kept here, one dated folder each (see archive_game()).
ARCHIVE = os.path.join(DATA_DIR, "archive")
CARDS_FILE = os.environ.get("CARDS_FILE", os.path.join(BASE, "cards.json"))
os.makedirs(UPLOADS, exist_ok=True)

# The host page's password. It is never written in the code: set HOST_KEY in
# .env (see .env.example). With no key set, each start makes up a random one,
# so a server that lost its settings is locked rather than open to a guess.
HOST_KEY = os.environ.get("HOST_KEY")
if not HOST_KEY:
    HOST_KEY = secrets.token_hex(4)
    print(f"HOST_KEY is not set. Using a random host key for this run: {HOST_KEY}", file=sys.stderr)
PORT = int(os.environ.get("PORT", "5000"))
TZ = ZoneInfo(os.environ.get("TZ_NAME", "America/Denver"))
# For testing you can fake the countdown, e.g. MIDNIGHT_ISO=2026-10-16T00:00:00
MIDNIGHT_ISO = os.environ.get("MIDNIGHT_ISO")
# How long the mascot stays on the TV saying a guest's caption (a newer caption replaces it sooner).
MASCOT_LINE_SECONDS = 180

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
lock = threading.RLock()

# Photo upload limits. A phone photo is a few MB; anything over this is
# refused before it is even read (Flask answers 413, see too_big()).
MAX_UPLOAD_MB = 20
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024
# A small file can unpack into a gigantic picture (a 20 KB PNG can need 1 GB
# of memory), so we also check the picture's size before unpacking it.
# JPEGs (normal phone photos) are unpacked at reduced size, which is cheap,
# so they may be bigger; other formats are unpacked in full.
MAX_JPEG_PIXELS = 60_000_000  # 60 megapixels: bigger than any phone camera
MAX_OTHER_PIXELS = 20_000_000  # screenshots and drawings are far smaller
Image.MAX_IMAGE_PIXELS = MAX_JPEG_PIXELS  # Pillow's own safety net


# --------------------------------------------------------------------------
# Cards (re-read from disk whenever cards.json changes, so you can edit live)
# --------------------------------------------------------------------------
_cards_cache = {"mtime": 0, "bad_mtime": None, "data": None, "errors": []}


def load_cards():
    """Return the parsed cards.json, re-reading it whenever the file changes.

    If a saved edit has mistakes (see tools/check_cards.py) we keep serving
    the last good version and print what is wrong once, instead of crashing
    the game in the middle of the party. With no earlier good version (the
    very first load) there is nothing to fall back on, so we raise.
    """
    mtime = os.path.getmtime(CARDS_FILE)
    if mtime not in (_cards_cache["mtime"], _cards_cache["bad_mtime"]):
        try:
            with open(CARDS_FILE, encoding="utf-8") as f:
                data = json.load(f)
            errors, warnings = validate_cards(data, assets_dir=ASSETS)
        except (OSError, ValueError) as exc:  # includes JSON syntax errors
            data, errors, warnings = None, [f"could not read cards.json: {exc}"], []
        if errors:
            _cards_cache.update(bad_mtime=mtime, errors=errors)
            keeping = "keeping the last good version" if _cards_cache["data"] else "no earlier version"
            print(f"\ncards.json has errors ({keeping}):")
            for e in errors:
                print(f"  - {e}")
        else:
            _cards_cache.update(mtime=mtime, bad_mtime=None, data=data, errors=[])
            for w in warnings:
                print(f"cards.json warning: {w}")
    if _cards_cache["data"] is None:
        raise RuntimeError("cards.json has problems:\n  - " + "\n  - ".join(_cards_cache["errors"]))
    return _cards_cache["data"]


def settings():
    return load_cards().get("settings", {})


def card_by_id(card_id):
    for c in load_cards()["cards"]:
        if c["id"] == card_id:
            return c
    return None


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------
def fresh_state():
    return {
        "players": {},  # pid -> {name, points, seen, current, joined}
        "history": [],  # every completed / declined / bonus event
        "assigned": {},  # card_id -> times handed out
        "photos": [],  # uploaded pictures
        "poll_answers": [],  # every poll card answer, in order (for the archive's Polls list)
        "finale": False,  # False, "midnight" (Happy New Year) or "thanks" (host ended early)
        "midnight_done": False,  # the midnight backup (archive and start fresh) has run
        "last_call": False,  # the host tapped Last call: the game is in its "late" phase
        "mascot_line": None,  # latest caption for the TV mascot: {text, name, pid, t}
        # Players the host removed (e.g. a prankster). Kept, not deleted, so a
        # mistake can be looked up in state.json and the archive.
        "removed_players": {},
        "joining_closed": False,  # the host stopped new players from joining
        # Things worth showing on the TV besides photos: haikus, card answers
        # with a "tv_line", "Who said it?" results, streaks. See add_moment().
        "tv_moments": [],
        "best_of_awarded": False,  # the vote cards' winners got their point (when the finale started)
        # Things that went wrong, counted (never the answers themselves), for the
        # host page: see count_problem() and note_refusals().
        "problems": {"refused": {}, "upload_failed": {}, "server_errors": 0},
    }


# Shown on the host page when something went wrong with the save file, so
# the host hears about it during the party instead of afterwards.
save_problem = None
last_backup = 0.0  # when save() last copied state.json to BACKUP_FILE


def load_state():
    """Read the saved game (state.json), or start a new one if there is none.

    If state.json can't be read (cut off by a full disk, a bad copy, a typo
    from editing it by hand), it is renamed to state.json.broken-<time>
    rather than overwritten, and the backup copy is used instead. Starting
    empty and saving over it would lose everyone's scores for good."""
    global save_problem
    for path in (STATE_FILE, BACKUP_FILE):
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                s = json.load(f)
            base = fresh_state()
            base.update(s)
            if path == BACKUP_FILE:
                save_problem = "The save file was damaged, so the game was restored from the backup (up to a minute old)."
                print("WARNING: " + save_problem, file=sys.stderr)
            return base
        except Exception as e:
            broken = f"{path}.broken-{int(time.time())}"
            os.replace(path, broken)
            print(f"WARNING: could not read {path} ({e}). Kept it as {broken}.", file=sys.stderr)
    return fresh_state()


def save():
    """Write the game to state.json. Call while holding lock.

    Writes to a temporary file first and then swaps it in, so a crash
    mid-write never leaves a half-written state.json. About once a minute the
    previous good save is copied to state.backup.json first.

    If saving fails (disk full, out of quota), the game keeps running from
    memory and the host page shows a warning, rather than every guest's
    phone getting an error."""
    global save_problem, last_backup
    try:
        if os.path.exists(STATE_FILE) and time.time() - last_backup > 60:
            shutil.copyfile(STATE_FILE, BACKUP_FILE)
            last_backup = time.time()
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, STATE_FILE)
        if save_problem and save_problem.startswith("Saving failed"):
            save_problem = None  # it works again
    except OSError as e:
        save_problem = (
            f"Saving failed ({e}). The game is still running, but a restart now would lose progress."
        )
        print("WARNING: " + save_problem, file=sys.stderr)


state = load_state()


# --------------------------------------------------------------------------
# Archive (a finished game is kept, never thrown away)
# --------------------------------------------------------------------------
def today():
    """Today's real date in the party's time zone (only used to name archive folders)."""
    return datetime.now(TZ).date()


def archive_game():
    """Save the current game into archive/<date>/. Call while holding lock.

    The folder gets state.json (players, every card result, poll answers
    included), the photos, and the cards.json that was used, so an old game
    can still be read later. Returns the folder name, or None if the game is
    empty (so pressing Reset twice does not leave empty folders behind)."""
    photos = [n for n in os.listdir(UPLOADS) if n.endswith(".jpg")]
    played = state["players"] or state["history"]
    if not (played or photos):
        return None
    # Two games on one day get 2026-12-31 and 2026-12-31-2.
    name, n = today().isoformat(), 2
    while os.path.exists(os.path.join(ARCHIVE, name)):
        name, n = f"{today().isoformat()}-{n}", n + 1
    folder = os.path.join(ARCHIVE, name)
    os.makedirs(os.path.join(folder, "uploads"))
    # Write the record first and move the photos last: if anything fails
    # part-way, the live game is still complete.
    with open(os.path.join(folder, "state.json"), "w", encoding="utf-8") as f:
        json.dump(state, f)
    if os.path.exists(CARDS_FILE):
        shutil.copy(CARDS_FILE, os.path.join(folder, "cards.json"))
    for photo in photos:
        shutil.move(os.path.join(UPLOADS, photo), os.path.join(folder, "uploads", photo))
    return name


def reset_game():
    """Archive the current game, then start an empty one. Returns the archive folder name (or None)."""
    with lock:
        name = archive_game()
        state.clear()
        state.update(fresh_state())
        save()
    return name


# Archive folder names are a date, plus -2, -3... for more games that day.
# Checking the shape also stops a made-up name from reaching other folders.
ARCHIVE_NAME = re.compile(r"\d{4}-\d{2}-\d{2}(-\d+)?")


def hour_label(hour):
    """A clock hour (0-23) as a range: 22 -> "10–11pm", 23 -> "11pm–midnight", 11 -> "11am–noon"."""

    def h12(h):
        h %= 24
        return "midnight" if h == 0 else "noon" if h == 12 else f"{h % 12}{'am' if h < 12 else 'pm'}"

    start, end = h12(hour), h12(hour + 1)
    if start[-2:] == end[-2:] and start[:-2].isdigit() and end[:-2].isdigit():
        start = start[:-2]  # "10–11pm", not "10pm–11pm"
    return f"{start}–{end}"


def party_stats(game):
    """Headline numbers for a game (live or archived): for the finale and the recap."""
    done = [h for h in game["history"] if h["result"] == "done"]
    by_hour = {}
    for h in done:
        hour = datetime.fromtimestamp(h["t"], TZ).hour
        by_hour[hour] = by_hour.get(hour, 0) + 1
    busiest = max(by_hour, key=by_hour.get) if by_hour else None
    by_card = {}
    for h in done:
        if h["card_id"]:
            by_card[h["prompt"]] = by_card.get(h["prompt"], 0) + 1
    # Votes: vote cards played, plus (in games from before vote cards) the old best-of votes.
    old_votes = game.get("vote_log", []) + ([game["vote"]] if game.get("vote") else [])
    votes = sum(len(v["votes"]) for v in old_votes)
    votes += sum(1 for h in done if (card_by_id(h["card_id"]) or {}).get("type") == "best_of")
    return {
        "tasks": len(done),
        "photos": len(game["photos"]),
        "haikus": sum(1 for h in done if (card_by_id(h["card_id"]) or {}).get("type") == "haiku"),
        "votes": votes,
        "busiest_hour": hour_label(busiest) if busiest is not None else None,
        "busiest_hour_tasks": by_hour.get(busiest, 0),
        "top_card": max(by_card, key=by_card.get) if by_card else None,
    }


RECAP_SLOT_MINUTES = 15


def local_clock(t, fmt):
    return datetime.fromtimestamp(t, TZ).strftime(fmt)


def game_recap(game):
    """A look back at a finished game, for the archive page: when it was busy,
    how many guests were still playing, which cards were loved or skipped,
    and a highlight for each guest. Names and times only, no answers."""
    hist = [h for h in game["history"] if h["result"] in ("done", "declined", "bonus")]
    out = {"stats": party_stats(game), "timeline": [], "loved": [], "skipped": [], "guests": []}
    if not hist:
        return out
    # Timeline: tasks done, and guests doing anything, per 15 minutes.
    slot = RECAP_SLOT_MINUTES * 60
    start = int(hist[0]["t"] // slot * slot)
    slots = {}
    for h in hist:
        s = slots.setdefault(int((h["t"] - start) // slot), {"tasks": 0, "guests": set()})
        s["guests"].add(h["pid"])
        if h["result"] == "done":
            s["tasks"] += 1
    for i in range(max(slots) + 1):
        s = slots.get(i, {"tasks": 0, "guests": set()})
        out["timeline"].append(
            {"at": local_clock(start + i * slot, "%-I:%M"), "tasks": s["tasks"], "guests": len(s["guests"])}
        )
    # Loved and skipped cards (needs at least 3 results to say anything).
    cards = {}
    for h in hist:
        if h["card_id"] and h["result"] in ("done", "declined"):
            c = cards.setdefault(h["card_id"], {"prompt": h["prompt"], "done": 0, "skipped": 0})
            c["done" if h["result"] == "done" else "skipped"] += 1
    rated = [dict(c, total=c["done"] + c["skipped"]) for c in cards.values() if c["done"] + c["skipped"] >= 3]
    out["loved"] = sorted(rated, key=lambda c: (-c["done"] / c["total"], -c["done"]))[:5]
    by_skips = sorted(rated, key=lambda c: (-c["skipped"] / c["total"], -c["skipped"]))
    out["skipped"] = [c for c in by_skips if c["skipped"]][:5]
    # Each guest: tasks, photos, longest streak, favourite category, first and last activity.
    photos = {}
    for ph in game["photos"]:
        photos[ph["pid"]] = photos.get(ph["pid"], 0) + 1
    for pid, p in game["players"].items():
        mine = [h for h in hist if h["pid"] == pid]
        if not mine:
            continue
        streak = best = 0
        cats = {}
        for h in mine:
            if h["result"] == "done":
                streak += 1
                best = max(best, streak)
                cats[h["category"]] = cats.get(h["category"], 0) + 1
            elif h["result"] == "declined":
                streak = 0
        out["guests"].append(
            {
                "name": p["name"],
                "points": p["points"],
                "tasks": sum(1 for h in mine if h["result"] == "done"),
                "photos": photos.get(pid, 0),
                "best_streak": best,
                "favorite": max(cats, key=cats.get) if cats else None,
                "first": local_clock(mine[0]["t"], "%-I:%M%p").lower(),
                "last": local_clock(mine[-1]["t"], "%-I:%M%p").lower(),
            }
        )
    out["guests"].sort(key=lambda g: -g["points"])
    return out


def read_archive(name):
    """The saved state of one past game, or None if there is no such game."""
    if not ARCHIVE_NAME.fullmatch(name or ""):
        return None
    try:
        with open(os.path.join(ARCHIVE, name, "state.json"), encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, ValueError):
        return None
    game = fresh_state()  # so a game saved by older code still has every key
    game.update(saved)
    return game


def archive_names():
    """Past games, newest first (-10 sorts after -9, not after -1)."""
    if not os.path.isdir(ARCHIVE):
        return []
    names = [n for n in os.listdir(ARCHIVE) if ARCHIVE_NAME.fullmatch(n)]
    return sorted(names, key=lambda n: (n[:10], int(n[11:] or 1)), reverse=True)


def archive_polls(game):
    """Every poll of a past game with its answers: [{question, kind, answers: [{name, value}]}].

    Poll cards are rebuilt from poll_answers. Games from before poll cards
    had host polls instead: a current poll and a poll log, read here too."""
    names = {pid: p["name"] for pid, p in game["players"].items()}
    polls, seen = [], set()
    old_polls = game.get("poll_log", []) + ([game["poll"]] if game.get("poll") else [])
    for poll in old_polls:
        seen.add(poll["id"])
        answers = [{"name": names.get(pid, "?"), "value": v} for pid, v in poll["answers"].items()]
        polls.append(
            {"question": poll["question"], "kind": poll["kind"], "t": poll.get("t"), "answers": answers}
        )
    older = {}
    for a in game.get("poll_answers", []):
        if a["poll_id"] not in seen:
            poll = older.setdefault(
                a["poll_id"],
                {"question": a["question"], "kind": a.get("kind", "text"), "t": a["t"], "latest": {}},
            )
            poll["latest"][a["pid"]] = {
                "name": a["name"],
                "value": a["value"],
            }  # a later answer replaces an earlier one
    for poll in older.values():
        polls.append(
            {
                "question": poll["question"],
                "kind": poll["kind"],
                "t": poll["t"],
                "answers": list(poll["latest"].values()),
            }
        )
    return sorted(polls, key=lambda p: p["t"] or 0)


# --------------------------------------------------------------------------
# Time of night
# --------------------------------------------------------------------------
def hours_to_midnight():
    """Hours until the next midnight (negative after it, on Jan 1).

    Set MIDNIGHT_ISO=2026-12-31T22:00:00 (in TZ_NAME) to fake the clock."""
    now = datetime.now(TZ)
    if MIDNIGHT_ISO:
        target = datetime.fromisoformat(MIDNIGHT_ISO).replace(tzinfo=TZ)
    elif now.month == 1 and now.day == 1:
        target = datetime(now.year, 1, 1, tzinfo=TZ)
    else:
        target = datetime(now.year + 1, 1, 1, tzinfo=TZ)
    return (target - now).total_seconds() / 3600


def check_midnight():
    """The midnight backup. Call while holding lock.

    The host normally ends the game from the host page. If a game that began
    before midnight is still on the server at midnight (running, or ended
    but never reset), it is archived and a fresh, empty game starts, so
    nothing is lost and tomorrow starts clean. Runs on the first page
    request after midnight (the TV asks every few seconds).

    A game that only began after midnight (say the host pressed Reset on
    New Year's Day) is left alone."""
    if state["midnight_done"] or hours_to_midnight() > 0:
        return
    midnight = time.time() + hours_to_midnight() * 3600  # when midnight was, as a timestamp
    began_before = any(p.get("joined", midnight) < midnight for p in state["players"].values()) or any(
        h["t"] < midnight for h in state["history"]
    )
    if began_before:
        archive_game()
        state.clear()
        state.update(fresh_state())
    state["midnight_done"] = True
    save()


def finale_kind():
    # Older saved games stored True, which meant the midnight finale.
    return "thanks" if state["finale"] == "thanks" else "midnight"


# ---- Phases: where the game is, by progress rather than by the clock ----
# The party plays in the daytime and ends whenever the host says, so the
# phases follow the game itself:
#   early  until the party has done EARLY_TASKS_PER_PLAYER tasks per player
#          (a slow or late-starting crowd stays in the warm-up cards longer)
#   mid    after that
#   late   once the host taps Last call, or in the last LATE_BACKUP_HOURS
#          before midnight (the backup end of the game)
EARLY_TASKS_PER_PLAYER = 3
LATE_BACKUP_HOURS = 0.75


def tasks_done():
    """Tasks finished tonight by players still in the game."""
    return sum(1 for h in state["history"] if h["result"] == "done" and h["pid"] in state["players"])


def current_phase():
    if state.get("last_call") or hours_to_midnight() < LATE_BACKUP_HOURS:
        return "late"
    players = len(state["players"])
    if not players or tasks_done() < EARLY_TASKS_PER_PLAYER * players:
        return "early"
    return "mid"


# --------------------------------------------------------------------------
# Handing out cards
# --------------------------------------------------------------------------
def pick_card(pid, first=False):
    """Choose the player's next card and store it as p["current"].

    A player sees every card once before any repeats. Chance = the card's
    weight for the current phase of the night (cards.json "weights"), divided
    by (1 + 0.5 x times it has already been handed out), which spreads the
    deck evenly across guests.

    first=True (just joined): only "starter" cards, so nobody's first task is
    "put your phone in a box for 15 minutes"."""
    p = state["players"][pid]
    # "paused": true takes a card out of the deck without deleting it.
    pool = [c for c in load_cards()["cards"] if not c.get("paused")]
    # A "who said it?" card can only be dealt once there is something to
    # quote (see who_said_it_quote). Early in the night there usually isn't,
    # so those cards sit out of the deck until there is.
    quotes = {}
    for c in pool:
        if c["type"] == "who_said_it":
            quote = who_said_it_quote(pid, c)
            if quote:
                quotes[c["id"]] = quote
    pool = [c for c in pool if c["type"] != "who_said_it" or c["id"] in quotes]
    # Same for "ask someone about ..." cards: they wait until another guest
    # has said what they wish someone would ask them about.
    asks = {}
    for c in pool:
        if c["type"] == "ask_about":
            target = ask_about_target(pid, c)
            if target:
                asks[c["id"]] = target
    pool = [c for c in pool if c["type"] != "ask_about" or c["id"] in asks]
    # A vote card ("vote for the best selfie") waits until its category has
    # enough entries that aren't this guest's own; then it shows a random few.
    ballots = {}
    for c in pool:
        if c["type"] == "best_of":
            others = [e for e in best_of_entries(c["of"]) if e["pid"] != pid]
            if len(others) >= best_of_min(c):
                ballots[c["id"]] = random.sample(others, min(len(others), c.get("show", BEST_OF_SHOWN)))
    pool = [c for c in pool if c["type"] != "best_of" or c["id"] in ballots]
    # A "guess the average" card waits until enough guests have answered the
    # card it averages (e.g. 10 ages), so the average means something.
    pool = [
        c
        for c in pool
        if c.get("grade") != "average_answer" or average_answer(c["of"])[1] >= c.get("min_answers", 10)
    ]
    unseen = [c for c in pool if c["id"] not in p["seen"]]
    if not unseen:  # they have seen everything: start over...
        # ...except "once" cards they already did (like "Send Albert $1"),
        # which stay remembered so they never come back.
        p["seen"] = {
            cid: result
            for cid, result in p["seen"].items()
            if result == "done" and (card_by_id(cid) or {}).get("once")
        }
        unseen = [c for c in pool if c["id"] not in p["seen"]] or pool
    phase = current_phase()
    ctx = deal_context()
    if first:
        starters = [c for c in unseen if c.get("starter") and c.get("weights", {}).get(phase, 1) > 0]
        if starters:  # no starter cards in cards.json? then any card will do
            unseen = starters
    # The mode of the card they had last ("talk", "me", ...), so two "go talk
    # to someone" cards rarely come back to back.
    last = next((h for h in reversed(state["history"]) if h["pid"] == pid), None)
    last_mode = card_mode(card_by_id(last["card_id"]) or {}) if last else None
    weights = [deal_weight(c, phase, last_mode, ctx) for c in unseen]
    if sum(weights) == 0:
        weights = [1] * len(unseen)
    card = random.choices(unseen, weights)[0]

    extra = {}
    if card["type"] == "draw":
        extra["thing"] = random.choice(load_cards().get("draw_things", ["something silly"]))
    if card["type"] == "who_said_it":
        extra = quotes[card["id"]]
        # Remember which answer this guest was shown, so they never get the
        # same quote twice (even if they skip it).
        p.setdefault("quotes_seen", []).append(extra["history_index"])
    if card["type"] == "ask_about":
        extra = asks[card["id"]]
        # Never send the same guest to ask about the same answer twice.
        p.setdefault("asks_seen", []).append(extra["history_index"])
    if card["type"] == "best_of":
        # Names stay on the server, so guests vote for the entry, not the person.
        extra = {
            "entries": [{k: e[k] for k in ("key", "url", "lines") if k in e} for e in ballots[card["id"]]]
        }
    p["current"] = {"card_id": card["id"], "assigned_at": time.time(), "started_at": None, "extra": extra}
    state["assigned"][card["id"]] = state["assigned"].get(card["id"], 0) + 1
    return p["current"]


# ---- Card modes: what kind of thing the player is being asked to do ----
# The phone shows the mode as a coloured banner at the top of each card, so a
# player in a noisy room can tell at a glance whether to answer for
# themselves or go and talk to someone. Worked out from the card's type and
# category, so cards.json needs nothing new.
#   "me"   About you: answer for yourself
#   "talk" Social: find someone and ask them
#   "tap"  polls, trivia, guesses, votes, "Who said it?": tap an answer
#   "do"   everything else: photos, drawing, challenges, sensors, Crispy
TALK_AFTER_TALK = 0.3  # a "talk" card right after another "talk" card is this much as likely

# ---- Dynamic weights: deal more of what the game is short of ----
# Worked out fresh each time a card is dealt (deal_context()), from how many
# players there are and what they have done so far. The host page shows the
# current boosts (dealing_report()).
ABOUT_YOU_PER_PLAYER = 2  # About-you answers per player before that boost fades
ABOUT_YOU_SHORT = 2  # About-you cards are this much likelier while answers are short
ABOUT_YOU_LATE = 0.5  # ...and this much in the late phase (people are winding down)
PHOTO_CLOSE = 3  # a photo card whose vote category is 1-2 entries from unlocking
PHOTO_STARTING = 2  # ...whose category is further off
PHOTO_PLENTY = 0.6  # ...whose category already has plenty (BEST_OF_PLENTY past what it needs)
BEST_OF_PLENTY = 4
VOTE_LATE = 2  # vote cards in the late phase: votes need to happen before the finale
VOTE_NEEDS_VOTES = 3  # a vote card (once dealt, it has unlocked) while its category is short of votes
VOTES_PER_PLAYER = 1 / 3  # ...short means fewer votes than this per player (15 players: 5 votes)
TAP_LATE = 0.7  # polls and trivia in the late phase (photos and talking make better TV then)
SMALL_PARTY = 8  # fewer players than this: vote categories unlock one entry sooner
NEEDS_A_CROWD = {"birth_month": 10}  # card: players it needs to be likely (else x0.3)
AVERAGE_SOURCE_BOOST = 5  # "How old are you?" while "guess the average age" still waits for answers


def best_of_min(card):
    """Entries (not counting the voter's own) a vote card needs before it's dealt.
    One fewer at a small party, where 3 entries per category is a lot to ask."""
    need = card.get("min_entries", BEST_OF_MIN)
    if len(state["players"]) < SMALL_PARTY:
        need = max(2, need - 1)
    return need


def deal_context():
    """What the dynamic weights need to know, worked out once per deal.
    Call while holding lock."""
    players = len(state["players"])
    cards = load_cards()["cards"]
    about_ids = {c["id"] for c in cards if c.get("category") == "About you"}
    about_answers = sum(
        1
        for h in state["history"]
        if h["card_id"] in about_ids and h["result"] == "done" and h["pid"] in state["players"]
    )
    # Each photo card's boost, from how close its vote category is to unlocking.
    photo_boost = {}
    for c in best_of_cards():
        if c.get("paused"):
            continue
        have, need = len(best_of_entries(c["of"])), best_of_min(c) + 1  # +1: voters never see their own
        if have >= need + BEST_OF_PLENTY:
            boost = PHOTO_PLENTY
        elif have >= need:
            boost = 1
        elif need - have <= 2:
            boost = PHOTO_CLOSE
        else:
            boost = PHOTO_STARTING
        for source in best_of_sources(c["of"]):  # every photo card that feeds this vote
            photo_boost[source] = boost
    # Vote cards whose category doesn't have many votes yet. (A vote card is
    # only in the deck once its category has unlocked; see pick_card().)
    votes_short = {
        c["id"]
        for c in best_of_cards()
        if sum(best_of_votes(c).values()) < VOTES_PER_PLAYER * max(players, 1)
    }
    # The question a "guess the average" card averages (the age card), while
    # that card is still waiting for enough answers. (Playtest: without this,
    # a 15-player game rarely collected enough ages to unlock the guess.)
    average_sources = {
        c["of"]
        for c in cards
        if c.get("grade") == "average_answer"
        and not c.get("paused")
        and average_answer(c["of"])[1] < c.get("min_answers", 10)
    }
    return {
        "players": players,
        "votes_short": votes_short,
        "average_sources": average_sources,
        "about_short": about_answers < ABOUT_YOU_PER_PLAYER * max(players, 1),
        "about_answers": about_answers,
        "photo_boost": photo_boost,
    }


def card_mode(card):
    """ "me", "talk", "tap" or "do" for a card (see above)."""
    if card.get("type") in ("poll", "trivia", "best_of", "who_said_it") or card.get("grade"):
        return "tap"
    if card.get("category") == "About you":
        return "me"
    if card.get("category") == "Social":
        return "talk"
    return "do"


def deal_weight(card, phase, last_mode=None, ctx=None):
    """How likely a card is to be dealt next, compared with the others.

    Starts from the card's own "weights" for the phase (cards.json), then
    the dynamic boosts above. ctx comes from deal_context(); without it the
    dynamic part is skipped (handy in tests)."""
    w = card.get("weights", {}).get(phase, 1)
    mode = card_mode(card)
    if mode == "talk" and last_mode == "talk":
        w *= TALK_AFTER_TALK
    if mode == "me":
        if ctx and ctx["about_short"]:
            w *= ABOUT_YOU_SHORT
        if phase == "late":
            w *= ABOUT_YOU_LATE
    if phase == "late":
        if card.get("type") == "best_of":
            w *= VOTE_LATE
        elif card.get("type") in ("poll", "trivia") and "weights" not in card:
            w *= TAP_LATE
    if ctx and card["id"] in ctx["average_sources"]:
        w *= AVERAGE_SOURCE_BOOST
    if ctx and card["id"] in ctx["votes_short"]:
        w *= VOTE_NEEDS_VOTES  # turn the entries we have into votes
    if ctx:
        # Photos to fill vote categories, but not at Last call: a late photo
        # has little time left to collect votes.
        if phase != "late":
            w *= ctx["photo_boost"].get(card["id"], 1)
        crowd = NEEDS_A_CROWD.get(card["id"])
        if crowd and ctx["players"] < crowd:
            w *= 0.3
    # Cards that have already been handed out a lot get a little less likely,
    # which spreads the deck evenly across guests.
    w = w / (1 + 0.5 * state["assigned"].get(card["id"], 0))
    return max(w, 0)


def to_hashtag(text):
    """ "finally learn guitar" -> "#FinallyLearnGuitar" (for cards with "hashtag": true).
    Keeps letters and digits, capitalises each word, drops spaces and
    punctuation. A "#" the guest typed is fine too. Same as toHashtag() in play.html."""
    words = re.findall(r"[^\W_]+", str(text))
    return "#" + "".join(w[0].upper() + w[1:] for w in words)[:60]


def word_limit_problem(answer, card):
    """The message to show if a text answer breaks the card's word limits
    ("min_words" / "max_words" in cards.json), or None if it's fine.
    The phone shows the same advice as you type; this is the final say."""
    words = len(answer.split())
    low, high = card.get("min_words"), card.get("max_words")
    plural = "" if words == 1 else "s"
    if low and high and low == high and words != low:
        return f"That's {words} word{plural}. It needs exactly {low}."
    if high and words > high:
        if high == 1:
            return f"That's {words} words. Keep it to one word, no spaces."
        return f"That's {words} words. Trim it to {high}."
    if low and words < low:
        return f"That's {words} word{plural}. It needs at least {low}."
    return None


def average_answer(card_id):
    """Average of everyone's answers to a number card, e.g. the "age" card.
    Returns (average, how many guests answered); (None, 0) if nobody has.

    Each guest counts once: if somebody answered twice, only their latest
    answer is used. Used by "guess the average" cards (grade "average_answer")."""
    latest = {}
    for h in state["history"]:
        if h["card_id"] == card_id and h["result"] == "done" and h["pid"] in state["players"]:
            try:
                latest[h["pid"]] = float(h["answer"])
            except (TypeError, ValueError):
                continue
    if not latest:
        return None, 0
    return sum(latest.values()) / len(latest), len(latest)


def ask_about_target(pid, card):
    """Pick another guest's answer for an "ask someone about ..." card.

    Looks at answers to the card's "from" text card (e.g. "What do you wish
    someone would ask you about?") by guests still at the party, never the
    player's own and never one they were already sent to ask about. Answers
    that fewer guests have been sent to ask about come first, so everyone who
    answered gets asked. Returns {"history_index", "name", "answer"}, or None
    when there's nobody to ask yet."""
    already = set(state["players"][pid].get("asks_seen", []))
    sent = {}  # history index -> how many guests were already sent to ask about it
    for q in state["players"].values():
        for i in q.get("asks_seen", []):
            sent[i] = sent.get(i, 0) + 1
    candidates = [
        i
        for i, h in enumerate(state["history"])
        if h["card_id"] == card.get("from")
        and h["result"] == "done"
        and h.get("answer")
        and h["pid"] != pid
        and h["pid"] in state["players"]
        and i not in already
    ]
    if not candidates:
        return None
    random.shuffle(candidates)
    i = min(candidates, key=lambda i: sent.get(i, 0))
    h = state["history"][i]
    return {"history_index": i, "name": state["players"][h["pid"]]["name"], "answer": h["answer"]}


def who_said_it_quote(pid, card):
    """Pick an answer another guest typed, for a "who said it?" card.

    Looks through the history for answers to the text cards listed in the
    card's "from" (cards.json). Skips the player's own answers and any quote
    they were already shown. Returns None if there is nothing to ask yet:
    the card needs a quote plus at least one other guest's name to offer as a
    wrong choice, so it only works once three people have joined.

    The result goes in p["current"]["extra"]. It holds the right answer
    (author), which public_card() keeps off the phone so nobody can peek."""
    sources = set(card.get("from", []))
    already = set(state["players"][pid].get("quotes_seen", []))
    candidates = [
        i
        for i, h in enumerate(state["history"])
        if h["card_id"] in sources
        and h["result"] == "done"
        and h["pid"] != pid
        and h.get("answer")
        and h["pid"] in state["players"]
        and i not in already
    ]
    random.shuffle(candidates)
    for i in candidates:
        h = state["history"][i]
        author = state["players"][h["pid"]]["name"]
        # Wrong choices: up to 3 other guests (never the guesser, who knows
        # what they wrote). Two guests with the same name would make the
        # buttons ambiguous, so each name appears only once.
        names = {author.lower()}
        decoys = []
        others = [q["name"] for opid, q in state["players"].items() if opid not in (pid, h["pid"])]
        random.shuffle(others)
        for name in others:
            if name.lower() not in names and len(decoys) < 3:
                names.add(name.lower())
                decoys.append(name)
        if not decoys:
            continue  # nobody to mix in yet; try another quote
        choices = [author, *decoys]
        random.shuffle(choices)
        return {
            "history_index": i,
            "quote": h["answer"],
            "asked": h["prompt"],  # the card the quote answered, for context
            # The quoted card's "quiz" sentence with the answer filled in, if it has one.
            "question": quiz_question(card_by_id(h["card_id"]), h["answer"]),
            "choices": choices,
            "author": author,
        }
    return None


def quiz_question(source, answer):
    """A "Who said it?" question built from the quoted card's "quiz" sentence,
    e.g. "Who's never going to eat {answer}?" + "Olives" gives
    "Who's never going to eat olives?". None if the card has no sentence
    (the card's usual prompt is used instead).

    "quiz_lowercase": true lowercases the answer's first letter, because it
    sits in the middle of a sentence ("olives", not "Olives"). Cards whose
    answers are often names (places, songs) leave it off. A first word in
    capitals (IKEA, NYC) or "I" is never changed. A full stop or comma at the end
    is dropped so the sentence still ends in "?"."""
    if not source or not source.get("quiz"):
        return None
    text = answer.strip().rstrip(".,;:!")
    first = text.split(" ")[0]
    acronym = len(first) > 1 and first.isupper()  # IKEA, NYC: leave as typed ("A" is just a word)
    if source.get("quiz_lowercase") and first[:1].isupper() and not acronym and first != "I":
        text = text[0].lower() + text[1:]
    return source["quiz"].replace("{answer}", text)


def render_prompt(card, cur):
    text = card["prompt"]
    text = text.replace("{albert_handle}", settings().get("albert_handle", ""))
    text = text.replace("{thing}", cur.get("extra", {}).get("thing", "something"))
    # "Who said it?": a question made from the answer itself, if the quoted
    # card has a "quiz" sentence; otherwise the prompt, with {asked} = the
    # question the quoted guest was answering.
    if card["type"] == "who_said_it" and cur.get("extra", {}).get("question"):
        return cur["extra"]["question"]
    text = text.replace("{asked}", cur.get("extra", {}).get("asked", "this"))
    if card["type"] == "ask_about":  # "Find {name} and ask them about this: “{answer}”"
        text = text.replace("{name}", cur.get("extra", {}).get("name", "someone"))
        text = text.replace("{answer}", cur.get("extra", {}).get("answer", ""))
    return text


def public_card(p):
    cur = p.get("current")
    if not cur:
        return None
    card = card_by_id(cur["card_id"])
    if not card:
        return None
    out = {
        "id": card["id"],
        "type": card["type"],
        "category": card["category"],
        "mode": card_mode(card),  # me / talk / tap / do: the banner at the top of the card
        "prompt": render_prompt(card, cur),
        "hint": card.get("hint", ""),
        "points": card.get("points", 1),
        "placeholder": card.get("placeholder", ""),
        "camera": card.get("camera", "environment"),
        "minutes": card.get("minutes"),
        "range": card.get("range"),  # [lowest, highest] for some number cards
        "min_words": card.get("min_words"),  # word limits for some text cards
        "max_words": card.get("max_words"),
        "claim_bonus": card.get("claim_bonus"),  # label for an honor-system +1 checkbox
        "target": card.get("target"),  # compass cards: the place to point at (+ optional declination)
        # Sensor games (see cards.json): tilt_carry, face_down, stop_clock
        "seconds": card.get("seconds"),
        "max_tilt": card.get("max_tilt"),
        "target_seconds": card.get("target_seconds"),
        "hide_after": card.get("hide_after"),
        "hashtag": card.get("hashtag"),  # turn the answer into a #Hashtag
        "options": card.get("options"),  # poll and trivia cards: the buttons to pick from
        "started_at": cur.get("started_at"),
    }
    if card["type"] == "timer" and cur.get("started_at"):
        out["ready_at"] = cur["started_at"] + card["minutes"] * 60
    if card["type"] == "best_of":
        # The photos or haikus to pick from (their keys stay on the server).
        out["entries"] = [
            {k: e[k] for k in ("url", "lines") if k in e} for e in cur.get("extra", {}).get("entries", [])
        ]
    if card["type"] == "who_said_it":
        extra = cur.get("extra", {})
        # Only the quote and the names. "author" (the right answer) stays on the server.
        out["quote"] = extra.get("quote", "")
        out["asked"] = extra.get("asked", "")
        # True when the quote is already in the question, so the phone doesn't repeat it.
        out["quote_in_prompt"] = bool(extra.get("question"))
        out["choices"] = extra.get("choices", [])
    if card.get("image"):
        out["image"] = "/assets/" + card["image"]
    return out


def ensure_current(p, pid):
    """Make sure the player has a valid card (cards.json may have changed:
    a card that was removed or paused is swapped for a new one)."""
    cur = p.get("current")
    if state["finale"]:
        return
    card = card_by_id(cur["card_id"]) if cur else None
    if not card or card.get("paused"):
        pick_card(pid)


TV_MOMENTS_KEPT = 40  # older moments are dropped from state.json (they've been shown)
STREAKS = (3, 5, 8, 12, 20)  # tasks in a row (no skips) that get a shout-out on the TV
TASK_MILESTONES = (25, 50, 100, 150, 200, 300, 400, 500)  # "Ann completed task #100 of the night!"
PHOTO_MILESTONES = (10, 25, 50, 100, 150, 200)


def add_moment(pid, kind, text="", **extra):
    """Queue something for the TV to show. Call while holding lock.

    kind is "line" (one sentence, e.g. from a card's "tv_line"), "haiku"
    (extra lines=[...]), "poll" (a poll card's tally: question, bars, total),
    or "streak" / "milestone" (shown in the ticker, not full screen).
    The TV shows each new one once; see playSpotlight() in tv.html."""
    p = state["players"][pid]
    moment = {
        "id": uuid.uuid4().hex[:8],
        "kind": kind,
        "pid": pid,
        "name": p["name"],
        "text": text,
        "t": time.time(),
    }
    moment.update(extra)
    state["tv_moments"].append(moment)
    del state["tv_moments"][:-TV_MOMENTS_KEPT]


def tv_line(card, name, answer):
    """A card's "tv_line" with {name} and {answer} filled in.

    Plain replace(), not format(): a guest typing { or } in an answer must
    not break anything."""
    return card["tv_line"].replace("{name}", name).replace("{answer}", str(answer or ""))


def flat_points():
    """True when every task counts 1 point ("flat_points" in cards.json settings).
    Then a card's own "points" and every bonus are ignored; a great result
    (a bullseye, a perfect stop, a vote card win) gets a TV shout-out instead."""
    return bool(settings().get("flat_points"))


def finish(pid, card, result, answer=None, photo_id=None, bonus=0, note=None, brag=None, screen=None):
    """Record the outcome of a card and give the player their next one.

    bonus: extra points for a great result. brag: the same great result as a
    sentence for the TV ("🎯 Bullseye! Ann ..."). With flat points the bonus is
    ignored and the brag goes on the TV instead, in place of the card's tv_line.

    note: a short message for the phone's pop-up. Write it plain: a "+2 bonus!"
    or "You're going up on the TV!" is added here. screen: a result screen for
    the phone instead of a pop-up (see result_screen()); "tv" is filled in here."""
    p = state["players"][pid]
    cur = p.get("current") or {}
    flat = flat_points()
    if result != "done":
        points = 0
    elif flat:
        points = 1
    else:
        points = card.get("points", 1) + bonus
    shout_out = bool(flat and result == "done" and brag and bonus > 0)
    if note and result == "done" and bonus > 0:
        note += " You're going up on the TV!" if shout_out else f" +{bonus} bonus!"
    p["points"] += points
    p["seen"][card["id"]] = result
    if result == "done":
        # Doing a card earns back the right to skip straight away.
        p.pop("skip_ready_at", None)
    state["history"].append(
        {
            "t": time.time(),
            "pid": pid,
            "name": p["name"],
            "card_id": card["id"],
            "category": card["category"],
            "prompt": render_prompt(card, cur),
            "result": result,
            "answer": answer,
            "photo": photo_id,
            "points": points,
            # Seconds from being dealt the card to finishing it (for "typical time" on the prompts page).
            "took": round(time.time() - cur["assigned_at"])
            if result == "done" and cur.get("assigned_at")
            else None,
        }
    )
    # Streak: cards done in a row. A skip resets it.
    p["streak"] = p.get("streak", 0) + 1 if result == "done" else 0
    if p["streak"] in STREAKS:
        add_moment(pid, "streak", f"is on a {p['streak']}-task streak!")
    # Does this answer go on the TV? (The phone says so.)
    on_tv = shout_out or bool(result == "done" and card.get("tv_line"))
    if shout_out:
        add_moment(pid, "line", brag)
    elif result == "done" and card.get("tv_line"):
        add_moment(pid, "line", tv_line(card, p["name"], answer))
    if result == "done":
        total = sum(1 for h in state["history"] if h["result"] == "done")
        if total in TASK_MILESTONES:
            add_moment(pid, "milestone", f"completed task #{total} of the night! 🎉")
    p["current"] = None
    if not state["finale"]:
        pick_card(pid)
    save()
    out = {"ok": True, "points_earned": points, "note": note, "on_tv": on_tv}
    if screen:
        out["result"] = {**screen, "tv": bool(screen.get("tv") or on_tv)}
    return out


def result_screen(cat, headline, main="", detail="", stat="", tone="good", **extra):
    """A result screen for the phone, shown after answering instead of a pop-up,
    for cards where the outcome is the fun part (polls, trivia, guesses, scores).

    cat: the small label on top. headline: "Right! ✅", "Off by 12"... main: the
    result in a sentence. detail: one more line (a fact). stat: how others did.
    tone: "good", "miss" or "neutral" (sets the headline colour). extra: "quote"
    (shown in quotes), "bars" and "mine" (a poll's tally), "tv" (goes on the TV),
    "tv_note" (a different line about the TV)."""
    return {
        "cat": cat,
        "headline": headline,
        "main": main,
        "detail": detail,
        "stat": stat,
        "tone": tone,
        **extra,
    }


def add_event(pid, text, points):
    """Award points that are not tied to a card (today: winning a vote card category, at the finale).
    It goes in the history, so the ticker shows it too."""
    p = state["players"][pid]
    p["points"] += points
    state["history"].append(
        {
            "t": time.time(),
            "pid": pid,
            "name": p["name"],
            "card_id": None,
            "category": "Bonus",
            "prompt": text,
            "result": "bonus",
            "answer": None,
            "photo": None,
            "points": points,
        }
    )


def skip_wait(p):
    """Whole seconds before this player may skip again (0 = they can now).

    Skipping is free once, but a second skip in a row has to wait
    (settings.skip_wait_seconds). Without this, the best strategy was to
    skip every card that takes effort and farm the quick ones."""
    return max(0, math.ceil(p.get("skip_ready_at", 0) - time.time()))


def get_player(pid):
    p = state["players"].get(pid)
    if not p:
        abort(404, description="unknown_player")
    return p


# --------------------------------------------------------------------------
# Pages
# --------------------------------------------------------------------------
@app.get("/")
def index():
    return send_from_directory(PAGES, "play.html")


@app.get("/play")
def play_page():
    return send_from_directory(PAGES, "play.html")


@app.get("/tv")
def tv_page():
    return send_from_directory(PAGES, "tv.html")


@app.get("/host")
def host_page():
    check_host()
    return send_from_directory(PAGES, "host.html")


@app.get("/prompts")
def prompts_page():
    # Host only: it lists every card and how each is going tonight.
    check_host()
    return send_from_directory(PAGES, "prompts.html")


@app.get("/archive")
def archive_page():
    # Host only: past games include photos the host hid from the TV.
    check_host()
    return send_from_directory(PAGES, "archive.html")


@app.get("/archive/photos/<name>/<path:file>")
def archive_photo(name, file):
    check_host()
    if not ARCHIVE_NAME.fullmatch(name):
        abort(404)
    return send_from_directory(os.path.join(ARCHIVE, name, "uploads"), file, max_age=PHOTO_CACHE_SECONDS)


# Photo files get a random name and are never changed, so browsers may keep
# them. Without this, every page that redraws its photos (the host panel
# every 4 seconds, the TV) asks the server about each one again.
PHOTO_CACHE_SECONDS = 7 * 24 * 3600


@app.get("/photos/<path:name>")
def photo_file(name):
    return send_from_directory(UPLOADS, name, max_age=PHOTO_CACHE_SECONDS)


@app.get("/favicon.ico")
def favicon():
    # Browsers ask for /favicon.ico on their own (e.g. when showing an /api
    # page or a photo), so answer with the disco ball. A PNG works fine here.
    return send_from_directory(ASSETS, "favicon.png", mimetype="image/png")


@app.get("/assets/<path:name>")
def asset_file(name):
    return send_from_directory(ASSETS, name)  # refuses paths that climb out of the folder


@app.get("/api/config")
def api_config():
    mascot = settings().get("mascot")
    return jsonify(
        {
            "party_name": settings().get("party_name", "Party Game"),
            "mascot": f"/assets/{mascot}" if mascot else None,
        }
    )


def check_host():
    key = request.headers.get("X-Host-Key") or request.args.get("key")
    if key != HOST_KEY:
        abort(403)


# --------------------------------------------------------------------------
# QR codes
# --------------------------------------------------------------------------
def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def base_url():
    env = os.environ.get("BASE_URL")
    if env:
        return env.rstrip("/")
    host = request.host
    if host.startswith("localhost") or host.startswith("127.0.0.1"):
        return f"http://{lan_ip()}:{PORT}"
    return request.host_url.rstrip("/")


def qr_response(url):
    """PNG of a QR code for `url`. Never cached: the join address depends on
    this machine's current address."""
    img = qrcode.make(url, box_size=12, border=2)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    resp = send_file(buf, mimetype="image/png")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/qr/join.png")
def qr_join():
    return qr_response(base_url() + "/play")


# --------------------------------------------------------------------------
# Player API
# --------------------------------------------------------------------------
@app.post("/api/join")
def api_join():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()[:20]
    if not name:
        return jsonify({"error": "Please enter a name"}), 400
    with lock:
        if state["joining_closed"]:
            return jsonify({"error": "The game isn't taking new players right now. Ask the host."}), 403
        pid = uuid.uuid4().hex[:10]
        state["players"][pid] = {
            "name": name,
            "points": 0,
            "seen": {},
            "current": None,
            "joined": time.time(),
        }
        pick_card(pid, first=True)
        save()
    return jsonify({"pid": pid})


@app.get("/api/me")
def api_me():
    pid = request.args.get("pid", "")
    with lock:
        p = state["players"].get(pid)
        if not p:
            return jsonify({"error": "unknown_player"}), 404
        # Phones ask every second or two, so this says who's still playing.
        # (Not saved on its own: it rides along with the next save.)
        p["last_seen"] = time.time()
        check_midnight()
        ensure_current(p, pid)
        # Place on the leaderboard (ties share a place), for the finale screen.
        rank = 1 + sum(1 for other in state["players"].values() if other["points"] > p["points"])
        return jsonify(
            {
                "name": p["name"],
                "points": p["points"],
                "card": None if state["finale"] else public_card(p),
                "flat_points": flat_points(),  # every task 1 point: the phone says "tasks"
                "finale": bool(state["finale"]),
                "finale_kind": finale_kind(),
                "rank": rank,
                "skip_wait": skip_wait(p),
                "now": time.time(),
            }
        )


def current_card_or_400(pid, card_id):
    p = get_player(pid)
    cur = p.get("current")
    if not cur or cur["card_id"] != card_id:
        abort(400, description="That card has changed. Pull to refresh.")
    return p, cur, card_by_id(card_id)


@app.post("/api/card/respond")
def api_respond():
    data = request.get_json(silent=True) or {}
    pid, card_id = data.get("pid"), data.get("card_id")
    action = data.get("action")
    answer = data.get("answer")
    with lock:
        p, cur, card = current_card_or_400(pid, card_id)
        if action == "decline":
            wait = skip_wait(p)
            if wait:
                return jsonify({"error": f"You can skip again in {wait}s."}), 400
            p["skip_ready_at"] = time.time() + settings().get("skip_wait_seconds", 20)
            return jsonify(finish(pid, card, "declined"))

        t = card["type"]
        bonus, note, brag, screen = 0, None, None, None  # brag: a great result, as a sentence for the TV
        name = p["name"]
        if t in ("photo", "draw"):
            return jsonify({"error": "This one needs a photo."}), 400

        if t == "timer":
            if not cur.get("started_at"):
                return jsonify({"error": "Press Start first."}), 400
            if time.time() < cur["started_at"] + card["minutes"] * 60:
                return jsonify({"error": "Not yet! The timer is still running."}), 400

        if t in ("tilt_carry", "face_down", "stop_clock"):
            # The phone runs these games and sends one number. Nobody can
            # check it, but it has to make sense for the game.
            try:
                value = float(answer)
            except (TypeError, ValueError):
                value = -1
            if t == "tilt_carry":
                # The biggest tilt during a walk that didn't spill.
                if not 0 <= value <= card.get("max_tilt", 25):
                    return jsonify({"error": "Carry it all the way without spilling first."}), 400
                answer = str(round(value))
                if value <= SMOOTH_CARRY_DEGREES:
                    bonus = 1
                    note = f"Nice and steady! You never tipped it more than {round(value)}°."
                    brag = f"🥂 {name} carried the champagne without tipping it more than {round(value)}°"
                else:
                    note = f"No spills! The most you tipped it was {round(value)}°."
                screen = result_screen(
                    "Champagne carry",
                    "Nice and steady! 🥂" if bonus else "No spills! 🥂",
                    main=f"The most you tipped the glass was {round(value)}°.",
                )
            elif t == "face_down":
                # How long it stayed face down; must be the whole time.
                if value < card.get("seconds", 60):
                    return jsonify({"error": "That wasn't the whole time yet. Try again!"}), 400
                answer = str(round(value))
                note = "You went a whole minute without your phone."
            else:
                # When they stopped the clock, in seconds.
                if not 0 < value < 120:
                    return jsonify({"error": "Start the clock and stop it first."}), 400
                answer = f"{value:.2f}"
                off = abs(value - card.get("target_seconds", 10))
                target_s = card.get("target_seconds", 10)
                if off <= STOP_CLOCK_BONUS_SECONDS:
                    bonus = 2
                    note = f"Perfect timing! You stopped at {value:.2f}s, only {off:.2f}s off."
                    brag = f"⏱️ Perfect timing! {name} stopped the clock at {value:.2f} seconds"
                else:
                    note = f"You stopped at {value:.2f}s, {off:.2f}s off."
                screen = result_screen(
                    "Stop the clock",
                    "Perfect timing! ⏱️" if bonus else f"Off by {off:.2f}s",
                    main=f"You stopped at {value:.2f} seconds. The target was {target_s:g} seconds.",
                    tone="good" if bonus else "neutral",
                )

        if t == "compass":
            # The phone works out how far off the guest was, in degrees (0 to
            # 180), from its own location and compass. Their location never
            # leaves the phone: only this number is sent.
            try:
                off = float(answer)
            except (TypeError, ValueError):
                off = -1
            if not 0 <= off <= 180:
                return jsonify({"error": "Point your phone and tap Lock it in first."}), 400
            off = round(off)
            answer = str(off)
            target = card.get("target", {}).get("name", "it")
            if off <= COMPASS_BULLSEYE:
                bonus = 2
                note = f"Bullseye! Only {off}° off {target}."
                brag = f"🎯 Bullseye! {name} pointed within {off}° of {target}"
            else:
                note = f"You were {off}° off {target}."
            screen = result_screen(
                target,
                "Bullseye! 🎯" if bonus else f"Off by {off}°",
                main=f"You pointed {off}° away from {target}.",
                tone="good" if bonus else "neutral",
            )

        if t == "haiku":
            # The phone sends the three lines as a list. Syllables are only
            # counted on the phone (counting them is guesswork, so the phone
            # warns instead of refusing); here we just insist on three lines.
            lines = answer if isinstance(answer, list) else []
            lines = [str(line or "").strip()[:HAIKU_LINE_CHARS] for line in lines]
            if len(lines) != 3 or not all(lines):
                return jsonify({"error": "A haiku needs all three lines."}), 400
            answer = " / ".join(lines)  # stored and quoted as "line one / line two / line three"
            note = "Thanks! Watch for your haiku on the TV."
            # Shown without the poet's name: haikus are also "Who said it?" quotes.
            add_moment(pid, "haiku", lines=lines)

        if t == "poll":
            # The phone sends the option tapped, word for word.
            if answer not in card["options"]:
                return jsonify({"error": "Tap one of the answers."}), 400
            # Also kept in poll_answers, so the archive can list the night's polls.
            state["poll_answers"].append(
                {
                    "t": time.time(),
                    "poll_id": card["id"],
                    "question": card["prompt"],
                    "kind": "choice",
                    "pid": pid,
                    "name": p["name"],
                    "value": answer,
                }
            )
            tally_before = poll_tally(card)
            same = dict(tally_before["bars"])[answer]  # guests who already picked this one
            tally = {
                "bars": [[o, n + (o == answer)] for o, n in tally_before["bars"]],
                "total": tally_before["total"] + 1,
            }
            screen = result_screen(
                "Poll · so far",
                card["prompt"],
                stat=(
                    f"You're the first to pick {answer}."
                    if not same
                    else f"You and {same} other{'s' if same > 1 else ''} picked {answer}."
                ),
                tone="neutral",
                tv_note="Results will be shown on the TV.",  # the tally, every few votes
                bars=tally["bars"],
                mine=answer,
            )
            result = finish(pid, card, "done", answer=answer, note="Thanks for voting!", screen=screen)
            if tally["total"] % POLL_TV_EVERY == 0:
                # Every few answers the TV shows the running tally (no names).
                add_moment(pid, "poll", question=card["prompt"], bars=tally["bars"], total=tally["total"])
                save()
            result["poll"] = {"question": card["prompt"], **tally}  # the tally on its own
            return jsonify(result)

        if t == "best_of":
            # The phone sends the position of the entry tapped (0, 1, 2...).
            entries = (cur.get("extra") or {}).get("entries", [])
            try:
                pick = int(answer)
            except (TypeError, ValueError):
                pick = -1
            if not 0 <= pick < len(entries):
                return jsonify({"error": "Tap the one you like best."}), 400
            key = entries[pick]["key"]
            votes = best_of_votes(card).get(key, 0) + 1  # this vote included
            screen = result_screen(
                f"Best {card['label']}",
                "Vote counted! 🗳️",
                main=f"That one has {votes} vote{'s' if votes > 1 else ''} so far.",
                detail="The winners are shown on the TV when the game ends.",
                tone="neutral",
            )
            return jsonify(finish(pid, card, "done", answer=key, note="Vote counted!", screen=screen))

        if t == "trivia":
            # The phone sends the option tapped, word for word.
            if answer not in card["options"]:
                return jsonify({"error": "Tap one of the answers."}), 400
            right = answer == card["answer"]
            # How tonight's guests did on this one (this answer included).
            tries = [
                h
                for h in state["history"]
                if h["card_id"] == card["id"] and h["result"] == "done" and h["pid"] in state["players"]
            ]
            got_it = sum(1 for h in tries if h["answer"] == card["answer"]) + right
            tried = len(tries) + 1
            screen = result_screen(
                "Trivia",
                "Right! ✅" if right else "Not quite ❌",
                main=f"{card['prompt']} {card['answer']}.",
                detail=card.get("fact", ""),
                stat=f"{got_it} of {tried} player{'s' if tried > 1 else ''} got it right so far.",
                tone="good" if right else "miss",
            )
            # A wrong answer still finishes the card (it counts as played) but,
            # without flat points, earns nothing, like a wrong "Who said it?" guess.
            result = finish(
                pid,
                card,
                "done",
                answer=answer,
                bonus=0 if right else -card.get("points", 1),
                note="Right!" if right else f"Not quite: it's {card['answer']}.",
                screen=screen,
            )
            result["trivia"] = {
                "question": card["prompt"],
                "right": right,
                "answer": card["answer"],
                "fact": card.get("fact", ""),
                "got_it": got_it,
                "tried": tried,
            }
            return jsonify(result)

        if t in ("text", "number", "gforce"):
            answer = str(answer or "").strip()[:60]
            if not answer:
                return jsonify({"error": "Please enter an answer."}), 400

        if t == "text":
            problem = word_limit_problem(answer, card)
            if problem:
                return jsonify({"error": problem}), 400
            if card.get("hashtag"):
                answer = to_hashtag(answer)
                if answer == "#":
                    return jsonify({"error": "Type some words to turn into a hashtag."}), 400

        if card.get("claim_bonus") and data.get("claimed") is True:
            # Honor system: the guest ticked e.g. "I guessed it before asking".
            bonus += 1
            brag = f"🔮 {name} guessed it before asking: {answer}"

        if t == "who_said_it":
            # The phone sends the position of the button tapped (0, 1, 2...).
            extra = cur.get("extra") or {}
            choices = extra.get("choices", [])
            try:
                pick = int(answer)
            except (TypeError, ValueError):
                pick = -1
            if not 0 <= pick < len(choices):
                return jsonify({"error": "Tap one of the names."}), 400
            answer = choices[pick]
            # On the TV either way: a right guess is a detective moment, a
            # wrong one a win for the writer, which rewards fun answers.
            quote = extra["quote"]
            if answer == extra["author"]:
                add_moment(pid, "line", f"🕵️ {p['name']} knew {extra['author']} wrote “{quote}”")
            else:
                add_moment(pid, "line", f"🎭 {extra['author']} fooled {p['name']} with “{quote}”")
            if answer == extra["author"]:
                note = f"Yes! {extra['author']} wrote that."
            else:
                # A wrong guess still finishes the card (it counts as played),
                # but takes away the card's points so it earns nothing.
                bonus = -card.get("points", 1)
                note = f"Nope, it was {extra['author']}!"
            right = answer == extra["author"]
            screen = result_screen(
                "Who said it?",
                "Got it! 🕵️" if right else "Fooled you! 🎭",
                main=f"{extra['author']} wrote that."
                if right
                else f"It was {extra['author']}, not {answer}.",
                tone="good" if right else "miss",
                quote=quote,
                tv=True,  # both outcomes go on the TV (above)
            )

        if t in ("number", "gforce"):
            try:
                value = float(answer)
            except ValueError:
                return jsonify({"error": "That needs to be a number."}), 400
            if "range" in card:
                # e.g. [1, 120] on the age card, so a joke answer of 999
                # can't wreck the average everyone else is guessing.
                low, high = card["range"]
                if not low <= value <= high:
                    return jsonify({"error": f"Pick a number from {low:g} to {high:g}."}), 400
            if card.get("grade") == "minutes_to_midnight":
                actual = hours_to_midnight() * 60
                diff = abs(value - actual)
                note = f"It's {round(actual)} minutes to midnight. You were off by {round(diff)}."
                if diff <= 10:
                    bonus = 2
                    brag = f"⏳ {name} guessed the minutes to midnight within 10"
                screen = result_screen(
                    "Minutes to midnight",
                    "So close! ⏳" if bonus else f"Off by {round(diff)} minutes",
                    main=f"You guessed {value:g}. It's {round(actual)} minutes to midnight.",
                    tone="good" if bonus else "neutral",
                )
            elif card.get("grade") == "average_answer":
                actual, count = average_answer(card["of"])
                if actual is None:  # only if answers vanished since dealing; just accept it
                    note = "Thanks!"
                else:
                    diff = abs(value - actual)
                    note = f"The real average is {actual:.1f} ({count} players answered). You were off by {diff:.1f}."
                    if diff <= 2:
                        bonus = 2
                        brag = f"🎂 {name} guessed the party's average age within 2 years"
                    screen = result_screen(
                        "Guess the average",
                        "So close! 🎂" if bonus else f"Off by {diff:.1f}",
                        main=f"You guessed {value:g}. The real average is {actual:.1f}.",
                        stat=f"From {count} players' answers.",
                        tone="good" if bonus else "neutral",
                    )
            elif t == "gforce":
                note = f"{value:.2f} g recorded!"
                best = max(
                    (
                        float(h["answer"])
                        for h in state["history"]
                        if h["card_id"] == card["id"] and h["result"] == "done"
                    ),
                    default=0,
                )
                if value > best:
                    add_moment(pid, "line", f"💪 New G-force record: {p['name']} hit {value:.2f} g!")

        if card.get("mascot_caption"):
            # This card writes the mascot's line: the TV shows it in a speech bubble
            # for MASCOT_LINE_SECONDS, or until the next guest answers this card.
            state["mascot_line"] = {"text": answer, "name": p["name"], "pid": pid, "t": time.time()}
            note = "Crispy will say it on the TV."
        return jsonify(
            finish(pid, card, "done", answer=answer, bonus=bonus, note=note, brag=brag, screen=screen)
        )


@app.post("/api/card/start")
def api_start():
    data = request.get_json(silent=True) or {}
    with lock:
        p, cur, card = current_card_or_400(data.get("pid"), data.get("card_id"))
        if card["type"] == "timer" and not cur.get("started_at"):
            cur["started_at"] = time.time()
            save()
        return jsonify({"ok": True})


@app.post("/api/card/photo")
def api_photo():
    pid = request.form.get("pid")
    card_id = request.form.get("card_id")
    answer = (request.form.get("answer") or "")[:40] or None
    upload = request.files.get("file")
    if not upload:
        return jsonify({"error": "No photo received."}), 400
    with lock:
        p, cur, card = current_card_or_400(pid, card_id)
        if card["type"] not in ("photo", "draw"):
            return jsonify({"error": "This card does not take a photo."}), 400

    # Unpack and shrink the photo *without* holding the lock. It takes a
    # moment, and holding the lock would freeze every other phone and the TV.
    try:
        img = shrink_photo(upload.stream)
    except PhotoTooBig:
        return jsonify({"error": "That picture is too large. Try a normal photo."}), 400
    except Exception:
        return jsonify({"error": "Could not read that image. Try another."}), 400

    with lock:
        # Check again: they might have skipped or finished the card meanwhile.
        p, cur, card = current_card_or_400(pid, card_id)
        photo_id = uuid.uuid4().hex[:10]
        img.save(os.path.join(UPLOADS, photo_id + ".jpg"), "JPEG", quality=82)
        state["photos"].append(
            {
                "id": photo_id,
                "pid": pid,
                "name": p["name"],
                "card_id": card_id,
                "prompt": render_prompt(card, cur),
                "file": photo_id + ".jpg",
                "t": time.time(),
                "status": "hidden" if settings().get("approve_photos") else "visible",
            }
        )
        if len(state["photos"]) in PHOTO_MILESTONES:
            add_moment(pid, "milestone", f"took photo #{len(state['photos'])} of the night! 📸")
        return jsonify(finish(pid, card, "done", answer=answer, photo_id=photo_id))


class PhotoTooBig(Exception):
    pass


def shrink_photo(stream):
    """Read an uploaded picture and return it shrunk to fit 900x900, upright.

    Image.open() only reads the file's header, so we learn the picture's
    size before unpacking any pixels, and refuse giant ones (PhotoTooBig)."""
    try:
        img = Image.open(stream)
    except Image.DecompressionBombError:  # Pillow's own check caught a really huge one
        raise PhotoTooBig() from None
    width, height = img.size
    limit = MAX_JPEG_PIXELS if img.format == "JPEG" else MAX_OTHER_PIXELS
    if width * height > limit:
        raise PhotoTooBig()
    # For JPEGs, unpack at roughly 1800px instead of full size: several times
    # faster and lighter, and we shrink to 900px anyway.
    img.draft("RGB", (1800, 1800))
    img = ImageOps.exif_transpose(img).convert("RGB")
    img.thumbnail((900, 900))
    return img


SMOOTH_CARRY_DEGREES = 10  # champagne carry: never tilting more than this earns +1
STOP_CLOCK_BONUS_SECONDS = 0.1  # stop the clock: this close to the target earns +2
COMPASS_BULLSEYE = 15  # degrees: this close to the target earns a +2 bonus (indoor compasses wobble)
HAIKU_LINE_CHARS = 50  # per line; a 7-syllable line is rarely over 40 characters


# --------------------------------------------------------------------------
# TV API
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# Party pulse and problem counts, for the host page
# --------------------------------------------------------------------------
ACTIVE_SECONDS = 60  # a phone that checked in within this long counts as active
STUCK_MINUTES = 20  # holding the same card this long suggests it's confusing or a bad fit
PULSE_BUCKETS = 6  # the trend covers this many 10-minute slots (the last hour)
# Refusals that aren't a sign of a confusing card, so they aren't counted.
NOT_CONFUSION = ("That card has changed", "You can skip again", "This one needs a photo")


def count_problem(kind, key, reason=None):
    """Count something that went wrong (never what the guest typed). Call while holding lock."""
    problems = state["problems"]
    if kind == "server_errors":
        problems["server_errors"] += 1
        return
    bucket = problems[kind].setdefault(key, {})
    bucket[reason] = bucket.get(reason, 0) + 1


@app.after_request
def note_refusals(response):
    """Count answers and uploads the server turned away, per card, with the reason.

    Done here, after every request, so each refusal in api_respond and
    api_photo is counted without touching them. Only the error message is
    kept (it never contains the answer). Also printed to the server log."""
    if response.status_code not in (400, 413) or request.path not in ("/api/card/respond", "/api/card/photo"):
        return response
    try:
        reason = (response.get_json(silent=True) or {}).get("error") or "refused"
    except Exception:
        reason = "refused"
    if reason.startswith(NOT_CONFUSION):
        return response
    if request.path == "/api/card/photo":
        card_id = request.form.get("card_id") if response.status_code != 413 else None
        kind = "upload_failed"
        key = card_id or "?"
    else:
        data = request.get_json(silent=True) or {}
        if data.get("action") == "decline":
            return response
        kind, key = "refused", data.get("card_id") or "?"
    with lock:
        count_problem(kind, key, reason)
    print(f"[{kind}] {key}: {reason}", file=sys.stderr)
    return response


def party_pulse():
    """How the party is going right now, for the host page. Call while holding lock."""
    now = time.time()
    done = [h for h in state["history"] if h["result"] == "done"]
    # Tasks done in each of the last six 10-minute slots, oldest first.
    trend = [0] * PULSE_BUCKETS
    for h in done:
        slot = int((now - h["t"]) // 600)
        if slot < PULSE_BUCKETS:
            trend[PULSE_BUCKETS - 1 - slot] += 1
    players = state["players"]
    active = sum(1 for p in players.values() if now - p.get("last_seen", 0) <= ACTIVE_SECONDS)
    stuck = []
    for p in players.values():
        cur = p.get("current")
        if cur and now - cur.get("assigned_at", now) >= STUCK_MINUTES * 60:
            card = card_by_id(cur["card_id"])
            if card:
                minutes = int((now - cur["assigned_at"]) // 60)
                stuck.append({"name": p["name"], "card": render_prompt(card, cur), "minutes": minutes})
    stuck.sort(key=lambda s: -s["minutes"])
    # Cards skipped more often than done (at least 3 skips, so one grump doesn't count).
    tally = {}
    for h in state["history"]:
        if h["card_id"] and h["result"] in ("done", "declined"):
            t = tally.setdefault(h["card_id"], {"done": 0, "declined": 0, "prompt": h["prompt"]})
            t[h["result"]] += 1
    skipped = [
        {"id": cid, "prompt": t["prompt"], "skipped": t["declined"], "total": t["done"] + t["declined"]}
        for cid, t in tally.items()
        if t["declined"] >= 3 and t["declined"] > t["done"]
    ]
    skipped.sort(key=lambda s: -s["skipped"] / s["total"])
    problems = state["problems"]
    return {
        "trend": trend,
        "last_10": trend[-1],
        "active": active,
        "joined": len(players),
        "stuck": stuck[:10],
        "skipped": skipped,
        "refused": sum(n for reasons in problems["refused"].values() for n in reasons.values()),
        "upload_failed": sum(n for reasons in problems["upload_failed"].values() for n in reasons.values()),
        "server_errors": problems["server_errors"],
    }


# --------------------------------------------------------------------------
# Best-of vote cards: "vote for the best selfie" and so on, dealt all night
# --------------------------------------------------------------------------
BEST_OF_MIN = 3  # entries a category needs (not counting the guest's own) before its vote card is dealt (playtested: 4 left most categories without votes)
BEST_OF_SHOWN = 4  # entries on one vote card
BEST_OF_WIN_POINTS = 1  # each category's winner gets 1 when the finale starts (the reveal is the prize)


def best_of_sources(of):
    """A vote card's "of" as a list: one card id ("selfie") or several
    (["selfie_2026", "selfie_2027"] share one vote category)."""
    return [of] if isinstance(of, str) else list(of or [])


def best_of_entries(of):
    """What one vote card's category holds. `of` is the card (or list of
    cards) the entries came from: photos taken for those cards (only those
    still on the TV), or, for the haiku card, every haiku tonight. Each entry:
    {key, pid, name, and url (photo) or lines (haiku)}. Guests the host
    removed are left out."""
    players = state["players"]
    entries = []
    for source in best_of_sources(of):
        if (card_by_id(source) or {}).get("type") == "haiku":
            entries += [
                {"key": f"h{i}", "pid": h["pid"], "name": h["name"], "lines": h["answer"].split(" / ")}
                for i, h in enumerate(state["history"])
                if h["card_id"] == source and h["result"] == "done" and h["pid"] in players
            ]
        else:
            entries += [
                {"key": ph["id"], "pid": ph["pid"], "name": ph["name"], "url": "/photos/" + ph["file"]}
                for ph in state["photos"]
                if ph.get("card_id") == source and ph["status"] == "visible" and ph["pid"] in players
            ]
    return entries


def best_of_votes(card):
    """{entry key: votes} for a vote card, from the history (each vote is one
    finished card). Votes by guests the host removed don't count."""
    counts = {}
    for h in state["history"]:
        if h["card_id"] == card["id"] and h["result"] == "done" and h["pid"] in state["players"]:
            counts[h["answer"]] = counts.get(h["answer"], 0) + 1
    return counts


def best_of_cards():
    return [c for c in load_cards()["cards"] if c["type"] == "best_of" and not c.get("paused")]


def best_of_standings(card):
    """The card's entries with their votes, most votes first (ties: the earliest first)."""
    votes = best_of_votes(card)
    entries = [{**e, "votes": votes.get(e["key"], 0)} for e in best_of_entries(card["of"])]
    return sorted(entries, key=lambda e: -e["votes"])


def best_of_winners():
    """Each category's winner(s) so far (ties all win), for the finale:
    [{"label", "votes", "winners": [entries]}]. Categories nobody voted in are left out."""
    out = []
    for c in best_of_cards():
        standings = best_of_standings(c)
        if standings and standings[0]["votes"]:
            top = standings[0]["votes"]
            out.append(
                {"label": c["label"], "votes": top, "winners": [e for e in standings if e["votes"] == top]}
            )
    return out


def start_finale(kind):
    """Switch on the finale ("midnight" or "thanks"). Call while holding lock.
    The first time, each category's winner(s) get BEST_OF_WIN_POINTS, before the
    final scores go up."""
    state["finale"] = kind
    if not state["best_of_awarded"]:
        state["best_of_awarded"] = True
        for w in best_of_winners():
            for e in w["winners"]:
                add_event(e["pid"], f"🏆 Best {w['label']}", BEST_OF_WIN_POINTS)


POLL_TV_EVERY = 3  # a poll card's running tally goes on the TV after every 3rd answer


def poll_tally(card):
    """How tonight's guests answered a poll card: {"bars": [[option, count], ...]
    in the card's order, "total": answers}. Call while holding lock.
    Guests the host removed don't count."""
    counts = dict.fromkeys(card["options"], 0)
    for h in state["history"]:
        if h["card_id"] == card["id"] and h["result"] == "done" and h["pid"] in state["players"]:
            if h["answer"] in counts:  # an option renamed in cards.json since is left out
                counts[h["answer"]] += 1
    return {"bars": [[o, n] for o, n in counts.items()], "total": sum(counts.values())}


# ---- TV notes: small paper notes that bounce around with the photos ----
# Only things with no personal answers in them: poll tallies, how guests did on
# trivia (never the right answer, which would spoil it for guests who haven't
# had that card yet), the group's guesses, haikus (no name, as always),
# challenge results and the G-force record. Never About-you answers or ages.
TV_NOTES_MAX = 6  # notes on screen at once: the ones with the newest activity
TV_NOTE_CHALLENGES = ("stop_clock", "compass", "face_down", "timer")  # card types whose tv_line stays up
TV_NOTE_MIN_GUESSES = 3  # a guessing card's note appears once this many guests have guessed


def tv_notes():
    """The notes for the TV, newest activity first. Call while holding lock.

    Each note: {"id", "kind", "t" (its latest activity), ...what it shows}.
    The id stays the same as a note updates (a poll gaining votes), so the TV
    changes the words on the note that's already bouncing instead of adding
    a new one."""
    players = state["players"]
    done = [(i, h) for i, h in enumerate(state["history"]) if h["result"] == "done" and h["pid"] in players]
    notes = []

    def answers_to(card_id):
        return [h for _, h in done if h["card_id"] == card_id]

    for card in load_cards()["cards"]:
        t = card["type"]
        hs = answers_to(card["id"])
        if not hs:
            continue
        latest = hs[-1]["t"]
        if t == "poll":
            tally = poll_tally(card)
            if tally["total"] >= POLL_TV_EVERY:
                notes.append(
                    {
                        "id": "poll:" + card["id"],
                        "kind": "poll",
                        "t": latest,
                        "question": card["prompt"],
                        **tally,
                    }
                )
        elif t == "trivia":
            right = sum(1 for h in hs if h["answer"] == card["answer"])
            notes.append(
                {
                    "id": "trivia:" + card["id"],
                    "kind": "trivia",
                    "t": latest,
                    "question": card["prompt"],
                    "right": right,
                    "tried": len(hs),
                }
            )
        elif t == "number" and card.get("grade") in ("minutes_to_midnight", "average_answer"):
            values = []
            for h in hs:
                try:
                    values.append((float(h["answer"]), h["t"]))
                except (TypeError, ValueError):
                    continue
            if len(values) < TV_NOTE_MIN_GUESSES:
                continue
            note = {
                "id": "guess:" + card["id"],
                "kind": "guess",
                "t": latest,
                "question": card["prompt"],
                "count": len(values),
            }
            if card["grade"] == "minutes_to_midnight":
                # How far off each guess was when it was made: the minutes to
                # midnight now, plus however long ago the guess was.
                now_min, now = hours_to_midnight() * 60, time.time()
                offs = [abs(v - (now_min + (now - at) / 60)) for v, at in values]
                note["average_off"] = round(sum(offs) / len(offs))
                note["closest_off"] = round(min(offs))
            else:
                # Only the average of the guesses: never the real average age,
                # which would give the card away.
                note["average_guess"] = round(sum(v for v, _ in values) / len(values))
            notes.append(note)

    # Haikus, newest 3 (anonymous: they may come back as "Who said it?" quotes).
    haikus = [(i, h) for i, h in done if (card_by_id(h["card_id"]) or {}).get("type") == "haiku"][-3:]
    for i, h in haikus:
        notes.append({"id": f"haiku:{i}", "kind": "haiku", "t": h["t"], "lines": h["answer"].split(" / ")})

    # Challenge results, newest 4: "Ann stopped the clock at 9.87 seconds".
    lines = [
        (i, h, c)
        for i, h in done
        for c in [card_by_id(h["card_id"]) or {}]
        if c.get("type") in TV_NOTE_CHALLENGES and c.get("tv_line")
    ][-4:]
    for i, h, c in lines:
        notes.append(
            {"id": f"line:{i}", "kind": "line", "t": h["t"], "text": tv_line(c, h["name"], h["answer"])}
        )

    # The G-force record (it changes hands, so the note keeps one id).
    best = None
    for _, h in done:
        if (card_by_id(h["card_id"]) or {}).get("type") == "gforce":
            try:
                g = float(h["answer"])
            except (TypeError, ValueError):
                continue
            if not best or g > best["g"]:
                best = {"g": g, "name": h["name"], "t": h["t"]}
    if best:
        notes.append(
            {
                "id": "record:gforce",
                "kind": "record",
                "t": best["t"],
                "text": f"{best['g']:.2f} g by {best['name']}",
            }
        )

    notes.sort(key=lambda n: n["t"], reverse=True)
    return notes[:TV_NOTES_MAX]


def mascot_line_for_tv():
    """The mascot's current caption, or None once it is older than MASCOT_LINE_SECONDS.
    `id` changes with every new caption, so the TV knows when to redraw. Call while holding lock."""
    line = state.get("mascot_line")
    if not line or time.time() - line["t"] > MASCOT_LINE_SECONDS:
        return None
    return {"id": str(line["t"]), "text": line["text"], "name": line["name"]}


def category_stats():
    cats = {}
    for h in state["history"]:
        if h["result"] not in ("done", "declined"):
            continue
        c = cats.setdefault(h["category"], {"done": 0, "declined": 0})
        c[h["result"]] += 1
    most = least = None
    if cats:
        most = max(cats.items(), key=lambda kv: (kv[1]["done"], -kv[1]["declined"]))
        rated = {k: v for k, v in cats.items() if v["done"] + v["declined"] >= 2}
        if rated:
            least = max(rated.items(), key=lambda kv: kv[1]["declined"] / (kv[1]["done"] + kv[1]["declined"]))
    return (
        {"name": most[0], "done": most[1]["done"]} if most else None,
        {"name": least[0], "declined": least[1]["declined"], "total": least[1]["done"] + least[1]["declined"]}
        if least
        else None,
    )


@app.get("/api/tv")
def api_tv():
    with lock:
        check_midnight()
        hist = state["history"]
        done = sum(1 for h in hist if h["result"] == "done")
        declined = sum(1 for h in hist if h["result"] == "declined")
        assigned = sum(state["assigned"].values())
        resolved = done + declined
        most, least = category_stats()

        limit = settings().get("tv_photo_limit", 8)
        visible = [ph for ph in state["photos"] if ph["status"] == "visible"]
        # Votes from the vote cards, shown on each photo's caption; the top
        # photo of each category (with votes) is "leading".
        photo_votes, leading = {}, set()
        for c in best_of_cards():
            standings = best_of_standings(c)
            photo_votes.update({e["key"]: e["votes"] for e in standings})
            if standings and standings[0]["votes"]:
                leading.update(e["key"] for e in standings if e["votes"] == standings[0]["votes"])
        photos = [
            {
                "id": ph["id"],
                "url": "/photos/" + ph["file"],
                "name": ph["name"],
                "prompt": ph["prompt"],
                "votes": photo_votes.get(ph["id"], 0),
                "leading": ph["id"] in leading,
            }
            for ph in visible[-limit:]
        ]

        players = sorted(state["players"].values(), key=lambda x: -x["points"])
        leaderboard = [{"name": p["name"], "points": p["points"]} for p in players[:8]]

        best_g = None
        for h in hist:
            if h["card_id"] == "gforce" and h["result"] == "done" and h["pid"] in state["players"]:
                try:
                    g = float(h["answer"])
                except (TypeError, ValueError):
                    continue
                if not best_g or g > best_g["g"]:
                    best_g = {"name": h["name"], "g": g}

        feed = []
        # Skip anything by players the host removed, so a prank name leaves the TV.
        current = [h for h in hist if h["pid"] in state["players"]]
        for h in current[-10:]:
            card = card_by_id(h["card_id"]) or {}
            finished = h["result"] == "done"
            feed.append(
                {
                    "t": h["t"],
                    "name": h["name"],
                    "result": h["result"],
                    "prompt": h["prompt"],
                    "points": h["points"],
                    # The card's public TV sentence (a hashtag, a G-force, how far off
                    # Times Square...), so the ticker can say more than "completed".
                    # Only cards with a tv_line have one: never About-you answers or ages.
                    "detail": tv_line(card, h["name"], h["answer"])
                    if finished and card.get("tv_line")
                    else None,
                    "photo": bool(h.get("photo")),
                }
            )
        moments = [m for m in state["tv_moments"] if m["pid"] in state["players"]]
        # Streaks go in the ticker, mixed in with the cards by time.
        for m in moments:
            if m["kind"] in ("streak", "milestone"):
                feed.append(
                    {
                        "t": m["t"],
                        "name": m["name"],
                        "result": m["kind"],
                        "prompt": m["text"],
                        "points": 0,
                        "detail": None,
                        "photo": False,
                    }
                )
        feed = sorted(feed, key=lambda f: f["t"])[-10:][::-1]
        # Everything else gets a full-screen moment, like a new photo.
        spotlight = [
            # Haikus go up anonymously, so the "Who said it?" quiz still works,
            # and a poll tally has nobody's name on it.
            {
                k: m[k]
                for k in ("id", "kind", "name", "text", "lines", "question", "bars", "total")
                if k in m and not (k == "name" and m["kind"] in ("haiku", "poll"))
            }
            for m in moments
            if m["kind"] not in ("streak", "milestone")
        ][-8:]

        return jsonify(
            {
                "players": len(state["players"]),
                "assigned": assigned,
                "completed": done,
                "declined": declined,
                "completed_pct": round(100 * done / resolved) if resolved else 0,
                "declined_pct": round(100 * declined / resolved) if resolved else 0,
                "most_popular": most,
                "least_popular": least,
                "leaderboard": leaderboard,
                "photos": photos,
                "best_g": best_g,
                "feed": feed,
                "moments": spotlight,
                "notes": tv_notes(),
                "mascot_line": mascot_line_for_tv(),
                "finale": bool(state["finale"]),
                "finale_kind": finale_kind(),
                # Every visible photo, for the finale slideshow (only sent then).
                "finale_photos": [{"url": "/photos/" + ph["file"], "name": ph["name"]} for ph in visible]
                if state["finale"]
                else [],
                "photo_total": len(visible),
                "party_stats": party_stats(state) if state["finale"] else None,
                # Each vote card's winner(s), revealed in the finale.
                "best_of": [
                    {
                        "label": w["label"],
                        "votes": w["votes"],
                        "winners": [
                            {k: e[k] for k in ("name", "url", "lines") if k in e} for e in w["winners"]
                        ],
                    }
                    for w in best_of_winners()
                ]
                if state["finale"]
                else [],
                "flat_points": flat_points(),
                "minutes_to_midnight": round(hours_to_midnight() * 60),
                # For the big countdown in the last minute.
                "seconds_to_midnight": round(hours_to_midnight() * 3600, 1),
                "join_url": base_url() + "/play",
            }
        )


# --------------------------------------------------------------------------
# Host API
# --------------------------------------------------------------------------
@app.get("/api/host/data")
def host_data():
    check_host()
    with lock:
        players = sorted(state["players"].items(), key=lambda kv: -kv[1]["points"])
        return jsonify(
            {
                "players": [{"pid": pid, "name": p["name"], "points": p["points"]} for pid, p in players],
                "flat_points": flat_points(),  # the host page says "tasks" instead of "pts"
                "joining_open": not state["joining_closed"],
                "pulse": party_pulse(),
                "dealing": dealing_report(),
                # Vote cards: each category's entries, votes and current leader.
                "best_of": [
                    {
                        "label": c["label"],
                        "entries": len(st),
                        "votes": sum(e["votes"] for e in st),
                        "leader": st[0]["name"] if st and st[0]["votes"] else None,
                        "leader_votes": st[0]["votes"] if st else 0,
                        "min": best_of_min(c),
                    }
                    for c in best_of_cards()
                    for st in [best_of_standings(c)]
                ],
                "save_problem": save_problem,
                "photos": [
                    {
                        "id": ph["id"],
                        "url": "/photos/" + ph["file"],
                        "name": ph["name"],
                        "prompt": ph["prompt"],
                        "status": ph["status"],
                    }
                    for ph in state["photos"][::-1]
                ],
                "answers": [
                    {"name": h["name"], "prompt": h["prompt"], "answer": h["answer"], "result": h["result"]}
                    for h in state["history"][::-1]
                    if h["result"] == "done"
                    and h["answer"] is not None
                    and (card_by_id(h["card_id"]) or {}).get("type") != "best_of"
                ][:60],
                # Poll cards someone has answered, with the answers so far.
                "polls": [
                    {"question": c["prompt"], **tally}
                    for c in load_cards().get("cards", [])
                    if c.get("type") == "poll"
                    for tally in [poll_tally(c)]
                    if tally["total"]
                ],
                "finale": bool(state["finale"]),
                "finale_kind": finale_kind(),
                "phase": current_phase(),
                "minutes_to_midnight": round(hours_to_midnight() * 60),
            }
        )


@app.get("/api/host/cards")
def host_cards():
    """Every card in cards.json, as written, plus how it has gone tonight
    (dealt / done / skipped), for the prompts page."""
    check_host()
    with lock:
        data = load_cards()
        results, took = {}, {}
        for h in state["history"]:
            if h["card_id"] and h["result"] in ("done", "declined"):
                counts = results.setdefault(h["card_id"], {"done": 0, "declined": 0})
                counts[h["result"]] += 1
                if h.get("took") is not None:
                    took.setdefault(h["card_id"], []).append(h["took"])
        cards = []
        for c in data["cards"]:
            counts = results.get(c["id"], {"done": 0, "declined": 0})
            # A copy, adding up refused answers and failed uploads (never change the counts themselves).
            refused = dict(state["problems"]["refused"].get(c["id"], {}))
            for reason, n in state["problems"]["upload_failed"].get(c["id"], {}).items():
                refused[reason] = refused.get(reason, 0) + n
            times = sorted(took.get(c["id"], []))
            cards.append(
                {
                    **c,
                    "points": c.get("points", 1),
                    "dealt": state["assigned"].get(c["id"], 0),
                    "done": counts["done"],
                    "skipped": counts["declined"],
                    # Answers turned away, by reason: a sign the card's wording confuses people.
                    "refused": dict(sorted(refused.items(), key=lambda r: -r[1])),
                    # Typical (median) seconds from dealt to done.
                    "typical_seconds": times[len(times) // 2] if times else None,
                }
            )
        return jsonify(
            {
                "cards": cards,
                "flat_points": flat_points(),
                "draw_things": data.get("draw_things", []),
                "albert_handle": settings().get("albert_handle", ""),
                "phase": current_phase(),
            }
        )


@app.get("/api/host/archive")
def host_archive():
    """The list of past games, newest first, with a one-line summary of each."""
    check_host()
    games = []
    for name in archive_names():
        game = read_archive(name)
        if not game:
            continue
        players = sorted(game["players"].values(), key=lambda p: -p["points"])
        games.append(
            {
                "name": name,
                "players": len(players),
                "winner": players[0]["name"] if players else None,
                "top_points": players[0]["points"] if players else 0,
                "done": sum(1 for h in game["history"] if h["result"] == "done"),
                "photos": len(game["photos"]),
                "polls": len(archive_polls(game)),
            }
        )
    return jsonify({"games": games})


@app.get("/api/host/archive/<name>")
def host_archive_game(name):
    """Everything about one past game: scores, photos, polls and the full log."""
    check_host()
    game = read_archive(name)
    if not game:
        return jsonify({"error": "There is no saved game with that name."}), 404
    tally = {}  # pid -> cards done / skipped
    for h in game["history"]:
        if h["result"] in ("done", "declined"):
            counts = tally.setdefault(h["pid"], {"done": 0, "declined": 0})
            counts[h["result"]] += 1
    players = [
        {
            "name": p["name"],
            "points": p["points"],
            "done": tally.get(pid, {}).get("done", 0),
            "skipped": tally.get(pid, {}).get("declined", 0),
        }
        for pid, p in game["players"].items()
    ]
    players.sort(key=lambda p: -p["points"])
    files = {ph["id"]: ph["file"] for ph in game["photos"]}
    photo_url = lambda file: f"/archive/photos/{name}/{file}"  # noqa: E731
    return jsonify(
        {
            "name": name,
            "players": players,
            "photos": [
                {
                    "url": photo_url(ph["file"]),
                    "name": ph["name"],
                    "prompt": ph["prompt"],
                    "hidden": ph["status"] == "hidden",
                }
                for ph in game["photos"]
            ],
            "polls": archive_polls(game),
            "recap": game_recap(game),
            "history": [
                {
                    "t": h["t"],
                    "name": h["name"],
                    "category": h["category"],
                    "prompt": h["prompt"],
                    "result": h["result"],
                    "answer": h["answer"],
                    "points": h["points"],
                    "photo": photo_url(files[h["photo"]]) if h.get("photo") in files else None,
                }
                for h in game["history"]
            ],
        }
    )


@app.post("/api/host/finale")
def host_finale():
    check_host()
    data = request.get_json(silent=True) or {}
    # kind "midnight" = Happy New Year; "thanks" = ending early, same stats
    # but a "Thanks for playing!" celebration instead.
    kind = data.get("kind", "midnight")
    if kind not in ("midnight", "thanks"):
        return jsonify({"error": "Unknown finale kind."}), 400
    with lock:
        if data.get("on"):
            start_finale(kind)
        else:
            state["finale"] = False
            for pid, p in state["players"].items():
                if not p.get("current"):
                    pick_card(pid)
        save()
    return jsonify({"ok": True})


@app.post("/api/host/photo")
def host_photo():
    check_host()
    data = request.get_json(silent=True) or {}
    with lock:
        for ph in state["photos"]:
            if ph["id"] == data.get("id") and data.get("status") in ("visible", "hidden"):
                ph["status"] = data["status"]
        save()
    return jsonify({"ok": True})


@app.post("/api/host/player/remove")
def host_remove_player():
    """Take a player out of the game (e.g. someone joined with a rude name).

    Their record moves to state["removed_players"] rather than being deleted,
    their photos are hidden (the host can show them again), and their name
    drops off the scoreboard, the TV feed and the vote cards. Their phone
    goes back to the join screen. Close joining too if they might come back."""
    check_host()
    pid = (request.get_json(silent=True) or {}).get("pid")
    with lock:
        p = state["players"].pop(pid, None)
        if not p:
            return jsonify({"error": "No such player."}), 404
        p["removed_at"] = time.time()
        state["removed_players"][pid] = p
        for ph in state["photos"]:
            if ph["pid"] == pid:
                ph["status"] = "hidden"
        if (state["mascot_line"] or {}).get("pid") == pid:
            state["mascot_line"] = None
        save()
    return jsonify({"ok": True})


def dealing_report():
    """For the host page: the game's phase, why, and what's being dealt more.
    Call while holding lock."""
    phase, ctx, players = current_phase(), deal_context(), len(state["players"])
    if phase == "late":
        why = "Last call" if state.get("last_call") else "Near midnight (the backup end)"
    elif not players:
        why = "Waiting for players to join"
    elif phase == "early":
        why = f"Warming up until {EARLY_TASKS_PER_PLAYER * players} tasks are done ({tasks_done()} so far)"
    else:
        why = "Tap Last call about 30 minutes before you end the game"
    boosts = []
    if ctx["about_short"] and players:
        boosts.append(
            f"About-you questions ({ctx['about_answers']} of {ABOUT_YOU_PER_PLAYER * players} answers)"
        )
    for c in best_of_cards():
        if ctx["photo_boost"].get(best_of_sources(c["of"])[0], 1) > 1:
            boosts.append(
                f"{c['label']} ({len(best_of_entries(c['of']))} of {best_of_min(c) + 1} for a vote)"
            )
    if phase == "late":
        boosts.append("Vote cards, before the finale")
    return {"phase": phase, "why": why, "last_call": bool(state.get("last_call")), "boosts": boosts}


@app.post("/api/host/last_call")
def host_last_call():
    """Last call: {"on": true} moves the game to its late phase (votes, cheers,
    2027 cards). Tap it about 30 minutes before ending the game."""
    check_host()
    on = bool((request.get_json(silent=True) or {}).get("on"))
    with lock:
        state["last_call"] = on
        save()
    return jsonify({"ok": True, "last_call": on})


@app.post("/api/host/joining")
def host_joining():
    """Open or close the game to new players: {"open": false} closes it."""
    check_host()
    open_ = bool((request.get_json(silent=True) or {}).get("open"))
    with lock:
        state["joining_closed"] = not open_
        save()
    return jsonify({"ok": True, "open": open_})


@app.post("/api/host/reset")
def host_reset():
    check_host()
    # Nothing is deleted: the old game moves into the archive folder first.
    return jsonify({"ok": True, "archive": reset_game()})


@app.errorhandler(413)
def too_big(e):
    # MAX_CONTENT_LENGTH was exceeded: the upload is refused before it is read.
    if request.path.startswith("/api/"):
        return jsonify({"error": f"That photo is too big (over {MAX_UPLOAD_MB} MB). Try a smaller one."}), 413
    return e


@app.errorhandler(500)
def server_error(e):
    # A bug crashed this request. The phone shows a short message instead of
    # trying to read an HTML error page (the details are in the server log).
    with lock:
        count_problem("server_errors", None)
    print(f"[server_error] {request.path}: {getattr(e, 'original_exception', e)!r}", file=sys.stderr)
    if request.path.startswith("/api/"):
        return jsonify({"error": "Something went wrong. Please try again."}), 500
    return e


@app.errorhandler(400)
@app.errorhandler(404)
def json_errors(e):
    if request.path.startswith("/api/"):
        return jsonify({"error": getattr(e, "description", "error")}), e.code
    return e


if __name__ == "__main__":
    load_cards()  # stop right away, with a readable message, if cards.json is broken
    ip = lan_ip()
    print(f"\n  TV:     http://{ip}:{PORT}/tv")
    print(f"  Phones: http://{ip}:{PORT}/play")
    print(f"  Host:   http://{ip}:{PORT}/host?key={HOST_KEY}\n")
    app.run(host="0.0.0.0", port=PORT, threaded=True)
