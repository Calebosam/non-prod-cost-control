"""Hypothesis strategies for generating random AWS resource test data."""

from hypothesis import strategies as st
from hypothesis.strategies import composite


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_MANAGED_TAG = {"Key": "cost:managed", "Value": "true"}
_EXCLUDE_TAG = {"Key": "cost:exclude", "Value": "true"}

_HEX = st.text(alphabet="0123456789abcdef", min_size=17, max_size=17)


def _aws_tag(key: str, value: str) -> dict:
    return {"Key": key, "Value": value}


def _random_tags(managed: bool, excluded: bool, extra: st.SearchStrategy | None = None):
    """Build a tag list with deterministic managed/exclude flags plus optional extras."""
    tags = []
    if managed:
        tags.append(_MANAGED_TAG)
    if excluded:
        tags.append(_EXCLUDE_TAG)

    @composite
    def _strat(draw):
        result = list(tags)
        if extra is not None:
            result.extend(draw(extra))
        return result

    return _strat()


# ---------------------------------------------------------------------------
# EC2 instances
# ---------------------------------------------------------------------------

@composite
def ec2_instances(draw, min_size=0, max_size=10):
    """Generate a list of EC2 instance dicts with random IDs, tags, and states."""
    count = draw(st.integers(min_value=min_size, max_value=max_size))
    instances = []
    for _ in range(count):
        instance_id = "i-" + draw(_HEX)
        managed = draw(st.booleans())
        excluded = draw(st.booleans())
        state = draw(st.sampled_from(["running", "stopped", "pending", "terminated"]))
        tag_list = draw(_random_tags(managed, excluded))
        instances.append({
            "InstanceId": instance_id,
            "State": {"Name": state},
            "Tags": tag_list,
        })
    return instances


# ---------------------------------------------------------------------------
# RDS instances
# ---------------------------------------------------------------------------

@composite
def rds_instances(draw, min_size=0, max_size=10):
    """Generate a list of RDS instance dicts with random identifiers, tags, and statuses."""
    count = draw(st.integers(min_value=min_size, max_value=max_size))
    instances = []
    for _ in range(count):
        db_id = "db-" + draw(st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=6, max_size=12))
        managed = draw(st.booleans())
        excluded = draw(st.booleans())
        status = draw(st.sampled_from(["available", "stopped", "starting", "stopping"]))
        tag_list = draw(_random_tags(managed, excluded))
        arn = f"arn:aws:rds:us-east-1:123456789012:db:{db_id}"
        instances.append({
            "DBInstanceIdentifier": db_id,
            "DBInstanceStatus": status,
            "DBInstanceArn": arn,
            "TagList": tag_list,
        })
    return instances


# ---------------------------------------------------------------------------
# Aurora clusters
# ---------------------------------------------------------------------------

@composite
def aurora_clusters(draw, min_size=0, max_size=10):
    """Generate a list of Aurora cluster dicts with random identifiers, ARNs, tags, and statuses."""
    count = draw(st.integers(min_value=min_size, max_value=max_size))
    clusters = []
    for _ in range(count):
        cluster_id = "aurora-" + draw(st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=4, max_size=10))
        managed = draw(st.booleans())
        excluded = draw(st.booleans())
        status = draw(st.sampled_from(["available", "stopped", "starting", "stopping"]))
        tag_list = draw(_random_tags(managed, excluded))
        arn = f"arn:aws:rds:us-east-1:123456789012:cluster:{cluster_id}"
        clusters.append({
            "DBClusterIdentifier": cluster_id,
            "DBClusterArn": arn,
            "Status": status,
            "TagList": tag_list,
        })
    return clusters


# ---------------------------------------------------------------------------
# ECS services
# ---------------------------------------------------------------------------

@composite
def ecs_services(draw, min_size=0, max_size=10):
    """Generate a list of ECS service dicts with random cluster/service names, tags, and desired counts."""
    count = draw(st.integers(min_value=min_size, max_value=max_size))
    services = []
    for _ in range(count):
        cluster = "cluster-" + draw(st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=8))
        service = "svc-" + draw(st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=8))
        managed = draw(st.booleans())
        excluded = draw(st.booleans())
        desired = draw(st.integers(min_value=1, max_value=100))
        tag_list = draw(_random_tags(managed, excluded))
        services.append({
            "clusterArn": f"arn:aws:ecs:us-east-1:123456789012:cluster/{cluster}",
            "clusterName": cluster,
            "serviceName": service,
            "serviceArn": f"arn:aws:ecs:us-east-1:123456789012:service/{cluster}/{service}",
            "desiredCount": desired,
            "tags": [{"key": t["Key"], "value": t["Value"]} for t in tag_list],
        })
    return services


# ---------------------------------------------------------------------------
# EKS node groups
# ---------------------------------------------------------------------------

@composite
def eks_nodegroups(draw, min_size=0, max_size=10):
    """Generate a list of EKS node group dicts with random cluster/nodegroup names, tags, and scaling."""
    count = draw(st.integers(min_value=min_size, max_value=max_size))
    nodegroups = []
    for _ in range(count):
        cluster = "eks-" + draw(st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=8))
        nodegroup = "ng-" + draw(st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=8))
        managed = draw(st.booleans())
        excluded = draw(st.booleans())
        min_size_val = draw(st.integers(min_value=1, max_value=10))
        desired = draw(st.integers(min_value=min_size_val, max_value=50))
        tag_list = draw(_random_tags(managed, excluded))
        # EKS tags are a flat dict, not a list
        tags_dict = {t["Key"]: t["Value"] for t in tag_list}
        nodegroups.append({
            "clusterName": cluster,
            "nodegroupName": nodegroup,
            "scalingConfig": {
                "minSize": min_size_val,
                "desiredSize": desired,
                "maxSize": max(desired, 50),
            },
            "tags": tags_dict,
        })
    return nodegroups


# ---------------------------------------------------------------------------
# CloudWatch log groups
# ---------------------------------------------------------------------------

@composite
def log_groups(draw, min_size=0, max_size=10):
    """Generate a list of CloudWatch log group dicts with random names, tags, and optional retention."""
    count = draw(st.integers(min_value=min_size, max_value=max_size))
    groups = []
    for _ in range(count):
        name = "/aws/lambda/" + draw(st.text(alphabet="abcdefghijklmnopqrstuvwxyz-", min_size=3, max_size=15))
        managed = draw(st.booleans())
        excluded = draw(st.booleans())
        has_retention_tag = draw(st.booleans())
        has_existing_retention = draw(st.booleans())

        tags_dict = {}
        if managed:
            tags_dict["cost:managed"] = "true"
        if excluded:
            tags_dict["cost:exclude"] = "true"
        if has_retention_tag:
            tags_dict["cost:log-retention-days"] = str(draw(st.sampled_from([1, 3, 5, 7, 14, 30, 60, 90, 120, 180, 365])))

        group = {
            "logGroupName": name,
            "arn": f"arn:aws:logs:us-east-1:123456789012:log-group:{name}:*",
            "tags": tags_dict,
        }
        if has_existing_retention:
            group["retentionInDays"] = draw(st.sampled_from([1, 3, 5, 7, 14, 30, 60, 90]))

        groups.append(group)
    return groups


# ---------------------------------------------------------------------------
# Context objects
# ---------------------------------------------------------------------------

@composite
def context_objects(draw):
    """Generate valid handler context dicts with random action, config_mode, and central_cfg."""
    action = draw(st.sampled_from(["start", "stop"]))
    config_mode = draw(st.sampled_from(["tags", "config", "both"]))

    central_cfg = {}
    if config_mode in ("config", "both"):
        # Generate a plausible central config with optional resource lists
        ec2_ids = draw(st.lists(
            st.builds(lambda h: "i-" + h, _HEX),
            min_size=0,
            max_size=5,
        ))
        central_cfg = {
            "resources": {
                "ec2": {"instance_ids": ec2_ids},
            },
        }

    return {
        "action": action,
        "config_mode": config_mode,
        "central_cfg": central_cfg,
        "managed_tag": ("cost:managed", "true"),
        "exclude_tag": ("cost:exclude", "true"),
        "state_ssm_path": "/cost-governance/state/",
    }
