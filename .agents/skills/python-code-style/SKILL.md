---
name: python-code-style
description: Write or review readable Python 3.14 code using the repository naming, imports, documentation, and Ruff conventions.
license: MIT
---

# Python code style

Follow the repository guidelines, engineering standards, and tool configuration.

- Use four spaces, descriptive snake_case names, PascalCase for classes, and uppercase names for constants. Keep imports grouped by standard library, dependencies, and project modules. Let Ruff sort imports and format code to the configured width.
- Use current Python syntax when it makes intent clearer. Prefer readable expressions, direct control flow, and descriptive variables. Extract a function when it represents a useful operation or removes real duplication.
- Document public behavior where callers need it. Explain units, side effects, failure conditions, and invariants. Use comments for reasoning the code cannot express. Keep nearby documentation current when behavior changes.
- Preserve established patterns around FastAPI, SQLAlchemy, and asynchronous boundaries. Check runtime annotation consumers before changing their syntax.
- Use the existing locked uv environment, Ruff, and ty. Check the formatting and lint of the edited code before reviewing the diff.

Adapted from the Python code style skill by Seth Hobson. The package includes the original MIT notice.
