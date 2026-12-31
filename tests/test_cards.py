"""cards.json: the shipped file is valid, the checker catches mistakes, and
the server survives a bad edit while the game is running."""

import copy
import json
import os
import time
from pathlib import Path

import pytest
from helpers import ROOT, game

from tools.check_cards import validate

SHIPPED = json.loads((ROOT / "cards.json").read_text(encoding="utf-8"))


def test_shipped_cards_are_valid():
    errors, warnings = validate(SHIPPED, assets_dir=ROOT / "pages" / "assets")
    assert errors == []


def test_image_fields_are_checked():
    assets = ROOT / "pages" / "assets"

    def card_image(value):
        def mutate(d):
            d["cards"][0]["image"] = value

        data = copy.deepcopy(SHIPPED)
        mutate(data)
        return validate(data, assets_dir=assets)[0]

    assert card_image("dog.png") == []
    assert any("file name like" in e for e in card_image("../dog.png"))
    assert any("file name like" in e for e in card_image("pages/assets/dog.png"))
    assert any("file name like" in e for e in card_image("dog.svg"))
    assert any("file name like" in e for e in card_image(7))
    assert any("not found" in e for e in card_image("ghost.png"))


def test_mascot_setting_is_checked():
    data = copy.deepcopy(SHIPPED)
    data["settings"]["mascot"] = "ghost.png"
    assert any(
        "settings.mascot" in e and "not found" in e
        for e in validate(data, assets_dir=ROOT / "pages" / "assets")[0]
    )
    data["settings"]["mascot"] = "a/b.png"
    assert any("settings.mascot" in e for e in validate(data)[0])
    del data["settings"]["mascot"]  # no mascot at all is fine
    assert validate(data)[0] == []


def test_there_are_enough_cards_for_a_party():
    assert len(SHIPPED["cards"]) >= 20


def edited(mutate):
    data = copy.deepcopy(SHIPPED)
    mutate(data)
    return validate(data)[0]


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda d: d["cards"].append(dict(d["cards"][0])), "already used"),
        (lambda d: d["cards"][0].update(type="teleport"), "unknown type"),
        (lambda d: d["cards"][0].pop("prompt"), '"prompt" is required'),
        (lambda d: d["cards"][0].update(points=-1), '"points" must be a number'),
        (lambda d: d["cards"][0].update(weights={"noon": 1}), "unknown phase"),
        (lambda d: d["cards"][0].update(weights={"early": "lots"}), "must be a number"),
        (lambda d: d["cards"][0].update(type="timer", minutes=0), "minutes"),
        (lambda d: d["cards"][0].update(camera="rear"), "camera must be"),
        (lambda d: d["cards"][0].update(grade="vibes"), '"grade" only works'),
        (lambda d: d["cards"][0].update(once="yes"), '"once" must be true or false'),
        (lambda d: d["cards"][0].update(starter=1), '"starter" must be true or false'),
        (lambda d: d["cards"][0].update(mascot_caption="yes"), '"mascot_caption" must be true or false'),
        (lambda d: d["cards"][0].update(mascot_caption=True), '"mascot_caption" only works on text cards'),
        (lambda d: d["cards"][0].update(type="who_said_it"), 'who_said_it needs "from"'),
        (lambda d: d["cards"][0].update(type="text", range=[1, 120]), '"range" only works on number cards'),
        (lambda d: d["cards"][0].update(type="photo", max_words=3), '"max_words" only works on text cards'),
        (lambda d: d["cards"][0].update(type="text", min_words=0), '"min_words" only works on text cards'),
        (lambda d: d["cards"][0].update(type="text", min_words=5, max_words=3), '"min_words" is bigger'),
        (lambda d: d["cards"][0].update(type="photo", claim_bonus="Yes"), '"claim_bonus" only works'),
        (lambda d: d["cards"][0].update(tv_line="{name} did {thing}"), "can only use {name} and {answer}"),
        (lambda d: d["cards"][0].update(tv_line=""), '"tv_line" must be a sentence'),
        (lambda d: d["cards"][0].update(type="compass"), 'compass needs "target"'),
        (lambda d: d["cards"][0].update(type="tilt_carry", seconds=20), 'tilt_carry needs "max_tilt"'),
        (lambda d: d["cards"][0].update(type="face_down", seconds=5), 'face_down needs "seconds"'),
        (
            lambda d: d["cards"][0].update(type="stop_clock", target_seconds=10, hide_after=12),
            "the clock never hides",
        ),
        (
            lambda d: d["cards"][0].update(type="compass", target={"name": "X", "lat": 95, "lng": 0}),
            'compass needs "target"',
        ),
        (
            lambda d: d["cards"][0].update(
                type="compass", target={"name": "X", "lat": 1, "lng": 1, "declination": 45}
            ),
            '"declination" must be a number',
        ),
        (
            lambda d: next(c for c in d["cards"] if c["id"] == "my_talent").update(
                tv_line="{name}: {answer}"
            ),
            "spoils the quiz",
        ),
        (lambda d: d["cards"][0].update(type="number", range=[120, 1]), '"range" only works on number cards'),
        (lambda d: d["cards"][0].update(type="number", grade="average_answer"), 'needs "of"'),
        (
            lambda d: d["cards"][0].update(type="number", grade="average_answer", of="nope"),
            "no card with that id",
        ),
        (
            lambda d: d["cards"][0].update(type="number", grade="average_answer", of="duplo"),
            "not a number card",
        ),
        (
            lambda d: d["cards"][0].update(type="number", grade="average_answer", of="age", min_answers=0),
            '"min_answers" must be a whole number',
        ),
        (lambda d: d["cards"][0].update(type="who_said_it", **{"from": ["nope"]}), "no card with that id"),
        (
            lambda d: d["cards"][0].update(type="who_said_it", **{"from": ["duplo"]}),
            "not a text or haiku card",
        ),
        (lambda d: d["settings"].update(skip_wait_seconds=-5), '"skip_wait_seconds" must be a number'),
        (lambda d: d.update(cards=[]), "non-empty list"),
        (lambda d: d["cards"][0].update(type="poll", options=["Only one"]), "poll and trivia cards need"),
        (
            lambda d: d["cards"][0].update(prompt="Who said {asked}?"),
            "{asked} only works on who_said_it cards",
        ),
        (
            lambda d: d["cards"][0].update(type="text", quiz="Who likes it?"),
            '"quiz" only works on text cards',
        ),
        (
            lambda d: d["cards"][0].update(type="photo", quiz="Who took {answer}?"),
            '"quiz" only works on text cards',
        ),
        (lambda d: d["cards"][0].update(type="text", quiz_lowercase=True), '"quiz_lowercase" must be'),
        (lambda d: d["cards"][0].update(paused="yes"), '"paused" must be true or false'),
        (lambda d: d["cards"][0].update(type="best_of", label="x"), 'vote cards need "of"'),
        (
            lambda d: d["cards"][0].update(type="best_of", of="intro", label="x"),
            "not a photo, drawing or haiku card",
        ),
        (lambda d: d["cards"][0].update(type="best_of", of="selfie"), 'vote cards need a "label"'),
        (
            lambda d: d["cards"][0].update(type="best_of", of=["selfie", "nope"], label="x"),
            'vote cards need "of"',
        ),
        (
            lambda d: d["cards"][0].update(type="best_of", of=["camera_roll", "haiku"], label="x"),
            "can't mix haikus with pictures",
        ),
        (lambda d: d["cards"][0].update(type="poll"), "poll and trivia cards need"),
        (lambda d: d["cards"][0].update(type="poll", options=["Yes", "x" * 31]), "up to 30 characters"),
        (
            lambda d: d["cards"][0].update(type="text", options=["A", "B"]),
            "only poll and trivia cards have options",
        ),
        (lambda d: d["cards"][0].update(type="poll", options=["Yes", "yes "]), "are the same"),
        (
            lambda d: d["cards"][0].update(type="trivia", options=["A", "B"], answer="C", fact="F"),
            'need an "answer" that is one of the "options"',
        ),
        (lambda d: d["cards"][0].update(type="trivia", options=["A", "B"], answer="A"), 'need a "fact"'),
    ],
)
def test_checker_catches_mistakes(mutate, expected):
    assert any(expected in e for e in edited(mutate))


def test_checker_refuses_the_removed_secret_qr_type():
    def secret(d):
        d["cards"][0].update(type="secret_qr", code="plum42")

    assert any("secret_qr" in e for e in edited(secret))


def test_thing_placeholder_needs_a_draw_card_and_draw_things():
    def wrong_type(d):
        d["cards"][0]["prompt"] = "Draw {thing}"

    def no_things(d):
        d["draw_things"] = []

    assert any("{thing}" in e for e in edited(wrong_type))
    assert any("{thing}" in e for e in edited(no_things))


def test_checker_warns_about_the_placeholder_payment_handle():
    data = copy.deepcopy(SHIPPED)
    data["settings"]["albert_handle"] = "@someone (edit me)"
    assert any("edit me" in w for w in validate(data)[1])


def test_garbage_input_does_not_crash_the_checker():
    for junk in (None, [], "text", {"cards": "nope"}, {"cards": [1, None, "x"]}):
        errors, _ = validate(junk)
        assert errors


# ------------------------------------------------ live reloading survives bad edits


@pytest.fixture
def live_cards(tmp_path, monkeypatch):
    """A private copy of cards.json that the server is pointed at."""
    path = tmp_path / "cards.json"
    path.write_text(json.dumps(SHIPPED))
    monkeypatch.setattr(game, "CARDS_FILE", str(path))
    monkeypatch.setattr(game, "_cards_cache", {"mtime": 0, "bad_mtime": None, "data": None, "errors": []})

    def save(text):
        path.write_text(text)
        later = time.time() + save.tick
        save.tick += 5  # filesystems can have coarse timestamps; force a visible change
        os.utime(path, (later, later))

    save.tick = 5
    return save


def test_a_broken_edit_keeps_the_last_good_cards(live_cards, capsys):
    good = game.load_cards()
    live_cards("{ this is not json")
    assert game.load_cards() is good
    assert "could not read cards.json" in capsys.readouterr().out

    broken = copy.deepcopy(SHIPPED)
    broken["cards"][0]["type"] = "teleport"
    live_cards(json.dumps(broken))
    assert game.load_cards() is good


def test_a_bad_edit_is_only_reported_once(live_cards, capsys):
    game.load_cards()
    live_cards("{ nope")
    game.load_cards()
    capsys.readouterr()
    game.load_cards()
    game.load_cards()
    assert capsys.readouterr().out == ""


def test_a_fixed_edit_is_picked_up(live_cards):
    game.load_cards()
    live_cards("{ nope")
    game.load_cards()
    updated = copy.deepcopy(SHIPPED)
    updated["cards"].append({"id": "extra", "category": "Test", "type": "confirm", "prompt": "New one"})
    live_cards(json.dumps(updated))
    assert any(c["id"] == "extra" for c in game.load_cards()["cards"])


def test_a_broken_file_at_startup_raises_a_readable_error(live_cards):
    live_cards("{ nope")
    with pytest.raises(RuntimeError, match="cards.json has problems"):
        game.load_cards()


def test_removing_a_card_while_a_guest_holds_it_deals_a_new_one(live_cards, make_player):
    ann = make_player()
    ann.give("cheers")
    smaller = copy.deepcopy(SHIPPED)
    smaller["cards"] = [c for c in smaller["cards"] if c["id"] != "cheers"]
    live_cards(json.dumps(smaller))
    assert ann.me()["card"]["id"] != "cheers"


def test_cards_file_path_exists():
    assert Path(game.CARDS_FILE).exists()
