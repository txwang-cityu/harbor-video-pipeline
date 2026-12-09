"""Self-contained verifier copied into a clean Harbor verifier environment."""

from __future__ import annotations

import json
import hashlib
import hmac
import math
from pathlib import Path
import sys


_DOMAIN = b"harbor-video-summary-v1\0"


def _canonical_summary(summary):
    public = {key: value for key, value in summary.items() if key != "attestation"}
    return _DOMAIN + json.dumps(public, sort_keys=True, separators=(",", ":"),
                                ensure_ascii=False, allow_nan=False).encode("utf-8")


def sign_summary(summary: dict, key: bytes) -> dict:
    """Attest a coordinator summary; the secret key never enters the SUT."""
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError("A verification key of at least 32 bytes is required")
    result = {name: value for name, value in summary.items() if name != "attestation"}
    result["attestation"] = {"algorithm": "hmac-sha256", "signature":
        hmac.new(key, _canonical_summary(result), hashlib.sha256).hexdigest()}
    return result


def verify(summary_path="/workspace/output/results.json", logs_dir="/logs/verifier", key_path=None):
    logs = Path(logs_dir)
    logs.mkdir(parents=True, exist_ok=True)
    reward = logs / "reward.json"
    # A pending run must never retain a reward from a previous invocation.
    for filename in ("reward.json", "reward.txt"):
        (logs / filename).unlink(missing_ok=True)
    try:
        summary = json.loads(Path(summary_path).read_text())
        effective_key = Path(key_path) if key_path is not None else Path("/tests/verification.key")
        if key_path is not None or effective_key.exists():
            key = effective_key.read_bytes()
            expected = sign_summary(summary, key)["attestation"]
            actual = summary.get("attestation")
            if (not isinstance(actual, dict) or set(actual) != {"algorithm", "signature"}
                    or actual.get("algorithm") != "hmac-sha256"
                    or not isinstance(actual.get("signature"), str)
                    or not hmac.compare_digest(actual["signature"], expected["signature"])):
                raise ValueError("Coordinator summary attestation is missing or invalid")
        elif summary.get("smoke") is not True:
            raise ValueError("A private verification key is required for benchmark validation")
        if summary.get("status") != "complete":
            raise ValueError("Infrastructure or grading is pending; no benchmark reward")
        if summary.get("protocol_valid") is not True:
            raise ValueError("Protocol validation did not complete")
        coverage = summary.get("coverage", {})
        expected, observed = coverage.get("expected"), coverage.get("observed")
        if (coverage.get("complete") is not True or type(expected) is not int
                or type(observed) is not int or expected <= 0 or observed != expected):
            raise ValueError("Coverage is incomplete; no benchmark reward")
        if summary.get("smoke") is True:
            metrics = {"protocol_valid": 1.0}
        elif summary.get("smoke") is False:
            score = summary.get("benchmark_score")
            if type(score) not in (int, float) or not math.isfinite(score) or not 0 <= score <= 1:
                raise ValueError("Complete benchmark run requires a finite score in [0, 1]")
            metrics = {"benchmark_score": score}
        else:
            raise ValueError("Missing explicit smoke/benchmark classification")
    except (OSError, ValueError, TypeError, AttributeError) as error:
        status = {"status": "infrastructure_pending", "benchmark_score": None, "reason": str(error)}
        (logs / "status.json").write_text(json.dumps(status, indent=2) + "\n")
        return False
    reward.write_text(json.dumps(metrics) + "\n")
    (logs / "status.json").write_text(json.dumps({
        "status": "complete", "smoke": summary["smoke"],
        "reward_kind": "protocol_validation" if summary["smoke"] else "benchmark_score",
    }, indent=2) + "\n")
    return True


if __name__ == "__main__":
    sys.exit(0 if verify(key_path="/tests/verification.key") else 1)
