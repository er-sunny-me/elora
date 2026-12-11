# Commands

```powershell
git status --short
git branch --show-current
git log --oneline -5
git diff --stat
git add <files>          # never blanket-add when secrets may exist
git commit -m "type: what and why"
gh pr list
gh pr view <n> --comments
gh run list --limit 5
gh run view <id> --log-failed
gh issue list --state open
```

Attribution check after push: the commit author email must be linked and
verified on the GitHub account, otherwise Contributors shows nothing.
"Unverified" badge is separate: it means the commit is unsigned.
