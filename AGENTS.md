# Agent Guidelines & Development Workflow

This document outlines the mandatory development process and guidelines for any agent working in this repository.

---

## 1. Core Workflow Overview

Agents must strictly adhere to the following 4-stage lifecycle for all feature requests, refactors, and architectural tasks:

```
┌────────────────────────────────────────────────────────┐
│ 1. Clarification & Discussion                          │
│    - Clarify ambiguous requirements                    │
│    - Record decisions as ADRs (docs/adr/)              │
└──────────────────────────┬─────────────────────────────┘
                           │
┌──────────────────────────▼─────────────────────────────┐
│ 2. Design Specification                                │
│    - Write detailed design document (docs/design/)     │
│    - MUST obtain user approval before proceeding       │
└──────────────────────────┬─────────────────────────────┘
                           │ (Approved)
┌──────────────────────────▼─────────────────────────────┐
│ 3. Test-First Implementation (TDD)                     │
│    - Write unit / integration tests first              │
│    - Verify test coverage & expectations               │
└──────────────────────────┬─────────────────────────────┘
                           │
┌──────────────────────────▼─────────────────────────────┐
│ 4. Code Implementation & Verification                  │
│    - Write production code to satisfy tests            │
│    - Run tests, verify correctness & formatting        │
└────────────────────────────────────────────────────────┘
```

---

## 2. Stage-by-Stage Guidelines

### Stage 1: Clarification & ADR Recording
- **Identify Ambiguity**: If user intent, requirements, or constraints are vague, ambiguous, or have multiple valid interpretations, **do not assume or guess**. Ask the user clarifying questions.
- **Record Architecture Decision Records (ADRs)**: When significant design decisions, technical tradeoffs, or architectural choices are made or agreed upon with the user, record them as an ADR in `docs/adr/`.

#### ADR Format (`docs/adr/NNNN-<short-title>.md`):
```markdown
# ADR-<NNNN>: <Short Decision Title>

- **Status**: [Proposed | Accepted | Superseded | Deprecated]
- **Date**: YYYY-MM-DD
- **Deciders**: User & Agent

## Context
What is the problem, user requirement, or constraint driving this decision?

## Decision
What is the agreed-upon solution or architectural choice made with the user?

## Alternatives Considered
- Option A: Pros / Cons
- Option B: Pros / Cons

## Consequences
- **Positive**: Benefits achieved.
- **Negative / Trade-offs**: Costs, limitations, or risks accepted.
```

---

### Stage 2: Design Document Before Implementation
- **Design-First Mandate**: **NEVER** write implementation code or modify production logic without an approved design document.
- **Location**: Store design specifications under `docs/design/<feature-name>.md` (or present as a structured design artifact for review).
- **Structure of Design Document**:
  1. **Objective & Scope**: What problem is being solved and what is out of scope.
  2. **Architecture & Component Diagram**: High-level and detailed architecture.
  3. **Data Structures & Interfaces**: Types, APIs, configuration schemas, protocol/client interfaces, and state persistence.
  4. **Error Handling & Edge Cases**: Network/protocol failures, retries, timeouts, permissions, and authentication errors.
  5. **Testing Strategy**: Which test suites will be written in Stage 3.
- **Mermaid Diagram Validation**: Any new or modified Mermaid diagram in design specifications or documentation **MUST be validated** using `scripts/mermaid-cli.sh` before presenting to the user:
  ```bash
  scripts/mermaid-cli.sh "/data/docs/design/<feature-name>.md" -o /tmp/out.md
  ```
  *(Note: The output `-o /tmp/out.md` is strictly inside the ephemeral container, so no host files are created and no cleanup is needed.)*
- **User Approval & Status Transition**: Present the design document to the user and request explicit confirmation/approval before proceeding to Stage 3.
  - **Mandatory Status Update upon Approval**: As soon as the user approves proceeding to implementation, the agent **MUST immediately update the document statuses**:
    - Change ADR status from `Proposed` to `Accepted` in `docs/adr/`.
    - Change Design specification status from `Proposed` to `Approved` in `docs/design/`.

---

### Stage 3: Test-Driven Development (TDD - Tests First)
- Once the user explicitly approves the design document (and statuses are marked `Accepted` / `Approved`), write the test suite **before** writing the functional code.
- **Test Categories**:
  - **Unit Tests**: Test individual components, config parsers, client wrappers, sync logic, and utility functions in isolation.
  - **Integration Tests**: Test end-to-end workflows, protocol/socket interactions, API transport handling, and file persistence.
  - **Error & Edge Case Tests**: Test malformed inputs, authentication/token errors, network drops, timeouts, and permission denials.
- Ensure the newly written tests fail as expected (red) or compile against the interface specifications.

---

### Stage 4: Production Implementation & Verification
- Implement the minimal, clean, and robust code necessary to satisfy the test suite and match the approved design doc.
- **Verification Checklist**:
  - [ ] All tests pass cleanly.
  - [ ] No regression introduced.
  - [ ] Code is formatted and passes linting.
  - [ ] Relevant documentation/README is updated.
  - [ ] All new or modified Mermaid diagrams validated with `mermaid-cli`.

---

## 3. Development Environment & Podman Setup

All development, testing, and verification must run inside containers via Podman using [docker/Dockerfile.dev](docker/Dockerfile.dev).

- **Dockerfile Modifications**: If the development container lacks necessary packages, tools, test utilities (e.g. `pytest`, build dependencies), or needs environment adjustments, the agent is encouraged and authorized to freely update [docker/Dockerfile.dev](docker/Dockerfile.dev) and rebuild the development image.

### Build Command:
```bash
podman build -t pop3-to-gmail-dev -f docker/Dockerfile.dev .
```

### Run & Test Execution:
```bash
scripts/podman-run-dev.sh pop3-to-gmail-dev pytest
```

---

## 4. Mermaid Diagram Validation

Any new or modified Mermaid diagrams (` ```mermaid ... ``` `) in design documents, ADRs, or READMEs **MUST be validated** via the `scripts/mermaid-cli.sh` helper script before committing:

```bash
scripts/mermaid-cli.sh "/data/<path-to-markdown-file>.md" -o /tmp/out.md
```

*(Note: Validation output must always target paths inside the container such as `/tmp/out.md`. Because the container runs with `--rm`, validation outputs remain inside the container and do not pollute the host workspace or require host cleanup.)*
