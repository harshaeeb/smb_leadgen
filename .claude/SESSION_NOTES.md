# Session notes

Running log of what was decided and done in Claude Code sessions on this repo,
kept so a later session (same conversation resumed, or a fresh one after
context compression / a new container) can pick up without re-deriving
context. Append new entries at the top; don't rewrite old ones.

---

## 2026-08-26 — Installed the Superpowers plugin

**Ask:** "what is claude superpowers / install superpowers"

**Decision:** Installed [obra/superpowers](https://github.com/obra/superpowers)
(TDD, planning, code-review skills for Claude Code) at **project scope**,
not just user scope. Reasoning: this session runs in an ephemeral remote
container — a user-scope-only install (`~/.claude/settings.json`) vanishes
when the container is reclaimed. Project scope writes `.claude/settings.json`
into the repo itself, so it's committed and any future Claude Code session
opened on `smb_leadgen` gets Superpowers automatically, regardless of which
container runs it.

It isn't in the org's `SearchPlugins`/`ListPlugins` catalog (checked, no
match) — it's a community marketplace, added explicitly.

**Steps taken:**
1. `claude plugin marketplace add obra/superpowers-marketplace`
2. `claude plugin install superpowers@superpowers-marketplace` (user scope,
   session smoke-test)
3. `claude plugin install superpowers@superpowers-marketplace --scope project`
   → wrote `.claude/settings.json` (enabledPlugins + extraKnownMarketplaces)
4. Committed as `3d0cfad` ("Install Superpowers plugin for this project")
   and pushed to `origin/claude/claude-superpowers-mrmm44`.

**Status:** Done, pushed. No PR opened (wasn't asked to open one).

**Note for next session:** Superpowers enforces its own workflow (brainstorm
→ plan → TDD → review, often via subagents/git worktrees) on top of whatever
comes next — expect more clarifying questions and planning steps before code
changes on future tasks in this repo.
