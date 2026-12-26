from __future__ import annotations

from tests.tck.analyze_coverage import _OUT_OF_SCOPE_CATS
from tests.tck.analyze_execution import _empty_counts
from tests.tck.render_coverage_report import render_report


def test_core_includes_quantifiers_and_excludes_temporal_and_call():
    assert _OUT_OF_SCOPE_CATS == {"clauses/call", "expressions/temporal"}


def test_execution_counter_exposes_all_four_outcomes():
    counts = _empty_counts()

    assert {
        "parseable",
        "translatable",
        "executed",
        "tck_assertion_passed",
        "correct_rejections",
    } <= set(counts)


def _metrics(harness_skip_reasons: dict[str, int]) -> dict:
    return {
        "measurement": {
            "core_exclusions": ["clauses/call", "expressions/temporal"],
        },
        "full": {
            "total": 10,
            "parseable": 9,
            "translatable": 7,
            "correct_rejections": 1,
            "passable": 8,
            "pass_rate": 80.0,
        },
        "core": {
            "total": 8,
            "parseable": 8,
            "translatable": 7,
            "correct_rejections": 1,
            "passable": 8,
            "pass_rate": 100.0,
        },
        "categories": {
            "expressions/quantifier": {
                "total": 2,
                "parseable": 2,
                "translatable": 2,
                "correct_rejections": 0,
                "passable": 2,
                "harness_skips": 0,
                "translation_failures": 0,
            }
        },
        "translation_failure_reasons": {"unsupported function": 1},
        "harness_skip_reasons": harness_skip_reasons,
    }


def test_rendered_report_includes_four_outcomes_and_core_definition():
    report = render_report(_metrics({"procedure step": 1}), generated_at="2026-08-06")

    assert "## Four-outcome dashboard" in report
    assert "list quantifiers are included" in report
    assert "`expressions/quantifier` | 2 / 2" in report
    assert "not measured" in report


def test_harness_exclusions_table_lists_each_reason():
    report = render_report(_metrics({"procedure step": 1}), generated_at="2026-08-06")

    assert "| 1 | procedure step |" in report
    assert "none: the harness measures every scenario" not in report


def test_harness_exclusions_table_has_a_row_when_nothing_is_excluded():
    report = render_report(_metrics({}), generated_at="2026-08-06")

    section = report.split("## Harness exclusions", 1)[1].split("## Reproduce", 1)[0]
    assert "| 0 | none: the harness measures every scenario |" in section


def test_report_names_the_dry_run_command_without_execution_data():
    report = render_report(_metrics({}), generated_at="2026-08-06")

    assert "> Command: `./.venv/bin/python tests/tck/render_coverage_report.py --write`" in report


def test_report_names_the_execution_json_when_execution_data_is_supplied():
    execution = {"categories": {"expressions/quantifier": {"executed": 2, "tck_assertion_passed": 2}}}

    report = render_report(_metrics({}), generated_at="2026-08-06", execution=execution)

    assert "--execution-json tck-execution.json --write`" in report
    assert "2 (20.0%)" in report
