"""The game rules, exercised through the real HTTP API."""

import io
import json
import os
import random
from collections import Counter
from pathlib import Path

import pytest
from helpers import game
from PIL import Image

# ---------------------------------------------------------------- pages / joining


@pytest.mark.parametrize("path", ["/", "/play", "/tv", "/qr/join.png"])
def test_public_pages_load(client, path):
    assert client.get(path).status_code == 200


def test_host_pages_need_the_key(client):
    for path in (
        "/host",
        "/prompts",
        "/archive",
        "/api/host/data",
        "/api/host/cards",
        "/api/host/archive",
    ):
        assert client.get(path).status_code == 403
        assert client.get(f"{path}?key={game.HOST_KEY}").status_code == 200


def test_join_gives_a_card_and_rejects_blank_names(client, make_player):
    assert client.post("/api/join", json={"name": "  "}).status_code == 400
    ann = make_player("Ann")
    assert ann.me()["card"]["prompt"]
    assert ann.me()["name"] == "Ann"


def test_unknown_player_gets_404(client):
    assert client.get("/api/me?pid=nope").status_code == 404


# ---------------------------------------------------------------- answering cards


def test_confirm_card_awards_its_points(make_player):
    ann = make_player()
    ann.give("get_drink")
    assert ann.respond("get_drink").get_json()["points_earned"] == 1
    assert ann.points == 1


def test_text_card_needs_an_answer(make_player):
    ann = make_player()
    ann.give("intro")
    assert ann.respond("intro", answer="  ").status_code == 400
    assert ann.respond("intro", answer="Maria").get_json()["ok"]


def test_number_card_rejects_words(make_player):
    ann = make_player()
    ann.give("age")
    assert ann.respond("age", answer="lots").status_code == 400


def test_decline_scores_nothing_and_deals_a_new_card(make_player):
    ann = make_player()
    ann.give("cheers")
    assert ann.respond("cheers", "decline").get_json()["points_earned"] == 0
    assert ann.me()["card"]["id"] != "cheers"
    assert game.state["history"][-1]["result"] == "declined"


def test_answering_a_stale_card_is_rejected(make_player):
    ann = make_player()
    ann.give("cheers")
    ann.respond("cheers", "decline")
    assert ann.respond("cheers").status_code == 400


def test_photo_cards_cannot_be_answered_without_a_photo(make_player):
    ann = make_player()
    ann.give("selfie")
    assert ann.respond("selfie").status_code == 400


def test_midnight_guess_is_graded(make_player):
    ann = make_player()
    ann.give("t_midnight")  # fake clock says 300 minutes to go
    close = ann.respond("t_midnight", answer="295").get_json()
    assert close["points_earned"] == 3  # 1 + bonus 2
    ann.give("t_midnight")
    far = ann.respond("t_midnight", answer="100").get_json()
    assert far["points_earned"] == 1
    assert "off by 200" in far["note"]


def test_gforce_reading_is_recorded_and_shown(client, make_player):
    ann = make_player()
    ann.give("gforce")
    ann.respond("gforce", answer="3.42")
    assert client.get("/api/tv").get_json()["best_g"] == {"name": "Ann", "g": 3.42}


# ---------------------------------------------------------------- photos


def test_photo_upload_completes_the_card_and_is_resized(client, make_player):
    ann = make_player()
    ann.give("selfie")
    assert ann.upload("selfie").get_json()["points_earned"] == 3
    files = list(Path(game.UPLOADS).glob("*.jpg"))
    assert len(files) == 1
    assert max(Image.open(files[0]).size) <= 900
    assert len(client.get("/api/tv").get_json()["photos"]) == 1


def test_junk_upload_is_rejected(make_player):
    ann = make_player()
    ann.give("duplo")
    assert ann.upload("duplo", data=b"not an image").status_code == 400
    assert ann.me()["card"]["id"] == "duplo"  # still theirs to complete


def test_draw_prompt_names_the_thing_to_draw(make_player):
    ann = make_player()
    ann.give("draw")
    assert "a test thing" in ann.me()["card"]["prompt"]


def test_host_can_hide_a_photo_from_the_tv(client, make_player, host):
    ann = make_player()
    ann.give("selfie")
    ann.upload("selfie")
    photo = client.get("/api/host/data", headers=host).get_json()["photos"][0]
    client.post("/api/host/photo", json={"id": photo["id"], "status": "hidden"}, headers=host)
    assert client.get("/api/tv").get_json()["photos"] == []


def test_approve_photos_setting_hides_new_photos_until_approved(client, make_player, host, monkeypatch):
    monkeypatch.setattr(game, "settings", lambda: {"approve_photos": True})
    ann = make_player()
    ann.give("selfie")
    ann.upload("selfie")
    assert client.get("/api/tv").get_json()["photos"] == []
    photo = client.get("/api/host/data", headers=host).get_json()["photos"][0]
    client.post("/api/host/photo", json={"id": photo["id"], "status": "visible"}, headers=host)
    assert len(client.get("/api/tv").get_json()["photos"]) == 1


def test_a_card_can_carry_a_picture(client, make_player):
    ann = make_player()
    ann.give("crispy")
    assert ann.me()["card"]["image"] == "/assets/dog.png"
    ann.give("selfie")
    assert "image" not in ann.me()["card"]
    served = client.get("/assets/dog.png")
    assert served.status_code == 200 and served.mimetype == "image/png"


def test_assets_cannot_reach_outside_their_folder(client):
    assert client.get("/assets/nothing.png").status_code == 404
    assert client.get("/assets/..%2Fapp.py").status_code == 404
    assert client.get("/assets/..%2F..%2Fcards.json").status_code == 404


def test_the_tv_is_told_which_mascot_to_show(client):
    assert client.get("/api/config").get_json()["mascot"] == "/assets/dog.png"


def test_no_mascot_when_not_configured(client, monkeypatch):
    monkeypatch.setattr(game, "settings", lambda: {"party_name": "X"})
    assert client.get("/api/config").get_json()["mascot"] is None


# ---------------------------------------------------------------- timer


def test_timer_card(client, make_player):
    ann = make_player()
    ann.give("no_phone")
    assert ann.respond("no_phone").status_code == 400  # not started
    client.post("/api/card/start", json={"pid": ann.pid, "card_id": "no_phone"})
    assert ann.respond("no_phone").status_code == 400  # still running
    card = ann.me()["card"]
    minutes = game.card_by_id("no_phone")["minutes"]
    assert card["ready_at"] - card["started_at"] == minutes * 60
    game.state["players"][ann.pid]["current"]["started_at"] -= minutes * 60 + 1  # fast-forward
    assert ann.respond("no_phone").get_json()["points_earned"] == game.card_by_id("no_phone")["points"]


def test_secret_qr_hunt_is_gone(client, host):
    # The scavenger-hunt QR cards were removed; only the join and flash QRs remain.
    assert client.get("/s/plum42").status_code == 404
    assert client.get("/qr/secret/plum42.png").status_code == 404
    assert client.post("/api/secret", json={"code": "plum42"}).status_code == 404
    assert client.get("/host/print", headers=host).status_code == 404
    assert not any(c["type"] == "secret_qr" for c in game.load_cards()["cards"])


# ---------------------------------------------------------------- polls


# ---------------------------------------------------------------- icon match and flash QR


def test_qr_caching(client):
    assert client.get("/qr/join.png").headers["Cache-Control"] == "no-store"  # the address can change


# ---------------------------------------------------------------- TV, finale, host data


def test_tv_counters_and_leaderboard(client, make_player):
    ann, ben = make_player("Ann"), make_player("Ben")
    ann.give("get_drink")
    ann.respond("get_drink")
    ben.give("cheers")
    ben.respond("cheers", "decline")
    tv = client.get("/api/tv").get_json()
    assert (tv["players"], tv["completed"], tv["declined"]) == (2, 1, 1)
    assert (tv["completed_pct"], tv["declined_pct"]) == (50, 50)
    assert tv["leaderboard"][0] == {"name": "Ann", "points": 1}
    assert tv["most_popular"]["name"] == "Drinks"


def test_finale_hides_cards_and_can_be_turned_off(client, make_player, host):
    ann = make_player()
    client.post("/api/host/finale", json={"on": True}, headers=host)
    assert ann.me()["finale"] and ann.me()["card"] is None
    assert client.get("/api/tv").get_json()["finale"]
    client.post("/api/host/finale", json={"on": False}, headers=host)
    assert ann.me()["card"] is not None


def test_host_data_lists_answers(client, make_player, host):
    ann = make_player()
    ann.give("intro")
    ann.respond("intro", answer="Maria")
    data = client.get("/api/host/data", headers=host).get_json()
    assert data["answers"][0]["answer"] == "Maria"
    assert data["phase"] == "early"


# ---------------------------------------------------------------- dealing cards


def draws(pid, n):
    """Deal n cards to a player (forgetting what they have seen) and count them."""
    counts = Counter()
    game.state["assigned"] = {}
    for _ in range(n):
        game.state["players"][pid]["seen"] = {}
        counts[game.pick_card(pid)["card_id"]] += 1
    return counts


def test_whole_deck_gets_dealt(make_player):
    ann = make_player()
    random.seed(1)
    assert len(draws(ann.pid, 400)) >= 20


def test_player_sees_every_card_before_a_repeat(make_player):
    ann = make_player()
    # "Who said it?", vote and "guess the average" cards need other guests' answers,
    # so a lone guest never gets them.
    deck = len(
        [
            c
            for c in game.load_cards()["cards"]
            if c["type"] not in ("who_said_it", "best_of", "ask_about")
            and c.get("grade") != "average_answer"
            and not c.get("paused")
        ]
    )
    seen = []
    for _ in range(deck):
        card_id = ann.me()["card"]["id"]
        seen.append(card_id)
        game.state["players"][ann.pid].pop("skip_ready_at", None)  # no skip wait in this test
        ann.respond(card_id, "decline")
    assert len(set(seen)) == deck


def test_late_night_weights(make_player, monkeypatch):
    ann = make_player()
    random.seed(2)
    # Enough draws that a card on weight 0.2 still turns up a fair number of
    # times; with fewer, a small change to the deck can tip the comparison.
    early = draws(ann.pid, 2000)
    monkeypatch.setattr(game, "current_phase", lambda: "late")
    late = draws(ann.pid, 2000)
    assert late["no_phone"] == 0  # weight 0 in the last 45 minutes
    assert late["t_midnight"] > 3 * early["t_midnight"]  # "guess the time" gets likelier


def test_phases_follow_progress_and_last_call(client, make_player, host, monkeypatch):
    guests = [make_player(n) for n in ("Ann", "Ben")]
    assert game.current_phase() == "early"
    # Early lasts until the party has done EARLY_TASKS_PER_PLAYER tasks each, on average.
    for _ in range(game.EARLY_TASKS_PER_PLAYER):
        for g in guests:
            g.give("get_drink")
            g.respond("get_drink")
    assert game.current_phase() == "mid"
    client.post("/api/host/last_call", json={"on": True}, headers=host)
    assert game.current_phase() == "late"
    assert client.get("/api/host/data", headers=host).get_json()["dealing"]["why"] == "Last call"
    client.post("/api/host/last_call", json={"on": False}, headers=host)
    assert game.current_phase() == "mid"
    # The backup: the last 45 minutes before midnight count as late too.
    monkeypatch.setattr(game, "hours_to_midnight", lambda: 0.5)
    assert game.current_phase() == "late"


def test_last_call_needs_the_host_key(client):
    assert client.post("/api/host/last_call", json={"on": True}).status_code in (401, 403)


# ---------------------------------------------------------------- persistence


def test_state_is_saved_after_changes_and_reloads(make_player):
    ann = make_player("Ann")
    ann.give("get_drink")
    ann.respond("get_drink")
    on_disk = json.loads(Path(game.STATE_FILE).read_text())
    assert on_disk["players"][ann.pid]["points"] == 1
    assert game.load_state()["players"][ann.pid]["name"] == "Ann"


def test_reset_wipes_players_scores_and_photos(client, make_player, host):
    ann = make_player()
    ann.give("selfie")
    ann.upload("selfie")
    client.post("/api/host/reset", headers=host)
    assert game.state["players"] == {}
    assert list(Path(game.UPLOADS).glob("*.jpg")) == []
    assert client.get(f"/api/me?pid={ann.pid}").status_code == 404


def test_reset_archives_the_game_first(client, make_player, host):
    ann = make_player()
    ann.give("selfie")
    ann.upload("selfie")
    photo = game.state["photos"][0]["file"]
    name = client.post("/api/host/reset", headers=host).get_json()["archive"]
    folder = Path(game.ARCHIVE) / name
    assert name == game.today().isoformat()
    saved = json.loads((folder / "state.json").read_text())
    assert saved["players"][ann.pid]["name"] == "Ann"
    assert saved["history"][0]["photo"] == saved["photos"][0]["id"]
    assert (folder / "uploads" / photo).exists()  # moved, not deleted
    assert (folder / "cards.json").exists()


def test_reset_of_an_empty_game_archives_nothing(client, host):
    assert client.post("/api/host/reset", headers=host).get_json()["archive"] is None
    assert not Path(game.ARCHIVE).exists()


def test_two_games_on_one_day_get_separate_archive_folders(client, make_player, host):
    make_player()
    first = client.post("/api/host/reset", headers=host).get_json()["archive"]
    make_player()
    second = client.post("/api/host/reset", headers=host).get_json()["archive"]
    assert second == first + "-2"
    assert (Path(game.ARCHIVE) / first / "state.json").exists()


# ---------------------------------------------------------------- skipping, starter and once cards


def with_skip_wait(monkeypatch, seconds=20):
    """The party has no skip wait; these tests turn it back on."""
    real = game.settings
    monkeypatch.setattr(game, "settings", lambda: {**real(), "skip_wait_seconds": seconds})


def test_skipping_twice_in_a_row_has_to_wait(make_player, monkeypatch):
    with_skip_wait(monkeypatch)
    ann = make_player()
    ann.give("duplo")
    assert ann.respond("duplo", "decline").status_code == 200  # the first skip is free
    me = ann.me()
    assert me["skip_wait"] > 0
    second = ann.respond(me["card"]["id"], "decline")
    assert second.status_code == 400 and "skip again" in second.get_json()["error"]
    game.state["players"][ann.pid]["skip_ready_at"] = 0  # pretend the wait is over
    assert ann.respond(me["card"]["id"], "decline").status_code == 200


def test_doing_a_card_ends_the_skip_wait(make_player, monkeypatch):
    with_skip_wait(monkeypatch)
    ann = make_player()
    ann.give("duplo")
    ann.respond("duplo", "decline")
    ann.give("get_drink")
    ann.respond("get_drink")
    assert ann.me()["skip_wait"] == 0


def test_the_party_allows_unlimited_skips(make_player):
    assert game.settings()["skip_wait_seconds"] == 0  # cards.json, as set for the party
    ann = make_player()
    for _ in range(10):
        assert ann.me()["skip_wait"] == 0
        assert ann.respond(ann.me()["card"]["id"], "decline").status_code == 200


def test_new_guests_start_on_a_starter_card(make_player):
    starters = {c["id"] for c in game.load_cards()["cards"] if c.get("starter")}
    random.seed(3)
    for i in range(20):
        assert make_player(f"Guest{i}").me()["card"]["id"] in starters


def skip_through(player, times):
    """Skip `times` cards in a row (ignoring the skip wait); return the ids dealt."""
    dealt = []
    for _ in range(times):
        game.state["players"][player.pid].pop("skip_ready_at", None)
        card_id = player.me()["card"]["id"]
        dealt.append(card_id)
        player.respond(card_id, "decline")
    return dealt


def test_once_card_never_comes_back_after_it_is_done(make_player):
    ann = make_player()
    ann.give("venmo_albert")
    ann.respond("venmo_albert")
    deck = len(game.load_cards()["cards"])
    assert "venmo_albert" not in skip_through(ann, 3 * deck)  # three trips through the deck


def test_skipped_once_card_comes_back_with_the_deck(make_player):
    ann = make_player()
    ann.give("venmo_albert")
    ann.respond("venmo_albert", "decline")
    deck = len(game.load_cards()["cards"])
    assert "venmo_albert" in skip_through(ann, 2 * deck)


# ---------------------------------------------------------------- midnight, ending early, polls on the TV


def test_midnight_archives_a_game_that_is_still_on_and_starts_fresh(client, make_player, monkeypatch):
    ann = make_player()
    ann.give("get_drink")
    ann.respond("get_drink")
    with game.lock:  # Ann joined in the afternoon
        game.state["players"][ann.pid]["joined"] -= 10 * 3600
        for h in game.state["history"]:
            h["t"] -= 10 * 3600
    assert client.get("/api/tv").get_json()["players"] == 1
    monkeypatch.setattr(game, "hours_to_midnight", lambda: -0.01)  # just after midnight
    tv = client.get("/api/tv").get_json()
    assert tv["players"] == 0 and not tv["finale"]  # a fresh, empty game
    assert len(list(Path(game.ARCHIVE).iterdir())) == 1  # the old one is in the archive
    assert game.state["midnight_done"]


def test_a_game_begun_after_midnight_is_left_alone(client, make_player, monkeypatch):
    monkeypatch.setattr(game, "hours_to_midnight", lambda: -2.0)  # New Year's Day, 2am
    make_player()  # joined after midnight
    assert client.get("/api/tv").get_json()["players"] == 1
    assert not Path(game.ARCHIVE).exists() or not list(Path(game.ARCHIVE).iterdir())


def test_host_can_end_the_game_early_with_a_thank_you(client, make_player, host, monkeypatch):
    ann = make_player()
    client.post("/api/host/finale", json={"on": True, "kind": "thanks"}, headers=host)
    me = ann.me()
    assert me["finale"] and me["finale_kind"] == "thanks" and me["card"] is None
    assert client.get("/api/tv").get_json()["finale_kind"] == "thanks"
    # Midnight arriving later doesn't swap the thank-you for Happy New Year.
    monkeypatch.setattr(game, "hours_to_midnight", lambda: -0.01)
    assert client.get("/api/tv").get_json()["finale_kind"] == "thanks"
    assert client.post("/api/host/finale", json={"on": True, "kind": "rave"}, headers=host).status_code == 400


def test_finale_gets_every_photo_and_each_players_place(client, make_player, host):
    ann, ben, cal = make_player("Ann"), make_player("Ben"), make_player("Cal")
    ann.give("selfie")
    ann.upload("selfie")
    assert client.get("/api/tv").get_json()["finale_photos"] == []  # only sent during the finale
    client.post("/api/host/finale", json={"on": True}, headers=host)
    assert len(client.get("/api/tv").get_json()["finale_photos"]) == 1
    assert ann.me()["rank"] == 1
    assert ben.me()["rank"] == cal.me()["rank"] == 2  # tied scores share a place


def launch_poll(client, host, question):
    client.post("/api/host/poll", json={"question": question, "kind": "text"}, headers=host)
    return game.state["poll"]["id"]


# ---------------------------------------------------------------- the mascot's caption card


def test_answering_the_crispy_card_puts_crispy_on_the_tv(client, make_player):
    assert client.get("/api/tv").get_json()["mascot_line"] is None  # hidden until someone gives her a line
    ann = make_player("Ann")
    ann.give("crispy")
    reply = ann.respond("crispy", answer="Where are the snacks?").get_json()
    assert reply["note"] == "Crispy will say it on the TV." and reply["points_earned"] == 1
    line = client.get("/api/tv").get_json()["mascot_line"]
    assert line["text"] == "Where are the snacks?" and line["name"] == "Ann"


def test_the_next_crispy_answer_replaces_the_line(client, make_player):
    ann, ben = make_player("Ann"), make_player("Ben")
    ann.give("crispy")
    ann.respond("crispy", answer="Woof")
    first = client.get("/api/tv").get_json()["mascot_line"]
    game.state["mascot_line"]["t"] -= 5  # a few seconds later
    ben.give("crispy")
    ben.respond("crispy", answer="Happy New Year!")
    line = client.get("/api/tv").get_json()["mascot_line"]
    assert line["text"] == "Happy New Year!" and line["name"] == "Ben" and line["id"] != first["id"]


def test_crispy_leaves_after_three_minutes(client, make_player):
    ann = make_player()
    ann.give("crispy")
    ann.respond("crispy", answer="Woof")
    game.state["mascot_line"]["t"] -= game.MASCOT_LINE_SECONDS - 1
    assert client.get("/api/tv").get_json()["mascot_line"] is not None
    game.state["mascot_line"]["t"] -= 2
    assert client.get("/api/tv").get_json()["mascot_line"] is None


def test_skipping_or_other_cards_dont_make_crispy_talk(client, make_player):
    ann = make_player()
    ann.give("crispy")
    ann.respond("crispy", "decline")
    ann.give("intro")
    ann.respond("intro", answer="Maria")
    assert client.get("/api/tv").get_json()["mascot_line"] is None


# ---------------------------------------------------------------- "who said it?" card


def deal_who_said_it(player):
    """Deal this player's next card the real way, with every other card
    already seen, so the only card left is "who said it?" (if it can be dealt)."""
    with game.lock:
        p = game.state["players"][player.pid]
        p["seen"] = {c["id"]: "done" for c in game.load_cards()["cards"] if c["id"] != "who_said_it"}
        return game.pick_card(player.pid)["card_id"]


def test_who_said_it_waits_until_there_is_something_to_quote(make_player):
    ann, bob = make_player("Ann"), make_player("Bob")
    make_player("Cat")  # a third guest, so there is a wrong name to offer
    # Nobody has answered a quotable card yet, so it can't be dealt: the deck
    # starts over instead.
    assert deal_who_said_it(ann) != "who_said_it"
    bob.give("my_talent")
    bob.respond("my_talent", answer="Can lick his elbow")
    assert deal_who_said_it(ann) == "who_said_it"
    # Bob is never asked to guess his own answer.
    assert deal_who_said_it(bob) != "who_said_it"


def test_who_said_it_needs_a_wrong_name_to_offer(make_player):
    ann, bob = make_player("Ann"), make_player("Bob")
    bob.give("my_talent")
    bob.respond("my_talent", answer="Juggling")
    # Only two guests: the only possible name would be Bob, which is no game.
    assert deal_who_said_it(ann) != "who_said_it"
    make_player("Cat")
    assert deal_who_said_it(ann) == "who_said_it"


def test_who_said_it_shows_the_quote_but_not_the_answer(make_player):
    ann, bob = make_player("Ann"), make_player("Bob")
    make_player("Cat")  # a third guest, so there is a wrong name to offer
    bob.give("my_resolution")
    bob.respond("my_resolution", answer="Learn the banjo")
    deal_who_said_it(ann)
    card = ann.me()["card"]
    assert card["quote"] == "Learn the banjo"
    assert card["asked"] == "What's your 2027 resolution?"
    assert card["prompt"] == "Whose 2027 resolution is “Learn the banjo”?"  # the answer, made into a question
    assert sorted(card["choices"]) == ["Bob", "Cat"]  # never Ann herself
    assert "author" not in card and "Bob" not in json.dumps({k: v for k, v in card.items() if k != "choices"})


def test_who_said_it_right_and_wrong_guesses(make_player):
    ann, bob, cat = make_player("Ann"), make_player("Bob"), make_player("Cat")
    bob.give("my_talent")
    bob.respond("my_talent", answer="Juggling")
    cat.give("my_talent")
    cat.respond("my_talent", answer="Whistling")

    deal_who_said_it(ann)
    card = ann.me()["card"]
    author = "Bob" if card["quote"] == "Juggling" else "Cat"
    right = card["choices"].index(author)
    r = ann.respond("who_said_it", answer=str(right)).get_json()
    assert r["points_earned"] == 2 and author in r["note"]

    # The second deal must use the other quote (never the same one twice).
    deal_who_said_it(ann)
    card = ann.me()["card"]
    other = "Cat" if author == "Bob" else "Bob"
    assert card["quote"] == ("Juggling" if other == "Bob" else "Whistling")
    wrong = 1 - card["choices"].index(other)
    r = ann.respond("who_said_it", answer=wrong).get_json()
    assert r["points_earned"] == 0 and r["note"] == f"Nope, it was {other}!"
    assert ann.points == 2
    # Both quotes are used up, so Ann can't get the card again.
    assert deal_who_said_it(ann) != "who_said_it"


@pytest.mark.parametrize("answer", [None, "", "seven", 5, -1])
def test_who_said_it_needs_a_real_choice(make_player, answer):
    ann, bob = make_player("Ann"), make_player("Bob")
    make_player("Cat")  # a third guest, so there is a wrong name to offer
    bob.give("my_talent")
    bob.respond("my_talent", answer="Juggling")
    deal_who_said_it(ann)
    assert ann.respond("who_said_it", answer=answer).status_code == 400


def test_who_said_it_never_offers_the_same_name_twice(make_player):
    ann, bob = make_player("Ann"), make_player("Bob")
    make_player("bob")  # a second Bob would make two identical buttons
    make_player("Dee")
    bob.give("my_talent")
    bob.respond("my_talent", answer="Juggling")
    deal_who_said_it(ann)
    names = [n.lower() for n in ann.me()["card"]["choices"]]
    assert len(names) == len(set(names)) and "bob" in names


def test_who_said_it_only_quotes_answers_about_yourself(make_player):
    ann, bob = make_player("Ann"), make_player("Bob")
    make_player("Cat")
    # "Find out someone's talent" is about another guest, so it's never quoted:
    # it would be unclear whether to guess the writer or the person asked.
    bob.give("talent")
    bob.respond("talent", answer="Ann can juggle")
    assert deal_who_said_it(ann) != "who_said_it"
    bob.give("my_talent")
    bob.respond("my_talent", answer="Can juggle")
    assert deal_who_said_it(ann) == "who_said_it"
    assert ann.me()["card"]["quote"] == "Can juggle"


# ---------------------------------------------------------------- word limits + claim bonus


@pytest.mark.parametrize(
    "card_id, answer, error",
    [
        ("talent", "can juggle four flaming knives at once", None),
        (
            "talent",
            "can juggle four flaming knives at once while blindfolded",
            "That's 9 words. Trim it to 8.",
        ),
        ("best_2026", "saw eclipse from a canoe", None),
        ("best_2026", "saw the eclipse", "That's 3 words. It needs exactly 5."),
        ("best_2026", "saw the big eclipse from a canoe", "That's 7 words. It needs exactly 5."),
        ("resolution_2027", "finally learn guitar", None),
        ("my_2026", "a road trip to the coast", None),
        ("my_2026", "a long road trip to the coast with friends", "That's 9 words. Trim it to 8."),
    ],
)
def test_word_limits(make_player, card_id, answer, error):
    ann = make_player("Ann")
    ann.give(card_id)
    r = ann.respond(card_id, answer=answer)
    if error is None:
        assert r.status_code == 200
    else:
        assert r.status_code == 400 and r.get_json()["error"] == error


def test_word_limits_reach_the_phone(make_player):
    ann = make_player("Ann")
    ann.give("best_2026")
    card = ann.me()["card"]
    assert (card["min_words"], card["max_words"]) == (5, 5)


def test_claim_bonus_is_honor_system(make_player):
    ann, bob = make_player("Ann"), make_player("Bob")
    ann.give("fav_color")
    assert ann.me()["card"]["claim_bonus"] == "I guessed it before asking"
    assert ann.respond("fav_color", answer="Teal", claimed=True).get_json()["points_earned"] == 2
    bob.give("fav_color")
    assert bob.respond("fav_color", answer="Teal", claimed=False).get_json()["points_earned"] == 1


def test_claim_is_ignored_on_cards_without_a_claim_bonus(make_player):
    ann = make_player("Ann")
    ann.give("intro")
    assert ann.respond("intro", answer="We both hate cilantro", claimed=True).get_json()["points_earned"] == 1


# ---------------------------------------------------------------- age + "guess the average age"


def deal_only(player, card_id):
    """Deal the player's next card the real way, with every other card already
    seen, so card_id is the only card left (if it can be dealt yet)."""
    with game.lock:
        p = game.state["players"][player.pid]
        p["seen"] = {c["id"]: "done" for c in game.load_cards()["cards"] if c["id"] != card_id}
        return game.pick_card(player.pid)["card_id"]


def answer_ages(make_player, ages):
    players = []
    for i, age in enumerate(ages):
        guest = make_player(f"Guest{i}")
        guest.give("age")
        assert guest.respond("age", answer=str(age)).status_code == 200
        players.append(guest)
    return players


@pytest.mark.parametrize("age, ok", [("34", True), ("1", True), ("120", True), ("0", False), ("999", False)])
def test_age_must_be_believable(make_player, age, ok):
    ann = make_player("Ann")
    ann.give("age")
    r = ann.respond("age", answer=age)
    assert (r.status_code == 200) is ok
    if not ok:
        assert r.get_json()["error"] == "Pick a number from 1 to 120."


def test_age_card_sends_its_range_to_the_phone(make_player):
    ann = make_player("Ann")
    ann.give("age")
    assert ann.me()["card"]["range"] == [1, 120]


def test_average_age_card_waits_for_enough_ages(make_player):
    need = game.card_by_id("avg_age")["min_answers"]
    answer_ages(make_player, [30] * (need - 1))
    ann = make_player("Ann")
    assert deal_only(ann, "avg_age") != "avg_age"
    with game.lock:  # meanwhile the age question comes up more, to get there
        age = game.card_by_id("age")
        ctx = game.deal_context()
        assert "age" in ctx["average_sources"]
        without = {**ctx, "average_sources": set()}
        boosted, plain = game.deal_weight(age, "mid", ctx=ctx), game.deal_weight(age, "mid", ctx=without)
        assert boosted == game.AVERAGE_SOURCE_BOOST * plain
    answer_ages(make_player, [30])  # the last answer it needs unlocks it
    assert deal_only(ann, "avg_age") == "avg_age"
    with game.lock:
        assert "age" not in game.deal_context()["average_sources"]


def test_average_age_guess_is_graded(make_player):
    answer_ages(make_player, [20, 22, 24, 26, 28, 30, 32, 34, 36, 38])  # average 29
    ann, bob = make_player("Ann"), make_player("Bob")

    deal_only(ann, "avg_age")
    r = ann.respond("avg_age", answer="30").get_json()
    assert r["points_earned"] == 3  # 1 for the card + 2 for being within 2 years
    assert r["note"] == "The real average is 29.0 (10 players answered). You were off by 1.0. +2 bonus!"

    deal_only(bob, "avg_age")
    r = bob.respond("avg_age", answer="45").get_json()
    assert r["points_earned"] == 1
    assert "off by 16.0" in r["note"] and "Bonus" not in r["note"]


def test_each_guest_counts_once_in_the_average(make_player):
    ann, bob = answer_ages(make_player, [20, 40])
    ann.give("age")
    ann.respond("age", answer="30")  # Ann changes her answer: only the latest counts
    with game.lock:
        assert game.average_answer("age") == (35.0, 2)


def test_age_is_only_asked_once(make_player):
    (ann,) = answer_ages(make_player, [30])
    with game.lock:
        game.state["players"][ann.pid]["seen"] = {"age": "done"}
    seen = set()
    for _ in range(80):
        with game.lock:
            seen.add(game.pick_card(ann.pid)["card_id"])
            p = game.state["players"][ann.pid]
            p["seen"][p["current"]["card_id"]] = "done"
    assert "age" not in seen


# ---------------------------------------------------------------- prompts page


def test_prompts_page_lists_every_card_with_tonights_stats(client, make_player, host):
    ann, ben = make_player("Ann"), make_player("Ben")
    ann.give("get_drink")
    ann.respond("get_drink")
    ben.give("get_drink")
    ben.respond("get_drink", "decline")
    data = client.get("/api/host/cards", headers=host).get_json()
    assert [c["id"] for c in data["cards"]] == [c["id"] for c in game.load_cards()["cards"]]
    drink = next(c for c in data["cards"] if c["id"] == "get_drink")
    assert (drink["done"], drink["skipped"]) == (1, 1)
    assert drink["dealt"] == game.state["assigned"].get("get_drink", 0)  # real deals (give() skips the count)
    assert drink["weights"]["early"] == 2 and drink["starter"]
    assert data["phase"] == "early" and data["draw_things"]


# ---------------------------------------------------------------- past games page


def played_and_archived(client, make_player, host):
    """A short game (a card, a photo, a poll card), then reset. Returns the archive folder name."""
    ann, ben = make_player("Ann"), make_player("Ben")
    ann.give("get_drink")
    ann.respond("get_drink")
    ben.give("get_drink")
    ben.respond("get_drink", "decline")
    ann.give("selfie")
    ann.upload("selfie")
    for player, answer in [(ann, "Hug"), (ben, "Kiss")]:
        player.give("poll_midnight")
        player.respond("poll_midnight", answer=answer)
    return client.post("/api/host/reset", headers=host).get_json()["archive"]


def test_past_games_are_listed_newest_first(client, make_player, host):
    assert client.get("/api/host/archive", headers=host).get_json() == {"games": []}
    first = played_and_archived(client, make_player, host)
    make_player("Cat")
    second = client.post("/api/host/reset", headers=host).get_json()["archive"]
    games = client.get("/api/host/archive", headers=host).get_json()["games"]
    assert [g["name"] for g in games] == [second, first]
    old = games[1]
    assert (old["players"], old["winner"], old["photos"], old["polls"]) == (2, "Ann", 1, 1)
    assert old["done"] == 4  # Ann's drink, her selfie and both poll answers


def test_a_past_game_shows_scores_photos_polls_and_the_log(client, make_player, host):
    name = played_and_archived(client, make_player, host)
    game_ = client.get(f"/api/host/archive/{name}", headers=host).get_json()
    assert [p["name"] for p in game_["players"]] == ["Ann", "Ben"]
    assert (game_["players"][0]["done"], game_["players"][1]["skipped"]) == (3, 1)
    poll = game_["polls"][0]
    assert poll["question"] == "At midnight you're going for a…"
    assert sorted((a["name"], a["value"]) for a in poll["answers"]) == [("Ann", "Hug"), ("Ben", "Kiss")]
    selfie = next(h for h in game_["history"] if h["photo"])
    assert selfie["photo"] == game_["photos"][0]["url"]
    assert client.get(selfie["photo"], headers=host).status_code == 200  # the picture itself
    assert client.get(selfie["photo"]).status_code == 403  # host only
    assert client.get(f"/api/host/archive/{name}").status_code == 403


def test_a_past_game_that_does_not_exist_is_a_404(client, host):
    for name in ("2020-01-01", "nope", "..", "2026-12-31-x"):
        assert client.get(f"/api/host/archive/{name}", headers=host).status_code == 404
    assert client.get("/archive/photos/nope/x.jpg", headers=host).status_code == 404


# ---------------------------------------------------------------- upload limits


def png_bytes(width, height):
    """A black PNG: tiny as a file, however many pixels it has."""
    img = Image.new("1", (width, height))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


# 13000x13000 is caught by Pillow's own check; 6000x6000 (36 MP) only by ours.
@pytest.mark.parametrize("side", [13000, 6000])
def test_tiny_file_that_unpacks_into_a_giant_picture_is_refused(make_player, side):
    ann = make_player("Ann")
    ann.give("duplo")
    data = png_bytes(side, side)  # a few KB, but up to 169 megapixels (about 1 GB unpacked)
    assert len(data) < 100_000
    r = ann.upload("duplo", data)
    assert r.status_code == 400 and r.get_json()["error"] == "That picture is too large. Try a normal photo."
    assert ann.me()["card"]["id"] == "duplo"  # still their card; nothing was saved


def test_upload_over_the_size_limit_is_refused_before_reading(make_player):
    ann = make_player("Ann")
    ann.give("duplo")
    r = ann.upload("duplo", b"x" * (game.MAX_UPLOAD_MB * 1024 * 1024 + 1))
    assert r.status_code == 413 and "too big" in r.get_json()["error"]


def test_big_phone_photo_still_works(make_player):
    ann = make_player("Ann")
    ann.give("duplo")
    buf = io.BytesIO()
    Image.new("RGB", (6000, 4000), (200, 50, 50)).save(buf, "JPEG")  # 24 MP, like a new phone
    r = ann.upload("duplo", buf.getvalue())
    assert r.status_code == 200
    with game.lock:
        saved = game.state["photos"][-1]["file"]
    assert max(Image.open(os.path.join(game.UPLOADS, saved)).size) == 900


def test_photo_for_a_card_that_changed_meanwhile_is_refused(make_player, monkeypatch):
    ann = make_player("Ann")
    ann.give("duplo")
    real = game.shrink_photo

    def slow_shrink(stream):
        # While the photo is being processed (outside the lock), the card changes.
        ann.give("intro")
        return real(stream)

    monkeypatch.setattr(game, "shrink_photo", slow_shrink)
    r = ann.upload("duplo")
    assert r.status_code == 400 and "changed" in r.get_json()["error"]
    with game.lock:
        assert game.state["photos"] == []


# ---------------------------------------------------------------- host: remove player, close joining


def test_host_can_remove_a_player(client, host, make_player):
    ann, troll = make_player("Ann"), make_player("RudeName")
    troll.give("duplo")
    troll.upload("duplo")
    troll.give("crispy")
    troll.respond("crispy", answer="something rude")
    assert "RudeName" in json.dumps(client.get("/api/tv").get_json())

    r = client.post("/api/host/player/remove", json={"pid": troll.pid}, headers=host)
    assert r.get_json()["ok"]
    tv = json.dumps(client.get("/api/tv").get_json())
    assert "RudeName" not in tv and "something rude" not in tv  # scoreboard, feed, photos, mascot
    assert client.get("/api/me", query_string={"pid": troll.pid}).status_code == 404  # back to join screen
    with game.lock:
        assert game.state["removed_players"][troll.pid]["name"] == "RudeName"  # kept, not deleted
        assert game.state["photos"][0]["status"] == "hidden"
    assert ann.me()["card"]  # everyone else carries on


def test_removing_needs_the_host_key(client, make_player):
    ann = make_player("Ann")
    assert client.post("/api/host/player/remove", json={"pid": ann.pid}).status_code == 403
    assert (
        client.post(
            "/api/host/player/remove", json={"pid": "nobody"}, headers={"X-Host-Key": game.HOST_KEY}
        ).status_code
        == 404
    )


def test_host_can_close_and_reopen_joining(client, host, make_player):
    make_player("Ann")
    client.post("/api/host/joining", json={"open": False}, headers=host)
    assert client.get("/api/host/data", headers=host).get_json()["joining_open"] is False
    r = client.post("/api/join", json={"name": "Late"})
    assert r.status_code == 403 and "isn't taking new players" in r.get_json()["error"]
    client.post("/api/host/joining", json={"open": True}, headers=host)
    assert client.post("/api/join", json={"name": "Late"}).status_code == 200
    assert client.post("/api/host/joining", json={"open": False}).status_code == 403  # host only


# ---------------------------------------------------------------- save file safety


@pytest.fixture
def save_files(tmp_path, monkeypatch):
    """Point the save file and its backup at a fresh folder for this test."""
    monkeypatch.setattr(game, "STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(game, "BACKUP_FILE", str(tmp_path / "state.backup.json"))
    monkeypatch.setattr(game, "save_problem", None)
    monkeypatch.setattr(game, "last_backup", 0.0)
    return tmp_path


def test_damaged_save_file_is_kept_and_the_backup_is_used(save_files, make_player):
    make_player("Ann")
    with game.lock:
        game.save()  # first save: no state.json to back up yet
        game.save()  # second save copies the first to state.backup.json
    assert (save_files / "state.backup.json").exists()
    (save_files / "state.json").write_text('{"players": {"abc": {"na')  # cut off half-way

    loaded = game.load_state()
    assert [p["name"] for p in loaded["players"].values()] == ["Ann"]
    assert "restored from the backup" in game.save_problem
    broken = list(save_files.glob("state.json.broken-*"))
    assert len(broken) == 1 and broken[0].read_text().startswith('{"players"')  # never thrown away


def test_damaged_save_file_with_no_backup_starts_fresh_but_keeps_the_file(save_files):
    (save_files / "state.json").write_text("not json at all")
    assert game.load_state()["players"] == {}
    assert len(list(save_files.glob("state.json.broken-*"))) == 1


def test_failed_save_warns_the_host_and_the_game_keeps_going(
    save_files, client, host, make_player, monkeypatch
):
    ann = make_player("Ann")

    def disk_full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(game.os, "replace", disk_full)
    ann.give("intro")
    assert ann.respond("intro", answer="We both like tea").status_code == 200  # the guest never notices
    problem = client.get("/api/host/data", headers=host).get_json()["save_problem"]
    assert problem.startswith("Saving failed") and "No space left" in problem

    monkeypatch.undo()  # disk has space again...
    monkeypatch.setattr(game, "STATE_FILE", str(save_files / "state.json"))
    monkeypatch.setattr(game, "BACKUP_FILE", str(save_files / "state.backup.json"))
    with game.lock:
        game.save()
    assert client.get("/api/host/data", headers=host).get_json()["save_problem"] is None  # ...warning clears


def test_crash_gives_phones_a_readable_message(make_player, monkeypatch):
    ann = make_player("Ann")
    monkeypatch.setattr(game, "public_card", lambda p: 1 / 0)
    game.app.config["PROPAGATE_EXCEPTIONS"] = False
    try:
        r = ann.client.get("/api/me", query_string={"pid": ann.pid})
    finally:
        game.app.config["PROPAGATE_EXCEPTIONS"] = None
    assert r.status_code == 500 and r.get_json()["error"] == "Something went wrong. Please try again."


# ---------------------------------------------------------------- haiku card


def test_haiku_is_saved_as_three_lines(make_player):
    ann = make_player("Ann")
    ann.give("haiku")
    r = ann.respond(
        "haiku",
        answer=[
            "  Cold breath on the porch ",
            "Neighbors count down through the glass",
            "One spark, then a year",
        ],
    )
    assert r.get_json()["points_earned"] == game.card_by_id("haiku")["points"]
    with game.lock:
        assert game.state["history"][-1]["answer"] == (
            "Cold breath on the porch / Neighbors count down through the glass / One spark, then a year"
        )


@pytest.mark.parametrize(
    "answer", [None, "one line only", ["one", "two"], ["one", "", "three"], ["a", "b", "c", "d"], {"a": 1}]
)
def test_haiku_needs_exactly_three_lines(make_player, answer):
    ann = make_player("Ann")
    ann.give("haiku")
    r = ann.respond("haiku", answer=answer)
    assert r.status_code == 400 and r.get_json()["error"] == "A haiku needs all three lines."


def test_haiku_lines_are_capped(make_player):
    ann = make_player("Ann")
    ann.give("haiku")
    ann.respond("haiku", answer=["x" * 500, "y", "z"])
    with game.lock:
        assert game.state["history"][-1]["answer"] == "x" * game.HAIKU_LINE_CHARS + " / y / z"


def test_who_said_it_can_quote_a_haiku(make_player):
    ann, bob = make_player("Ann"), make_player("Bob")
    make_player("Cat")
    bob.give("haiku")
    bob.respond(
        "haiku", answer=["Snow on the dog's nose", "She barks at the fireworks", "Then naps through midnight"]
    )
    deal_who_said_it(ann)
    assert ann.me()["card"]["quote"].startswith("Snow on the dog's nose / ")


# ---------------------------------------------------------------- TV moments


def tv_moments(client):
    return client.get("/api/tv").get_json()["moments"]


def test_card_with_a_tv_line_goes_on_the_tv(client, make_player):
    ann = make_player("Ann")
    ann.give("resolution_2027")
    ann.respond("resolution_2027", answer="#RunTheMarathon")
    (m,) = tv_moments(client)
    assert m["kind"] == "line" and m["text"] == "🎯 Ann heard this 2027 resolution: #RunTheMarathon"


def test_tv_line_is_safe_with_braces_in_the_answer(client, make_player):
    ann = make_player("Ann")
    ann.give("intro")
    ann.respond("intro", answer="{name} {answer} {0}")
    assert tv_moments(client)[0]["text"].endswith(": {name} {answer} {0}")


def test_about_you_answers_stay_off_the_tv(client, make_player):
    ann = make_player("Ann")
    ann.give("my_talent")
    ann.respond("my_talent", answer="Can juggle")
    assert tv_moments(client) == []  # would spoil "Who said it?"


def test_haiku_goes_on_the_tv_without_its_poet(client, make_player):
    ann = make_player("Ann")
    ann.give("haiku")
    ann.respond(
        "haiku",
        answer=[
            "Cold breath on the porch",
            "Neighbors count down through the glass",
            "One spark, then a year",
        ],
    )
    (m,) = tv_moments(client)
    assert m["kind"] == "haiku" and m["lines"][0] == "Cold breath on the porch"
    assert "name" not in m


def test_who_said_it_result_goes_on_the_tv(client, make_player):
    ann, bob = make_player("Ann"), make_player("Bob")
    make_player("Cat")
    bob.give("my_talent")
    bob.respond("my_talent", answer="Juggling")
    deal_who_said_it(ann)
    card = ann.me()["card"]
    wrong = next(i for i, n in enumerate(card["choices"]) if n != "Bob")
    ann.respond("who_said_it", answer=wrong)
    assert tv_moments(client)[-1]["text"] == "🎭 Bob fooled Ann with “Juggling”"


def test_gforce_record_goes_on_the_tv(client, make_player):
    ann, bob = make_player("Ann"), make_player("Bob")
    ann.give("gforce")
    ann.respond("gforce", answer="2.5")
    bob.give("gforce")
    bob.respond("gforce", answer="1.9")  # not a record: no moment
    texts = [m["text"] for m in tv_moments(client)]
    assert texts == ["💪 New G-force record: Ann hit 2.50 g!"]


def test_streaks_show_in_the_ticker(client, make_player):
    ann = make_player("Ann")
    for _ in range(3):
        ann.give("get_drink")
        ann.respond("get_drink")
    feed = client.get("/api/tv").get_json()["feed"]
    assert feed[0] == {
        "t": feed[0]["t"],
        "name": "Ann",
        "result": "streak",
        "prompt": "is on a 3-task streak!",
        "points": 0,
        "detail": None,
        "photo": False,
    }
    assert tv_moments(client) == []  # streaks stay in the ticker, not full screen


def test_a_skip_resets_the_streak(client, make_player):
    ann = make_player("Ann")
    for action in ["done", "done", "decline", "done", "done"]:
        ann.give("get_drink")
        with game.lock:
            game.state["players"][ann.pid].pop("skip_ready_at", None)
        ann.respond("get_drink", action)
    assert all(f["result"] != "streak" for f in client.get("/api/tv").get_json()["feed"])


def test_removed_players_moments_leave_the_tv(client, host, make_player):
    ann = make_player("Ann")
    ann.give("intro")
    ann.respond("intro", answer="We both hate cilantro")
    client.post("/api/host/player/remove", json={"pid": ann.pid}, headers=host)
    assert tv_moments(client) == []


def test_old_moments_are_trimmed(make_player):
    ann = make_player("Ann")
    with game.lock:
        for i in range(game.TV_MOMENTS_KEPT + 10):
            game.add_moment(ann.pid, "line", str(i))
        assert len(game.state["tv_moments"]) == game.TV_MOMENTS_KEPT


# ---------------------------------------------------------------- photo and haiku helpers


def photo_by(player):
    player.give("duplo")
    player.upload("duplo")


def haiku_by(player, first_line):
    player.give("haiku")
    player.respond("haiku", answer=[first_line, "seven syllables go here", "and five to finish"])


# ---------------------------------------------------------------- the clock


def at_minutes_to_midnight(monkeypatch, minutes):
    monkeypatch.setattr(game, "hours_to_midnight", lambda: minutes / 60)


# ---------------------------------------------------------------- party pulse and problem counts


def pulse(client, host):
    return client.get("/api/host/data", headers=host).get_json()["pulse"]


def test_pulse_counts_tasks_per_10_minutes(client, host, make_player):
    ann = make_player("Ann")
    for _ in range(3):
        ann.give("get_drink")
        ann.respond("get_drink")
    with game.lock:
        game.state["history"][0]["t"] -= 25 * 60  # one of them 25 minutes ago
    p = pulse(client, host)
    assert p["last_10"] == 2 and p["trend"] == [0, 0, 0, 1, 0, 2]


def test_pulse_counts_active_phones(client, host, make_player):
    ann, bob = make_player("Ann"), make_player("Bob")
    ann.me()
    bob.me()
    with game.lock:
        game.state["players"][bob.pid]["last_seen"] -= game.ACTIVE_SECONDS + 1  # put their phone away
    p = pulse(client, host)
    assert (p["active"], p["joined"]) == (1, 2)


def test_pulse_lists_guests_stuck_on_a_card(client, host, make_player):
    ann, bob = make_player("Ann"), make_player("Bob")
    ann.give("duplo")
    bob.give("duplo")
    with game.lock:
        game.state["players"][ann.pid]["current"]["assigned_at"] -= 25 * 60
    assert pulse(client, host)["stuck"] == [
        {"name": "Ann", "card": "Build a Duplo model and upload a photo of it", "minutes": 25}
    ]


def test_pulse_lists_cards_skipped_more_than_done(client, host, make_player):
    players = [make_player(n) for n in ["Ann", "Bob", "Cat", "Dee"]]
    for p in players[:3]:
        p.give("duplo")
        p.respond("duplo", "decline")
    players[3].give("duplo")
    players[3].upload("duplo")
    (s,) = pulse(client, host)["skipped"]
    assert (s["id"], s["skipped"], s["total"]) == ("duplo", 3, 4)


def test_refused_answers_are_counted_per_card_with_the_reason(client, host, make_player):
    ann = make_player("Ann")
    ann.give("best_2026")
    ann.respond("best_2026", answer="too short")
    ann.respond("best_2026", answer="still too short")
    ann.respond("best_2026", answer="saw the eclipse from canoe")
    cards = {c["id"]: c for c in client.get("/api/host/cards", headers=host).get_json()["cards"]}
    assert cards["best_2026"]["refused"] == {
        "That's 2 words. It needs exactly 5.": 1,
        "That's 3 words. It needs exactly 5.": 1,
    }
    assert pulse(client, host)["refused"] == 2
    with game.lock:
        assert "too short" not in json.dumps(game.state["problems"])  # never the answers themselves


def test_skips_and_card_changes_are_not_counted_as_confusion(client, host, make_player):
    ann = make_player("Ann")
    ann.give("intro")
    ann.respond("duplo")  # not their card any more
    ann.respond("intro", "decline")
    assert pulse(client, host)["refused"] == 0


def test_failed_uploads_are_counted(client, host, make_player):
    ann = make_player("Ann")
    ann.give("duplo")
    ann.upload("duplo", b"not a picture")
    assert pulse(client, host)["upload_failed"] == 1
    cards = {c["id"]: c for c in client.get("/api/host/cards", headers=host).get_json()["cards"]}
    assert cards["duplo"]["refused"] == {"Could not read that image. Try another.": 1}


def test_typical_time_to_finish_a_card(client, host, make_player):
    for name, seconds in [("Ann", 30), ("Bob", 90), ("Cat", 600)]:
        p = make_player(name)
        p.give("intro")
        with game.lock:
            game.state["players"][p.pid]["current"]["assigned_at"] -= seconds
        p.respond("intro", answer="We both like tea")
    cards = {c["id"]: c for c in client.get("/api/host/cards", headers=host).get_json()["cards"]}
    assert cards["intro"]["typical_seconds"] == 90  # the middle one


def test_server_errors_are_counted(client, host, make_player, monkeypatch):
    ann = make_player("Ann")
    monkeypatch.setattr(game, "public_card", lambda p: 1 / 0)
    game.app.config["PROPAGATE_EXCEPTIONS"] = False
    try:
        ann.client.get("/api/me", query_string={"pid": ann.pid})
    finally:
        game.app.config["PROPAGATE_EXCEPTIONS"] = None
    monkeypatch.undo()
    assert pulse(client, host)["server_errors"] == 1


# ---------------------------------------------------------------- milestones, finale stats, recap


def test_task_milestones_go_in_the_ticker(client, make_player, monkeypatch):
    monkeypatch.setattr(game, "TASK_MILESTONES", (3,))
    ann, bob = make_player("Ann"), make_player("Bob")
    for p in (ann, ann, bob):
        p.give("get_drink")
        p.respond("get_drink")
    feed = client.get("/api/tv").get_json()["feed"]
    assert {
        "name": "Bob",
        "result": "milestone",
        "prompt": "completed task #3 of the night! 🎉",
    }.items() <= feed[0].items()
    assert all(m["kind"] != "milestone" for m in client.get("/api/tv").get_json()["moments"])


def test_photo_milestones_go_in_the_ticker(client, make_player, monkeypatch):
    monkeypatch.setattr(game, "PHOTO_MILESTONES", (2,))
    ann, bob = make_player("Ann"), make_player("Bob")
    photo_by(ann)
    photo_by(bob)
    prompts = [f["prompt"] for f in client.get("/api/tv").get_json()["feed"] if f["result"] == "milestone"]
    assert prompts == ["took photo #2 of the night! 📸"]


@pytest.mark.parametrize(
    "hour, label",
    [
        (22, "10–11pm"),
        (23, "11pm–midnight"),
        (0, "midnight–1am"),
        (11, "11am–noon"),
        (12, "noon–1pm"),
        (9, "9–10am"),
    ],
)
def test_hour_labels(hour, label):
    assert game.hour_label(hour) == label


def test_finale_shows_party_stats(client, host, make_player):
    ann = make_player("Ann")
    haiku_by(ann, "Cold breath on the porch")
    ann.give("get_drink")
    ann.respond("get_drink")
    assert client.get("/api/tv").get_json()["party_stats"] is None  # only at the finale
    client.post("/api/host/finale", json={"on": True, "kind": "midnight"}, headers=host)
    stats = client.get("/api/tv").get_json()["party_stats"]
    assert stats["tasks"] == 2 and stats["haikus"] == 1 and stats["busiest_hour_tasks"] == 2
    assert stats["busiest_hour"] and stats["top_card"]


def test_archive_recap(client, host, make_player):
    ann, bob, cat = make_player("Ann"), make_player("Bob"), make_player("Cat")
    for p in (ann, bob, cat):
        p.give("duplo")
        p.respond("duplo", "decline")
    for p in (ann, bob, cat):
        p.give("intro")
        p.respond("intro", answer="secret answer")
    ann.give("get_drink")
    ann.respond("get_drink")
    photo_by(bob)
    with game.lock:
        game.state["history"][0]["t"] -= 40 * 60  # the first skip, 40 minutes earlier
    name = client.post("/api/host/reset", headers=host).get_json()["archive"]
    recap = client.get(f"/api/host/archive/{name}", headers=host).get_json()["recap"]

    assert recap["stats"]["tasks"] == 5 and recap["stats"]["photos"] == 1
    assert sum(t["tasks"] for t in recap["timeline"]) == 5
    assert len(recap["timeline"]) >= 3  # 40 minutes in 15-minute slots
    assert recap["timeline"][0]["guests"] == 1
    assert recap["loved"][0]["prompt"].startswith("Meet someone new") and recap["loved"][0]["done"] == 3
    assert (
        recap["skipped"][0]["prompt"].startswith("Build a Duplo model")
        and recap["skipped"][0]["skipped"] == 3
    )
    ann_row = next(g for g in recap["guests"] if g["name"] == "Ann")
    assert (
        ann_row["tasks"] == 2 and ann_row["best_streak"] == 2 and ann_row["favorite"] in ("Social", "Drinks")
    )
    assert "secret answer" not in json.dumps(recap)  # the recap never shows answers


# ---------------------------------------------------------------- compass: point to Times Square


@pytest.mark.parametrize(
    "off, points, note",
    [
        ("12", 4, "Bullseye! Only 12° off Times Square. +2 bonus!"),
        ("47.6", 2, "You were 48° off Times Square."),
    ],
)
def test_compass_is_scored_by_how_far_off(client, make_player, off, points, note):
    ann = make_player("Ann")
    ann.give("times_square")
    r = ann.respond("times_square", answer=off).get_json()
    assert r["points_earned"] == points and r["note"] == note
    assert client.get("/api/tv").get_json()["moments"][-1]["text"].endswith(f"off by {round(float(off))}°")


@pytest.mark.parametrize("answer", [None, "", "north", "-5", "181"])
def test_compass_needs_a_reading(make_player, answer):
    ann = make_player("Ann")
    ann.give("times_square")
    r = ann.respond("times_square", answer=answer)
    assert r.status_code == 400 and "Lock it in" in r.get_json()["error"]


def test_compass_card_sends_its_target_to_the_phone(make_player):
    ann = make_player("Ann")
    ann.give("times_square")
    assert ann.me()["card"]["target"] == {
        "name": "Times Square",
        "lat": 40.758,
        "lng": -73.9855,
        "declination": -11,
    }


# ---------------------------------------------------------------- champagne carry, phone-free minute, stop the clock


@pytest.mark.parametrize(
    "tilt, points, note",
    [
        ("8", 4, "Nice and steady! You never tipped it more than 8°. +1 bonus!"),
        ("19.6", 3, "No spills! The most you tipped it was 20°."),
    ],
)
def test_champagne_carry(client, make_player, tilt, points, note):
    ann = make_player("Ann")
    ann.give("champagne_carry")
    r = ann.respond("champagne_carry", answer=tilt).get_json()
    assert r["points_earned"] == points and r["note"] == note
    assert (
        client.get("/api/tv").get_json()["moments"][-1]["text"]
        == "🥂 Ann carried the champagne across the room without spilling a drop!"
    )


@pytest.mark.parametrize("tilt", [None, "", "-1", "26"])  # 26° is past max_tilt: that's a spill
def test_champagne_carry_needs_a_clean_walk(make_player, tilt):
    ann = make_player("Ann")
    ann.give("champagne_carry")
    assert ann.respond("champagne_carry", answer=tilt).status_code == 400


def test_phone_free_minute(make_player):
    ann, bob = make_player("Ann"), make_player("Bob")
    ann.give("phone_free_minute")
    assert ann.respond("phone_free_minute", answer="60").get_json()["points_earned"] == 2
    bob.give("phone_free_minute")
    r = bob.respond("phone_free_minute", answer="42")
    assert r.status_code == 400 and "whole time" in r.get_json()["error"]


@pytest.mark.parametrize(
    "stopped, points, note",
    [
        ("10.04", 3, "Perfect timing! You stopped at 10.04s, only 0.04s off. +2 bonus!"),
        ("9.5", 1, "You stopped at 9.50s, 0.50s off."),
        ("12.333", 1, "You stopped at 12.33s, 2.33s off."),
    ],
)
def test_stop_the_clock(make_player, stopped, points, note):
    ann = make_player("Ann")
    ann.give("stop_clock")
    r = ann.respond("stop_clock", answer=stopped).get_json()
    assert r["points_earned"] == points and r["note"] == note


def test_sensor_game_settings_reach_the_phone(make_player, monkeypatch):
    monkeypatch.setitem(game.card_by_id("champagne_carry"), "paused", False)  # paused for the party
    ann = make_player("Ann")
    ann.give("champagne_carry")
    card = ann.me()["card"]
    assert (card["seconds"], card["max_tilt"]) == (20, 25)
    ann.give("stop_clock")
    card = ann.me()["card"]
    assert (card["target_seconds"], card["hide_after"]) == (10, 3)


# ---------------------------------------------------------------- automatic hashtags


@pytest.mark.parametrize(
    "typed, saved",
    [
        ("finally learn guitar", "#FinallyLearnGuitar"),
        ("#Run the marathon!", "#RunTheMarathon"),
        ("  read 52 books  ", "#Read52Books"),
        ("#AlreadyAHashtag", "#AlreadyAHashtag"),
        ("visit São Paulo", "#VisitSãoPaulo"),
        ("less phone, more naps", "#LessPhoneMoreNaps"),
    ],
)
def test_resolution_answers_become_hashtags(client, make_player, typed, saved):
    ann = make_player("Ann")
    ann.give("resolution_2027")
    assert ann.respond("resolution_2027", answer=typed).status_code == 200
    with game.lock:
        assert game.state["history"][-1]["answer"] == saved
    assert client.get("/api/tv").get_json()["moments"][-1]["text"].endswith(": " + saved)


def test_hashtag_needs_some_words(make_player):
    ann = make_player("Ann")
    ann.give("resolution_2027")
    r = ann.respond("resolution_2027", answer="!!! ###")
    assert r.status_code == 400 and r.get_json()["error"] == "Type some words to turn into a hashtag."


def test_ticker_gets_public_details_only(client, make_player):
    ann = make_player("Ann")
    ann.give("resolution_2027")
    ann.respond("resolution_2027", answer="learn guitar")
    ann.give("my_talent")
    ann.respond("my_talent", answer="secret juggling")
    ann.give("duplo")
    ann.upload("duplo")
    feed = client.get("/api/tv").get_json()["feed"]
    by_prompt = {f["prompt"][:20]: f for f in feed}
    assert any(f["detail"] == "🎯 Ann heard this 2027 resolution: #LearnGuitar" for f in feed)
    assert all("secret juggling" not in json.dumps(f) for f in feed)  # About-you answers stay private
    assert any(f["photo"] for f in feed) and not all(f["photo"] for f in feed)
    assert by_prompt


# ---------------------------------------------------------------- flat points (every task 1 point)


def test_party_uses_flat_points():
    assert game.settings()["flat_points"] is True  # cards.json, as set for the party


def test_every_task_is_worth_one(flat, make_player):
    ann = make_player("Ann")
    for card_id, kwargs in [
        ("duplo", {}),
        ("haiku", {"answer": ["Cold breath on the porch", "a", "b"]}),
        ("get_drink", {}),
    ]:
        ann.give(card_id)
        r = ann.upload(card_id) if card_id == "duplo" else ann.respond(card_id, **kwargs)
        assert r.get_json()["points_earned"] == 1, card_id
    assert ann.points == 3


def test_a_great_result_is_a_tv_shout_out_not_points(flat, client, make_player):
    ann = make_player("Ann")
    ann.give("times_square")
    r = ann.respond("times_square", answer="12").get_json()
    assert r["points_earned"] == 1
    assert r["note"] == "Bullseye! Only 12° off Times Square. You're going up on the TV!"
    moments = client.get("/api/tv").get_json()["moments"]
    assert [m["text"] for m in moments] == [
        "🎯 Bullseye! Ann pointed within 12° of Times Square"
    ]  # instead of the usual line


def test_an_ordinary_result_keeps_its_usual_tv_line(flat, client, make_player):
    ann = make_player("Ann")
    ann.give("times_square")
    r = ann.respond("times_square", answer="40").get_json()
    assert r["points_earned"] == 1 and r["note"] == "You were 40° off Times Square."
    assert client.get("/api/tv").get_json()["moments"][-1]["text"].endswith("off by 40°")


def test_guessing_first_is_a_shout_out(flat, client, make_player):
    ann = make_player("Ann")
    ann.give("fav_color")
    assert ann.respond("fav_color", answer="Teal", claimed=True).get_json()["points_earned"] == 1
    assert client.get("/api/tv").get_json()["moments"][-1]["text"] == "🔮 Ann guessed it before asking: Teal"


def test_wrong_who_said_it_guess_still_counts_as_a_task(flat, make_player):
    ann, bob = make_player("Ann"), make_player("Bob")
    make_player("Cat")
    bob.give("my_talent")
    bob.respond("my_talent", answer="Juggling")
    deal_who_said_it(ann)
    card = ann.me()["card"]
    wrong = next(i for i, n in enumerate(card["choices"]) if n != "Bob")
    assert ann.respond("who_said_it", answer=wrong).get_json()["points_earned"] == 1


def test_pages_are_told_about_flat_points(flat, client, host, make_player):
    ann = make_player("Ann")
    assert ann.me()["flat_points"] is True
    assert client.get("/api/tv").get_json()["flat_points"] is True
    assert client.get("/api/host/cards", headers=host).get_json()["flat_points"] is True


# ---------------------------------------------------------------- poll cards


def answer_poll(player, answer, card_id="poll_midnight"):
    player.give(card_id)
    return player.respond(card_id, answer=answer)


def test_poll_card_shows_the_results_so_far(make_player):
    ann, bob = make_player("Ann"), make_player("Bob")
    answer_poll(ann, "Hug")
    r = answer_poll(bob, "Hug").get_json()
    assert r["points_earned"] == 1 and r["note"] == "Thanks for voting!"
    assert r["poll"] == {
        "question": "At midnight you're going for a…",
        "bars": [["Kiss", 0], ["Hug", 2], ["High-five", 0], ["Dramatic toast", 0]],  # in the card's order
        "total": 2,
    }


def test_poll_card_only_takes_one_of_its_options(make_player):
    ann = make_player("Ann")
    r = answer_poll(ann, "Smooch")
    assert r.status_code == 400 and r.get_json()["error"] == "Tap one of the answers."
    assert ann.me()["card"]["options"] == ["Kiss", "Hug", "High-five", "Dramatic toast"]


def test_poll_tally_goes_on_the_tv_every_third_answer_without_names(client, make_player):
    players = [make_player(n) for n in ["Ann", "Bob", "Cat", "Dee"]]
    for p, answer in zip(players[:2], ["Kiss", "Hug"], strict=True):
        answer_poll(p, answer)
    assert client.get("/api/tv").get_json()["moments"] == []
    answer_poll(players[2], "Kiss")
    moments = client.get("/api/tv").get_json()["moments"]
    assert moments == [
        {
            "id": moments[0]["id"],
            "kind": "poll",
            "text": "",
            "question": "At midnight you're going for a…",
            "bars": [["Kiss", 2], ["Hug", 1], ["High-five", 0], ["Dramatic toast", 0]],
            "total": 3,
        }
    ]  # no "name": a tally is anonymous
    answer_poll(players[3], "Kiss")
    assert len(client.get("/api/tv").get_json()["moments"]) == 1  # the next one comes at 6


def test_removed_guests_leave_the_poll_tally(client, host, make_player):
    ann, bob = make_player("Ann"), make_player("Bob")
    answer_poll(ann, "Kiss")
    client.post("/api/host/player/remove", json={"pid": ann.pid}, headers=host)
    assert answer_poll(bob, "Hug").get_json()["poll"]["total"] == 1


def test_host_page_lists_the_poll_cards_answered(client, host, make_player):
    answer_poll(make_player("Ann"), "Banger", "poll_2026")
    polls = client.get("/api/host/data", headers=host).get_json()["polls"]
    assert polls == [
        {
            "question": "2026 was a…",
            "bars": [["Banger", 1], ["Fine, I guess", 0], ["Plot twist", 0], ["Please let it end", 0]],
            "total": 1,
        }
    ]


def test_past_games_with_host_polls_still_show_them(client, make_player, host):
    """Games from before poll cards had host polls (a current poll and a log)."""
    ann = make_player("Ann")
    with game.lock:
        game.state["poll_log"] = [
            {"id": "p1", "question": "Best snack?", "kind": "text", "t": 1, "answers": {ann.pid: "dip"}}
        ]
        game.state["poll"] = {"id": "p2", "question": "How many?", "kind": "number", "t": 2, "answers": {}}
    name = client.post("/api/host/reset", headers=host).get_json()["archive"]
    polls = client.get(f"/api/host/archive/{name}", headers=host).get_json()["polls"]
    assert [(p["question"], p["answers"]) for p in polls] == [
        ("Best snack?", [{"name": "Ann", "value": "dip"}]),
        ("How many?", []),
    ]


def test_old_party_extras_are_gone(client, host):
    for path in (
        "/api/poll/answer",
        "/api/flash/claim",
        "/api/icon/found",
        "/api/host/poll",
        "/api/host/flash",
    ):
        assert client.post(path, json={}, headers=host).status_code == 404, path
    assert client.get("/f/abc").status_code == 404


def test_new_about_you_cards_can_be_quoted(make_player):
    ann, bob = make_player("Ann"), make_player("Bob")
    make_player("Cat")
    bob.give("my_kid_dream")
    assert bob.respond("my_kid_dream", answer="A vet").get_json()["points_earned"] == 1
    deal_who_said_it(ann)
    card = ann.me()["card"]
    assert card["prompt"] == "Who wanted to be a vet as a kid?" and card["quote_in_prompt"] is True


@pytest.mark.parametrize(
    "card_id, answer, question",
    [
        ("my_never_eat", "Olives", "Who's never going to eat olives?"),  # lowercased mid-sentence
        ("my_never_eat", "Olives.", "Who's never going to eat olives?"),  # end punctuation dropped
        ("my_best_buy", "IKEA desk", "Whose best buy this year was IKEA desk?"),  # capitals kept
        ("my_new_place", "Paris", "Who went to Paris for the first time this year?"),  # names kept
        ("my_2026", "Seeing Mom", "Whose best memory of 2026 is “Seeing Mom”?"),  # quoted as typed
    ],
)
def test_who_said_it_turns_the_answer_into_a_question(make_player, card_id, answer, question):
    ann, bob = make_player("Ann"), make_player("Bob")
    make_player("Cat")
    bob.give(card_id)
    bob.respond(card_id, answer=answer)
    deal_who_said_it(ann)
    assert ann.me()["card"]["prompt"] == question


def test_who_said_it_without_a_quiz_sentence_shows_the_quote(make_player, monkeypatch):
    talent = next(c for c in game.load_cards()["cards"] if c["id"] == "my_talent")
    monkeypatch.delitem(talent, "quiz")
    monkeypatch.delitem(talent, "quiz_lowercase")
    ann, bob = make_player("Ann"), make_player("Bob")
    make_player("Cat")
    bob.give("my_talent")
    bob.respond("my_talent", answer="Juggling")
    deal_who_said_it(ann)
    card = ann.me()["card"]
    assert card["prompt"] == "Who answered “What's your most unusual talent?” like this?"
    assert card["quote"] == "Juggling" and card["quote_in_prompt"] is False


def test_photos_are_cached_but_the_join_code_is_not(client):
    """Photo files never change, so browsers may keep them; the join QR depends on the address."""
    with open(os.path.join(game.UPLOADS, "abc.jpg"), "wb") as f:
        f.write(b"jpeg")
    assert "max-age=604800" in client.get("/photos/abc.jpg").headers["Cache-Control"]
    assert client.get("/qr/join.png").headers["Cache-Control"] == "no-store"


def test_paused_cards_are_never_dealt(make_player):
    assert game.card_by_id("champagne_carry")["paused"] is True  # paused for the party
    ann = make_player("Ann")
    for _ in range(60):  # skip through the whole deck, more than once
        assert ann.me()["card"]["id"] != "champagne_carry"
        ann.respond(ann.me()["card"]["id"], "decline")


def test_a_card_paused_mid_party_is_swapped_out(make_player, monkeypatch):
    ann = make_player("Ann")
    ann.give("get_drink")
    monkeypatch.setitem(game.card_by_id("get_drink"), "paused", True)
    assert ann.me()["card"]["id"] != "get_drink"


# ---------------------------------------------------------------- trivia cards


def test_trivia_right_answer(make_player):
    ann = make_player("Ann")
    ann.give("trivia_spain")
    r = ann.respond("trivia_spain", answer="12 grapes").get_json()
    assert r["points_earned"] == 1 and r["note"] == "Right!"
    assert r["trivia"] == {
        "question": "What do people in Spain eat at the stroke of midnight?",
        "right": True,
        "answer": "12 grapes",
        "fact": game.card_by_id("trivia_spain")["fact"],
        "got_it": 1,
        "tried": 1,
    }


def test_trivia_wrong_answer_counts_but_earns_nothing(make_player):
    ann, bob = make_player("Ann"), make_player("Bob")
    ann.give("trivia_january")
    ann.respond("trivia_january", answer="Janus")
    bob.give("trivia_january")
    r = bob.respond("trivia_january", answer="Mars").get_json()
    assert r["points_earned"] == 0 and r["note"] == "Not quite: it's Janus."
    assert (r["trivia"]["right"], r["trivia"]["got_it"], r["trivia"]["tried"]) == (False, 1, 2)
    assert bob.me()["card"]["id"] != "trivia_january"  # the card is finished either way


def test_trivia_wrong_answer_is_still_a_task_with_flat_points(flat, make_player):
    ann = make_player("Ann")
    ann.give("trivia_first_place")
    assert ann.respond("trivia_first_place", answer="Japan").get_json()["points_earned"] == 1


def test_trivia_only_takes_one_of_its_options(make_player):
    ann = make_player("Ann")
    ann.give("trivia_ball_year")
    r = ann.respond("trivia_ball_year", answer="1999")
    assert r.status_code == 400 and r.get_json()["error"] == "Tap one of the answers."
    assert ann.me()["card"]["options"] == ["1904", "1907", "1925", "1952"]


# ---------------------------------------------------------------- result screens after answering


def test_poll_result_screen_says_who_agreed(make_player):
    ann, bob, cat = make_player("Ann"), make_player("Bob"), make_player("Cat")
    first = answer_poll(ann, "Kiss").get_json()["result"]
    assert first["stat"] == "You're the first to pick Kiss."
    answer_poll(bob, "Kiss")
    r = answer_poll(cat, "Kiss").get_json()
    screen = r["result"]
    assert (screen["cat"], screen["headline"], screen["mine"]) == (
        "Poll · so far",
        "At midnight you're going for a…",
        "Kiss",
    )
    assert screen["stat"] == "You and 2 others picked Kiss."
    assert screen["bars"][0] == ["Kiss", 3] and screen["tone"] == "neutral"
    assert r["poll"]["total"] == 3  # the plain tally is still there


def test_trivia_result_screen(make_player):
    ann = make_player("Ann")
    ann.give("trivia_january")
    screen = ann.respond("trivia_january", answer="Juno").get_json()["result"]
    assert (screen["headline"], screen["tone"]) == ("Not quite ❌", "miss")
    assert screen["main"] == "January is named after which Roman god? Janus."
    assert screen["stat"] == "0 of 1 player got it right so far."


def test_who_said_it_result_screen(make_player):
    ann, bob = make_player("Ann"), make_player("Bob")
    make_player("Cat")
    bob.give("my_kid_dream")
    bob.respond("my_kid_dream", answer="A vet")
    deal_who_said_it(ann)
    card = ann.me()["card"]
    wrong = next(i for i, n in enumerate(card["choices"]) if n != "Bob")
    screen = ann.respond("who_said_it", answer=wrong).get_json()["result"]
    assert (screen["headline"], screen["tone"], screen["quote"], screen["tv"]) == (
        "Fooled you! 🎭",
        "miss",
        "A vet",
        True,
    )
    assert screen["main"] == f"It was Bob, not {card['choices'][wrong]}."


@pytest.mark.parametrize(
    "card_id, answer, headline, main",
    [
        ("times_square", "8", "Bullseye! 🎯", "You pointed 8° away from Times Square."),
        ("times_square", "40", "Off by 40°", "You pointed 40° away from Times Square."),
        ("stop_clock", "10.62", "Off by 0.62s", "You stopped at 10.62 seconds. The target was 10 seconds."),
        (
            "stop_clock",
            "10.04",
            "Perfect timing! ⏱️",
            "You stopped at 10.04 seconds. The target was 10 seconds.",
        ),
    ],
)
def test_score_cards_get_a_result_screen(make_player, card_id, answer, headline, main):
    ann = make_player("Ann")
    ann.give(card_id)
    screen = ann.respond(card_id, answer=answer).get_json()["result"]
    assert (screen["headline"], screen["main"]) == (headline, main)


def test_minutes_to_midnight_result_screen(make_player, monkeypatch):
    monkeypatch.setattr(game, "hours_to_midnight", lambda: 0.5)
    ann = make_player("Ann")
    ann.give("t_midnight")
    screen = ann.respond("t_midnight", answer="25").get_json()["result"]
    assert (screen["headline"], screen["main"]) == (
        "So close! ⏳",
        "You guessed 25. It's 30 minutes to midnight.",
    )


def test_a_shout_out_note_says_tv_once_and_no_bonus(flat, make_player):
    ann = make_player("Ann")
    ann.give("times_square")
    r = ann.respond("times_square", answer="8").get_json()
    assert r["note"] == "Bullseye! Only 8° off Times Square. You're going up on the TV!"
    assert r["result"]["tv"] is True and r["on_tv"] is True


def test_plain_cards_say_whether_the_answer_goes_on_the_tv(make_player):
    ann = make_player("Ann")
    ann.give("intro")  # has a tv_line
    r = ann.respond("intro", answer="We both love jazz").get_json()
    assert r["on_tv"] is True and "result" not in r  # a pop-up, not a result screen
    ann.give("get_drink")
    assert ann.respond("get_drink").get_json()["on_tv"] is False


# ---------------------------------------------------------------- vote cards (best selfie, best haiku...)


def selfies_by(*players):
    for player in players:
        player.give("selfie")
        player.upload("selfie")


def vote_for(voter, card_id, url):
    """Vote for one photo: deal the vote card until it's among the 4 shown, then tap it."""
    for _ in range(50):
        deal_only(voter, card_id)
        urls = [e["url"] for e in voter.me()["card"]["entries"]]
        if url in urls:
            return voter.respond(card_id, answer=str(urls.index(url)))
    raise AssertionError("never shown")


def test_a_vote_card_waits_for_entries_that_are_not_yours(make_player):
    ann, *others = [make_player(n) for n in ["Ann", "Bob", "Cat", "Dee"]]
    selfies_by(ann, *others[:2])  # Ann's own selfie doesn't count for her
    assert deal_only(ann, "vote_selfie") != "vote_selfie"
    selfies_by(others[2])
    assert deal_only(ann, "vote_selfie") == "vote_selfie"
    card = ann.me()["card"]
    assert card["type"] == "best_of" and len(card["entries"]) == game.BEST_OF_MIN
    assert all(set(e) == {"url"} for e in card["entries"])  # no names, no keys
    own = next(ph for ph in game.state["photos"] if ph["pid"] == ann.pid)
    assert all(e["url"] != "/photos/" + own["file"] for e in card["entries"])


def test_voting_counts_and_shows_on_the_tv(client, make_player):
    players = [make_player(n) for n in ["Ann", "Bob", "Cat", "Dee", "Eve"]]
    selfies_by(*players[1:])
    ann = players[0]
    deal_only(ann, "vote_selfie")
    pick = ann.me()["card"]["entries"][2]["url"]
    r = ann.respond("vote_selfie", answer="2").get_json()
    assert r["points_earned"] == 1
    assert (r["result"]["cat"], r["result"]["headline"]) == ("Best selfie", "Vote counted! 🗳️")
    assert r["result"]["main"] == "That one has 1 vote so far."
    photos = {p["url"]: p for p in client.get("/api/tv").get_json()["photos"]}
    assert (photos[pick]["votes"], photos[pick]["leading"]) == (1, True)
    assert sum(p["votes"] for p in photos.values()) == 1


def test_a_vote_card_refuses_a_made_up_pick(make_player):
    players = [make_player(n) for n in ["Ann", "Bob", "Cat", "Dee", "Eve"]]
    selfies_by(*players[1:])
    deal_only(players[0], "vote_selfie")
    r = players[0].respond("vote_selfie", answer="9")
    assert r.status_code == 400 and r.get_json()["error"] == "Tap the one you like best."


def test_haiku_vote_cards_show_the_lines(make_player):
    ann, *poets = [make_player(n) for n in ["Ann", "Bob", "Cat", "Dee", "Eve"]]
    for i, poet in enumerate(poets):
        haiku_by(poet, f"first line number {i}")
    deal_only(ann, "vote_haiku")
    entries = ann.me()["card"]["entries"]
    assert len(entries) == 4 and all(len(e["lines"]) == 3 and "url" not in e for e in entries)


def test_the_finale_shows_each_winner_and_gives_them_a_point(client, host, make_player):
    ann, bob, cat, dee, eve, fay = [make_player(n) for n in ["Ann", "Bob", "Cat", "Dee", "Eve", "Fay"]]
    selfies_by(bob, cat, dee, eve, fay)  # Cat sees 4 that aren't hers
    bobs = next(ph for ph in game.state["photos"] if ph["pid"] == bob.pid)
    for voter in (ann, cat):
        vote_for(voter, "vote_selfie", "/photos/" + bobs["file"])
    before = bob.points
    client.post("/api/host/finale", json={"on": True, "kind": "thanks"}, headers=host)
    d = client.get("/api/tv").get_json()
    assert d["best_of"] == [
        {"label": "selfie", "votes": 2, "winners": [{"name": "Bob", "url": "/photos/" + bobs["file"]}]}
    ]
    assert bob.points == before + 1
    client.post("/api/host/finale", json={"on": False}, headers=host)
    client.post("/api/host/finale", json={"on": True, "kind": "thanks"}, headers=host)
    assert bob.points == before + 1  # only once


def test_removed_guests_leave_the_vote_cards(client, host, make_player):
    ann, bob, cat, dee = [make_player(n) for n in ["Ann", "Bob", "Cat", "Dee"]]
    selfies_by(bob, cat, dee)
    client.post("/api/host/player/remove", json={"pid": dee.pid}, headers=host)
    assert deal_only(ann, "vote_selfie") != "vote_selfie"  # only 2 entries left


def test_host_sees_each_vote_card(client, host, make_player):
    selfies_by(*[make_player(n) for n in ["Bob", "Cat"]])
    rows = {b["label"]: b for b in client.get("/api/host/data", headers=host).get_json()["best_of"]}
    assert rows["selfie"] == {
        "label": "selfie",
        "entries": 2,
        "votes": 0,
        "leader": None,
        "leader_votes": 0,
        "min": game.BEST_OF_MIN,
    }
    # One row per vote card in cards.json.
    assert set(rows) == {c["label"] for c in game.load_cards()["cards"] if c["type"] == "best_of"}


def test_old_vote_endpoints_are_gone(client, host):
    assert client.post("/api/vote", json={}).status_code == 404
    assert client.post("/api/host/vote", json={"kind": "photo"}, headers=host).status_code == 404


# ---------------------------------------------------------------- TV notes: results that stay up


def tv_notes(client):
    return client.get("/api/tv").get_json()["notes"]


def test_poll_note_appears_after_a_few_votes_without_names(client, make_player):
    guests = [make_player(n) for n in ("Ann", "Ben", "Cy")]
    for g in guests[:2]:
        g.give("poll_2026")
        g.respond("poll_2026", answer="Banger")
    assert tv_notes(client) == []  # 2 votes: not yet
    guests[2].give("poll_2026")
    guests[2].respond("poll_2026", answer="Plot twist")
    (note,) = tv_notes(client)
    assert note["kind"] == "poll" and note["total"] == 3
    assert ["Banger", 2] in note["bars"]
    assert "Ann" not in str(note)


def test_trivia_note_never_shows_the_answer(client, make_player):
    card = game.card_by_id("trivia_ball_year")
    ann = make_player("Ann")
    ann.give(card["id"])
    ann.respond(card["id"], answer=card["answer"])
    (note,) = tv_notes(client)
    assert note == {k: note[k] for k in ("id", "kind", "t", "question", "right", "tried")}
    assert (note["right"], note["tried"]) == (1, 1)
    assert card["answer"] not in note["question"]  # only the question, right and tried: no answer, no name


def test_guess_notes_show_only_the_group(client, make_player):
    guests = [make_player(n) for n in ("Ann", "Ben", "Cy", "Di")]
    for g, age in zip(guests, (30, 40, 50, 60), strict=True):
        g.give("age")
        g.respond("age", answer=str(age))
    assert tv_notes(client) == []  # the ages themselves never go up
    for g, guess in zip(guests[:3], ("30", "40", "50"), strict=True):
        g.give("avg_age")
        g.respond("avg_age", answer=guess)
    (note,) = tv_notes(client)
    assert note["kind"] == "guess" and note["count"] == 3 and note["average_guess"] == 40
    assert set(note) == {"id", "kind", "t", "question", "count", "average_guess"}  # not the real average


def test_minutes_to_midnight_note_says_how_far_off(client, make_player):
    for name, guess in (("Ann", "295"), ("Ben", "280"), ("Cy", "330")):  # the fake clock says 300
        g = make_player(name)
        g.give("t_midnight")
        g.respond("t_midnight", answer=guess)
    (note,) = tv_notes(client)
    assert note["closest_off"] == 5 and note["average_off"] == 18


def test_haiku_and_challenge_notes(client, make_player):
    ann = make_player("Ann")
    ann.give("haiku")
    ann.respond(
        "haiku", answer=["snow on the rooftop", "the whole city holds its breath", "ten nine eight seven"]
    )
    ann.give("stop_clock")
    ann.respond("stop_clock", answer="9.87")
    kinds = {n["kind"]: n for n in tv_notes(client)}
    assert "Ann" not in str(kinds["haiku"]) and len(kinds["haiku"]["lines"]) == 3
    assert "Ann" in kinds["line"]["text"] and "9.87" in kinds["line"]["text"]


def test_about_you_answers_never_become_notes(client, make_player):
    ann = make_player("Ann")
    for card_id in ("my_talent", "my_never_eat", "intro"):
        ann.give(card_id)
        ann.respond(card_id, answer="juggling knives")
    assert tv_notes(client) == []


def test_notes_are_capped_newest_first_and_leave_with_removed_guests(client, host, make_player):
    ann = make_player("Ann")
    trivia = [c for c in game.load_cards()["cards"] if c["type"] == "trivia"]
    for c in trivia:
        ann.give(c["id"])
        ann.respond(c["id"], answer=c["options"][0])
    ann.give("gforce")
    ann.respond("gforce", answer="3.21")
    notes = tv_notes(client)
    assert len(notes) == game.TV_NOTES_MAX
    assert notes[0] == {"id": "record:gforce", "kind": "record", "t": notes[0]["t"], "text": "3.21 g by Ann"}
    client.post("/api/host/player/remove", json={"pid": ann.pid}, headers=host)
    assert tv_notes(client) == []


# ---------------------------------------------------------------- ask someone about what they wish people asked


def test_ask_about_card_waits_for_an_answer_then_names_the_guest(make_player):
    ann, ben = make_player("Ann"), make_player("Ben")
    with game.lock:
        assert game.ask_about_target(ben.pid, game.card_by_id("ask_about")) is None  # nobody has answered yet
    ann.give("wish_asked")
    assert ann.respond("wish_asked", answer="my sourdough starter").status_code == 200
    with game.lock:
        card = game.card_by_id("ask_about")
        assert game.ask_about_target(ann.pid, card) is None  # never your own answer
        target = game.ask_about_target(ben.pid, card)
        assert target["name"] == "Ann" and target["answer"] == "my sourdough starter"
        ben_p = game.state["players"][ben.pid]
        ben_p["current"] = {"card_id": "ask_about", "assigned_at": 0, "started_at": None, "extra": target}
        ben_p.setdefault("asks_seen", []).append(target["history_index"])
    assert ben.me()["card"]["prompt"] == "Find Ann and ask them about this: “my sourdough starter”"
    assert ben.respond("ask_about").status_code == 200
    with game.lock:
        assert game.ask_about_target(ben.pid, card) is None  # not the same answer twice


def test_ask_about_spreads_asks_across_guests(make_player):
    ann, ben, cy = make_player("Ann"), make_player("Ben"), make_player("Cy")
    for p, topic in ((ann, "chess"), (ben, "my garden")):
        p.give("wish_asked")
        p.respond("wish_asked", answer=topic)
    with game.lock:
        card = game.card_by_id("ask_about")
        first = game.ask_about_target(cy.pid, card)
        game.state["players"][cy.pid]["asks_seen"] = [first["history_index"]]
        assert game.ask_about_target(ann.pid, card)["name"] == "Ben"  # Ann can only be sent to Ben
        # A fresh guest is pointed at whoever has been asked least so far.
        eve = make_player("Eve")
        assert game.ask_about_target(eve.pid, card)["history_index"] != first["history_index"]


def test_new_photo_cards_take_photos(make_player):
    ann = make_player("Ann")
    for card_id in ("selfie_2026", "selfie_2027", "crispy_move"):
        ann.give(card_id)
        assert ann.upload(card_id).status_code == 200, card_id


# ---------------------------------------------------------------- card modes (the banner on each card)


@pytest.mark.parametrize(
    "card_id, mode",
    [
        ("my_talent", "me"),
        ("age", "me"),
        ("ask_changed_mind", "talk"),
        ("talent", "talk"),
        ("ask_about", "talk"),
        ("who_said_it", "tap"),
        ("poll_2026", "tap"),
        ("trivia_spain", "tap"),
        ("avg_age", "tap"),
        ("t_midnight", "tap"),
        ("vote_selfie", "tap"),
        ("selfie", "do"),
        ("crispy", "do"),
        ("stop_clock", "do"),
    ],
)
def test_card_modes(card_id, mode):
    assert game.card_mode(game.card_by_id(card_id)) == mode


def test_every_card_has_a_mode_and_the_phone_gets_it(make_player):
    assert all(game.card_mode(c) in ("me", "talk", "tap", "do") for c in game.load_cards()["cards"])
    ann = make_player("Ann")
    ann.give("ask_changed_mind")
    assert ann.me()["card"]["mode"] == "talk"


def test_about_you_cards_while_answers_are_short_and_talk_cards_dont_bunch(make_player):
    about, talk = game.card_by_id("my_first_job"), game.card_by_id("ask_thankful")
    ann = make_player("Ann")
    with game.lock:
        short = game.deal_context()
    assert short["about_short"]
    assert game.deal_weight(about, "mid", ctx=short) == game.ABOUT_YOU_SHORT * game.deal_weight(about, "mid")
    assert game.deal_weight(about, "late") == game.ABOUT_YOU_LATE * game.deal_weight(about, "mid")
    for card_id in ("my_talent", "my_first_job"):  # ABOUT_YOU_PER_PLAYER answers for one player
        ann.give(card_id)
        ann.respond(card_id, answer="juggling")
    with game.lock:
        assert not game.deal_context()["about_short"]
    assert game.deal_weight(talk, "mid", last_mode="talk") == game.TALK_AFTER_TALK * game.deal_weight(
        talk, "mid"
    )
    assert game.deal_weight(talk, "mid", last_mode="do") == game.deal_weight(talk, "mid")


# ---------------------------------------------------------------- dynamic weights


def test_photo_cards_get_a_boost_when_their_vote_is_close(make_player):
    with game.lock:
        assert game.deal_context()["photo_boost"]["selfie"] == game.PHOTO_STARTING
    guests = [make_player(n) for n in ("Ann", "Ben", "Cy")]
    for g in guests:
        g.give("selfie")
        g.upload("selfie")
    with game.lock:  # 3 of the 4 a vote needs (3 not counting the voter's own)
        ctx = game.deal_context()
        assert ctx["photo_boost"]["selfie"] == game.PHOTO_CLOSE
        selfie = game.card_by_id("selfie")
        assert game.deal_weight(selfie, "mid", ctx=ctx) == game.PHOTO_CLOSE * game.deal_weight(selfie, "mid")
        assert "selfie (3 of 4 for a vote)" in game.dealing_report()["boosts"]


def test_vote_cards_double_and_polls_ease_off_at_last_call():
    vote, poll, midnight_poll = (game.card_by_id(i) for i in ("vote_selfie", "poll_2026", "poll_midnight"))
    assert game.deal_weight(vote, "late") == game.VOTE_LATE * game.deal_weight(vote, "mid")
    assert game.deal_weight(poll, "late") == game.TAP_LATE * game.deal_weight(poll, "mid")
    assert game.deal_weight(midnight_poll, "late") == 2  # its own weights win


def test_small_party_unlocks_votes_sooner_and_deals_fewer_crowd_cards(make_player, monkeypatch):
    monkeypatch.setattr(game, "SMALL_PARTY", 8)
    make_player("Ann")
    with game.lock:
        assert game.best_of_min(game.card_by_id("vote_selfie")) == game.BEST_OF_MIN - 1
        ctx = game.deal_context()
        twin = game.card_by_id("birth_month")
        assert game.deal_weight(twin, "mid", ctx=ctx) == 0.3 * game.deal_weight(twin, "mid")


def test_minutes_to_midnight_card_stays_in_the_deck_all_game():
    card = game.card_by_id("t_midnight")
    assert all(game.deal_weight(card, phase) > 0 for phase in ("early", "mid", "late"))


def test_one_vote_can_cover_two_photo_cards(make_player):
    """The 2026 and 2027 selfies share one vote category."""
    voter, *others = [make_player(n) for n in ["Ann", "Bob", "Cat", "Dee"]]
    for p, card_id in zip(others, ["selfie_2026", "selfie_2027", "selfie_2026"], strict=True):
        p.give(card_id)
        p.upload(card_id)
    card = game.card_by_id("vote_year_selfie")
    with game.lock:
        assert len(game.best_of_entries(card["of"])) == 3
        boost = game.deal_context()["photo_boost"]
        assert boost["selfie_2026"] == boost["selfie_2027"]  # both photo cards feed the same vote
    assert deal_only(voter, "vote_year_selfie") == "vote_year_selfie"


def test_vote_cards_get_a_boost_until_their_category_has_votes(make_player):
    players = [make_player(n) for n in ["Ann", "Bob", "Cat", "Dee", "Eve", "Fay"]]
    selfies_by(*players[1:5])
    vote = game.card_by_id("vote_selfie")
    with game.lock:
        ctx = game.deal_context()
        assert game.deal_weight(vote, "mid", ctx=ctx) == game.VOTE_NEEDS_VOTES * game.deal_weight(vote, "mid")
    for voter in players[:2]:  # 2 votes = 1 per 3 players
        assert deal_only(voter, "vote_selfie") == "vote_selfie"
        assert voter.respond("vote_selfie", answer="0").status_code == 200
    with game.lock:
        assert "vote_selfie" not in game.deal_context()["votes_short"]
