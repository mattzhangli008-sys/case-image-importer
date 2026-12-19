from unittest.mock import Mock

import pytest

from app import main
from app.pipeline import Pipeline


@pytest.mark.parametrize(
    ("endpoint", "expected_mode", "audit_action"),
    [
        (main.retry_task, "full", "retry"),
        (main.retry_ocr_task, "ocr", "retry_ocr"),
        (main.retry_matching_task, "matching", "retry_matching"),
        (main.retry_write_task, "write", "retry_write"),
    ],
)
def test_retry_endpoints_queue_the_expected_mode(monkeypatch, endpoint, expected_mode, audit_action):
    task = {"id": 7, "attempt_count": 2}
    updated = {}
    audit = Mock()
    monkeypatch.setattr(main, "fetch_task", lambda task_id: task)
    monkeypatch.setattr(main, "update_task", lambda task_id, status, stage, **values: updated.update(values))
    monkeypatch.setattr(main, "audit", audit)

    result = endpoint(7)

    assert result is task
    assert updated["processing_mode"] == expected_mode
    assert updated["attempt_count"] == 3
    audit.assert_called_once_with(7, audit_action)


@pytest.mark.parametrize("mode", ["full", "ocr", "matching", "write"])
def test_worker_dispatches_the_saved_retry_mode(monkeypatch, mode):
    pipeline = Mock()
    monkeypatch.setattr(main, "fetch_task", lambda task_id: {"processing_mode": mode})
    monkeypatch.setattr(main, "get_pipeline", lambda: pipeline)

    main._process_task(7)

    pipeline.run.assert_called_once_with(7, mode)


def test_pipeline_ocr_mode_stops_after_ocr(monkeypatch):
    pipeline = Pipeline(Mock(), Mock(), Mock(), Mock(), Mock(), Mock())
    monkeypatch.setattr(pipeline, "task", lambda task_id: {"id": task_id})
    pipeline.retry_ocr = Mock()
    pipeline.retry_write = Mock()
    pipeline.current_occurrences = Mock()

    pipeline.run(7, "ocr")

    pipeline.retry_ocr.assert_called_once_with(7, {"id": 7})
    pipeline.retry_write.assert_not_called()
    pipeline.current_occurrences.assert_not_called()


def test_pipeline_write_mode_skips_ocr_and_matching(monkeypatch):
    pipeline = Pipeline(Mock(), Mock(), Mock(), Mock(), Mock(), Mock())
    monkeypatch.setattr(pipeline, "task", lambda task_id: {"id": task_id})
    pipeline.retry_write = Mock()
    pipeline.retry_ocr = Mock()
    pipeline.current_occurrences = Mock()

    pipeline.run(7, "write")

    pipeline.retry_write.assert_called_once_with(7, {"id": 7})
    pipeline.retry_ocr.assert_not_called()
    pipeline.current_occurrences.assert_not_called()


def test_task_detail_exposes_only_the_four_retry_actions():
    from pathlib import Path

    root = Path(__file__).parents[1]
    index = (root / "web" / "index.html").read_text(encoding="utf-8")
    review = (root / "web" / "review.js").read_text(encoding="utf-8")
    controls = index.split('<div id="drawer"', 1)[1].split('<div id="writeSummary"', 1)[0]
    for label in ("重试", "重试OCR", "重试匹配", "重试写入"):
        assert label in controls
    for label in ("跳过", "回放"):
        assert label not in controls
    assert "deleteCurrent" in controls
    assert 'data-name="${esc(t.name)}" onclick="deleteTask(' in index
    assert "按最新 CRF 重新判断" not in review
    assert "重新回读核验" not in review
