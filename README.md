# NYE Party Game

A phone-and-TV party game. Guests scan a QR code on the TV, get a task, and
their progress (and photos) show up live on the big screen.

It runs at **https://nye.albertwavering.com** (hosted on NearlyFreeSpeech; how to update
it is in [DEVELOPMENT.md](DEVELOPMENT.md#nearlyfreespeech-nyealbertwaveringcom)).

## How the night works

- **Phones** get one task at a time: photos, drawings, quick social challenges, "About you"
  questions, polls, trivia, sensor games (point at Times Square, stop the clock) and more.
  Guests can skip as often as they like. Every task done counts 1 (flat points).
- **After answering**, a quick task shows a short pop-up ("Done! ✅"). Cards where the
  outcome is the fun part show a result screen instead: a poll's results so far, whether a
  trivia answer was right, who really wrote a "Who said it?" quote, how close a guess was.
- **Later in the night**, cards that need other guests' answers join the deck: "Who said it?"
  quizzes on the About you answers, "guess the average age", and vote cards ("vote for the
  best selfie") once a category has 3 entries.
- **The TV** shows the join code, the scoreboard, photos bouncing around (with their votes),
  answers and haikus full screen, poll results, and a news ticker of everything that happens.
  Paper notes bounce alongside the photos all night: poll tallies, how guests did on each
  trivia question (never the answer), the group's guesses, haikus, challenge results and the
  G-force record. No About-you answers or ages ever go up.
- **When the host ends the game** the TV shows the final scores, each
  vote card category's winner, and a slideshow of the night's photos, under a headline that
  rotates between "Happy New Year!", "Here's to 2027!" and "Thanks for playing!".
  As a backup, a game still on the server at midnight is archived and a fresh one starts.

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
use the live site instead.

## Edit your tasks: `cards.json`

Everything guests see comes from `cards.json`. You can edit it while the game is
running; new cards are picked up automatically. Each card has an `id`, `category`,
`type`, `prompt` and optional `hint` and `points`. Add `"image": "dog.png"` to show a
picture from `pages/assets/` above the prompt. The **All prompts** page (linked from the
host page) lists every card with its settings and how it's going tonight.

| type | what the phone shows |
|---|---|
| `confirm` | Done / Skip buttons |
| `text` / `number` | a text or number box |
| `photo` | camera (`"camera": "user"` for selfie, `"library"` for camera roll) |
| `draw` | a finger-drawing pad; `{thing}` in the prompt is replaced with a random item from `draw_things` |
| `timer` | Start button, countdown, Done unlocks after `minutes` |
| `gforce` | 10-second accelerometer test |
| `compass` | point the top of the phone at a place (`"target": {"name", "lat", "lng", "declination"}`, where `declination` is the party's magnetic declination in degrees, west negative, e.g. `-11` for Maryland; look it up at ngdc.noaa.gov/geomag/calculators); scored by degrees off, +2 within 15°. Uses location and compass; only the degrees leave the phone |
| `tilt_carry` | a glass of champagne that tilts with the phone; carry it for `"seconds"` without tipping past `"max_tilt"` degrees (spill = try again); +1 if it never tips past 10° |
| `face_down` | a timer that only runs while the phone lies face down for `"seconds"`; picking it up starts over; beeps when done |
| `stop_clock` | stop a clock at `"target_seconds"`; the numbers vanish after `"hide_after"` seconds; +2 within 0.1s |
| `haiku` | three lines with the 5-7-5 rules, a live (rough) syllable count per line, and a warning if a line looks off; they can send it anyway |
| `who_said_it` | another guest's answer and a button per name; guess who wrote it (set `from`). If the quoted card has a `"quiz"` sentence, such as `"Who's never going to eat {answer}?"`, the answer is turned into that question ("Who's never going to eat olives?"). Add `"quiz_lowercase": true` when the answer sits mid-sentence and usually isn't a name. Without a `quiz`, the card's own prompt is used, where `{asked}` is the question the guest answered. Short word limits on the quoted cards keep the questions readable |
| `ask_about` | sends the guest to talk to someone: picks another guest's answer to the text card in `from` (e.g. "What do you wish someone would ask you about?") and fills `{name}` and `{answer}` in the prompt. Waits until someone has answered; spreads the asks so everyone who answered gets asked. Done button |
| `poll` | a button per answer in `"options"` (2 to 6, up to 30 characters each). After tapping one, the phone shows how everyone has voted so far ("You and 2 others picked Kiss"), and every 3rd answer puts the tally on the TV (no names) |
| `trivia` | a button per answer in `"options"`, with the right one in `"answer"` (word for word) and a one-sentence `"fact"`. After tapping, the phone says right or wrong, shows the answer and the fact, and how many guests got it right. A wrong answer still finishes the card; without flat points it earns 0 |
| `best_of` | a vote card: 4 photos (or haikus) from one category, without names; tap the best. `"of"` is the card the entries come from (a photo, drawing or haiku card), or a list of cards that share one vote, like `["selfie_2026", "selfie_2027"]` and `"label"` finishes "Best …" (e.g. `"selfie"`). It's only dealt once the category has `"min_entries"` (default 3) that aren't the guest's own; `"show"` (default 4) is how many are on the card. Votes add up all night: photo captions on the TV show their votes ("🏆 5 votes · leading"), and the finale shows each category's winner, who gets +1 |

After editing, run `python tools/check_cards.py` to catch mistakes (duplicate ids, a missing
setting, a typo in a card type). The server runs the same check on every save and, if
there is a mistake, keeps using your last good version and prints what is wrong in the terminal.

**Phase of the game:** add `"weights": {"early": 1, "mid": 1, "late": 1}` to a card to make it
more or less likely. The phases follow the game, not the clock: "early" lasts until the party
has done 3 tasks per player, then it's "mid", and "late" starts when the host taps **Last call**
(or in the last 45 minutes before midnight). A weight of 0 means never.

**Dealing adjusts itself** on top of that: About-you questions come up more until there are 2
answers per player; a photo card comes up more when its vote category is close to unlocking
(and less once it has plenty); vote cards double at Last call while polls and trivia ease off;
with fewer than 8 players, vote categories unlock at 2 entries instead of 3 and "find someone born in your
month" comes up less. The host page shows the phase and what is being boosted.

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
asked. A wrong guess still counts as a task (without flat points it earns
nothing). Either way the result goes on the TV. The card stays out of the deck until there is an answer to
quote and at least three guests have joined (so there's a wrong name to offer). It never
quotes a guest's own answer or shows them the same quote twice.

**Number limits:** `"range": [1, 120]` on a number card refuses answers outside that range
("Pick a number from 1 to 120."). Used on the age card so a joke answer can't skew the average.

**Word limits:** `"max_words": 3` on a text card allows at most 3 words; set `"min_words"`
and `"max_words"` both to 5 for "exactly five words", or `"max_words": 1` for a hashtag. The
phone counts words as the guest types and says how to fix it ("That's 7 words. Trim it to
5."); the server refuses answers that break the limit.

**On the TV:** `"tv_line": "🎯 {name} heard this 2027 resolution: {answer}"` puts a sentence on
the TV when someone does the card ({name} is who did it, {answer} what they typed). It gets a
few seconds full screen, like a new photo, at most one every 10 seconds. Haikus go up too
(without the poet's name), plus "Who said it?" results ("Bob fooled Ann with …") and new
G-force records. The ticker along the bottom reads like an old city-builder news crawl: every task, skip,
bonus, streak and milestone becomes a deadpan headline ("Ann skips "Build a Duplo model",
citing "vibes.""), cards with a `tv_line` use that sentence instead, and photo tasks say so.
When there are fewer than 8 headlines, filler news fills the gap ("Confetti futures up 12%
ahead of midnight."); edit `FILLER` in `pages/tv.html` to add your own. Streaks of 3, 5, 8, 12
and 20 tasks in a row show in the ticker, and so do milestones
("Ann completed task #100 of the night! 🎉", photo #50). Photo captions show their votes from
the vote cards ("🏆 5 votes · leading"). At the finale, under the scores, the TV adds the
night's stats: haikus written, votes cast, the busiest hour and the most-done task. Don't add a
`tv_line` to a card that "Who said it?" quotes: the checker refuses, because it would give the
quiz away.

**Hashtags:** `"hashtag": true` on a text card turns the answer into a hashtag by itself:
"finally learn guitar" becomes **#FinallyLearnGuitar**. The phone shows "Will be shown as …" while
the guest types. Guidance for word limits: use `"max_words": 8` for short answers (still fits
the TV), and keep exact counts for cards where the constraint is the game.

**Honor-system bonus:** `"claim_bonus": "I guessed it before asking"` on a text or number card
adds a checkbox with that label. Ticking it earns a TV shout-out (+1 without flat points).
Nobody checks; it's a party.

**Guess the average:** `"grade": "average_answer", "of": "age"` on a number card grades the
guess against the average of everyone's answers to the `age` card, and shows the real
average. Within 2 earns a TV shout-out (+2 without flat points). The card stays out of the deck until `"min_answers"`
guests (default 10) have answered the card it averages. Each guest counts once, using their
latest answer. Note: individual answers, ages included, still appear in the host page's
"Recent answers" and in the archive.

**Settings** at the top of `cards.json`: `party_name` (the TV's title), `flat_points` (see
Scoring), the `albert_handle` shown in the
"Send Albert $1" card, `approve_photos` (true = photos stay off the TV until you
approve them in the host page), `tv_photo_limit` (how many photos bounce on the TV at
once), `skip_wait_seconds` (see Scoring), and `mascot` (a file in `pages/assets/`,
such as `"dog.png"`, shown on the TV when someone gives it a caption: see Mascot captions).

## Host page

- **Party pulse** (top of the page): tasks done in the last 10 minutes with a one-hour trend
  how many phones are active right now
  out of everyone who joined, guests stuck on the same card for 20+ minutes, cards skipped more
  often than done (cut them from `cards.json` mid-party if you like), and a count of answers
  turned away, failed uploads and server errors. The **All prompts** page shows each card's
  typical time to finish and the reasons answers were turned away (e.g. "That's 7 words. Trim
  it to 5." 12×), a sign the wording confuses people. What guests typed is never logged.
- **Vote cards**: each category's entries (or how many more it needs before its vote card is
  dealt), votes so far and current leader. See `best_of` in the card types above.
- **Midnight**: happens by itself. In the last minute the TV shows a giant countdown, then
  the finale: final scores (tied players share a medal), confetti, and a slideshow that opens
  with each vote card category's winner ("🏆 Best selfie · 3 votes"; winners get +1) and then
  the night's photos. The headline rotates between "Happy New Year!", "Here's to 2027!" and
  "Thanks for playing!". Phones show each guest's score and place. "Finale off" resumes the game.
- **End the game early**: the same finale, starting with "Thanks for playing!" instead of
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

Completing a card earns its `points`. Skipping earns 0. Winning a vote card category earns 1 (at the finale),
a midnight guess within 10 minutes +2.

**Flat points (on for the party):** `"flat_points": true` in the settings makes every task
worth 1 point, so the score is simply how many tasks someone has done, and phones say "tasks"
instead of "points". Each card's own `points` and every bonus are ignored. A great result
(a compass bullseye, a perfect stop-the-clock, guessing before asking, a smooth champagne
carry, a close guess at the average age or minutes to midnight) gets a shout-out on the TV
instead. Winning a vote card category still earns 1 (on top of the finale reveal). Set it to `false` to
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

The sensor cards (G-force, pointing at Times Square, the champagne carry, phone face down)
only work on `https://` pages, a browser rule for phone sensors and location. The live site
is https already. When running on your laptop over plain `http://`, guests can skip those
cards, or use a tunnel like Cloudflare Tunnel or ngrok pointing at your laptop and start the
server with `BASE_URL=https://your-tunnel-address python app.py` so the QR code uses it.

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
