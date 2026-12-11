# Repository Guidelines

## Project Structure & Module Organization

This MAX photo moderation service contains documentation, scaffolding, Python development tooling, CI, and the MAX emulator v0 with tests. Backend now has a mock MAX adapter, PostgreSQL inbox, migrations, consent/submission flow and audit; S1-06 and its S1-07 decisions were approved and merged in PR #12; review follow-ups are documented in docs/results/s1-06-progress.md. S1-17 reply delivery and S1-18 panel API are implemented in review branches; the moderator UI now has login/list/detail against the real API. Compose includes dispatcher/notifier. S1-16 acceptance covers the real Caddy/API and pinned Chromium; independent Dev4 AppSec review and product decisions are still required. Workers and the media path are Sprint 2+. See docs/operations.md and infra/README.md. See apps/backend/README.md, apps/moderator-ui/README.md, and docs/results/s1-06-progress.md.

- `docs/ARCHITECTURE.md`: architecture entry point; `docs/sprints.md`: task IDs and acceptance criteria.
- `apps/`: planned `backend/`, `max-emulator/`, `media-worker/`, `cv-worker/`, and `moderator-ui/` applications.
- `packages/contracts/`: planned event schemas, panel OpenAPI, moderation policies, and anonymized MAX fixtures.
- `infra/`: infrastructure configuration; the initial `compose.yaml` is at repository root; see docs/operations.md for setup and emulator-reset limitations.
- `tests/`: planned integration and contract scenarios. Keep test images synthetic or openly licensed and record their sources.

Create directories as implementation begins.

When changing Backend code, update `apps/backend/CODE_GUIDE.md` alongside it so the Russian file/function reference stays accurate for Dev2.

## Build, Test, and Development Commands

- `cp .env.example .env`: prepare local configuration; fill credentials locally.
- `git diff --check`: check whitespace before submitting changes.
- `git status --short`: inspect changed and untracked files.
- `python3 infra/scripts/smoke_compose.py` builds and exercises a disposable Compose project (Compose 2.24.4+). It runs independently of local configuration and removes only the test project's containers, network, and volumes. Redacted diagnostics remain in tmp/compose-smoke. CI runs the same command in Compose smoke.
- `python3 infra/scripts/smoke_moderator_ui.py`: build and check the panel's Caddy container with a disposable Backend stub (Docker and Python 3.14). CI runs it in Frontend build; public certificate issuance needs a real domain and is not tested here.
- `uv lock --check` and `uv audit --locked`: validate and audit all locked Python dependencies, including development groups, using uv 0.13.6.
- `gitleaks git . --log-opts="--all" --redact --no-banner --exit-code=1`: scan committed history with Gitleaks 8.30.1.

Launch the standalone emulator with `uv run uvicorn max_emulator:create_app --factory --app-dir apps/max-emulator --host 127.0.0.1 --port 8081`; see `apps/max-emulator/README.md`. Initial Compose is available for S1-03; configure local passwords and follow docs/operations.md. Full acceptance awaits S1-11/S1-17. Never reuse MAX_SOURCE_ID after resetting emulator history; stop the bot before the reset and handle unresolved replies separately. Install Python dependencies with `uv sync --locked`, then use `uv run ruff check .`, `uv run ruff format --check .`, `uv run ty check`, and `uv run pytest`. SDK integration tests bind only to a random localhost port. Frontend CI runs `npm ci`, `npm run lint`, and `npm run build` in `apps/moderator-ui` on Node 24; dependency versions are exact and committed with `package-lock.json`.

## Coding Style & Naming Conventions

Use four-space indentation and `snake_case` for Python modules and functions; use `PascalCase` for classes. Follow Ruff formatting once configured. The planned frontend uses React and TypeScript; keep component names in `PascalCase` and follow its formatter when introduced. Keep Markdown concise and update affected architecture documents alongside implementation.

## Agent Skills

Use the audited repository skills under `.agents/skills/` when available in Codex.
Apply `python-code-style` and `python-type-safety` when writing Python,
`python-anti-patterns` when reviewing new or existing Python, and
`code-simplifier` when a concrete maintenance problem calls for a refactor.
The [Python engineering standards](docs/engineering/python.md) also apply to
developers and sessions without skill discovery.

Use the repository skill `find-project-skills` to discover and compare
additional skills for this project. Follow the project audit procedure
before adding a candidate to a Codex discovery directory.

For project conventions, follow the explicit task, applicable repository
instructions, approved architecture contracts, engineering standards, and tool
configuration, in that order. Skills provide guidance within those rules and
the agent's existing permissions. Expand a refactor when the same problem spans
modules, preserve contracts and operational guarantees, and stop once the stated
problem is resolved. Record substantial changes and conflicts with upstream
guidance in the task or PR.

Dev1 reviews skill provenance, instruction changes, findings, and changes to
the audit mechanism. Quarantine third-party packages and audit them before
Codex discovery. Follow the [security policy and update procedure](infra/security/skills/README.md).

## Testing Guidelines

Use pytest for Python and contract tests; Vitest is planned for the frontend. Name Python tests `test_*.py` and test functions `test_*`. No numerical coverage threshold is defined. Prioritize duplicate-event handling, contract validation, authorization, file limits, and failure recovery per `docs/testing.md`. Contract changes require checks on both interacting components.

## Commit & Pull Request Guidelines

History contains Russian and English summaries, including `docs: add architecture, MVP and sprint plan`; no strict commit convention is established. Use concise, descriptive messages and task branches such as `s1-05-max-emulator`.

In PR descriptions and responses about repository work, reference the task and explain what changed, how the solution works, and how the affected component or workflow evolved. Include relevant limits and trade-offs. Omit lists of passing tests and checks. Record verification evidence in CI or task result documents.

For AI-assisted work, add one short record to the PR description. Reuse
the PR's task or issue reference if present, or add it to the record.
Include the model, skills used when known, the outcome, and any material
errors or human interventions. Record token usage when statistics are available.
Keep Git history, CI results, and MAX emulator scenarios in their existing
locations. Keep full conversations and sensitive data out of PRs and repository artifacts.
See the AI development section in [CONTRIBUTING.md](CONTRIBUTING.md).

Use the PR template. Select a reviewer manually and obtain one teammate approval; administrators can bypass protection. CODEOWNERS covers the skill audit paths. Broader ownership is deferred. Gitleaks scans every push (all branches/tags) and PR. Python checks and Frontend build run on push and PR; Dependency audit (uv and npm) and CodeQL (Python, GitHub Actions, and JavaScript/TypeScript) run on PR, main/develop pushes, weekly, and manually. Actions are pinned to full commit SHAs. Required checks and CodeQL alert merge protection for main/develop need separate GitHub configuration and verification (S1-19). Preserve completed S1-01, S1-02, S1-04, and S1-05 with Dev1's authorship. Real frontend build and Backend/emulator integration are separate acceptance tasks (S1-11 and S1-16), not reasons to reopen delivered work.

## Security & Architecture Boundaries

Never commit `.env`, credentials, personal data, or signed URLs. Keep `.env.example` limited to placeholders. Dev1 owns the emulator and test infrastructure. Dev2 owns Backend, the MAX adapter, fetching into quarantine, bot replies, and submission state. Dev3 owns media and CV; these workers must not receive database credentials or MAX tokens, and their target deployment has no internet access. Dev4 owns UI, datasets, and AppSec verification. Follow `docs/security.md`.

In documentation and examples, pass even synthetic tokens through environment variables instead of placing literal values in authorization headers or other secret-like contexts. Check new examples with Gitleaks; handle unavoidable false positives with narrowly scoped, reviewed exceptions rather than disabling detection rules.
