# AGENTS.md — standing rules for this repo

## Machine
- i3-10100 (4c/8t), 32 GB RAM (31 GiB usable), RTX 2070 Super (8 GB VRAM).
- Primary model: `gemma4-26b-a4b`.

## Git safety
- NEVER run `git add -A`, `git add .`, `git checkout -- .`, `git restore`, or
  `git reset --hard`. Stage explicit file paths only.
- NEVER touch or stage the 13 pre-existing unstaged files:
  - all 9 `data/magic/campaign_*.json`
  - `magic_core/_cpu_chat_worker.py`
  - `magic_core/backends/cpu_backend.py`
  - `tests/test_cpu_backend.py`
  - the unstaged `l3-8b-stheno-v3.2-cpu` hunk in `config/models.yaml`

## Off-limits unless explicitly instructed
- Private Mode: `local_plugins/private_chat.py`, `tests/test_private_features.py`,
  and the Private Mode Android screens.
- The systemd zoid timer schedule (4:00 AM / Thursday pause): never modify or reset.

## Commands
- Tests: `./scripts/heavy.sh venv/bin/pytest -n 4 -q --tb=short --ignore=tests/test_private_features.py`
  (live mode leaves `magic.service` up).
- Android APK: `./scripts/heavy.sh ./scripts/build_apk.sh` (warm Gradle daemon).

## Android UI
- The main chat screen uses only the 4-tab bottom bar (`Chats`, `Attach`, `Builds`,
  `Settings`). Never add duplicate top-bar or inline input-bar icons.

## This file
- Leave `AGENTS.md` unstaged. Ask before committing it, since it may be kept local-only.
