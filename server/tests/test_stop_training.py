import os

from fastapi.testclient import TestClient

from app import admin, stop_training
from app.main import create_app
from training import recipe


def test_strict_qualification():
    metrics = {condition: {"pain": [20, 20], "stop": [20, 20], "negative": [0, 40]}
               for condition in recipe.CONDITIONS}
    assert recipe.passes(metrics)
    for condition in recipe.CONDITIONS:
        for name in recipe.KEYS:
            for bad in ([19, 20], [19, 19], [0, 0], [21, 20]):
                metrics[condition][name] = bad
                assert not recipe.passes(metrics)
            metrics[condition][name] = [20, 20]
        metrics[condition]["negative"] = [1, 40]
        assert not recipe.passes(metrics)
        metrics[condition]["negative"] = [0, 40]
    assert not recipe.passes({})


def test_worker_has_no_app_credentials(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "example")
    monkeypatch.setenv("ADMIN_TOKEN", "example")
    assert not {"GEMINI_API_KEY", "ADMIN_TOKEN"} & stop_training.child_env().keys()


def test_queue_admin_only(tmp_path, monkeypatch):
    monkeypatch.setattr(stop_training, "WORK", tmp_path / "job")
    monkeypatch.setenv("ADMIN_TOKEN", "fixture")
    monkeypatch.setattr(admin, "supervised", lambda: False)
    key = {"X-Admin-Key": "fixture"}
    client = TestClient(create_app(voice_connect=object()))
    assert client.post("/api/admin/train-stop").status_code == 401
    assert client.post("/api/admin/train-stop", headers=key).status_code == 503
    assert stop_training.report()["stage"] == "disabled"
    if os.name != "nt":
        return
    monkeypatch.setattr(admin, "supervised", lambda: True)
    monkeypatch.setattr(admin, "pending_request", lambda: None)
    monkeypatch.setattr(admin, "busy", lambda service: True)
    assert client.post("/api/admin/train-stop", headers=key).status_code == 409
    monkeypatch.setattr(admin, "busy", lambda service: False)
    assert client.post("/api/admin/train-stop", headers=key).status_code == 202
    assert stop_training.report()["stage"] == "queued"
    assert client.post("/api/admin/train-stop", headers=key).status_code == 409
    assert not (stop_training.WORK / "venv").exists()


def test_transfer_only_after_development_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(stop_training, "WORK", tmp_path)
    previous = {"stage": "rejected", "reason": "validation below target"}
    assert stop_training.should_continue(previous)
    for stage in ("qualified", "failed", "rejected", "insufficient_data"):
        assert not stop_training.should_continue({"stage": stage})
    (tmp_path / "exam-used").touch()
    assert not stop_training.should_continue(previous)


def test_transfer_scores_require_correct_word_without_false_alarm():
    from training import transfer
    import numpy as np
    features = np.array([[1., -1.]])
    rows = [("room", "pain", features), ("room", "stop", features),
            ("room", "control", features)]
    result = transfer.measure(rows, np.eye(2), np.zeros(2))
    assert result["room"] == {"pain": [1, 1], "stop": [0, 1], "negative": [1, 1]}
    assert not transfer.passes(result)


def test_retry_cached_dataset_without_reusing_exam(monkeypatch, tmp_path):
    from training import corpus
    monkeypatch.setattr(stop_training, "WORK", tmp_path)
    result = {"stage": "insufficient_data", "errors": {"cv:ReadTimeout": 1}}
    assert stop_training.should_continue(result)
    (tmp_path / "exam-used").touch()
    assert not stop_training.should_continue(result)
    manifest = tmp_path / "cv17-test-stop.json"
    manifest.write_text('[{"row_idx": 33}]')
    rows, path = corpus.rows_for(tmp_path, "test", "stop", {}, lambda: None)
    assert path == manifest and rows == [{"row_idx": 33}]


def test_pooling_never_bridges_overlapping_contexts():
    from training import transfer
    import numpy as np
    frames = np.repeat([1., 3.], 20).reshape(-1, 1)
    for width in range(2, 6):
        result = transfer.smooth(frames, width)
        assert result.shape == (2 * (21 - width), 1)
        assert set(result.ravel()) == {1., 3.}


def test_pooled_retry_cannot_repeat_or_reuse_exam(tmp_path, monkeypatch):
    monkeypatch.setattr(stop_training, "WORK", tmp_path)
    previous = {"stage": "rejected", "reason": "validation plateau"}
    assert stop_training.should_continue(previous)
    (tmp_path / "pooled-requested").touch()
    assert not stop_training.should_continue(previous)


def test_expansion_never_reuses_exam_or_duplicates(tmp_path, monkeypatch):
    import numpy as np
    from training import corpus
    (tmp_path / "cv17-test-stop.json").write_text('[{"row":{"sentence":"หยุดก่อน"}}]', encoding="utf8")
    class Answer:
        def raise_for_status(self):
            pass

        def json(self):
            return {"rows": [{"row_idx": i, "row": {"sentence": word}}
                             for i, word in enumerate(("หยุดก่อน", "เจ็บ", "หยุด", "เจ็บ"))]}

    monkeypatch.setattr(corpus.requests, "get", lambda *args, **kwargs: Answer())
    monkeypatch.setattr(corpus, "cached", lambda root, key, fetch: np.array([int(key[-1])]))
    pages = list(corpus.extra_training(tmp_path, lambda: None, lambda *a, **k: None, []))
    assert len(pages) == 1
    assert [int(x[0]) for _, x in pages[0][1]] == [1, 2]


def test_status_survives_transient_windows_lock(tmp_path, monkeypatch):
    from training import run
    monkeypatch.setattr(run, "WORK", tmp_path)
    monkeypatch.setattr(stop_training, "WORK", tmp_path)
    original = run.Path.replace
    calls = []

    def replace(path, target):
        calls.append(target)
        if len(calls) < 3:
            raise PermissionError
        return original(path, target)

    monkeypatch.setattr(run.Path, "replace", replace)
    run.status("failed", reason="PermissionError")
    assert len(calls) == 3
    (tmp_path / "expansion-requested").touch()
    assert stop_training.should_continue(stop_training.report())
    (tmp_path / "retried-lock").touch()
    assert not stop_training.should_continue(stop_training.report())


def test_echo_trial_cannot_repeat_or_touch_exam(tmp_path, monkeypatch):
    monkeypatch.setattr(stop_training, "WORK", tmp_path)
    record = {"stage": "rejected", "reason": "public training batches exhausted"}
    assert stop_training.should_continue(record)
    (tmp_path / "echo-requested").touch()
    assert not stop_training.should_continue(record)
    (tmp_path / "echo-requested").unlink()
    (tmp_path / "exam-used").touch()
    assert not stop_training.should_continue(record)


def test_replay_delay_and_double_talk():
    import numpy as np
    from training import echo_trial
    rng = np.random.default_rng(33)
    residual = echo_trial.monitor_filter()
    speaker = np.repeat(rng.normal(size=21000), 4)
    near = rng.normal(size=len(speaker)) * .3
    mic = near + .6 * speaker + .16 * np.roll(speaker, 660)
    original = mic.copy()
    for delay in (-1600, 0, 3200, 16000):
        y = echo_trial.replay(mic, speaker, residual, 2, delay)
        assert np.linalg.norm(y-near) < .75 * np.linalg.norm(mic-near)
        assert .96 < np.dot(y, near)/np.dot(near, near) < 1.04
    unrelated = rng.normal(size=len(speaker))
    np.testing.assert_allclose(echo_trial.replay(mic, unrelated, residual, 2), mic, atol=1e-6)
    np.testing.assert_array_equal(echo_trial.replay(mic, None, residual), mic)
    np.testing.assert_array_equal(mic, original)


def test_trial_uses_identical_raw_examples_and_controls():
    import numpy as np
    from training import echo_trial, transfer
    rng = np.random.default_rng(1234)
    group = {key: [rng.normal(size=8400)] for key in (*recipe.KEYS, "room", "ai", "other")}
    args = (group, lambda x: x, 602, lambda: None, lambda *a, **k: None, "extract_validation")
    paired = echo_trial.paired(*args)
    original = transfer.bags(*args, 1)
    for rows in paired.values():
        assert len(rows) == len(original)
        for (cond, label, x), (c, k, y) in zip(rows, original):
            assert (cond, label) == (c, k)
            if rows is paired["raw"] or c in ("quiet", "room"):
                np.testing.assert_array_equal(x, y)


def test_monitor_replay_windows_and_timeout(monkeypatch):
    import numpy as np
    from training import monitor_trial
    frames = []

    class Monitor:
        DETECT_TIMEOUT = 2

        @staticmethod
        def recognize(frame, ref):
            frames.append((len(frame), len(ref) if ref else 0))
            return "stop_motion" if len(frames) == 5 else None

    x = np.ones(80000)
    times = []
    assert monitor_trial.detect(Monitor, x, x, lambda: None, times) == "stop_motion"
    assert len(times) == 5
    assert frames[0] == (16000, 33600)
    assert frames[-1] == (64000, 129600)
    Monitor.DETECT_TIMEOUT = -1
    assert monitor_trial.detect(Monitor, x, None, lambda: None, times) == "timeout"
    assert frames[-1] == (16000, 0)


def test_monitor_replay_does_not_repeat(tmp_path, monkeypatch):
    monkeypatch.setattr(stop_training, "WORK", tmp_path)
    record = {"stage": "rejected", "reason": "echo validation below target"}
    assert stop_training.should_continue(record)
    (tmp_path / "monitor-requested").touch()
    assert not stop_training.should_continue(record)
    assert not stop_training.should_continue({"stage": "rejected", "reason": "offline monitor diagnostics only"})


def test_fixed_recipe_syntax():
    for source in (stop_training.ROOT / "training").glob("*.py"):
        compile(source.read_bytes(), str(source), "exec")
