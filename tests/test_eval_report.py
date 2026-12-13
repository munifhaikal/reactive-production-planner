import json

from eval.report import load_latest_results


def test_report_ignores_extraction_results_and_separates_live_fallback(tmp_path):
    common = {"scenario": "practice1.json", "client": "planner-live", "report": {}, "llm_calls": 3}
    for filename, data in (
        ("01_live.json", {**common, "llm_fallbacks": 0}),
        ("02_live_fallback.json", {**common, "llm_fallbacks": 3}),
        ("extraction.json", {"accuracy": 0.97}),
    ):
        (tmp_path / filename).write_text(json.dumps(data), encoding="utf-8")

    results = load_latest_results(tmp_path)
    assert results[("practice1", "planner-live", "manual")]["llm_fallbacks"] == 0
    assert results[("practice1", "planner-live (fallback only)", "manual")]["llm_fallbacks"] == 3
