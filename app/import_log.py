"""Render a complete import trace as a downloadable plain-text file."""

import json
from collections.abc import Iterator

from .adapters import _without_query


_SECTIONS = (
    ("images", "图片证据与表单关联"),
    ("issues", "复核问题与处理记录"),
    ("write_batches", "写入批次与回读核验"),
    ("audits", "审计记录"),
    ("fields", "字段建议、证据与实际保存值"),
    ("field_matches", "CRF 字段匹配情况"),
    ("ai_runs", "AI 调用输入、输出与错误"),
)


def _record(row: dict) -> dict:
    """Decode SQLite JSON columns while keeping already parsed values."""
    result = {}
    for key, value in row.items():
        if key.endswith("_json"):
            name = key.removesuffix("_json")
            if name in row:
                continue
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except (TypeError, ValueError):
                    pass
            key = name
        result[key] = value
    return result


def _pretty(row: dict) -> str:
    return json.dumps(_record(row), ensure_ascii=False, indent=2, default=str) + "\n"


def render_import_log(task: dict) -> Iterator[str]:
    """Yield a human-readable snapshot of one task and its import history."""
    yield (
        f"\ufeff病例导入日志 · 任务 #{task['id']}\n"
        f"导出时间（UTC）  {task['exported_at']}\n"
        f"文件  {task['name']}\n"
        f"患者编号  {task.get('patient_no') or '未记录'}\n"
        f"专病库  {task.get('disease_dir') or '未记录'}\n"
        f"状态  {task['status_label']} ({task['status']}) · {task['status_message']}\n"
        f"错误  {task.get('error_code') or '无'}  {task.get('error_message') or ''}\n"
        "本文件仅包含导出时已保存的记录，含患者信息，请妥善保管。\n"
    )
    events = task["events"]
    yield f"\n=== 导入事件与步骤（{len(events)}） ===\n"
    for event in events:
        yield f"{event['created_at']}  #{event['id']}  {event['kind']}  {event['payload_json']}\n"

    # Avoid local paths, attachment URLs, and idempotency keys in a shareable log.
    excluded = {
        "path", "archived_path", "attachment_url", "idempotency_key",
        "ocr", "events", "steps", "diff", "case_snapshot", "schema_snapshot",
        "field_definitions",
    }
    excluded.update(key for key, _ in _SECTIONS)
    yield "\n=== 任务信息与报告分组 ===\n"
    yield _pretty({key: value for key, value in task.items() if key not in excluded})

    ocr = task.get("ocr")
    yield "\n=== OCR 原文 ===\n"
    yield ((ocr or {}).get("text") or "暂无原文") + "\n"
    if ocr:
        yield _pretty({key: value for key, value in ocr.items() if key != "text"})

    for key, label in _SECTIONS:
        rows = task.get(key) or []
        yield f"\n=== {label}（{len(rows)}） ===\n"
        for row in rows:
            if key == "images" and row.get("metadata", {}).get("url"):
                metadata = row["metadata"]
                row = {**row, "metadata": {**metadata, "url": _without_query(metadata["url"])}}
            yield _pretty(row)

    for key, label in (("case_snapshot", "病例原值快照"), ("schema_snapshot", "CRF 结构快照")):
        if task.get(key):
            yield f"\n=== {label} ===\n"
            yield _pretty(task[key])
    yield f"\n=== 任务 #{task['id']} 日志结束 ===\n"
