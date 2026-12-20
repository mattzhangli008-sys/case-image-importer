"""Offline counterfactuals on the same saved proposals, with actual mock readback."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
from unittest.mock import patch

from app import row_mapping
from app.decisions import hold
from app.reports import reconcile_candidates
from replay_export import sections, simulate


def ablate(data, mode, threshold):
    bind = row_mapping.bind_rows

    def restricted(fields, candidates, group, pages, boxes=None, threshold=.75):
        result = bind(fields, candidates, group, pages, boxes, threshold)
        if mode == "without_local":
            for x in result:
                x.pop("page_local", None)
        return result

    def pairs(fields, items):
        reconcile_candidates(fields, items)
        eligible = {}
        for x in items:
            if x.get("mapped_by") == "source_row" and x["disposition"] in ("auto", "consistent"):
                eligible.setdefault(x["occurrence_id"], set()).add(x["field_id"])
        for x in items:
            if (x.get("mapped_by") == "source_row" and x["disposition"] == "auto"
                    and len(eligible[x["occurrence_id"]]) < 2):
                hold(x, "missing_fact")

    with ExitStack() as stack:
        if mode == "without_local":
            stack.enter_context(patch.object(row_mapping, "bind_rows", restricted))
        if mode == "model_only":
            stack.enter_context(patch.object(row_mapping, "_row_transcripts", return_value=[]))
        if mode == "without_stacked":
            stack.enter_context(patch.object(row_mapping, "_stacked_rows", return_value=[]))
        if mode == "without_geometry":
            stack.enter_context(patch("app.pipeline.page_boxes", return_value={}))
        if mode == "require_pair":
            stack.enter_context(patch("app.pipeline.reconcile_candidates", pairs))
        return simulate(data, threshold, True)["added"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--threshold", type=float, default=.75)
    args = parser.parse_args()
    for index, path in enumerate(args.files, 1):
        data = sections(path)
        print(json.dumps(dict(sample=f"S{index:02}", threshold=args.threshold,
                              counts={mode: ablate(data, mode, args.threshold) for mode in
                                      ("combined", "model_only", "without_local", "without_stacked", "without_geometry", "require_pair")})),
              flush=True)
