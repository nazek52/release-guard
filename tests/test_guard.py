from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone, timedelta
import json
import subprocess
import sys
import pytest
from guard.policy import Policy, evaluate, histogram_interval, InvalidEvidence, wilson

NOW = datetime(2026, 1, 1, 0, 5, tzinfo=timezone.utc)


def observation(n=1000, errors=0, slow=False):
    return {
        "requests": n,
        "errors": errors,
        "latency_ms": [
            {"le": 10, "count": 0},
            {"le": 25, "count": 0 if slow else n},
            {"le": 500, "count": n},
            {"le": "+Inf", "count": n},
        ],
    }


def evidence():
    return {
        "schema_version": 1,
        "windows": [
            {
                "start": (NOW - timedelta(seconds=120 - i * 60)).isoformat(),
                "end": (NOW - timedelta(seconds=60 - i * 60)).isoformat(),
                "baseline": observation(),
                "canary": observation(),
            }
            for i in range(2)
        ],
    }


def test_healthy_passes_and_clear_errors_fail():
    data = evidence()
    assert evaluate(data, now=NOW)["verdict"] == "PASS"
    data["windows"][1]["canary"] = observation(errors=200)
    assert evaluate(data, now=NOW)["verdict"] == "FAIL"


def test_low_volume_holds():
    data = evidence()
    data["windows"][0]["canary"] = observation(n=10)
    assert evaluate(data, now=NOW)["verdict"] == "HOLD"


def test_coarse_histogram_holds_instead_of_guessing_latency():
    data = evidence()
    data["windows"][0]["canary"]["latency_ms"] = [
        {"le": 10, "count": 0},
        {"le": 500, "count": 1000},
        {"le": "+Inf", "count": 1000},
    ]
    assert evaluate(data, now=NOW)["verdict"] == "HOLD"


def test_clear_latency_failure():
    data = evidence()
    data["windows"][0]["canary"]["latency_ms"] = [
        {"le": 200, "count": 0},
        {"le": 500, "count": 1000},
        {"le": "+Inf", "count": 1000},
    ]
    assert evaluate(data, now=NOW)["verdict"] == "FAIL"


@pytest.mark.parametrize(
    "mutation",
    [
        lambda d: d["windows"][0].update(end="2026-01-01T01:00:00Z"),
        lambda d: d["windows"][1].update(start="2026-01-01T00:03:30Z"),
        lambda d: d.update(windows=[]),
        lambda d: d["windows"][0]["canary"].update(errors=-1),
        lambda d: d["windows"][0]["canary"].update(requests=True),
        lambda d: d["windows"][0]["canary"].update(latency_ms=[]),
        lambda d: d["windows"][0].update(start="2026-01-01T00:03:00"),
    ],
)
def test_invalid_evidence_fails_closed(mutation):
    data = evidence()
    mutation(data)
    assert evaluate(data, now=NOW)["verdict"] == "HOLD"


def test_stale_metrics_hold():
    assert evaluate(evidence(), now=NOW + timedelta(hours=1))["verdict"] == "HOLD"


def test_invalid_policy_holds():
    assert evaluate(evidence(), replace(Policy(), max_error_rate=2), NOW)["verdict"] == "HOLD"


def test_histogram_rejects_nonmonotonic_and_missing_infinity():
    with pytest.raises(InvalidEvidence):
        histogram_interval(
            [{"le": 10, "count": 10}, {"le": 20, "count": 5}, {"le": "+Inf", "count": 10}], 10
        )
    with pytest.raises(InvalidEvidence):
        histogram_interval([{"le": 10, "count": 1}, {"le": 20, "count": 10}], 10)


def test_zero_errors_has_nonzero_uncertainty():
    lower, upper = wilson(0, 100)
    assert lower == 0 and 0.03 < upper < 0.04


def run_guard(tmp_path, evidence_json, policy_json=None):
    evidence_path = tmp_path / "evidence.json"
    evidence_path.write_text(evidence_json, encoding="utf-8")
    command = [sys.executable, "-m", "guard", str(evidence_path), "--now", NOW.isoformat()]
    if policy_json is not None:
        policy_path = tmp_path / "policy.json"
        policy_path.write_text(policy_json, encoding="utf-8")
        command.extend(["--policy", str(policy_path)])
    return subprocess.run(command, capture_output=True, text=True)


@pytest.mark.parametrize(
    "extra_evidence, policy_json",
    [
        ('"source":"sample","source":"sample",', None),
        ('"metadata":{"label":"one","label":"two"},', "{}"),
        ('"metadata":[{"label":"one","label":"two"}],', "{}"),
        ("", '{"min_requests":300,"min_requests":300}'),
        (r'"source":"sample","\u0073ource":"sample",', "{}"),
    ],
    ids=["no-policy", "nested-conflicting", "array-object", "policy", "escaped-name"],
)
def test_cli_rejects_duplicate_keys(tmp_path, extra_evidence, policy_json):
    raw = "{" + extra_evidence + json.dumps(evidence())[1:]
    result = run_guard(tmp_path, raw, policy_json)
    report = json.loads(result.stdout)
    assert result.stderr == ""
    assert (result.returncode, report["verdict"]) == (2, "HOLD")
    assert set(report) == {"schema_version", "verdict", "reason"}
    assert report["schema_version"] == 1
    assert "duplicate" in report["reason"].lower()


@pytest.mark.parametrize("policy_json", [None, "{}", '{"min_requests":300}'])
def test_cli_accepts_repeated_keys_in_separate_objects(tmp_path, policy_json):
    raw = r'{"\u0073ource":"sample",' + json.dumps(evidence())[1:]
    result = run_guard(tmp_path, raw, policy_json)
    assert result.returncode == 0
    assert json.loads(result.stdout)["verdict"] == "PASS"


def test_cli_holds_on_empty_evidence(tmp_path):
    result = run_guard(tmp_path, "{}")
    report = json.loads(result.stdout)
    assert (result.returncode, report["verdict"]) == (2, "HOLD")
    assert "schema_version" in report["reason"]
