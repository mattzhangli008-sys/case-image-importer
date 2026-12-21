from app.main import task_view


def test_analysis_is_labeled_as_local_and_not_written():
    task = task_view({"id": 1, "status": "analysis_completed", "imported_field_count": 0})
    assert task["status_label"] == "分析完成（未写入病例）"
    assert task["status_message"] == "分析结果已保存在本地，业务病例写入数为 0"
