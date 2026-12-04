# ADR-0002: Stateless POP3 Synchronization via Delete-After-Import

- **Status**: Accepted
- **Date**: 2026-12-03
- **Deciders**: User & Agent

## Context
POP3 offers minimal server-side state management compared to IMAP. To avoid importing the same email into Gmail repeatedly across sync runs, a fetcher must either delete imported messages from the POP3 server or leave messages on the server while persisting imported POP3 `UIDL` identifiers in a local database.

## Decision
We will always delete messages from the source POP3 server after confirming successful import into Gmail, operating without any persistent local state database:
1. For each message, `DELE <msg_num>` is issued **strictly after** the Gmail API `users.messages.import` call succeeds.
2. Messages that fail to import (e.g., transient API failure after retries, oversized payload, or malformed MIME rejected by Gmail) are **not** marked with `DELE`, guaranteeing zero message loss.
3. Because POP3 only commits `DELE` operations upon entering the `UPDATE` state via `QUIT`, the sync engine executes `QUIT` inside a `finally` block (including when aborting mid-run due to later errors) and caps POP3 session batch size (`batch_size`) so large backlogs commit progress incrementally.

## Alternatives Considered
- **Option A: Configurable leave-on-server with local SQLite `UIDL` store**: Allows preserving copies on source POP3 servers, but introduces stateful storage requirements (mounted volumes, database locking, backup/corruption recovery, and fallback difficulties for legacy POP3 servers without `UIDL` support).
- **Option B: Always leave on POP3 server with local tracking**: Prevents source deletion, but causes unbounded source mailbox growth and requires mandatory persistent state.
- **Option C: Always delete from POP3 server after successful Gmail import (Chosen)**: Completely stateless operation with Gmail acting as the single durable archive.

## Consequences
- **Positive**: Zero local POP3 message-tracking (`UIDL`) databases to manage or back up; source POP3 mailboxes stay clean and never hit storage quotas.
- **Negative / Trade-offs**: Source POP3 servers do not retain backup copies of imported mail; if a raw TCP connection drops mid-session before `QUIT` completes, messages imported in the active batch remain un-expunged on the POP3 server and will be re-processed on the next run (mitigated by small session batch sizes and Gmail `users.messages.import` deduplication on RFC 5322 `Message-ID`).
