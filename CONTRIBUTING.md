# Contributing to email-town-labeler

Thanks for helping. Bug reports, documentation fixes, tests, new backends and model proposals
are all welcome. Please read this page first, especially [the privacy rule](#the-privacy-rule).

By participating you agree to the [Code of Conduct](CODE_OF_CONDUCT.md).

## The privacy rule

The local `desktop` UI intentionally displays private mail in authenticated local browser memory.
Only explicitly saved desktop drafts may persist message bodies and attachments in the private local draft store. Do not include real content in fixtures/screenshots or print it in logs. Use synthetic
accounts with `demo=True` for UI tests. This exception does not change CLI/log privacy rules.
`mcp` is the other exception: its stdout carries mail to the agent the user connected, within the level they chose;
its stderr and errors follow the log rules.
See [the workbench privacy boundary](docs/privacy.md#local-desktop-workbench).

email-town-labeler exists to keep mail private. Contributors are held to the same standard as the
code.

**Never put real email, in any form, into this repository or its issue tracker.** That
includes subjects, senders, recipients, addresses, snippets, bodies, headers, message or
thread ids from anyone's actual mail, screenshots of an actual inbox, and model weights or embeddings
derived from real mail. It applies to:

- **tests and fixtures**: use made-up mail only (`alice@example.com`, `Order #12345 shipped`).
  Use `example.com` / `example.org` / `example.net` domains (RFC 2606), never a real company's
  domain with a real-looking message;
- **issues, pull requests and discussions**: describe the shape of the problem ("a newsletter
  with a `List-Id` header and an HTML-only body") or write a synthetic reproduction;
- **logs and debug output you paste**: `doctor` and `status` show nothing about your messages,
  but they print your account address and home paths, so paste `doctor --redact` or
  `status --redact` output. Log lines carry message ids: replace them with `<id>`. Read what
  you paste first;
- **code**: never log, print or raise subject, sender, addresses, snippet or body.
  Stored exceptions are the contacts table, the user's own account address, explicitly saved
  private desktop drafts and attachments, and SMTP partial-delivery recipient receipts
  ([privacy.md](docs/privacy.md#what-is-stored-on-disk),
  [desktop storage](docs/privacy.md#local-desktop-workbench)). Log message ids, class names,
  probabilities, counts and error types only. Exception messages must not embed content
  either. Reviewers will block PRs that break this.

If you accidentally post private data, edit it out and tell a maintainer privately (email
contact@scam.ai with the subject line `[Email Town]`) so the history can be purged. Security
and privacy problems in the code go through [SECURITY.md](SECURITY.md), never a public issue.

## Development setup

You need Python 3.10 or newer. Everything runs without a Google account and without model
weights.

With [uv](https://docs.astral.sh/uv/):

```bash
git clone https://github.com/scamai/email-town-labeler && cd email-town-labeler
uv venv && source .venv/bin/activate        # Windows: .venv\Scripts\activate
uv pip install -e ".[dev]"
```

With pip:

```bash
python -m venv .venv && source .venv/bin/activate
python -m pip install -e ".[dev]"
```

Optional ML backends: add `embed` and/or `onnx` to the extras (`-e ".[dev,embed]"`). On Linux,
install CPU torch first to avoid multi-GB CUDA wheels:
`pip install --index-url https://download.pytorch.org/whl/cpu torch`.

Desktop app: the `app` extra adds the native window (`email-town`), and the `app-build` dependency group
adds PyInstaller. Build and check it with `scripts/build_app.py` and `scripts/smoke_app.py`
([steps](docs/desktop-workbench.en.md#download-the-app)). The tests fake pywebview, so `.[dev]` runs them.

## Running tests

```bash
pytest                      # whole suite; no network, no weights, < 30 s
pytest tests/test_e2e.py    # end to end: real GmailClient + in-memory fake Gmail + rules model
ruff check .                # lint
ruff format .               # format
python -m build             # sdist + wheel into dist/
docker build -f docker/Dockerfile -t email-town-labeler:dev .   # container image
```

CI runs lint, a format check, tests, a wheel build and a smoke test of the installed wheel on
Ubuntu with Python 3.10, 3.11, 3.12 and 3.13 and on macOS and Windows with 3.10 and 3.12, plus a
Docker build. It runs on every push to `main` and on pull requests; a pull request that is already
merged when its run reads its state leaves the tests to the run on `main`. The macOS lanes run on
the project's own Mac, never on a GitHub-hosted runner, and only for `main` (a push or a manual
run): a pull request runs Ubuntu and Windows, and a macOS failure shows on `main` after the merge.
If your change touches macOS-specific code, run the tests on a Mac before you open the pull request.
Please make sure `pytest`, `ruff check .` and `ruff format --check .` pass locally.

Tests that need an optional extra must skip cleanly when it is missing
(`pytest.importorskip("sentence_transformers")`).

`tests/conftest.py` turns the update check off for every test (and fails any test that would
build its real opener). A test of the update check turns it on itself with a fake opener; see
`tests/test_update_check.py`.

## Code guidelines

- Contracts between modules are in [docs/design-spec.md](docs/design-spec.md). If you change one, update it in
  the same PR.
- Cross-platform: `pathlib`, `platformdirs`, no shell-isms; OS-specific code only in
  `service.py` (and the per-platform lock in `lock.py`).
- Core dependencies stay small. ML libraries go into extras and are imported lazily.
- The automatic classifier never touches labels outside its prefix and never sends, archives, deletes or marks mail read. Explicit desktop mail operations may do these actions on selected messages and authorized accounts. An AI agent (`desktop/agent.py`) may do what the user's chosen level allows, never send, trash or delete. Do not add automatic send/delete rules, permanent deletion, broad IMAP expunge, or automatic retries of uncertain sends.
- `features.email_text` is the model input contract. Changing it changes every model's input:
  it needs a strong reason and a note in CHANGELOG.md.
- Add a CHANGELOG.md entry under "Unreleased" for user-visible changes.

## Pull requests

1. For anything larger than a small fix, open an issue first to agree on the approach.
2. Keep PRs focused; include tests.
3. Fill in the PR template, including the privacy checklist.
4. A pull request merges when the `ci-ok` check passes: it sums up every CI lane of the run (lint, format, tests,
   wheel, Docker). `main` does not require the branch to be up to date with it.

## Proposing a model

We want a good default model, and we hold it to a high bar. To propose one:

1. **Open an issue** with the "Model proposal" template before doing a lot of work.
2. Make sure it meets every item in
   [docs/models.md, Requirements for a shipped model](docs/models.md#requirements-for-a-shipped-model):
   training data with consent for this use, a model card from
   [MODEL_CARD_TEMPLATE.md](MODEL_CARD_TEMPLATE.md), a license, held-out metrics computed with
   the [evaluation protocol](docs/models.md#evaluation-methodology), pinned revisions and sha256
   hashes.
3. Host the package yourself (Hugging Face Hub or an https archive). Do not commit weights to
   this repository.
4. Include the evaluation script or notebook so maintainers can reproduce the numbers.

Models trained on a private mailbox, including your own, are accepted only with the mailbox
owner's explicit, informed consent to publishing the weights, and a model card that says so
plainly: that the other people in that mail were not individually asked, and that the model may
memorise fragments of it. The default `town-modernbert` was published on exactly these terms
([privacy.md](docs/privacy.md#the-published-model-and-whose-mail-it-learned-from)). Never
submit a model trained on mail without its owner's consent.

## New backends

A backend is a module with `load(manifest, *, device, **kw) -> Classifier` (see
`src/email_town_labeler/models/base.py`). Built-ins live in `src/email_town_labeler/models/backends/`; external
ones can register through the `email_town_labeler.backends` entry-point group. A new built-in backend
needs: lazy imports of its dependencies with a clear "install `email-town-labeler[extra]`" error,
tests that skip without the extra, and documentation in `docs/models.md`.

## Releases (maintainers)

1. Update `__version__` in `src/email_town_labeler/__init__.py` and move "Unreleased" in CHANGELOG.md
   under the new version. In the same commit, before tagging, pin every install line to the new tag:
   `git grep -nE 'git\+https://github\.com/scamai/email-town-labeler(@v[0-9]+\.[0-9]+\.[0-9]+)?"' -- ':!CONTRIBUTING.md'`
   lists them, pinned or not (README.md, docs/, the `SOURCE` constant behind the CLI's install
   hints, and the test that checks that hint); set or replace the `@vX.Y.Z` suffix before the
   closing quote. Unpinned, they install `main`, which after step 4 is a
   development version, and a development version never runs the update check.
2. Tag `vX.Y.Z` and push the tag. `.github/workflows/release.yml` first runs CI (`ci.yml`) on the
   tagged tree (Linux and Windows lanes and the Docker build; nothing is published if it fails; the
   commit's macOS lanes ran on `main`), then checks the tag matches the
   version, publishes to PyPI via trusted publishing, pushes images to GHCR, and creates a
   GitHub release with `latest.json` (`{"version": "X.Y.Z"}`, what installed copies' update
   check fetches), then checks that `releases/latest` serves it. A tag that is not `vX.Y.Z` gets
   no `latest.json` and is published as a pre-release, so `releases/latest` stays on the last
   `X.Y.Z` (the same check confirms it).
3. Build, sign and notarize the macOS app on a Mac with the company Developer ID and attach the image to the
   release (`docs/releasing.md`); the tag's `Desktop app` workflow attaches the Windows and Linux zips once
   `release.yml` has created the release. Give the
   release a title and notes from the CHANGELOG section, as `gh release edit vX.Y.Z --title ... --notes-file ...`.
4. Right after the release, set `__version__` on `main` to the next patch version with `.dev0`
   (`X.Y.(Z+1).dev0`): installs from `main` are then development versions, which never run the
   update check, and a release is the only thing that reports a plain `X.Y.Z`.
