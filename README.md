# Quality Lab

A pytest suite that plays my game, SpireScape, over the network, plus evals for an AI email classifier, and the page that reports on both.

The game's public demo has been offline since 14 December 2026, and the report page that sat beside it went with it. The suite still runs against a local server, and `uv run ql build` makes the page from the records in `history/`.

## What's here

SpireScape is a multiplayer card battler I'm building: a C# server that owns every rule, and a Unity WebGL client that only sends intents and draws what comes back. This suite never imports the server. It speaks the same binary protocol the browser does, from Python, so it tests what a player can actually reach.

It's built for two targets:

- **local**: a server built from the private SpireScape repo, one per pytest-xdist worker, on a 20 ms tick with a fixed seed. Everything but the browser tests runs here, including hostile input that wouldn't be fair on a public server.
- **live**, until the demo went offline: the public demo at its real 600 ms tick, shared with whoever else was playing. CI played it on every push and every night. Fights share one worker because the map has two rats, and the helpers retry when someone else gets to a rock first. A connect the demo never answers (BUG-008) is tried once more, and counted.

Each test carries a layer and an area:

| Layer | What it means here |
|---|---|
| unit | The lab's own code: the protocol codec, the run recorder, the analytics, the AI guardrails, the eval scoring |
| contract | What the server promises every client: message order, shapes and sizes, strict decoding of every frame |
| integration | One feature through a real server: login, movement, gathering, crafting, combat, chat |
| e2e | The whole tutorial, from Old Bram to the boat |
| property | Hypothesis: generated messages, clicks and garbage bytes |
| robustness | Malformed frames, oversized frames, floods, lies about lengths |
| data | Invariants over the content catalog every client receives |
| perf | Tick cadence, round trips and login time, recorded as metrics |
| ui | The WebGL client in a real browser (Playwright), on the live demo only |

## Bugs it found

Nine, all real, one of them fixed since (BUG-006, the server's half of the close handshake, fixed on 2026-11-09 along with its newly found twin). Six are pinned by `xfail(strict=True)` tests carrying the bug's id: a fix makes the test pass, which fails the run until the marker comes off, so nothing gets fixed or broken quietly. Two showed up only on the demo, and only some of the time (WebSocket upgrades it never answered, goodbyes it rarely closed properly), so a test measures each of them every run and the page says whether the latest live run saw it. The write-ups are in [`findings.json`](findings.json). The worst: losing a starter tool can leave the tutorial impossible to finish.

## The AI parts

- **Review** (`qualitylab/analyst.py`): after the runs, Claude reads the run records and the test code, then writes an overview and suggestions. A script checks every test it names and every number it quotes against the records before anything is published, and strikes what doesn't match. The guardrails have their own unit tests.
- **Suggestions** (`suggestions.json`): Claude proposes, I decide. Each one stays on the page with its status and my reason.
- **Evals** (`qualitylab/evals/email_triage.py`): my email dashboard sorts mail with Claude Haiku and puts interview times in a calendar. The eval runs its real classifier over a made-up, labelled inbox at each length of email body it might be cut to, and sorts every miss into a prompt gap, a rubric gap or a product issue. Each length also records its token cost per mail and whether the certainty the model puts on each date matches how often those dates are right. The classifier is being ported from Python to TypeScript, so there's an eval for each (`--judge`), and one record can be set beside another to see whether the two score the same within the noise between repeats.

I built this with Claude Code: it drafted the tests and the tooling. Right now it runs with no human review, as an experiment. Claude drafts the tests and reviews every run, a script checks each claim the review makes, and the page counts how many tests I've reviewed myself (`review.json` records which), so you can see exactly where that stands.

## Running it

```sh
uv sync
npm ci                                               # esbuild and TypeScript 7, for the report page's script
uv run pytest tests/unit                             # no server needed
SPIRESCAPE_REPO=<checkout> uv run pytest tests -n 4  # local: needs the private server source

uv run ql run                    # a recorded local run, into history/runs/
uv run ql analyse                # the AI review (needs Oh My Pi's omp, signed in; QL_OMP names it when the omp on PATH is a shell script)
uv run ql eval email             # the evals (needs the private classifier: EMAIL_DASHBOARD_DIR; --judge typescript needs Bun too)
uv run ql build                  # the report page, into build/
```

[`docs/TOUR.md`](docs/TOUR.md) walks through where each pytest technique is used and why.
