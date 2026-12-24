---
name: python-type-safety
description: Add or review Python 3.14 annotations and validate public interfaces, boundary data, and narrowing with the repository's ty checker.
license: MIT
---

# Python type safety

- Annotate parameters and return values of new or changed public interfaces. Use list and dict with element types and the pipe operator for unions. Model nullable values explicitly and narrow them before use.
- Use TypedDict for known dictionary shapes, Literal for closed sets of values, and Annotated for metadata consumed by frameworks. Use a Protocol when multiple implementations or an external boundary need a structural interface. Introduce type parameters only to express a relationship that callers need. Prefer modern parameter syntax where it preserves runtime behavior.
- Treat decoded JSON, queue messages, and external API responses as untrusted data. Validate at the existing boundary, then narrow using checks or an existing validated model. Keep external data validation separate from the type annotation.
- Confine Any to a meaningful dynamic boundary and prefer object when the value needs explicit narrowing. Use cast or a targeted suppression only when a verified invariant justifies it.
- Run the repository's ty check against the locked environment. Check FastAPI dependency wiring, Pydantic validators, and SQLAlchemy mappings when annotations have runtime consumers.

Adapted from the Python type safety skill by Seth Hobson. The package includes the original MIT notice.
