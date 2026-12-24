# Design spec

The module contracts of email-town-labeler, for contributors. [architecture.md](architecture.md) explains
how the pieces fit together.

Self-hosted, private Gmail auto-labeler. Watches a Gmail inbox, classifies every new inbound
email with a small local model, and adds a label under `e/…`. Nothing about the mail
leaves the user's machine except Gmail API calls to Google itself.

Working name `email-town-labeler`, Python package `email_town_labeler`, CLI `email-town-labeler`. MIT. Python ≥3.10.
Runs on macOS, Windows and Linux; Docker for servers.

## Non-negotiables

1. **Privacy.** Never log, print or send email content (subject, sender, snippet, body, addresses)
   anywhere, except to the Ollama server the user chose for `ollama_choice` (below). The only
   addresses stored are the contacts (lower-cased recipients of mail the user sent) and the
   user's own account address (`kv` key `account_email`, shown by `status`); only
   `contacts list --yes-show-addresses` prints the contacts. Logs carry message ids, classes, probabilities, counts. Tests use made-up mail only.
   No telemetry. Apart from `ollama_choice` (below), the only non-Google network calls are model
   downloads, only on request, and the update check (`update_check.py`): one GET of a public
   `latest.json` from GitHub Releases, at most daily, only from interactive commands in a
   terminal, never from `run`; it sends no mail data, account, install ID or version, and
   `[updates] check = false` turns it off. `ollama_choice` is the one backend that sends
   content, and only when the user picks it: it posts `features.email_text` (From, Subject,
   list/calendar flags, the first `max_body_chars` characters of the body, default 2000) to the
   package's Ollama URL, which must be loopback unless the user sets `allow_remote_endpoint`.
2. **Never destructive.** The tool only ever adds/removes labels under its own prefix. It never
   archives, deletes, marks read, or touches other labels. `undo` removes only its own labels.
3. **Model-agnostic.** The model is a plug-in (manifest + backend). The infrastructure must work
   end to end with the built-in `rules` model (no ML deps) so CI needs no weights.
4. **Cross-platform.** pathlib everywhere, no shell-isms, platformdirs for paths, no POSIX-only APIs
   outside `service.py` and `lock.py` (which picks `msvcrt` or `fcntl` per platform).
5. **Small core.** Core deps: google-api-python-client, google-auth-oauthlib, platformdirs, numpy,
   tomli (py<3.11). ML deps are extras: `[embed]` (sentence-transformers, torch), `[onnx]`
   (onnxruntime, tokenizers).

## Layout

```
src/email_town_labeler/
  __init__.py        __version__
  types.py           EmailRecord (TypedDict), Prediction, HistoryEvent
  taxonomy.py        CLASSES (model classes), LABEL_CLASSES (+ new_sender), display names, descriptions
  features.py        email_text(rec) — the one text rendering models see
  config.py          Config load/save (TOML), paths
  state.py           SQLite Store (decisions, feedback, contacts, kv)
  policy.py          pure: model probabilities → final class (thresholds, contact guard, new sender)
  contacts.py        pure: bare lower-cased addresses from From / To / Cc / Bcc headers
  engine.py          sync loop: history → classify → policy → label; contacts; feedback capture
  cli.py             argparse CLI
  update_check.py    at most daily: is there a newer release? (interactive commands only; prints, never installs)
  service.py         background service install (launchd/systemd/schtasks)
  lock.py            single-instance file lock per data dir (msvcrt / fcntl)
  gmail/auth.py      OAuth (local-server + headless URL/paste flows)
  gmail/client.py    GmailClient: retrying wrapper over the API
  gmail/parse.py     raw message → EmailRecord
  gmail/labels.py    LabelMap: our class ↔ Gmail label id
  models/base.py     Classifier protocol, ModelManifest
  models/registry.py load_model(ref) → Classifier
  models/hub.py      fetch model packages (HF Hub / https URL, sha256-checked; archive pin + progress)
  models/catalog.py  published models by name (town-modernbert): URL, archive sha256, size, extra
  models/worker.py   `run`: a heavy backend in a child process that exits when idle (WorkerModel)
  models/backends/rules.py            no-ML baseline (Gmail categories + headers)
  models/backends/embedding_probe.py  sentence-transformers embedder + numpy softmax head
  models/backends/onnx_classifier.py  ONNX encoder + head, onnxruntime only
  models/backends/hf_sequence_classifier.py    fine-tuned transformers classifier inside the package
  models/backends/onnx_sequence_classifier.py  the same as one ONNX graph, onnxruntime only
  models/backends/ollama_choice.py    local LLM via Ollama HTTP (optional)
  personalize.py     refit a head-based model's head from the user's own corrections
  learn.py           improving from use: signals -> personal head on stored scores + re-tuned thresholds
tests/
  fakes/fake_service.py   googleapiclient-shaped in-memory Gmail (history semantics)
  fakes/fake_client.py    in-memory GmailClient (same interface)
docker/ Dockerfile, compose.yaml; docs/; scripts/gcp_setup.sh; .github/workflows/ci.yml
```

## Contracts (code against these exactly)

### types.py
`EmailRecord` dict keys: `id, thread_id, label_ids, internal_date (ms), history_id, size_estimate,
snippet, headers (lower-case name → value), body_text, body_source, has_calendar, attachments`.
`Prediction(cls: str, prob: float, probs: dict[str, float], logits: list[float] | None = None)` —
`logits` are the model's raw scores in CLASSES order when it has them (rules, head and sequence
backends set them; `learn.base_scores` falls back to log `probs`).
`HistoryEvent(kind: "added"|"label_added"|"label_removed", message_id: str, label_ids: list[str],
message_label_ids: list[str])` — `label_ids` = labels added/removed by this event;
`message_label_ids` = the message's labels after the event (as Gmail reports).

### gmail/client.py
```python
class HistoryExpired(Exception): ...           # Gmail 404 on startHistoryId
class GmailClient:
    def __init__(self, service, *, max_retries: int = 6, transport_retries: int = 3, sleep=time.sleep): ...
    @classmethod
    def from_credentials(cls, creds) -> "GmailClient": ...
    def profile(self) -> dict                    # {"emailAddress", "historyId", "messagesTotal"}
    def list_message_ids(self, *, query: str | None = None, label_ids: list[str] | None = None,
                         max_results: int = 100) -> list[str]        # newest first, paginates
    def get_records(self, ids: list[str]) -> list[EmailRecord]       # format=full, parsed; batched;
                                                                     # missing (404) ids skipped
    def get_metadata(self, ids: list[str], headers: list[str]) -> list[EmailRecord]
        # format=metadata + metadataHeaders: id, thread_id, label_ids, internal_date, history_id and
        # only those headers (lower-cased keys); batched like get_records, own pace
        # (max_metadata_per_minute, default 240)
    def get_label_ids(self, id: str) -> list[str]                    # format=minimal
    def list_labels(self) -> list[dict]          # [{"id", "name", "type"}]
    def create_label(self, name: str) -> dict
    def rename_label(self, id: str, name: str) -> dict  # same id: messages keep it; 409 if taken
    def modify(self, id: str, *, add: list[str] = (), remove: list[str] = ()) -> None
    def history(self, start_history_id: str) -> tuple[list[HistoryEvent], str]
        # all pages; historyTypes messageAdded,labelAdded,labelRemoved; returns new historyId
        # raises HistoryExpired
```
Retries 429 / 5xx / 403 rateLimitExceeded|userRateLimitExceeded with exponential backoff + jitter.
A transport error (`is_transport_error`: OSError, http.client.HTTPException, httplib2's
ServerNotFoundError, google.auth's TransportError) closes and clears the pooled connections and is
retried `transport_retries` times after about 0.5 s, 1 s, 2 s, without using up `max_retries`. A timeout
(bare or wrapped) is retried once only (`TIMEOUT_RETRIES`): each attempt already waited the full socket timeout.
Logs name an error by type and the type it wraps, `TransportError(ServerNotFoundError)`, never by its text.

### gmail/auth.py
```python
SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
def load_credentials(token_path: Path) -> Credentials | None      # refreshes + rewrites if needed
def login_local(client_secret: Path, token_path: Path, *, open_browser=True) -> Credentials
def headless_auth_url(client_secret: Path, pending_path: Path) -> str     # PKCE, redirect localhost
def headless_finish(client_secret: Path, pending_path: Path, token_path: Path, redirect_url: str) -> Credentials
```
Token files written with 0600 where the OS supports it.

### gmail/labels.py
```python
class LabelMap:
    def __init__(self, client: GmailClient, prefix: str, names: dict[str, str]): ...
        # names: class -> display name, e.g. {"action_needed": "action needed", ...}
    def ensure(self, cls: str) -> str            # creates "<prefix>/<name>" (and parent) if missing
    def class_of(self, label_id: str) -> str | None
    def our_label_ids(self) -> set[str]
def foreign_labels(labels, prefix, names) -> list[dict]    # under prefix, neither parent nor a class label
def prefix_renames(labels, old, new, names) -> list[tuple[str, str]]
    # (id, new name) for every label under old, parent last; ValueError if labels under new are in the way
```

### policy.py
```python
def apply_policy(pred: Prediction, *, known_contact: bool, cfg, bulk=False) -> Prediction
    # action_needed iff p[action_needed] >= action_threshold; else top non-action class, promotional
    # only if p >= promotional_threshold (bulk mail: the lower of it and bulk_promotional_threshold;
    # else next best); known contact -> never promotional (best
    # non-promotional, non-action class). Missing/NaN/negative probs = 0; a 0-prob result -> unknown.
    # Ties: the model's own cls, then CLASSES order. Returned prob = probs[cls]; probs = the model's.
def confident_class(pred, cfg, *, bulk=False) -> str  # unknown below the bar: action_threshold for
    # action_needed, min_confidence otherwise; on bulk mail promotional/newsletters/updates may reach
    # min_confidence with the three classes' combined probability
def new_sender_class(cls, *, primary: bool, new_address: bool, cfg) -> str
def decide(pred, *, known_contact, new_address, primary, cfg, bulk=False) -> Decision(pred, cls)
    # bulk = features.bulk_mail(rec): List-Unsubscribe/List-Id headers or Gmail's Promotions tab
```
Order: policy → min_confidence → new sender → unknown_action. `new_sender` is never a model class.

### models/base.py
`ModelManifest` (from `model.json`), `Classifier` protocol: `.manifest`, `.predict(records) ->
list[Prediction]` (probs over `manifest.classes`, always containing every class in `CLASSES`).

### models/registry.py
`load_model(ref: str, *, models_dir: Path, device: str = "cpu", allow_remote_endpoint: bool = False)
-> Classifier`. `allow_remote_endpoint` is the user's opt-in (`Config.remote_endpoint_allowed()`:
`[model] allow_remote_endpoint` or `EMAIL_TOWN_LABELER_ALLOW_REMOTE_ENDPOINT=1`), passed to loaders that
accept it; without it `ollama_choice` refuses non-loopback hosts. A package can never set it.
Package-supplied values never run code: `embedding_probe` allowlists `st_kwargs` and forces
`trust_remote_code=False`; `hf_sequence_classifier` loads only from its package
(`local_files_only`, safetensors only, `trust_remote_code=False`, `auto_map` refused); every manifest path goes through `hub.safe_relpath` and must resolve
inside the package dir; archive extraction is capped per file and in total.
`ref` forms: `rules` (builtin), a catalog name (`town-modernbert`: the installed copy, else a
download pinned by the archive's sha256; the `[onnx]` extra is checked before downloading), a local
directory containing `model.json`, `hf:<org>/<repo>[@rev]`, or a name installed under
`models_dir/<name>/`. `hub.fetch_url(url, models_dir, sha256=...)` verifies an archive before
extracting it; `EMAIL_TOWN_LABELER_CATALOG_BASE_URL` swaps the catalog's URL prefix (tests, mirrors).
A manifest's `config.recommended_policy` (`action_threshold`, `promotional_threshold`) applies to
the keys config.toml does not set: `Config._explicit` records the keys loaded from the file and
`Engine` uses `cfg.for_model(model.manifest)`. Unknown backend → clear error naming the extra
to install (`pip install "email-town-labeler[embed]"`).

### state.py
```python
class Store:
    def __init__(self, path: Path): ...          # sqlite, WAL, schema versioned
    def get(self, key: str, default=None) / set(self, key: str, value: str)
    def record_decision(self, msg_id, cls, prob, probs, model_id, applied: bool, *, dry_run=False,
                        model_cls: str | None = None, scores=None, feats=None, head_id=None) -> None
        # cls = final class; model_cls, prob, probs = what the model said (after the personal head
        # head_id, if any); scores = the base model's log-probabilities over CLASSES; feats =
        # learn.FEATURES (yes/no)
    def decision(self, msg_id) -> dict | None
    def recent_decisions(self, n: int = 20) -> list[dict]
    def record_feedback(self, msg_id, predicted: str | None, corrected: str | None) -> None
    def feedback(self) -> list[dict]
    def record_teacher(self, msg_id, cls: str | None) / delete_teacher(msg_id) / teacher(msg_id)
    def learning_rows(self, model_id, *, since_ts=None, limit=20000) -> list[dict]
        # newest decisions by model_id with scores + feats, joined with feedback and teacher
    def add_contacts(self, sent: Mapping[str, int | None]) -> int     # address -> first sent ms; new count
    def replace_contacts(self, sent) -> int / known_contacts(addrs) -> set[str] / contacts_count() -> int
    def stats(self) -> dict                      # incl. "contacts" (a count)
```
Schema v3: `contacts(address TEXT PRIMARY KEY, first_sent_ms INTEGER)` (lower-cased, nothing else) and
`decisions.model_cls`. Schema v4: `decisions.scores`, `decisions.feats` (JSON lists), `decisions.head_id`,
and `teacher(msg_id TEXT PRIMARY KEY, cls TEXT, ts REAL)` (cls NULL: a teacher label with no class).

### learn.py
```python
FEATURES: list[str]                      # known_contact, bulk, primary, promotions, social, updates_tab,
                                         # forums, calendar
def base_scores(pred) -> np.ndarray      # log-probabilities over CLASSES, clipped at FLOOR (-20)
def features(rec, *, known_contact) -> list[float]
def collect(store, model_id, cfg, *, now=None) -> Examples   # signals since the last reset
def fit(ex, *, lam, init=None) -> (W, c)  # weighted CE / complement loss + lam/2 mean |dlogits|^2
def run(store, model_id, cfg, *, current_policy, base_policy, now=None) -> Result   # pure
def learn_once(store, path, model_id, cfg, manifest=None, *, now=None, save_it=True) -> Result
def load(path, model_id=None) -> Artifact | None / save(path, Artifact) / reset(store, path)
def due(store, model_id, cfg, *, now=None) -> (bool, n)      # interval_hours passed + min_new_signals
class PersonalHead: proba(scores, feats), predictions(scores, feats) -> list[Prediction]
```
Signals per message, first match wins: correction (feedback with a class), removal (feedback
without: "not predicted"; none for new_sender), teacher (teacher row with a class; a NULL class
gives no signal), teacher_none (no teacher row, older than teacher_wait_days, decided before the
newest teacher-labeled decision, outside recorded history gaps: `unknown`), confirm (applied, not
dry-run, current == cls, older than confirm_days). teacher_none and confirm also need the decision
to be within teacher_wait_days of the message's arrival (decisions.mail_ts, schema v5) when it is known. new_sender maps to unknown. Each signal
is dated when given (feedback.ts, teacher.ts, workflow.category_ts on the desktop; the decision's ts
for teacher_none and confirm; never after now) and its weight is kind weight × 2^(−age /
half_life_days) (`recency`; half_life_days 0 = 1). A head is fit with ≥ min_examples strong signals
(correction, removal, teacher) and active only if, forward in time (`time_blocks`: BLOCKS = 6
blocks oldest first with equal strong-signal counts; `forward`: block k predicted by a head fit on
blocks < k with weights as of block k's start), it has lower weighted log-loss, strong-signal
accuracy ≥ the model's, kept-label accuracy ≥ the model's − 0.02, and action-needed recall at its
re-tuned threshold ≥ min(model's, action_recall_target); the rates are recency-weighted. `tune_policy` never touches keys set in config.toml; moves
toward safety are immediate, the others need more (and unbiased) evidence and are rate-limited.
`personal.json` (`Paths.learned`) holds weights, thresholds, counts and metrics; no ids, no content.

### engine.py
```python
class Engine:
    def __init__(self, client, labels: LabelMap, model: Classifier, store: Store, cfg: Config, *,
                 clock=time.time, learn_path: Path | None = None): ...
        # learn_path: personal.json; applied if it matches model.manifest.id, reloaded when it changes
    def learn(self, *, dry_run=False) -> learn.Result      # one learning run now (no Gmail calls)
    def maybe_learn(self) -> learn.Result | None           # [learn] auto: run_forever calls it after
                                                            # each good poll (hourly check, never raises
                                                            # into the loop)
    def capture_teacher(self, events) -> int               # teacher labels on decided mail
    def sync_once(self) -> dict      # one poll: history since stored id (bootstrap from profile on
                                     # first run; on HistoryExpired fall back to an inbox scan);
                                     # classify eligible new mail; capture feedback; return counts
    def run_forever(self, stop: threading.Event | None = None) -> None   # poll every cfg.poll_seconds;
                                     # after each poll model.release_if_idle(), at the end model.release(),
                                     # when the model has them (models/worker.py)
    def backfill(self, *, days: int | None = None, limit: int | None = None) -> dict
    def undo(self) -> int            # remove our labels from every message that has one
    def rebuild_contacts(self) -> dict   # SENT newer_than contacts_scan_days, ≤ contacts_scan_limit
    def ensure_contacts(self) -> None    # scan once (bootstrap, first poll, backfill) if the policy uses it
```
Eligible = in INBOX, not SENT/DRAFT/SPAM/TRASH, no label under our prefix, not already decided,
not carrying any label in `cfg.skip_label_names`. Each prediction goes through `policy.decide`
(known contact = sender in contacts or the account's own address; new address = contacts scanned and
sender not known; primary = `CATEGORY_PERSONAL`); then `cfg.unknown_action` ("label" →
`<prefix>/unknown`, "skip" → record only). `new_sender` is always applied (unless dry-run).
Contacts: `bootstrap()` stores the history pointer, then scans SENT; each poll first adds the
recipients of history messages added with (or labelAdded) `SENT`, before classifying; recovery also
scans `SENT after:` the recovery start.
History expiry: scan inbox mail `after:` the start of the last successful poll (Store
`last_ok_poll_start`, minus an hour of slack), capped at `cfg.recovery_max_days` and never before
Store `bootstrap_ts` (written by `bootstrap()`): mail that predates setup stays backfill-only. Dry-run records, never
modifies. Feedback: if the user removes our label and/or adds a different one of ours on a message
we decided, record `(predicted, corrected)`; corrected=None when only removed.
Teacher: label ids whose names match `cfg.teacher_names()` (case-insensitive, never under our prefix;
`learn.teacher = "auto"` needs ≥ 3 of them in the account) are read from history events on decided
mail and from the message at classification; the final set decides (none left: the row is deleted).
Each classified batch: model.predict → `learn.base_scores` + `learn.features` → personal head (if
active) → policy.decide; the decision stores the base scores and features. `recover()` records a
history gap.

### config.py
TOML at `paths.config_dir/config.toml`; `EMAIL_TOWN_LABELER_HOME` overrides all paths (Docker: `/data`).
```toml
[gmail]
label_prefix = "e"
poll_seconds = 60
skip_label_names = []        # e.g. labels another tool owns
[model]
ref = "rules"
min_confidence = 0.55
unknown_action = "skip"
device = "cpu"
allow_remote_endpoint = false
keep_loaded_minutes = 10     # -1 .. 1440; run: end the model process after this long without mail
[engine]
dry_run = false
recovery_max_days = 30
[policy]
action_threshold = 0.2       # 0 < x <= 1
promotional_threshold = 0.6  # 0 .. 1
bulk_promotional_threshold = 0.5  # 0 .. 1; bulk mail
protect_known_contacts = true
new_sender = true
contacts_scan_days = 730     # 1 .. 3650
contacts_scan_limit = 5000   # 0 .. 100000
[learn]                      # only keys the user set are written back (QUIET_SECTIONS)
auto = true                  # interval_hours = 24, min_new_signals = 20, min_examples = 30,
teacher = "auto"             # prior_strength = 10, *_weight, teacher_wait_days = 3, confirm_days = 7,
tune_policy = true           # action_recall_target = 0.9, promo_important_max_rate = 0.01,
                             # max_examples = 20000 (see configuration.md)
[updates]
check = true                 # update_check.py; false: never
[teacher_labels]             # optional: meaning -> Town label name
```
Files: `config_dir/client_secret.json`, `config_dir/token.json`, `data_dir/state.sqlite`,
`data_dir/personal.json` (learn.py), `data_dir/update-check.json` (update_check.py),
`data_dir/models/`, `data_dir/logs/`.

### cli.py (`email-town-labeler …`)
`setup` (wizard: client secret → login → pick model → dry run on 5 newest → offer service install),
`login [--headless]`, `run` (foreground daemon), `once`, `backfill [--days N] [--limit N] [--dry-run]`,
`status [--json] [--redact]`, `undo`, `labels rename-prefix NEW [--dry-run]`, `model list|pull <ref>|info`, `personalize [--reset]` (head backends: refit the head; else
`learn`), `learn [--dry-run] [--reset] [--export FILE] [--json]`,
`service install|uninstall|status`, `contacts rebuild|count [--json]|list --yes-show-addresses`,
`doctor [--redact]` (checks: config, token, scopes, Gmail
reachable, model loads, labels exist), `gcp-setup --print`, `--version`. `--home` / `-v` work
before or after the command. `run`, `once`, `backfill`, `undo` and `labels` hold `lock.InstanceLock(data_dir)`;
a second instance exits 1. `status` is unhealthy when: not logged in, or no successful poll and
setup (`bootstrap_ts`, else the token's mtime) is older than 15 min, or the last successful poll is
older than `max(10 × poll_seconds, 15 min)` (the problem then names the open error, if any).
`last_error` (JSON `{error, at, failures_in_a_row}`, text row `last error`) is shown only while the
last poll failure is newer than the last successful poll; `run` stores `last_error`,
`last_error_ts` and `poll_failures` in `kv` on each failure.
Exit codes: 0 ok, 1 error, 2 usage. After the command, `main` calls
`update_check.after_command` (never raises, never changes the exit code); `run` calls
`update_check.log_known_update` at start-up.

### update_check.py
```python
LATEST_URL = "https://github.com/scamai/email-town-labeler/releases/latest/download/latest.json"
USER_AGENT = "email-town-labeler"   # the only header we set; no version, cookie, token or query
INTERACTIVE = {"setup", "status", "doctor", "model list", "model pull"}
after_command(args, paths, load_config) -> None  # cli.main, after the command
log_known_update(paths, load_config) -> None     # run: cache only, one INFO line
fetch_latest(opener=None, *, url=LATEST_URL, timeout=2.0) -> str   # "X.Y.Z" or raises
```
`after_command` checks only for an INTERACTIVE command, stdout a TTY, no `--json`, a release
`__version__` (X.Y.Z), none of `EMAIL_TOWN_LABELER_NO_UPDATE_CHECK` / `DO_NOT_TRACK` / `CI`
set, and `[updates] check` true; at most once per 24 h, cached (failures too) in
`data_dir/update-check.json`, written before the request. The first check ever prints
`FIRST_RUN` (what is fetched, how to turn it off). A newer version prints one stderr line: the
version, the release URL and an upgrade command built from constants (the repository's tag; never
a bare PyPI name). `latest.json` = `{"version": "X.Y.Z"}`, attached by `release.yml`; anything
else in it is ignored. 2 s in all; errors go to debug logs only. Output is stripped of control
characters.

## Test strategy
- Unit tests per module with fakes; no network, no weights, runs in <30 s on all OSes.
  `tests/conftest.py` turns the update check off for every test (and fails a test that builds its
  real opener); `tests/test_update_check.py` turns it on with fakes and a server on 127.0.0.1.
- `tests/test_e2e.py`: real `GmailClient` + `fake_service` + `rules` model + `Engine` through a
  simulated day: bootstrap → new mail (with injected API failures) → label → user correction →
  feedback → expired history → restart → backfill → trash/spam → undo; asserts no double labels,
  nothing outside the prefix touched, and no mail content in logs.
- ML backends: tests skip cleanly when extras are missing; a tiny randomly-initialised head tests
  the numpy path.


## Client workflow contracts

`workflow.py` is independent of the classifier and local state store:

- `audit_labels(client, cfg)` lists labels, then gets full resources for the parent and expected
  class labels; missing, hidden, conditional, unknown and concurrently renamed labels are not
  visibility passes. `labels check` exits 1 on an incomplete audit or API error.
- `show_labels(client, cfg, dry_run=...)` is explicit opt-in. It creates only missing configured
  class labels/parent and patches only their two visibility fields. It does not change existing
  colors, message labels, read state or learning. Actual CLI repair holds the account lock;
  read-only check/dry-run can run concurrently. Interrupted repairs can be rerun.
- `daily_plan(cfg, day=..., timezone=...)` generates calendar-day search windows using epoch
  seconds. Both midnights are resolved separately across DST; default timezone is system local.
  Ambiguous quote/backslash/control characters in search label names cause a clear error.
- `inspect_inbox` queries Gmail IDs only with `limit + 1`, returns capped counts plus `truncated`,
  and emits no mail content or IDs. Views overlap, are inbox-only and are not a transactional
  snapshot or authoritative unfinished-task counts. No completion state is added.
- `GmailClient.get_label` reads full label definitions; `show_label` patches only Gmail web
  visibility. Neither establishes IMAP subscription or client-side display behavior.
- `Target.instance` is optional and validated before any service mutation. A name consistently
  selects the launchd label/plist, systemd unit/file or Windows task across all lifecycle methods.
  `None` preserves the original identities. Names must be unique per OS user and separate account
  homes are still required. Setup/status/doctor accept the same target through `--service-name`;
  no automatic account registry or model sharing is implied.

CLI examples, actual-client boundaries and the synthetic-account acceptance protocol are in
[client-workflow.md](client-workflow.md). Real-mail content must not be added to those records.


## Explicit desktop mail operations

The automatic classifier remains label-only. The desktop workbench has separate authenticated
`/api/mail-action` and `/api/send` endpoints: selected message IDs are resolved against the
current account-scoped list before provider access. Per-account locks serialize readers and
writers; epochs discard a refresh started before a write or folder switch. Folder state is
shared by tabs connected to the same local workbench.

`desktop/mail.py` validates recipients, MIME headers and bounded attachments. Private
`workbench/mail/mail.sqlite` holds explicitly saved draft content and durable request-ID
receipts. Reserve a content digest before remote I/O; duplicate IDs with changed content are
rejected. A restart makes unfinished receipts unknown rather than replaying them. Send accepts
an explicit account ID; replies must use the originating account. SMTP recipient-level partial
results preserve drafts; successful cleanup atomically compares the latest saved draft.

Mailbox actions are explicit read/unread, star/unstar, archive, trash and restore. Two are automatic, both
archive only, both off until the user turns them on, at most once per message, and never for starred mail or
mail the user marked as needing them: archiving new mail of one sender and category, and archiving what Claude
sorted as not needing the user. The second runs only for readers that can restore a message by its id
(`restores_by_id`, Gmail), so every one of them can be put back from the page. The model's answer is limited in
code (`desktop/sorting.py`): mail leaves unread only when a program plainly sent it, mail from personal addresses and the user's own
organisation is never offered for Trash,
and an unsure, missing or unreadable answer leaves the message where it is. No permanent
delete endpoint exists. IMAP uses server-advertised special-use folders and UID MOVE with
UIDVALIDITY checks; servers without safe MOVE are rejected rather than using global EXPUNGE.
Gmail writes use a one-shot fixed-origin HTTPS transport because httplib2 can replay POSTs
underneath googleapiclient's outer retry limit. See the linked upstream implementation comment
and `test_gmail_write_transport_does_not_retry_an_accepted_post_with_lost_response`.

Attachment downloads are authenticated, bounded and forced as downloads; no email script or
attachment bytes are executed in the workbench. Session tokens never enter browser cookies or
attachment URLs. Drafts are local, not provider draft synchronization. Provider write capability
is derived from granted scopes or explicit SMTP configuration; broad grants are not silently
requested during refresh. See the desktop guide for limits and unverified provider acceptance.

Image preview contract: `GmailClient.get_records(..., include_html=True)` is desktop-only opt-in;
default classifier records omit HTML. All readers supply transient `body_html` and attachment `content_id`
metadata, including unnamed CID parts and Graph inline-only messages. The manager keeps the HTML only in its
in-memory body cache (never in `/api/message`, `/api/state` or the disk cache) and extracts at most 50
validated image descriptors into `/api/message`'s `images` list, plus `has_html` and `external_images`. Each descriptor has
`alt` and either an HTTPS `url` or `attachment_id` plus a supported raster `type`. `/api/state` has no images.
`GET /api/image?id=...&attachment_id=...` requires the normal bearer header, accepts only attachments
referenced by that loaded message, and checks raster signatures and the 8 MiB limit. It cannot proxy URLs.

Formatted view contract (`desktop/htmlview.py`): `GET /api/message-view?id=...&remote=0|1` (bearer) checks
the message has HTML and returns `/view/<token>`, an unguessable address bound to that message and image
choice for 30 minutes (32 at most), because an iframe cannot send the bearer header. `/view/<token>` serves
the allowlist-sanitized document and `/view/<token>/image/<attachment id>` its CID images, both with
`default-src 'none'; img-src 'self' data: [https:]; style-src 'unsafe-inline'; form-action 'none'` plus a
CSP sandbox without scripts or forms. The page embeds it in an iframe sandboxed the same way; WebKit then
refuses listeners in the frame, so focus returns to the app on click, copy reads the frame's selection,
and the height is measured on load and resize.
The browser renders separate image elements below plaintext; no sender DOM, CSS, script, srcset or event
attributes enter the page. Embedded downloads are sequential with a 15-second timeout and 32 MiB Blob
budget. External loads require an explicit click for the current preview, use no referrer, and receive
no workbench token. Preview changes abort pending requests and revoke Blob URLs; stale callbacks do not
change the next message. See `tests/test_desktop_images.py` and `scripts/check_images_ui.py`.


## Desktop layout and alignment

Design Read: a daily multi-account mail workbench, optimized for scanning, batch handling and
replying, using the existing quiet surfaces and category hues. This is the Standard evolve lane:
recompose existing controls, keep provider behavior and original-mail safety contracts unchanged.

- Platform: responsive browser UI launched locally on macOS; mouse, keyboard and touch layouts.
  This is not a new native window system: the desktop app shows the same UI in a native web view
  (pywebview, minimum window 800 x 560), with no layout of its own. No public-web SEO or signature animation is applicable.
- Profile: `clade.design-direction/v1`, variant `V2`, mode `evolve`, preset `product-quiet`,
  family `email-town-existing`, composition 2, motion 1, density 3, appearance `system`, signature none.
- Design system: existing `desktop/web/style.css` tokens and supplied house/envelope logo.
  The stylesheet defines the shared button, field, menu, navigation and dialog rules once.
  Existing runnable synthetic fixtures serve as the component/state preview, without another UI stack.
- Components: 40px main controls, 36px compact actions, 32px text actions; 6px controls, 8px dialogs,
  4px labels; 24px pane gutters (16px narrow). Six text sizes: 12/13/15/18/20/24px and three weights.
  System sans throughout, including the compose textarea. Input boundary tokens meet 3:1 contrast. Floating menus/dialogs alone use elevation;
  inset selection rails remain on messages and category navigation. Visible focus, pressed, selected,
  disabled and loading states share tokens. Only color and drawer position transition; reduced motion
  disables those transitions.
- Screens: inbox/sent/archive/trash lists, selected batches, reading pane, compose/reply/forward,
  drafts, add/reauthorize/manage-account and category dialogs, empty/search/error states.
- Hierarchy: Compose is the global primary action; account enrollment lives with Accounts. List rows
  use sender/time, subject, then category/account. Classification provenance remains available in
  accessibility text and preview tooltips, without repeating a full technical line per message.
- Selection: one count and selection strip; batch actions appear only with a selection. Native details
  disclosures hold secondary actions. Mailbox and local actions have separate labels. Inapplicable
  Trash/Restore actions are hidden, while unavailable grants remain disabled.
- Reading: archive/trash in the top action strip, subject and envelope next, then reply/forward and
  body (formatted when the message has HTML, plain text otherwise). Recipient headers precede the body. Full-width list replacement below 1200px avoids
  the old implicit second grid row; Back restores focus. Below 768px the sidebar is a drawer with a
  dismissible backdrop, keyboard containment, manual refresh and an explicit close button.
- Compose: aligned label/input columns, inherited sans text, bounded scroll area and persistent
  footer. Long filenames wrap while Remove stays intact. IMAP server/port inputs align even when
  labels wrap. No content is added to or removed from the send payload by layout changes.

Benchmark and rejected patterns:

- [Gmail reading pane](https://support.google.com/mail/answer/9499937?hl=en) documents split and
  no-split arrangements; [Outlook layout](https://support.microsoft.com/en-us/outlook/mail/change-how-the-message-list-is-displayed-in-outlook)
  separates message list and reading-pane choices. We retain that distinction and use a deliberate
  no-split narrow layout rather than shrinking both panes.
- [Carbon table actions](https://www.carbondesignsystem.com/building-blocks/core/components/data-table/guidelines)
  supplies the contextual batch-action pattern; this UI retains mail rows rather than imitating a spreadsheet.
- [W3C reflow](https://www.w3.org/WAI/WCAG21/Understanding/reflow) supplies the 320 CSS pixel floor.
  Baseline counterexamples were wrapped preview button walls, two competing primary actions, repeated
  classification metadata, and a tablet preview pushed below the list. Marketing effects, new palette,
  and another prototype framework were rejected because they do not help these mail tasks.

Verification uses `check_desktop_ui.py`, `check_mail_ui.py` and `check_layout_ui.py`. Synthetic captures
cover light/dark at 390/768/1280/1440, 320px reflow, and compose at 390×640. Geometry assertions measure
shared left edges and field alignment, viewport containment and fixed-footer reachability; keyboard
checks cover reading/return, disclosure Escape and category-dialog focus restoration. Existing mail
flow checks still observe attachment bytes, drafts, uncertain sends and partial batch outcomes across
real loopback HTTP. No real messages are sent or moved by these checks.

The rendered review addressed four baseline hierarchy/layout findings, then corrected mobile filename
wrapping, label/input alignment, a desktop Back-button cascade defect, and viewport clipping of
wrapped bulk menus. Expired sessions show a reconnection error instead of a stale loading placeholder.
Popovers are clamped to available screen space and scroll internally when needed. Source design lint has zero
warnings; static HTML contrast cannot resolve external styles, so rendered category-palette checks are
used (worst light 5.53:1, dark 7.36:1). This is not a full accessibility certification: VoiceOver, physical
touch devices, user task-time measurements and other browser engines remain unverified.
