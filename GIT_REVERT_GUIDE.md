# Git Revert Guide

## Safe Commit Already Created
- Commit: `33f4d68` — `SAFE_STATE_before_ux_overhaul`
- All 109 modified files captured
- 4 new files (FEATURE_MAP.md, OS_AGENT_GUIDE.md, REVERT_POINTER.md, ROVER_FEATURE_MAP.md)

## To Revert to Safe State
```bash
# From any point in the ux-simplification-main branch:
git reset --hard 33f4d68

# Or from main branch:
git checkout main
git reset --hard 33f4d68
```

## Branch Strategy
```
main (production, always deployable)
  └── ux-simplification-main (work in progress)
       └── feature branches for individual changes
```

## Emergency Commands
```bash
# View current branch and commit
git branch
git log --oneline -1

# List recent commits to find safe state
git log --oneline --all | head -20

# Reset to any commit
git reset --hard <commit_hash>

# View uncommitted changes
git status

# Stash changes before resetting
git stash push -m "before_reset"
git reset --hard 33f4d68
git stash pop
```

## GitHub Push
```bash
# Push branch for backup/revert capability
git push origin ux-simplification-main

# Or push main with --force (discouraged, only after safe commit)
git push origin main --force
```

## Commit Message Format
All commits follow: `type: concise description`

Types used:
- `SAFE_STATE_` — before major changes
- `UX_` — user experience changes
- `CONFIG_` — configuration changes
- `FIX_` — bug fixes
- `TEST_` — test updates