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
    for name in ("play", "tv", "host", "print", "claim", "prompts", "archive"):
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
