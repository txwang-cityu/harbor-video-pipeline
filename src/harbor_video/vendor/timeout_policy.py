"""Frozen answer deadlines; private controllers never expose scoring or references."""
from __future__ import annotations
from copy import deepcopy
import math

VERSION = "answer_timeout_steering_v2"
REMINDER_TEXT = "Please finish your answer now based on what you have already seen."
FAILURE_REASON = "answer_timeout_after_reminder"
DEFAULT_GRACE_SECONDS = 120
_FIELDS = {"version", "initial_seconds", "grace_seconds", "max_reminders", "reminder_text", "reminder_delivery"}


def _seconds(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def default_policy(initial_seconds=600, grace_seconds=None):
    if grace_seconds is None:
        grace_seconds = DEFAULT_GRACE_SECONDS
    return validate_policy({"version": VERSION, "initial_seconds": initial_seconds,
                            "grace_seconds": grace_seconds, "max_reminders": 1,
                            "reminder_text": REMINDER_TEXT, "reminder_delivery": "active_turn"})


def validate_policy(policy, initial_seconds=None):
    if not isinstance(policy, dict) or set(policy) != _FIELDS:
        raise ValueError("Invalid frozen answer timeout policy fields")
    if (policy["version"] != VERSION or policy["max_reminders"] != 1
            or type(policy["max_reminders"]) is not int
            or policy["reminder_text"] != REMINDER_TEXT
            or policy["reminder_delivery"] != "active_turn"
            or not _seconds(policy["initial_seconds"]) or not _seconds(policy["grace_seconds"])):
        raise ValueError("Invalid frozen answer timeout reminder policy")
    if initial_seconds is not None and policy["initial_seconds"] != initial_seconds:
        raise ValueError("Answer timeout policy differs from the frozen initial question budget")
    return deepcopy(policy)


def request_policy(request):
    policy = request.get("timeout_policy")
    return None if policy is None else validate_policy(policy, request["budget_seconds"])


def invocation_timeout(budget, policy=None, teardown_seconds=60):
    if not _seconds(budget) or not _seconds(teardown_seconds):
        raise ValueError("Invalid native bridge deadline")
    return budget + teardown_seconds + (validate_policy(policy, budget)["grace_seconds"] if policy else 0)


def validate_metadata(policy, response):
    """Fail closed on ambiguous cancellation; no partial answer can earn timeout credit."""
    metadata = response.get("timeout_metadata")
    if policy is None:
        if metadata is not None:
            raise ValueError("Timeout metadata requires a frozen answer timeout policy")
        return None
    policy = validate_policy(policy)
    required = {"version", "reminder_sent", "reminder_count", "reminder_elapsed_seconds",
                "grace_elapsed_seconds", "outcome", "cancellation_confirmed"}
    if not isinstance(metadata, dict) or set(metadata) != required:
        raise ValueError("Bridge omitted valid answer timeout metadata")
    if (metadata["version"] != policy["version"] or type(metadata["reminder_sent"]) is not bool
            or type(metadata["reminder_count"]) is not int
            or metadata["reminder_count"] != int(metadata["reminder_sent"])
            or type(metadata["cancellation_confirmed"]) is not bool):
        raise ValueError("Bridge answer timeout metadata differs from the frozen policy")
    if metadata["reminder_sent"]:
        if any(type(metadata[key]) not in (int, float) or not math.isfinite(metadata[key])
               or metadata[key] < 0 for key in ("reminder_elapsed_seconds", "grace_elapsed_seconds")):
            raise ValueError("Reminder timing must preserve finite measured durations")
        if metadata["outcome"] not in {"completed_after_reminder", "timed_out"}:
            raise ValueError("Reminder outcome is inconsistent")
        if metadata["reminder_elapsed_seconds"] + 1e-6 < policy["initial_seconds"]:
            raise ValueError("Reminder was sent before the frozen initial question deadline")
    elif (metadata["outcome"] != "completed" or metadata["reminder_elapsed_seconds"] is not None
          or metadata["grace_elapsed_seconds"] is not None):
        raise ValueError("An unreminded answer cannot claim reminder timing")
    if metadata["outcome"] == "timed_out":
        if metadata["grace_elapsed_seconds"] + 1e-6 < policy["grace_seconds"]:
            raise ValueError("Timeout zero was declared before the frozen reminder grace deadline")
        if (response.get("status") != "task_failure" or response.get("quiescent") is not True
                or response.get("answer_text") != "" or response.get("reason") != FAILURE_REASON
                or metadata["cancellation_confirmed"] is not True):
            raise ValueError("A zero-scored timeout requires an empty answer and confirmed native cancellation")
    elif metadata["cancellation_confirmed"]:
        raise ValueError("Active-turn reminders must not cancel generation before the final grace deadline")
    elif response.get("reason") == FAILURE_REASON:
        raise ValueError("Timeout failure is missing its timed-out outcome")
    return deepcopy(metadata)
