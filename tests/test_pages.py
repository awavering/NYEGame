"""The HTML pages: their scripts parse, and every server call they make exists."""

import json
import re
import shutil
import subprocess

import pytest
from helpers import ROOT, game

PAGES = sorted((ROOT / "pages").glob("*.html"))


def scripts_of(path):
    return re.findall(r"<script>(.*?)</script>", path.read_text(encoding="utf-8"), re.S)


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_page_scripts_have_no_syntax_errors(page, tmp_path):
    js = tmp_path / "page.js"
    js.write_text("\n".join(scripts_of(page)), encoding="utf-8")
    result = subprocess.run(["node", "--check", str(js)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_every_api_path_used_by_a_page_exists_on_the_server():
    rules = [
        re.compile("^" + re.sub(r"<[^>]+>", "[^/]+", rule.rule) + "$")
        for rule in game.app.url_map.iter_rules()
    ]
    problems = []
    for page in PAGES:
        text = page.read_text(encoding="utf-8")
        for path in set(re.findall(r"""['"`](/api/[A-Za-z0-9_/-]*)""", text)):
            if not any(rule.match(path.rstrip("/")) for rule in rules):
                problems.append(f"{page.name} calls {path}")
    assert problems == []


def test_every_page_the_server_serves_exists():
    for name in ("play", "tv", "host", "prompts", "archive"):
        assert (ROOT / "pages" / f"{name}.html").exists()


def test_every_page_has_the_disco_ball_favicon(client):
    for page in (ROOT / "pages").glob("*.html"):
        html = page.read_text()
        assert 'href="/assets/favicon.png"' in html, f"{page.name} is missing the favicon link"
        assert 'href="/assets/apple-touch-icon.png"' in html, f"{page.name} is missing the home-screen icon"
    for path in ("/favicon.ico", "/assets/favicon.png", "/assets/apple-touch-icon.png"):
        r = client.get(path)
        assert r.status_code == 200 and r.mimetype == "image/png", path


def js_function(source, name):
    """The source of one top-level function from a page's script."""
    match = re.search(r"^function " + name + r"\(.*?^}\n", source, re.S | re.M)
    assert match, f"function {name} not found"
    return match.group(0)


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_haiku_syllable_counter(tmp_path):
    """The phone's rough syllable counter, run in node on lines we know the answer for."""
    play = (ROOT / "pages" / "play.html").read_text(encoding="utf-8")
    cases = {
        # word or line: syllables
        "midnight": 2,
        "confetti": 3,
        "champagne": 2,
        "table": 2,
        "the": 1,
        "year": 1,
        "jumped": 1,
        "wanted": 2,
        "sparkling": 2,
        "2027": 4,
        "": 0,
        "Cold breath on the porch": 5,
        "Neighbors count down through the glass": 7,
        "One spark, then a year": 5,
        "Snow on the dog's nose": 5,
        "Champagne fizz, then a new year": 7,
    }
    js = tmp_path / "count.js"
    js.write_text(
        js_function(play, "countSyllables")
        + js_function(play, "syllablesInWord")
        + f"const cases = {json.dumps(cases)};\n"
        + "const out = {}; for (const k in cases) out[k] = countSyllables(k);\n"
        + "console.log(JSON.stringify(out));\n",
        encoding="utf-8",
    )
    result = subprocess.run(["node", str(js)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == cases


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_compass_maths(tmp_path):
    """The phone's direction maths, run in node: which way Times Square is from
    a few places, and how far apart two directions are."""
    play = (ROOT / "pages" / "play.html").read_text(encoding="utf-8")
    js = tmp_path / "compass.js"
    js.write_text(
        js_function(play, "bearingTo")
        + js_function(play, "degreesOff")
        + "const r = (n) => Math.round(n * 10) / 10;\n"
        + "console.log(JSON.stringify({\n"
        + "  denver: r(bearingTo(39.7392, -104.9903, 40.758, -73.9855)),\n"
        + "  brooklyn: r(bearingTo(40.6782, -73.9442, 40.758, -73.9855)),\n"
        + "  boston: r(bearingTo(42.3601, -71.0589, 40.758, -73.9855)),\n"
        + "  off: [degreesOff(350, 10), degreesOff(10, 350), degreesOff(90, 270), degreesOff(45, 45), degreesOff(0, 181)],\n"
        + "}));\n",
        encoding="utf-8",
    )
    result = subprocess.run(["node", str(js)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "denver": 77.4,
        "brooklyn": 338.6,
        "boston": 234.8,
        "off": [20, 20, 180, 0, 179],
    }


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_true_heading_adds_declination(tmp_path):
    """Phone compasses read magnetic north; adding the declination gives true north."""
    play = (ROOT / "pages" / "play.html").read_text(encoding="utf-8")
    js = tmp_path / "heading.js"
    js.write_text(
        js_function(play, "trueHeading")
        + "console.log(JSON.stringify([trueHeading(5, -11), trueHeading(245.8, -11), trueHeading(100, 0), trueHeading(355, 10), trueHeading(360, 0)]));\n",
        encoding="utf-8",
    )
    result = subprocess.run(["node", str(js)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    got = [round(x, 1) for x in json.loads(result.stdout)]
    assert got == [354, 234.8, 100, 5, 0]


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_compass_dial_labels(tmp_path):
    """The live dial's readout names the nearest of the 8 compass points."""
    play = (ROOT / "pages" / "play.html").read_text(encoding="utf-8")
    js = tmp_path / "points.js"
    js.write_text(
        js_function(play, "compassPoint")
        + "console.log(JSON.stringify([0, 22, 23, 90, 180, 247, 300, 337, 359].map(compassPoint)));\n",
        encoding="utf-8",
    )
    result = subprocess.run(["node", str(js)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == ["N", "N", "NE", "E", "S", "SW", "NW", "NW", "N"]


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_tilt_and_face_down_maths(tmp_path):
    """The phone's tilt maths, run in node: how far from flat, and when it counts as face down."""
    play = (ROOT / "pages" / "play.html").read_text(encoding="utf-8")
    js = tmp_path / "tilt.js"
    js.write_text(
        js_function(play, "tiltOf")
        + js_function(play, "isFaceDown")
        + "const r = (n) => Math.round(n);\n"
        + "console.log(JSON.stringify({\n"
        + "  tilt: [r(tiltOf(0, 0)), r(tiltOf(20, 0)), r(tiltOf(0, -20)), r(tiltOf(20, 20)), r(tiltOf(90, 0))],\n"
        + "  down: [isFaceDown(178, 2), isFaceDown(-175, -5), isFaceDown(0, 0), isFaceDown(160, 60), isFaceDown(90, 0)],\n"
        + "}));\n",
        encoding="utf-8",
    )
    result = subprocess.run(["node", str(js)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "tilt": [0, 20, 20, 28, 90],
        "down": [True, True, False, False, False],
    }


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_phone_hashtags_match_the_server(tmp_path):
    """The live preview on the phone must show the same hashtag the server saves."""
    play = (ROOT / "pages" / "play.html").read_text(encoding="utf-8")
    samples = [
        "finally learn guitar",
        "#Run the marathon!",
        "  read 52 books  ",
        "visit São Paulo",
        "less phone, more naps",
        "x" * 80,
    ]
    js = tmp_path / "tag.js"
    js.write_text(
        js_function(play, "toHashtag")
        + f"console.log(JSON.stringify({json.dumps(samples)}.map(toHashtag)));\n",
        encoding="utf-8",
    )
    result = subprocess.run(["node", str(js)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [game.to_hashtag(s) for s in samples]


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_ticker_headlines(tmp_path):
    """The TV ticker, run in node: every kind of news reads as a headline, guest
    text is escaped, details win over templates, and filler only pads quiet moments."""
    tv = (ROOT / "pages" / "tv.html").read_text(encoding="utf-8")
    esc = re.search(r"^const esc = .*$", tv, re.M).group(0)
    ticker = tv[tv.index("const TICKER_MIN") : tv.index("function drawFeed")]
    feed = [
        {"t": 1, "name": "Ann", "result": "done", "prompt": "Get a drink.", "points": 1},
        {"t": 2, "name": "Bob <i>", "result": "declined", "prompt": "Build a Duplo model", "points": 0},
        {"t": 3, "name": "Cat", "result": "bonus", "prompt": "🏆 Won the vote for best photo", "points": 1},
        {"t": 4, "name": "Dee", "result": "streak", "prompt": "is on a 5-task streak!", "points": 0},
        {
            "t": 5,
            "name": "Eve",
            "result": "milestone",
            "prompt": "completed task #100 of the night! 🎉",
            "points": 0,
        },
        {
            "t": 6,
            "name": "Fay",
            "result": "done",
            "prompt": "x",
            "points": 1,
            "detail": "🎯 2027 resolution, spotted by Fay: #LearnGuitar",
        },
        {"t": 7, "name": "Gus", "result": "done", "prompt": "Take a selfie", "points": 3, "photo": True},
        {"t": 8, "name": "Hal", "result": "bonus", "prompt": "🏆 Won the vote for best photo", "points": 0},
    ]
    js = tmp_path / "ticker.js"
    js.write_text(
        esc
        + "\n"
        + ticker
        + f"const feed = {json.dumps(feed)};\n"
        + "console.log(JSON.stringify({\n"
        + "  heads: feed.map(headline),\n"
        + "  again: feed.map(headline),\n"
        + "  quiet: tickerItems(feed.slice(0, 2)).length,\n"
        + "  busy: tickerItems(feed.concat(feed)).length,\n"
        + "  empty: tickerItems([]).length,\n"
        + "  fillers: FILLER.length,\n"
        + "}));\n",
        encoding="utf-8",
    )
    result = subprocess.run(["node", str(js)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    heads = out["heads"]
    assert heads == out["again"]  # the same headline every refresh, so the ticker doesn't jump
    assert all("undefined" not in h and "null" not in h for h in heads)
    assert "<b>Ann</b>" in heads[0] and '"Get a drink."' in heads[0]
    assert "Bob &lt;i&gt;" in heads[1] and "<i>" not in heads[1]  # guest names are escaped
    assert "<b>Cat</b>" in heads[2] and "1-point" in heads[2] and "Won the vote" in heads[2]
    assert "is on a 5-task streak!" in heads[3]
    assert "completed task #100" in heads[4]
    assert heads[5] == "🎯 2027 resolution, spotted by <b>Fay</b>: #LearnGuitar (+1)"
    assert heads[6].endswith("📸 Photo on the big screen.")
    assert ("commends" in heads[7] or "recognized" in heads[7]) and "0-point" not in heads[
        7
    ]  # flat points: a shout-out
    assert out["quiet"] == 8  # 2 real headlines + 6 fillers
    assert out["busy"] == 16  # plenty of news: no fillers
    assert out["empty"] == 8 and out["fillers"] >= 8  # a fresh party still has a ticker


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_finale_headlines_rotate_starting_with_the_right_one(tmp_path):
    """The TV finale headline cycles through three; which comes first depends
    on how the game ended. On Dec 31 'Here's to' names next year."""
    tv = (ROOT / "pages" / "tv.html").read_text(encoding="utf-8")
    js = tmp_path / "titles.js"
    js.write_text(
        "const RealDate = Date;\n"
        + "globalThis.Date = class extends RealDate { constructor(...a) { super(...(a.length ? a : ['2026-12-31T23:59:00'])); } };\n"
        + js_function(tv, "finaleTitles")
        + "console.log(JSON.stringify({ midnight: finaleTitles('midnight'), thanks: finaleTitles('thanks') }));\n",
        encoding="utf-8",
    )
    result = subprocess.run(["node", str(js)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "midnight": [
            "🎆\u00a0HAPPY NEW YEAR!\u00a0🎆",
            "🥂\u00a0HERE'S TO 2027!\u00a0🥂",
            "🎉\u00a0THANKS FOR PLAYING!\u00a0🎉",
        ],
        "thanks": [
            "🎉\u00a0THANKS FOR PLAYING!\u00a0🎉",
            "🎆\u00a0HAPPY NEW YEAR!\u00a0🎆",
            "🥂\u00a0HERE'S TO 2027!\u00a0🥂",
        ],
    }
