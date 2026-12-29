# Revert Pointer

This file tracks the git state for safe editing.

## Current Branch
- `main` — active working branch

## Last Safe Commit
- `git rev-parse HEAD` — record this before major changes
- Always keep a working commit before UX overhauls

## How to Revert
```bash
# View last safe commit
git log --oneline -1

# Revert to last safe state
git reset --hard <safe_commit_hash>

# Or use git reflog to find previous states
git reflist
```

## Emergency Commands
```bash
# Save current state before major changes
git add .
git commit -m "SAFE_STATE_before_ux_overhaul_$(date +%Y%m%d)"

# List all commits to find safe state
git log --oneline --all

# Reset to any previous commit
git reset --hard <commit_hash>
```

## Branch Strategy
- **`main`** — working branch (this is it)
- Before major UX changes: create feature branch `git checkout -b ux-improvements-main`
- After changes: merge or cherry-pick what works
- Always keep `main` deployable