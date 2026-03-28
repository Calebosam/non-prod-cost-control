"""Property-based and unit tests for the RDS/Aurora lifecycle handler.

Tests cover:
  - Property 3: RDS instance handler actions only eligible instances (3.6.1)
  - Property 4: Aurora cluster stop/start SSM state round trip (3.6.2)
  - Property 5: Aurora re-stop of auto-restarted clusters (3.6.3)
  - Property 6: Aurora 6-day approaching-restart warning (3.6.4)
  - Unit tests for RDS instance and Aurora cluster stop/start, SSM state,
    re-stop, 6-day warning, transitional states, stale cleanup, exclude
    tag filtering (3.7)
"""

import importlib.util
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from hypothesis import given, settings, HealthCheck
from hypothesis import strategies as st

from tests.generators import rds_instances, aurora_clusters

# ---------------------------------------------------------------------------
# Import the RDS handler from the source-of-truth module path
# ---------------------------------------------------------------------------
_handler_path = os.path.join(
    os.path.dirname(__file__),
    "..",
    "modules",
    "rds-lifecycle",
    "functions",
    "handler.py",
)
_spec = importlib.util.spec_from_file_location("rds_handler", _handler_path)
_rds_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_rds_mod)
handle = _rds_mod.handle
check_aurora_restop = _rds_mod.check_aurora_restop

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

MANAGED_TAG = {"Key": "cost:managed", "Value": "true"}
EXCLUDE_TAG = {"Key": "cost:exclude", "Value": "true"}


def _has_tag(tags, key, value):
    return any(t.get("Key") == key and t.get("Value") == value for t in tags)


def _is_managed(tags):
    return _has_tag(tags, "cost:managed", "true")


def _is_excluded(tags):
    return _has_tag(tags, "cost:exclude", "true")


def _make_rds_mock(instances, clusters=None):
    """Build a mock RDS client for instances and clusters.

    - describe_db_instances returns *instances*
    - list_tags_for_resource returns tags from the instance's TagList by ARN
    - describe_db_clusters returns *clusters* (or empty)
    """
    client = MagicMock(name="rds_client")

    # -- instances --
    tag_map = {inst["DBInstanceArn"]: inst.get("TagList", []) for inst in instances}

    client.describe_db_instances.return_value = {
        "DBInstances": instances,
    }

    def _list_tags(**kwargs):
        arn = kwargs["ResourceName"]
        return {"TagList": tag_map.get(arn, [])}

    client.list_tags_for_resource.side_effect = _list_tags

    # -- clusters --
    client.describe_db_clusters.return_value = {
        "DBClusters": clusters or [],
    }

    client.stop_db_instance.return_value = {}
    client.start_db_instance.return_value = {}
    client.stop_db_cluster.return_value = {}
    client.start_db_cluster.return_value = {}

    return client


# ===================================================================
# Property-Based Tests (Task 3.6)
# ===================================================================


class TestRDSPropertyTests:
    """Property-based tests for the RDS/Aurora handler."""

    # Feature: cost-governance-lifecycle, Property 3: RDS instance handler actions only eligible instances
    # **Validates: Requirements 3.1, 3.2, 3.3, 3.4**
    @given(
        instances=rds_instances(min_size=0, max_size=10),
        action=st.sampled_from(["stop", "start"]),
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property3_actions_only_eligible_instances(self, instances, action):
        """For any set of RDS instances with arbitrary tags and statuses, the
        handler only actions instances that carry the managed tag, lack the
        exclude tag, and are in the actionable status."""
        from tests.conftest import SSMStore

        # Deduplicate by ID (AWS never returns duplicate identifiers)
        seen = set()
        unique = []
        for inst in instances:
            if inst["DBInstanceIdentifier"] not in seen:
                seen.add(inst["DBInstanceIdentifier"])
                unique.append(inst)
        instances = unique

        store = SSMStore()
        ssm = MagicMock(name="ssm_client")
        ssm.put_parameter.side_effect = store.put_parameter
        ssm.get_parameter.side_effect = store.get_parameter
        ssm.delete_parameter.side_effect = store.delete_parameter
        ssm.get_parameters_by_path.side_effect = store.get_parameters_by_path

        rds_mock = _make_rds_mock(instances, clusters=[])

        ctx = {
            "action": action,
            "config_mode": "tags",
            "central_cfg": {},
            "managed_tag": ("cost:managed", "true"),
            "exclude_tag": ("cost:exclude", "true"),
            "state_ssm_path": "/cost-governance/state/",
        }

        result = handle(ctx, rds_client=rds_mock, ssm_client=ssm)
        inst_result = result["instances"]

        actionable_status = "available" if action == "stop" else "stopped"
        inst_by_id = {i["DBInstanceIdentifier"]: i for i in instances}

        # Every actioned instance must be managed, not excluded, and in actionable status
        for db_id in inst_result["actioned"]:
            inst = inst_by_id[db_id]
            tags = inst.get("TagList", [])
            assert _is_managed(tags), f"Actioned {db_id} is not managed"
            assert not _is_excluded(tags), f"Actioned {db_id} has exclude tag"
            assert inst["DBInstanceStatus"] == actionable_status, (
                f"Actioned {db_id} status={inst['DBInstanceStatus']}, expected {actionable_status}"
            )

        # Every skipped instance that is managed+not-excluded must NOT be in actionable status
        for db_id in inst_result["skipped"]:
            inst = inst_by_id.get(db_id)
            if inst is None:
                continue
            tags = inst.get("TagList", [])
            if _is_managed(tags) and not _is_excluded(tags):
                assert inst["DBInstanceStatus"] != actionable_status, (
                    f"Skipped {db_id} is eligible and in actionable status"
                )

    # Feature: cost-governance-lifecycle, Property 4: Aurora cluster stop/start SSM state round trip
    # **Validates: Requirements 4.1, 4.2, 4.3, 4.4, 4.5**
    @given(clusters=aurora_clusters(min_size=1, max_size=8))
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property4_aurora_ssm_round_trip(self, clusters):
        """Stopping writes {arn, stopped_at} to SSM; starting deletes it.
        After a stop-then-start cycle, no SSM entry remains."""
        from tests.conftest import SSMStore

        store = SSMStore()
        ssm = MagicMock(name="ssm_client")
        ssm.put_parameter.side_effect = store.put_parameter
        ssm.get_parameter.side_effect = store.get_parameter
        ssm.delete_parameter.side_effect = store.delete_parameter
        ssm.get_parameters_by_path.side_effect = store.get_parameters_by_path

        # Filter to eligible clusters: managed, not excluded, available status
        eligible = [
            c for c in clusters
            if _is_managed(c.get("TagList", []))
            and not _is_excluded(c.get("TagList", []))
            and c["Status"] == "available"
        ]
        if not eligible:
            return  # nothing to test

        # --- STOP phase ---
        stop_clusters = [dict(c) for c in clusters]
        rds_stop = _make_rds_mock([], clusters=stop_clusters)
        stop_ctx = {
            "action": "stop",
            "config_mode": "tags",
            "central_cfg": {},
            "managed_tag": ("cost:managed", "true"),
            "exclude_tag": ("cost:exclude", "true"),
            "state_ssm_path": "/cost-governance/state/",
        }
        handle(stop_ctx, rds_client=rds_stop, ssm_client=ssm)

        # Verify SSM entries were written for eligible clusters
        for c in eligible:
            cid = c["DBClusterIdentifier"]
            key = f"/cost-governance/state/aurora/{cid}"
            assert key in store.data, f"SSM entry missing for stopped cluster {cid}"
            state = json.loads(store.data[key]["Value"])
            assert "arn" in state
            assert "stopped_at" in state

        # --- START phase ---
        # Change eligible clusters to "stopped" status for start
        start_clusters = []
        for c in clusters:
            cc = dict(c)
            cid = cc["DBClusterIdentifier"]
            if any(e["DBClusterIdentifier"] == cid for e in eligible):
                cc["Status"] = "stopped"
            start_clusters.append(cc)

        rds_start = _make_rds_mock([], clusters=start_clusters)
        start_ctx = dict(stop_ctx, action="start")
        handle(start_ctx, rds_client=rds_start, ssm_client=ssm)

        # After stop-then-start, no SSM entries should remain for eligible clusters
        for c in eligible:
            cid = c["DBClusterIdentifier"]
            key = f"/cost-governance/state/aurora/{cid}"
            assert key not in store.data, (
                f"SSM entry still present for cluster {cid} after start"
            )

    # Feature: cost-governance-lifecycle, Property 5: Aurora re-stop of auto-restarted clusters
    # **Validates: Requirements 5.2, 5.3**
    @given(clusters=aurora_clusters(min_size=1, max_size=8))
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property5_aurora_restop_auto_restarted(self, clusters):
        """For any cluster with an SSM entry indicating intentional stop, if
        found running (available), the handler stops it again."""
        from tests.conftest import SSMStore

        # Deduplicate by ID (AWS never returns duplicate identifiers)
        seen = set()
        unique = []
        for c in clusters:
            if c["DBClusterIdentifier"] not in seen:
                seen.add(c["DBClusterIdentifier"])
                unique.append(c)
        clusters = unique

        store = SSMStore()
        ssm = MagicMock(name="ssm_client")
        ssm.put_parameter.side_effect = store.put_parameter
        ssm.get_parameter.side_effect = store.get_parameter
        ssm.delete_parameter.side_effect = store.delete_parameter
        ssm.get_parameters_by_path.side_effect = store.get_parameters_by_path

        now = datetime.now(timezone.utc)

        # Pick clusters that are "available" (simulating AWS auto-restart)
        available_clusters = [c for c in clusters if c["Status"] == "available"]
        if not available_clusters:
            return

        # Seed SSM with intentional-stop entries for available clusters
        for c in available_clusters:
            cid = c["DBClusterIdentifier"]
            key = f"/cost-governance/state/aurora/{cid}"
            state = {"arn": c["DBClusterArn"], "stopped_at": (now - timedelta(days=3)).isoformat()}
            store.put_parameter(Name=key, Value=json.dumps(state), Type="String")

        # Build RDS mock that returns cluster status when described by ID
        rds_mock = MagicMock(name="rds_client")

        cluster_by_id = {c["DBClusterIdentifier"]: c for c in clusters}

        def _describe_clusters(**kwargs):
            cid = kwargs.get("DBClusterIdentifier")
            if cid and cid in cluster_by_id:
                return {"DBClusters": [cluster_by_id[cid]]}
            return {"DBClusters": []}

        rds_mock.describe_db_clusters.side_effect = _describe_clusters
        rds_mock.stop_db_cluster.return_value = {}

        ctx = {
            "action": "stop",
            "config_mode": "tags",
            "central_cfg": {},
            "managed_tag": ("cost:managed", "true"),
            "exclude_tag": ("cost:exclude", "true"),
            "state_ssm_path": "/cost-governance/state/",
        }

        result = check_aurora_restop(ctx, rds_client=rds_mock, ssm_client=ssm)

        # Every available cluster with an SSM entry should be re-stopped
        for c in available_clusters:
            cid = c["DBClusterIdentifier"]
            assert cid in result["actioned"], (
                f"Cluster {cid} was available but not re-stopped"
            )

    # Feature: cost-governance-lifecycle, Property 6: Aurora 6-day approaching-restart warning
    # **Validates: Requirements 5.4**
    @given(clusters=aurora_clusters(min_size=1, max_size=8))
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property6_aurora_6day_warning(self, clusters, caplog):
        """For any cluster whose SSM stopped_at is more than 6 days ago, the
        handler emits a warning log."""
        from tests.conftest import SSMStore

        store = SSMStore()
        ssm = MagicMock(name="ssm_client")
        ssm.put_parameter.side_effect = store.put_parameter
        ssm.get_parameter.side_effect = store.get_parameter
        ssm.delete_parameter.side_effect = store.delete_parameter
        ssm.get_parameters_by_path.side_effect = store.get_parameters_by_path

        now = datetime.now(timezone.utc)

        # Use only stopped clusters (so re-stop skips them, but warning still fires)
        stopped_clusters = [c for c in clusters if c["Status"] == "stopped"]
        if not stopped_clusters:
            return

        # Seed SSM with entries > 6 days old
        days_old = 6.5
        for c in stopped_clusters:
            cid = c["DBClusterIdentifier"]
            key = f"/cost-governance/state/aurora/{cid}"
            state = {
                "arn": c["DBClusterArn"],
                "stopped_at": (now - timedelta(days=days_old)).isoformat(),
            }
            store.put_parameter(Name=key, Value=json.dumps(state), Type="String")

        rds_mock = MagicMock(name="rds_client")
        cluster_by_id = {c["DBClusterIdentifier"]: c for c in clusters}

        def _describe_clusters(**kwargs):
            cid = kwargs.get("DBClusterIdentifier")
            if cid and cid in cluster_by_id:
                return {"DBClusters": [cluster_by_id[cid]]}
            return {"DBClusters": []}

        rds_mock.describe_db_clusters.side_effect = _describe_clusters

        ctx = {
            "action": "stop",
            "config_mode": "tags",
            "central_cfg": {},
            "managed_tag": ("cost:managed", "true"),
            "exclude_tag": ("cost:exclude", "true"),
            "state_ssm_path": "/cost-governance/state/",
        }

        with caplog.at_level(logging.WARNING):
            check_aurora_restop(ctx, rds_client=rds_mock, ssm_client=ssm)

        # Every stopped cluster with > 6 day entry should have a warning
        for c in stopped_clusters:
            cid = c["DBClusterIdentifier"]
            assert any(
                cid in rec.message and "approaching" in rec.message.lower()
                for rec in caplog.records
                if rec.levelno >= logging.WARNING
            ), f"No 6-day warning logged for cluster {cid}"


# ===================================================================
# Unit Tests (Task 3.7)
# ===================================================================


class TestRDSUnitTests:
    """Unit tests for the RDS/Aurora handler."""

    # -- Helpers --

    def _make_instance(self, db_id, status, managed=True, excluded=False):
        tags = []
        if managed:
            tags.append(MANAGED_TAG)
        if excluded:
            tags.append(EXCLUDE_TAG)
        arn = f"arn:aws:rds:us-east-1:123456789012:db:{db_id}"
        return {
            "DBInstanceIdentifier": db_id,
            "DBInstanceStatus": status,
            "DBInstanceArn": arn,
            "TagList": tags,
        }

    def _make_cluster(self, cluster_id, status, managed=True, excluded=False):
        tags = []
        if managed:
            tags.append(MANAGED_TAG)
        if excluded:
            tags.append(EXCLUDE_TAG)
        arn = f"arn:aws:rds:us-east-1:123456789012:cluster:{cluster_id}"
        return {
            "DBClusterIdentifier": cluster_id,
            "DBClusterArn": arn,
            "Status": status,
            "TagList": tags,
        }

    # -- RDS instance stop with available status --

    def test_rds_instance_stop_available(self, base_ctx, mock_clients):
        """Stop action: available instance is stopped."""
        inst = self._make_instance("mydb", "available")
        rds = _make_rds_mock([inst])
        ssm = mock_clients["ssm"]
        ctx = base_ctx(action="stop")

        result = handle(ctx, rds_client=rds, ssm_client=ssm)

        assert result["instances"]["actioned"] == ["mydb"]
        assert result["instances"]["skipped"] == []
        assert result["instances"]["errors"] == []
        rds.stop_db_instance.assert_called_once_with(DBInstanceIdentifier="mydb")

    # -- RDS instance start with stopped status --

    def test_rds_instance_start_stopped(self, base_ctx, mock_clients):
        """Start action: stopped instance is started."""
        inst = self._make_instance("mydb", "stopped")
        rds = _make_rds_mock([inst])
        ssm = mock_clients["ssm"]
        ctx = base_ctx(action="start")

        result = handle(ctx, rds_client=rds, ssm_client=ssm)

        assert result["instances"]["actioned"] == ["mydb"]
        rds.start_db_instance.assert_called_once_with(DBInstanceIdentifier="mydb")

    # -- Aurora cluster-level stop writes SSM state --

    def test_aurora_cluster_stop_writes_ssm(self, base_ctx, ssm_store, mock_clients):
        """Stopping an Aurora cluster writes {arn, stopped_at} to SSM."""
        cluster = self._make_cluster("my-aurora", "available")
        rds = _make_rds_mock([], clusters=[cluster])
        ssm = mock_clients["ssm"]
        ctx = base_ctx(action="stop")

        result = handle(ctx, rds_client=rds, ssm_client=ssm)

        key = "/cost-governance/state/aurora/my-aurora"
        assert key in ssm_store.data
        state = json.loads(ssm_store.data[key]["Value"])
        assert state["arn"] == cluster["DBClusterArn"]
        assert "stopped_at" in state
        assert "my-aurora" in result["clusters"]["actioned"]

    # -- Aurora cluster start deletes SSM state --

    def test_aurora_cluster_start_deletes_ssm(self, base_ctx, ssm_store, mock_clients):
        """Starting an Aurora cluster deletes its SSM entry."""
        cluster = self._make_cluster("my-aurora", "stopped")
        rds = _make_rds_mock([], clusters=[cluster])
        ssm = mock_clients["ssm"]

        # Pre-seed SSM with a stop entry
        ssm_store.put_parameter(
            Name="/cost-governance/state/aurora/my-aurora",
            Value=json.dumps({"arn": cluster["DBClusterArn"], "stopped_at": "2024-01-01T00:00:00+00:00"}),
            Type="String",
        )

        ctx = base_ctx(action="start")
        handle(ctx, rds_client=rds, ssm_client=ssm)

        assert "/cost-governance/state/aurora/my-aurora" not in ssm_store.data
        rds.start_db_cluster.assert_called_once_with(DBClusterIdentifier="my-aurora")

    # -- Aurora re-stop when cluster is auto-restarted --

    def test_aurora_restop_auto_restarted(self, base_ctx, ssm_store, mock_clients):
        """Re-stop check: cluster with SSM entry found available is stopped again."""
        ssm = mock_clients["ssm"]
        now = datetime.now(timezone.utc)

        # Seed SSM entry
        ssm_store.put_parameter(
            Name="/cost-governance/state/aurora/my-aurora",
            Value=json.dumps({
                "arn": "arn:aws:rds:us-east-1:123456789012:cluster:my-aurora",
                "stopped_at": (now - timedelta(days=3)).isoformat(),
            }),
            Type="String",
        )

        rds = MagicMock(name="rds_client")
        rds.describe_db_clusters.return_value = {
            "DBClusters": [{
                "DBClusterIdentifier": "my-aurora",
                "DBClusterArn": "arn:aws:rds:us-east-1:123456789012:cluster:my-aurora",
                "Status": "available",
            }],
        }
        rds.stop_db_cluster.return_value = {}

        ctx = base_ctx(action="stop")
        result = check_aurora_restop(ctx, rds_client=rds, ssm_client=ssm)

        assert "my-aurora" in result["actioned"]
        rds.stop_db_cluster.assert_called_once_with(DBClusterIdentifier="my-aurora")

    # -- 6-day warning threshold --

    def test_aurora_6day_warning(self, base_ctx, ssm_store, mock_clients, caplog):
        """Cluster stopped > 6 days emits a warning about approaching 7-day limit."""
        ssm = mock_clients["ssm"]
        now = datetime.now(timezone.utc)

        ssm_store.put_parameter(
            Name="/cost-governance/state/aurora/old-cluster",
            Value=json.dumps({
                "arn": "arn:aws:rds:us-east-1:123456789012:cluster:old-cluster",
                "stopped_at": (now - timedelta(days=6, hours=12)).isoformat(),
            }),
            Type="String",
        )

        rds = MagicMock(name="rds_client")
        rds.describe_db_clusters.return_value = {
            "DBClusters": [{
                "DBClusterIdentifier": "old-cluster",
                "DBClusterArn": "arn:aws:rds:us-east-1:123456789012:cluster:old-cluster",
                "Status": "stopped",
            }],
        }

        ctx = base_ctx(action="stop")
        with caplog.at_level(logging.WARNING):
            check_aurora_restop(ctx, rds_client=rds, ssm_client=ssm)

        assert any(
            "old-cluster" in rec.message and "approaching" in rec.message.lower()
            for rec in caplog.records
            if rec.levelno >= logging.WARNING
        )

    # -- Aurora cluster in transitional state during re-stop (skipped) --

    def test_aurora_restop_transitional_state_skipped(self, base_ctx, ssm_store, mock_clients):
        """Cluster in transitional state (starting) during re-stop is skipped."""
        ssm = mock_clients["ssm"]
        now = datetime.now(timezone.utc)

        ssm_store.put_parameter(
            Name="/cost-governance/state/aurora/trans-cluster",
            Value=json.dumps({
                "arn": "arn:aws:rds:us-east-1:123456789012:cluster:trans-cluster",
                "stopped_at": (now - timedelta(days=2)).isoformat(),
            }),
            Type="String",
        )

        rds = MagicMock(name="rds_client")
        rds.describe_db_clusters.return_value = {
            "DBClusters": [{
                "DBClusterIdentifier": "trans-cluster",
                "DBClusterArn": "arn:aws:rds:us-east-1:123456789012:cluster:trans-cluster",
                "Status": "starting",
            }],
        }

        ctx = base_ctx(action="stop")
        result = check_aurora_restop(ctx, rds_client=rds, ssm_client=ssm)

        assert "trans-cluster" in result["skipped"]
        assert "trans-cluster" not in result["actioned"]

    # -- SSM entry for deleted cluster cleanup --

    def test_ssm_stale_entry_cleanup(self, base_ctx, ssm_store, mock_clients):
        """SSM entry for a cluster that no longer exists is cleaned up."""
        ssm = mock_clients["ssm"]
        now = datetime.now(timezone.utc)

        ssm_store.put_parameter(
            Name="/cost-governance/state/aurora/deleted-cluster",
            Value=json.dumps({
                "arn": "arn:aws:rds:us-east-1:123456789012:cluster:deleted-cluster",
                "stopped_at": (now - timedelta(days=1)).isoformat(),
            }),
            Type="String",
        )

        rds = MagicMock(name="rds_client")
        # Simulate cluster not found
        from botocore.exceptions import ClientError
        rds.describe_db_clusters.side_effect = ClientError(
            {"Error": {"Code": "DBClusterNotFoundFault", "Message": "not found"}},
            "DescribeDBClusters",
        )

        ctx = base_ctx(action="stop")
        check_aurora_restop(ctx, rds_client=rds, ssm_client=ssm)

        # Stale SSM entry should be deleted
        assert "/cost-governance/state/aurora/deleted-cluster" not in ssm_store.data

    # -- Exclude tag filtering for instances --

    def test_exclude_tag_filtering_instances(self, base_ctx, mock_clients):
        """RDS instance with exclude tag is skipped."""
        instances = [
            self._make_instance("db-ok", "available", managed=True, excluded=False),
            self._make_instance("db-excl", "available", managed=True, excluded=True),
        ]
        rds = _make_rds_mock(instances)
        ssm = mock_clients["ssm"]
        ctx = base_ctx(action="stop")

        result = handle(ctx, rds_client=rds, ssm_client=ssm)

        assert result["instances"]["actioned"] == ["db-ok"]
        assert "db-excl" in result["instances"]["skipped"]

    # -- Exclude tag filtering for clusters --

    def test_exclude_tag_filtering_clusters(self, base_ctx, ssm_store, mock_clients):
        """Aurora cluster with exclude tag is skipped."""
        clusters = [
            self._make_cluster("aurora-ok", "available", managed=True, excluded=False),
            self._make_cluster("aurora-excl", "available", managed=True, excluded=True),
        ]
        rds = _make_rds_mock([], clusters=clusters)
        ssm = mock_clients["ssm"]
        ctx = base_ctx(action="stop")

        result = handle(ctx, rds_client=rds, ssm_client=ssm)

        assert "aurora-ok" in result["clusters"]["actioned"]
        assert "aurora-excl" in result["clusters"]["skipped"]
