# Contributing

- Run offline tests before/after: `python3 -m unittest discover -s tests`
- No third-party code copied without license + credit; adapt ideas.
- Never commit local.json, state/, conversation logs, downloads,
  session files, tokens, or personal IDs. Grep before pushing.
- Preserve existing features; new engines/commands are additive and
  owner-gated where sensitive. Update README + CHANGELOG.
- `./update.sh` is dry-run by default; `--apply` backs up, tests,
  and rolls back on failure.
