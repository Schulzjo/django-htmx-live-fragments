---
name: next
description: Say what the maintainer does next in the initial implementation - open PRs to merge, sessions to start and in which order, what can run side by side, leftovers to clean up - from the state of the repository. Read only.
disable-model-invocation: true
---

Follow `.claude/next-steps.md`: read what it lists, and answer with its **Next for you**
block and nothing else before it but one line on where things stand (the open phase,
its PRs merged out of its total).

Change nothing: no edit, no commit, no `gh` write, no worktree removed. Where something is
unclear from the repository (a PR whose CI is still running, a branch with no PR), say so
in the block rather than guessing.
