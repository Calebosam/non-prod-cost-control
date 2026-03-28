"""Property-based and unit tests for the EC2 lifecycle handler.

Tests cover:
  - Property 1: EC2 handler actions only eligible instances (2.4.1)
  - Property 2: EC2 config mode merges and deduplicates (2.4.2)
  - Unit tests for stop, start, exclude, config mode, empty set, errors (2.5)
"""

import importlib.util
import os
from collections import Counter
from unittest.mock import MagicMock, patch

import pytest
from hypothesis import given, settings, assume
from hypothesis import strategies as st

from tests.generators import ec2_instances, context_objects

# ---------------------------------------------------------------------------
# Import the EC2 handler from the source-of-truth module path
# ---------------------------------------------------------------------------
_handler_path = os.path.join(
    os.path.dirname(__file__),
    "..",
    "modules",
    "ec2-lifecycle",
    "functions",
    "handler.py",
)
_spec = importlib.util.spec_from_file_location("ec2_handler", _handler_path)
_ec2_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ec2_mod)
handle = _ec2_mod.handle


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

MANAGED_TAG = {"Key": "cost:managed", "Value": "true"}
EXCLUDE_TAG = {"Key": "cost:exclude", "Value": "true"}


def _has_tag(inst, key, value):
    """Check if an instance dict carries a specific tag."""
    return any(
        t.get("Key") == key and t.get("Value") == value
        for t in inst.get("Tags", [])
    )


def _is_managed(inst):
    return _has_tag(inst, "cost:managed", "true")


def _is_excluded(inst):
    return _has_tag(inst, "cost:exclude", "true")


def _make_ec2_mock(instances):
    """Build a mock EC2 client whose describe_instances returns *instances*.

    The mock handles both tag-filtered calls and ID-based calls:
    - Tag filter calls return only instances that match the filter tag.
    - InstanceIds calls return only instances whose IDs are in the list.
    """
    client = MagicMock(name="ec2_client")

    def _describe(**kwargs):
        filters = kwargs.get("Filters", [])
        instance_ids = kwargs.get("InstanceIds", [])

        if filters:
            # Tag-based discovery — return instances matching the filter
            tag_filter = filters[0]  # e.g. {"Name": "tag:cost:managed", "Values": ["true"]}
            tag_name = tag_filter["Name"]  # "tag:cost:managed"
            tag_key = tag_name.replace("tag:", "", 1)
            tag_vals = tag_filter["Values"]
            matched = [
                i for i in instances
                if _has_tag(i, tag_key, tag_vals[0])
            ]
        elif instance_ids:
            # ID-based lookup
            id_set = set(instance_ids)
            matched = [i for i in instances if i["InstanceId"] in id_set]
        else:
            matched = list(instances)

        return {"Reservations": [{"Instances": matched}]}

    client.describe_instances.side_effect = _describe
    client.stop_instances.return_value = {}
    client.start_instances.return_value = {}
    return client


# ===================================================================
# Property-Based Tests (Task 2.4)
# ===================================================================


class TestEC2PropertyTests:
    """Property-based tests for the EC2 handler."""


    # Feature: cost-governance-lifecycle, Property 1: EC2 handler actions only eligible instances
    # **Validates: Requirements 1.1, 1.2, 1.3, 1.6**
    @given(instances=ec2_instances(min_size=0, max_size=10), ctx=context_objects())
    @settings(max_examples=100)
    def test_property1_actions_only_eligible_instances(self, instances, ctx):
        """For any set of EC2 instances, the handler only actions instances that
        carry the managed tag, lack the exclude tag, and are in the actionable
        state. All others appear in skipped or are absent."""
        action = ctx["action"]
        ec2_mock = _make_ec2_mock(instances)
        result = handle(ctx, ec2_client=ec2_mock)

        actionable_state = "running" if action == "stop" else "stopped"
        inst_by_id = {i["InstanceId"]: i for i in instances}

        # Every actioned ID must be managed, not excluded, and in actionable state
        for iid in result["actioned"]:
            inst = inst_by_id[iid]
            assert _is_managed(inst) or ctx["config_mode"] in ("config", "both"), (
                f"Actioned {iid} is not managed and config_mode={ctx['config_mode']}"
            )
            assert not _is_excluded(inst), f"Actioned {iid} has exclude tag"
            assert inst["State"]["Name"] == actionable_state, (
                f"Actioned {iid} state={inst['State']['Name']}, expected {actionable_state}"
            )

        # Every skipped ID must either lack managed tag, have exclude tag,
        # or already be in the desired state
        for iid in result["skipped"]:
            inst = inst_by_id.get(iid)
            if inst is None:
                continue  # config-listed ID not in our generated set
            is_eligible = _is_managed(inst) and not _is_excluded(inst)
            if is_eligible:
                # Must already be in desired state (not actionable)
                assert inst["State"]["Name"] != actionable_state, (
                    f"Skipped {iid} is eligible and in actionable state"
                )

    # Feature: cost-governance-lifecycle, Property 2: EC2 config mode merges and deduplicates
    # **Validates: Requirements 1.4, 1.5, 17.3, 17.4**
    @given(
        instances=ec2_instances(min_size=1, max_size=8),
        extra_ids=st.lists(
            st.builds(lambda h: "i-" + h, st.text(alphabet="0123456789abcdef", min_size=17, max_size=17)),
            min_size=0,
            max_size=5,
        ),
    )
    @settings(max_examples=100)
    def test_property2_config_mode_merges_and_deduplicates(self, instances, extra_ids):
        """For any set of tag-discovered and config-listed instance IDs, no ID
        appears more than once across actioned + skipped + errors. When
        config_mode is 'both', config-listed IDs are included."""
        # Deduplicate generated instances by ID (AWS never returns duplicate IDs)
        seen_ids: set[str] = set()
        unique_instances = []
        for inst in instances:
            if inst["InstanceId"] not in seen_ids:
                seen_ids.add(inst["InstanceId"])
                unique_instances.append(inst)
        instances = unique_instances

        # Build overlapping config IDs: some from generated instances + some extra
        tag_ids = [i["InstanceId"] for i in instances if _is_managed(i)]
        overlap_ids = tag_ids[:2] if len(tag_ids) >= 2 else tag_ids
        config_ids = list(set(overlap_ids + extra_ids))

        # Create extra instances for the extra IDs so describe_instances can find them
        all_instances = list(instances)
        existing_ids = {i["InstanceId"] for i in instances}
        for eid in extra_ids:
            if eid not in existing_ids:
                all_instances.append({
                    "InstanceId": eid,
                    "State": {"Name": "running"},
                    "Tags": [MANAGED_TAG],
                })
                existing_ids.add(eid)

        ctx = {
            "action": "stop",
            "config_mode": "both",
            "central_cfg": {"resources": {"ec2": {"instance_ids": config_ids}}},
            "managed_tag": ("cost:managed", "true"),
            "exclude_tag": ("cost:exclude", "true"),
            "state_ssm_path": "/cost-governance/state/",
        }

        ec2_mock = _make_ec2_mock(all_instances)
        result = handle(ctx, ec2_client=ec2_mock)

        # No ID appears more than once across all result lists
        all_ids = result["actioned"] + result["skipped"] + [e["id"] for e in result["errors"]]
        counts = Counter(all_ids)
        duplicates = {iid: c for iid, c in counts.items() if c > 1}
        assert not duplicates, f"Duplicate IDs in result: {duplicates}"

        # Config-listed IDs that are not excluded should appear somewhere in the result
        inst_by_id = {i["InstanceId"]: i for i in all_instances}
        for cid in config_ids:
            inst = inst_by_id.get(cid)
            if inst and not _is_excluded(inst):
                assert cid in all_ids, (
                    f"Config-listed {cid} missing from result"
                )


# ===================================================================
# Unit Tests (Task 2.5)
# ===================================================================


class TestEC2UnitTests:
    """Unit tests for the EC2 handler."""

    def _make_instance(self, instance_id, state, managed=True, excluded=False):
        """Helper to build an EC2 instance dict."""
        tags = []
        if managed:
            tags.append(MANAGED_TAG)
        if excluded:
            tags.append(EXCLUDE_TAG)
        return {
            "InstanceId": instance_id,
            "State": {"Name": state},
            "Tags": tags,
        }

    # -- Test stop action: 2 running + 1 stopped → 2 actioned, 1 skipped --

    def test_stop_action_running_and_stopped(self, base_ctx):
        """Stop action: 2 running instances are stopped, 1 already-stopped is skipped."""
        instances = [
            self._make_instance("i-run1", "running"),
            self._make_instance("i-run2", "running"),
            self._make_instance("i-stp1", "stopped"),
        ]
        ctx = base_ctx(action="stop")
        ec2_mock = _make_ec2_mock(instances)
        result = handle(ctx, ec2_client=ec2_mock)

        assert sorted(result["actioned"]) == ["i-run1", "i-run2"]
        assert result["skipped"] == ["i-stp1"]
        assert result["errors"] == []

    # -- Test start action: 2 stopped + 1 running → 2 actioned, 1 skipped --

    def test_start_action_stopped_and_running(self, base_ctx):
        """Start action: 2 stopped instances are started, 1 already-running is skipped."""
        instances = [
            self._make_instance("i-stp1", "stopped"),
            self._make_instance("i-stp2", "stopped"),
            self._make_instance("i-run1", "running"),
        ]
        ctx = base_ctx(action="start")
        ec2_mock = _make_ec2_mock(instances)
        result = handle(ctx, ec2_client=ec2_mock)

        assert sorted(result["actioned"]) == ["i-stp1", "i-stp2"]
        assert result["skipped"] == ["i-run1"]
        assert result["errors"] == []

    # -- Test exclude tag filtering --

    def test_exclude_tag_filtering(self, base_ctx):
        """Instance with both managed and exclude tags is skipped entirely."""
        instances = [
            self._make_instance("i-ok1", "running", managed=True, excluded=False),
            self._make_instance("i-excl", "running", managed=True, excluded=True),
        ]
        ctx = base_ctx(action="stop")
        ec2_mock = _make_ec2_mock(instances)
        result = handle(ctx, ec2_client=ec2_mock)

        assert result["actioned"] == ["i-ok1"]
        # Excluded instance should NOT appear in actioned or skipped
        assert "i-excl" not in result["actioned"]
        assert "i-excl" not in result["skipped"]
        assert result["errors"] == []

    # -- Test config mode "both" with overlapping IDs --

    def test_config_mode_both_deduplicates(self, base_ctx):
        """Config mode 'both' merges tag-discovered and config-listed IDs without duplicates."""
        instances = [
            self._make_instance("i-tag1", "running"),
            self._make_instance("i-tag2", "running"),
            self._make_instance("i-cfg1", "running"),
        ]
        # i-tag1 appears in both tag discovery and config list
        ctx = base_ctx(
            action="stop",
            config_mode="both",
            central_cfg={"resources": {"ec2": {"instance_ids": ["i-tag1", "i-cfg1"]}}},
        )
        ec2_mock = _make_ec2_mock(instances)
        result = handle(ctx, ec2_client=ec2_mock)

        all_ids = result["actioned"] + result["skipped"] + [e["id"] for e in result["errors"]]
        # No duplicates
        assert len(all_ids) == len(set(all_ids))
        # All three should be actioned (all running, all managed, no excludes)
        assert sorted(result["actioned"]) == ["i-cfg1", "i-tag1", "i-tag2"]

    # -- Test empty instance set --

    def test_empty_instance_set(self, base_ctx):
        """No instances discovered → empty result lists."""
        ctx = base_ctx(action="stop")
        ec2_mock = _make_ec2_mock([])
        result = handle(ctx, ec2_client=ec2_mock)

        assert result["actioned"] == []
        assert result["skipped"] == []
        assert result["errors"] == []

    # -- Test per-instance error handling --

    def test_per_instance_error_handling(self, base_ctx):
        """When stop_instances raises for one instance, that ID goes to errors,
        others are still actioned."""
        instances = [
            self._make_instance("i-ok1", "running"),
            self._make_instance("i-fail", "running"),
            self._make_instance("i-ok2", "running"),
        ]
        ctx = base_ctx(action="stop")
        ec2_mock = _make_ec2_mock(instances)

        call_count = {"n": 0}
        original_stop = ec2_mock.stop_instances.side_effect

        def _stop_with_error(**kwargs):
            ids = kwargs.get("InstanceIds", [])
            if "i-fail" in ids:
                raise Exception("Simulated AWS error for i-fail")
            return {}

        ec2_mock.stop_instances.side_effect = _stop_with_error
        result = handle(ctx, ec2_client=ec2_mock)

        assert "i-ok1" in result["actioned"]
        assert "i-ok2" in result["actioned"]
        assert len(result["errors"]) == 1
        assert result["errors"][0]["id"] == "i-fail"
        assert "Simulated AWS error" in result["errors"][0]["error"]
