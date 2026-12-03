"""
Magic -- core orchestrator CLI.

Usage (after `chmod +x magic` and putting it on your PATH):
  magic list
  magic models [directory]     (default: ~/Downloads)
  magic models --hf "<search terms>"   -- search & download from Hugging Face
  magic remove
  magic model-edit <name> --field=<field> --value=<value>
    Non-interactive on purpose -- edits one field on one existing model entry
    in place (fields: display_name, chat_format, n_gpu_layers, n_ctx). This is
    what the hologram's head-slots trigger remotely via /admin/execute, so it
    never prompts. Swapping the actual model file stays a `models --hf` job.
  magic chat <model_name>
  magic broadcast <model1,model2,...> "<prompt>"
  magic plan <model1,model2,...> "<task>"
  magic improve <model1,model2,...> "<goal>" [--apply] [--test] [--reviewer-a=NAME] [--reviewer-b=NAME] [--allow-consult-override] [--teach-on-failure] [--teacher=NAME]
    --allow-consult-override: if reviewer-a/reviewer-b (default gpt-oss-20b/deepseek-r1-distill-8b)
    don't both approve, fall back to checking whether all 4 local consult models
    (config/models.yaml persona.consult_models) unanimously approve instead. Off by default --
    must be requested explicitly per run.
    --teach-on-failure: if the applied patch fails to compile or fails a test (a real,
    concrete failure -- not just "didn't apply cleanly"), --teacher (default gemini) explains
    the mistake and the correction is logged to data/learning_log.jsonl
    material. Never auto-applies the correction. Off by default.
  magic auto-fix
  magic edit <path> ["<problem description>"]
  magic serve [port]           (default: 8765) -- lets the phone app connect
  magic adb-audit [hours]       -- what apps on the paired phone did with the mic, camera,
                                   location, texts, contacts, clipboard (default 24h)
  magic selfcheck [model]       -- compare the last two benchmark runs and flag a regression
  magic checkpoint              -- if the tests pass, tag this code as a known-good point
  magic restore [--list|<tag>]  -- roll the CODE back to a known-good point (keeps your
                                   data, models and settings; use --dry-run to preview)
  magic safe-mode [port]        -- start Magic with local plugins and chat loops OFF
                                   (a clean baseline to recover from a bad change)
  magic guard [--full|accept]   -- desktop guard: what changed since the known-good
                                   baseline (--full adds the slow SUID scan)
  magic pair [port]             -- show the phone pairing URL + QR in this terminal
                                   (Tailscale address if this box has one, else LAN)
  magic admin-token             -- reveal the separate admin token (system commands, reboot)
  magic set-sudo-password       -- cache a sudo password locally so root commands can run
    remotely (phone or desktop chat) without a monitor. Verified against real sudo before
    being cached; never sent over the network. (also: magic clear-sudo-password)
  magic list-snapshots          -- list BTRFS snapshots (via snapper)
  magic rollback-to <number>    -- roll back to a snapshot and reboot (requires sudo
    password cached via set-sudo-password)
  magic build <name> "<what to build>" [--apply] [--test] [--dir=<path>]
    [--reviewer-a=NAME] [--reviewer-b=NAME]
    Builds a NEW project from scratch (or extends an existing one) in ~/Downloads/<name>/
    (or --dir=<path> for somewhere else) -- same propose -> two-reviewer-approve -> commit
    pipeline as `magic improve`, just retargeted at a brand new folder instead of Magic's
    own repo. That folder becomes its own git repo (auto-init'd), so every build is a
    discrete, revertible commit, same safety guarantee as a self-edit. Without --apply,
    only previews the proposed diff. A successful build is also logged to Magic's own
    data/learning_log.jsonl, so repeated use is meant to
    make it better at this over time. Reachable from regular chat too, e.g. "build me a
    bash script that backs up my Documents folder" -- same reviewer gate either way.
  magic research "<goal>" [--rounds=N] [--target=N] [--pressure=0-4] [--constraints="..."]
    Generate -> adversarial critique -> refine, until the score stops improving.
    Also: --queue (add to the background queue), --daemon (work it continuously), --status.
  magic update-check             -- checks pending pacman updates (via checkupdates,
    never modifies anything) against Manjaro's own forum "Stable Update" thread for known
    issues affecting those specific packages. Advisory only -- never runs the actual
    update. Needs pacman-contrib installed (`sudo pacman -S pacman-contrib`).

Or directly: python main.py <command> ...
"""
import argparse
import asyncio
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Optional

from magic_core.registry import ModelRegistry
from magic_core.router import Router
from magic_core import actions
from magic_core import intent
from magic_core import history
from magic_core import self_improve
from magic_core.magic import reply as magic_reply
from magic_core import model_scan
from magic_core import script_edit
from magic_core import server
from magic_core import hf_hub
from magic_core import root_exec
from magic_core import snapshots as snapshots_mod
from magic_core import update_check
from magic_core import research
from magic_core import build_project
from magic_core.pressure import PressureLevel
from magic_core.process_lock import git_mutation_lock, AlreadyRunning

try:
    from dotenv import load_dotenv
    load_dotenv()  # loads a .env file in the current directory if one exists
except ImportError:
    pass  # optional -- falls back to whatever's already in the shell environment

CONFIG_PATH = "config/models.yaml"
PROJECT_ROOT = "."
DEFAULT_SCAN_DIR = "~/Downloads"

# `magic distill` self-restart tuning -- see distill.run_distillation's
# docstring for why this exists (confirmed-by-testing memory degradation
# after many sequential local-model loads in one process on this 8GB/
# 7.5GB-RAM box). 5 real attempts/process is conservative headroom under
# the ~13-14 that were observed to start failing; 20 restarts is a
# generous cap for a 40-prompt batch (well beyond the ~8 actually needed)
# so a genuinely stuck run still stops instead of looping forever.
DISTILL_RESTART_AFTER = 5
DISTILL_MAX_RESTARTS = 20


def _throttle_foreground_serve():
    """Keep foreground `magic serve` responsive (especially during GGUF
    reloads and Hydra swaps, where `ionice -c 3` stalls mmap reads) while
    still leaving normal-priority Desktop/Jellyfin media workloads headroom."""
    try:
        os.nice(5)
    except OSError:
        pass
    try:
        subprocess.run(["ionice", "-c", "2", "-n", "6", "-p", str(os.getpid())], check=False)
    except FileNotFoundError:
        pass


def _throttle_background_work():
    """Lowest CPU (nice 19) and I/O (ionice idle class) scheduling priority
    for the calling process -- confirmed by real incident, not theory: a
    `magic distill` run alone pushed load average past 11 on this
    4-core box and visibly starved the Jellyfin server running alongside
    it. Called at the start of heavy batch commands so they still finish, just only using CPU/disk the desktop
    isn't otherwise asking for, instead of competing with it. Survives
    distill's own os.execv self-restart (nice/ionice are process
    scheduling attributes, not something exec resets). Best-effort: a
    missing `ionice` binary or a sandboxed/restricted environment that
    refuses os.nice() shouldn't stop the actual work, just leave it
    unthrottled."""
    try:
        os.nice(19)
    except OSError:
        pass
    try:
        subprocess.run(["ionice", "-c", "3", "-p", str(os.getpid())], check=False)
    except FileNotFoundError:
        pass


def cmd_models(directory: str):
    directory = directory or DEFAULT_SCAN_DIR
    found = model_scan.find_gguf_files(directory)
    if not found:
        print(f"No .gguf files found in {directory}")
        return

    config_text = open(CONFIG_PATH).read()
    registered = model_scan.already_registered_paths(config_text)
    taken_names = model_scan.existing_model_names(config_text)

    print(f"Found {len(found)} .gguf file(s) in {directory}:\n")
    for i, f in enumerate(found, start=1):
        size = model_scan.human_size(f.stat().st_size)
        tag = "  [already added]" if str(f.resolve()) in registered else ""
        print(f"  {i}. {f.name}  ({size}){tag}")

    print()
    choice = input("Add which ones? (comma-separated numbers, 'all', or blank to cancel): ").strip()
    if not choice:
        print("Cancelled -- nothing added.")
        return

    if choice.lower() == "all":
        indices = list(range(1, len(found) + 1))
    else:
        try:
            indices = [int(x.strip()) for x in choice.split(",") if x.strip()]
        except ValueError:
            print("Couldn't parse that -- use numbers like '1,3' or 'all'.")
            return

    blocks = []
    added_names = []
    for i in indices:
        if i < 1 or i > len(found):
            print(f"Skipping {i} -- out of range.")
            continue
        f = found[i - 1]
        resolved = str(f.resolve())
        if resolved in registered:
            print(f"Skipping {f.name} -- already registered.")
            continue
        base_name = model_scan.slugify(f.name)
        name = model_scan.unique_name(base_name, taken_names)
        taken_names.add(name)
        blocks.append(model_scan.build_entry_block(name, resolved, f.stem))
        added_names.append(name)

    if not blocks:
        print("Nothing new to add.")
        return

    model_scan.insert_entries(CONFIG_PATH, blocks)
    for name in added_names:
        model_scan.add_to_flow_list(CONFIG_PATH, "consult_models", name)
    print(f"\nAdded to {CONFIG_PATH}: {', '.join(added_names)}")
    print("Also added to magic's consult_models, so he'll actually reach for these when uncertain.")
    print("Run `python main.py list` to confirm, and adjust chat_format per model if needed.")


def cmd_models_hf(query: str):
    print(f"Searching Hugging Face for: {query}\n")
    try:
        results = hf_hub.search_models(query, limit=8)
    except Exception as e:
        print(f"Search failed: {e}")
        return

    if not results:
        print("No GGUF repos found for that search.")
        return

    for i, r in enumerate(results, start=1):
        print(f"  {i}. {r['id']}  ({r['downloads']} downloads, {r['likes']} likes)")

    print()
    choice = input("Which repo? (number, or blank to cancel): ").strip()
    if not choice:
        print("Cancelled.")
        return
    try:
        repo = results[int(choice) - 1]["id"]
    except (ValueError, IndexError):
        print("Not a valid choice.")
        return

    print(f"\nFetching file list for {repo}...\n")
    try:
        files = hf_hub.list_gguf_files(repo)
    except Exception as e:
        print(f"Couldn't list files: {e}")
        return

    if not files:
        print("No .gguf files found in that repo.")
        return

    for i, f in enumerate(files, start=1):
        print(f"  {i}. {f['filename']}  ({model_scan.human_size(f['size'])})")

    print()
    file_choice = input("Which file (quantization)? (number, or blank to cancel): ").strip()
    if not file_choice:
        print("Cancelled.")
        return
    try:
        chosen = files[int(file_choice) - 1]
    except (ValueError, IndexError):
        print("Not a valid choice.")
        return

    dest_dir = Path(PROJECT_ROOT) / "models"
    dest_path = dest_dir / chosen["filename"]
    print(f"\nDownloading to {dest_path} ...")

    last_pct = [-1]
    def progress(downloaded, total):
        if total:
            pct = int(downloaded * 100 / total)
            if pct != last_pct[0] and pct % 10 == 0:
                print(f"  {pct}%")
                last_pct[0] = pct

    try:
        hf_hub.download_file(repo, chosen["filename"], str(dest_path), progress_callback=progress)
    except Exception as e:
        print(f"Download failed: {e}")
        return

    config_text = open(CONFIG_PATH).read()
    taken_names = model_scan.existing_model_names(config_text)
    base_name = model_scan.slugify(chosen["filename"])
    name = model_scan.unique_name(base_name, taken_names)
    block = model_scan.build_entry_block(name, str(dest_path.resolve()), chosen["filename"])
    model_scan.insert_entries(CONFIG_PATH, [block])
    model_scan.add_to_flow_list(CONFIG_PATH, "consult_models", name)

    print(f"\nDownloaded and added as '{name}'.")
    print("Also added to magic's consult_models, so he'll actually reach for this when uncertain.")
    print("Run `magic list` to confirm, and check chat_format matches this model's template.")


def cmd_remove():
    config_text = open(CONFIG_PATH).read()
    entries = model_scan.list_all_entries(config_text)
    if not entries:
        print("No models registered.")
        return

    print("Registered models:\n")
    for i, e in enumerate(entries, start=1):
        refs = model_scan.persona_references(config_text, e["name"])
        tag = f"  [used by magic: {', '.join(refs)}]" if refs else ""
        print(f"  {i}. {e['name']} ({e['type']}){tag}")

    print()
    choice = input("Remove which one(s)? (comma-separated numbers, or blank to cancel): ").strip()
    if not choice:
        print("Cancelled -- nothing removed.")
        return

    try:
        indices = [int(x.strip()) for x in choice.split(",") if x.strip()]
    except ValueError:
        print("Couldn't parse that -- use numbers like '1' or '1,3'.")
        return

    for i in indices:
        if i < 1 or i > len(entries):
            print(f"Skipping {i} -- out of range.")
            continue
        name = entries[i - 1]["name"]

        refs = model_scan.persona_references(config_text, name)
        if refs:
            confirm = input(
                f"'{name}' is used by magic's {', '.join(refs)} -- "
                f"removing it will also clean it out of those list(s). Remove anyway? (y/N): "
            ).strip().lower()
            if confirm != "y":
                print(f"Skipped {name}.")
                continue

        ok, err = model_scan.remove_model_and_clean_persona(CONFIG_PATH, name)
        if ok:
            print(f"Removed {name}.")
            config_text = open(CONFIG_PATH).read()  # refresh for subsequent iterations
        else:
            print(f"Did NOT remove {name}: {err}")


def cmd_model_edit(name: str, field: Optional[str], value: Optional[str]):
    """Deliberately non-interactive (no input() prompts) -- unlike the
    other model-management commands above, this one also needs to work
    as a single fire-and-forget shell command over the server's
    /admin/execute endpoint (e.g. triggered from the Android app's
    hologram head-slots), which has no stdin channel to prompt through."""
    if not field or not value:
        print('Usage: magic model-edit <name> --field=<field> --value=<value>')
        print(f"  fields: {sorted(model_scan.EDITABLE_FIELDS)}")
        return

    config_text = open(CONFIG_PATH).read()
    entries = {e["name"]: e for e in model_scan.list_all_entries(config_text)}
    old_value = entries.get(name, {}).get(field, "(unset)") if name in entries else None

    ok, err = model_scan.update_entry_field(CONFIG_PATH, name, field, value)
    if ok:
        print(f"'{name}'.{field}: {old_value!r} -> {value!r}")
    else:
        print(f"NOT edited: {err}")


async def cmd_set_sudo_password():
    import getpass
    password = getpass.getpass(
        "Desktop sudo password (verified against real sudo, cached locally only, "
        "never sent over the network): "
    )
    if not password:
        print("Cancelled -- nothing entered.")
        return
    ok, message = await root_exec.set_sudo_password(PROJECT_ROOT, password)
    print(message if ok else f"NOT saved: {message}")


def cmd_clear_sudo_password():
    root_exec.clear_sudo_password(PROJECT_ROOT)
    print("Cleared the cached sudo password.")


async def cmd_list_snapshots():
    ok, result = await snapshots_mod.list_snapshots(PROJECT_ROOT)
    if not ok:
        print(f"Couldn't list snapshots: {result}")
        return
    if not result:
        print("No snapshots found.")
        return
    for s in result:
        print(f"  {s['number']}  {s['date']}  {s['description']}")


async def cmd_rollback_to(number: str, skip_confirm: bool = False):
    if not skip_confirm:
        confirm = input(f"Roll back to snapshot {number} and reboot NOW? (y/N): ").strip().lower()
        if confirm != "y":
            print("Cancelled.")
            return
    ok, message = await snapshots_mod.rollback_to(number, PROJECT_ROOT)
    print(message)


def cmd_update_check():
    result = update_check.run_check()
    if not result["ok"]:
        print(result["error"])
        return
    print(result["summary"])


async def cmd_list(registry: ModelRegistry):
    print("Registered models:")
    for name in registry.names():
        b = registry.get(name)
        tag = " <- talk to this one" if b.info.kind == "persona" else ""
        print(f"  - {name} ({b.info.kind}) {b.info.notes}{tag}")


async def cmd_research(
    registry: ModelRegistry,
    router: Router,
    goal: str,
    max_rounds: int,
    target_score: float,
    pressure_level: int,
    constraints: str,
):
    model_names = [n for n in registry.names() if registry.get(n).info.kind != "persona"]
    if not model_names:
        print("No non-persona models registered -- nothing to run the loop with.")
        return

    print(f"Running until convergence: {goal}")
    print(f"Models: {', '.join(model_names)} (generator rotates, critic is always a different one)")
    print(f"Max {max_rounds} rounds, target {target_score:.0f}/100, pressure {PressureLevel(pressure_level).name}\n")

    def show(attempt: research.Attempt):
        print(
            f"  round {attempt.round}: {attempt.score:5.1f}/100  "
            f"[{attempt.generated_by} -> {attempt.critiqued_by}, "
            f"pressure {PressureLevel(attempt.pressure_level).name}, {attempt.elapsed_seconds:.0f}s]"
        )
        if attempt.fix_next:
            print(f"      next: {attempt.fix_next}")

    result = await research.run_loop(
        router, goal, model_names,
        constraints=constraints,
        max_rounds=max_rounds,
        target_score=target_score,
        base_pressure=pressure_level,
        progress=show,
    )

    print(f"\n{result.converged_reason} -- best {result.score:.0f}/100 after {result.rounds_run} round(s), {result.total_seconds:.0f}s\n")
    print("=== Result ===")
    print(result.content)
    research.record_result(PROJECT_ROOT, result)
    print(f"\n(saved to data/research_results.jsonl)")


async def cmd_research_daemon(registry: ModelRegistry, router: Router):
    model_names = [n for n in registry.names() if registry.get(n).info.kind != "persona"]
    if not model_names:
        print("No non-persona models registered -- nothing to run the loop with.")
        return
    print(f"Working data/research_queue.jsonl continuously. Ctrl+C to stop.")
    print(f"Models: {', '.join(model_names)}\n")

    def announce(result: research.LoopResult):
        print(f"  done: {result.goal[:60]!r} -> {result.score:.0f}/100 ({result.converged_reason})")

    try:
        await research.run_daemon(router, PROJECT_ROOT, model_names, on_result=announce)
    except KeyboardInterrupt:
        print("\nStopped.")


def cmd_research_status():
    entries = research.read_queue(PROJECT_ROOT)
    if not entries:
        print("Queue is empty. Add something with: magic research --queue \"<goal>\"")
        return
    counts: dict[str, int] = {}
    for e in entries:
        counts[e.get("status", "?")] = counts.get(e.get("status", "?"), 0) + 1
    print("  ".join(f"{k}: {v}" for k, v in sorted(counts.items())))
    print()
    for e in entries[-20:]:
        score = f"  {e['score']:.0f}/100" if e.get("score") is not None else ""
        print(f"  [{e.get('status','?'):8}] {e.get('goal','')[:70]}{score}")


async def _handle_cli_action(
    registry: ModelRegistry,
    router: Router,
    message: str,
    pending_confirmations,
    key: str,
) -> Optional[str]:
    """Mirror of server.py's _handle_possible_action for the terminal.

    Returns the text to print, or None to let the message be handled as
    ordinary conversation. Both call the same intent/actions modules, so
    talking to Magic in the terminal and talking to it from the phone
    behave identically -- that's the point."""
    pending = pending_confirmations.get(key)
    if pending is not None:
        if intent.is_negative(message):
            pending_confirmations.clear(key)
            return "Alright, left it alone."
        if intent.is_affirmative(message):
            pending_confirmations.clear(key)
            result = await actions.execute(pending, router, registry, PROJECT_ROOT)
            return result["answer"]
        pending_confirmations.clear(key)

    from magic_core import act_mode as _act_mode
    detected = await intent.classify(router, "magic", message,
                                     act_mode=_act_mode.is_on(PROJECT_ROOT))
    if detected.is_chat:
        return None

    prepared, question = actions.prepare(detected, PROJECT_ROOT)
    if question:
        return question

    if not prepared.needs_confirmation:
        result = await actions.execute(prepared, router, registry, PROJECT_ROOT)
        answer = result["answer"]

        # Same chaining as server.py's _handle_possible_action: finding
        # real pending updates converges "check for updates" and "update
        # my computer" into one flow instead of needing a second,
        # differently-worded request.
        if prepared.action == "update_check" and result.get("ok") and result.get("pending_updates"):
            apply_intent = intent.Intent(
                action="apply_updates",
                args={"pending": result["pending_updates"]},
                confidence=1.0,
                needs_confirmation=True,
            )
            apply_intent.confirmation_prompt = intent._confirmation_text(apply_intent, "")
            pending_confirmations.put(key, apply_intent)
            answer = f"{answer}\n\n{apply_intent.confirmation_prompt}"

        return answer

    pending_confirmations.put(key, prepared)
    return prepared.confirmation_prompt


async def cmd_chat(registry: ModelRegistry, router: Router, model_name: str):
    backend = registry.get(model_name)
    is_persona = backend.info.kind == "persona"
    pending_confirmations = intent.PendingConfirmations()
    # n_ctx of the actual model this CLI session is talking to (not
    # necessarily the persona's primary -- `magic chat <any model>`
    # works here), so the render budget matches whichever context
    # window this conversation is really going into. See history.py's
    # _render_budget().
    conversation_history = history.ConversationHistory(
        PROJECT_ROOT, primary_n_ctx=getattr(backend, "n_ctx", None),
    )
    CONVERSATION_KEY = "cli"

    print(f"Chatting with {model_name}. Ctrl+C to quit.\n")
    while True:
        try:
            user_input = input("you> ")
        except (KeyboardInterrupt, EOFError):
            print()
            break

        # "clear the conversation" wipes this thread; kept until told to.
        if is_persona and history.is_clear_command(user_input):
            conversation_history.clear(CONVERSATION_KEY)
            print(f"{model_name}> Cleared -- fresh start.\n")
            continue

        # Same natural-language action routing the phone gets over
        # /chat -- "check for updates" or "fix my backup script" work
        # here too, no slash commands (see magic_core/intent.py).
        if is_persona:
            handled = await _handle_cli_action(
                registry, router, user_input, pending_confirmations, CONVERSATION_KEY,
            )
            if handled is not None:
                print(f"{model_name}> {handled}\n")
                continue

        if is_persona:
            fb = next(iter(getattr(backend, "fallbacks", []) or []), None) or registry.get("gemini")
            result = await magic_reply.answer(
                backend, user_input, str(PROJECT_ROOT),
                history=conversation_history.render(CONVERSATION_KEY), fallback=fb,
            )
            conversation_history.record(CONVERSATION_KEY, user_input, result.get("answer", ""))
            print(f"{model_name}> {result['answer']}")
            if result.get("source") and result["source"] not in ("magic", model_name):
                print(f"   (local model came up short -- answered via {result['source']})")
            print()
        else:
            result = await router.route(model_name, user_input)
            if result.ok:
                print(f"{model_name}> {result.text}\n")
            else:
                print(f"{model_name}> [error: {result.error}]\n")


async def cmd_broadcast(router: Router, model_names: list[str], prompt: str):
    results = await router.broadcast(model_names, prompt)
    for name, res in results.items():
        print(f"\n=== {name} ===")
        print(res.text if res.ok else f"[error: {res.error}]")


async def cmd_plan(router: Router, model_names: list[str], task: str):
    output = await router.plan_and_build(model_names, task)
    print("\n=== Merged Plan ===")
    for step in output["plan"]:
        print(f"  [{step.get('id')}] ({step.get('assigned_to')}) {step.get('task')}")
    print("\n=== Results ===")
    for r in output.get("results", []):
        print(f"\n--- Step {r['step_id']} ({r['model']}) ---")
        print(r["output"])


async def cmd_improve(
    router: Router,
    model_names: list[str],
    goal: str,
    do_apply: bool,
    run_tests: bool,
    reviewer_a: str,
    reviewer_b: str,
    allow_consult_override: bool = False,
    consult_models: Optional[list[str]] = None,
    teach_on_failure: bool = False,
    teacher_model: str = "gemini",
    use_loop: Optional[bool] = None,
):
    from magic_core import build_loop
    loop_on = build_loop.enabled() if use_loop is None else bool(use_loop)
    if loop_on:
        if not do_apply:
            import shutil
            import subprocess
            import tempfile
            wt = tempfile.mkdtemp(prefix="magic-improve-loop-")
            try:
                r = subprocess.run(
                    ["git", "-C", PROJECT_ROOT, "worktree", "add", "--detach", "-q", wt, "HEAD"],
                    capture_output=True, text=True, timeout=60,
                )
                if r.returncode != 0:
                    shutil.copytree(
                        PROJECT_ROOT, wt, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", "venv", ".venv", "models", "*.gguf"),
                    )
                res = await build_loop.run_build_loop(
                    router, wt, goal, model_names,
                    mode="self_improve",
                    reviewer_a=reviewer_a, reviewer_b=reviewer_b,
                    teacher_model=teacher_model, run_tests=run_tests, skip_review=True,
                )
                print(res.render_trace())
                if res.combined_diff.strip():
                    print("\n=== Combined diff ===\n" + res.combined_diff)
                print("\n(dry run in isolated worktree -- rerun with --apply to commit to this repo)")
            finally:
                subprocess.run(
                    ["git", "-C", PROJECT_ROOT, "worktree", "remove", "--force", wt],
                    capture_output=True, text=True, timeout=30,
                )
                shutil.rmtree(wt, ignore_errors=True)
            return

        result = await self_improve.run_self_edit(
            router, PROJECT_ROOT, goal, model_names,
            reviewer_a=reviewer_a, reviewer_b=reviewer_b, run_tests=run_tests,
            allow_consult_override=allow_consult_override, consult_models=consult_models,
            teach_on_failure=teach_on_failure, teacher_model=teacher_model,
            use_build_loop=True,
        )
        print(result.get("trace") or result.get("reason") or "build loop finished")
        return

    print(f"Asking {', '.join(model_names)} to propose changes for: {goal}\n")
    patch, used_teacher = await self_improve.propose_with_retry_and_teacher(
        router, model_names, goal, PROJECT_ROOT, teacher_model,
    )
    if used_teacher:
        print(f"(local model couldn't produce a working diff after retrying -- {teacher_model} stepped in; logged as teaching material)")
    print("=== Proposed diff ===")
    print(patch)

    if not do_apply:
        print("\n(dry run -- rerun with --apply to actually apply this patch)")
        return

    print(f"\n=== Review gate: {reviewer_a} then {reviewer_b} must both approve ===")
    result = await self_improve.run_self_edit(
        router, PROJECT_ROOT, goal, model_names,
        reviewer_a=reviewer_a, reviewer_b=reviewer_b, run_tests=run_tests,
        allow_consult_override=allow_consult_override, consult_models=consult_models,
        teach_on_failure=teach_on_failure, teacher_model=teacher_model,
        patch=patch, used_teacher=used_teacher,
    )

    for r in result.get("review_history", []):
        verdict = "APPROVED" if r["approved"] else "REQUESTED CHANGES"
        print(f"  [{r['reviewer']}] {verdict}" + (f" -- {r['feedback']}" if r["feedback"] else ""))

    print("\n=== Result ===")
    if result["applied"] and result.get("committed"):
        print(f"Applied and committed: {result['commit_message']}")
        print(f"Files changed: {result['files_changed']}")
    elif result["applied"]:
        print(f"Applied but NOT committed -- {result.get('warning')}")
        print(f"Files changed: {result['files_changed']}")
    else:
        print(f"NOT applied: {result['reason']}")


class _DaemonRouterProxy:
    """Thin Router stand-in for CLI builds when `magic.service` is already holding
    the primary model in VRAM on 127.0.0.1:8765."""

    def __init__(self, base_url: str, token: str, registry: ModelRegistry):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.registry = registry

    async def route(self, model_name: str, prompt: str, system: Optional[str] = None, max_tokens: int = 4096):
        from magic_core.backends.base import GenerationResult

        payload = json.dumps({
            "model": model_name,
            "prompt": prompt,
            "system": system,
            "max_tokens": max_tokens,
        }).encode("utf-8")

        def _post():
            req = urllib.request.Request(
                f"{self.base_url}/internal/route",
                data=payload,
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=300) as resp:
                return json.loads(resp.read().decode("utf-8"))

        try:
            data = await asyncio.to_thread(_post)
            return GenerationResult(
                model=str(data.get("model") or model_name),
                text=str(data.get("text") or ""),
                error=data.get("error"),
            )
        except Exception as e:
            return GenerationResult(model=model_name, text="", error=str(e))


def _maybe_daemon_router(registry: ModelRegistry, router: Router) -> Router:
    """If `magic.service` is up and has a model loaded, route through it."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return router
    tok_path = Path(PROJECT_ROOT) / "data" / "server_token.txt"
    if not tok_path.is_file():
        return router
    try:
        tok = tok_path.read_text(encoding="utf-8").strip()
        if not tok:
            return router
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.DEFAULT_PORT}/status",
            headers={"Authorization": f"Bearer {tok}"},
        )
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            st = json.loads(resp.read().decode("utf-8"))
        if st.get("healthy") and st.get("model_loaded"):
            return _DaemonRouterProxy(f"http://127.0.0.1:{server.DEFAULT_PORT}", tok, registry)  # type: ignore[return-value]
    except Exception:
        pass
    return router


def parse_build_cli_args(argv: list[str]) -> Optional[dict]:
    """Parse `magic build` CLI args cleanly with flags accepted in any position."""
    parser = argparse.ArgumentParser(
        prog="magic build",
        description="Build a new project in ~/Downloads/<folder_name>/ (or --dir).",
    )
    parser.add_argument("--apply", action="store_true", help="Write files, compile/test, and commit.")
    parser.add_argument("--test", action="store_true", help="Run pytest after applying.")
    parser.add_argument("--loop", action="store_true", help="Use multi-stage build_loop.")
    parser.add_argument("--review", action="store_true", help="Run the two-reviewer gate before writing.")
    parser.add_argument("--dir", dest="target_dir", default=None, help="Override target directory.")
    parser.add_argument("--reviewer-a", dest="reviewer_a", default=None)
    parser.add_argument("--reviewer-b", dest="reviewer_b", default=None)
    parser.add_argument("positionals", nargs="*", help='[<folder_name>] "<goal>"')
    try:
        ns = parser.parse_intermixed_args(argv)
    except SystemExit as e:
        if e.code == 0:
            raise
        return None
    pos = [p for p in (ns.positionals or []) if p is not None]
    if not pos:
        parser.print_usage()
        print('Example: magic build --apply my-cli "Create a minimal Python CLI script"')
        return None
    if len(pos) == 1:
        goal = pos[0].strip()
        if not goal:
            parser.print_usage()
            return None
        name = build_project.derive_folder_name(goal)
    else:
        raw_name = pos[0]
        goal = " ".join(pos[1:]).strip()
        name = build_project.normalize_folder_name(raw_name)
        if not name:
            print(f"'{raw_name}' isn't a usable folder name -- path traversal is not allowed.")
            return None
        if not goal:
            parser.print_usage()
            return None
    return {
        "name": name,
        "goal": goal,
        "do_apply": bool(ns.apply),
        "run_tests": bool(ns.test),
        "use_loop": True if ns.loop else None,
        "skip_review": not (bool(ns.review) or bool(ns.reviewer_a) or bool(ns.reviewer_b)),
        "target_dir": ns.target_dir,
        "reviewer_a": ns.reviewer_a,
        "reviewer_b": ns.reviewer_b,
    }


async def cmd_build(
    registry: ModelRegistry,
    router: Router,
    name: str,
    goal: str,
    do_apply: bool,
    run_tests: bool,
    reviewer_a: str,
    reviewer_b: str,
    target_dir: Optional[str] = None,
    use_loop: Optional[bool] = None,
    skip_review: bool = True,
) -> bool:
    safe_name = build_project.normalize_folder_name(name)
    if not safe_name:
        print(f"'{name}' isn't a usable folder name -- letters, numbers, hyphens, underscores only.")
        return False
    target_root = target_dir or str(Path.home() / "Downloads" / safe_name)
    # Just the primary, not every registered model -- see the matching
    # comment in actions.py's build_project handler.
    primary_name = registry.primary_model_name()
    model_names = [primary_name] if primary_name else [
        n for n in registry.names() if registry.get(n).info.kind != "persona"
    ]
    router = _maybe_daemon_router(registry, router)

    from magic_core import build_loop
    loop_on = build_loop.enabled() if use_loop is None else bool(use_loop)
    if loop_on:
        if not do_apply:
            import shutil
            import tempfile
            wt = tempfile.mkdtemp(prefix="magic-build-preview-")
            try:
                if Path(target_root).exists():
                    shutil.copytree(
                        target_root, wt, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(".git", "__pycache__", "venv", ".venv"),
                    )
                res = await build_loop.run_build_loop(
                    router, wt, goal, model_names,
                    mode="build", magic_root=PROJECT_ROOT,
                    reviewer_a=reviewer_a, reviewer_b=reviewer_b,
                    run_tests=run_tests, skip_review=True,
                )
                print(res.render_trace())
                print("\n(dry run -- rerun with --apply to actually write this)")
            finally:
                shutil.rmtree(wt, ignore_errors=True)
            return True

        Path(target_root).mkdir(parents=True, exist_ok=True)
        result = await build_project.run_build(
            router, PROJECT_ROOT, target_root, goal, model_names,
            reviewer_a=reviewer_a, reviewer_b=reviewer_b, run_tests=run_tests,
            consult_models=registry.consult_models(), use_build_loop=True,
        )
        print(result.get("trace") or result.get("reason") or "build loop finished")
        return bool(result.get("applied", True))

    Path(target_root).mkdir(parents=True, exist_ok=True)

    bootstrap = build_project._is_bootstrap(target_root)
    label = "new project (whole files)" if bootstrap else "diff against existing project"
    print(f"Asking {', '.join(model_names)} to build: {goal}\nTarget: {target_root} ({label})\n")
    patch, used_teacher = await build_project.propose_with_retry_and_teacher(
        router, model_names, goal, target_root, "gemini",
    )
    if used_teacher:
        print("(local model couldn't produce a usable result after retrying -- gemini stepped in; logged as teaching material)")
    print(f"=== Proposed {label} ===")
    print(patch)

    if not do_apply:
        print("\n(dry run -- rerun with --apply to actually write this)")
        return True

    if not skip_review:
        print(f"\n=== Review gate: {reviewer_a} then {reviewer_b} must both approve ===")
    result = await build_project.run_build(
        router, PROJECT_ROOT, target_root, goal, model_names,
        reviewer_a=reviewer_a, reviewer_b=reviewer_b, run_tests=run_tests,
        consult_models=registry.consult_models(), patch=patch, used_teacher=used_teacher,
        skip_review=skip_review,
    )

    for r in result.get("review_history", []):
        verdict = "APPROVED" if r["approved"] else "REQUESTED CHANGES"
        print(f"  [{r['reviewer']}] {verdict}" + (f" -- {r['feedback']}" if r["feedback"] else ""))

    print("\n=== Result ===")
    v_cmd = result.get("verify_command")
    v_rc = result.get("verify_exit_code")
    v_art = result.get("artifact_path")
    v_fixes = int(result.get("fix_attempts") or 0)
    dep_target = result.get("deploy_target") or {}
    dep_note = ""
    if result.get("deployed"):
        dep_cont = dep_target.get("container") or dep_target.get("target_dir") or "target"
        dep_note = f"Deploy: {dep_cont} -> {'clean' if result.get('deploy_passed', True) else 'ERROR'}"
    if result.get("applied") and result.get("committed"):
        print(f"Built in {target_root} -- {result['commit_message']}")
        print(f"Files: {result['files_changed']}")
        if v_cmd and v_cmd != "(none)":
            print(f"Verify: {v_cmd} -> exit {v_rc} (fixes={v_fixes})")
        if v_art:
            print(f"Artifact: {v_art}")
        if dep_note:
            print(dep_note)
        return True
    elif result.get("applied"):
        print(f"Written but NOT committed -- {result.get('warning')}")
        if v_cmd and v_cmd != "(none)":
            print(f"Verify: {v_cmd} -> exit {v_rc} (fixes={v_fixes})")
        if v_art:
            print(f"Artifact: {v_art}")
        if dep_note:
            print(dep_note)
        return True
    else:
        print(f"NOT built: {result.get('reason')}")
        if v_cmd and v_cmd != "(none)":
            print(f"Verify: {v_cmd} -> exit {v_rc} (fixes={v_fixes})")
        if dep_note:
            print(dep_note)
        return False


async def cmd_auto_fix(registry: ModelRegistry, router: Router):
    goal = input("What should Magic add to its own code, or fix, or learn to do? ").strip()
    if not goal:
        print("Cancelled -- nothing to do.")
        return

    # Just the primary -- see tools.py's _tool_self_edit for why
    # (broadcasting to every registered model, incl. a VRAM-swapping
    # second local GGUF plus a merge call, is what had a real self-edit
    # test still running 20+ minutes in; fixed 2026-09-20).
    primary_name = registry.primary_model_name()
    model_names = [primary_name] if primary_name else [
        n for n in registry.names() if registry.get(n).info.kind != "persona"
    ]
    print(f"Using: {', '.join(model_names)}")
    from magic_core import tools as tools_mod
    reviewer_a, reviewer_b = tools_mod._review_models(
        tools_mod.ExecContext(router=router, registry=registry, project_root=str(PROJECT_ROOT)))
    run_tests_input = input("Also run pytest before committing? (y/N): ").strip().lower()
    override_input = input(
        f"If {reviewer_a}/{reviewer_b} don't both approve, allow the 4 local consult models "
        "to approve it instead if they unanimously agree? (y/N): "
    ).strip().lower()
    teach_input = input(
        "If the patch fails to compile or fails a test, ask gemini to explain the "
        "mistake and log the correction? (y/N): "
    ).strip().lower()

    # Reuses cmd_improve entirely -- auto-fix is a friendlier front door,
    # not a different, lighter-weight path. The two-reviewer gate always
    # applies first; the consult-consensus override and the teacher loop
    # are both opt-in per run, never silent.
    await cmd_improve(
        router, model_names, goal, do_apply=True, run_tests=(run_tests_input == "y"),
        reviewer_a=reviewer_a, reviewer_b=reviewer_b,
        allow_consult_override=(override_input == "y"),
        teach_on_failure=(teach_input == "y"), teacher_model="gemini",
        consult_models=registry.consult_models(),
    )


async def cmd_edit(registry: ModelRegistry, router: Router, path: str, problem: Optional[str]):
    refusal = script_edit.check_path_safety(path)
    if refusal:
        print(f"Refused: {refusal}")
        return

    resolved = Path(path).expanduser().resolve()
    if not resolved.exists() or not resolved.is_file():
        print(f"No such file: {resolved}")
        return

    if not problem:
        problem = input(f"What's wrong with {resolved.name}? ").strip()
        if not problem:
            print("Cancelled -- no problem description given.")
            return

    try:
        with git_mutation_lock(PROJECT_ROOT):
            # Same fix as self-edit/build_project (roadmap, 2026-09-20):
            # propose_fix broadcasts to every name it's given then merges
            # the proposals -- with the full registry that's N local-GGUF
            # VRAM swaps plus a merge call, the exact slowness bug that
            # made self-edit never complete.
            primary_name = registry.primary_model_name()
            model_names = [primary_name] if primary_name else [
                n for n in registry.names() if registry.get(n).info.kind != "persona"]
            print(f"Asking {', '.join(model_names)} to propose a fix for {resolved.name}...\n")

            new_content = await script_edit.propose_fix(router, model_names, str(resolved), problem)
            old_content = resolved.read_text()
            diff = script_edit.diff_preview(old_content, new_content, resolved.name)

            if not diff.strip():
                print("No changes proposed -- nothing to do.")
                return

            print("=== Proposed changes ===")
            print(diff)
            confirm = input("\nApply this fix? (y/N): ").strip().lower()
            if confirm != "y":
                print("Cancelled -- nothing changed.")
                return

            verify_command = input(
                "Optional: command to verify the fix (e.g. `bash -n script.sh`), or blank to skip: "
            ).strip() or None

            result = await script_edit.apply_fix(
                str(resolved), new_content, verify_command=verify_command,
                project_root=PROJECT_ROOT, problem=problem,
            )
            if result["applied"]:
                print(f"\nApplied. Original backed up to: {result['backup_path']}")
            else:
                print(f"\nNOT applied: {result['reason']}")
    except AlreadyRunning as e:
        print(f"\nNot starting -- {e}")


async def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return

    cmd = sys.argv[1]

    if cmd == "models":
        if len(sys.argv) > 2 and sys.argv[2] == "--hf":
            query = sys.argv[3] if len(sys.argv) > 3 else ""
            if not query:
                print('Usage: magic models --hf "search terms"')
                return
            cmd_models_hf(query)
            return
        directory = sys.argv[2] if len(sys.argv) > 2 else None
        cmd_models(directory)
        return

    if cmd == "remove":
        cmd_remove()
        return

    if cmd == "model-edit":
        if len(sys.argv) < 3:
            print('Usage: magic model-edit <name> --field=<field> --value=<value>')
            return
        model_name = sys.argv[2]
        field = value = None
        for arg in sys.argv[3:]:
            if arg.startswith("--field="):
                field = arg.split("=", 1)[1]
            elif arg.startswith("--value="):
                value = arg.split("=", 1)[1]
        cmd_model_edit(model_name, field, value)
        return

    if cmd == "set-sudo-password":
        await cmd_set_sudo_password()
        return

    if cmd == "clear-sudo-password":
        cmd_clear_sudo_password()
        return

    if cmd == "list-snapshots":
        await cmd_list_snapshots()
        return

    if cmd == "rollback-to":
        if len(sys.argv) < 3:
            print("Usage: magic rollback-to <number>")
            return
        await cmd_rollback_to(sys.argv[2])
        return

    if cmd == "update-check":
        cmd_update_check()
        return

    registry = ModelRegistry.from_yaml(CONFIG_PATH)
    router = Router(registry)

    try:
        if cmd == "list":
            await cmd_list(registry)
        elif cmd == "magic":
            # The unified command surface (MAGIC.md section 5): the same
            # /chat /build /fix /model the phone app sends as messages.
            from magic_core.magic.commands import dispatch, CommandContext, help_text
            if len(sys.argv) < 3:
                print(help_text()); return
            ctx = CommandContext(registry=registry, project_root=str(PROJECT_ROOT),
                                 config_path=CONFIG_PATH, router=router)
            res = await dispatch(" ".join(sys.argv[2:]), ctx)
            print(res.get("answer", ""))
        elif cmd == "chat":
            await cmd_chat(registry, router, sys.argv[2])
        elif cmd == "broadcast":
            models = sys.argv[2].split(",")
            await cmd_broadcast(router, models, sys.argv[3])
        elif cmd == "plan":
            models = sys.argv[2].split(",")
            await cmd_plan(router, models, sys.argv[3])
        elif cmd == "improve":
            models = sys.argv[2].split(",")
            goal = sys.argv[3]
            extra_args = sys.argv[4:]
            do_apply = "--apply" in extra_args
            run_tests = "--test" in extra_args
            allow_consult_override = "--allow-consult-override" in extra_args
            teach_on_failure = "--teach-on-failure" in extra_args
            use_loop = True if "--loop" in extra_args else None
            # Defaults matching tools.py's _review_models(): gpt-oss-20b/
            # deepseek-r1-distill-8b were pruned from config/models.yaml
            # in the 5-model migration and no longer exist -- using them
            # as a default here would hard-error the whole command
            # unless a caller always remembers to override both with
            # --reviewer-a=/--reviewer-b=.
            from magic_core import tools as tools_mod
            reviewer_a, reviewer_b = tools_mod._review_models(
                tools_mod.ExecContext(router=router, registry=registry, project_root=str(PROJECT_ROOT)))
            teacher_model = "gemini"
            for arg in extra_args:
                if arg.startswith("--reviewer-a="):
                    reviewer_a = arg.split("=", 1)[1]
                elif arg.startswith("--reviewer-b="):
                    reviewer_b = arg.split("=", 1)[1]
                elif arg.startswith("--teacher="):
                    teacher_model = arg.split("=", 1)[1]
            await cmd_improve(
                router, models, goal, do_apply, run_tests, reviewer_a, reviewer_b,
                allow_consult_override=allow_consult_override,
                consult_models=registry.consult_models(),
                teach_on_failure=teach_on_failure, teacher_model=teacher_model,
                use_loop=use_loop,
            )
        elif cmd == "research":
            extra = sys.argv[2:]
            if "--daemon" in extra:
                await cmd_research_daemon(registry, router)
            elif "--status" in extra:
                cmd_research_status()
            else:
                positional = [a for a in extra if not a.startswith("--")]
                goal = positional[0] if positional else ""
                if not goal:
                    print('Usage: magic research "<goal>" [--rounds=N] [--target=N] [--pressure=0-4] [--constraints="..."]')
                    print('       magic research --queue "<goal>"   -- add to the background queue')
                    print('       magic research --daemon           -- work the queue continuously')
                    print('       magic research --status           -- show the queue')
                    return
                max_rounds = research.DEFAULT_MAX_ROUNDS
                target = research.DEFAULT_TARGET_SCORE
                level = int(PressureLevel.MEDIUM)
                constraints = ""
                for arg in extra:
                    if arg.startswith("--rounds="):
                        max_rounds = int(arg.split("=", 1)[1])
                    elif arg.startswith("--target="):
                        target = float(arg.split("=", 1)[1])
                    elif arg.startswith("--pressure="):
                        level = max(0, min(4, int(arg.split("=", 1)[1])))
                    elif arg.startswith("--constraints="):
                        constraints = arg.split("=", 1)[1]
                if "--queue" in extra:
                    research.queue_task(
                        PROJECT_ROOT, goal,
                        max_rounds=max_rounds, target_score=target,
                        pressure=level, constraints=constraints,
                    )
                    print(f"Queued. Run `magic research --daemon` to work through it.")
                else:
                    await cmd_research(registry, router, goal, max_rounds, target, level, constraints)
        elif cmd == "build":
            parsed = parse_build_cli_args(sys.argv[2:])
            if parsed is None:
                sys.exit(2)
            from magic_core import tools as tools_mod
            reviewer_a, reviewer_b = tools_mod._review_models(
                tools_mod.ExecContext(router=router, registry=registry, project_root=str(PROJECT_ROOT)))
            if parsed["reviewer_a"]:
                reviewer_a = parsed["reviewer_a"]
            if parsed["reviewer_b"]:
                reviewer_b = parsed["reviewer_b"]
            ok = await cmd_build(
                registry, router,
                parsed["name"], parsed["goal"],
                parsed["do_apply"], parsed["run_tests"],
                reviewer_a, reviewer_b,
                parsed["target_dir"],
                use_loop=parsed["use_loop"],
                skip_review=parsed["skip_review"],
            )
            if not ok:
                sys.exit(1)
        elif cmd == "auto-fix":
            await cmd_auto_fix(registry, router)
        elif cmd == "edit":
            path = sys.argv[2]
            problem = sys.argv[3] if len(sys.argv) > 3 else None
            await cmd_edit(registry, router, path, problem)
        elif cmd == "serve":
            # Foreground chat/swap latency matters, so run `serve` at mild
            # CPU/I/O priority rather than idle nice 19 / ionice -c 3 (which
            # stalled GGUF reloads), while still giving Jellyfin normal-prio headroom.
            _throttle_foreground_serve()
            port = int(sys.argv[2]) if len(sys.argv) > 2 else server.DEFAULT_PORT
            server.serve(registry, router, PROJECT_ROOT, port=port)
        elif cmd == "safe-mode":
            # Start Magic with every extra off (local plugins, chat loops):
            # a known-good baseline to answer and help you fix a bad change.
            os.environ["MAGIC_SAFE_MODE"] = "1"
            os.environ["MAGIC_LOOPS"] = "0"
            print("Starting Magic in SAFE MODE: local plugins and chat loops are off.", flush=True)
            _throttle_foreground_serve()
            port = int(sys.argv[2]) if len(sys.argv) > 2 else server.DEFAULT_PORT
            server.serve(registry, router, PROJECT_ROOT, port=port)
        elif cmd == "adb-audit":
            from magic_core import adb_audit
            hours = float(sys.argv[2]) if len(sys.argv) > 2 else 24.0
            print(adb_audit.audit(hours)[0])
        elif cmd == "selfcheck":
            from magic_core import selfcheck
            _reg, _msg = selfcheck.compare(os.path.join(PROJECT_ROOT, "bench"),
                                           sys.argv[2] if len(sys.argv) > 2 else None)
            print(_msg)
            sys.exit(1 if _reg else 0)
        elif cmd == "guard":
            from magic_core import guard
            if len(sys.argv) > 2 and sys.argv[2] == "accept":
                print(guard.accept(PROJECT_ROOT))
            else:
                text, _found = guard.run(PROJECT_ROOT, full="--full" in sys.argv[2:])
                print(text)
        elif cmd == "contradictions":
            from magic_core import contradiction
            print(contradiction.report(contradiction.scan(PROJECT_ROOT)))
        elif cmd == "self-audit":
            from magic_core import self_audit
            print(self_audit.run(PROJECT_ROOT))
        elif cmd == "skill-collisions":
            from magic_core.magic import skill_collision
            from magic_core.magic.store import Store
            print(skill_collision.report(
                skill_collision.collisions(Store(PROJECT_ROOT).read_skills())))
        elif cmd == "skill-dedupe":
            from magic_core.magic import skill_collision
            apply = "--apply" in sys.argv[2:]
            r = skill_collision.dedupe(PROJECT_ROOT, apply=apply)
            for p in r["plan"]:
                print(f"  keep {p['keep']!r}, retire {p['merge']}")
            verb = "retired" if apply else "would retire (use --apply)"
            print(f"{r['merged']} duplicate card(s) {verb}; {r['groups']} group(s).")
        elif cmd == "mine-skills":
            from magic_core.magic import skill_mining
            from magic_core.magic.store import Store
            print(skill_mining.report(
                skill_mining.suggest(PROJECT_ROOT, Store(PROJECT_ROOT).read_skills())))
        elif cmd == "fuzz-crashes":
            from magic_core.magic import fuzz_state
            tgt = sys.argv[2] if len(sys.argv) > 2 else ""
            print(fuzz_state.summary(tgt) if tgt else "usage: magic fuzz-crashes <target>")
        elif cmd == "error-ledger":
            from magic_core import error_ledger
            print(error_ledger.summary(PROJECT_ROOT))
        elif cmd == "mcp-tools":
            from magic_core import mcp_bridge
            n = mcp_bridge.register_all(PROJECT_ROOT)
            reg = mcp_bridge.list_registered()
            if not reg:
                print("No MCP servers configured. Add data/mcp_servers.json "
                      "(a list of {name, command, args, read_only}).")
            else:
                for _srv, _tools in reg.items():
                    print(f"{_srv}: " + ", ".join(t for t in _tools if t))
                print(f"({n} MCP tool(s) registered)")
            mcp_bridge.shutdown()
        elif cmd == "forge-tools":
            from magic_core import tool_forge
            rows = tool_forge.list_forged(PROJECT_ROOT)
            if not rows:
                print("No forged tools. Create one: magic forge <name> <desc> <codefile.py>")
            for _t in rows:
                print(f"forged_{_t['name']} [{_t['capability']}] -- {_t['description']}")
            from magic_core import forge_lifecycle as _fl
            _st = _fl.summary(PROJECT_ROOT)
            if rows and _st != "no forged tools":
                print("-- lifecycle --"); print(_st)
        elif cmd == "forge":
            from magic_core import tool_forge
            if len(sys.argv) < 5:
                print("usage: magic forge <name> <description> <codefile.py> [--unsafe]")
            else:
                _name, _desc, _cf = sys.argv[2], sys.argv[3], sys.argv[4]
                _unsafe = "--unsafe" in sys.argv[5:]
                try:
                    _code = open(_cf).read()
                except OSError as _e:
                    print(f"cannot read {_cf}: {_e}"); _code = None
                if _code is not None:
                    _r = tool_forge.forge(_name, _desc, _code, root=PROJECT_ROOT, allow_unsafe=_unsafe)
                    print(f"forged {_name}" if _r["ok"] else f"refused: {_r['error']}")
        elif cmd == "forge-test":
            import json as _json
            from magic_core import tool_forge
            if len(sys.argv) < 3:
                print("usage: magic forge-test <name> [json-args]")
            else:
                _a = _json.loads(sys.argv[3]) if len(sys.argv) > 3 else {}
                _out = await tool_forge.run_forged(sys.argv[2], _a, PROJECT_ROOT)
                print(_json.dumps(_out))
        elif cmd == "forge-rm":
            from magic_core import tool_forge
            if len(sys.argv) < 3:
                print("usage: magic forge-rm <name>")
            else:
                print("removed" if tool_forge.remove(sys.argv[2], PROJECT_ROOT) else "not found")
        elif cmd == "forge-pending":
            from magic_core import tool_forge
            rows = tool_forge.list_pending(PROJECT_ROOT)
            if not rows:
                print("Nothing pending approval.")
            for _t in rows:
                print(f"{_t['name']} -- {_t['description']}")
        elif cmd == "forge-approve":
            from magic_core import tool_forge
            if len(sys.argv) < 3:
                print("usage: magic forge-approve <name>")
            else:
                print("approved" if tool_forge.approve(PROJECT_ROOT, sys.argv[2]) else "not found")
        elif cmd == "forge-reject":
            from magic_core import tool_forge
            if len(sys.argv) < 3:
                print("usage: magic forge-reject <name>")
            else:
                print("rejected" if tool_forge.reject(PROJECT_ROOT, sys.argv[2]) else "not found")
        elif cmd == "forge-approval":
            from magic_core import tool_forge
            if len(sys.argv) > 2 and sys.argv[2] in ("on", "off"):
                tool_forge.set_approval(PROJECT_ROOT, sys.argv[2] == "on")
                print(f"forge approval {sys.argv[2]}")
            else:
                print("approval ON" if tool_forge.approval_required(PROJECT_ROOT) else "approval OFF")
        elif cmd == "recipes":
            from magic_core import recipes
            rows = recipes.list_recipes(PROJECT_ROOT)
            if not rows:
                print("No recipes. Add data/recipes/<name>.yaml.")
            for _r in rows:
                _flag = "" if _r["ok"] else "  [INVALID]"
                print(f"{_r['name']} [{_r['mode']}] " + "{" + ", ".join(_r["params"]) + "}"
                      + f" -- {_r['description']}{_flag}")
        elif cmd == "recipe":
            from magic_core import recipes
            if len(sys.argv) < 3:
                print("usage: magic recipe <name> key=val ...")
            else:
                _rec = recipes.load_recipe(PROJECT_ROOT, sys.argv[2])
                if not _rec:
                    print(f"no recipe {sys.argv[2]!r}")
                else:
                    _out = recipes.render(_rec, recipes.parse_args(sys.argv[3:]))
                    if _out["ok"]:
                        print(f"[mode: {_out['mode']}]\n{_out['prompt']}")
                    elif _out["missing"]:
                        print("missing: " + ", ".join(_out["missing"]))
                    else:
                        print("invalid: " + "; ".join(_out["errors"]))
        elif cmd == "context":
            from magic_core.magic import context_bundle
            seeds = [a for a in sys.argv[2:] if not a.startswith("-")]
            print(context_bundle.report(PROJECT_ROOT, seeds) if seeds
                  else "usage: magic context <file> [file...]")
        elif cmd == "android-check":
            from magic_core.magic import android_preflight
            adir = sys.argv[2] if len(sys.argv) > 2 and not sys.argv[2].startswith("-") else os.path.join(PROJECT_ROOT, "android")
            if "--fix" in sys.argv[2:]:
                for d in android_preflight.fix(adir):
                    print("fixed:", d)
            print(android_preflight.report(android_preflight.check(adir)))
        elif cmd == "pair":
            data_dir = Path(PROJECT_ROOT) / "data"
            token = server.get_or_create_token(data_dir)
            port = int(sys.argv[2]) if len(sys.argv) > 2 else server.DEFAULT_PORT
            host, where = server.pairing_host()
            print(f"Pairing over {where}. Scan this in the Magic app:\n")
            server.print_pairing_info(server.pairing_url(host, port, token))
            if where == "Tailscale":
                print("\nThe phone needs Tailscale on to reach this address, at home or away.")
            elif where == "LAN":
                print("\nThis is the home network address, so it only works on the same Wi-Fi.")
            print("This shows the token: don't paste it anywhere public.")
        elif cmd == "admin-token":
            data_dir = Path(PROJECT_ROOT) / "data"
            admin_token = server.get_or_create_admin_token(data_dir)
            print(f"Admin token: {admin_token}")
            print("Enter this manually in the Android app's Admin section --")
            print("it's never shown in the regular pairing QR/output, on purpose.")
        else:
            print(__doc__)
    finally:
        await registry.close_all()


if __name__ == "__main__":
    asyncio.run(main())
