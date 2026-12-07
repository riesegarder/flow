# flow

Parallel agent sessions for Rojo projects, each with its own Roblox Studio scratch place. No AI, no tokens, no console windows. Windows only for now.

One session = one worktree = one scratch place. Each scratch place is a slot with its own port and its own
stage worktree (`.claude/worktrees/flow-<slot>`) that Rojo serves. A session claims a free slot and pushes
its own worktree onto that slot's stage, so Studio never has to reconnect between sessions.

## Install

Through [rokit](https://github.com/rojo-rbx/rokit), pinned per project like every other tool:

```toml
# rokit.toml
[tools]
flow = "riesegarder/flow@1.5.0"
```

`rokit install`, then `flow --version`. To update a project, bump the version and `rokit install` again.

Windows builds run everything; Linux and macOS builds run `flow check` and project commands (the server commands are Windows only).

Needs `git`, `rojo` and [rojo-flow](https://github.com/riesegarder/rojo-flow) on PATH; `wally`, `wally-package-types`, `blink`, `stylua` and `luau-lsp` are used when the project has them. rojo-flow is pinned once per machine, not per project, so teammates who don't use flow never see it:

```
rokit add --global riesegarder/rojo-flow
rokit trust riesegarder/rojo-flow
```

`FLOW_ROJO_FLOW=<path>` uses another rojo-flow binary (a local build, for example).

## Project settings: `flow.json`

Optional, in the project root. Everything has a default; give only what differs.

```json
{
  "stamp": {
    "file": "src/Modules/Shared/FlowStamp.txt",
    "instance": "ReplicatedStorage.Source.Modules.SharedModules.FlowStamp"
  },
  "generated": ["Packages/", "ServerPackages/", "sourcemap.json", "BlinkClient.luau", "BlinkServer.luau"],
  "slots": {
    "s1": { "placeId": 132127026711314, "label": "scratch 1" },
    "s2": { "placeId": 78112935310712, "label": "scratch 2" },
    "pc": { "placeId": 81087880746986, "hosts": ["DESKTOP-F6CQCB9"] }
  },
  "studio": { "quality": 1, "captureQuality": 21 },
  "builtin": { "output": "error", "unused": "error", "const": "warn", "server-only": "warn" },
  "ignore": [".lune/**", "tests/**"],
  "reservedPorts": [37870],
  "rules": [
    {
      "id": "no-global-wait",
      "severity": "error",
      "pattern": "(?<![\w.])wait\(",
      "message": "use task.wait",
      "paths": ["src/**/*.luau"]
    }
  ]
}
```

- `slots`: the scratch places, written by `flow slot` (commit it: a new device gets every slot without typing place ids again). Order matters: ports count up from the main place port in this order. `hosts` limits a slot to those machines (`flow slot <name> <placeId> --here`). Ports are per machine and never stored here.
- `studio.quality`: the render quality (1-21) every Studio job sets before it runs (default 1: least RAM and GPU while tests run). `studio.captureQuality`: the level `flow shot` and `flow clip` set for the capture (default 21, the highest); the resting level is set again after the capture, also when it fails or times out. A slot's own `"quality"` / `"captureQuality"` in `slots` win over these; `null` leaves Studio's level alone (a `--quality` job then puts back what was there). flow sets both `settings().Rendering.QualityLevel` and `EditQualityLevel`, one setting for the whole Studio (Edit and play). A job killed mid-way leaves its level until the slot's next job. At 21 a clip records fewer frames per second on a busy machine.
- `stamp.file` is where `flow push` writes the stamp (git-excluded); `stamp.instance` is where it shows up in the game once Rojo syncs it (a StringValue). `stamp.hint`: extra lines printed after a push, `{stamp}` is replaced by the new stamp (e.g. how to start the project's test harness).
- `generated`: paths `flow check` refuses edits to.
- `builtin`: the built-in Luau checks, each `"error"`, `"warn"` or `"off"`. `output` = print/warn without a `prefixedlogger`, `unused` = locals never used, `const` = `local` never reassigned, `server-only` = server APIs in `/Shared/` without an `IsServer` guard.
- `ignore`: globs the built-in checks and the type check skip (default `.lune/**`: Lune scripts aren't Roblox code). Project rules and StyLua still run on them.
- `devtest.timeout`: seconds a DevTest run may go without progress (default 300). `land.checks`: commands `flow land` runs on the rebased worktree, e.g. `["lune run check", "flow check --base main"]`.
- `reservedPorts`: ports the project's other tools listen on (a test listener, say); no slot ever gets one, and `flow status` warns when a slot has one (`flow ports` moves it).
- `rules`: the project's own non-negotiables, regex on added lines. Line rule: `id, severity (error|warn|off), pattern, message, paths?, except?, unless?, unlessPrev?` (`unless` skips the line when it matches, `unlessPrev` when the line before it matches). `multiline: true` runs `pattern` over the whole file and flags a match within 2 lines of an added line. File rule: `mustMatch` instead of `pattern` (the whole file must match when it changed). `paths`/`except` are globs, `**` crosses folders.
- `checks`: the project's own check scripts for what a regex can't do, `[{ "id": "movesets", "run": ["lune", "run", "tools/checks/movesets", "--"] }]`. flow appends the path of a JSON file `{ base, files: { path: [added line numbers] } }`; the script prints findings as `ERROR path:line [rule] message` or `WARN ...` and exits 0, or 1 when it found errors.
- `commands`: project commands that show up as `flow <name>`: `{ "overrides": { "run": ["lune", "run", "tools/x", "--"], "defaultArgs": ["--clip"], "help": "..." } }`. Arguments are passed through; `defaultArgs` are added when no positional argument is given.
- A project without `flow.json` but with `flow.rules.json` is read the same way.

## Commands

Slot names are plain arguments everywhere (`flow up s2`, `flow restart s1 s2`); `--slot s2` still works.

```
flow slot                              list this machine's slots and ports
flow slot <name> <placeId> [--label "scratch 3"] [--port N] [--here]
                                       (placeId may be a pasted roblox.com/games/<id>/... link)
                                       add/update a slot in flow.json, add the place to default.project.json
                                       servePlaceIds, then serve and open it (like `flow up <name>`). --no-up: don't
                                       serve, --no-open: serve but don't open it in Studio,
                                       --no-add: don't touch servePlaceIds, --here: only this machine uses it,
                                       --port: this machine's port for it. A running slot whose port and place
                                       didn't change keeps running.
flow slot <name> --remove              stop its server and remove the slot
flow ports [--dry-run]                 renumber the slot ports from the main place port (main+1, main+2, ... in
                                       slot order, skipping ports other projects or programs use); running servers
                                       move to their new port and the toast lists the new ports
flow open [slot ...] [--all] [--force] open the slots' places in Studio (a new device: `flow open --all`); places a
                                       Studio already has open are skipped; served ones sync by themselves once loaded.
                                       Asks Roblox for each place's experience id once (cached in ~/.flow/universes.json)
flow pin [version]                     pin this project's rokit.toml to the latest flow release (or that version), then
                                       `rokit install`; commit rokit.toml. flow says once a day when a newer release is
                                       out (FLOW_NO_UPDATE_CHECK=1 turns that off)
flow register                          reserve the main place port (servePort in default.project.json)
flow up [slot ...] [--all] [--no-open] [--quiet]
                                       fetch origin and warn if local main is behind origin/main (pull first), then
                                       serve each slot's stage: setup (below), blink network.blink, rojo-flow serve, then
                                       "setup ok, port N". Studio syncs each slot by itself once its place is open: up
                                       waits a few seconds for places that already are, then opens the others in Studio
                                       (like `flow open`; --no-open skips that).
                                       No slot: the default one. --tree <name> serves a worktree instead of the stage
                                       (push then refuses).
flow doctor [slot]                     (sessions) claim a free slot (connected Studios first) + preflight + setup of the
                                       session worktree; rebases the session branch onto local main when it's behind
                                       (the app branches new worktrees from origin/main, so unpushed main commits would
                                       be missing) and prints each commit's old -> new hash. Finds the slot's Studio
                                       through the Studio MCP and prints its studio_id; notes when the rojo-flow plugin
                                       isn't installed yet
flow push                              (sessions) mirror this worktree, HEAD + uncommitted edits, onto its slot's stage + stamp,
                                       then read the stamp back from Studio (below); rebases onto local main first, refuses
                                       if that conflicts (never stages old code); regenerates the Blink networking files on
                                       the stage (blink network.blink). Restarts the slot's Rojo on the same port when
                                       Rojo died during the push, when default.project.json changed (Rojo doesn't apply
                                       Workspace/Lighting properties to a connected place) or when wally.toml/lock changed
                                       (reinstalls the stage's packages first), but only when nobody is connected or the
                                       plugin reconnects by itself; otherwise a package change refuses (`flow up s`) and a
                                       project change warns.
flow luau <file | -e code> [--dm Edit|Server|Client] [--play] [--plugin] [--timeout 120] [--quality 1-21] [--slot s] [--no-wait] [--json]
                                       (sessions) run Luau in a slot's Studio with this worktree's code and print what it
                                       returns (tables as JSON). Takes any free connected slot for this one job and gives it
                                       back; queues when none is free (--no-wait: exit 3). Pushes first unless the stage
                                       already has this exact code (a commit, or the same uncommitted edits as its last push). --play starts play first and stops it after. In play
                                       the code runs as a script of the game (a Script in ServerScriptService, a LocalScript
                                       in the player's PlayerScripts), so `require` gives the running game's modules with
                                       their live state; --plugin runs it as Studio's command bar does (its own fresh module
                                       copies, plugin APIs). Edit runs as a plugin. --quality: Studio's render quality for
                                       this job only (default flow.json studio.quality, 1). Exit 1 the code failed, 3 no slot,
                                       Studio busy or timed out, 4 no Studio reachable, 5 stale stamp
flow test <target ...> [--repeat N] [--keep-play] [--timeout 300] [--no-retry] [--shards N] [--quality 1-21] [--slot s] [--no-wait] [--json]
                                       (sessions) run DevTest specs (`Spec`, `"Spec.case name"` or `all`) in a slot's Studio
                                       with this worktree's code: takes a slot and pushes like `flow luau`, plays, runs, prints
                                       the failures and the console's errors and warnings outside [DevTest], stops play.
                                       --repeat runs the targets N times in one play and counts each case's passes;
                                       --keep-play leaves play on and holds the slot. --timeout: seconds without progress.
                                       Cases in docs/devtest-quarantine.json ({"Spec.case": {owner, date, reason}}) are
                                       reported apart and don't fail the run. Without --repeat, up to 3 failed cases run
                                       once more: one that passes then is reported FLAKY, apart from passes and failures,
                                       and doesn't fail the run (--no-retry: no second run). Everything goes to
                                       `.git/flow/results/<job>.json`. --shards N splits the targets (`all`: every spec) into
                                       N parallel jobs, each on its own slot, by how long each spec took last time, and
                                       joins their results. The last lines before the totals say why each case
                                       failed (its first error line). Exit 1 a case failed (or the game didn't start), the
                                       others as `flow luau`
flow shot <name> [--setup f] [--yaw deg] [--pitch deg] [--seconds N] [--quality 1-21]
flow clip <name> [--setup f] [--yaw deg] [--pitch deg] [--with Spec.case] [--seconds 10] [--quality 1-21]
                                       (sessions) play with this worktree's code, run the setup on the Client (camera,
                                       overlay), save a screenshot (.jpg) or a video (.mp4; while a DevTest target runs, or
                                       for some seconds) in `clips/` next to the main checkout, print the path.
                                       --yaw/--pitch then fix the camera there (Scriptable; negative pitch looks down, -45
                                       for something at the feet); a game with its own first-person camera does better
                                       with its own probe in --setup. A clip holds its slot flow.json clip.maxMinutes (10)
                                       at most: longer is refused, and a --with target still running then fails the clip.
                                       Captures run at flow.json studio.captureQuality (21) and set studio.quality (1) again
                                       after, whatever ends them; --quality picks the capture's level
flow console [slot] [--errors] [--json]
                                       errors and warnings of a slot that is in play; takes no slot (a job's own play has
                                       every line in its output log, below)
flow land [--spec S ...] [--no-studio] [--cancel]
                                       (sessions) land this branch on main. First, before the queue: local main to origin/main,
                                       rebase (Blink output made again, never merged; the sourcemap made again when files came
                                       or went), flow.json land.checks. Then its turn, one landing at a time (while it waits, a
                                       move of main that conflicts with it takes it out of the queue): rebase again if main
                                       moved, the lane's DevTest specs (skipped when they passed on exactly this tree in the
                                       last 6 h; Studio lost mid-run: once more on another slot), fast-forward main, push. A
                                       landing doesn't end a lane. Exit 1 a check or spec failed, 2 conflicts, uncommitted
                                       files or a git error, named as such (nothing changed). --cancel takes this worktree's
                                       waiting landing out. A worktree without sourcemap.json gets setup
                                       before the checks; no land.checks at all is warned about. --no-studio (the user said
                                       to be fast) skips the specs, and main owes them: `flow board`, `flow status` and
                                       `flow health` list "landed without Studio specs ...: owes `flow test X`" until a
                                       `flow test` of them (`all` for a landing that named none) passes at or after it
flow health [--watch] [--shards N]     DevTest `all` on main in its own worktree; remembers what is newly failing and since
                                       which commit. --watch: after every landing, returns when something new fails. When
                                       main moved only in files Studio never sees (flow.json health.ignore, default
                                       docs/** and **/*.md), the last result stands and nothing runs
flow landings [show | hold [--except lane ...] | resume | next <lane> | cancel <lane>]
                                       the landing queue, for the coordinator: hold it (the one landing finishes), put a
                                       lane first, take one out
flow run check <file>                  the plan against this machine: lanes per slot (maxActiveLanes, default 2 per slot),
                                       waves of `after` gates, lanes that edit the same files, accept items without a case
                                       or doc
flow run start <file> | list | close <run>
flow run export <run> <folder> / flow run import <folder>
                                       moving machines: export writes the run's plan, state, journals and queued posts into
                                       a folder that travels (the memory repo); import on the other machine joins the
                                       journals and takes each lane's newer state. Worktrees and branches stay where they
                                       were made
flow lane start <run> <lane> | note "..." | report ok|needs_human|failed --summary "..." [--test "..."]
          | stop | block | retry | show | allow-land
flow gate [--wait] [--land]            parallel runs (below)
flow post "..." [--file f ...]         (lanes, builders) queue a post for the coordinator, from your own worktree (a lane's
                                       goes into its run, anyone else's into the queue outside runs): they never post to
                                       Discord themselves
flow posts [show | sent <id ...>] [--run r] [--wait [--timeout 30]] [--json]
                                       (the coordinator) what lanes and builders queued, each with its files; post them with
                                       `ctx post`, then mark them sent. --wait (a background command) returns once one is
                                       queued
flow board [--wait-event [--lanes]] [--json], flow why [run lane], flow report <run> [--out f]
                                       (board: each lane's last `flow lane note`, each slot's job and how long it's run,
                                       lanes ready to start, posts queued, free RAM; --wait-event wakes on a new post too;
                                       --lanes: slot flaps under 10 min wake nobody)
flow test --new-vs-base [Spec ...]     the cases this branch added, run on its merge base with its spec files: each must
                                       fail there, a case that passes is VACUOUS (it doesn't test the branch's code)
flow hook stop                         Claude Code's Stop hook (JSON on stdin): a lane session that ends its turn with the
                                       lane unfinished is sent back with what is left; 3 times with nothing done and the lane
                                       is blocked as stuck. Silent for every session that isn't on a lane
flow hook post-guard                   Claude Code's PreToolUse hook (Bash and PowerShell): refuses `ctx post` to a subagent
                                       or in a lane's worktree, and says to queue it with `flow post`: only the coordinator
                                       posts
flow resume [--run r] [--show]         after a restart of the PC, the app or a session: removes locks a crash left, brings
                                       slots back (when allowed), prints the lane's card, or where every lane is and what next.
                                       --show only prints: it changes nothing
flow allow up --said "..." [--max N] [--hours 12] [--slots s ...] | --off
                                       the user's words that sessions may bring slots up; without them only the user does.
                                       --max defaults to the number of --slots named (at least 2). `flow allow` shows the
                                       grant. A refusal names slots up without a Studio and the --max that would fit
flow studio check [slot] [--json]      which slots' Studios flow can reach, their mode and the exe it uses; reads only,
                                       exit 4 when none (or that slot) is reachable. A slot whose server has had no Studio
                                       for 5 minutes says so, with `flow open <slot>` (opens the place, keeps the server);
                                       status, board, `flow wait` (exits 3 then) and agents' `flow up` say the same
flow verify [slot] [--timeout 20]      (sessions) read the last push's stamp back from Studio: exit 0 synced, 5 Studio has
                                       another stamp (Rojo isn't syncing), 6 flow couldn't read it
flow release [slot]                    (sessions) end this worktree's hold (it ends by itself after 30 min without a push or
                                       job; a running job keeps the slot until it's done); naming a slot frees any slot (yours only)
flow release --stale [--older-than 2]  free every slot whose session saw no push for 2 hours or whose worktree is gone
flow down [slot ... | all]             stop those slots' rojo servers and close their places in Studio (like the window's
                                       X: unsaved work still asks first); `down all` (or --all) does every one
flow down ... --no-close               stop the servers, keep the places open in Studio
flow down --port N                     stop whatever rojo listens on port N (a stale server `flow status` warns about)
flow restart [slot ...] [--all]        restart the running servers (or the named ones) on their current stage;
                                       up, restart and update all regenerate Blink before serving
flow update [--all]                    fast-forward local main to origin/main, then restart the running servers;
                                       stops nothing if main can't fast-forward (diverged, dirty, off main)
                                       (up, down, restart, update, slot, ports, register, open, pin are yours only: they refuse
                                       inside agent shells; up and open work there under `flow allow up`)
flow prune [--yes] [--branches] [--dirty] [--keep n ...] [--older-than 3]
                                       list stale worktrees (dry run), --yes removes them (yours only).
                                       Never loses work: served + recently active ones are kept, dirty ones are
                                       kept unless --dirty, commits not in main stay on their branch (detached ones
                                       get a flow-archive/<name> branch). --branches also deletes fully-merged branches.
flow where [--json]                    this worktree's slot, place id, port, stage, Studio connected, studio_id
flow status [--json]                   every slot: server, Studio connected (heuristic), which session holds it and how
                                       long ago it pushed, the running job and the queue, the crash lines of the Rojo log when a server died, plugin warnings.
                                       status, where, doctor, wait and push first adopt servers flow lost track of
                                       (a rojo it started, on a port no slot has): the slot's port is moved to it, no restart
flow wait [slot] [--timeout 600]       block until a Studio connects, then check it has the last stamp; exit 3 on timeout,
                                       5 when Studio has another stamp (use as a background command)
flow log [slot] [-n 40] [-f]           the slot's Rojo log (this worktree's slot, else the default); -f follows it
flow port [slot | main]                print the slot's port (or the main place's), for scripts
flow stamp                             write a fresh stamp (flow.json stamp.file, git-excluded) and check Studio has it
flow check [files] [--base REF]        setup, then stylua --check (respecting .styluaignore), built-in checks, project rules
                                       and luau-lsp type check of added lines; exit 1 on errors (type errors on added lines
                                       are errors, lints are warnings). Blink output is regenerated first and never flagged.
```

A server is "running" when a rojo listens on its slot's port, whatever pid was recorded. Slot leases are taken under a lock, so sessions starting at the same moment never get the same slot. `doctor` and `push` take a hold (for a session's interactive work); jobs like `flow luau` take a slot for as long as they run, and a job whose process died holds nothing. Waiting jobs are served in order of arrival.

**Reaching Studio.** flow tries the last `StudioMCP.exe` that worked, the running Studio's own, then every other installed one. A call that hangs or loses its reply ("Target is not reachable") gets a fresh exe; reads are repeated once, writes only after flow looked and saw they didn't happen. Luau jobs leave their result in a StringValue in TestService, so a lost reply never runs code twice. A busy Studio is waited for. Play left by a job that died is stopped; play flow didn't start is never touched. What flow worked around is in `.git/flow/studio.log`.

A slot no job gets into is left alone for 1, 2, 5, then 10 minutes and the job goes to another one. When nothing works for 5 minutes the user gets one notification, and one when a job gets through again; a job gives up after 15.

**Bringing slots up.** Only the user runs `flow up`, unless they told a session otherwise and it recorded their words with `flow allow up`. Then sessions may bring up at most `--max` slots at once, never one that runs or is in use, and jobs and `flow resume` bring back the slots that went down (a restart of the PC, a crash of Studio), each at most 3 times an hour. A place is opened only when flow can see that no Studio has it. `flow down` stays the user's.

## Runs

A run is a set of lanes, one session and worktree each. Its file:

```json
{
  "run": "p05",
  "plan": "docs/plans/p05.md",
  "decisions": "docs/decisions/p05/",
  "lanes": {
    "keeper": { "keepOpen": true, "brief": "docs/plans/p05/keeper.md" },
    "guns": { "brief": "docs/plans/p05/guns.md", "specs": ["Gun"], "accept": ["three zombies in a line take falling damage"] },
    "boss": { "after": ["guns"], "specs": ["Boss"] },
    "review": { "after": ["*"], "orAt": "05:30", "orQuiet": "2h" }
  }
}
```

- `after`: the lane starts only when these reported ok or stopped (`"*"`: every lane that ends; `orAt` and `orQuiet` open it anyway). `landAfter`: it may code but lands after them. `specs` run again when it lands. `files`: what it edits (paths, globs), for `flow run check`. `brief`, `tasks`, `notes` are shown to its session. `keepOpen`: a lane that never ends (a main keeper). `limits`: `redTests` (4 red runs of its own specs in a row that fail the same cases after a code change each: a run on code already counted adds nothing, a change in what fails starts the count again at 1, a green run ends it), `landFails` (3), `conflicts` (3, only ones present when a landing starts), `stopBlocks` (3). `stuckAfter` (45 minutes). `maxHours`: a time budget (off by default). `maxActiveLanes` (the run): lanes that may work at once.
- `accept`: each item is `{"text", "case": "Spec.case name"}` (DevTest), `{"text", "case": "lune:<test file stem>.<test name>"}` (flow.json `tests.luneRun`) `{"text", "doc": "docs/x/baseline.md"}` (done when the branch has the file committed) or `{"text", "human": true}`; a plain string is an item no case proves. `flow lane report ok` refuses while an item's case didn't pass since the lane's last code change (5/5 for a case the branch added), or a case the branch added wasn't run on base (`flow test --new-vs-base`) or is VACUOUS. `--unmapped`, `--vacuous-ok` and `--unchecked "<why>"` report anyway, with the reason in the run report.
- `discord` (the run): `{"thread", "hours"}`: `flow run start` runs `ctx post --on` into that thread, `flow run close` turns it off.
- `checks` (of the run): commands every `flow land` of its lanes runs, with the ones of `flow.json`.
- `flow lane start` in a worktree with no commits of its own and nothing uncommitted moves it up to main first: an agent's worktree is cut from whatever base its harness had.
- Posts: lanes never post. `flow post` queues one in `.git/flow/runs/<run>/posts/`, `flow board --wait-event` wakes the coordinator, which posts it with `ctx post` and runs `flow posts sent <id>`. `flow hook post-guard` (PreToolUse) refuses `ctx post` to subagents and lane worktrees.
- `flow run start <file>` copies it to `.git/flow/runs/<run>/`, next to `state.json` and one journal per lane. Nothing is kept in a session: any session can be lost and another goes on with `flow resume`.
- A lane is `planned`, `coding` (shown as `gated`, `testing` or `landing` while that command runs), `blocked` (with a reason and what it needs), `landed` or `stopped`. flow refuses any other move. `flow lane report ok` ends it (a lane lands as often as it needs before that, and a follow-up after), `flow lane retry` opens it again. `flow lane allow-land` (the coordinator) lets a lane land before its gates.
- `flow report <run>` is the morning report: a table of lanes, one Test in Studio list (accept items for a human and each report's `--test`), what needs a person (blocked lanes, proof gaps and their reasons, weakened tests in landed ranges, specs owed), main's health, then each lane: landings, accept items with their cases, new cases on base, its decisions file and its journal.
- Past a limit a lane is blocked: it can still test, but lands only after `flow lane retry`.
- Journal lines carry the machine. A quiet lane last seen on another machine, or whose commits are all on main under other hashes (rebased and landed elsewhere), isn't STUCK: the board says which. "Commits not on main" counts by content (`git cherry`), and the board and report say how many commits main health is behind.
- `flow gate --wait` (a lane) and `flow board --wait-event` (the coordinator) are background commands: the app wakes the session when they return.

**rojo-flow.** Slots are served by [rojo-flow](https://github.com/riesegarder/rojo-flow), not stock Rojo: its own server plus a Studio plugin without UI (`RojoFlowPlugin.rbxm`, next to the stock `RojoManagedPlugin.rbxm`). flow installs the plugin itself whenever it's missing or another rojo-flow version installed it; open Studios load it without a restart. flow lists every served slot's place and port in `~/.flow/places.json`; rojo-flow servers serve that file on `127.0.0.1:34870` (slots never get that port), and the plugin in each Studio looks its place up there every 3 s. A listed place syncs by itself, with no Connect and no confirmation; any other place is left alone. When its server dies the plugin keeps retrying, so restarting a slot Studio was connected to (`restart`, `update`, `up`, `slot`, or push restarting a crashed server) toasts "reconnecting", waits, and toasts "reconnected". `flow ports` needs nothing in Studio either: the plugin looks the new port up. rojo-flow servers refuse the stock Rojo plugin, so a slot is never synced twice. `FLOW_ROJO_RECONNECT=1`/`0` overrides the plugin detection.

**Stamp check.** flow talks to Roblox's own `StudioMCP.exe` (the server behind the roblox-studio MCP; see Reaching Studio; `FLOW_STUDIO_MCP` overrides which exes it tries, separated by `;`). After a push it finds the Studio that has the slot's place open and reads `stamp.instance` in its Edit datamodel, read-only, until it equals the new stamp (20 s at most). Synced: it prints `Studio synced` and the studio_id to use. Another value: exit 5, test nothing. When it can't ask (Studio closed, its MCP server off), it prints the Luau to check by hand as before. Studio not connected: it says so; `flow wait` checks the stamp once Studio is back.

**State.** Slots are in `flow.json` (shared). This machine's ports, leases, running servers and Rojo logs are in the repo's git folder, `.git/flow/` (per machine, per project, never committed; `FLOW_STATE_DIR` overrides it). Which ports each project uses is recorded machine-wide in `~/.flow/ports.json`, and which place each served slot syncs in `~/.flow/places.json` (for rojo-flow). Nothing is kept in `%LOCALAPPDATA%` any more: the Claude desktop app is a packaged app, and Windows gives everything it starts a private copy of `%LOCALAPPDATA%`, so flow in a session and flow in a normal terminal saw two different state files. The first 1.2 run takes over a project's 1.1 state from `%LOCALAPPDATA%\flow\<project>`, and the first user command after that saves its slots in `flow.json`.

**Setup** (up, doctor, check; never under a running rojo) runs the real installs in that worktree, never links to another checkout: `rokit install`, `wally install` (only when `wally.toml`/`wally.lock` changed since the last install; the hash lives in the worktree's git dir as `flow-wally`), `rojo sourcemap` (every time), then `wally-package-types` after an install. Old `Packages`/`ServerPackages` junctions are removed first.

**Type check** uses luau-lsp with Roblox definitions from `FLOW_LUAU_DEFS`, else `.luau/globalTypes.d.luau` in the main checkout (a project setup script can download it), else the newest `globalTypes*.d.luau` the VS Code/Cursor luau-lsp extension keeps up to date. Only diagnostics on added lines count; the existing code has plenty elsewhere. If no definitions are found, or they don't parse, check says "type check skipped" and why.

`check` does not cover behavior, feel or VFX. Test files (flow.json `tests`: DevTest specs and Lune specs) get the `tests-weakened` check (built in, warn by default): an assertion removed, a case removed or renamed, numbers changed in an assertion. A project rule with `"on": "removed"` checks the lines a change takes out instead of the ones it adds.

**Ports.** The main place syncs on `servePort` in `default.project.json`; a new slot gets main + its position in `flow.json` (or the next free port), never one another project on the machine uses. `flow ports` renumbers every slot that way again, e.g. after `servePort` changed. `flow register` keeps `servePort` if no one else uses it, otherwise moves it. `flow slot --port` refuses a port that is taken, `flow up` refuses a slot on the main place's port, and `flow status` warns about a clash.

**Output files.** `luau`, `test`, `clip`, `shot`, `land`, `check`, `health`, `push`, `doctor`, `gate`, `verify`, `report`, `run`, `lane`, `board` and `resume` also write everything they print to `.git/flow/out/<time>-<cmd>-<pid>.txt` (no colors, no spinner; a land check's whole output, where the terminal shows its end) and print `full output: <path>` first and last, so a terminal or an agent's tool that keeps only the last lines loses nothing. The last 200 are kept.

**Play log.** Every play a job starts (or finds on) gets an output tap in its Server and Client: a MessageOut connection that keeps every line, Studio's history before it included, until flow takes them every 2 seconds and once more before play stops. They go to `.git/flow/logs/<job>.log` (time, datamodel, kind, text; the last 100 are kept), which the job names when play starts (`output log: <path>`) and at its end, also in `--json` as `log`. The console flow test shows comes from it: errors and warnings in the order they first came, so the one error that starts a flood of another is never lost.

**Output.** Colored results, a braille spinner with a description for every slow step (installs, Blink, type check, waiting for Rojo or Studio, syncing a push), and plain text when piped. `NO_COLOR=1` turns colors off, `FLOW_NO_SPINNER=1` the spinner, `FLOW_FORCE_COLOR=1` / `FLOW_FORCE_SPINNER=1` force them on. Colors and labels live in `flowui.py`.

## Tests

```
python -m venv build/venv
build/venv/Scripts/python -m pip install pytest pytest-xdist
build/venv/Scripts/python -m pytest -q -n 4 tests
```

They run flow's real commands in throwaway repos with a fake `StudioMCP.exe` (`tests/fake_mcp.py`) and no Rojo server: no Studio, no toasts. `git config core.hooksPath .githooks` runs them before every push; the release workflow runs them before building.

## Releasing

Bump `VERSION` in `flow/flow.py`, commit, then tag and push:

```
git tag v1.2.0
git push origin main v1.2.0
```

The release workflow builds `flow.exe` with PyInstaller and attaches `flow-<version>-<windows|linux|macos>-<arch>.zip` for each platform; rokit picks the right one. Local build: `python -m pip install pyinstaller` then `python build.py` (writes `dist/flow.exe`).
