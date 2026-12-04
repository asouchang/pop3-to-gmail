# ADR-0001: Dual Execution Modes (One-Shot CLI and Polling Daemon)

- **Status**: Accepted
- **Date**: 2026-12-03
- **Deciders**: User & Agent

## Context
With Gmail deprecating its built-in POP3 mail fetcher ("Check mail from other accounts"), users need a self-hosted replacement to periodically retrieve messages from external POP3 servers and import them into a Gmail account. Different hosting environments favor different execution patterns: serverless jobs, cron, systemd timers, and Kubernetes CronJobs expect a run-once process that exits on completion, whereas standalone Docker/Podman containers or VMs benefit from a built-in background polling loop with per-server intervals.

## Decision
We will implement a unified CLI (`pop3-to-gmail`) supporting both execution modes:
1. **One-Shot Mode (`pop3-to-gmail sync`)**: Synchronizes all enabled POP3 accounts (or a selected subset) once and terminates with a deterministic exit code (`0` when all accounts succeed, non-zero on partial/full failure).
2. **Daemon Mode (`pop3-to-gmail daemon`)**: Runs continuously in the foreground, scheduling each configured POP3 account according to its configured polling interval using a monotonic clock and shutting down cleanly on `SIGINT` or `SIGTERM`.

## Alternatives Considered
- **Option A: One-shot CLI only**: Simpler implementation without signal/scheduler management, but forces container users to bundle an external cron daemon or host-level timer and prevents independent per-account polling frequencies in a single container.
- **Option B: Long-running daemon only**: Supports independent per-account intervals natively, but makes ad-hoc manual runs, CI/serverless triggers, and CronJob deployments awkward.
- **Option C: Support both one-shot CLI and built-in daemon mode (Chosen)**: Shares a single stateless `SyncEngine` core while exposing thin CLI entrypoints for both single-pass execution and scheduled polling.

## Consequences
- **Positive**: Adapts seamlessly to cron/systemd/CronJob setups as well as standalone Podman/Docker containers; manual troubleshooting (`sync --dry-run` or `sync --account <name>`) uses the exact same sync code path as daemon mode.
- **Negative / Trade-offs**: Requires signal handling (`SIGINT`/`SIGTERM`) and long-lived OAuth access-token refresh handling inside the daemon scheduler loop.
