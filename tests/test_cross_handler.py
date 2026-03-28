"""Cross-handler property tests for error resilience and SSM write correctness.

Tests cover:
  - Property 12: Handler error resilience — never raises, always continues (10.1)
  - Property 13: SSM writes use Overwrite=True (10.2)
"""

import importlib.util
import json
import os
from unittest.mock import MagicMock, call

import pytest
from hypothesis import given, settings, HealthCheck
from hypothesis import strategies as st

from tests.conftest import SSMStore

# ---------------------------------------------------------------------------
# Import handlers from source-of-truth module paths via importlib
# ---------------------------------------------------------------------------

def _import_handler(module_dir: str, module_name: str):
    """Import a handler module from its source-of-truth path."""
    handler_path = os.path.join(
        os.path.dirname(__file__), "..", module_dir, "functions", "handler.py"
    )
    spec = importlib.util.spec_from_file_location(module_name, handler_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_ec2_mod = _import_handler("modules/ec2-lifecycle", "ec2_handler")
_ecs_mod = _import_handler("modules/ecs-lifecycle", "ecs_handler")
_eks_mod = _import_handler("modules/eks-lifecycle", "eks_handler")
_rds_mod = _import_handler("modules/rds-lifecycle", "rds_handler")


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

MANAGED_TAG = ("cost:managed", "true")
EXCLUDE_TAG = ("cost:exclude", "true")
SSM_PATH = "/cost-governance/state/"


def _base_ctx(action="stop", **overrides):
    ctx = {
        "action": action,
        "config_mode": "tags",
        "central_cfg": {},
        "managed_tag": MANAGED_TAG,
        "exclude_tag": EXCLUDE_TAG,
        "state_ssm_path": SSM_PATH,
    }
    ctx.update(overrides)
    return ctx


# ===========================================================================
# Property 12: Handler error resilience — never raises, always continues
# Feature: cost-governance-lifecycle, Property 12: Handler error resilience
# **Validates: Requirements 1.7, 1.8, 3.5, 3.6, 7.7, 7.8, 9.6, 9.7, 13.2, 13.3**
# ===========================================================================


def _make_ec2_mock_with_failures(instance_ids, fail_ids):
    """Build an EC2 mock where stop/start raises for *fail_ids*."""
    client = MagicMock(name="ec2_client")

    instances = []
    for iid in instance_ids:
        instances.append({
            "InstanceId": iid,
            "State": {"Name": "running"},
            "Tags": [{"Key": "cost:managed", "Value": "true"}],
        })

    client.describe_instances.return_value = {
        "Reservations": [{"Instances": instances}]
    }

    def _stop_instances(**kwargs):
        ids = kwargs.get("InstanceIds", [])
        for i in ids:
            if i in fail_ids:
                raise RuntimeError(f"Simulated failure for {i}")
        return {}

    def _start_instances(**kwargs):
        ids = kwargs.get("InstanceIds", [])
        for i in ids:
            if i in fail_ids:
                raise RuntimeError(f"Simulated failure for {i}")
        return {}

    client.stop_instances.side_effect = _stop_instances
    client.start_instances.side_effect = _start_instances
    return client


def _make_ecs_mock_with_failures(services, fail_services):
    """Build ECS + SSM mocks where update_service raises for *fail_services*."""
    ecs = MagicMock(name="ecs_client")
    ssm_store = SSMStore()
    ssm = MagicMock(name="ssm_client")
    ssm.put_parameter.side_effect = ssm_store.put_parameter
    ssm.get_parameter.side_effect = ssm_store.get_parameter
    ssm.delete_parameter.side_effect = ssm_store.delete_parameter

    cluster_arn = "arn:aws:ecs:us-east-1:123456789012:cluster/test-cluster"
    ecs.list_clusters.return_value = {"clusterArns": [cluster_arn]}
    svc_arns = [
        f"arn:aws:ecs:us-east-1:123456789012:service/test-cluster/{s}"
        for s in services
    ]
    ecs.list_services.return_value = {"serviceArns": svc_arns}

    svc_descs = []
    for s in services:
        svc_descs.append({
            "serviceName": s,
            "serviceArn": f"arn:aws:ecs:us-east-1:123456789012:service/test-cluster/{s}",
            "desiredCount": 3,
            "tags": [{"key": "cost:managed", "value": "true"}],
        })
    ecs.describe_services.return_value = {"services": svc_descs}

    original_update = ecs.update_service

    def _update_service(**kwargs):
        svc_arn = kwargs.get("service", "")
        for fs in fail_services:
            if fs in svc_arn:
                raise RuntimeError(f"Simulated failure for {fs}")
        return {}

    ecs.update_service.side_effect = _update_service
    return ecs, ssm


def _make_eks_mock_with_failures(nodegroups, fail_nodegroups):
    """Build EKS + SSM mocks where update_nodegroup_config raises for *fail_nodegroups*."""
    eks = MagicMock(name="eks_client")
    ssm_store = SSMStore()
    ssm = MagicMock(name="ssm_client")
    ssm.put_parameter.side_effect = ssm_store.put_parameter
    ssm.get_parameter.side_effect = ssm_store.get_parameter
    ssm.delete_parameter.side_effect = ssm_store.delete_parameter

    cluster_name = "test-cluster"
    eks.list_clusters.return_value = {"clusters": [cluster_name]}
    eks.list_nodegroups.return_value = {"nodegroups": nodegroups}

    def _describe_nodegroup(**kwargs):
        ng_name = kwargs["nodegroupName"]
        return {
            "nodegroup": {
                "nodegroupName": ng_name,
                "clusterName": cluster_name,
                "scalingConfig": {"minSize": 2, "desiredSize": 3, "maxSize": 10},
                "tags": {"cost:managed": "true"},
            }
        }

    eks.describe_nodegroup.side_effect = _describe_nodegroup

    def _update_nodegroup_config(**kwargs):
        ng_name = kwargs.get("nodegroupName", "")
        if ng_name in fail_nodegroups:
            raise RuntimeError(f"Simulated failure for {ng_name}")
        return {}

    eks.update_nodegroup_config.side_effect = _update_nodegroup_config
    return eks, ssm


# -- Strategies for Property 12 --

_instance_ids_st = st.lists(
    st.builds(lambda h: f"i-{h}", st.text("0123456789abcdef", min_size=17, max_size=17)),
    min_size=2, max_size=6, unique=True,
)

_service_names_st = st.lists(
    st.text("abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=8),
    min_size=2, max_size=6, unique=True,
)

_nodegroup_names_st = st.lists(
    st.builds(lambda t: f"ng-{t}", st.text("abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=8)),
    min_size=2, max_size=6, unique=True,
)


@given(data=st.data())
@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow])
def test_property12_ec2_error_resilience(data):
    """Property 12 (EC2): handler catches per-instance errors, never raises, returns valid dict.

    **Validates: Requirements 1.7, 1.8, 13.2, 13.3**
    """
    instance_ids = data.draw(_instance_ids_st)
    # Pick a non-empty subset to fail
    fail_count = data.draw(st.integers(min_value=1, max_value=max(1, len(instance_ids) - 1)))
    fail_ids = set(instance_ids[:fail_count])

    ec2 = _make_ec2_mock_with_failures(instance_ids, fail_ids)
    ctx = _base_ctx(action="stop")

    result = _ec2_mod.handle(ctx, ec2_client=ec2)

    # Must return a dict, never raise
    assert isinstance(result, dict)
    assert "actioned" in result
    assert "skipped" in result
    assert "errors" in result
    # Errors list should have entries for the failed instances
    error_ids = {e["id"] for e in result["errors"]}
    assert error_ids == fail_ids
    # Non-failed instances should be actioned
    assert set(result["actioned"]) == set(instance_ids) - fail_ids


@given(data=st.data())
@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow])
def test_property12_ecs_error_resilience(data):
    """Property 12 (ECS): handler catches per-service errors, never raises, returns valid dict.

    **Validates: Requirements 7.7, 7.8, 13.2, 13.3**
    """
    service_names = data.draw(_service_names_st)
    fail_count = data.draw(st.integers(min_value=1, max_value=max(1, len(service_names) - 1)))
    fail_services = set(service_names[:fail_count])

    ecs, ssm = _make_ecs_mock_with_failures(service_names, fail_services)
    ctx = _base_ctx(action="stop")

    result = _ecs_mod.handle(ctx, ecs_client=ecs, ssm_client=ssm)

    assert isinstance(result, dict)
    assert "actioned" in result
    assert "skipped" in result
    assert "errors" in result
    # Errors should contain the failed services
    error_services = {e["service"] for e in result["errors"]}
    assert fail_services.issubset(error_services)
    # Non-failed services should be actioned
    actioned_services = {a["service"] for a in result["actioned"]}
    for svc in service_names:
        if svc not in fail_services:
            assert svc in actioned_services


@given(data=st.data())
@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow])
def test_property12_eks_error_resilience(data):
    """Property 12 (EKS): handler catches per-nodegroup errors, never raises, returns valid dict.

    **Validates: Requirements 9.6, 9.7, 13.2, 13.3**
    """
    nodegroup_names = data.draw(_nodegroup_names_st)
    fail_count = data.draw(st.integers(min_value=1, max_value=max(1, len(nodegroup_names) - 1)))
    fail_nodegroups = set(nodegroup_names[:fail_count])

    eks, ssm = _make_eks_mock_with_failures(nodegroup_names, fail_nodegroups)
    ctx = _base_ctx(action="stop")

    result = _eks_mod.handle(ctx, eks_client=eks, ssm_client=ssm)

    assert isinstance(result, dict)
    assert "actioned" in result
    assert "skipped" in result
    assert "errors" in result
    # Errors should contain the failed nodegroups
    error_ngs = {e["nodegroup"] for e in result["errors"]}
    assert fail_nodegroups.issubset(error_ngs)
    # Non-failed nodegroups should be actioned
    actioned_ngs = {a["nodegroup"] for a in result["actioned"]}
    for ng in nodegroup_names:
        if ng not in fail_nodegroups:
            assert ng in actioned_ngs


# ===========================================================================
# Property 13: SSM writes use Overwrite=True
# Feature: cost-governance-lifecycle, Property 13: SSM writes use Overwrite=True
# **Validates: Requirements 14.4**
# ===========================================================================


def _make_ecs_stop_mock(services):
    """Build ECS mock with managed services for a stop action."""
    ecs = MagicMock(name="ecs_client")
    ssm = MagicMock(name="ssm_client")

    cluster_arn = "arn:aws:ecs:us-east-1:123456789012:cluster/test-cluster"
    ecs.list_clusters.return_value = {"clusterArns": [cluster_arn]}
    svc_arns = [
        f"arn:aws:ecs:us-east-1:123456789012:service/test-cluster/{s}"
        for s in services
    ]
    ecs.list_services.return_value = {"serviceArns": svc_arns}

    svc_descs = []
    for s in services:
        svc_descs.append({
            "serviceName": s,
            "serviceArn": f"arn:aws:ecs:us-east-1:123456789012:service/test-cluster/{s}",
            "desiredCount": 5,
            "tags": [{"key": "cost:managed", "value": "true"}],
        })
    ecs.describe_services.return_value = {"services": svc_descs}
    ecs.update_service.return_value = {}
    ssm.put_parameter.return_value = {"Version": 1}

    return ecs, ssm


def _make_eks_stop_mock(nodegroups):
    """Build EKS mock with managed nodegroups for a stop action."""
    eks = MagicMock(name="eks_client")
    ssm = MagicMock(name="ssm_client")

    cluster_name = "test-cluster"
    eks.list_clusters.return_value = {"clusters": [cluster_name]}
    eks.list_nodegroups.return_value = {"nodegroups": nodegroups}

    def _describe_nodegroup(**kwargs):
        ng_name = kwargs["nodegroupName"]
        return {
            "nodegroup": {
                "nodegroupName": ng_name,
                "clusterName": cluster_name,
                "scalingConfig": {"minSize": 2, "desiredSize": 4, "maxSize": 10},
                "tags": {"cost:managed": "true"},
            }
        }

    eks.describe_nodegroup.side_effect = _describe_nodegroup
    eks.update_nodegroup_config.return_value = {}
    ssm.put_parameter.return_value = {"Version": 1}

    return eks, ssm


def _make_rds_stop_mock(clusters):
    """Build RDS mock with managed Aurora clusters for a stop action."""
    rds = MagicMock(name="rds_client")
    ssm = MagicMock(name="ssm_client")

    # No RDS instances — only Aurora clusters
    rds.describe_db_instances.return_value = {"DBInstances": []}

    cluster_descs = []
    for cid in clusters:
        arn = f"arn:aws:rds:us-east-1:123456789012:cluster:{cid}"
        cluster_descs.append({
            "DBClusterIdentifier": cid,
            "DBClusterArn": arn,
            "Status": "available",
            "TagList": [
                {"Key": "cost:managed", "Value": "true"},
            ],
        })
    rds.describe_db_clusters.return_value = {"DBClusters": cluster_descs}
    rds.stop_db_cluster.return_value = {}
    ssm.put_parameter.return_value = {"Version": 1}

    return rds, ssm


@given(
    services=st.lists(
        st.text("abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=8),
        min_size=1, max_size=5, unique=True,
    )
)
@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow])
def test_property13_ecs_ssm_overwrite(services):
    """Property 13 (ECS): all put_parameter calls include Overwrite=True.

    **Validates: Requirements 14.4**
    """
    ecs, ssm = _make_ecs_stop_mock(services)
    ctx = _base_ctx(action="stop")

    _ecs_mod.handle(ctx, ecs_client=ecs, ssm_client=ssm)

    # Every put_parameter call must have Overwrite=True
    assert ssm.put_parameter.call_count == len(services)
    for c in ssm.put_parameter.call_args_list:
        assert c.kwargs.get("Overwrite") is True, (
            f"put_parameter call missing Overwrite=True: {c}"
        )


@given(
    nodegroups=st.lists(
        st.builds(lambda t: f"ng-{t}", st.text("abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=8)),
        min_size=1, max_size=5, unique=True,
    )
)
@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow])
def test_property13_eks_ssm_overwrite(nodegroups):
    """Property 13 (EKS): all put_parameter calls include Overwrite=True.

    **Validates: Requirements 14.4**
    """
    eks, ssm = _make_eks_stop_mock(nodegroups)
    ctx = _base_ctx(action="stop")

    _eks_mod.handle(ctx, eks_client=eks, ssm_client=ssm)

    assert ssm.put_parameter.call_count == len(nodegroups)
    for c in ssm.put_parameter.call_args_list:
        assert c.kwargs.get("Overwrite") is True, (
            f"put_parameter call missing Overwrite=True: {c}"
        )


@given(
    clusters=st.lists(
        st.builds(
            lambda t: f"aurora-{t}",
            st.text("abcdefghijklmnopqrstuvwxyz0123456789", min_size=4, max_size=10),
        ),
        min_size=1, max_size=5, unique=True,
    )
)
@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow])
def test_property13_rds_aurora_ssm_overwrite(clusters):
    """Property 13 (RDS Aurora): all put_parameter calls include Overwrite=True.

    **Validates: Requirements 14.4**
    """
    rds, ssm = _make_rds_stop_mock(clusters)
    ctx = _base_ctx(action="stop")

    _rds_mod.handle(ctx, rds_client=rds, ssm_client=ssm)

    assert ssm.put_parameter.call_count == len(clusters)
    for c in ssm.put_parameter.call_args_list:
        assert c.kwargs.get("Overwrite") is True, (
            f"put_parameter call missing Overwrite=True: {c}"
        )
