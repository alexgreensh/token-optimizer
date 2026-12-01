# JCode fixtures: source-derived, NOT recorded from a live run

These files were written by hand from jcode's own serde types and hook code at
github.com/1jehuang/jcode commit `fad78080851796461cea6d4a497d249612e8db4f`:

- `sessions/*.json`: `Session` (`crates/jcode-base/src/session.rs`) with
  `StoredMessage` / `StoredTokenUsage` (`crates/jcode-session-types/src/lib.rs`)
  and `ContentBlock` (`crates/jcode-message-types/src/lib.rs`).
- `sessions/*.journal.jsonl`: `SessionJournalEntry` (`session/journal.rs`).
- `turn_end_*.json`: the environment `fire_turn_end_hook`
  (`crates/jcode-app-core/src/agent/turn_execution.rs`) and `apply_event_env` /
  `payload_json` (`crates/jcode-base/src/hooks.rs`) set for a hook process.

jcode was not built or run in this lane (no provider credentials, and its test
providers are compiled into the test binary only), so every token count here
is a synthetic test value. They prove the parser against the documented
shapes; they are not measurements and must never be quoted as one. Replace
them with files captured from a real jcode turn when one is available.
