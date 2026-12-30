# NYE Party Game

A phone-and-TV party game. Guests scan a QR code on the TV, get a task, and
their progress (and photos) show up live on the big screen.

## Run it (on your laptop)

    pip install -r requirements.txt
    python app.py

It prints three links:

- **TV**: open `/tv` full-screen in a browser on the TV (or a laptop plugged into it).
- **Phones**: guests scan the QR code on the TV, which goes to `/play`.
- **Host**: open the host link on your own phone. It ends in `?key=...`, your host key.
  Set the key by starting the server with `HOST_KEY=something python app.py` (or put it in
  `.env`, see `.env.example`). With no key set, the server makes up a random one each start.

Your laptop and the guests' phones must be on the same WiFi. If phones can't connect,
the router may have "client isolation" turned on. Turn it off, use a hotspot, or
deploy it online (see below).

## Edit your tasks: `cards.json`

Everything guests see comes from `cards.json`. You can edit it while the game is
running; new cards are picked up automatically. Each card has an `id`, `category`,
`type`, `prompt` and optional `hint` and `points`. Add `"image": "dog.png"` to show a
picture from `pages/assets/` above the prompt.

| type | what the phone shows |
|---|---|
| `confirm` | Done / Skip buttons |
| `text` / `number` | a text or number box |
| `photo` | camera (`"camera": "user"` for selfie, `"library"` for camera roll) |
| `draw` | a finger-drawing pad; `{thing}` in the prompt is replaced with a random item from `draw_things` |
| `timer` | Start button, countdown, Done unlocks after `minutes` |
| `gforce` | 10-second accelerometer test |
| `compass` | point the top of the phone at a place (`"target": {"name", "lat", "lng"}`); scored by degrees off, +2 within 15°. Uses location and compass; only the degrees leave the phone |
| `tilt_carry` | a glass of champagne that tilts with the phone; carry it for `"seconds"` without tipping past `"max_tilt"` degrees (spill = try again); +1 if it never tips past 10° |
| `face_down` | a timer that only runs while the phone lies face down for `"seconds"`; picking it up starts over; beeps when done |
| `stop_clock` | stop a clock at `"target_seconds"`; the numbers vanish after `"hide_after"` seconds; +2 within 0.1s |
| `haiku` | three lines with the 5-7-5 rules, a live (rough) syllable count per line, and a warning if a line looks off; they can send it anyway |
| `who_said_it` | another guest's answer and a button per name; guess who wrote it (set `from`). If the quoted card has a `"quiz"` sentence, such as `"Who's never going to eat {answer}?"`, the answer is turned into that question ("Who's never going to eat olives?"). Add `"quiz_lowercase": true` when the answer sits mid-sentence and usually isn't a name. Without a `quiz`, the card's own prompt is used, where `{asked}` is the question the guest answered. Short word limits on the quoted cards keep the questions readable |
| `poll` | a button per answer in `"options"` (2 to 6, up to 30 characters each). After tapping one, the phone shows how everyone has voted so far, and every 3rd answer puts the tally on the TV (no names) |
| `trivia` | a button per answer in `"options"`, with the right one in `"answer"` (word for word) and a one-sentence `"fact"`. After tapping, the phone says right or wrong, shows the answer and the fact, and how many guests got it right. A wrong answer still finishes the card; without flat points it earns 0 |

After editing, run `python tools/check_cards.py` to catch mistakes (duplicate ids, a missing
setting, a typo in a card type). The server runs the same check on every save and, if
there is a mistake, keeps using your last good version and prints what is wrong in the terminal.

**Time of night:** add `"weights": {"early": 1, "mid": 1, "late": 1}` to a card to make it
more or less likely. "Early" is more than 2 hours before midnight, "mid" is 2 hours to
45 minutes before, "late" is the last 45 minutes. A weight of 0 means never.

**First cards:** `"starter": true` marks a card a brand-new guest can get first. Keep
starters quick and friendly (a selfie, get a drink). If no card is a starter, any card can come first.

**One-time cards:** `"once": true` means the card never comes back after someone does it,
even when the deck starts over (used for "Send Albert $1"). If they skip it, it can come back.

**Paused cards:** `"paused": true` keeps a card out of the deck without deleting it (the
prompts page marks it "Paused"). A guest holding it when it's paused gets a new card. The
champagne carry is paused for now; delete the line or set it to `false` to bring it back.

**Mascot captions:** `"mascot_caption": true` on a text card makes the answer the mascot's
line. The mascot appears on the TV saying it in a pixel-art speech bubble for 3 minutes, or
until someone answers that card again. It stays hidden the rest of the time (used for
"Give Crispy something to say").

**Who said it?** A `who_said_it` card shows a guest something another guest typed tonight
and asks who wrote it. `"from"` lists the text cards whose answers it may quote, for example
`"from": ["crispy", "my_talent"]`. Only list cards where guests answer about **themselves**
(the "About you" cards and Crispy's lines). An answer about someone else ("find out
someone's talent") makes it unclear whether you're guessing the writer or the person they
asked. A right guess earns the card's
points, a wrong one earns nothing. The card stays out of the deck until there is an answer to
quote and at least three guests have joined (so there's a wrong name to offer). It never
quotes a guest's own answer or shows them the same quote twice.

**Number limits:** `"range": [1, 120]` on a number card refuses answers outside that range
("Pick a number from 1 to 120."). Used on the age card so a joke answer can't skew the average.

**Word limits:** `"max_words": 3` on a text card allows at most 3 words; set `"min_words"`
and `"max_words"` both to 5 for "exactly five words", or `"max_words": 1` for a hashtag. The
phone counts words as the guest types and says how to fix it ("That's 7 words. Trim it to
5."); the server refuses answers that break the limit.

**On the TV:** `"tv_line": "🎯 2027 resolution, spotted by {name}: {answer}"` puts a sentence on
the TV when someone does the card ({name} is who did it, {answer} what they typed). It gets a
few seconds full screen, like a new photo, at most one every 15 seconds. Haikus go up too
(without the poet's name), plus "Who said it?" results ("Bob fooled Ann with …") and new
G-force records. The ticker along the bottom reads like an old city-builder news crawl: every task, skip,
bonus, streak and milestone becomes a deadpan headline ("Ann skips "Build a Duplo model",
citing "vibes.""), cards with a `tv_line` use that sentence instead, and photo tasks say so.
When there are fewer than 8 headlines, filler news fills the gap ("Confetti futures up 12%
ahead of midnight."); edit `FILLER` in `pages/tv.html` to add your own. Streaks of 3, 5, 8, 12
and 20 tasks in a row show in the ticker, and so do milestones
("Ann completed task #100 of the night! 🎉", photo #50). At the finale, under the scores, the TV
adds the night's stats: haikus written, votes cast, the busiest hour and the most-done task. Don't add a
`tv_line` to a card that "Who said it?" quotes: the checker refuses, because it would give the
quiz away.

**Hashtags:** `"hashtag": true` on a text card turns the answer into a hashtag by itself:
"finally learn guitar" becomes **#FinallyLearnGuitar**. The phone shows "Shows up as …" while
the guest types. Guidance for word limits: use `"max_words": 8` for short answers (still fits
the TV), and keep exact counts for cards where the constraint is the game.

**Honor-system bonus:** `"claim_bonus": "I guessed it before asking"` on a text or number card
adds a checkbox with that label. Ticking it earns +1. Nobody checks; it's a party.

**Guess the average:** `"grade": "average_answer", "of": "age"` on a number card grades the
guess against the average of everyone's answers to the `age` card, and shows the real
average. Within 2 earns a +2 bonus. The card stays out of the deck until `"min_answers"`
guests (default 10) have answered the card it averages. Each guest counts once, using their
latest answer. Note: individual answers, ages included, still appear in the host page's
"Recent answers" and in the archive.

**Settings** at the top of `cards.json`: party name, the `albert_handle` shown in the
"Send Albert $1" card, `approve_photos` (true = photos stay off the TV until you
approve them in the host page), `tv_photo_limit` (how many photos bounce on the TV at
once), `skip_wait_seconds` (see Scoring), and `mascot` (a file in `pages/assets/`,
such as `"dog.png"`, shown on the TV when someone gives it a caption: see Mascot captions).

## Host page

- **Party pulse** (top of the page): tasks done in the last 10 minutes with a one-hour trend
  (a dip is a good moment for a vote), how many phones are active right now
  out of everyone who joined, guests stuck on the same card for 20+ minutes, cards skipped more
  often than done (cut them from `cards.json` mid-party if you like), and a count of answers
  turned away, failed uploads and server errors. The **All prompts** page shows each card's
  typical time to finish and the reasons answers were turned away (e.g. "That's 7 words. Trim
  it to 5." 12×), a sign the wording confuses people. What guests typed is never logged.
- **Vote: best of the night**: "Vote: best photo" or "Vote: best haiku" puts a ballot on every
  phone (up to the 24 newest photos on the TV, or tonight's haikus without names). Nobody can
  vote for their own, and they can change their vote until you close it. The TV shows how many
  have voted (not who's ahead). **Close vote & show winner** gives the winner +1 (ties all
  win) and shows them on the TV with confetti for 30 seconds.
  **It starts by itself 30 minutes before midnight** (best photo, or best haiku if there aren't
  two photos) and closes 10 minutes later. Change it with `auto_vote_minutes` (0 turns it off)
  and `auto_vote_open_minutes` in the settings of `cards.json`. It won't
  interrupt a vote you started yourself, and it isn't started late if the server was down.
- **Midnight**: happens by itself. In the last minute the TV shows a giant countdown, then
  the finale: final scores (tied players share a medal), confetti, and a slideshow of the
  night's photos. Phones show each guest's score and place. "Finale off" resumes the game.
- **End the game early**: the same finale screen, but "Thanks for playing!" instead of
  Happy New Year. For parties that wrap up before midnight.
- **Polls so far**: each poll card someone has answered, with the votes for each answer.
  Polls are ordinary cards now (type `poll`), dealt like any other.
- **Photos**: tap one to hide or show it on the TV.
- **Players**: the ✕ next to a name removes that player (say, a prank name from someone who
  found the link). Their name leaves the scoreboard and TV feed, their photos are hidden, and
  their phone goes back to the join screen. They're kept in `state.json`, not deleted.
  Untick **New players can join** to stop anyone else joining.
- **Red warning at the top**: the server couldn't save the game (usually a full disk), or
  the save file was damaged and the game came back from `state.backup.json`. The game keeps
  running either way; fix the disk before restarting the server.
- **All prompts** (link at the top, or `/prompts?key=...`): every card with its points, settings,
  time-of-night weights, and how often it has been dealt, done and skipped tonight.
- **Past games** (link at the top, or `/archive?key=...`): every earlier game with its final
  scores, photos, polls and full log (see Past games).
- **Start a new game**: clears players, scores, and photos for a fresh start. Use it after
  rehearsal! Nothing is thrown away: the old game is saved first (see Past games).

## Scoring

Completing a card earns its `points`. Skipping earns 0. Winning the vote earns 1,
a midnight guess within 10 minutes +2.

**Flat points (on for the party):** `"flat_points": true` in the settings makes every task
worth 1 point, so the score is simply how many tasks someone has done, and phones say "tasks"
instead of "points". Each card's own `points` and every bonus are ignored. A great result
(a compass bullseye, a perfect stop-the-clock, guessing before asking, a smooth champagne
carry, a close guess at the average age or minutes to midnight) gets a shout-out on the TV
instead. Winning the vote still earns 1 (on top of the big TV reveal). Set it to `false` to
go back to the points below.

Without flat points, points should match effort. Text answers and "Done" buttons can't be
checked, so they're worth 1. Photos, drawings and sensor challenges are worth 2 to 5. Skipping is free once,
but a second skip in a row waits `skip_wait_seconds` (default 20). Doing a card ends the
wait. **For the party it's 0: guests can skip as often as they like.** Set it back to 20 if
people start skipping everything hard to tap through the easy cards (the pulse panel's
"skipped more than done" list will show it).

## Past games

Every time you start a new game, the one that just ended is saved in a dated folder,
for example `archive/2026-12-31/` (a second game the same day gets `2026-12-31-2`):

- `state.json`: the players and their scores, every card that was done or skipped (who,
  when, the prompt, the answer, the points), and every poll card answer anyone gave.
- `uploads/`: all the photos and drawings.
- `cards.json`: the cards as they were that night.

Each past game opens with a **Recap**: the headline numbers, two small charts (tasks done
and guests still playing, every 15 minutes, also as a table), the most-loved and most-skipped
cards, and a highlight row per guest (tasks, photos, best streak, favorite category, when they
played). It shows names and times only, never answers. It's the place to see what to change
for next year.

Browse them on the **Past games** page (link at the top of the host page, or
`/archive?key=...`): pick a night to see its final scores, photos, polls and the full log
of who did what. These are plain files and are never loaded back into a live game. Delete
a folder if you don't want to keep that game (a rehearsal, say).

## Sensors need https

The G-force and live-camera "brightest light" cards only work on `https://` pages
(a browser rule for phone sensors). On plain `http://` they fall back: brightest
light becomes a normal photo, and G force can be skipped. To get https, deploy it
(Render, Railway, or Fly.io all give you https) or use a tunnel like Cloudflare Tunnel
or ngrok pointing at your laptop. With a tunnel, start the server with
`BASE_URL=https://your-tunnel-address python app.py` so the QR code uses it.

## Working on the code

See [DEVELOPMENT.md](DEVELOPMENT.md). The short version:

    make setup    # one time
    make check    # lint, card check, tests
    make dev      # rehearse with a fake clock (your real game data is untouched)
    make sim      # fake guests, so the TV has something to show

## Files

- `app.py`: the server (all game rules). Start reading at the map at the top
- `tools/`: `check_cards.py` (validates cards.json), `simulate_guests.py` (fake guests), `make_sprite.py` (pixel art to sprite)
- `pages/assets/`: pictures used by cards and the TV mascot
- `tests/`: the automated tests; `Makefile`: shortcuts; `.github/workflows/ci.yml`: runs the checks on GitHub
- `cards.json`: your tasks and settings
- `pages/play.html`: phone page; `pages/tv.html`: TV page; `pages/host.html`: host page;
  `pages/prompts.html` and `pages/archive.html`: the host's All prompts and Past games pages
- `state.json` and `uploads/`: the game in progress, created while running.
  `state.backup.json` is a copy from up to a minute earlier. A save file that can't be read
  is renamed `state.json.broken-<time>` (kept, never deleted) and the backup is used.
- `archive/`: past games, one dated folder each (see Past games)
