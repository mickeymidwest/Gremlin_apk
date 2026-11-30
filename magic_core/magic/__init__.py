"""Zoid -- Magic's harness.

Magic is the pilot (the model). Zoid is the harness/frame it runs in: memory,
tools, the skill system, and the improvement loop. Organoid is the four core
self-healing functions (persistent DNA, regenerative engine, multi-mind fusion,
resource governor). See MAGIC.md at the repo root for the spec this package
is built against.

Layout (built in order, see MAGIC.md section headings):
  types      -- plain dataclasses, JSON/YAML round-trip helpers
  store      -- YAML skill cards under data/skills/, JSON for the rest
  model      -- sync `complete()` adapter over magic_core.backends
  toolhost   -- shell + file tools with a path jail
  battle     -- one bounded attempt at a task (ReAct text protocol)
  reckoning  -- propose (new_skill / revise_skill / new_fact) -> gate
  lifecycle  -- candidate -> active -> deprecated
  verifier   -- the ONLY source of a battle outcome
  campaign   -- the resurrect -> battle -> reckon -> audit loop
"""
