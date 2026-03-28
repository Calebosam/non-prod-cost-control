"""Property-based and unit tests for the ECS lifecycle handler.

Tests cover:
  - Property 7: ECS desired count round trip (5.4.1)
  - Unit tests for stop, start, missing SSM key default, exclude tag,
    per-service error handling, empty cluster/service discovery (5.5)
"""

import importlib.util
import logging
import os
from unittest.mock import MagicMock

import pytest
from hypothesis import given, settings, HealthCheck
from hypothesis import strategies as st

from tests.generators import ecs_services

# ---------------------------------------------------------------------------
# Import the ECS handler from the source-of-truth module path
# ---------------------------------------------------------------------------
_handler_path = os.path.join(
    os.path.dirname(__file__),
    "..",
    "modules",
    "ecs-lifecycle",
    "functions",
    "handler.py",
)
_spec = importlib.util.spec_from_file_location("ecs_handler", _handler_path)
_ecs_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ecs_mod)
handle = _ecs_mod.handle


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_ecs_mock(services_by_cluster):
    """Build a mock ECS client.

    Args:
        services_by_cluster: dict mapping cluster_arn -> list of service dicts.
            Each service dict has keys: serviceName, serviceArn, desiredCount, tags.
    """
    client = MagicMock(name="ecs_client")

    cluster_arns = list(services_by_cluster.keys())
    client.list_clusters.return_value = {"clusterArns": cluster_arns}

    def _list_services(**kwargs):
        cluster = kwargs["cluster"]
        svcs = services_by_cluster.get(cluster, [])
        return {"serviceArns": [s["serviceArn"] for s in svcs]}

    client.list_services.side_effect = _list_services

    def _describe_services(**kwargs):
        cluster = kwargs["cluster"]
        requested = set(kwargs["services"])
        svcs = services_by_cluster.get(cluster, [])
        matched = [s for s in svcs if s["serviceArn"] in requested]
        return {"services": matched}

    client.describe_services.side_effect = _describe_services
    client.update_service.return_value = {}
    return client


def _make_service(cluster_name, svc_name, desired_count, managed=True, excluded=False):
    """Build a single ECS service dict with lowercase ECS tag format."""
    tags = []
    if managed:
        tags.append({"key": "cost:managed", "value": "true"})
    if excluded:
        tags.append({"key": "cost:exclude", "value": "true"})
    cluster_arn = f"arn:aws:ecs:us-east-1:123456789012:cluster/{cluster_name}"
    svc_arn = f"arn:aws:ecs:us-east-1:123456789012:service/{cluster_name}/{svc_name}"
    return {
        "serviceName": svc_name,
        "serviceArn": svc_arn,
        "desiredCount": desired_count,
        "tags": tags,
        "_cluster_arn": cluster_arn,  # helper for grouping
    }


def _group_by_cluster(services):
    """Group service dicts by cluster ARN for _make_ecs_mock."""
    by_cluster = {}
    for svc in services:
        cluster_arn = svc.pop("_cluster_arn", None) or svc.get("clusterArn")
        if cluster_arn:
            by_cluster.setdefault(cluster_arn, []).append(svc)
    return by_cluster


# ===================================================================
# Property-Based Tests (Task 5.4)
# ===================================================================


class TestECSPropertyTests:
    """Property-based tests for the ECS handler."""

    # Feature: cost-governance-lifecycle, Property 7: ECS desired count round trip
    # **Validates: Requirements 7.1, 7.2, 7.4, 7.5, 7.6, 14.1**
    @given(services=ecs_services(min_size=1, max_size=8))
    @settings(max_examples=100)
    def test_property7_ecs_desired_count_round_trip(self, services):
        """Stopping saves desiredCount to SSM and sets it to 0. Starting
        restores from SSM and deletes the key. After stop-then-start,
        desiredCount equals original and no SSM entry remains."""
        from tests.conftest import SSMStore

        # Deduplicate by (cluster, service) pair
        seen = set()
        unique = []
        for svc in services:
            key = (svc["clusterName"], svc["serviceName"])
            if key not in seen:
                seen.add(key)
                unique.append(svc)
        services = unique

        # Identify eligible services: managed, not excluded
        def _is_managed(svc):
            return any(
                t.get("key") == "cost:managed" and t.get("value") == "true"
                for t in svc.get("tags", [])
            )

        def _is_excluded(svc):
            return any(
                t.get("key") == "cost:exclude" and t.get("value") == "true"
                for t in svc.get("tags", [])
            )

        eligible = [s for s in services if _is_managed(s) and not _is_excluded(s)]
        if not eligible:
            return  # nothing to test

        # Record original desired counts
        original_counts = {
            (s["clusterName"], s["serviceName"]): s["desiredCount"]
            for s in eligible
        }

        # Build cluster-grouped data for mock
        by_cluster = {}
        for svc in services:
            c_arn = svc["clusterArn"]
            by_cluster.setdefault(c_arn, []).append(svc)

        # Use inline SSMStore to avoid Hypothesis function-scoped fixture issues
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
        ecs_stop = _make_ecs_mock(by_cluster)
        stop_result = handle(ctx_stop, ecs_client=ecs_stop, ssm_client=ssm)

        # Verify SSM entries written and desiredCount set to 0 for eligible services
        for svc in eligible:
            cn, sn = svc["clusterName"], svc["serviceName"]
            ssm_key = f"/cost-governance/state/ecs/{cn}/{sn}"
            assert ssm_key in store.data, (
                f"SSM entry missing for stopped service {cn}/{sn}"
            )
            assert store.data[ssm_key]["Value"] == str(original_counts[(cn, sn)])

        # --- START phase ---
        # Rebuild mock — services now have desiredCount=0 after stop
        for svc in services:
            key = (svc["clusterName"], svc["serviceName"])
            if key in original_counts:
                svc["desiredCount"] = 0

        by_cluster_start = {}
        for svc in services:
            c_arn = svc["clusterArn"]
            by_cluster_start.setdefault(c_arn, []).append(svc)

        ecs_start = _make_ecs_mock(by_cluster_start)
        ctx_start = dict(ctx_stop, action="start")
        start_result = handle(ctx_start, ecs_client=ecs_start, ssm_client=ssm)

        # After stop-then-start: no SSM entries remain for eligible services
        for svc in eligible:
            cn, sn = svc["clusterName"], svc["serviceName"]
            ssm_key = f"/cost-governance/state/ecs/{cn}/{sn}"
            assert ssm_key not in store.data, (
                f"SSM entry still present for {cn}/{sn} after start"
            )

        # Verify update_service was called with the original count on start
        for call in ecs_start.update_service.call_args_list:
            svc_arn = call[1].get("service") or call.kwargs.get("service")
            desired = call[1].get("desiredCount") or call.kwargs.get("desiredCount")
            # Find the matching eligible service
            for svc in eligible:
                if svc["serviceArn"] == svc_arn:
                    cn, sn = svc["clusterName"], svc["serviceName"]
                    assert desired == original_counts[(cn, sn)], (
                        f"Restored count {desired} != original {original_counts[(cn, sn)]} for {cn}/{sn}"
                    )


# ===================================================================
# Unit Tests (Task 5.5)
# ===================================================================


class TestECSUnitTests:
    """Unit tests for the ECS handler."""

    # -- Test stop saves count and scales to zero --

    def test_stop_saves_count_and_scales_to_zero(self, base_ctx, ssm_store, mock_clients):
        """Stop action: saves desiredCount to SSM and sets service to 0."""
        svc = _make_service("my-cluster", "web-svc", desired_count=3)
        cluster_arn = svc.pop("_cluster_arn")
        ecs = _make_ecs_mock({cluster_arn: [svc]})
        ssm = mock_clients["ssm"]
        ctx = base_ctx(action="stop")

        result = handle(ctx, ecs_client=ecs, ssm_client=ssm)

        assert len(result["actioned"]) == 1
        entry = result["actioned"][0]
        assert entry["cluster"] == "my-cluster"
        assert entry["service"] == "web-svc"
        assert entry["previous_count"] == 3
        assert entry["new_count"] == 0

        # SSM should have the saved count
        ssm_key = "/cost-governance/state/ecs/my-cluster/web-svc"
        assert ssm_key in ssm_store.data
        assert ssm_store.data[ssm_key]["Value"] == "3"

        # update_service called with desiredCount=0
        ecs.update_service.assert_called_once()
        call_kwargs = ecs.update_service.call_args[1]
        assert call_kwargs["desiredCount"] == 0

    # -- Test start restores count and deletes SSM key --

    def test_start_restores_count_and_deletes_ssm(self, base_ctx, ssm_store, mock_clients):
        """Start action: reads saved count from SSM, restores it, deletes SSM key."""
        svc = _make_service("my-cluster", "web-svc", desired_count=0)
        cluster_arn = svc.pop("_cluster_arn")
        ecs = _make_ecs_mock({cluster_arn: [svc]})
        ssm = mock_clients["ssm"]

        # Pre-seed SSM with saved count
        ssm_store.put_parameter(
            Name="/cost-governance/state/ecs/my-cluster/web-svc",
            Value="5",
            Type="String",
        )

        ctx = base_ctx(action="start")
        result = handle(ctx, ecs_client=ecs, ssm_client=ssm)

        assert len(result["actioned"]) == 1
        entry = result["actioned"][0]
        assert entry["cluster"] == "my-cluster"
        assert entry["service"] == "web-svc"
        assert entry["previous_count"] == 0
        assert entry["new_count"] == 5

        # SSM key should be deleted
        assert "/cost-governance/state/ecs/my-cluster/web-svc" not in ssm_store.data

        # update_service called with restored count
        ecs.update_service.assert_called_once()
        call_kwargs = ecs.update_service.call_args[1]
        assert call_kwargs["desiredCount"] == 5

    # -- Test start with missing SSM key defaults to 1 with warning --

    def test_start_missing_ssm_defaults_to_1(self, base_ctx, ssm_store, mock_clients, caplog):
        """Start with no SSM key: defaults desiredCount to 1 and logs warning."""
        svc = _make_service("my-cluster", "web-svc", desired_count=0)
        cluster_arn = svc.pop("_cluster_arn")
        ecs = _make_ecs_mock({cluster_arn: [svc]})
        ssm = mock_clients["ssm"]

        ctx = base_ctx(action="start")
        with caplog.at_level(logging.WARNING):
            result = handle(ctx, ecs_client=ecs, ssm_client=ssm)

        assert len(result["actioned"]) == 1
        entry = result["actioned"][0]
        assert entry["new_count"] == 1

        # Warning should mention defaulting
        assert any(
            "defaulting to 1" in rec.message.lower()
            for rec in caplog.records
            if rec.levelno >= logging.WARNING
        ), "Expected warning about defaulting to 1"

        # update_service called with desiredCount=1
        call_kwargs = ecs.update_service.call_args[1]
        assert call_kwargs["desiredCount"] == 1

    # -- Test exclude tag filtering --

    def test_exclude_tag_filtering(self, base_ctx, mock_clients):
        """Service with exclude tag is skipped."""
        svc_ok = _make_service("my-cluster", "ok-svc", desired_count=2)
        svc_excl = _make_service("my-cluster", "excl-svc", desired_count=3, excluded=True)
        cluster_arn = svc_ok.pop("_cluster_arn")
        svc_excl.pop("_cluster_arn")
        ecs = _make_ecs_mock({cluster_arn: [svc_ok, svc_excl]})
        ssm = mock_clients["ssm"]
        ctx = base_ctx(action="stop")

        result = handle(ctx, ecs_client=ecs, ssm_client=ssm)

        assert len(result["actioned"]) == 1
        assert result["actioned"][0]["service"] == "ok-svc"
        assert any(
            s["service"] == "excl-svc" and s["reason"] == "excluded"
            for s in result["skipped"]
        )

    # -- Test per-service error handling --

    def test_per_service_error_handling(self, base_ctx, mock_clients):
        """Error on one service does not prevent processing of others."""
        svc1 = _make_service("my-cluster", "svc-ok", desired_count=2)
        svc2 = _make_service("my-cluster", "svc-fail", desired_count=3)
        cluster_arn = svc1.pop("_cluster_arn")
        svc2.pop("_cluster_arn")
        ecs = _make_ecs_mock({cluster_arn: [svc1, svc2]})
        ssm = mock_clients["ssm"]

        # Make SSM put_parameter fail for svc-fail
        original_put = ssm.put_parameter.side_effect

        def _put_with_error(**kwargs):
            if "svc-fail" in kwargs["Name"]:
                raise Exception("Simulated SSM error")
            return original_put(**kwargs)

        ssm.put_parameter.side_effect = _put_with_error

        ctx = base_ctx(action="stop")
        result = handle(ctx, ecs_client=ecs, ssm_client=ssm)

        # svc-ok should be actioned
        assert any(a["service"] == "svc-ok" for a in result["actioned"])
        # svc-fail should be in errors
        assert any(
            e["service"] == "svc-fail" and "Simulated SSM error" in e["error"]
            for e in result["errors"]
        )

    # -- Test empty cluster/service discovery --

    def test_empty_cluster_discovery(self, base_ctx, mock_clients):
        """No clusters discovered → empty result lists."""
        ecs = _make_ecs_mock({})
        ssm = mock_clients["ssm"]
        ctx = base_ctx(action="stop")

        result = handle(ctx, ecs_client=ecs, ssm_client=ssm)

        assert result["actioned"] == []
        assert result["skipped"] == []
        assert result["errors"] == []

    def test_empty_service_discovery(self, base_ctx, mock_clients):
        """Cluster exists but has no services → empty result lists."""
        cluster_arn = "arn:aws:ecs:us-east-1:123456789012:cluster/empty-cluster"
        ecs = _make_ecs_mock({cluster_arn: []})
        ssm = mock_clients["ssm"]
        ctx = base_ctx(action="stop")

        result = handle(ctx, ecs_client=ecs, ssm_client=ssm)

        assert result["actioned"] == []
        assert result["skipped"] == []
        assert result["errors"] == []
