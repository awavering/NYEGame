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
  Player API   what phones call (/api/me, /api/card/*, /api/poll/answer, ...)
  TV API       /api/tv: everything the big screen shows, in one response
  Host API     /api/host/*: polls, icon match, flash QR, finale, photo hiding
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
# How long a closed poll's results stay on the TV before it goes back to normal.
POLL_RESULTS_SECONDS = 20
# How long a flash QR stays on the TV unless the host picks another time.
FLASH_SECONDS = 15
# How many old polls the host page remembers.
POLL_LOG_SIZE = 50
# How long the mascot stays on the TV saying a guest's caption (a newer caption replaces it sooner).
MASCOT_LINE_SECONDS = 180

ICONS = [
    "🦄",
    "🍕",
    "🐙",
    "🚀",
    "🎸",
    "🌵",
    "🍩",
    "🦖",
    "🎈",
    "🐢",
    "🍔",
    "🦊",
    "🎯",
    "🐼",
    "🍉",
    "👾",
    "🎩",
    "🐝",
    "🍿",
    "🦋",
]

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
        "poll": None,  # the current poll (the one the TV can show)
        "poll_log": [],  # earlier polls, oldest first, so the host can show them again
        "poll_answers": [],  # every poll answer ever given, in order (for the archive)
        "icon_sync": None,
        "flash": None,
        "finale": False,  # False, "midnight" (Happy New Year) or "thanks" (host ended early)
        "midnight_done": False,  # the automatic midnight finale has happened
        "mascot_line": None,  # latest caption for the TV mascot: {text, name, pid, t}
        # Players the host removed (e.g. a prankster). Kept, not deleted, so a
        # mistake can be looked up in state.json and the archive.
        "removed_players": {},
        "joining_closed": False,  # the host stopped new players from joining
        # Things worth showing on the TV besides photos: haikus, card answers
        # with a "tv_line", "Who said it?" results, streaks. See add_moment().
        "tv_moments": [],
        "vote": None,  # the current "best of the night" vote; see start_vote()
        "vote_log": [],  # finished votes with their results, for the archive
        "auto_vote_done": False,  # the automatic vote before midnight has been started (or skipped)
        "auto_vote_id": None,  # id of that vote, so only it gets closed automatically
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

    The folder gets state.json (players, every card result, polls and poll
    answers), the photos, and the cards.json that was used, so an old game
    can still be read later. Returns the folder name, or None if the game is
    empty (so pressing Reset twice does not leave empty folders behind)."""
    photos = [n for n in os.listdir(UPLOADS) if n.endswith(".jpg")]
    played = state["players"] or state["history"] or state["poll"] or state["poll_log"]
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
    votes = game.get("vote_log", []) + ([game["vote"]] if game.get("vote") else [])
    return {
        "tasks": len(done),
        "photos": len(game["photos"]),
        "haikus": sum(1 for h in done if (card_by_id(h["card_id"]) or {}).get("type") == "haiku"),
        "votes": sum(len(v["votes"]) for v in votes),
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

    The poll log holds the last polls of the night with each guest's final
    answer. Polls that fell off that log are rebuilt from poll_answers."""
    names = {pid: p["name"] for pid, p in game["players"].items()}
    polls, seen = [], set()
    for poll in game["poll_log"] + ([game["poll"]] if game["poll"] else []):
        seen.add(poll["id"])
        answers = [{"name": names.get(pid, "?"), "value": v} for pid, v in poll["answers"].items()]
        polls.append(
            {"question": poll["question"], "kind": poll["kind"], "t": poll.get("t"), "answers": answers}
        )
    older = {}
    for a in game["poll_answers"]:
        if a["poll_id"] not in seen:
            poll = older.setdefault(
                a["poll_id"], {"question": a["question"], "kind": "text", "t": a["t"], "latest": {}}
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
    """At midnight, switch on the finale by itself (once). Call while holding lock.

    It only happens once, so the host can turn the finale off afterwards and
    keep playing. If the host already ended the game early, that stays."""
    if not state["midnight_done"] and hours_to_midnight() <= 0:
        state["midnight_done"] = True
        if not state["finale"]:
            state["finale"] = "midnight"
        save()


def finale_kind():
    # Older saved games stored True, which meant the midnight finale.
    return "thanks" if state["finale"] == "thanks" else "midnight"


def current_phase():
    h = hours_to_midnight()
    if h >= 2:
        return "early"
    if h >= 0.75:
        return "mid"
    return "late"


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
    pool = load_cards()["cards"]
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
    if first:
        starters = [c for c in unseen if c.get("starter") and c.get("weights", {}).get(phase, 1) > 0]
        if starters:  # no starter cards in cards.json? then any card will do
            unseen = starters
    weights = []
    for c in unseen:
        w = c.get("weights", {}).get(phase, 1)
        # Cards that have already been handed out a lot get a little less likely,
        # which spreads the deck evenly across guests.
        w = w / (1 + 0.5 * state["assigned"].get(c["id"], 0))
        weights.append(max(w, 0))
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
    p["current"] = {"card_id": card["id"], "assigned_at": time.time(), "started_at": None, "extra": extra}
    state["assigned"][card["id"]] = state["assigned"].get(card["id"], 0) + 1
    return p["current"]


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
            "choices": choices,
            "author": author,
        }
    return None


def render_prompt(card, cur):
    text = card["prompt"]
    text = text.replace("{albert_handle}", settings().get("albert_handle", ""))
    text = text.replace("{thing}", cur.get("extra", {}).get("thing", "something"))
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
        "target": card.get("target"),  # compass cards: the place to point at
        # Sensor games (see cards.json): tilt_carry, face_down, stop_clock
        "seconds": card.get("seconds"),
        "max_tilt": card.get("max_tilt"),
        "target_seconds": card.get("target_seconds"),
        "hide_after": card.get("hide_after"),
        "hashtag": card.get("hashtag"),  # turn the answer into a #Hashtag
        "started_at": cur.get("started_at"),
    }
    if card["type"] == "timer" and cur.get("started_at"):
        out["ready_at"] = cur["started_at"] + card["minutes"] * 60
    if card["type"] == "who_said_it":
        extra = cur.get("extra", {})
        # Only the quote and the names. "author" (the right answer) stays on the server.
        out["quote"] = extra.get("quote", "")
        out["asked"] = extra.get("asked", "")
        out["choices"] = extra.get("choices", [])
    if card.get("image"):
        out["image"] = "/assets/" + card["image"]
    return out


def ensure_current(p, pid):
    """Make sure the player has a valid card (cards.json may have changed)."""
    cur = p.get("current")
    if state["finale"]:
        return
    if not cur or not card_by_id(cur["card_id"]):
        pick_card(pid)


TV_MOMENTS_KEPT = 40  # older moments are dropped from state.json (they've been shown)
STREAKS = (3, 5, 8, 12, 20)  # tasks in a row (no skips) that get a shout-out on the TV
TASK_MILESTONES = (25, 50, 100, 150, 200, 300, 400, 500)  # "Ann completed task #100 of the night!"
PHOTO_MILESTONES = (10, 25, 50, 100, 150, 200)


def add_moment(pid, kind, text="", **extra):
    """Queue something for the TV to show. Call while holding lock.

    kind is "line" (one sentence, e.g. from a card's "tv_line"), "haiku"
    (extra lines=[...]), or "streak" / "milestone" (shown in the ticker, not full screen).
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
    (a bullseye, a perfect stop, winning the vote) gets a TV shout-out instead."""
    return bool(settings().get("flat_points"))


BONUS_SUFFIX = re.compile(r"\s*(\+\d+ bonus!?|Bonus \+\d+!)\s*$")


def finish(pid, card, result, answer=None, photo_id=None, bonus=0, note=None, brag=None):
    """Record the outcome of a card and give the player their next one.

    bonus: extra points for a great result. brag: the same great result as a
    sentence for the TV ("🎯 Bullseye! Ann ..."). With flat points the bonus is
    ignored and the brag goes on the TV instead, in place of the card's tv_line."""
    p = state["players"][pid]
    cur = p.get("current") or {}
    flat = flat_points()
    if result != "done":
        points = 0
    elif flat:
        points = 1
    else:
        points = card.get("points", 1) + bonus
    shout_out = flat and result == "done" and brag and bonus > 0
    if shout_out and note:
        note = BONUS_SUFFIX.sub("", note) + " You're on the TV! 📺"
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
    return {"ok": True, "points_earned": points, "note": note}


def add_event(pid, text, points):
    """Award points that are not tied to a card (polls, icon match, flash QR).
    With flat points it's still recorded (the ticker gives a shout-out) but earns nothing."""
    p = state["players"][pid]
    if flat_points():
        points = 0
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
    # Host only: it lists every card, including the secret QR codes.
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
    return send_from_directory(os.path.join(ARCHIVE, name, "uploads"), file)


@app.get("/f/<token>")
def flash_page(token):
    return send_from_directory(PAGES, "claim.html")


@app.get("/photos/<path:name>")
def photo_file(name):
    return send_from_directory(UPLOADS, name)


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


def qr_response(url, cacheable=False):
    """PNG of a QR code for `url`.

    Secret and flash codes never change for a given path, so browsers may
    cache them. (The TV redraws the flash overlay every tick; without caching
    it re-downloads the image each time and flickers.) The join code depends
    on this machine's current address, so it is never cached."""
    img = qrcode.make(url, box_size=12, border=2)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    resp = send_file(buf, mimetype="image/png")
    resp.headers["Cache-Control"] = "public, max-age=3600" if cacheable else "no-store"
    return resp


@app.get("/qr/join.png")
def qr_join():
    return qr_response(base_url() + "/play")


@app.get("/qr/flash/<token>.png")
def qr_flash(token):
    return qr_response(f"{base_url()}/f/{token}", cacheable=True)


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


def poll_view_for(pid):
    poll = state["poll"]
    if not poll or not poll["open"]:
        return None
    return {
        "id": poll["id"],
        "question": poll["question"],
        "kind": poll["kind"],
        "options": poll.get("options", []),
        "answered": pid in poll["answers"],
    }


def icon_view_for(pid):
    sync = state["icon_sync"]
    if not sync or pid not in sync["assign"]:
        return None
    return {
        "id": sync["id"],
        "emoji": sync["assign"][pid],
        "found": pid in sync["found"],
        "group": sync["group_size"][pid],
    }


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
        check_auto_vote()
        ensure_current(p, pid)
        # Place on the leaderboard (ties share a place), for the finale screen.
        rank = 1 + sum(1 for other in state["players"].values() if other["points"] > p["points"])
        return jsonify(
            {
                "name": p["name"],
                "points": p["points"],
                "card": None if state["finale"] else public_card(p),
                "poll": poll_view_for(pid),
                "flat_points": flat_points(),  # every task 1 point: the phone says "tasks"
                "vote": vote_view_for(pid),
                "icon": icon_view_for(pid),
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
                return jsonify({"error": f"Give this one a try! You can skip again in {wait}s."}), 400
            p["skip_ready_at"] = time.time() + settings().get("skip_wait_seconds", 20)
            return jsonify(finish(pid, card, "declined"))

        t = card["type"]
        bonus, note, brag = 0, None, None  # brag: a great result, as a sentence for the TV
        name = p["name"]
        if t in ("photo", "draw", "light"):
            return jsonify({"error": "Use the upload for this one."}), 400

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
                    bonus, note = (
                        1,
                        f"Smooth as silk! You never tipped it more than {round(value)}°. +1 bonus!",
                    )
                    brag = f"🥂 Smooth as silk! {name} carried the champagne without tipping it past {round(value)}°"
                else:
                    note = f"Not a drop spilled! Your biggest wobble was {round(value)}°."
            elif t == "face_down":
                # How long it stayed face down; must be the whole time.
                if value < card.get("seconds", 60):
                    return jsonify({"error": "That wasn't the whole time yet. Try again!"}), 400
                answer = str(round(value))
                note = "A whole minute without your phone. Impressive!"
            else:
                # When they stopped the clock, in seconds.
                if not 0 < value < 120:
                    return jsonify({"error": "Start the clock and stop it first."}), 400
                answer = f"{value:.2f}"
                off = abs(value - card.get("target_seconds", 10))
                if off <= STOP_CLOCK_BONUS_SECONDS:
                    bonus, note = (
                        2,
                        f"Perfect timing! You stopped at {value:.2f}s, only {off:.2f}s off. +2 bonus!",
                    )
                    brag = f"⏱️ Perfect timing! {name} stopped the clock at {value:.2f} seconds"
                else:
                    note = f"You stopped at {value:.2f}s, {off:.2f}s off."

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
                note = f"Bullseye! Only {off}° off {target}. +2 bonus!"
                brag = f"🎯 Bullseye! {name} pointed within {off}° of {target}"
            else:
                note = f"You were {off}° off {target}."

        if t == "haiku":
            # The phone sends the three lines as a list. Syllables are only
            # counted on the phone (counting them is guesswork, so the phone
            # warns instead of refusing); here we just insist on three lines.
            lines = answer if isinstance(answer, list) else []
            lines = [str(line or "").strip()[:HAIKU_LINE_CHARS] for line in lines]
            if len(lines) != 3 or not all(lines):
                return jsonify({"error": "A haiku needs all three lines."}), 400
            answer = " / ".join(lines)  # stored and quoted as "line one / line two / line three"
            note = "Beautiful. 🌸 Look at the TV!"
            # Shown without the poet's name: haikus are also "Who said it?" quotes.
            add_moment(pid, "haiku", lines=lines)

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
                note = f"Actual: {round(actual)} min. You were off by {round(diff)}."
                if diff <= 10:
                    bonus, note = 2, note + " Bonus +2!"
                    brag = f"⏳ {name} knew exactly how close midnight is"
            elif card.get("grade") == "average_answer":
                actual, count = average_answer(card["of"])
                if actual is None:  # only if answers vanished since dealing; just accept it
                    note = "Thanks!"
                else:
                    diff = abs(value - actual)
                    note = f"The real average is {actual:.1f} ({count} guests answered). You were off by {diff:.1f}."
                    if diff <= 2:
                        bonus, note = 2, note + " Bonus +2!"
                        brag = f"🎂 {name} guessed the party's average age within 2 years"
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
            note = "Look at the TV!"
        return jsonify(finish(pid, card, "done", answer=answer, bonus=bonus, note=note, brag=brag))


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
        if card["type"] not in ("photo", "draw", "light"):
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


@app.post("/api/flash/claim")
def api_flash_claim():
    data = request.get_json(silent=True) or {}
    pid, token = data.get("pid"), data.get("token")
    with lock:
        p = state["players"].get(pid)
        if not p:
            return jsonify({"error": "Join the game first, then scan again.", "need_join": True}), 404
        fl = state["flash"]
        if not fl or fl["token"] != token:
            return jsonify({"error": "That QR code has expired."}), 400
        if time.time() > fl["until"]:
            return jsonify({"error": "Too slow! That QR code has expired."}), 400
        if pid in fl["claimed"]:
            return jsonify({"ok": True, "note": "You already grabbed this one."})
        fl["claimed"].append(pid)
        add_event(pid, "Grabbed the flash QR", fl["bonus"])
        save()
        return jsonify({"ok": True, "note": f"+{fl['bonus']} points!"})


@app.post("/api/poll/answer")
def api_poll_answer():
    data = request.get_json(silent=True) or {}
    pid, value = data.get("pid"), str(data.get("value", "")).strip()[:40]
    with lock:
        get_player(pid)  # 404s for an unknown player
        poll = state["poll"]
        if not poll or not poll["open"]:
            return jsonify({"error": "This poll is closed."}), 400
        if not value:
            return jsonify({"error": "Please answer."}), 400
        if poll["kind"] == "choice" and value not in poll["options"]:
            return jsonify({"error": "Pick one of the options."}), 400
        if poll["kind"] == "number":
            try:
                float(value)
            except ValueError:
                return jsonify({"error": "That needs to be a number."}), 400
        first = pid not in poll["answers"]
        poll["answers"][pid] = value
        # poll["answers"] only keeps each guest's latest answer, and old polls
        # drop off the poll log. This list keeps every answer for the archive.
        state["poll_answers"].append(
            {
                "t": time.time(),
                "poll_id": poll["id"],
                "question": poll["question"],
                "pid": pid,
                "name": state["players"][pid]["name"],
                "value": value,
            }
        )
        if first and not flat_points():  # with flat points a poll answer isn't a task
            add_event(pid, "Answered a poll", 1)
        save()
        return jsonify({"ok": True})


@app.post("/api/icon/found")
def api_icon_found():
    data = request.get_json(silent=True) or {}
    pid = data.get("pid")
    with lock:
        get_player(pid)
        sync = state["icon_sync"]
        if sync and pid in sync["assign"] and pid not in sync["found"]:
            sync["found"].append(pid)
            add_event(pid, "Found their icon twin", 2)
            save()
        return jsonify({"ok": True})


# --------------------------------------------------------------------------
# TV API
# --------------------------------------------------------------------------
def poll_summary(poll):
    answers = list(poll["answers"].values())
    out = {
        "id": poll["id"],
        "question": poll["question"],
        "kind": poll["kind"],
        "open": poll["open"],
        "count": len(answers),
        "options": poll.get("options", []),
    }
    if poll["kind"] == "choice":
        out["counts"] = {o: answers.count(o) for o in poll["options"]}
    elif poll["kind"] == "number":
        nums = sorted(float(a) for a in answers)
        out["numbers"] = nums[:60]
        if nums:
            out["avg"] = round(sum(nums) / len(nums), 1)
            out["min"], out["max"] = nums[0], nums[-1]
    else:
        counts = {}
        for a in answers:
            counts[a.lower()] = counts.get(a.lower(), 0) + 1
        out["words"] = sorted(counts.items(), key=lambda kv: -kv[1])[:40]
    return out


# --------------------------------------------------------------------------
# Party pulse and problem counts, for the host page
# --------------------------------------------------------------------------
ACTIVE_SECONDS = 60  # a phone that checked in within this long counts as active
STUCK_MINUTES = 20  # holding the same card this long suggests it's confusing or a bad fit
PULSE_BUCKETS = 6  # the trend covers this many 10-minute slots (the last hour)
# Refusals that aren't a sign of a confusing card, so they aren't counted.
NOT_CONFUSION = ("That card has changed", "Give this one a try", "Use the upload")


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
# "Best of the night" vote: guests vote for the best photo or haiku
# --------------------------------------------------------------------------
VOTE_KINDS = {"photo": "best photo", "haiku": "best haiku"}
VOTE_MAX_ENTRIES = 24  # the newest ones; more than this is too much scrolling on a phone
VOTE_RESULTS_SECONDS = 30  # how long the winner stays on the TV after the host closes the vote


def vote_entries(kind):
    """What guests can vote for: photos on the TV, or every haiku tonight.
    Each entry: {key, pid, name, and url (photo) or lines (haiku)}."""
    players = state["players"]
    if kind == "photo":
        entries = [
            {"key": ph["id"], "pid": ph["pid"], "name": ph["name"], "url": "/photos/" + ph["file"]}
            for ph in state["photos"]
            if ph["status"] == "visible" and ph["pid"] in players
        ]
    else:
        entries = [
            {"key": f"h{i}", "pid": h["pid"], "name": h["name"], "lines": h["answer"].split(" / ")}
            for i, h in enumerate(state["history"])
            if h["result"] == "done"
            and (card_by_id(h["card_id"]) or {}).get("type") == "haiku"
            and h["pid"] in players
        ]
    return entries[-VOTE_MAX_ENTRIES:]


def start_vote(kind, bonus):
    """Open a vote on photos or haikus. Call while holding lock (then save()).
    Returns the vote, or None if there are fewer than two things to vote on."""
    entries = vote_entries(kind)
    if len(entries) < 2:
        return None
    if state["vote"]:
        state["vote_log"].append(state["vote"])
    state["vote"] = {
        "id": uuid.uuid4().hex[:6],
        "kind": kind,
        "entries": entries,
        "votes": {},  # voter pid -> entry key
        "bonus": max(0, bonus),
        "open": True,
        "t": time.time(),
    }
    return state["vote"]


def close_vote():
    """Count the open vote, pay the winner(s) and keep the result for the TV.
    Call while holding lock (then save())."""
    vote = state["vote"]
    counts = {}
    for key in vote["votes"].values():
        counts[key] = counts.get(key, 0) + 1
    top = max(counts.values(), default=0)
    # Everyone tied for first wins (each player is paid once, even with two winning photos).
    winners = [dict(e, votes=top) for e in vote["entries"] if top and counts.get(e["key"]) == top]
    for winner_pid in dict.fromkeys(w["pid"] for w in winners):
        if winner_pid in state["players"] and vote["bonus"]:
            add_event(winner_pid, f"🏆 Won the vote for {VOTE_KINDS[vote['kind']]}", vote["bonus"])
    vote["result"] = {
        "winners": [{k: w[k] for k in ("name", "url", "lines", "votes") if k in w} for w in winners],
        "total": len(vote["votes"]),
    }
    vote["open"] = False
    vote["closed_at"] = time.time()


def check_auto_vote():
    """Start the "best of the night" vote by itself before midnight, and close
    it a few minutes later. Call while holding lock (like check_midnight()).

    settings in cards.json (minutes before midnight):
      auto_vote_minutes       when to start, default 30 (0 turns it off)
      auto_vote_open_minutes  how long it stays open, default 10
      auto_vote_bonus         points for the winner, default 5
    It votes on photos, or on haikus if there aren't two photos yet. It only
    happens once, and not while the host is already running a vote. If the
    server was down for the whole window, it's skipped rather than started late."""
    s = settings()
    start_at = s.get("auto_vote_minutes", 30)
    close_at = start_at - s.get("auto_vote_open_minutes", 10)
    if not start_at:
        return
    minutes = hours_to_midnight() * 60
    vote = state["vote"]
    if not state["auto_vote_done"] and close_at < minutes <= start_at:
        state["auto_vote_done"] = True
        if not (vote and vote["open"]):
            for kind in ("photo", "haiku"):
                started = start_vote(kind, s.get("auto_vote_bonus", 5))
                if started:
                    state["auto_vote_id"] = started["id"]
                    break
        save()
    elif vote and vote["open"] and vote["id"] == state["auto_vote_id"] and minutes <= close_at:
        close_vote()
        save()


def vote_on_tv():
    """Is the vote on the TV? While open, and for VOTE_RESULTS_SECONDS after closing."""
    vote = state["vote"]
    if not vote:
        return False
    return vote["open"] or time.time() - vote.get("closed_at", 0) <= VOTE_RESULTS_SECONDS


def vote_view_for(pid):
    """The open vote as one guest's phone sees it. Haikus have no names (they
    may still come up in "Who said it?"); the guest's own entries are marked
    so they can't vote for themselves."""
    vote = state["vote"]
    if not vote or not vote["open"]:
        return None
    entries = []
    for e in vote["entries"]:
        item = {"key": e["key"], "mine": e["pid"] == pid}
        if vote["kind"] == "photo":
            item.update(url=e["url"], name=e["name"])
        else:
            item["lines"] = e["lines"]
        entries.append(item)
    return {
        "id": vote["id"],
        "kind": vote["kind"],
        "label": VOTE_KINDS[vote["kind"]],
        "bonus": vote["bonus"],
        "entries": entries,
        "voted": vote["votes"].get(pid),
    }


def vote_for_tv():
    """The vote as the TV shows it: while open, how many have voted (not who's
    winning, so nobody just follows the crowd); once closed, the winners."""
    vote = state["vote"]
    out = {"id": vote["id"], "kind": vote["kind"], "label": VOTE_KINDS[vote["kind"]], "open": vote["open"]}
    if vote["open"]:
        out["count"] = len(vote["votes"])
        out["entries"] = len(vote["entries"])
        out["thumbs"] = [e["url"] for e in vote["entries"]][-12:] if vote["kind"] == "photo" else []
    else:
        out["result"] = vote["result"]
    return out


def poll_on_tv():
    """Is the current poll on the TV right now? Call while holding lock.

    An open poll always is. A closed poll shows its final results for
    POLL_RESULTS_SECONDS, then leaves the TV by itself, unless the host
    brought it back from the poll log ("pinned"), which stays until hidden."""
    poll = state["poll"]
    if not poll:
        return False
    if poll["open"] or poll.get("pinned"):
        return True
    return time.time() - poll.get("closed_at", 0) <= POLL_RESULTS_SECONDS


def retire_poll():
    """Move the current poll into the log (it is being replaced or hidden)."""
    poll = state["poll"]
    if poll:
        poll["open"] = False
        poll.setdefault("closed_at", time.time())
        poll.pop("pinned", None)
        state["poll_log"].append(poll)
        del state["poll_log"][:-POLL_LOG_SIZE]  # keep only the most recent ones
    state["poll"] = None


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
        check_auto_vote()
        hist = state["history"]
        done = sum(1 for h in hist if h["result"] == "done")
        declined = sum(1 for h in hist if h["result"] == "declined")
        assigned = sum(state["assigned"].values())
        resolved = done + declined
        most, least = category_stats()

        limit = settings().get("tv_photo_limit", 8)
        visible = [ph for ph in state["photos"] if ph["status"] == "visible"]
        photos = [
            {"id": ph["id"], "url": "/photos/" + ph["file"], "name": ph["name"], "prompt": ph["prompt"]}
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

        poll = poll_summary(state["poll"]) if poll_on_tv() else None

        icon = None
        sync = state["icon_sync"]
        if sync:
            icon = {"found": len(sync["found"]), "total": len(sync["assign"])}

        flash = None
        fl = state["flash"]
        if fl and time.time() < fl["until"]:
            flash = {
                "token": fl["token"],
                "remaining": round(fl["until"] - time.time()),
                # exact seconds left, so the TV's timer bar can slide smoothly to the end
                "ends_in": round(fl["until"] - time.time(), 2),
                "total": fl.get("seconds", FLASH_SECONDS),
                "bonus": fl["bonus"],
                "claimed": len(fl["claimed"]),
            }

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
            # Haikus go up anonymously, so the "Who said it?" quiz still works.
            {
                k: m[k]
                for k in ("id", "kind", "name", "text", "lines")
                if k in m and not (k == "name" and m["kind"] == "haiku")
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
                "poll": poll,
                "vote": vote_for_tv() if vote_on_tv() else None,
                "icon": icon,
                "flash": flash,
                "feed": feed,
                "moments": spotlight,
                "mascot_line": mascot_line_for_tv(),
                "finale": bool(state["finale"]),
                "finale_kind": finale_kind(),
                # Every visible photo, for the finale slideshow (only sent then).
                "finale_photos": [{"url": "/photos/" + ph["file"], "name": ph["name"]} for ph in visible]
                if state["finale"]
                else [],
                "photo_total": len(visible),
                "party_stats": party_stats(state) if state["finale"] else None,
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
                "joining_open": not state["joining_closed"],
                "pulse": party_pulse(),
                "auto_vote": {
                    "minutes": settings().get("auto_vote_minutes", 30),
                    "open_minutes": settings().get("auto_vote_open_minutes", 10),
                    "done": state["auto_vote_done"],
                },
                "vote": (
                    {
                        "kind": state["vote"]["kind"],
                        "open": state["vote"]["open"],
                        "count": len(state["vote"]["votes"]),
                        "entries": len(state["vote"]["entries"]),
                        "result": state["vote"].get("result"),
                    }
                    if state["vote"]
                    else None
                ),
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
                    if h["result"] == "done" and h["answer"] is not None
                ][:60],
                "poll": poll_summary(state["poll"]) if state["poll"] else None,
                # Every poll tonight, newest first, the current one included.
                "poll_log": [
                    {**poll_summary(p), "on_tv": p is state["poll"] and poll_on_tv()}
                    for p in ([state["poll"]] if state["poll"] else []) + state["poll_log"][::-1]
                ],
                "icon": (
                    {"found": len(state["icon_sync"]["found"]), "total": len(state["icon_sync"]["assign"])}
                    if state["icon_sync"]
                    else None
                ),
                "finale": bool(state["finale"]),
                "finale_kind": finale_kind(),
                "presets": load_cards().get("poll_presets", []),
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


@app.post("/api/host/poll")
def host_poll():
    check_host()
    data = request.get_json(silent=True) or {}
    question = (data.get("question") or "").strip()
    kind = data.get("kind", "text")
    options = [o.strip() for o in data.get("options", []) if o.strip()]
    if not question or kind not in ("choice", "number", "text"):
        return jsonify({"error": "Need a question and a kind."}), 400
    if kind == "choice" and len(options) < 2:
        return jsonify({"error": "Choice polls need at least two options."}), 400
    with lock:
        retire_poll()  # the previous poll (and its answers) goes into the log
        state["poll"] = {
            "id": uuid.uuid4().hex[:6],
            "question": question,
            "kind": kind,
            "options": options,
            "answers": {},
            "open": True,
            "t": time.time(),
        }
        save()
    return jsonify({"ok": True})


@app.post("/api/host/poll/<action>")
def host_poll_action(action):
    """close: stop taking answers. clear: take it off the TV (into the log).
    show: put a poll's final results back on the TV, by id, until cleared."""
    check_host()
    if action not in ("close", "clear", "show"):
        return jsonify({"error": "Unknown action."}), 400
    with lock:
        if action == "close" and state["poll"]:
            state["poll"]["open"] = False
            state["poll"]["closed_at"] = time.time()
        elif action == "clear":
            retire_poll()
        elif action == "show":
            poll_id = (request.get_json(silent=True) or {}).get("id")
            current = state["poll"]
            if not (current and current["id"] == poll_id):
                old = next((p for p in state["poll_log"] if p["id"] == poll_id), None)
                if not old:
                    return jsonify({"error": "That poll isn't in the log."}), 404
                retire_poll()
                state["poll_log"].remove(old)
                state["poll"] = current = old
            # A re-shown poll is closed (no new answers) and stays on the TV.
            if not current["open"]:
                current["pinned"] = True
        save()
    return jsonify({"ok": True})


@app.post("/api/host/icons/<action>")
def host_icons(action):
    check_host()
    if action not in ("start", "clear"):
        return jsonify({"error": "Unknown action."}), 400
    with lock:
        if action == "clear":
            state["icon_sync"] = None
            save()
            return jsonify({"ok": True})
        pids = list(state["players"].keys())
        if len(pids) < 2:
            return jsonify({"error": "Need at least two players."}), 400
        random.shuffle(pids)
        groups = [pids[i : i + 2] for i in range(0, len(pids), 2)]
        if len(groups[-1]) == 1:  # odd one out joins the previous pair
            groups[-2].extend(groups.pop())
        icons = random.sample(ICONS, min(len(groups), len(ICONS)))
        assign, group_size = {}, {}
        for i, g in enumerate(groups):
            for pid in g:
                assign[pid] = icons[i % len(icons)]
                group_size[pid] = len(g)
        state["icon_sync"] = {
            "id": uuid.uuid4().hex[:6],
            "assign": assign,
            "group_size": group_size,
            "found": [],
        }
        save()
    return jsonify({"ok": True})


@app.post("/api/host/flash")
def host_flash():
    check_host()
    data = request.get_json(silent=True) or {}
    try:
        seconds = max(10, min(int(data.get("seconds", FLASH_SECONDS)), 600))
        bonus = max(1, min(int(data.get("bonus", 3)), 20))
    except (TypeError, ValueError):
        return jsonify({"error": "Seconds and points must be numbers."}), 400
    with lock:
        state["flash"] = {
            "token": uuid.uuid4().hex[:8],
            "until": time.time() + seconds,
            "seconds": seconds,
            "bonus": bonus,
            "claimed": [],
        }
        save()
    return jsonify({"ok": True})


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
        state["finale"] = kind if data.get("on") else False
        if not state["finale"]:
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
    drops off the scoreboard, the TV feed and the current poll. Their phone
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
        if state["poll"]:
            state["poll"]["answers"].pop(pid, None)
        if state["vote"] and state["vote"]["open"]:
            state["vote"]["votes"].pop(pid, None)
            removed_keys = {e["key"] for e in state["vote"]["entries"] if e["pid"] == pid}
            state["vote"]["entries"] = [e for e in state["vote"]["entries"] if e["pid"] != pid]
            # Votes for their entries no longer count either.
            state["vote"]["votes"] = {
                v: k for v, k in state["vote"]["votes"].items() if k not in removed_keys
            }
        if (state["mascot_line"] or {}).get("pid") == pid:
            state["mascot_line"] = None
        save()
    return jsonify({"ok": True})


@app.post("/api/host/joining")
def host_joining():
    """Open or close the game to new players: {"open": false} closes it."""
    check_host()
    open_ = bool((request.get_json(silent=True) or {}).get("open"))
    with lock:
        state["joining_closed"] = not open_
        save()
    return jsonify({"ok": True, "open": open_})


@app.post("/api/vote")
def api_vote():
    """A guest votes for one entry. They can change their vote until it closes."""
    data = request.get_json(silent=True) or {}
    pid, key = data.get("pid"), data.get("key")
    with lock:
        get_player(pid)
        vote = state["vote"]
        if not vote or not vote["open"]:
            return jsonify({"error": "The vote has closed."}), 400
        entry = next((e for e in vote["entries"] if e["key"] == key), None)
        if not entry:
            return jsonify({"error": "That isn't one of the choices."}), 400
        if entry["pid"] == pid:
            return jsonify({"error": "Nice try! Vote for someone else's."}), 400
        vote["votes"][pid] = key
        save()
    return jsonify({"ok": True})


@app.post("/api/host/vote")
def host_vote_start():
    """Start a vote: {"kind": "photo" or "haiku", "bonus": points for the winner}."""
    check_host()
    data = request.get_json(silent=True) or {}
    kind = data.get("kind")
    if kind not in VOTE_KINDS:
        return jsonify({"error": "Pick photo or haiku."}), 400
    try:
        bonus = int(data.get("bonus", 5))
    except (TypeError, ValueError):
        return jsonify({"error": "Bonus must be a whole number."}), 400
    with lock:
        vote = start_vote(kind, bonus)
        if not vote:
            return jsonify({"error": f"Need at least two {kind}s to vote on."}), 400
        save()
    return jsonify({"ok": True, "entries": len(vote["entries"])})


@app.post("/api/host/vote/<action>")
def host_vote_action(action):
    """close: count the votes, give the winner(s) the bonus, show them on the TV.
    clear: take the vote off the TV."""
    check_host()
    if action not in ("close", "clear"):
        return jsonify({"error": "Unknown action."}), 400
    with lock:
        vote = state["vote"]
        if not vote:
            return jsonify({"error": "No vote running."}), 400
        if action == "clear":
            state["vote_log"].append(vote)
            state["vote"] = None
        elif vote["open"]:
            close_vote()
        save()
    return jsonify({"ok": True, "result": (state["vote"] or {}).get("result")})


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
        return jsonify({"error": "Something went wrong on our end. Try again."}), 500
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
