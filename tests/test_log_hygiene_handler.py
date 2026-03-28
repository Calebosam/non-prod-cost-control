"""Property-based and unit tests for the CloudWatch Log Hygiene handler.

Tests cover:
  - Property 10: Log hygiene applies correct retention to managed log groups (8.4.1)
  - Property 11: Log hygiene sweep_untagged toggle (8.4.2)
  - Unit tests for default retention, tag override, sweep_untagged,
    exclude tag, pagination, invalid retention tag values (8.5)
"""

import importlib.util
import logging
import os
from unittest.mock import MagicMock, call

import pytest
from hypothesis import given, settings, assume
from hypothesis import strategies as st

from tests.generators import log_groups

# ---------------------------------------------------------------------------
# Import the log hygiene handler from the source-of-truth module path
# ---------------------------------------------------------------------------
_handler_path = os.path.join(
    os.path.dirname(__file__),
    "..",
    "modules",
    "log-hygiene",
    "functions",
    "handler.py",
)
_spec = importlib.util.spec_from_file_location("log_hygiene_handler", _handler_path)
_log_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_log_mod)
handle = _log_mod.handle
VALID_RETENTION_DAYS = _log_mod.VALID_RETENTION_DAYS


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_logs_mock(log_group_list):
    """Build a mock CloudWatch Logs client.

    Args:
        log_group_list: list of dicts, each with keys:
            logGroupName, arn, tags (flat dict {key: value}).
    """
    client = MagicMock(name="logs_client")

    # describe_log_groups returns all groups in a single page
    client.describe_log_groups.return_value = {
        "logGroups": [
            {"logGroupName": lg["logGroupName"], "arn": lg["arn"]}
            for lg in log_group_list
        ],
    }

    # list_tags_for_resource returns the tags dict for the matching ARN
    tags_by_arn = {lg["arn"]: lg.get("tags", {}) for lg in log_group_list}

    def _list_tags(**kwargs):
        arn = kwargs["resourceArn"]
        return {"tags": tags_by_arn.get(arn, {})}

    client.list_tags_for_resource.side_effect = _list_tags
    client.put_retention_policy.return_value = {}
    return client


def _make_log_group(name, managed=False, excluded=False, retention_tag=None,
                    extra_tags=None):
    """Build a single log group dict with a flat tags dict."""
    tags = {}
    if managed:
        tags["cost:managed"] = "true"
    if excluded:
        tags["cost:exclude"] = "true"
    if retention_tag is not None:
        tags["cost:log-retention-days"] = str(retention_tag)
    if extra_tags:
        tags.update(extra_tags)
    return {
        "logGroupName": name,
        "arn": f"arn:aws:logs:us-east-1:123456789012:log-group:{name}:*",
        "tags": tags,
    }


def _base_log_ctx(**overrides):
    """Return a base context dict for the log hygiene handler."""
    ctx = {
        "action": "stop",
        "config_mode": "tags",
        "central_cfg": {},
        "managed_tag": ("cost:managed", "true"),
        "exclude_tag": ("cost:exclude", "true"),
        "state_ssm_path": "/cost-governance/state/",
        "default_retention_days": 7,
        "sweep_untagged": False,
    }
    ctx.update(overrides)
    return ctx


# ===================================================================
# Property-Based Tests (Task 8.4)
# ===================================================================


class TestLogHygienePropertyTests:
    """Property-based tests for the log hygiene handler."""

    # Feature: cost-governance-lifecycle, Property 10: Log hygiene applies correct retention to managed log groups
    # **Validates: Requirements 11.1, 11.2, 11.5, 11.6, 11.7**
    @given(groups=log_groups(min_size=0, max_size=10))
    @settings(max_examples=100)
    def test_property10_log_hygiene_applies_correct_retention(self, groups):
        """Retention is applied to all managed, non-excluded log groups.
        Per-group cost:log-retention-days tag overrides default.
        updated_count equals the number of groups updated."""

        # Deduplicate by logGroupName to avoid mock collisions
        seen = set()
        unique_groups = []
        for lg in groups:
            if lg["logGroupName"] not in seen:
                seen.add(lg["logGroupName"])
                unique_groups.append(lg)
        groups = unique_groups

        default_retention = 7
        ctx = _base_log_ctx(default_retention_days=default_retention, sweep_untagged=False)

        logs_client = _make_logs_mock(groups)
        result = handle(ctx, logs_client=logs_client)

        # Determine which groups should have had retention applied
        expected_updated = 0
        for lg in groups:
            tags = lg.get("tags", {})
            is_excluded = tags.get("cost:exclude") == "true"
            is_managed = tags.get("cost:managed") == "true"

            if is_excluded:
                continue
            if not is_managed:
                continue

            # This group should have retention applied
            expected_updated += 1

            # Determine expected retention value
            override = tags.get("cost:log-retention-days")
            if override is not None:
                try:
                    days = int(override)
                    if days in VALID_RETENTION_DAYS:
                        expected_days = days
                    else:
                        expected_days = default_retention
                except (ValueError, TypeError):
                    expected_days = default_retention
            else:
                expected_days = default_retention

            # Verify put_retention_policy was called with correct args
            logs_client.put_retention_policy.assert_any_call(
                logGroupName=lg["logGroupName"],
                retentionInDays=expected_days,
            )

        assert result["updated_count"] == expected_updated, (
            f"updated_count {result['updated_count']} != expected {expected_updated}"
        )

    # Feature: cost-governance-lifecycle, Property 11: Log hygiene sweep_untagged toggle
    # **Validates: Requirements 11.3, 11.4**
    @given(groups=log_groups(min_size=0, max_size=10))
    @settings(max_examples=100)
    def test_property11_log_hygiene_sweep_untagged_toggle(self, groups):
        """When sweep_untagged=true, untagged log groups get default_retention_days.
        When false, they are skipped."""

        # Deduplicate by logGroupName to avoid mock collisions
        seen = set()
        unique_groups = []
        for lg in groups:
            if lg["logGroupName"] not in seen:
                seen.add(lg["logGroupName"])
                unique_groups.append(lg)
        groups = unique_groups

        default_retention = 14

        # Identify untagged groups (no tags at all)
        untagged_groups = [lg for lg in groups if len(lg.get("tags", {})) == 0]

        # --- sweep_untagged=true ---
        ctx_true = _base_log_ctx(default_retention_days=default_retention, sweep_untagged=True)
        logs_true = _make_logs_mock(groups)
        result_true = handle(ctx_true, logs_client=logs_true)

        for lg in untagged_groups:
            logs_true.put_retention_policy.assert_any_call(
                logGroupName=lg["logGroupName"],
                retentionInDays=default_retention,
            )

        # --- sweep_untagged=false ---
        ctx_false = _base_log_ctx(default_retention_days=default_retention, sweep_untagged=False)
        logs_false = _make_logs_mock(groups)
        result_false = handle(ctx_false, logs_client=logs_false)

        # Untagged groups should NOT have put_retention_policy called
        for lg in untagged_groups:
            put_calls = logs_false.put_retention_policy.call_args_list
            called_names = [c.kwargs.get("logGroupName") or c[1].get("logGroupName")
                           for c in put_calls]
            assert lg["logGroupName"] not in called_names, (
                f"Untagged group {lg['logGroupName']} should be skipped when sweep_untagged=false"
            )
            # Should appear in skipped
            assert lg["logGroupName"] in result_false["skipped"], (
                f"Untagged group {lg['logGroupName']} should be in skipped list"
            )


# ===================================================================
# Unit Tests (Task 8.5)
# ===================================================================


class TestLogHygieneUnitTests:
    """Unit tests for the log hygiene handler."""

    # -- Test managed log group gets default retention --

    def test_managed_group_gets_default_retention(self):
        """A managed log group with no retention tag gets default_retention_days."""
        lg = _make_log_group("/aws/lambda/my-func", managed=True)
        logs = _make_logs_mock([lg])
        ctx = _base_log_ctx(default_retention_days=30)

        result = handle(ctx, logs_client=logs)

        assert result["updated_count"] == 1
        logs.put_retention_policy.assert_called_once_with(
            logGroupName="/aws/lambda/my-func",
            retentionInDays=30,
        )
        assert result["errors"] == []

    # -- Test cost:log-retention-days tag override --

    def test_retention_tag_override(self):
        """A managed log group with cost:log-retention-days uses that value."""
        lg = _make_log_group("/aws/lambda/custom", managed=True, retention_tag=90)
        logs = _make_logs_mock([lg])
        ctx = _base_log_ctx(default_retention_days=7)

        result = handle(ctx, logs_client=logs)

        assert result["updated_count"] == 1
        logs.put_retention_policy.assert_called_once_with(
            logGroupName="/aws/lambda/custom",
            retentionInDays=90,
        )

    # -- Test sweep_untagged true vs false --

    def test_sweep_untagged_true_applies_retention(self):
        """When sweep_untagged=true, a log group with no tags gets default retention."""
        lg = _make_log_group("/aws/lambda/untagged")  # no tags at all
        logs = _make_logs_mock([lg])
        ctx = _base_log_ctx(default_retention_days=14, sweep_untagged=True)

        result = handle(ctx, logs_client=logs)

        assert result["updated_count"] == 1
        logs.put_retention_policy.assert_called_once_with(
            logGroupName="/aws/lambda/untagged",
            retentionInDays=14,
        )

    def test_sweep_untagged_false_skips_untagged(self):
        """When sweep_untagged=false, a log group with no tags is skipped."""
        lg = _make_log_group("/aws/lambda/untagged")  # no tags at all
        logs = _make_logs_mock([lg])
        ctx = _base_log_ctx(default_retention_days=14, sweep_untagged=False)

        result = handle(ctx, logs_client=logs)

        assert result["updated_count"] == 0
        logs.put_retention_policy.assert_not_called()
        assert "/aws/lambda/untagged" in result["skipped"]

    # -- Test exclude tag filtering --

    def test_exclude_tag_filtering(self):
        """A log group with the exclude tag is skipped even if managed."""
        lg = _make_log_group("/aws/lambda/excluded", managed=True, excluded=True)
        logs = _make_logs_mock([lg])
        ctx = _base_log_ctx()

        result = handle(ctx, logs_client=logs)

        assert result["updated_count"] == 0
        logs.put_retention_policy.assert_not_called()
        assert "/aws/lambda/excluded" in result["skipped"]

    # -- Test pagination through log groups --

    def test_pagination(self):
        """Handler paginates through multiple pages of log groups."""
        lg1 = _make_log_group("/aws/lambda/page1", managed=True)
        lg2 = _make_log_group("/aws/lambda/page2", managed=True)

        logs = MagicMock(name="logs_client")
        # First page returns lg1 with a nextToken
        logs.describe_log_groups.side_effect = [
            {
                "logGroups": [{"logGroupName": lg1["logGroupName"], "arn": lg1["arn"]}],
                "nextToken": "token-abc",
            },
            {
                "logGroups": [{"logGroupName": lg2["logGroupName"], "arn": lg2["arn"]}],
            },
        ]

        tags_by_arn = {lg1["arn"]: lg1["tags"], lg2["arn"]: lg2["tags"]}
        logs.list_tags_for_resource.side_effect = lambda **kw: {
            "tags": tags_by_arn.get(kw["resourceArn"], {})
        }
        logs.put_retention_policy.return_value = {}

        ctx = _base_log_ctx(default_retention_days=7)
        result = handle(ctx, logs_client=logs)

        assert result["updated_count"] == 2
        assert logs.describe_log_groups.call_count == 2
        # Second call should include the nextToken
        second_call = logs.describe_log_groups.call_args_list[1]
        assert second_call.kwargs.get("nextToken") == "token-abc" or \
               second_call[1].get("nextToken") == "token-abc"

    # -- Test invalid retention tag value handling --

    def test_invalid_retention_non_numeric(self, caplog):
        """Non-numeric cost:log-retention-days falls back to default with warning."""
        lg = _make_log_group("/aws/lambda/bad-tag", managed=True, retention_tag="abc")
        logs = _make_logs_mock([lg])
        ctx = _base_log_ctx(default_retention_days=7)

        with caplog.at_level(logging.WARNING):
            result = handle(ctx, logs_client=logs)

        assert result["updated_count"] == 1
        logs.put_retention_policy.assert_called_once_with(
            logGroupName="/aws/lambda/bad-tag",
            retentionInDays=7,
        )
        assert any("non-numeric" in rec.message.lower() for rec in caplog.records)

    def test_invalid_retention_bad_number(self, caplog):
        """Numeric but invalid retention value (e.g. 42) falls back to default with warning."""
        lg = _make_log_group("/aws/lambda/bad-num", managed=True, retention_tag=42)
        logs = _make_logs_mock([lg])
        ctx = _base_log_ctx(default_retention_days=7)

        with caplog.at_level(logging.WARNING):
            result = handle(ctx, logs_client=logs)

        assert result["updated_count"] == 1
        logs.put_retention_policy.assert_called_once_with(
            logGroupName="/aws/lambda/bad-num",
            retentionInDays=7,
        )
        assert any("invalid retention value" in rec.message.lower() for rec in caplog.records)
