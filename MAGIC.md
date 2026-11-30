# Zoid — Magic's harness

**Magic** = the pilot (the model). **Zoid** = the harness/frame it runs in:
memory, tools, the skill system, the improvement loop. **Organoid** = the four
core self-healing functions (persistent DNA, regenerative engine, multi-mind
fusion, resource governor). Think Zoid — Zoid is the body and hardpoints,
Magic is the pilot, skills/tools are the loadout.

Status: **live** — Magic runs on Zoid (the old consult/council/specialists
machinery is deleted, `magic.service` is live). This file is the spec; the
sections below are the current state, not a plan.

> **Current state (2026-11-30) — Dell G5 5000 (31 GiB box).** i3-10100 (4c/8t),
> **32 GB RAM (31 GiB usable)**, **RTX 2070 Super 8 GB VRAM**, **currently
> spinning HDD (no NVMe SSD yet)**. Primary model **Gemma 4 26B-A4B MoE**
> (experts in host RAM, attention + last layers on the GPU, 16k context) with
> **native vision** via `mmproj-F16.gguf` on the CPU, plus **Venice.ai
> pay-as-you-go escalation** (opt-in coding/plan/diagnosis escalation & review)
> and Gemini fallback. REA Mode is a full software **and hardware**
> reverse-engineering cockpit running on Zoid's main engine; `/do` runs in a
> read-only bubblewrap jail with a deterministic `on_done` oracle; `PulseMonitor`
> + `hardware_pulse` watch hardware & ports; debugging threads pin a
> compaction-surviving `anchor`; battle explore tools include lazy on-demand LSP
> (`lsp_definition`, `lsp_references`, `lsp_diagnostics`). Android app **v4.85**.
> The build log below includes early history (from the old 7.5 GB box); **§1**
> and **§13** reflect the current 32 GB hardware and architecture.

### Build log

**The harness — done, 98 tests green:**
- **Skeleton** — `magic_core/magic/`: types, store (YAML skill cards under
  `data/skills/`, JSON for the rest), model adapter over `magic_core.backends`,
  toolhost (shell + file, path jail).
- **Battle → reckoning → gate → lifecycle** — ReAct text protocol; propose
  `new_skill` / `revise_skill` / `new_fact` → independent gate; candidate→active
  on 3 non-origin wins, active→deprecated on 3 losses.
- **Verifier + campaign** — `PytestVerifier` (the only source of a battle
  outcome) + the resurrect→battle→verify→reckon→audit→trial loop. Converges only
  when skills AND the held-out score have both plateaued and ≥60% of tasks solve.
- **Harness patterns adopted** (Aider / SWE-agent / TaskWeaver): parse-before-edit,
  `edit_file` search/replace, phase-gated tools, repo map, pre-battle plan,
  post-red-test reflection nudge.
- **/skill** — describe a skill or a fix, Magic drafts it (Gemini fallback),
  the same gate vets it. **/skill suggest** clusters what mickey actually asks
  (conversations + learning log) and surfaces the recurring ones as skill
  candidates (`opportunities.py`, no model call for the clustering).
- **Conversation memory** — `notes.py` (durable `magic_memory.txt` + talking
  marker) + `conversation.py` `Threads` (multi-thread, per-owner).

**Historical baseline model (superseded by Gemma 4 26B-A4B — see §1):**
- **Qwen2.5-7B-Instruct** was the original primary on the 7.5 GB box (11-model
  bench: 8/8 @ 65 tok/s, no thinking phase), with `qwen2.5-coder-7b` for
  `/build` `/fix`, `qwen3-8b` alternate, `llama-3.1-8b-abliterated` uncensored
  option, and `gemini` fallback (`q8_0` KV for Qwen2.5).
- `config/models.yaml` pruned 15 entries → 5 before the 32 GB expansion.

**5b — the old machinery is gone:** deleted `consult.py` `council.py`
`specialists.py` `bench.py` `distill.py` (2.7k lines). `/chat` answers via
`magic/reply.py` (notes + away + history → primary, Gemini only on a local
error, learning-log only when the fallback answered). `intent.py`/`actions.py` kept — the NL-action layer.

**Commands:** `/chat /skill /build /fix /model /defense /do`, on desktop
(`magic magic <cmd>`) and the app (`POST /command`, `/` autocomplete).

**Server:** warmup at boot (first chat ~2s not ~90s), canary watchdog (restarts
on a wedged model context — `/status` `healthy` field), richer `/status`
(model_loaded, vram, `busy`).

**GPU/RAM grip** (mickey asked Magic to keep Magic from killing the GPU):
- `magic/vram.py` — never two local GGUFs resident. `ensure_only(keep=)` unloads
  the rest before a CLI `/fix` loads the coder, and marks the kept model so the
  idle-eviction sweep can't unload it mid-battle.
- Battles run in a worker thread that submits back to the server's one event loop
  (the async/lock deadlock — fixed).
- Watchdog: ~2 min slowness tolerance, leaves the service alone while `busy`,
  `/status` caches `nvidia-smi` (was restarting the service mid-`/fix`).
- `run_battle` has a wall-clock cap.

**Extra commands:** `/do` (read-only live-data inside `bwrap` + `on_done` oracle),
`/skill seed` (`seed_skills._SEED`, currently 96 cards — started at 8, expanded
to 67, then 96 with Zoids v2), `/skill suggest` (mine recurring asks into skill
candidates).

**APK:** commands + `/` autocomplete, single-Magic hologram, keyboard fix,
Settings → Builds (download desktop builds), Conversations screen. Built locally
(no-sudo JDK 17 + SDK 35 + Gradle 9.4.1); `gradlew` committed, CI on `./gradlew`.
`/build android <dir>` builds an APK locally and drops it where the phone can
pull it.

**Infra defense (§7):** `/defense surface | updates | ssh | secrets | report` —
read-only, mickey's own box only.

**Correctness pass** (read every `magic/` module + `server.py` + `eviction.py`):
`/do` battle jailed to `$HOME` not `/`; `/do` read-only shell now blocks the
paths the token scan missed (interpreter one-liners, `$(...)`/backticks, no-space
redirects, `sed -i`, `find -delete`); `run_battle` always returns a transcript
(a transient model error ends the battle, doesn't crash `/do` or a campaign);
`store.read_skills()` skips a broken hand-edited card instead of failing whole;
shared `_jsonx` for model-reply JSON (fences / trailing prose); a corrupt
`magic_memory.txt` can't take down chat; eviction re-reads the primary each
sweep; `/memory forget N` matches `/memory list`'s numbering; thread-index and
store writes use unique temp files. ~130 tests.

**Streaming (SSE) — shipped.** `POST /chat/stream`: `{"type":"delta","text":…}`
per token, then one `{"type":"done", …same body /chat returns}`. `LlamaCppBackend
.generate_stream()` runs llama.cpp's token iterator in the model's executor lane,
crossing each piece to the one event loop via a thread-safe queue; the instance
lock is held for the whole generation so `unload()` can't race it. Persona streams
the primary and falls through to a fallback only if it produced nothing.
`reply.answer_stream()` shares context + fallback + bookkeeping with `answer()`.
Server bridges the loop-side async gen to Flask's sync response through a bounded
queue (a client that stops draining stops the generation). APK
`MagicClient.chatStream()` renders tokens live, auto-falls-back to the blocking
path for an old server / no network / pending away-sync. 141 tests.

**Vuln research (mickey does authorized bug bounty):** the craft lives as
**skills** (scope-first, fuzz-harness, static-vuln-sweep, binary-recon,
apk-recon, crash-triage-exploitability, linux-memory-corruption,
patch-diff-nday, bounty-report) that feed chat + battles like every other
skill. **`FuzzVerifier`** (magic/fuzz_verifier.py) is the gauge: a battle
"write a fuzzer for this parser" is scored on whether the harness actually
builds with `-fsanitize=fuzzer,address` and does real executions (a found
crash still scores 1.0, reported in the signal). Recon is read-only shell
via `/do` (`file`/`strings`/`nm`/`objdump`/`readelf` aren't write verbs).
Toolchain: `deploy/setup-security-tools.sh` (clang, radare2, checksec,
afl++; semgrep/lief/capstone pip'd into the venv). No separate command --
Magic the pilot uses the skills, and wins/losses feed the learning loop
(reflexion + skill promotion).
Practice runs: `scratch_fuzz_battle.py [target-dir]` (gitignored, like the
klondike one) drives a battle against a fuzzing-practice repo (planted
bug + README task; win = a harness that builds and does real execs).
Targets: `~/Downloads/fuzz-practice` (C netstring parser, stack overflow --
Magic won 26 steps) and `~/Downloads/fuzz-practice-2` (binary TLV
parser, heap overflow past a header count -- won 10 steps after the
edit_file/skill-card fixes). Needs `setup-security-tools.sh` (clang).

**Open / hardware constraints:**
- **/fix + /build remain desktop-CLI (`_HEAVY_ON_DESKTOP`)** on the server path
  pending CPU-contention review on the 4c/8t CPU + spinning HDD (originally
  moved off the server on the old 7.5 GB box to avoid swap-thrash and watchdog
  restarts). Through the app they return "run `magic magic fix …` on the
  desktop", while Zoids v2 battles run cleanly via `zoids_runner.py` / 4 AM
  timer and `/build android` (gradle subprocess) runs under the server fine.
- First real campaign (historical Qwen2.5-7B run on mathkit): fixed the easy bug, converged too
  early on the old heuristic (fixed). Clamp-scoring quirk chased — scoring is
  sound (regression test added), it was model nondeterminism.
- Unify `notes.py` flat memory with Magic `Fact` semantic memory.
- `gh auth login` (mickey) for CI visibility.
---

## 1. Primary model

**Gemma 4 26B-A4B MoE** (`gemma4-26b-a4b`, Unsloth QAT `UD-Q4_K_XL` GGUF, 14.2 GB),
live since 2026-11-28 — possible only because of the 32 GB RAM upgrade:

- **Split:** `cpu_tensor_patterns` keeps the experts of blocks 0–25 in host RAM
  (mmap); attention + blocks 26–29 run on the GPU. ~5.5 GiB peak VRAM.
- **Run config:** `n_ctx 16384` (the 8 GB-VRAM ceiling — RAM doesn't raise it),
  `flash_attn true`, **`kv_cache_type q8_0`**, `chat_format gemma4`,
  temperature 1.0 / top_p 0.95 / top_k 64.
- **Native vision:** `mmproj_path` = Gemma 4's own projector
  (`unsloth/gemma-4-26B-A4B-it-qat-GGUF` `mmproj-F16.gguf`, sha256 `d00f211a…`),
  `mmproj_offload: false` — the llama-cpp-python equivalent of llama-server's
  `--no-mmproj-offload`: the projector lives in system RAM and encodes on the
  CPU, costs no VRAM and doesn't shrink the context. Loaded on the first image.
  REA scans and chat images go straight to the resident model (no swap); the old
  `qwen2.5-vl-7b` swap is only a fallback.
- Gemma 4 runs **in-process** (llama-cpp-python 0.3.34), not as `llama-server`.
- Fallbacks & escalation: Gemini fallback; opt-in **Venice.ai pay-as-you-go**
  coding/review head (`cloud_assist.py`, off by default, outbound secret
  redaction, supports patch review, multi-file planning, first-failure diagnosis,
  and 2-failure diff escalation — §13).

History: Qwen2.5-7B-Instruct won the original 11-model bench on the old 7.5 GB box
(8/8 at ~65 tok/s) and was superseded by Gemma 4 26B-A4B after the 32 GB RAM upgrade.

## 2. Salvage from the old build

KEEP (port): `backends/`, `registry.py`, `tools.py`, `history.py`, `persona.py`,
`server.py`, `snapshots.py`, `eviction.py`, `process_lock.py`, `root_exec.py`,
`sandbox.py`, `hf_hub.py`, `intent.py`, `actions.py` (grammar-pinned NL-action
layer, matching §12).

KEEP as tools: `build_project.py`, `builds.py`, `script_edit.py`,
`update_check.py`, `away_sync.py`.

REBUILD into Zoid's loop: `self_improve.py` + `review.py` + `teacher.py` +
`mutation_log.py` → battle/reckoning/gate. `agent_state.py` → battle state machine.
`pressure.py` → prompt assembly.

DROP: `council.py` (old), `specialists.py`, `consult.py`, `bench.py`,
`router.py` multi-model paths, most of `main.py` and `model_scan.py` (keep
`set_primary_model`).

Skeleton from the prototype (`~/Projects/einherjar`, scratch ref): types, store,
lifecycle, reckoning (+ `revise_skill`), battle, verifier, campaign, toolhost,
model.

## 3. Skill system

Skill card: `id, name, purpose, trigger_when, procedure[], trigger_matcher?,
provenance[], supersedes?, status`. Stored as YAML under `data/skills/`.

Lifecycle: `candidate` → `active` after 3 wins on battles it was NOT compiled
from; `active` → `deprecated` after 3 losses. `revise_skill` retires the old card
and adds the revision as a fresh candidate (must re-earn active).

RECKONING between battles: one model call proposes (`new_skill` / `revise_skill` /
`new_fact`), a second independent call gates each. Outcome of a battle comes ONLY
from the Verifier — model "simulation" is allowed for choosing what to try next,
never for accepting a change.

### Seed skill catalogue (96 cards in `seed_skills.py` → `data/skills/`, up from 8 starter → 67)

Loaded into a battle when `trigger_matcher` hits the task text (cap 8), and
folded into plain chat (cap 3). Grouped:

- **Engineering basics** — read-the-error-first, reproduce-before-fixing,
  one-change-at-a-time, search-before-you-guess, verify-before-done,
  edit-file-over-rewrite, snapshot-before-risky-change
- **Debugging craft** — bisect-the-failure, minimize-the-repro,
  read-the-stack-trace-bottom-up, change-one-thing, when-stuck-widen-then-narrow,
  compiler-says-what-it-means
- **Tests as truth** — failing-test-first, test-the-boundaries,
  dont-edit-the-test-to-pass
- **Reading unfamiliar code** — trace-the-data-flow, entry-points-first
- **Safe change** — characterize-before-refactor, keep-the-tree-green
- **Performance** — measure-before-optimizing, the-usual-perf-suspects
- **Concurrency** — shared-mutable-state-is-the-bug, lock-ordering-prevents-deadlock
- **Language footguns** — python-mutable-default-arg, float-equality-and-money,
  python-truthiness-vs-none, c-off-by-one-and-nul, c-integer-overflow-before-alloc,
  c-lifetime-and-ownership, kotlin-nullability-at-the-edge, kotlin-kdoc-terminator
- **API / web design** — validate-at-the-boundary, make-writes-idempotent
- **Android** — android-project-layout, android-gradle-build-loop,
  android-read-gradle-errors, android-minimal-deps-offline, android-agp9-kotlin,
  android-custom-view, android-targetsdk-edge-to-edge, android-debug-apk-install,
  android-no-work-on-main-thread
- **This box** — manjaro-full-upgrade-only, vram-budget-8gb, magic-not-answering,
  hdd-cold-start-patience, service-status-then-logs
- **Vuln research** — scope-first, fuzz-harness, static-vuln-sweep, binary-recon,
  apk-recon, crash-triage-exploitability, linux-memory-corruption, patch-diff-nday,
  bounty-report, toctou-in-web-logic, jwt-and-session-pitfalls, ssrf-and-url-parsing,
  command-and-arg-injection, xxe-and-unsafe-parsers, secrets-in-git-history,
  dependency-and-cve-check
- **Agent meta** — state-the-plan-then-work-it, use-exact-names-from-the-source,
  finish-what-you-changed

New cards are added to `_SEED`; `/skill seed` (idempotent) materialises any
missing ones. Cards earn `active` by winning battles; the loop also proposes
its own from battle transcripts.

## 4. Skills stay cards

Proven skills stay skill cards, loaded on trigger. Weight fine-tuning is permanently out (see `.magic/decisions.md`), so the old Council vote is gone.

## 5. Where Magic runs — and what the app is for

**Magic lives on the desktop.** It's an autonomous agent that acts *as mickey*
on his machine: runs commands, builds projects, edits and improves its own code.
That is the whole point — the desktop is where the work happens.

**The phone app is a control panel:**
1. **Communicate** with desktop-Magic (chat).
2. **Download** things Magic built on the desktop, to the phone.
3. **Control and inspect** Magic: stop work, see status, switch models, view memory and skills.

The app never runs a model, never builds anything, never runs the harness loop.
A slash command typed in the app is just a structured *message* to
desktop-Magic — the desktop does the work and sends back the result.

### Command surface

Same commands on both sides; on desktop they're real CLI subcommands, in the app
they're messages. Each has a one-line help string; a bare/unknown command prints
the list.

| cmd | does |
|---|---|
| `/chat` | plain chat — folds in the memory file + recent away turns + this thread's history. The app's default. |
| `/inspect` | reverse-engineer / inspect a binary, APK, JS/Electron/.NET/WASM app, image, or URL via the REA MCP server (`rea-agents` in `data/mcp_servers.json`, with offline fallback). Usage: `/inspect [rea_tool] <target>`. An image becomes the sticky REA target (OCR + vision). See §13 for REA Mode. |
| `/do` | answer a question that needs live data — Magic runs read-only shell (`df`, `ps`, `systemctl status`, `docker ps`) **inside a read-only bubblewrap jail** (no writes, no network) and shows the commands it ran; a deterministic oracle rejects answers that cite unrun probes or figures no probe printed |
| `/memory` | what Magic remembers about you: `list` / `forget <n>` / `clear`. Same `~/Downloads/gremlin_memory.txt` you can edit by hand. |
| `/profile` | how Mickey likes things: `show` / `keep <n>` / `drop <n>` / `add <section> <text>`. Guesses from chat land under Noticed until he keeps them. `~/Downloads/gremlin_profile.md`, editable by hand, never pushed. |
| `/skill` | `list` / `show <name>` / `new <desc>` / `improve <name> \| <fix>` / `seed` (96 seed cards) / `suggest` (recurring asks → skill candidates). Drafts with Magic → Gemini fallback → the same gate as the auto-reckoning. |
| `/defense` | check your own box & LAN: `surface` / `updates` / `ssh` / `secrets <path>` / `lan` / `ports` / `web` / `adb` / `alerts` / `report`. Read-only observation & audit (fixes require separate confirmation + snapshot). |
| `/build` | `build android <dir> [as <name>]` builds an APK on the desktop → Settings → Builds. Freeform `/build <goal>` is desktop-CLI only (too heavy for the server). |
| `/fix` | Magic battle-loop on the harness code. Desktop-CLI only on this box. |
| `/model` | pick / inspect the base model: `list` / `search <q>` / `use <name>` |
| `/builds`, `/builds get <name>` | (kept) list / fetch desktop builds |

## 6. APK

Pure Kotlin, `com.magic.app`, arm64-v8a, minSdk 24 / target 35. Built in CI
(`.github/workflows/android-build.yml`) — no local Android toolchain. Push to
`main` touching `android/**` → Actions builds debug APK → artifact (pull with
`gh run download` once `gh` is authed).

- **Settings → Builds:** a proper screen — list **everything Magic built on the
  desktop** (Python scripts, whole projects, Android app source/project folders),
  tap any entry to download it to the phone as a zip. Backed by the existing
  `builds.py` / `/builds` endpoints; promotes it from a typed command to
  first-class UI. This is the *only* app feature beyond chat.
  - Scope: **desktop-built artifacts only.** APKs compiled by GitHub Actions are
    already reachable from the phone (GitHub app / Actions artifacts / `gh run
    download`) — not this screen's job. The gap this closes is the stuff that
    only exists on the desktop: a script Magic just wrote, an app project
    before it's pushed.
  - `build_project` already drops a `.magic-build.json` marker that makes a
    `~/Downloads/<name>/` folder listable; confirm every build path (script,
    project, android) writes that marker.
  - For the Magic APK itself (`android/app/build/outputs/apk/debug/app-debug.apk`),
    publish into `~/Downloads/magic-4-<NN>/magic-4.<NN>.apk` and
    `~/Downloads/magic-apk/magic-apk.apk` with `.magic-build.json` via
    `builds.write_marker(...)` (`magic_core/magic/android_build.py` /
    `magic_core/builds.py`) so it installs straight from **Settings → Desktop Builds**.

## 7. Infrastructure defense — "harden and watch my own stuff"

A Magic capability (skills + tools) for keeping mickey's own homelab and network
safe. **Defensive only, mickey's own infrastructure only.** Magic may run these
on its own loop.

In scope:
- **Watch:** ingest Suricata / Zeek / journald / service logs; Magic triages
  the alerts, flags anomalies, summarises "what changed / what's noisy".
- **Scan (own hosts):** open ports, service versions vs known CVEs, TLS/cert
  state, weak or default configs, world-readable secrets, exposed admin panels.
- **Attack surface:** what's actually reachable from outside vs what should be;
  diff against a known-good baseline; catch a service that got exposed by
  accident.
- **Harden:** audit the box against a baseline (CIS-style, `lynis`, sshd/kernel
  sysctl/firewall); `/defense` itself is strictly read-only, while any actual
  remediation is proposed separately and — with a snapshot + user confirmation
  first — applied via confirmed action tools.
- **Canaries & honeypots:** bespoke tripwires (a fake credential file, a
  decoy port, a canary token) that aren't in any public playbook, so an
  automated intruder can't look up how to avoid them. This is the "not in the
  manuals" point — novelty is the value, and it only cuts one way (detection).
- **Review own code / containers:** dependency CVEs, Dockerfile and compose
  misconfig, secrets in git history.

Out of scope (the boundary, unchanged): building exploits, C2, payloads,
credential theft, lateral-movement or worming tooling, or detection-evasion
tooling — regardless of stated purpose. Offensive `"Android pentesting"`
against third-party devices or unauthorized targets is out of scope (whereas
`apk-recon` — static, defensive inspection of Mickey's own or authorized
bug-bounty APKs via REA/JADX — stays in scope). Anything aimed at a system that
isn't mickey's. Direction is the test: custom **defense** attackers can't look
up — yes; custom **offense** built to slip past defenders — no.

The grey middle (fire a known exploit at your *own* box to confirm a patch, fuzz
your *own* app) stays **interactive, mickey-driven, case by case** — never a
baked-in autonomous skill.

## 7a. Trust & capability model

Roadmap #104-106. Scaled-down version of the permission-engine idea from a
much bigger proposed architecture — reuses what already existed instead of
building a parallel system.

- **Capability tags** (`magic_core/tools.py`, `Tool.capability`): every
  registered tool is `read_only`, `mutates_magic` (touches Magic's own
  repo — currently just `self_edit`, already gated by the two-reviewer
  approval and a real git commit), or `mutates_external` (touches anything
  else — the filesystem, the desktop OS, a running service: `run_command`,
  `script_fix`, `build_project`, `reboot`, `rollback`, `apply_updates`).
- **Audit log** (`magic_core/mutation_log.py`, `data/mutation_log.jsonl`):
  `actions.execute()` is the one place every classified/confirmed action
  actually runs, so it logs any non-`read_only` tool call there generically
  (tool name, capability, args, ok) — `self_edit`/`script_fix` keep their
  own more detailed entries instead of a duplicate generic one. Read it
  back with `GET /admin/log?n=50` (admin token required).
- **Stop** (`POST /admin/stop`, admin token required): sets `data/zoid_stop`,
  which `zoid_loop.py` / `zoids_v2.py` checks safely between rounds/bouts and
  halts AFTER the current round/step completes (NOT an instant mid-generation
  stop).
- **Abort** (`POST /admin/abort`, admin token required): cancels jobs running
  through `run_coro` and stops their child processes. Uncommitted self-edits
  and script fixes log an `in_flight` record before applying and undo themselves
  on cancel. Protected system processes (`pacman`, `sudo`, `systemctl`,
  `snapper`) are left alone and reported explicitly in `still_running` /
  `"still running: ..."`; an in-progress generation runs to its end, and
  streaming chats aren't tracked.
- **Named service control** (`service_status`/`service_restart`,
  `magic_core/service_control.py`): roadmap #107. Separate from
  `run_command` on purpose -- allow-list-based, not denylist-based:
  nothing is controllable until it's explicitly added to
  `config/models.yaml`'s `service_control:` block (currently `jellyfin`, `jellyseerr`,
  `robofuse`, `bridge`, `unarr`), so a name has to be a deliberate addition to
  work at all, not an accident of the denylist not having thought of it.
  Docker containers and `systemctl --user` units only -- no system-scope
  units, since nothing real needs that yet.

## 8. Patterns to adopt from other harnesses

Survey of open agent harnesses (Aider, SWE-agent, OpenHands, TaskWeaver, +
the 2026 harness-engineering write-ups). Ranked by value/effort for Magic's
actual shape (ReAct text protocol, `ShellToolHost`, battle→verify→reckon,
skill cards). "Extract skills from model weights" is not one of these — that
isn't a thing; skills come from the loop and from here.

1. **Parse/lint before an edit lands** (SWE-agent ACI) — DONE. `write_file` and
   `edit_file` run `_precheck` (`compile()` for `.py`, `json.loads` for `.json`);
   a broken edit never lands, the model gets the SyntaxError back. On `.py` edits
   when an LSP server is available, `ShellToolHost` also appends fresh on-demand
   LSP diagnostics (`errors` / `warnings`) right alongside `_precheck` output.
2. **Phase-gated tool space** (SWE-agent; "statewright") — DONE. A battle starts
   with only `repo_map / read_file / lsp_definition / lsp_references /
   lsp_diagnostics / list_dir / run_shell`; `write_file` / `edit_file` unlock
   after the agent's first explore (`repo_map`, `read_file`, `lsp_*`, etc.). The
   toolhost refuses a locked tool with "look at the code first". `phase_gate=True`
   default.
3. **Repo map & on-demand LSP** (Aider + JSON-RPC LSP) — DONE. `repo_map(query)`
   tool: `ast`-based symbol index over the repo's `.py` files (module docstring
   line + top-level defs/classes + class methods), ranked by keyword overlap with
   the query, top 40 (no tree-sitter dep). Paired with lazy, idle-evicting
   on-demand LSP code intelligence (`magic_core/lsp_client.py` `LspManager`):
   never starts servers at `magic.service` boot, spawns lazily on first call,
   terminates idle servers after 120s (`atexit`-safe), enforces the workspace
   jail, auto-discovers `pyright-langserver` / `basedpyright-langserver` /
   `pylsp` / `jedi-language-server` (and optional `kotlin-language-server`), and
   exposes `lsp_definition`, `lsp_references`, and `lsp_diagnostics` in
   `EXPLORE_TOOLS` (degrades gracefully if none is installed).
4. **Search/replace edits** (Aider) — DONE. `edit_file(path, search, replace)`:
   exact match then whitespace-flexible fallback, precheck before write. The
   battle protocol now steers the model to it over whole-file `write_file`.
5. **Plan-then-execute** (TaskWeaver, Aider architect) — DONE. `_plan()` draws
   best-of-2 plan drafts before the ReAct loop and keeps the better by a pure
   structural score (`_score_plan`, HARNESS-SURVEY #10) → a 3-6 step plan (with
   relevant skill procedures in its context) → prepended to the opening move as
   "Your plan: … Follow it."
   Recorded as a `note` step. `plan=True` default.
6. **Auto-run the check after each edit** (Aider) — toolhost runs the task's
   test command after write/edit and appends the result, so the model never
   spends a turn re-checking state. *medium / low.*
7. **Reasoning sandwich** (harness-engineering write-ups) — concentrate model
   effort at plan + verify; between a red test run and the next edit, a
   dedicated "diagnose the failure" call. *medium / low.*
8. **always-on vs triggered skills** (OpenHands microagents — validates the
   card design) — add an `always: true` flag alongside `trigger_matcher` for a
   small core set. *low.*
9. **Agent-triggered context compression** (Active Context Compression) — a
   "summarize progress" tool the agent calls, beats mechanical truncation of
   battle messages. *defer.*
10. **code-as-action** (smolagents CodeAgent) — agent writes Python instead of
    ACTION/JSON. A rethink of the protocol, not now — noted as a future option.
11. **Grammar-constrained decoding** (GBNF / structured outputs) — DONE (capability).
    `magic_core/backends/grammars.py` compiles a GBNF string or a JSON-schema
    dict to a cached `LlamaGrammar`; `LlamaCppBackend.generate`/`generate_stream`
    take a `grammar=` kwarg and hand it to the sampler, so a weak local model is
    *mathematically* unable to emit malformed JSON or preamble before a tool call.
    Threaded through `magic/model.py` (`BackendModel.complete(..., grammar=)`) so any
    harness call — reckoning gate, verifiers, structured extraction — can opt in with
    one kwarg. Remote backends accept-and-ignore it (GBNF is local-only; they have
    native JSON modes). This is a Zoid reliability shield: it constrains output
    *shape*, never *content* — the pilot still decides the answer. Canned
    `grammars.JSON_OBJECT` for "valid JSON, any shape"; pass a schema dict for a
    specific shape. **Wired into the reckoning gate** (`reckoning._GATE_SCHEMA`): the
    gate's reply is parsed for one field (`accept`), so a weak model fumbling the JSON
    used to silently drop a good skill — the sampler is now constrained to
    `{"accept": bool, "reason": str}`, the exact shape the gate prompt asks for.
    **Also wired into the ReAct battle step** (`grammars.react_turn_grammar`,
    `run_battle(grammar_constrained=True)` default): each turn is constrained to the
    envelope — an optional `<think>` block, then either `ACTION: <tool>` with a
    well-formed JSON arg object in the fence and nothing after, or `DONE <answer>`.
    The tool-name alternation is rebuilt per step from `toolhost.allowed`, so a
    phase-locked tool can't be named and edits only become sampleable after an explore
    unlocks them. A free-text prelude can't constrain under GBNF (every structured
    token is also valid prose), hence the `<think>` slot — which the backend already
    strips, so skill-attribution (which leans on the regex-match path, not card-naming)
    is unaffected. Still opt-in on the propose/draft calls; toggle the battle off with
    `grammar_constrained=False`. Tests: `tests/test_grammars.py`,
    `tests/magic/test_gate_grammar.py`, `tests/magic/test_react_grammar.py`.

## 9. Open / needs mickey

- `sudo` for any package installs.
- Testing on the actual Pixel 9.
- `gh auth login` — github-cli is installed but not authed; needed to check
  Actions runs and pull the built APK artifact.
- ~~Push local `main` → origin~~ done — origin at `15d1c4c`.


## Harness loops and look-first (2026-11-07)

- `magic_core/look.py` (U2): a question about this desktop's live state runs fixed read-only
  probes (df, free, nvidia-smi, sensors, uname, BIOS info, uptime, checkupdates, ip, failed units,
  cron/timers, ps, docker ps) and the reply answers from that output, with a "(Checked just now: ...)"
  footer. Nothing from the message or the model becomes part of a command.
- `magic_core/magic/loops.py` (U3-U5): format loop (JSON under a grammar, tables, one-line forms),
  code loop (run in a bubblewrap jail against the request's examples and smoke inputs, up to 3 tries,
  keeps the best), math loop (plain answer and program vote), yes/no vote. Model-agnostic: a `call`
  function in, a `Solved` out.
- In chat (U6) behind `persona.loops_in_chat` (off until the uplift bench shows a gain) or
  `MAGIC_LOOPS=1`. Code that still fails gets one Gemini attempt, and the reply says so.
- Measure with `bench/quality.py --harness` (U1): same suite as the bare run, plus the held-out set
  in `bench/heldout.py` that loops are never tuned on.


## Keeping the phone and desktop safe (2026-11-07, defensive only)

- `magic guard [--full|accept]` (S2): read-only desktop snapshot (listening ports, sshd settings,
  firewall, enabled units, cron, failed SSH logins, kernel, optional SUID scan) diffed against a baseline
  Mickey accepts. Also `GET /guard/desktop` from the app.
- Phone guard (S3): the app's Settings -> Phone & desktop safety sends a no-root snapshot (apps, installer,
  permissions, accessibility services, device admins, notification listeners, patch level, screen lock,
  developer options, USB debugging) to `POST /guard/phone`; the reply is what changed since the baseline.
  `POST /guard/<phone|desktop>/accept` marks the current state as normal.
- `magic adb-audit [hours]` (S7): which apps used the mic, camera, location, texts, contacts, call log,
  clipboard or files, and whether in the background, from Android's app-ops records over adb. Read-only;
  also runs on the phone from Termux (`~/magic-phone/audit.py`) against its own wireless debugging.
- Deep scan in the app (S4b, 1.7): Settings -> Phone & desktop safety -> Pair ADB once with Wireless
  debugging's pairing code, then Deep scan collects `appops get` for each installed app through the app's
  own ADB client (libadb-android) and `POST /guard/appops` writes the report. Two fixed read-only commands;
  package names checked on the phone and on the desktop. allowBackup is off.

## 10. The Organoid core — four self-healing functions (2026-11-11)

The pilot is the LLM (intelligence, intent). The Zoid is this harness (frame,
tools, armor). The **Organoid** is what turns a brittle script into a living
system: persistent DNA, a regenerative engine, multi-mind fusion, and a
resource governor. These four are CORE — every one has a "when something is
wrong → the steps to get it right" loop, and together they keep Magic on
track in every mode (normal, action, private).

**1. Persistent state & DNA.** State survives the LLM's per-turn amnesia.
- Organs: `notes.py` + `memory_select.py` (relevance + embeddings, dated/stale
  flagging), `history.py` (long-thread compaction into a running summary),
  `project_brain.py` (per-project memory), MAGIC.md / `.magic/decisions.md`.
- Recovery: a corrupt/unreadable memory file must never crash chat → read in a
  try/except and fall back to newest-first; a fact with no parseable date is
  never treated as fresh; `magic restore` + known-good checkpoint tags are the
  DNA rollback when a change goes bad.

**2. Regenerative engine (self-correction).** Catch a failure, diagnose it, heal
before the human steps in.
- Organs: the battle loop (`battle.py`: stderr capture → feed the traceback back
  → retry → reflection nudge → tunnel-vision guard → condensation); the live
  path's `self_correct.py` (a failed action gets "what went wrong + the steps to
  fix", not a dead-end); `output_health.py` (stop a generation that loops or
  won't stop); grounding (`magic/grounding.py`, flags invented claims, now on
  the fallback path too — P5).
- Recovery: an action fails → `self_correct.enrich` classifies it (not-allowed →
  override/can-do, permission → override, bad name → list units, OOM → free RAM,
  compile/test fail → fix the first error) and says the steps; a degenerate
  reply is stopped at the token level; a DONE with a still-failing check is
  rejected and fed back; a degenerate non-stream reply is now re-rolled once (a fresh sample usually comes out clean; the stream path still just stops).

**3. Multi-model fusion.** Route reasoning between distinct minds; no single
model's blind spot lands a change.
- Organs: the two-reviewer self-edit gate (`review.py` + Gemini via
  `scripts/ask-gemini.sh`), `reckoning.py` (one model proposes, a second gates),
  the Gemini fallback in `magic/reply.py`.
- Recovery: when Gemini is absent/quota-walled, degrade — `MAGIC_LOCAL_REVIEW=1`
  swaps in two distinct LOCAL reviewers (qwen2.5-coder-14b + qwen2.5-14b, per R2)
  so the gate still holds; a `QuotaExhausted` is a hard wall that stops the run
  cleanly rather than retrying into it.

**4. Resource governor.** Keep the machine at max without redlining the RTX 2070 Super
8 GB VRAM, 31 GiB usable host RAM, or the spinning HDD.
- Organs: `magic/vram.py` `ensure_only` (never two local GGUFs resident),
  `heavy.sh` (pause the daemon + timers for a heavy job, flock one at a time),
  zram + `deploy/ram_watchdog.py`, `pulse.py` (`PulseMonitor`, 15s sampler with
  20-sample ring buffer watching HDD `iowait`, CPU/GPU temps, swap growth, and
  listening port baseline deltas), zoid's `_mem_gate` (reclaim idle JVM daemons)
  and `_disk_gate` (N9).
- Recovery: tight RAM → reclaim Gradle/Kotlin daemons, then wait it out; low disk
  → skip the round; a heavy job already holding the card → refuse a second.
  TODO (O3): cgroup v2 CPU throttling so a battle can run under the live server.

**On-track principle:** every organ fails safe (try/except, never crash the
turn), says what to do next when it can't fix something itself, and the modes
share the same spine — private mode keeps the scene via the system prompt;
normal mode keeps the task via self-correction; the battle loop keeps the fix
via its retry/reflect/verify cycle.


## 11. The Laws of a Battle — gather, plan, verify, self-correct, deliver (2026-11-11)

Every battle — `/fix`, `/do`, `/build`, and the nightly campaign — obeys these
laws. They are **not** optional loop tricks; they are how Magic turns a weak,
fixed local model into a reliable engineer (the uplift is the scaffolding, not
the weights — see [[harness-uplift-goal]]). Each law names where it is enforced
and the test that guards it, so a law can't silently rot into "just a loop."

**Law 1 — Gather context first.** The model may not touch code before it has
looked. `run_battle` phase-gates the toolset to EXPLORE_TOOLS (list_dir /
repo_map / grep / view_file) until the model has explored; the system prompt
orders list_dir/repo_map as the first action; a symbol-level repo_map is
assembled into the opening. (`battle._assemble_system`, `phase_gate`;
`tests/magic/test_phase_gate_repomap.py`)

**Law 2 — Plan, then act.** A best-of-2 plan is drawn and scored before the
first action; the winner rides in the opening and the ReAct loop follows it.
(`battle._plan` / `_score_plan`)

**Law 3 — Verify silently in a sandbox.** Changes land in a throwaway copy of
the repo and the real test suite is the oracle; the user never sees unverified
code. (`PytestVerifier`, the `on_done` closure, the work-copy in commands.py /
campaign.py)

**Law 4 — Self-correct on failure, trimmed to the core.** A failing check is
not a dead end: the error is distilled to its core line (`error_distill.core`)
and fed back as "that broke it — fix exactly this," and a premature DONE is
rejected until the check passes. Old tool outputs fold to their core too
(`_condense_messages` / `_result_gist`), so the model never drowns in its own
logs. (`tests/test_error_distill.py`, `tests/test_condense_gist.py`,
`tests/magic/test_battle_laws.py`)

**Law 5 — Deliver only when green.** DONE is accepted only when `on_done`
reports the check passing (score ≥ 0.999). Anything less loops back to Law 4;
nothing half-working is ever presented as done.
(`tests/magic/test_battle_laws.py`)

**Supporting law — structured output is enforced, not requested.** Every ReAct
turn is GBNF-grammar-constrained (an allowed tool + well-formed JSON args,
nothing after), and intent classification is grammar-pinned to an enum of the
real registered tools — so the model physically cannot emit broken JSON or
invent a tool, which is where a weak model otherwise drifts into garbage.
(`grammars.react_turn_grammar`, `intent._classify_grammar`;
`tests/magic/test_react_grammar.py`, `tests/test_intent_grammar.py`)


## 12. Zoid is the only layer that talks to the pilot (2026-11-11)

**Law.** The person never talks to the raw LLM. Talking to "Magic" *is*
talking to Magic through Zoid, always. Every path from a human message to the
model goes through a Zoid entrypoint, and the reply comes back through Zoid:

- normal chat → `reply.answer` / `reply.answer_stream` (memory, skills,
  pitfalls, grounding, self-correct, loops);
- vision → `reply.answer_vision`;
- an action → `intent.classify` → `actions.execute` (grammar-pinned, the
  error ledger, self-correct);
- a battle → `run_battle` (the Laws of a Battle, section 11);
- private / immersive mode → `reply.answer_private`.

No user-facing route calls the pilot raw. Magic's own internal uses of the model
— the compaction summariser, best-of-2 plan drafting, the skill gate — are Magic
using its own tools, not the user reaching past it.

**Abliterated when unfiltered.** When the unfiltered model is on, Magic is
abliterated: it adds NO content or behavioural gate. `answer_private` drops the
task-shaped layers (grounding, skills, self-correct, moralising) that would
break immersion, and keeps only the non-content rails — the same split as
`/override`: drop content gates, keep machine-safety rails. What stays is
structural (the backend's degeneration re-roll, a fallback on an empty reply)
plus one machine-safety rail: scrubbing the user's OWN secrets (API keys,
tokens) out of the text, so a roleplay can't be steered into leaking the box's
credentials. The content itself passes through verbatim.
(`reply.answer_private`; `tests/test_answer_private.py`)

## 13. The 31 GiB upgrade — everything that changed for 32 GB RAM (2026-11-28 → 11-29)

The box went from 7.5 GB to **32 GB RAM (31 GiB usable)**; the 8 GB GPU is
unchanged. Every 7.5 GB-era cap was re-audited. What moved:

### RAM alignment + warm-chat latency (`feat/32gb-ram-alignment`)
- **Primary → Gemma 4 26B-A4B MoE** with experts in host RAM (§1); it is the
  Hydra "general" head. Hydra's deep-head gate is relative now
  (`deep_ram_check()`: MemAvailable + swappable RAM of the resident offloading
  model vs `MAGIC_DEEP_MIN_RAM_MB`, default 14000) instead of an absolute 24 GB.
- `qwen3.5-4b-cpu` stays **soft-pinned** warm on ≥24 GB boxes; the 1.5B classifier
  stays hard-pinned. Prefix-cache cap 3072 MB on ≥24 GB; `MIN_RAM_GB` scales.
- Latency pass: background Hive work waits a grace window and runs on the last
  2 CPUs at nice 10; micro-compaction batches; pinned CPU workers aren't killed
  on a timeout; live KV reuse; no hidden thinking on warm Gemma 4 turns.

### Opt-in cloud coding head (`feat/cloud-coding-providers`, v4.77 + self-review upgrades)
- **Venice.ai pay-as-you-go escalation** — **off by default**. Key vault at
  `data/magic/provider_keys.json` (0600, gitignored), outbound secret redaction,
  review routing, optional multi-file battle planning & first-failure diagnosis
  (`cloud_assist.Escalator.plan` / `.diagnose`), and patch escalation after 2
  local failures while keeping battle execution steps local. Builds cleanup and
  Skills/Battles UI in the app.

### Self-review & reliability upgrades (2026-11-30)
- **Sharper battle first-shot reasoning** (`magic_core/magic/battle.py`):
  deterministic `_impact_brief` (target symbol definition, callers, matching test
  files) gathered before unlocking edits; `_plan` / `_score_plan` require root
  cause, symbols/files to touch, and verification test; optional Venice
  escalation for multi-file plans and first-failure diagnosis.
- **Proactive hardware `PulseMonitor`** (`magic_core/pulse.py`): zero-LLM 15s
  sampler with 20-sample (~5 min) ring buffer reading `/proc/stat`,
  `/proc/meminfo`, `/proc/diskstats` (spinning HDD `iowait`), `/sys/class/thermal`,
  cached `nvidia-smi`, and `/proc/net/tcp{,6}`; deduplicated threshold alerts,
  `GET /pulse` + `POST /pulse/ack`, and alert prefixing on next `/chat` or `/do`.
- **Deep-dive thread `anchor`** (`magic_core/history.py`, `project_brain.py`):
  pinned per-thread `anchor` (`goal`, `constraints`, `ruled_out`,
  `files_in_play`) surviving compaction and injected at the top of turns.
- **Abort/stop & web-search clarity**: `/admin/abort` reports `still_running`
  protected processes and logs `in_flight` self-edit/script-fix records before
  apply; `/admin/stop` (`data/zoid_stop`) explicitly documents between-rounds/steps
  halting; `autoresearch` keeps simple math, definitions, and textbook concepts
  offline without false `"cannot verify"` refusals and improves conversational
  coreference via rolling thread summaries (`state_db.thread_summaries` +
  `compact_rolling`), while `action_honesty` / `grounding` exempt quoted and
  hypothetical prose without stacking duplicate caveats.
- **On-demand JSON-RPC LSP** (`magic_core/lsp_client.py`): lazy, idle-evicting
  (120s TTL) stdio LSP manager (`pyright-langserver`, etc.) exposing
  `lsp_definition`, `lsp_references`, and `lsp_diagnostics` in `EXPLORE_TOOLS`
  plus post-edit `.py` diagnostics, strictly workspace-jailed.

### Zoids v2 battles
- Bout budget 420 s split from a 180 s per-attempt deadline (attempt 1 can't
  starve the think=True repair).
- **Manual control** (v4.78–4.79): Start/Stop Battle from Settings, Auto 4 AM
  schedule toggle, active-chat guard (the 4 AM run skips if you chatted in the
  last 15 min), manual runs capped at 90 min; the systemd 4:00 AM timer itself
  is untouched.
- **27 training targets** (was 9): 18 new offline repos in
  `fixtures/zoid_targets/` (pyarch, pysec, pybugs, pymulti, cfuzz with
  ASan/UBSan, shellops), each proven failing-then-solvable by
  `tests/test_zoids_targets_integrity.py`. Anti-repetition scheduler
  (first-try-mastered cooldown, category balance).
- Skill pipeline: relevance-gated cards (FlashRank cross-encoder on ≥16 GB),
  no Draft/Failed cards in real work, Draft→Passed promotion from Zoids wins,
  verified `/fix` + `/build` exemplars with real diffs, `scripts/export_lora_dataset.py`.

### REA — reverse engineering, sized for 32 GB
- **Sandbox that works** (`feat/rea-32gb-upgrade`): the old 1 GiB `RLIMIT_AS` killed
  Node/Java at startup (all 38 target-executing REA tools were dead); they now
  run in a cgroup `MemoryMax` scope (1.5–6 GiB from free RAM).
- **Per-tool deadlines that cancel instead of killing REA**: Ghidra 600 s,
  JADX 360 s, whole-program 1800 s; a timeout cancels the request and pings —
  REA (and its open sessions) survives.
- **RAM-aware launch profile** (`magic_core/rea_resources.py`): Ghidra heap 6G
  (was 2G), JADX 4 GiB / 4 CPUs / 300 s ops, persistent Ghidra checkpoints in
  `data/magic/rea/ghidra_checkpoints/` (reopen 19.6 s → 6.7 s);
  `REA_RIZIN_COMMAND` / `REA_TSHARK_COMMAND` / `REA_BINWALK_COMMAND` auto-detected.
- **Memory + grounding** (`feat/rea-memory-grounding`): sha256-keyed result cache
  (`data/magic/rea_cache/`), sticky active target + its own Q&A thread
  (`data/magic/rea/session.json`, survives restarts), compact JSON evidence
  sliced by field priority, 137 of 255 static REA tools need no confirmation.
- **On main Magic's engine** (`feat/rea-unify-and-native-vision`): REA follow-ups
  run through `reply.answer` as a *scoped turn* on the dedicated `rea` thread —
  target + grounding rules pinned, off-target side trips skipped.
- **Native vision**: scans use Gemma 4's own projector (≤1024 px copy, full image
  kept for OCR). The stereo-photo scan that took 429 s on the old CPU VLM swap
  now encodes in ~14 s. A scan is always pinned even if vision fails; `rescan`.
- **OCR**: tesseract (needs `tesseract-data-eng`) with dual sparse passes —
  normal + inverted/sharpened at 1×/2×/3× — so white-on-black labels read.
- **Smart web grounding**: what's IN the photo stays local; "how does it work" /
  specs / manual / teardown questions search the web with the scan's PRINTED
  text, never the vision model's guess (Fernway "The Travel Filter" is a vape
  exhale filter, not a water filter).
- **Hardware RE** (`magic_core/hardware_re.py`, app **Hardware** tab): Identify &
  Spec, Pull Case / Teardown (iFixit API v2.0, optional `IFIXIT_API_KEY`, internal
  photos), Parts & Chips, System Map (power path / buses / flex links), FCC ID
  Lookup, **Label Parts** — boxes drawn on your photo from Gemma's 0–1000
  detections (`magic_core/rea_label.py`).
- Phone camera: full-resolution capture, EXIF-upright, ≤1600 px JPEG 88,
  keep-screen-on during scans, in-app crash catcher (v4.80–4.83).

### `/do` hardening
- Read-only **bubblewrap jail** for every read-only battle shell: `--ro-bind / /`
  + `$HOME`, private `/tmp`, no network, host `/proc` visible; the token deny-list
  is now the second layer.
- **Deterministic on_done oracle** (`magic_core/magic/do_oracle.py`, no LLM):
  every cited probe must have run with output, every figure must trace to probe
  output — otherwise DONE is rejected and the model must re-probe.

### Private Mode on the 26B
- Private Mode (local-only plugin) now defaults to **`gemma4-26b-a4b-uncensored`**
  — HauhauCS "Balanced", built from the official Gemma 4 QAT weights (Q4_K_M,
  16.8 GB, sha256 `3c131334…`, with its own mmproj). Same CPU/GPU split and
  16k context as the primary, ~6.2 GiB VRAM. "Uncensored" is now a property of
  the model, not of a smaller roster: the 8–12B abliterated models stay as
  fallbacks, and if the default isn't available Private Mode falls back down
  that roster — never to the censored primary.
- One GPU model at a time: entering Private Mode swaps the 26B in for the
  primary. `unload()` now frees a model's VRAM deterministically
  (`Llama.close()` + gc) — before, a dropped 26B could stay allocated until a gc
  pass and the next load failed with "Failed to load model from file".

### Unchanged on purpose
- The systemd zoid timer (4:00 AM / Thursday pause) and the 8 GB-VRAM caps
  (q4_0 KV on the 12B/14B entries, 16k Gemma context).
