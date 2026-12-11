---
name: code-simplifier
description: Simplify an unnecessarily complex local or cross-module implementation while preserving contracts, error semantics, and operational guarantees.
license: MIT
---

# Simplify code

1. Identify the concrete maintenance problem and its callers. Read nearby conventions and relevant tests. List observable behavior, error handling, and side effects before changing the implementation.
2. Prefer direct control flow and fewer layers when they make ordering and ownership clearer. Remove dead code only after checking entry points, callbacks, imports, and configuration references. Consolidate duplication only when the copies implement the same contract.
3. Expand across modules when the same problem spans their boundary. Preserve return values, exceptions, effect order, transaction and concurrency guarantees, and compatibility. Pay particular attention to RabbitMQ ACK, retry and dead-letter routing, idempotency, and the transactional outbox.
4. Validate the affected paths. For substantial changes, record the problem, decision, expected gain, and risks. Keep functional changes in a separate commit where practical and stop once the stated maintenance problem is solved.

Adapted from the Code Simplifier skill by yz5e. The package includes the original MIT notice.
