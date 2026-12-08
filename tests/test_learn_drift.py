"""What a label means differs between people and drifts over time (learn.py): signals fade with age, and a
personal head is only used if, fit on earlier signals, it predicts later ones. Made-up scores only."""

from __future__ import annotations

import hashlib
from collections import Counter

import numpy as np
import pytest

from email_town_labeler import learn
from email_town_labeler.config import Config, ConfigError, config_from_dict, dump_config
from email_town_labeler.engine import DAY
from email_town_labeler.state import Store
from email_town_labeler.taxonomy import CLASSES

K = len(CLASSES)
NOW = 1_000_000_000.0
POL = {"action_threshold": 0.2, "promotional_threshold": 0.6}
NL, PR, UP = CLASSES.index("newsletters"), CLASSES.index("promotional"), CLASSES.index("updates")
BULK = [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]


def scores_for(y: int, rng, *, strength=3.0, confuse: tuple[int, float] | None = None) -> np.ndarray:
    z = rng.normal(0, 1, K)
    z[y] += strength
    if confuse:
        z[confuse[0]] += confuse[1]
    return z - np.log(np.exp(z).sum())


def look_alikes(n: int, seed: int) -> np.ndarray:
    """Bulk newsletters the model scores as promotional (newsletters a close second)."""
    rng = np.random.default_rng(seed)
    return np.array([scores_for(NL, rng, confuse=(PR, 4.0)) for _ in range(n)])


def period(store, n, *, start, end, says, applied, seed, prefix):
    """n decisions spread evenly from `start` to `end` days before NOW. Every other one is a look-alike we
    labeled `applied` and you filed as `says` an hour later (a correction when they differ); the rest is
    mail the model clearly gets right, whose label you kept."""
    rng = np.random.default_rng(seed)
    for i in range(n):
        ts = NOW - (start - (start - end) * i / max(n - 1, 1)) * DAY
        mid = f"{prefix}{i}"
        if i % 2 == 0:
            z = scores_for(NL, rng, confuse=(PR, 4.0))
            store.record_decision(mid, applied, 0.9, {}, "m@1", True, scores=z.tolist(), feats=BULK)
            if says != applied:
                store.record_feedback(mid, applied, says)
                store._db.execute("UPDATE feedback SET ts = ? WHERE msg_id = ?", (ts + 3600, mid))
        else:
            z = scores_for(int(rng.choice([0, 3, 4, 5, 6])), rng, strength=6.0)
            top = CLASSES[int(z.argmax())]
            store.record_decision(mid, top, 0.9, {}, "m@1", True, scores=z.tolist(), feats=[0.0] * learn.F)
        store._db.execute("UPDATE decisions SET ts = ? WHERE msg_id = ?", (ts, mid))


def flipped(tmp_path, *, old_says, now_says, now_applied):
    """About a year ago you corrected 300 look-alikes to `old_says`; over the last two months, 150 to
    `now_says`. Twice as many old corrections as new ones: counted alike, the old habit wins."""
    s = Store(tmp_path / "s.sqlite")
    period(s, 600, start=400, end=300, says=old_says, applied="promotional", seed=1, prefix="old")
    period(s, 300, start=60, end=8, says=now_says, applied=now_applied, seed=2, prefix="new")
    return s


def used_on_look_alikes(art: learn.Artifact) -> Counter:
    """What labels look-alikes get now: through the head if it is active, else the model's own."""
    z, f = look_alikes(200, seed=123), np.tile(BULK, (200, 1))
    P = art.active_head.proba(z, f) if art.active_head else np.exp(z)
    return Counter(CLASSES[i] for i in P.argmax(axis=1))


def head_on_look_alikes(art: learn.Artifact) -> Counter:
    assert art.head is not None
    z, f = look_alikes(200, seed=123), np.tile(BULK, (200, 1))
    return Counter(CLASSES[i] for i in art.head.proba(z, f).argmax(axis=1))


def random_split_gate(ex: learn.Examples, cfg: Config) -> bool:
    """The check this replaced: 5 folds by message id, past and future mixed. Kept here as the control
    that shows the drift fixtures can tell the two apart."""
    lam = cfg.learn_prior_strength
    folds = np.array([int(hashlib.sha256(i.encode()).hexdigest()[:8], 16) % 5 for i in ex.ids])
    P = np.zeros((len(ex), K))
    for k in range(5):
        test = np.flatnonzero(folds == k)
        W, c = learn.fit(ex.take(np.flatnonzero(folds != k)), lam=lam)
        P[test] = learn.softmax(ex.X[test] @ W.T + c)
    Pb = learn.base_proba(ex)
    th = learn.tune_policy(P, ex, current=POL, cfg=cfg)[0]["action_threshold"]
    tb = learn.tune_policy(Pb, ex, current=POL, cfg=cfg)[0]["action_threshold"]
    return learn.better(
        learn.metrics(P, ex, action_threshold=th), learn.metrics(Pb, ex, action_threshold=tb)
    )[0]


# -- recency ----------------------------------------------------------------------------------------
def test_recency_halves_every_half_life():
    r = learn.recency(np.array([0, 90, 180, -5]) * DAY, 90)
    assert r == pytest.approx([1.0, 0.5, 0.25, 1.0])  # a clock that moved back counts as new
    assert (learn.recency(np.array([0, 400]) * DAY, 0) == 1.0).all()  # 0 = never fades
    assert learn.wmean(np.array([1.0, 0.0]), np.array([3.0, 1.0])) == 0.75
    assert learn.wmean(np.array([1.0, 0.0]), np.zeros(2)) == 0.5  # all underflowed: count alike
    assert learn.wmean(np.zeros(0), np.zeros(0)) is None


def test_each_signal_is_dated_when_it_was_given(tmp_path):
    s = Store(tmp_path / "s.sqlite", clock=lambda: NOW - 1 * DAY)
    z, f = learn.base_scores(learn.Prediction("orders", 1.0, {"orders": 1.0})), [0.0] * learn.F
    for mid in ("corrected", "removed", "taught", "kept", "skewed"):
        s.record_decision(mid, "orders", 0.9, {}, "m@1", True, scores=z, feats=f)
        s._db.execute("UPDATE decisions SET ts = ? WHERE msg_id = ?", (NOW - 300 * DAY, mid))
    s.record_feedback("corrected", "orders", "travel")  # a year-old message, corrected yesterday
    s.record_feedback("removed", "orders", None)
    s.record_feedback("skewed", "orders", "updates")
    s._db.execute("UPDATE feedback SET ts = ? WHERE msg_id = 'skewed'", (NOW + 30 * DAY,))
    ex = learn.collect(s, "m@1", Config(learn_teacher="off"), now=NOW)
    got = {i: (k, t, r) for i, k, t, r in zip(ex.ids, ex.kind, ex.t, ex.r)}
    assert got["corrected"][:2] == ("correction", NOW - DAY) and got["removed"][1] == NOW - DAY
    assert got["corrected"][2] == pytest.approx(2 ** (-1 / 90))
    assert got["kept"][:2] == ("confirm", NOW - 300 * DAY)  # silence: when we decided, you saw it
    assert got["kept"][2] == pytest.approx(2 ** (-300 / 90))
    assert got["skewed"][1:] == (NOW, 1.0)  # a time after now (clock skew) counts as now, not more
    w = dict(zip(ex.ids, ex.w))
    assert w["corrected"] == pytest.approx(2.0 * 2 ** (-1 / 90))  # kind weight x recency
    # a teacher label is dated when it appeared on the message
    s.record_teacher("taught", "travel")
    ex = learn.collect(s, "m@1", Config(learn_teacher="on"), now=NOW)
    assert dict(zip(ex.ids, ex.t))["taught"] == NOW - DAY


# -- forward in time --------------------------------------------------------------------------------
def _examples(kinds, t, y=None):
    n = len(kinds)
    rng = np.random.default_rng(5)
    Z = np.array([scores_for(int(rng.integers(K)), rng) for _ in range(n)]).reshape(n, K)
    X = np.hstack([Z, np.zeros((n, learn.F))])
    y = np.asarray(y if y is not None else rng.integers(0, K, n))
    return learn.Examples(
        X, y, np.full(n, -1), np.ones(n), list(kinds), [str(i) for i in range(n)], np.asarray(t, float)
    )


def test_time_blocks_follow_time_and_split_strong_signals_evenly():
    # listed newest first, as the store gives them; two confirms sit between strong signals
    t = [9, 8, 7, 6, 5, 5, 4, 3, 2, 1, 0, 0]
    kinds = ["correction"] * 5 + ["confirm"] + ["teacher"] * 2 + ["confirm"] + ["removal"] * 3
    b = learn.time_blocks(_examples(kinds, t), blocks=3)
    assert Counter(b[np.isin(kinds, learn.STRONG)]) == {0: 4, 1: 3, 2: 3}
    order = np.lexsort((-np.arange(len(t)), t))
    assert (np.diff(b[order]) >= 0).all()  # oldest block first, never back
    # a weaker signal joins the block of the next strong one; equal times keep the store's order
    assert b[5] == b[4] and b[8] == b[7]
    assert (learn.time_blocks(_examples(["confirm"] * 4, [0, 1, 2, 3])) == 0).all()  # nothing strong
    assert len(learn.time_blocks(_examples([], []))) == 0


def test_forward_predictions_never_see_later_signals():
    n = 120
    t = np.arange(n, 0, -1, dtype=float)  # newest first
    ex = _examples(["teacher"] * n, t)
    P, seen = learn.forward(ex, lam=1.0)
    b = learn.time_blocks(ex)
    assert (seen == (b > 0)).all() and np.allclose(P[~seen], 0)
    # rewrite what you said in the newest block: no prediction may change, every one came from before it
    later = ex.take(np.arange(n))
    later.y = np.where(b == learn.BLOCKS - 1, (ex.y + 1) % K, ex.y)
    assert np.allclose(learn.forward(later, lam=1.0)[0], P)
    # rewrite block 2: blocks 1 and 2 stand, block 3 on does not
    mid = ex.take(np.arange(n))
    mid.y = np.where(b == 2, (ex.y + 1) % K, ex.y)
    P2 = learn.forward(mid, lam=1.0)[0]
    assert np.allclose(P2[b <= 2], P[b <= 2]) and not np.allclose(P2[b == 3], P[b == 3])


def test_forward_weights_are_what_a_run_at_that_time_would_have_used():
    n, hl = 90, 30.0
    t = NOW - np.linspace(0, 200, n) * DAY  # newest first, over 200 days
    ex = _examples(["correction"] * n, t)
    ex.r = learn.recency(NOW - ex.t, hl)
    ex.w = 2.0 * ex.r
    P, _ = learn.forward(ex, lam=3.0)
    b = learn.time_blocks(ex)
    for k in (1, 3, 5):
        start = ex.t[b == k].min()
        train = np.flatnonzero(b < k)
        then = ex.take(train)
        then.w = 2.0 * learn.recency(start - then.t, hl)
        W, c = learn.fit(then, lam=3.0)
        # warm starts leave ~0.003 of optimizer tolerance; weights as of now instead are off by 0.16 or more
        assert np.allclose(P[b == k], learn.softmax(ex.X[b == k] @ W.T + c), atol=0.01)


# -- a label that changed meaning -------------------------------------------------------------------
def test_an_old_habit_you_dropped_is_not_learned(tmp_path):
    """A year ago you filed look-alikes as newsletters; now you file them as promotional, as the model
    does. Counted alike, the old corrections outnumber the new 2:1 and the fitted head still says
    newsletters. Mixing past and future, the old check passed it; forward in time it is refused."""
    s = flipped(tmp_path, old_says="newsletters", now_says="promotional", now_applied="newsletters")
    flat = Config(learn_half_life_days=0)  # the forward check alone, signals not fading
    res = learn.run(s, "m@1", flat, current_policy=POL, base_policy=POL, now=NOW)
    a = res.artifact
    assert res.examples["correction"] == 450
    assert head_on_look_alikes(a).most_common(1)[0][0] == "newsletters"  # the stale habit
    assert random_split_gate(learn.collect(s, "m@1", flat, now=NOW), flat)  # control: used to pass
    assert not a.active and "not better" in a.reason
    assert a.metrics["validation"] == f"forward, {learn.BLOCKS} time blocks"
    assert used_on_look_alikes(a).most_common(1)[0][0] == "promotional"
    # with signals fading (the default) the result is the same: what you say now
    dflt = learn.run(s, "m@1", Config(), current_policy=POL, base_policy=POL, now=NOW).artifact
    assert used_on_look_alikes(dflt).most_common(1)[0][0] == "promotional"


def test_a_new_meaning_replaces_the_old_one(tmp_path):
    """A year ago you filed look-alikes as newsletters; now you file them as updates. The model is wrong
    either way, so a head helps; but only fading old signals makes it follow what you do now."""
    s = flipped(tmp_path, old_says="newsletters", now_says="updates", now_applied="newsletters")
    res = learn.run(s, "m@1", Config(), current_policy=POL, base_policy=POL, now=NOW)
    a = res.artifact
    assert a.active, a.reason
    assert used_on_look_alikes(a)["updates"] >= 190
    assert a.metrics["half_life_days"] == 90.0
    # control: counted alike, the head that passes keeps the old meaning
    flat = learn.run(s, "m@1", Config(learn_half_life_days=0), current_policy=POL, base_policy=POL, now=NOW)
    assert flat.artifact.active and used_on_look_alikes(flat.artifact)["newsletters"] >= 190


def test_with_no_recent_signals_the_head_drifts_back_to_the_model(tmp_path):
    """Corrections that all stopped long ago still count, but less than the prior's pull, so the head moves
    back toward the unchanged model as they age."""
    s = Store(tmp_path / "s.sqlite")
    period(s, 600, start=60, end=8, says="updates", applied="promotional", seed=3, prefix="m")
    shift = {}
    for age in (0, 720):
        art = learn.run(s, "m@1", Config(), current_policy=POL, base_policy=POL, now=NOW + age * DAY).artifact
        shift[age] = art.metrics["shift_l2"]
    assert shift[720] < shift[0] / 2


# -- config -----------------------------------------------------------------------------------------
def test_half_life_config():
    assert Config().learn_half_life_days == 90.0
    cfg = config_from_dict({"learn": {"half_life_days": 0}})
    assert cfg.learn_half_life_days == 0 and "half_life_days = 0" in dump_config(cfg)
    for bad in (-1, 3651, float("nan")):
        with pytest.raises(ConfigError, match="half_life_days"):
            config_from_dict({"learn": {"half_life_days": bad}})


def test_rates_count_recent_signals_more():
    """Accuracy, kept-label accuracy and action-needed recall weigh each signal by recency, as training does:
    an old miss matters less than a new hit."""
    P = np.full((4, K), 0.01)
    P[0, NL] = P[1, UP] = P[2, learn.A] = P[3, PR] = 0.9  # rows 0, 2 right; row 1 wrong; row 3 kept, wrong
    ex = learn.Examples(
        np.zeros((4, K + learn.F)),
        np.array([NL, NL, learn.A, NL]),
        np.full(4, -1),
        np.ones(4),
        ["correction", "correction", "teacher", "confirm"],
        list("abcd"),
        r=np.array([1.0, 0.25, 1.0, 1.0]),
    )
    m = learn.metrics(P, ex, action_threshold=0.5)
    assert m["acc_strong"] == pytest.approx(2 / 2.25) and m["acc_confirm"] == 0.0
    assert m["action_recall"] == 1.0
    # action recall: two old misses at 0.05 and eight new hits at 0.4; keeping 0.9 of it
    Pa = np.full((10, K), 0.01)
    Pa[:, learn.A] = [0.05] * 2 + [0.4] * 8
    acts = learn.Examples(
        np.zeros((10, K + learn.F)),
        np.full(10, learn.A),
        np.full(10, -1),
        np.ones(10),
        ["teacher"] * 10,
        [str(i) for i in range(10)],
        r=np.array([0.01] * 2 + [1.0] * 8),
    )
    new, _ = learn.tune_policy(Pa, acts, current=POL, cfg=Config())
    assert new["action_threshold"] == 0.2  # counted alike, the old misses would pull it down to 0.05
    flat = learn.Examples(acts.X, acts.y, acts.neg, acts.w, acts.kind, acts.ids)
    assert learn.tune_policy(Pa, flat, current=POL, cfg=Config())[0]["action_threshold"] == 0.05
