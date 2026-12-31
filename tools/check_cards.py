"""Check cards.json for mistakes before your guests find them.

    python tools/check_cards.py              # checks ./cards.json
    python tools/check_cards.py other.json

Errors (exit code 1) are things that would break the game. Warnings are
things that are probably not what you meant.

The server runs this same check every time cards.json changes. If an edit
has errors, the server keeps using the last good version and prints what is
wrong, so a typo during the party can't take the game down.
"""

import json
import re
import sys
from pathlib import Path

# Keep in sync with the card handlers in pages/play.html (drawCard) and with
# api_respond / api_photo in app.py. DEVELOPMENT.md has the checklist for
# adding a new card type.
CARD_TYPES = {
    "confirm",
    "text",
    "number",
    "photo",
    "draw",
    "timer",
    "gforce",
    "who_said_it",
    "haiku",
    "compass",
    "tilt_carry",
    "face_down",
    "stop_clock",
    "poll",
    "trivia",
    "best_of",
    "ask_about",
}
PHASES = {"early", "mid", "late"}
CAMERAS = {"user", "environment", "library"}
POLL_OPTIONS = (2, 6)  # a poll card has 2 to 6 answers to tap
POLL_OPTION_CHARS = 30  # each one fits on a phone button and a TV bar
GRADES = {"minutes_to_midnight", "average_answer"}
KNOWN_PLACEHOLDERS = {"thing", "albert_handle", "asked", "name", "answer"}
PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")
LONG_PROMPT = 140  # characters; longer prompts get cramped on a phone


IMAGE_RE = re.compile(r"^[A-Za-z0-9_-]+\.(png|gif|webp|jpg|jpeg)$")  # a plain file name, no folders


def _check_image(where, name, assets_dir, errors):
    if not isinstance(name, str) or not IMAGE_RE.match(name):
        errors.append(
            f'{where}: image must be a file name like "dog.png" (letters, digits, - and _) kept in pages/assets/.'
        )
    elif assets_dir is not None and not (Path(assets_dir) / name).is_file():
        errors.append(f'{where}: image "{name}" was not found in pages/assets/.')


def _is_number(value):
    return isinstance(value, int | float) and not isinstance(value, bool)


def _check_card(i, card, draw_things, settings, assets_dir, errors, warnings):
    cid = card.get("id") if isinstance(card, dict) else None
    where = f'card #{i + 1} ("{cid}")' if cid else f"card #{i + 1}"
    if not isinstance(card, dict):
        errors.append(f"{where}: must be an object.")
        return None

    for field in ("id", "category", "prompt"):
        if not isinstance(card.get(field), str) or not card[field].strip():
            errors.append(f'{where}: "{field}" is required (non-empty text).')
    if "hint" in card and not isinstance(card["hint"], str):
        errors.append(f'{where}: "hint" must be text.')
    # "once": never dealt again after it is done. "starter": can be someone's first card.
    # "mascot_caption": the answer becomes the TV mascot's speech bubble (text cards only).
    for flag in ("once", "starter", "mascot_caption"):
        if flag in card and not isinstance(card[flag], bool):
            errors.append(f'{where}: "{flag}" must be true or false.')
    if card.get("mascot_caption") and card.get("type") != "text":
        errors.append(
            f'{where}: "mascot_caption" only works on text cards (the answer is what the mascot says).'
        )
    if card.get("mascot_caption") and not settings.get("mascot"):
        warnings.append(
            f'{where}: has "mascot_caption" but settings has no "mascot", so nothing will show on the TV.'
        )

    if "image" in card:
        _check_image(where, card["image"], assets_dir, errors)

    ctype = card.get("type")
    if ctype not in CARD_TYPES:
        errors.append(f'{where}: unknown type "{ctype}". Use one of: {", ".join(sorted(CARD_TYPES))}.')

    if "points" in card and (not _is_number(card["points"]) or card["points"] < 0):
        errors.append(f'{where}: "points" must be a number, 0 or more.')

    weights = card.get("weights")
    if weights is not None:
        if not isinstance(weights, dict):
            errors.append(f'{where}: "weights" must look like {{"early": 1, "mid": 1, "late": 1}}.')
        else:
            for phase, w in weights.items():
                if phase not in PHASES:
                    errors.append(f'{where}: weights has unknown phase "{phase}" (use early, mid, late).')
                elif not _is_number(w) or w < 0:
                    errors.append(f'{where}: weight for "{phase}" must be a number, 0 or more.')

    if "range" in card:
        # "range": [lowest, highest] a number card accepts, e.g. [1, 120] for an age.
        rng = card["range"]
        ok = (
            ctype == "number"
            and isinstance(rng, list)
            and len(rng) == 2
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in rng)
            and rng[0] < rng[1]
        )
        if not ok:
            errors.append(f'{where}: "range" only works on number cards, as [lowest, highest].')
    # Word limits on text cards: "max_words": 3, or "min_words" and
    # "max_words" both 5 for "exactly five words".
    for key in ("min_words", "max_words"):
        if key in card:
            value = card[key]
            if ctype != "text" or not isinstance(value, int) or isinstance(value, bool) or value < 1:
                errors.append(f'{where}: "{key}" only works on text cards, as a whole number (1 or more).')
    if isinstance(card.get("min_words"), int) and isinstance(card.get("max_words"), int):
        if card["min_words"] > card["max_words"]:
            errors.append(f'{where}: "min_words" is bigger than "max_words".')
    # "tv_line": what the TV says when someone does this card, with {name}
    # (who did it) and {answer} (what they typed) filled in.
    if "tv_line" in card:
        line = card["tv_line"]
        if not isinstance(line, str) or not line.strip():
            errors.append(f'{where}: "tv_line" must be a sentence, e.g. "{{name}} found it!".')
        else:
            for name in PLACEHOLDER_RE.findall(line):
                if name not in ("name", "answer"):
                    errors.append(f'{where}: "tv_line" can only use {{name}} and {{answer}}, not {{{name}}}.')
    # "hashtag": true turns a text answer into a hashtag (#LikeThis) by itself.
    if "hashtag" in card and (ctype != "text" or not isinstance(card["hashtag"], bool)):
        errors.append(f'{where}: "hashtag" only works on text cards, as true or false.')
    # "claim_bonus": a checkbox label; ticking it earns +1 (honor system).
    if "claim_bonus" in card and (
        ctype not in ("text", "number") or not isinstance(card["claim_bonus"], str)
    ):
        errors.append(f'{where}: "claim_bonus" only works on text or number cards, as the checkbox label.')
    if card.get("grade") == "average_answer":
        # "of" names the number card whose answers get averaged (checked in
        # validate(), once every id is known). "min_answers" is how many guests
        # must have answered it before this card can be dealt (default 10).
        if not isinstance(card.get("of"), str):
            errors.append(
                f'{where}: grade "average_answer" needs "of": the id of the number card to average.'
            )
        mins = card.get("min_answers", 10)
        if not isinstance(mins, int) or isinstance(mins, bool) or mins < 1:
            errors.append(f'{where}: "min_answers" must be a whole number, 1 or more.')
    if ctype == "compass":
        # "target": the place to point at, e.g. {"name": "Times Square", "lat": 40.758, "lng": -73.9855}.
        t = card.get("target")
        ok = (
            isinstance(t, dict)
            and isinstance(t.get("name"), str)
            and _is_number(t.get("lat"))
            and _is_number(t.get("lng"))
            and -90 <= t["lat"] <= 90
            and -180 <= t["lng"] <= 180
        )
        if not ok:
            errors.append(f'{where}: compass needs "target": {{"name": ..., "lat": ..., "lng": ...}}.')
        # Optional "declination": how far magnetic north is from true north where
        # the party is, in degrees (negative = west, e.g. -11 for Maryland).
        # Phone compasses point at magnetic north, so the phone adds this.
        elif "declination" in t and not (_is_number(t["declination"]) and -30 <= t["declination"] <= 30):
            errors.append(
                f'{where}: "declination" must be a number of degrees from -30 to 30 (west is negative).'
            )
    # Sensor games: how long they last and how hard they are.
    #   tilt_carry: "seconds" to walk, "max_tilt" degrees before it spills
    #   face_down:  "seconds" the phone must lie face down
    #   stop_clock: "target_seconds" to stop at, "hide_after" seconds before the clock vanishes
    limits = {
        "tilt_carry": {"seconds": (5, 120), "max_tilt": (5, 80)},
        "face_down": {"seconds": (10, 600)},
        "stop_clock": {"target_seconds": (2, 60), "hide_after": (0, 60)},
    }
    for key, (low, high) in limits.get(ctype, {}).items():
        value = card.get(key)
        if not _is_number(value) or not low <= value <= high:
            errors.append(f'{where}: {ctype} needs "{key}", a number from {low} to {high}.')
    if (
        ctype == "stop_clock"
        and _is_number(card.get("hide_after"))
        and _is_number(card.get("target_seconds"))
    ):
        if card["hide_after"] >= card["target_seconds"]:
            errors.append(
                f'{where}: "hide_after" must be less than "target_seconds", or the clock never hides.'
            )
    if "quiz" in card:
        # "quiz": the "Who said it?" question this card's answers turn into,
        # e.g. "Who's never going to eat {answer}?".
        quiz = card["quiz"]
        if ctype != "text" or not isinstance(quiz, str) or "{answer}" not in quiz:
            errors.append(f'{where}: "quiz" only works on text cards, as a sentence with {{answer}} in it.')
    if "paused" in card and not isinstance(card["paused"], bool):
        errors.append(f'{where}: "paused" must be true or false.')
    if "quiz_lowercase" in card and (not isinstance(card["quiz_lowercase"], bool) or "quiz" not in card):
        errors.append(f'{where}: "quiz_lowercase" must be true or false, on a card with a "quiz".')
    if ctype == "who_said_it":
        # "from" lists the text cards whose answers can be quoted. Checked
        # against the other cards in validate(), once every id is known.
        sources = card.get("from")
        if not isinstance(sources, list) or not sources or not all(isinstance(s, str) for s in sources):
            errors.append(f'{where}: who_said_it needs "from": a list of text card ids to quote.')
    if ctype == "ask_about":
        # "from": the text card whose answers it sends guests to ask about, e.g.
        # "wish_asked". The prompt names the guest ({name}) and their answer ({answer}).
        if not isinstance(card.get("from"), str):
            errors.append(f'{where}: ask_about needs "from": the id of one text card.')
        text = card.get("prompt") if isinstance(card.get("prompt"), str) else ""
        if "{name}" not in text or "{answer}" not in text:
            errors.append(f"{where}: an ask_about prompt needs both {{name}} and {{answer}}.")
    if ctype in ("poll", "trivia") or "options" in card:
        # "options": the answers to tap, e.g. ["Kiss", "Hug", "High-five"].
        opts = card.get("options")
        low, high = POLL_OPTIONS
        ok = (
            ctype in ("poll", "trivia")
            and isinstance(opts, list)
            and low <= len(opts) <= high
            and all(isinstance(o, str) and o.strip() and len(o) <= POLL_OPTION_CHARS for o in opts)
        )
        if not ok:
            errors.append(
                f'{where}: poll and trivia cards need "options": {low} to {high} answers, each up to'
                f" {POLL_OPTION_CHARS} characters (and only poll and trivia cards have options)."
            )
        elif len(set(o.strip().lower() for o in opts)) < len(opts):
            errors.append(f"{where}: two of the options are the same.")
        elif ctype == "trivia" and card.get("answer") not in opts:
            # "answer": the right one, written exactly as in "options".
            errors.append(
                f'{where}: trivia cards need an "answer" that is one of the "options", word for word.'
            )
    if ctype == "trivia" and not (isinstance(card.get("fact"), str) and card["fact"].strip()):
        errors.append(f'{where}: trivia cards need a "fact": one sentence shown after answering.')
    if ctype == "timer" and (not _is_number(card.get("minutes")) or card["minutes"] <= 0):
        errors.append(f'{where}: timer needs "minutes" greater than 0.')
    if ctype == "photo" and "camera" in card and card["camera"] not in CAMERAS:
        errors.append(f"{where}: camera must be one of {', '.join(sorted(CAMERAS))}.")
    if "grade" in card and (ctype != "number" or card["grade"] not in GRADES):
        errors.append(f'{where}: "grade" only works on number cards, one of {", ".join(sorted(GRADES))}.')

    prompt = card.get("prompt") if isinstance(card.get("prompt"), str) else ""
    for name in PLACEHOLDER_RE.findall(prompt):
        if name == "thing" and (ctype != "draw" or not draw_things):
            errors.append(f"{where}: {{thing}} only works on draw cards, and needs draw_things.")
        elif name == "asked" and ctype != "who_said_it":
            errors.append(f"{where}: {{asked}} only works on who_said_it cards.")
        elif name in ("name", "answer") and ctype != "ask_about":
            errors.append(f"{where}: {{{name}}} only works in the prompt of ask_about cards.")
        elif name == "albert_handle" and not settings.get("albert_handle"):
            warnings.append(f'{where}: uses {{albert_handle}} but settings has no "albert_handle".')
        elif name not in KNOWN_PLACEHOLDERS:
            warnings.append(f"{where}: {{{name}}} is not a known placeholder and will show as typed.")
    if len(prompt) > LONG_PROMPT:
        warnings.append(f"{where}: prompt is {len(prompt)} characters; consider shortening for phones.")
    return cid


def validate(data, assets_dir=None):
    """Return (errors, warnings), two lists of readable strings."""
    errors, warnings = [], []
    if not isinstance(data, dict):
        return ['cards.json must be a JSON object with a "cards" list.'], []

    settings = data.get("settings", {})
    if not isinstance(settings, dict):
        errors.append('"settings" must be an object.')
        settings = {}
    if settings.get("mascot") is not None:
        _check_image("settings.mascot", settings["mascot"], assets_dir, errors)
    draw_things = data.get("draw_things", [])
    if not isinstance(draw_things, list) or not all(isinstance(t, str) for t in draw_things):
        errors.append('"draw_things" must be a list of text.')
        draw_things = []

    cards = data.get("cards")
    if not isinstance(cards, list) or not cards:
        errors.append('"cards" must be a non-empty list.')
        cards = []

    seen_ids = {}
    for i, card in enumerate(cards):
        cid = _check_card(i, card, draw_things, settings, assets_dir, errors, warnings)
        if cid is None:
            continue
        if cid in seen_ids:
            errors.append(f'card #{i + 1}: id "{cid}" is already used by card #{seen_ids[cid]}.')
        seen_ids.setdefault(cid, i + 1)

    # A who_said_it card quotes answers to the cards in its "from" list, so
    # those must exist and be text cards (photos and numbers make bad quotes).
    tv_lines = {
        c["id"] for c in cards if isinstance(c, dict) and isinstance(c.get("id"), str) and "tv_line" in c
    }
    types_by_id = {
        c["id"]: c.get("type") for c in cards if isinstance(c, dict) and isinstance(c.get("id"), str)
    }
    for i, card in enumerate(cards):
        if not isinstance(card, dict) or card.get("type") != "who_said_it":
            continue
        sources = card.get("from")
        for source in sources if isinstance(sources, list) else []:
            if source not in types_by_id:
                errors.append(f'card #{i + 1}: "from" names "{source}", but there is no card with that id.')
            elif types_by_id[source] not in ("text", "haiku"):
                errors.append(f'card #{i + 1}: "from" names "{source}", which is not a text or haiku card.')
            elif source in tv_lines:
                # Showing the answer with its author on the TV would give the quiz away.
                errors.append(
                    f'card #{i + 1}: "from" names "{source}", which has a "tv_line" (that spoils the quiz).'
                )

    for i, card in enumerate(cards):
        if isinstance(card, dict) and card.get("type") == "ask_about" and isinstance(card.get("from"), str):
            if types_by_id.get(card["from"]) != "text":
                errors.append(f'card #{i + 1}: "from" names "{card["from"]}", which is not a text card.')

    for i, card in enumerate(cards):
        if not isinstance(card, dict) or card.get("type") != "best_of":
            continue
        # A vote card: "of" is the card whose photos or haikus it votes on, or a
        # list of cards that share one vote (["selfie_2026", "selfie_2027"]).
        # "label" finishes "Best ..." (e.g. "selfie").
        of = card.get("of")
        sources = [of] if isinstance(of, str) else of if isinstance(of, list) and of else None
        if not sources or not all(isinstance(s, str) and s in types_by_id for s in sources):
            errors.append(
                f'card #{i + 1}: vote cards need "of": the id of a photo, drawing or haiku card (or a list of them).'
            )
        else:
            kinds = {types_by_id[s] for s in sources}
            if not kinds <= {"photo", "draw", "haiku"}:
                errors.append(f'card #{i + 1}: "of" names a card that is not a photo, drawing or haiku card.')
            elif "haiku" in kinds and len(kinds) > 1:
                errors.append(f"card #{i + 1}: one vote can't mix haikus with pictures.")
        if not (isinstance(card.get("label"), str) and card["label"].strip()):
            errors.append(
                f'card #{i + 1}: vote cards need a "label", like "selfie" (shown as "Best selfie").'
            )
        for key in ("min_entries", "show"):
            if key in card and (not isinstance(card[key], int) or card[key] < 2):
                errors.append(f'card #{i + 1}: "{key}" must be a whole number, 2 or more.')

    for i, card in enumerate(cards):
        if not isinstance(card, dict) or card.get("grade") != "average_answer":
            continue
        of = card.get("of")
        if isinstance(of, str) and of not in types_by_id:
            errors.append(f'card #{i + 1}: "of" names "{of}", but there is no card with that id.')
        elif isinstance(of, str) and types_by_id[of] != "number":
            errors.append(f'card #{i + 1}: "of" names "{of}", which is not a number card.')

    for key in (
        "skip_wait_seconds",
        "tv_photo_limit",
    ):
        if key in settings and (not _is_number(settings[key]) or settings[key] < 0):
            errors.append(f'settings: "{key}" must be a number, 0 or more.')
    for key in ("auto_vote_minutes", "auto_vote_open_minutes"):
        if key in settings:
            warnings.append(
                f'settings: "{key}" is no longer used: votes are vote cards now (type "best_of").'
            )
    if "flat_points" in settings and not isinstance(settings["flat_points"], bool):
        errors.append('settings: "flat_points" must be true or false.')
    if cards and not any(isinstance(c, dict) and c.get("starter") for c in cards):
        warnings.append('no card has "starter": true, so a new guest could get any card first.')

    handle = str(settings.get("albert_handle", ""))
    if "edit me" in handle.lower():
        warnings.append('settings.albert_handle still says "edit me". Put the real payment handle there.')

    if "poll_presets" in data:
        warnings.append('"poll_presets" is no longer used: polls are cards now (type "poll").')

    return errors, warnings


def main(argv):
    path = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parent.parent / "cards.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"ERROR: could not read {path}: {exc}")
        return 1
    errors, warnings = validate(data, assets_dir=path.resolve().parent / "pages" / "assets")
    for w in warnings:
        print(f"warning: {w}")
    for e in errors:
        print(f"ERROR: {e}")
    n = len(data.get("cards", [])) if isinstance(data, dict) else 0
    print(f"{path.name}: {n} cards, {len(errors)} errors, {len(warnings)} warnings")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
