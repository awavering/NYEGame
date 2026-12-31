# Development guide

How to change this game without breaking it. For running it at the party, see
[README.md](README.md).

## Quick start

    make setup     # one time: creates .venv and installs everything
    make check     # lint + card check + tests (the same things CI runs)
    make dev       # rehearse: fake clock, separate data folder
    make sim       # in a second terminal: fake guests play the game

Run `make` on its own to see every shortcut. Optional: `make hooks` runs
`make check` before each commit.

## How the pieces fit

    phones  pages/play.html ──┐                       ┌── pages/tv.html   (the big screen)
       asks /api/me every 2s  │                       │   asks /api/tv every 1.5s
       posts answers          ▼                       ▼
                         ┌─────────────── app.py (Flask) ───────────────┐
    host   pages/host.html ─▶  one dict, `state`, guarded by `lock`      │
       /api/host/*        │   saved to state.json after every change     │
                          │   cards.json re-read whenever it is edited   │
                          └───────────────────────────────────────────────┘
                                     uploads/ (resized photos)

There is no build step and no JavaScript framework. Every page is one HTML
file with its script inline. Phones and the TV *poll*; nothing is pushed.
That is plenty for 20 to 40 guests and keeps the code easy to follow.

### The state dict

| key | what it holds |
|---|---|
| `players` | `pid -> {name, points, seen, current, joined}`. `seen` maps card id to `done` or `declined`; `current` is the card they hold now (for a "who said it?" card, `current.extra` holds the quote, the names and the right answer). `quotes_seen` lists the history entries they have already been quoted, so no quote repeats. `streak` counts cards done in a row |
| `best_of_awarded` | the vote cards' winners got their point (when the finale first started). Each vote is a finished `best_of` card in `history` whose `answer` is the entry key (a photo id, or `h<index>` for a haiku); `best_of_votes()` counts them. Archived games from before vote cards also have `vote` / `vote_log`: |
| `vote` / `vote_log` | (old games only) the "best of the night" vote: `entries` (photos or haikus, frozen when it starts), `votes` (voter pid -> entry key), `open`, then `result` with the winners. Finished votes move to `vote_log`. `auto_vote_done` / `auto_vote_id`: the automatic vote before midnight (`check_auto_vote()`, called next to `check_midnight()`) |
| `problems` | counts of `refused` answers and `upload_failed` (card id -> reason -> count) and `server_errors`, filled in by `note_refusals()` (an `after_request` hook) and the 500 handler; never the answers. Players also get `last_seen` (each `/api/me`), and history entries `took` (seconds from dealt to done) |
| `tv_moments` | things for the TV to spotlight besides photos (`add_moment()`): `line` (a card's `tv_line`, "Who said it?" results, G-force records), `haiku` (shown without a name), `poll` (a poll card's tally every `POLL_TV_EVERY` answers: `question`, `bars`, `total`, no name), `streak` (ticker only). The last 40 are kept |
| `history` | every completed, declined, or bonus event, in order (the TV stats and feed come from this) |
| `assigned` | card id -> how many times it has been dealt (used to even out the deck) |
| `photos` | uploaded pictures and whether they are `visible` or `hidden` |
| `finale` | the midnight finale: `False`, `"midnight"` or `"thanks"` |
| `poll_answers` | every poll card answer, in order: `{t, poll_id (the card id), question, kind, pid, name, value}`, for the archive's Polls list. The tallies themselves come from `history` (`poll_tally()`). Archived games from before poll cards also have `poll` and `poll_log` (host polls); `archive_polls()` still reads them |

### The archive

Reset (the host page button, `/api/host/reset`, or `make reset`) calls
`reset_game()`, which first calls `archive_game()`. That writes the whole
`state` dict to `archive/<date>/state.json`, copies `cards.json` beside it and
moves the photos into `archive/<date>/uploads/`, all inside `GAME_DATA_DIR`.
An empty game is not archived. Anything new you add to `state` is archived
automatically.

The Past games page (`pages/archive.html`, at `/archive`) is the only reader.
It lists the folders through `/api/host/archive`, shows one game through
`/api/host/archive/<name>`, and loads pictures from
`/archive/photos/<name>/<file>`. All three need the host key, because the
archive includes photos the host hid. The archive is never loaded back into
`state`. To show something new there, add it to `host_archive_game()` and
draw it in `showGame()`.

### The API

| who | calls |
|---|---|
| phones | `GET /api/me`, `POST /api/join`, `/api/card/respond`, `/api/card/start`, `/api/card/photo` |
| TV | `GET /api/tv`, `GET /api/config` |
| host | `GET /api/host/data`, `GET /api/host/cards` (prompts page), `GET /api/host/archive` and `/api/host/archive/<name>` (past games page), `POST /api/host/finale`, `/photo`, `/player/remove`, `/reset` |

Host calls need the key (`?key=` or an `X-Host-Key` header).

## Recipes

### Change or add a card
Edit `cards.json`, then `make cards`. You can do this while the game is
running. If the file has a mistake, the server keeps the last good version and
prints what is wrong in the terminal, so a typo can't take the game down.

### Make a sprite from pixel art
    python tools/make_sprite.py ~/Downloads/dog.png pages/assets/dog.png --preview /tmp/p.png
It finds the big-pixel grid, shrinks to the real tiny size, removes the white
background and trims. Keep the small file: the browser enlarges it with
`image-rendering: pixelated`. Then use it as `settings.mascot` or a card's `image`.
If the detected size looks wrong, pass `--block N`.

### Add a new card type
1. `tools/check_cards.py`: add the name to `CARD_TYPES` (plus any new fields to `_check_card`).
2. `pages/play.html`: write a handler (see `cardConfirm`, `cardText`, ...) and add it to the map in `drawCard()`.
3. `app.py`: if it is answered with a plain button or text, `api_respond()` may already work. If it needs special scoring or a different submission, handle it there (photos go through `api_photo()`).
4. Use it in `cards.json`, run `make cards`.
5. Add a test to `tests/test_game.py`. Copy a similar one (`test_timer_card`, `test_stop_the_clock`).

### What the phone shows after an answer

`finish()` returns one of two things for the phone:

- **A pop-up** (`note`): a short message for quick tasks (text, photos, Done buttons). Write it
  plain: `finish()` adds "+2 bonus!" or "You're going up on the TV!" itself. The phone
  colours it by tone (green, amber for a miss, purple for a skip) and keeps it up longer
  when it's longer.
- **A result screen** (`screen=result_screen(...)`): for cards where the outcome is the fun
  part (polls, trivia, "Who said it?", guesses, compass, stop the clock). It has a headline,
  a main line, a detail, a "so far" line and a tone; `finish()` adds whether the answer goes
  on the TV. When there's a screen the phone shows no pop-up.

### Add a host moment (like the finale)
Add state in `fresh_state()`, a `/api/host/...` endpoint, a button in
`pages/host.html`, what the TV shows in `showOverlay()` (`pages/tv.html`) plus
the data it needs in `api_tv()`, and what phones see through `/api/me`.
`test_pages.py` fails if a page calls an endpoint that does not exist.

### Fake the clock
`make dev HOURS=0.2` starts the game with midnight 12 minutes away, so you can
see the backup "late" phase. `HOURS=0.03` (about 2 minutes) is handy for
watching the midnight backup archive the game and start a fresh one (it runs
once per game). Phases otherwise follow progress and Last call: see
`current_phase()` and `deal_context()`. It uses `.dev-data/`, never
your real `state.json`. Do not call `datetime.now()` in new code. Use
`hours_to_midnight()` or `current_phase()` so the fake clock and tests work.

### Rehearse
Terminal 1: `make dev`. Terminal 2: `make sim` (it uses `PORT` from `.env` too;
on a Mac, port 5000 is often taken by AirPlay, so `PORT=5001` is a good choice). Open the TV link in a browser
and the host link on your phone, and try the vote cards and the
finale. Do one real round on actual phones too, because the camera and motion
sensors can't be simulated.

## Before the party

- [ ] Put the real payment handle in `settings.albert_handle` (`make cards` warns until you do).
- [ ] Set `HOST_KEY` in `.env` (on the server: `/home/protected/NYEGame/.env`). The key is not in the code or in git.
- [ ] `make cards` and `make check` pass.
- [ ] Rehearse on real phones, on the real WiFi, with the real TV.
- [ ] G-force and "brightest light" need `https://`. Test them through your tunnel or host.
- [ ] `make reset` (or the host page's "Start a new game") so rehearsal photos and scores are off the board. The rehearsal is saved in `archive/`; delete that folder if you don't want it.

## Testing notes

- `make test` takes about a second. Tests run the real Flask app against a temp folder with a fake clock.
- `tests/helpers.py` has a `Player` class that behaves like a phone (`give()` forces a card, `respond()`, `upload()`).
- `test_pages.py` runs `node --check` on each page's script (skipped if Node is missing) and checks every `/api/...` path the pages use exists on the server.
- There are no browser tests. The pages are simple enough that the contract test plus a rehearsal covers it.

## Code conventions

- Change `state` only while holding `lock`, then call `save()`.
- Comments explain *why*, not what. Keep the map at the top of `app.py` current.
- `ruff format` owns code style (`make fmt`).
- Pages must keep working with no network access to third-party sites (no CDN scripts): the party WiFi might not reach them.

## Deploying

Run **one** server process. The game state lives in that process's memory (and
`state.json`), so several worker processes would each see a different game and
guests would appear to vanish. With a production server use one worker and
several threads, for example `gunicorn -w 1 --threads 8 app:app`. If the host
wipes its disk on restart, point `GAME_DATA_DIR` at a persistent disk. Set
`BASE_URL` to the public https address so the QR codes use it.

### Render

The **start command** must keep a server running on Render's `$PORT`. Render
installs `requirements.txt` by itself first (its default build step), which
includes gunicorn.

| Render setting | Value |
|---|---|
| Start command | `gunicorn -w 1 --threads 8 --bind 0.0.0.0:$PORT app:app` |
| Environment | `PYTHON_VERSION` = `3.12` (what CI tests). `HOST_KEY` = your host key (if unset, a random key is made each start and printed in the log) |
| Instances | exactly 1 (never scale up or autoscale: see above) |

If your service has no build step, put `pip install -r requirements.txt && `
in front of the start command. Don't run `make setup` or `make check` there:
setup builds a separate `.venv` that gunicorn never uses, and a command that
finishes (like the checks) means "the server stopped", so the deploy fails.
The checks already run on GitHub for every PR (`.github/workflows/ci.yml`).
`BASE_URL` isn't needed: the app reads Render's proxy headers and builds https
QR links on its own.

Render's disk is wiped on every deploy and restart, and free instances restart
after 15 idle minutes. Without a persistent disk mounted at `GAME_DATA_DIR`,
scores and photos vanish on restart. Don't deploy during the party.

### NearlyFreeSpeech (nye.albertwavering.com)

The live game runs on the NFSN site `nyegame` (Apache 2.4 Generic).

| Piece | Where |
|---|---|
| Code | `/home/protected/NYEGame` (a git clone of this repo) |
| Settings and host key | `/home/protected/NYEGame/.env` (not in git; group `web`, mode 640) |
| Game data | `/home/protected/NYEGame/data` (`GAME_DATA_DIR`; group `web`, mode 775) |
| Start script | `/home/protected/run.sh` |
| Daemon | tag `nye`, runs `run.sh` as `web` |
| Proxy | HTTP, `/` to `/`, port 8080 |

**Update the code:** `cd /home/protected/NYEGame && git pull`, then stop and
start the `nye` daemon on the Site Information page. Editing `cards.json` on
the server needs no restart.

**Things that are different on NFSN**

- Flask, Pillow and gunicorn come from NFSN's system Python (3.12 since the
  2026Q4 realm), so the venv is created with `--system-site-packages` and pip
  only adds `qrcode`. There is no `venv/bin/gunicorn`; `run.sh` starts it with
  `venv/bin/python -m gunicorn -w 1 --threads 8 -b 127.0.0.1:8080 app:app`.
- **Realm updates can break the venv.** When NFSN moves the site to a new realm
  with a newer Python, `qrcode` (installed for the old version) disappears and the
  daemon fails with `No module named 'qrcode'` until NFSN stops retrying it.
  Rebuild the venv, then start the daemon on the Site Information page:
  `cd /home/protected/NYEGame && rm -rf venv && python3 -m venv --system-site-packages venv && venv/bin/pip install -q qrcode`
- Non-Production sites only allow "Early" realm updates (a new realm about every
  three months). Production sites can pick "Normal" or "Late".
- The daemon runs as `web`, not as you. Anything it must read or write needs
  group `web` (`chgrp web <path>`).
- DNS and HTTPS for the alias were set up automatically, because the domain's
  DNS is hosted at NFSN.
- The panel's "Run Shell Command" works without SSH, but commands are cut off
  at 220 characters and output shows up in Recent Event Log about 20 seconds later.
- Daemon output and errors go to `/home/logs`.

**Before the party**

- The site is on the Non-Production plan (1 GiB/day bandwidth). Switch to
  Production under Billing Information for party night. Then set Realm Updates
  to "Late" so no automatic realm change lands on the night.
- A week before, check the Recent Event Log for a realm change and load
  `/tv` to confirm the game is still up.
- The host key is `HOST_KEY` in the server's `.env`. If `.env` fails to load,
  the app makes up a random key (printed in the daemon log), so the host page
  is locked rather than open. To change the key, edit `.env` and restart the daemon.
- Start a new game from the host page so rehearsal scores and photos are off the board.
  Past games are kept in `/home/protected/NYEGame/data/archive/`.

## Known limits and ideas

- **Polling, not push.** A 1 to 2 second lag. If it ever bothers you, Server-Sent Events are the smallest upgrade.
- **Identity is a browser setting.** A guest's id is stored in their phone's `localStorage`. Clearing browser data makes them a new player. There is no rename or leave.
- **Honor system.** Nothing checks that someone really sent the $1 or really handed their phone over.
- **Photos are only moderated by hiding.** `approve_photos` makes new photos wait for the host.
- **One party at a time per data folder.** Use `make reset` or the host page between events; the finished game goes to `archive/`.
- **The TV spotlights new photos** at most once every 10 seconds (`SPOT_GAP_MS` in `tv.html`), so a busy party doesn't hide the scoreboard.
- **TV notes** (`tv_notes()` in `app.py`, `syncNotes()` in `tv.html`) are worked out fresh on every `/api/tv` call from the history, so nothing new is stored. The newest `TV_NOTES_MAX` (6) bounce with the photos. Keep them free of personal answers: trivia shows how many got it right but never the answer, guesses show only the group, haikus have no name.
- Ideas not built: a results export, per-card stats on the host page, a host "undo points" button, sound on the TV at milestones, rate-limiting uploads.
