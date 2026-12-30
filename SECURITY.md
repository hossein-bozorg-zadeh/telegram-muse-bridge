# Security

- Bot token only via secure storage / environment, never in code,
  config, logs, or chat. `local.json` holds IDs/policy only.
- Owner-private commands only for configured owner IDs; approved
  contacts are relayed, never obeyed; groups allowlisted +
  addressed-only; guest/inline get ordinary answers, no private info.
- Approvals/purchases never happen in Telegram: /approvals is a
  read-only mirror; decision buttons are not Muse approvals.
- MTProto is optional and disabled by default; its session file is
  full personal-account access — never commit it (gitignored).
- HTTP 429 is a hard stop. Report issues privately to the owner;
  do not paste tokens/session files in issues.
