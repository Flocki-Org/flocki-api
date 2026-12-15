import json

import pytest

from tools.opengrep_github_sarif import write_github_report


def test_upload_keeps_unsuppressed_and_unapproved_results_and_preserves_audit(tmp_path):
    raw = tmp_path / "raw.sarif"
    upload = tmp_path / "upload.sarif"
    normal = {"ruleId": "active", "partialFingerprints": {"key": "unchanged"}}
    suppressed = {"ruleId": "source", "suppressions": [{"kind": "inSource"}]}
    under_review = {"ruleId": "pending", "suppressions": [{"kind": "inSource", "status": "underReview"}]}
    removed_after_review = {"ruleId": "done", "suppressions": [{"kind": "inSource", "status": "accepted"}]}
    external = {"ruleId": "external", "suppressions": [{"kind": "external", "status": "accepted"}]}
    run = {"tool": {"driver": {"name": "Opengrep"}}, "automationDetails": {"id": "opengrep/"}}
    report = {"version": "2.1.0", "runs": [
        run | {"results": [normal, suppressed, under_review, external]},
        run | {"results": [removed_after_review]},
    ]}
    raw.write_text(json.dumps(report), encoding="utf-8")

    assert write_github_report(raw, upload) == 2
    assert json.loads(raw.read_text()) == report
    assert json.loads(upload.read_text())["runs"] == [
        run | {"results": [normal, under_review, external]},
        run | {"results": []},
    ]
    with pytest.raises(ValueError, match="separate"):
        write_github_report(raw, raw)
