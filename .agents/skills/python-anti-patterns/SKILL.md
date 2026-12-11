---
name: python-anti-patterns
description: Review new and existing Python code for correctness, maintainability, side effects, retry ownership, and technical debt.
license: MIT
---

# Review Python anti-patterns

- Check mutable defaults, late-bound closures, accidental globals, shared mutable state, and identity versus equality. Distinguish missing data from valid false or empty values.
- Look for control flow that hides side effects, repeated conversions, unnecessary abstraction, and duplicated decisions. Confirm the lifetime of resources and the order of effects before proposing changes.
- Review exception handlers for useful context, propagation, and cleanup. Check cancellation and blocking I/O in async paths. Identify which component owns timeouts and retries.
- At database and broker boundaries, review transaction scope, idempotency, ACK ordering, retry and dead-letter routing, and outbox consistency against project contracts. Keep diagnosis of actual defects separate from readability feedback.
- Describe the evidence and impact of technical debt. Make a change when its benefit is clear and the affected behavior can be checked with existing coverage.

Adapted from the Python anti-patterns skill by Seth Hobson. The package includes the original MIT notice.
