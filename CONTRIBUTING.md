# Contributing to Automailic

Thanks for your interest in Automailic. Bug reports, fixes, docs, tests and new integrations are all
welcome. For anything bigger than a small fix, please open an issue first so we can agree on the
approach before you spend time on it. The design docs in [`docs/`](docs/) and the roadmap in
[`tasks/roadmap/`](tasks/roadmap/00-OVERVIEW.md) explain where the project is heading.

By taking part you agree to the [code of conduct](CODE_OF_CONDUCT.md). Report security issues
privately as described in [SECURITY.md](SECURITY.md), not in a public issue.

This guide covers the contributor workflow. For first-time environment setup (venv, `pip install`,
running the server and UI), follow the [README](README.md) quickstart — this file does not repeat it.

## Prerequisites

- Python 3.13+
- Node.js 20+ (only when changing the frontend)

## Dev setup (short form)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
automailic --help
```

See the [README](README.md) for the full setup walkthrough and the available CLI/UI pages.

## Running tests

Tests live in `tests/` and run with the package importable from `src`:

```bash
PYTHONPATH=src pytest                 # whole suite
PYTHONPATH=src pytest tests/test_rules.py -q        # one file
PYTHONPATH=src pytest -k event_schema -q            # by keyword
```

Every change ships with tests, and the existing suite must stay green. Match the surrounding code
idiom — the codebase is deliberately internally consistent.

## Frontend changes

The React/TypeScript source is in `frontend/`. For hot-reload development run the API backend and the
Vite dev server in parallel (see [README → Frontend development](README.md#frontend-development)).

The built assets are **bundled into the Python package** at `src/automailic/web/static/ui/`. When you
change the frontend, rebuild and **commit the rebuilt bundle** so the served UI matches the source:

```bash
cd frontend
npm install
npm run build        # emits to ../src/automailic/web/static/ui/
```

Type-check and build before pushing:

```bash
cd frontend && npx tsc --noEmit && npm run build
```

## Docker

```bash
docker build -t automailic .
docker run --rm -p 3000:3000 -v "$HOME/.automailic:/root/.automailic" automailic
```

The image builds the frontend and installs the package. `automailic serve` needs saved config in
`~/.automailic` (mount it as shown) and binds to the configured host/port — set the host to `0.0.0.0`
in config to reach it from outside the container. See the comments in the [Dockerfile](Dockerfile).

## Pull requests

- Fork the repository and branch off `main`.
- Keep each pull request focused on one change; write a clear subject line and explain the "why"
  in the description.
- Make sure CI passes: the Python test suite, the frontend type-check and build, and a check that
  the committed UI bundle matches the frontend source.
- If you used an AI coding assistant, that's fine; you are still responsible for understanding and
  testing what you submit.

## Licensing

Automailic is released under the [MIT License](LICENSE). By submitting a contribution you agree that
it is licensed under the same terms.

## Keeping docs honest

`docs/` must track the code. When you change a contract that a doc describes (event payloads, API
routes, the persistence or email-driver protocols, the rules condition/effect set), update the doc in
the same change. Several docs carry a "verified against `<file>` at <date>" header — refresh it when
you touch them. Design specs for unbuilt features must carry a `Status: PLANNED / DESIGN` banner so
they don't read as shipped behaviour.

`tasks/implementation-plan.md` and `tasks/roadmap/` are the **authoritative status trackers**. The
`tasks/completed/phase*/` files are historical planning artifacts and are not maintained — don't rely
on their checkboxes.
