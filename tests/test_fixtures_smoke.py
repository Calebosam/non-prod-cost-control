"""Smoke tests to verify shared fixtures and Hypothesis generators work correctly."""

from hypothesis import given, settings

from tests.generators import (
    ec2_instances,
    rds_instances,
    aurora_clusters,
    ecs_services,
    eks_nodegroups,
    log_groups,
    context_objects,
)


class TestConftest:
    """Verify conftest fixtures are usable."""

    def test_ssm_store_put_get_delete(self, ssm_store):
        ssm_store.put_parameter(Name="/test/key", Value="hello", Type="String")
        result = ssm_store.get_parameter(Name="/test/key")
        assert result["Parameter"]["Value"] == "hello"

        ssm_store.delete_parameter(Name="/test/key")
        assert "/test/key" not in ssm_store.data

    def test_ssm_store_get_by_path(self, ssm_store):
        ssm_store.put_parameter(Name="/cost/state/a", Value="1", Type="String")
        ssm_store.put_parameter(Name="/cost/state/b", Value="2", Type="String")
        ssm_store.put_parameter(Name="/other/x", Value="3", Type="String")

        result = ssm_store.get_parameters_by_path(Path="/cost/state/", Recursive=True)
        assert len(result["Parameters"]) == 2

    def test_ssm_store_get_missing_raises(self, ssm_store):
        import pytest
        from botocore.exceptions import ClientError

        with pytest.raises(ClientError):
            ssm_store.get_parameter(Name="/does/not/exist")

    def test_mock_clients_ssm_wired(self, mock_clients, ssm_store):
        mock_clients["ssm"].put_parameter(Name="/a", Value="v", Type="String")
        assert ssm_store.data["/a"]["Value"] == "v"

    def test_base_ctx_defaults(self, base_ctx):
        ctx = base_ctx()
        assert ctx["action"] == "stop"
        assert ctx["managed_tag"] == ("cost:managed", "true")
        assert ctx["exclude_tag"] == ("cost:exclude", "true")
        assert ctx["state_ssm_path"] == "/cost-governance/state/"

    def test_base_ctx_overrides(self, base_ctx):
        ctx = base_ctx(action="start", config_mode="both")
        assert ctx["action"] == "start"
        assert ctx["config_mode"] == "both"


class TestGenerators:
    """Verify Hypothesis generators produce valid data shapes."""

    @given(instances=ec2_instances(min_size=1, max_size=5))
    @settings(max_examples=20)
    def test_ec2_instances_shape(self, instances):
        for inst in instances:
            assert inst["InstanceId"].startswith("i-")
            assert inst["State"]["Name"] in ("running", "stopped", "pending", "terminated")
            assert isinstance(inst["Tags"], list)

    @given(instances=rds_instances(min_size=1, max_size=5))
    @settings(max_examples=20)
    def test_rds_instances_shape(self, instances):
        for inst in instances:
            assert inst["DBInstanceIdentifier"].startswith("db-")
            assert inst["DBInstanceStatus"] in ("available", "stopped", "starting", "stopping")
            assert "DBInstanceArn" in inst

    @given(clusters=aurora_clusters(min_size=1, max_size=5))
    @settings(max_examples=20)
    def test_aurora_clusters_shape(self, clusters):
        for c in clusters:
            assert c["DBClusterIdentifier"].startswith("aurora-")
            assert "DBClusterArn" in c
            assert c["Status"] in ("available", "stopped", "starting", "stopping")

    @given(services=ecs_services(min_size=1, max_size=5))
    @settings(max_examples=20)
    def test_ecs_services_shape(self, services):
        for svc in services:
            assert "clusterName" in svc
            assert "serviceName" in svc
            assert 1 <= svc["desiredCount"] <= 100
            assert isinstance(svc["tags"], list)

    @given(ngs=eks_nodegroups(min_size=1, max_size=5))
    @settings(max_examples=20)
    def test_eks_nodegroups_shape(self, ngs):
        for ng in ngs:
            assert "clusterName" in ng
            assert "nodegroupName" in ng
            sc = ng["scalingConfig"]
            assert 1 <= sc["minSize"] <= 10
            assert sc["desiredSize"] >= sc["minSize"]
            assert isinstance(ng["tags"], dict)

    @given(groups=log_groups(min_size=1, max_size=5))
    @settings(max_examples=20)
    def test_log_groups_shape(self, groups):
        for g in groups:
            assert g["logGroupName"].startswith("/aws/lambda/")
            assert isinstance(g["tags"], dict)

    @given(ctx=context_objects())
    @settings(max_examples=20)
    def test_context_objects_shape(self, ctx):
        assert ctx["action"] in ("start", "stop")
        assert ctx["config_mode"] in ("tags", "config", "both")
        assert ctx["managed_tag"] == ("cost:managed", "true")
        assert ctx["exclude_tag"] == ("cost:exclude", "true")
        assert ctx["state_ssm_path"] == "/cost-governance/state/"
        if ctx["config_mode"] in ("config", "both"):
            assert "resources" in ctx["central_cfg"]
