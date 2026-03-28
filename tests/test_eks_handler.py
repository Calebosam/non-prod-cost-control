"""Property-based and unit tests for the EKS lifecycle handler.

Tests cover:
  - Property 8: EKS scaling config round trip (6.4.1)
  - Property 9: EKS karpenter mode skips all scaling (6.4.2)
  - Unit tests for stop, start, karpenter mode, exclude tag,
    per-nodegroup error handling (6.5)
"""

import importlib.util
import json
import logging
import os
from unittest.mock import MagicMock

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tests.generators import eks_nodegroups

# ---------------------------------------------------------------------------
# Import the EKS handler from the source-of-truth module path
# ---------------------------------------------------------------------------
_handler_path = os.path.join(
    os.path.dirname(__file__),
    "..",
    "modules",
    "eks-lifecycle",
    "functions",
    "handler.py",
)
_spec = importlib.util.spec_from_file_location("eks_handler", _handler_path)
_eks_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_eks_mod)
handle = _eks_mod.handle


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_eks_mock(nodegroups_by_cluster):
    """Build a mock EKS client.

    Args:
        nodegroups_by_cluster: dict mapping cluster_name -> list of nodegroup dicts.
            Each nodegroup dict has keys: nodegroupName, scalingConfig, tags.
    """
    client = MagicMock(name="eks_client")

    cluster_names = list(nodegroups_by_cluster.keys())
    client.list_clusters.return_value = {"clusters": cluster_names}

    def _list_nodegroups(**kwargs):
        cluster = kwargs["clusterName"]
        ngs = nodegroups_by_cluster.get(cluster, [])
        return {"nodegroups": [ng["nodegroupName"] for ng in ngs]}

    client.list_nodegroups.side_effect = _list_nodegroups

    def _describe_nodegroup(**kwargs):
        cluster = kwargs["clusterName"]
        ng_name = kwargs["nodegroupName"]
        ngs = nodegroups_by_cluster.get(cluster, [])
        for ng in ngs:
            if ng["nodegroupName"] == ng_name:
                return {"nodegroup": ng}
        raise Exception(f"Nodegroup {ng_name} not found in cluster {cluster}")

    client.describe_nodegroup.side_effect = _describe_nodegroup
    client.update_nodegroup_config.return_value = {}
    return client


def _make_nodegroup(cluster_name, ng_name, min_size, desired, max_size=50,
                    managed=True, excluded=False):
    """Build a single EKS nodegroup dict with flat tag dict."""
    tags = {}
    if managed:
        tags["cost:managed"] = "true"
    if excluded:
        tags["cost:exclude"] = "true"
    return {
        "clusterName": cluster_name,
        "nodegroupName": ng_name,
        "scalingConfig": {
            "minSize": min_size,
            "desiredSize": desired,
            "maxSize": max_size,
        },
        "tags": tags,
    }


def _group_by_cluster(nodegroups):
    """Group nodegroup dicts by cluster name for _make_eks_mock."""
    by_cluster = {}
    for ng in nodegroups:
        cn = ng["clusterName"]
        by_cluster.setdefault(cn, []).append(ng)
    return by_cluster


# ===================================================================
# Property-Based Tests (Task 6.4)
# ===================================================================


class TestEKSPropertyTests:
    """Property-based tests for the EKS handler."""

    # Feature: cost-governance-lifecycle, Property 8: EKS scaling config round trip
    # **Validates: Requirements 9.1, 9.2, 9.3, 9.4, 14.2**
    @given(nodegroups=eks_nodegroups(min_size=1, max_size=8))
    @settings(max_examples=100)
    def test_property8_eks_scaling_config_round_trip(self, nodegroups):
        """Stopping saves {minSize, desiredCapacity} to SSM and sets both to 0.
        Starting restores original values. After stop-then-start, scaling config
        equals original."""
        from tests.conftest import SSMStore

        # Deduplicate by (cluster, nodegroup) pair
        seen = set()
        unique = []
        for ng in nodegroups:
            key = (ng["clusterName"], ng["nodegroupName"])
            if key not in seen:
                seen.add(key)
                unique.append(ng)
        nodegroups = unique

        # Identify eligible nodegroups: managed, not excluded (flat dict tags)
        def _is_managed(ng):
            return ng.get("tags", {}).get("cost:managed") == "true"

        def _is_excluded(ng):
            return ng.get("tags", {}).get("cost:exclude") == "true"

        eligible = [ng for ng in nodegroups if _is_managed(ng) and not _is_excluded(ng)]
        if not eligible:
            return  # nothing to test

        # Record original scaling configs
        original_configs = {
            (ng["clusterName"], ng["nodegroupName"]): {
                "min": ng["scalingConfig"]["minSize"],
                "desired": ng["scalingConfig"]["desiredSize"],
            }
            for ng in eligible
        }

        by_cluster = _group_by_cluster(nodegroups)

        # Use inline SSMStore
        store = SSMStore()
        ssm = MagicMock(name="ssm_client")
        ssm.put_parameter.side_effect = store.put_parameter
        ssm.get_parameter.side_effect = store.get_parameter
        ssm.delete_parameter.side_effect = store.delete_parameter

        ctx_stop = {
            "action": "stop",
            "config_mode": "tags",
            "central_cfg": {},
            "managed_tag": ("cost:managed", "true"),
            "exclude_tag": ("cost:exclude", "true"),
            "state_ssm_path": "/cost-governance/state/",
        }

        # --- STOP phase ---
        eks_stop = _make_eks_mock(by_cluster)
        handle(ctx_stop, eks_client=eks_stop, ssm_client=ssm)

        # Verify SSM entries written for eligible nodegroups
        for ng in eligible:
            cn, nn = ng["clusterName"], ng["nodegroupName"]
            ssm_key = f"/cost-governance/state/eks/{cn}/{nn}"
            assert ssm_key in store.data, (
                f"SSM entry missing for stopped nodegroup {cn}/{nn}"
            )
            saved = json.loads(store.data[ssm_key]["Value"])
            orig = original_configs[(cn, nn)]
            assert saved["min"] == orig["min"], (
                f"Saved min {saved['min']} != original {orig['min']} for {cn}/{nn}"
            )
            assert saved["desired"] == orig["desired"], (
                f"Saved desired {saved['desired']} != original {orig['desired']} for {cn}/{nn}"
            )

        # --- START phase ---
        # Rebuild mock — nodegroups now have scaling at 0 after stop
        for ng in nodegroups:
            key = (ng["clusterName"], ng["nodegroupName"])
            if key in original_configs:
                ng["scalingConfig"]["minSize"] = 0
                ng["scalingConfig"]["desiredSize"] = 0

        by_cluster_start = _group_by_cluster(nodegroups)
        eks_start = _make_eks_mock(by_cluster_start)
        ctx_start = dict(ctx_stop, action="start")
        handle(ctx_start, eks_client=eks_start, ssm_client=ssm)

        # After stop-then-start: verify update_nodegroup_config restored original values
        for call in eks_start.update_nodegroup_config.call_args_list:
            cn = call.kwargs.get("clusterName") or call[1].get("clusterName")
            nn = call.kwargs.get("nodegroupName") or call[1].get("nodegroupName")
            sc = call.kwargs.get("scalingConfig") or call[1].get("scalingConfig")
            key = (cn, nn)
            if key in original_configs:
                orig = original_configs[key]
                assert sc["minSize"] == orig["min"], (
                    f"Restored min {sc['minSize']} != original {orig['min']} for {cn}/{nn}"
                )
                assert sc["desiredSize"] == orig["desired"], (
                    f"Restored desired {sc['desiredSize']} != original {orig['desired']} for {cn}/{nn}"
                )

    # Feature: cost-governance-lifecycle, Property 9: EKS karpenter mode skips all scaling
    # **Validates: Requirements 9.5**
    @given(nodegroups=eks_nodegroups(min_size=0, max_size=8))
    @settings(max_examples=100)
    def test_property9_eks_karpenter_mode_skips_all(self, nodegroups):
        """When karpenter_mode is true, no scaling operations occur and
        actioned is empty."""
        from tests.conftest import SSMStore

        by_cluster = _group_by_cluster(nodegroups)

        store = SSMStore()
        ssm = MagicMock(name="ssm_client")
        ssm.put_parameter.side_effect = store.put_parameter
        ssm.get_parameter.side_effect = store.get_parameter
        ssm.delete_parameter.side_effect = store.delete_parameter

        ctx = {
            "action": "stop",
            "config_mode": "tags",
            "central_cfg": {},
            "managed_tag": ("cost:managed", "true"),
            "exclude_tag": ("cost:exclude", "true"),
            "state_ssm_path": "/cost-governance/state/",
            "karpenter_mode": True,
        }

        eks_client = _make_eks_mock(by_cluster)
        result = handle(ctx, eks_client=eks_client, ssm_client=ssm)

        assert result["actioned"] == [], "actioned should be empty in karpenter mode"
        assert "warning" in result, "result should contain a warning in karpenter mode"
        # No SSM writes should have occurred
        assert len(store.data) == 0, "No SSM state should be written in karpenter mode"
        # No scaling calls should have been made
        eks_client.update_nodegroup_config.assert_not_called()


# ===================================================================
# Unit Tests (Task 6.5)
# ===================================================================


class TestEKSUnitTests:
    """Unit tests for the EKS handler."""

    # -- Test stop saves scaling config and scales to zero --

    def test_stop_saves_config_and_scales_to_zero(self, base_ctx, ssm_store, mock_clients):
        """Stop action: saves {min, desired} to SSM and sets both to 0."""
        ng = _make_nodegroup("my-cluster", "workers", min_size=2, desired=5, max_size=10)
        eks = _make_eks_mock({"my-cluster": [ng]})
        ssm = mock_clients["ssm"]
        ctx = base_ctx(action="stop")

        result = handle(ctx, eks_client=eks, ssm_client=ssm)

        assert len(result["actioned"]) == 1
        entry = result["actioned"][0]
        assert entry["cluster"] == "my-cluster"
        assert entry["nodegroup"] == "workers"
        assert entry["previous_desired"] == 5
        assert entry["new_desired"] == 0

        # SSM should have the saved config
        ssm_key = "/cost-governance/state/eks/my-cluster/workers"
        assert ssm_key in ssm_store.data
        saved = json.loads(ssm_store.data[ssm_key]["Value"])
        assert saved["min"] == 2
        assert saved["desired"] == 5

        # update_nodegroup_config called with zeros
        eks.update_nodegroup_config.assert_called_once()
        call_kwargs = eks.update_nodegroup_config.call_args.kwargs
        assert call_kwargs["scalingConfig"]["minSize"] == 0
        assert call_kwargs["scalingConfig"]["desiredSize"] == 0

    # -- Test start restores scaling config --

    def test_start_restores_scaling_config(self, base_ctx, ssm_store, mock_clients):
        """Start action: reads saved config from SSM and restores it."""
        ng = _make_nodegroup("my-cluster", "workers", min_size=0, desired=0, max_size=10)
        eks = _make_eks_mock({"my-cluster": [ng]})
        ssm = mock_clients["ssm"]

        # Pre-seed SSM with saved config
        ssm_store.put_parameter(
            Name="/cost-governance/state/eks/my-cluster/workers",
            Value=json.dumps({"min": 2, "desired": 5}),
            Type="String",
        )

        ctx = base_ctx(action="start")
        result = handle(ctx, eks_client=eks, ssm_client=ssm)

        assert len(result["actioned"]) == 1
        entry = result["actioned"][0]
        assert entry["cluster"] == "my-cluster"
        assert entry["nodegroup"] == "workers"
        assert entry["previous_desired"] == 0
        assert entry["new_desired"] == 5

        # SSM key should be deleted after restore
        assert "/cost-governance/state/eks/my-cluster/workers" not in ssm_store.data

        # update_nodegroup_config called with restored values
        call_kwargs = eks.update_nodegroup_config.call_args.kwargs
        assert call_kwargs["scalingConfig"]["minSize"] == 2
        assert call_kwargs["scalingConfig"]["desiredSize"] == 5

    # -- Test karpenter mode returns warning and skips all --

    def test_karpenter_mode_skips_all(self, base_ctx, ssm_store, mock_clients, caplog):
        """karpenter_mode=true: returns warning, no scaling, no SSM writes."""
        ng = _make_nodegroup("my-cluster", "workers", min_size=2, desired=5)
        eks = _make_eks_mock({"my-cluster": [ng]})
        ssm = mock_clients["ssm"]
        ctx = base_ctx(action="stop", karpenter_mode=True)

        with caplog.at_level(logging.WARNING):
            result = handle(ctx, eks_client=eks, ssm_client=ssm)

        assert result["actioned"] == []
        assert "warning" in result
        assert "karpenter" in result["warning"].lower()
        assert len(ssm_store.data) == 0
        eks.update_nodegroup_config.assert_not_called()
        # EKS list_clusters should NOT be called in karpenter mode
        eks.list_clusters.assert_not_called()

    # -- Test exclude tag filtering with log output --

    def test_exclude_tag_filtering(self, base_ctx, ssm_store, mock_clients, caplog):
        """Nodegroup with exclude tag is skipped and logged."""
        ng_ok = _make_nodegroup("my-cluster", "ok-ng", min_size=1, desired=3)
        ng_excl = _make_nodegroup("my-cluster", "excl-ng", min_size=1, desired=3, excluded=True)
        eks = _make_eks_mock({"my-cluster": [ng_ok, ng_excl]})
        ssm = mock_clients["ssm"]
        ctx = base_ctx(action="stop")

        with caplog.at_level(logging.INFO):
            result = handle(ctx, eks_client=eks, ssm_client=ssm)

        assert len(result["actioned"]) == 1
        assert result["actioned"][0]["nodegroup"] == "ok-ng"
        assert any(
            s["nodegroup"] == "excl-ng" and s["reason"] == "excluded"
            for s in result["skipped"]
        )
        # Log should mention the excluded nodegroup
        assert any(
            "excl-ng" in rec.message and "skip" in rec.message.lower()
            for rec in caplog.records
        )

    # -- Test per-nodegroup error handling --

    def test_per_nodegroup_error_handling(self, base_ctx, ssm_store, mock_clients):
        """Error on one nodegroup does not prevent processing of others."""
        ng1 = _make_nodegroup("my-cluster", "ng-ok", min_size=1, desired=3)
        ng2 = _make_nodegroup("my-cluster", "ng-fail", min_size=1, desired=3)
        eks = _make_eks_mock({"my-cluster": [ng1, ng2]})
        ssm = mock_clients["ssm"]

        # Make SSM put_parameter fail for ng-fail
        original_put = ssm.put_parameter.side_effect

        def _put_with_error(**kwargs):
            if "ng-fail" in kwargs["Name"]:
                raise RuntimeError("Simulated SSM error")
            return original_put(**kwargs)

        ssm.put_parameter.side_effect = _put_with_error

        ctx = base_ctx(action="stop")
        result = handle(ctx, eks_client=eks, ssm_client=ssm)

        # ng-ok should be actioned
        assert any(a["nodegroup"] == "ng-ok" for a in result["actioned"])
        # ng-fail should be in errors
        assert any(
            e["nodegroup"] == "ng-fail" and "Simulated SSM error" in e["error"]
            for e in result["errors"]
        )
