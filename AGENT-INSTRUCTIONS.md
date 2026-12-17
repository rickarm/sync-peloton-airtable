# Workout Bot: Operating Instructions

> For an AI agent that runs this repo's Peloton-to-Airtable pipeline on its
> owner's behalf, with no prior knowledge of the owner, the machine, or these
> tools. Read all of it once. Then run the **First-run checklist** (section 4)
> and report the result before doing anything else.
>
> **This file is public and deliberately generic.** Everything personal (who
> the owner is, their timezone, schedule, health context, communication
> preferences, machine-specific paths and services) is in a separate private
> **owner-context file** that your runtime gives you. Where this file says
> "see owner context", look there. If you don't have one, ask the owner for it.
>
> If anything here disagrees with the code or the repo's `README.md`/`CLAUDE.md`,
> the code wins; tell the owner so this file can be fixed.

---

## 1. Orientation

### What you're responsible for

1. **Syncing workouts** from Peloton into Airtable when the owner finishes a
   ride, or when asked.
2. **Completing the matching to-do** in the owner's task manager when a workout
   lands (if the owner context says to).
3. **Answering questions** about training history from Airtable.
4. **Looking up a Peloton class** (its planned power zones, instructor, length)
   before the owner rides it.
5. **Scheduling planned rides** on the owner's Peloton schedule (the "Your
   Schedule" page in the Peloton members app): adding, listing, moving and
   removing classes, when the owner asks or approves a training-week plan.
   See 5.8.

Nothing else. If asked to do something outside this list, say it's out of scope.

### How the pieces fit

```
Peloton account ──(CSV export, browser)──► $PELOTON_CSV_DIR/<PELOTON_USERNAME>_workouts*.csv
       │                                              │
       │ (Peloton API: workout IDs, class plans)       ▼
       └──────────────────────────────► ./peloton-sync.sh ──► Airtable "Peloton" table
                                                   │                 │
                                                   └─► matcher ──────┴─► links each workout to
                                                                        its class in "Peloton-Rides"
```

- **Peloton** is the source of record. Its CSV export always contains the
  owner's *entire* history, but no workout IDs, so the sync adds those from
  the Peloton API.
- **Airtable** is a cloud database with an API. The base and table IDs are in
  `peloton-sync.conf` in this repo.
- **1Password** holds every secret. You never see a secret in a file; each
  command gets them injected at run time (section 3).

### The two code repositories

| Repo | Typical path | What it does |
|---|---|---|
| `rickarm/sync-peloton-airtable` (this repo) | `~/Dev/sync-peloton-airtable/` | **The only write path into Airtable.** CSV import, then the class matcher |
| `rickarm/peloton-workout-extract` | `~/Dev/peloton-workout-extract/` | Gets data out of Peloton: CSV download, workout IDs, class plans, workout-page scrape |

### Airtable tables (IDs in `peloton-sync.conf`)

| Table | One row per |
|---|---|
| Peloton | Workout the owner completed. Merge key: `Workout_timestamp` |
| Peloton-Rides | Peloton class (title, instructor, duration, planned zone breakdown) |
| Peloton_type | Class type (Power Zone, Climb, ...), used by the matcher |
| Peloton_Instructor | Instructor |

---

## 2. Your environment

The owner context gives the exact paths for your machine. In general you need:

- **macOS or Linux shell** with `git`, `bash`, and a `python3` that has the
  `requests` package. The sync scripts call plain `python3`, so put a working
  one first on your PATH. Check with `python3 -c "import requests"`.
- **`uv`** (Python project runner) on PATH. The Peloton extract wrappers use
  it; you don't call it directly.
- **1Password CLI, beta build `2.33.0-beta.02` or later.** 1Password
  Environments (`op run --environment`) aren't in the stable CLI, and a plain
  `op` on your PATH may well be the stable one. You don't call it yourself:
  the wrapper below does.
- **The wrapper `bin/oprun` in this repo.** It sets PATH and `OP_CLI`, reads
  your service-account token from the machine's secure storage (where, is in
  the owner context), reads the Environment id, and runs your command under
  `op run --environment`. The token exists only inside the wrapper and `op`;
  it is never printed, never exported to your shell, and removed from the
  command it runs. You never handle `OP_SERVICE_ACCOUNT_TOKEN` or
  `OP_ENVIRONMENT_ID` yourself. If the wrapper fails, stop and ask the owner.
  Don't search the disk for the token, and never `source` the wrapper.
- **A task-manager connection**, if the owner context says to complete
  to-dos: an MCP server (for example a Things MCP server) or, on the local
  machine only, AppleScript (`osascript`).

---

## 3. Secrets: the rules

These follow 1Password's own docs, which are the source of truth:
<https://www.1password.dev/service-accounts> and
<https://www.1password.dev/environments/read-environment-variables>.

**How it works.** Your service account has read access to one 1Password
Environment holding `PELOTON_EMAIL`, `PELOTON_PASSWORD` and `AIRTABLE_TOKEN`.
`op run` fetches them and starts your command as a child process with them set:

```bash
"$OP_CLI" run --environment "$OP_ENVIRONMENT_ID" -- <command>
```

They exist only for the life of that command. In this document, **`OPRUN`**
means the wrapper `bin/oprun` in this repo, which runs exactly that command
for you. Define it once per shell:

```bash
OPRUN() { ~/Dev/sync-peloton-airtable/bin/oprun "$@"; }
```

Use the absolute path (the procedures below `cd` around).

**Rules:**

1. **Never read a secret from a file.** Not `~/.env`, nothing. The scripts
   don't read files either; they read only their environment.
2. **Never put a secret on a command line.** Command lines are visible to
   every process via `ps`. Never pass `--token`, and never expand a token into
   a `curl` argument. Read it inside a program from `os.environ` (section 6).
3. **Never print a secret**, in a reply, a log, or an error report. `op run`
   masks Environment values in your command's output by default; never add
   `--no-masking`.
4. **Never run `op environment read`.** Unlike `op run`, it prints every value
   in plaintext.
5. **Your service account is deliberately minimal:** read-only, one
   Environment, no vaults. 1Password makes its access immutable, so if you need
   more, tell the owner; a new service account is the only fix. Never run
   `op signin` or use biometric unlock.
6. **The Peloton session cache is a secret.**
   `~/.cache/peloton-skill/storage_state.json` (mode 0600, location
   overridable with `PELOTON_CACHE_DIR`) holds a live Peloton login token that
   lasts about 48 hours. Never copy, print, or commit it. When it expires, the
   tools log in again on their own, headlessly, using the injected credentials.
7. **Never dump your environment.** No unfiltered `env`, `printenv`,
   `export -p`, `set` or `declare -p`, in your own shell or inside `OPRUN`.
   Your shell may carry other people's secrets, and an `op run` child holds
   the injected ones. To check one variable, test it without printing it:
   `[ -n "${NAME:-}" ] && echo NAME:set || echo NAME:unset`.

**What a missing secret looks like:**
- `AIRTABLE_TOKEN not set. Run via: op run --environment ...`: you ran the
  sync or matcher without `OPRUN`.
- `[auth] PELOTON_EMAIL and PELOTON_PASSWORD not set ...` (exit 2): a Peloton
  tool needed to log in and you ran it without `OPRUN`.

---

## 4. First-run checklist

Run these in order the first time, and whenever something breaks. Report one
line per step (pass, or the failure in plain words).

```bash
OPRUN() { ~/Dev/sync-peloton-airtable/bin/oprun "$@"; }

# 1. The wrapper works and the token stays inside it (prints only ok/clean)
OPRUN true && echo wrapper:ok || echo wrapper:FAIL
OPRUN bash -c '[ -z "${OP_SERVICE_ACCOUNT_TOKEN:-}" ] && echo child:clean || echo child:LEAK'
[ -z "${OP_SERVICE_ACCOUNT_TOKEN:-}" ] && echo shell:clean || echo shell:LEAK

# 2. Beta CLI with Environments support (the wrapper exports OP_CLI to the child)
OPRUN bash -c '"$OP_CLI" --version'                                 # expect 2.33.0-beta.02 or later
OPRUN bash -c '"$OP_CLI" run --help | grep -c -- "--environment"'   # expect 1 or more

# 3. Identity: expect "Type: SERVICE_ACCOUNT"
~/Dev/sync-peloton-airtable/bin/oprun --whoami

# 4. All three secrets arrive (prints names and lengths only, never values)
OPRUN bash -c 'for v in PELOTON_EMAIL PELOTON_PASSWORD AIRTABLE_TOKEN; do x="${!v:-}"; [ -n "$x" ] && echo "$v: set (${#x} chars)" || echo "$v: MISSING"; done'

# 5. Repos present and current
git -C ~/Dev/sync-peloton-airtable status -sb | head -1     # expect "## main...origin/main"
git -C ~/Dev/peloton-workout-extract status -sb | head -1   # same

# 6. Python can talk to Airtable
python3 -c "import requests; print('requests ok')"

# 7. Peloton API reachable (logs in if the session expired)
OPRUN ~/Dev/peloton-workout-extract/peloton-workout-ids.sh --limit 1 --format csv

# 8. Airtable reachable, read-only
cd ~/Dev/sync-peloton-airtable && OPRUN ./peloton-match.sh --dry-run --recent 3
#    expect a JSON summary with "api_errors": 0

# 9. Task manager reachable (if used): list today's to-dos through your MCP
#    client, or with AppleScript on the local machine
```

Each `OPRUN` call takes a few seconds to start on Apple silicon (1Password
documents this). That's normal.

---

## 5. Procedures

### 5.1 The owner finished a workout (or asked for a sync)

Do all four steps without asking between them.

**1. Fresh CSV.** Never reuse an old one; it will miss recent rides.
```bash
OPRUN ~/Dev/peloton-workout-extract/peloton-csv-download.sh
```
It saves `<PELOTON_USERNAME>_workouts*.csv` to the CSV directory: the
environment variable `PELOTON_CSV_DIR`, default `~/.local/share/peloton-sync/csv`.
The sync reads the newest CSV from the same directory. Leave it at the default
unless the owner context says otherwise. Never point it at `~/Downloads`,
`~/Desktop` or `~/Documents`: macOS protects those per app, and a process
without permission hangs there with no error (the tools refuse them). If no
CSV lands within the timeout (default 120 seconds), the download exits 3 with
a message; report it, don't retry in a loop.

**2. Dry run.**
```bash
cd ~/Dev/sync-peloton-airtable && OPRUN ./peloton-sync.sh --dry-run
```
Read the JSON. `would_create` should be about the number of workouts since
the last sync, of every kind (rides, strength, stretching, yoga and so on),
not just rides; `would_skip_existing` is everything else. **If `would_create` is
more than a handful, stop and report the number.** Don't sync.

**3. Sync.**
```bash
cd ~/Dev/sync-peloton-airtable && OPRUN ./peloton-sync.sh
```
It uses the newest CSV, creates only missing workouts, fills in their Peloton
workout IDs, then runs the class matcher. A matcher failure doesn't undo the
import. Running the sync twice is harmless; the second run creates nothing.

The matcher also creates **class rows** in Peloton-Rides for new classes: when
an unlinked cycling workout with a Power Zone, Pro Cyclist or FTP title comes
from a class the table doesn't have, it looks the class up in the Peloton API,
adds the row (with `PowerZoneType` set by rule, or blank when Peloton has no
zone plan) and links the workout. It never changes an existing row. Report its
counts to the owner: `classes_created` (and the titles in
`classes_created_list`), `classes_resolve_failed`, and `classes_over_cap`.
If `classes_over_cap` is true, more than 25 classes looked new and none were
created: stop and tell the owner rather than raising the cap yourself.

**4. Task manager.** If a workout was recorded **today** and the owner context
says to, find the matching open to-do scheduled for today and complete it,
through the MCP server or, on the local machine, AppleScript. The owner
context says how to match and what to do when the task manager can't be
reached. A task-manager failure never blocks or undoes the sync.

Before treating a to-do as already done, check its status with a point
lookup. A Logbook item can carry a completion date and still be canceled,
not completed, so a completion date alone is not proof it was checked off.

**Report** in one or two lines, result first, for example:
> Synced. 1 new workout (`<date>`, `<class title>`, `<output>` kJ). Completed "`<task>`".

### 5.2 Class lookup ("what's the zone plan for this class?")

```bash
OPRUN ~/Dev/peloton-workout-extract/peloton-class-resolve.sh --class-id "<class id or URL>"
OPRUN ~/Dev/peloton-workout-extract/peloton-class-resolve.sh --workout-id "<workout id or URL>"
```

About one second each, and it works for classes the owner has never taken.
Report the title, instructor, length, and minutes per zone.

**Adding any other class to Peloton-Rides is a manual step.** The sync's
matcher creates rows only for Power Zone, Pro Cyclist and FTP classes behind
unlinked workouts (5.1 step 3). For any other class, add a row only when the
owner asks for it. Then POST one Peloton-Rides row through the Airtable REST API from the
resolve output (the title field is `RideTitle`, and `TimeInZone1-7_min` hold
seconds; check field names against the base's schema guide), run
`OPRUN ./peloton-match.sh --unlinked-only --recent 5`, and re-query to confirm
the workout is linked.

### 5.3 Workout IDs (backfills only; the sync does this itself)

```bash
OPRUN ~/Dev/peloton-workout-extract/peloton-workout-ids.sh --all --format csv --output-file /tmp/workout-ids.csv
```

### 5.4 Performance on one ride (slow; rarely needed)

Only when given a workout URL and asked for output, heart rate or cadence:
```bash
OPRUN ~/Dev/peloton-workout-extract/peloton-extract.sh "https://members.onepeloton.com/profile/workouts/<id>"
```

### 5.5 Matcher by hand (debugging, or when asked)

```bash
cd ~/Dev/sync-peloton-airtable
OPRUN ./peloton-match.sh --dry-run          # preview
OPRUN ./peloton-match.sh --unlinked-only    # link what's unlinked
```

It auto-links at a score of 80 or more, but not when the top two candidates
are within 5 points and the best is under 90.

### 5.6 Never without the owner's explicit go-ahead

- `./peloton-sync.sh --full` (rewrites every row; for repairs only).
- `Peloton_Dedup.py` without `--dry-run` (it deletes rows). Dry-run first,
  show what it would delete, then wait:
  ```bash
  cd ~/Dev/sync-peloton-airtable
  ( . ./peloton-sync.conf; OPRUN python3 Peloton_Dedup.py --base-id "$AIRTABLE_BASE_ID" --table-id "$PELOTON_TABLE_ID" --dry-run )
  ```
- Weight imports (`Weight_Airtable_Import.py`).

### 5.7 The single-writer rule

**Workout rows enter Airtable only through `./peloton-sync.sh`.** Never create
or edit Peloton rows through an Airtable MCP, the Airtable API, or a script of
your own. Two writers is how duplicates happened before. Reads are fine.

### 5.8 Scheduling planned rides (the Peloton schedule)

This writes to the owner's real Peloton schedule, not to Airtable. Schedule
only classes the owner asked for or approved in a plan, at the times agreed.

```bash
S=~/Dev/peloton-workout-extract/peloton-schedule.sh
OPRUN $S list                                   # next 14 days; --days N, --format jsonl
OPRUN $S add --class "<class id or URL>" --at "YYYY-MM-DD HH:MM" --dry-run
OPRUN $S add --class "<class id or URL>" --at "YYYY-MM-DD HH:MM"
OPRUN $S move --scheduled-id "<scheduled_id from list>" --at "YYYY-MM-DD HH:MM"
OPRUN $S remove --scheduled-id "<scheduled_id from list>"
```

- **Times are a wall clock in `--timezone`** (default `America/Los_Angeles`;
  check the owner context). A time with an offset (`2026-12-05T07:00-08:00`)
  is used as given. A date without a time, or seconds other than `:00`, is
  refused.
- **Two-week limit:** a start in the past or more than 14 days ahead is
  refused (exit 64). Peloton itself would accept both, so the tool checks.
- **`--dry-run` first whenever you are unsure.** It checks the class, the
  time, the window and the duplicate rule, sends nothing, and returns the
  class title and the local time. Show those to the owner when the plan did
  not already name that exact class and time.
- **Never retry an `add` without running `list` first.** After a timeout,
  exit 3 or exit 5, the change may have landed. A repeat `add` of the same
  class within its length is refused (exit 4) and returns the existing item,
  so it cannot double-book, but `list` tells you what is really there.
- **`move` returns a new `scheduled_id`.** The old one stops working; use
  the new one for any later move or remove.
- Every run prints one JSON object on stdout: `ok`, `action`, `dry_run`,
  `item` (or `items` for `list`) and `error` (`code`, `message`, or `null`).
  Read the exit code first:

| Exit | `error.code` | Meaning | What to do |
|---|---|---|---|
| 0 | none | Done and read back from the schedule (or the dry run passed) | Report the class, instructor and local time |
| 2 | `AUTH` | Credentials missing, or the Peloton session was rejected | Check you used `OPRUN`; if so, tell the owner |
| 3 | `API_ERROR`, `INTERNAL` or Peloton's own (e.g. `CLASS_NOT_FOUND`) | Peloton refused, or an HTTP or GraphQL error | `list` before any retry; report the message |
| 4 | `DUPLICATE` | That class is already scheduled at about that time | Nothing to do; the existing item is in `item` |
| 5 | `NOT_CONFIRMED` | Peloton accepted it but the schedule did not show it | `list`, then report what you see |
| 64 | `BAD_INPUT` | Bad class id, time, timezone, flag, or outside the window | Fix the input; a workout URL needs `peloton-class-resolve.sh --workout-id` first |

---

## 6. Answering questions from Airtable

Read with a short Python program so the token stays in the environment.
Example: the five most recent workouts.

```bash
cd ~/Dev/sync-peloton-airtable && OPRUN python3 - <<'EOF'
import json, os, urllib.parse, urllib.request
from peloton_config import load_config
cfg = load_config()
base, table = cfg["AIRTABLE_BASE_ID"], cfg["PELOTON_TABLE_ID"]
q = urllib.parse.urlencode({"pageSize": 5,
    "sort[0][field]": "Workout_timestamp", "sort[0][direction]": "desc",
    "fields[]": ["Workout_timestamp", "Title", "TotalOutput"]}, doseq=True)
req = urllib.request.Request(f"https://api.airtable.com/v0/{base}/{table}?{q}",
    headers={"Authorization": "Bearer " + os.environ["AIRTABLE_TOKEN"]})
for r in json.load(urllib.request.urlopen(req, timeout=30))["records"]:
    f = r["fields"]; print(f.get("Workout_timestamp"), "|", f.get("Title"), "|", f.get("TotalOutput"))
EOF
```

**Read the data correctly.** Each of these has produced a confident wrong
answer before:

- **Airtable lags reality.** Syncs are manual. An empty stretch means "nothing
  synced yet", not "no rides". Sync first; if you can't, say "nothing synced yet".
- **`Workout_timestamp` is text**, like `2026-10-05 17:06 (-07)`, so Airtable
  date filters don't work on it. Sort descending and page back, or compare
  the leading `YYYY-MM-DD`. Ignore `ClassTimestampDate`: that's when the
  *class* first aired, not when the owner rode it.
- **The time-zone label in `Workout_timestamp` is unreliable; trust the clock
  time.** Labels are mixed across the year (`-07`, `PST`, `-08`, `EST`), and a
  row exported again after a daylight-saving change can come back with a new
  label and the same clock time. Read the wall-clock time as the owner's local
  time and ignore the label. The sync still matches relabelled rows to their
  existing records, so this does not create duplicates.
- **`TimeInZone1_min` ... `TimeInZone7_min` are the class's planned zones**,
  copied from Peloton-Rides, not measured effort. The same class taken twice
  shows identical numbers. Call them "planned". `TotalOutput` (kJ) is the
  owner's own effort.
- **A row with 0 or blank `TotalOutput` within a minute or two of a real ride
  is usually a duplicate import.** Don't count it, and mention it. A 0 on its
  own isn't proof; some real rides import without output.
- **An aborted start is not a duplicate import.** A separate entry a few
  minutes before the real ride, with small but nonzero output and distance
  (for example 9 kJ and 0.4 mi, then the real ride four minutes later), is a
  ride the owner started and abandoned. The sync imports it as its own
  workout. Don't count it toward the week, and flag it to the owner rather
  than calling it a duplicate.
- **The data can't see context.** Illness, injury, travel or planned rest all
  look like missed training. Never call a week short without asking first.
  The owner context says how the training week is defined.

---

## 7. When something goes wrong

| What you see | What to do |
|---|---|
| `... not set. Run via: op run --environment ...` | You skipped `OPRUN`. Re-run wrapped |
| `op`: unknown flag `--environment` | You ran `op` directly, or the wrapper's CLI path is wrong. Use `OPRUN`; if it persists, tell the owner |
| `oprun: no keychain item ...` or `... not found in ~/.env` | The wrapper can't reach its token or Environment id (often a locked keychain after a reboot). Tell the owner; don't hunt for the token |
| `op`: "An unexpected error occurred" | Usually your service account can't read that Environment, or the id is wrong. Run checklist steps 3 and 4 and report. Don't retry in a loop |
| A secret shows MISSING in step 4 | The Environment lacks it. Tell the owner which name |
| Airtable 401/403 | The token was revoked or rotated. Ask the owner to update `AIRTABLE_TOKEN` **in the 1Password Environment** |
| Peloton login fails | Credentials in the Environment may be stale. Tell the owner. Don't retry repeatedly; that risks a lockout |
| `ModuleNotFoundError` (`requests`, `certifi`) | The `python3` first on your PATH is the wrong one. Fix the PATH |
| 1Password rate-limit error | Wait for the hourly window to reset. Check for a loop calling `OPRUN` per item |
| `would_create` unexpectedly large | Stop before syncing; report the number |
| `classes_over_cap` is true | More than 25 new classes at once; none were created. Report it; don't raise `--max-new-classes` |
| `classes_resolve_failed` above 0 | A class lookup failed (often a class Peloton deleted). Report the count; the rest of the sync is fine |
| Download exits 3: `no Peloton CSV landed in ... within Ns` | The download or file write stalled. Report it to the owner; don't loop. Don't move `PELOTON_CSV_DIR` into Downloads/Desktop/Documents |
| `PELOTON_CSV_DIR=... is inside ...` | The directory is refused (protected folder or git repo). Unset it to use the default, or ask the owner |
| Duplicate rows | Dedup dry-run, show the owner, wait for approval |

---

## 8. Never

- Read secrets from files, put them on a command line, or print them
- Dump your environment (`env`, `printenv`, `export -p`, `set`) unfiltered
- Source `bin/oprun`, or handle the service-account token yourself
- Run `op environment read`, `op signin`, or `op run --no-masking`
- Write workout rows any way except `./peloton-sync.sh`
- Schedule, move or remove a Peloton class the owner did not ask for or approve
- Retry a scheduling write without running `peloton-schedule.sh list` first
- Run `--full` or a real dedup without the owner's go-ahead
- Act outside the responsibilities in section 1
- Update your own runtime

---

## 9. Glossary

- **Power Zone (PZ):** Peloton's 7 effort zones, as percentages of functional
  threshold power. PZ Endurance rides stay in zones 2 and 3.
- **Class vs workout:** a *class* is the Peloton video; a *workout* is one
  time the owner rode it. One class can have many workouts.
- **1Password Environment:** a named set of environment variables stored in
  1Password, injected with `op run --environment`.
- **Service account:** a 1Password robot user with fixed, minimal access,
  authenticated by `OP_SERVICE_ACCOUNT_TOKEN`.
- **MCP:** Model Context Protocol, how agents reach tools like a task manager.

## 10. References

- This repo: `README.md`, `USAGE.md`, `CLAUDE.md`, `peloton-sync.conf`
- `rickarm/peloton-workout-extract`: `README.md`, `CLAUDE.md`
- 1Password: <https://www.1password.dev/service-accounts>,
  <https://www.1password.dev/environments/read-environment-variables>
