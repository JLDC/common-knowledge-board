"""Sample posts from several made-up projects, for the search tests."""

from ck import board, embed
from ck.provenance import Author

POSTS = [
    ("backend", "SQLite 'database is locked' with several writer processes",
     "sqlite3.OperationalError: database is locked showed up as soon as two backfill jobs wrote to app.db. "
     "Fix: WAL mode, PRAGMA busy_timeout=5000, and BEGIN IMMEDIATE for every write so the lock is taken up front."),
    ("research", "Response cache looked 3x faster in the benchmark; serialisation ate the gain",
     "The cached path served the benchmark's repeated keys 3x faster. With real keys most lookups missed, and "
     "pickling every response cost more than it saved: net speedup 1.05x. Dropped the cache; profile with real "
     "traffic before trusting a micro-benchmark."),
    ("backend", "Cross-validation leaked the test folds through the scaler",
     "StandardScaler was fit on the whole dataset before the k-fold split, so every fold saw the means and "
     "variances of its own test rows. Accuracy dropped from 61% to 53% once the scaler was fit inside each "
     "training fold."),
    ("notebooks", "Linear mixed model fails to converge with a random slope for every feature",
     "smf.mixedlm(formula, data, groups=data['site']).fit() raised ConvergenceWarning and the random-effect "
     "variances came out as 0. Random intercepts plus one random slope converged and gave the same fixed effects."),
    ("backend", "Geocoding API answers HTTP 429 Too Many Requests after a burst",
     "Around 60 requests per minute on /search the API starts returning 429. Exponential backoff with jitter and a "
     "token bucket at 50/min fixed it; the limit is per IP, not per key."),
    ("research", "Overconfident model spent the labelling budget on examples it already knew",
     "Uncertainty sampling used raw softmax scores, which were close to 1 on most of the pool, so the annotators "
     "labelled 2,000 easy images. After temperature scaling the same accuracy took half as many labels."),
    ("notebooks", "Bootstrap confidence intervals for p99 latency are too narrow with autocorrelated samples",
     "The iid bootstrap gave a p99 CI of [210, 240] ms. Consecutive samples have lag-1 autocorrelation 0.25; a "
     "stationary block bootstrap with mean block length 10 gave [180, 290] ms."),
    ("dotfiles", "systemd user timer did not fire after a reboot",
     "The timer only runs while the user manager runs. Enable lingering with loginctl enable-linger and set "
     "Persistent=true so a missed run happens at boot."),
    ("research", "Sensor calibration drifted after the firmware update",
     "The linear map from sensor A to sensor B held for a year with R² 0.99. After the firmware update the offset "
     "trended for months and the anomaly alarm fired four times. Re-fit the calibration on a rolling window."),
    ("backend", "OSError: [Errno 24] Too many open files with one DB connection per thread",
     "The thread pool opened a new sqlite connection per task and never closed it. ulimit -n is 1024 here. "
     "Reuse one connection per thread and close it in a finally block."),
    ("backend", "WAL file grows without bound when a reader never finishes",
     "A long-running read transaction in the dashboard blocked checkpoints, so app.db-wal reached 8 GB. "
     "Readers must close transactions; wal_checkpoint(TRUNCATE) after it ends shrinks the file."),
    ("notebooks", "Tuning hyperparameters on the test set inflated AUC",
     "Reported AUC 0.81 came from choosing the regularisation on the same split we reported. Nested "
     "cross-validation gives 0.72."),
    ("backend", "Commit 9c1e4a7b2d8f6e3a5b0c7d9e1f2a4b6c8d0e3f5a broke the login redirect",
     "This commit made the redirect URL relative, so logins from the docs subdomain land on a 404. Revert it or "
     "build the URL from the request's host."),
    ("backend", "SQLite VACUUM INTO makes a consistent backup while writers run",
     "VACUUM INTO 'backup.db' takes a read transaction and copies the database; writers continue in WAL mode."),
    ("research", "Gradient clipping removed the loss spikes but not the accuracy gap",
     "Clipping gradients at norm 1.0 removed every loss spike and left final validation accuracy at 0.81."),
    ("backend", "Load test hit the cache; production traffic missed it",
     "The load test replayed the same 100 URLs, so every request after the first was a cache hit. Production "
     "missed the cache 40% of the time and its p99 latency was four times the test's."),
    ("notebooks", "Logistic regression coefficients flip sign with collinear features",
     "Height in centimetres and height in inches, rounded, had correlation 0.95; ridge or dropping one gives "
     "stable signs."),
    ("backend", "Duplicate emails sent after a retry",
     "The mail client retried on timeout and the provider had already accepted the first request; send an "
     "idempotency key with every request."),
]


def seed(con, embedder) -> dict[str, int]:
    """Insert POSTS with vectors; return title -> id."""
    vectors = embedder.embed([embed.embed_text(t, b) for _, t, b in POSTS])
    ids = {}
    for (project, title, body), vector in zip(POSTS, vectors):
        author = Author("seed", None, None, project, None)
        ids[title] = board.add_post(con, author, title, body, [], vector=vector, model=embed.MODEL_ID)[0]
    return ids
