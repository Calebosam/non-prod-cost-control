"""EKS node group lifecycle handler — scale node groups to zero on stop, restore on start.

Discovers EKS managed node groups across all clusters by managed tag, saves
scaling config (minSize, desiredCapacity) to SSM Parameter Store before scaling
to zero, and restores from SSM on start.  When karpenter_mode is enabled, all
scaling is skipped and a warning is returned instead.
"""

import json
import logging

import boto3

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def handle(ctx: dict, eks_client=None, autoscaling_client=None, ssm_client=None) -> dict:
    """Stop or start EKS managed node groups by scaling config.

    Args:
        ctx: Context dict with keys:
            action        – "start" or "stop"
            config_mode   – "tags" | "config" | "both"
            central_cfg   – dict (may be empty)
            managed_tag   – (key, value) tuple
            exclude_tag   – (key, value) tuple
            state_ssm_path– str, e.g. "/cost-governance/state/"
            karpenter_mode– bool (optional, default False)
        eks_client:         Optional boto3 EKS client (injected for testing).
        autoscaling_client: Optional boto3 Auto Scaling client (unused, kept
                            for interface consistency).
        ssm_client:         Optional boto3 SSM client (injected for testing).

    Returns:
        {"actioned": [{cluster, nodegroup, previous_desired, new_desired}, ...],
         "skipped": [...],
         "errors": [...]}
    """
    result: dict = {"actioned": [], "skipped": [], "errors": []}

    # Karpenter mode — skip everything
    if ctx.get("karpenter_mode", False):
        logger.warning("karpenter_mode is enabled — skipping all EKS node group scaling")
        result["warning"] = "karpenter_mode enabled; no scaling operations performed"
        return result

    eks = eks_client or boto3.client("eks")
    ssm = ssm_client or boto3.client("ssm")
    ssm_path = ctx["state_ssm_path"].rstrip("/")

    cluster_names = _list_all_clusters(eks)

    for cluster_name in cluster_names:
        try:
            _process_cluster(eks, ssm, ctx, cluster_name, ssm_path, result)
        except Exception as e:
            logger.error("Failed to process EKS cluster %s: %s", cluster_name, e)
            result["errors"].append({
                "cluster": cluster_name,
                "nodegroup": "*",
                "error": str(e),
            })

    return result


# ---------------------------------------------------------------------------
# Cluster / nodegroup processing
# ---------------------------------------------------------------------------


def _process_cluster(eks, ssm, ctx, cluster_name, ssm_path, result):
    """Discover and process all managed node groups in a single cluster."""
    nodegroup_names = _list_all_nodegroups(eks, cluster_name)

    for ng_name in nodegroup_names:
        _process_nodegroup(eks, ssm, ctx, cluster_name, ng_name, ssm_path, result)


def _process_nodegroup(eks, ssm, ctx, cluster_name, ng_name, ssm_path, result):
    """Evaluate and action a single EKS managed node group."""
    action = ctx["action"]
    managed_key, managed_val = ctx["managed_tag"]
    exclude_key, exclude_val = ctx["exclude_tag"]

    try:
        resp = eks.describe_nodegroup(clusterName=cluster_name, nodegroupName=ng_name)
        ng = resp["nodegroup"]

        # EKS nodegroup tags are a flat dict, not a list
        tags = ng.get("tags", {})

        if tags.get(managed_key) != managed_val:
            return

        if tags.get(exclude_key) == exclude_val:
            result["skipped"].append({
                "cluster": cluster_name,
                "nodegroup": ng_name,
                "reason": "excluded",
            })
            logger.info("Skipped excluded EKS node group %s/%s", cluster_name, ng_name)
            return

        scaling = ng.get("scalingConfig", {})

        if action == "stop":
            _stop_nodegroup(eks, ssm, cluster_name, ng_name, scaling, ssm_path, result)
        elif action == "start":
            _start_nodegroup(eks, ssm, cluster_name, ng_name, scaling, ssm_path, result)

    except Exception as e:
        logger.error("Failed to %s EKS node group %s/%s: %s", action, cluster_name, ng_name, e)
        result["errors"].append({
            "cluster": cluster_name,
            "nodegroup": ng_name,
            "error": str(e),
        })


# ---------------------------------------------------------------------------
# Stop / Start logic
# ---------------------------------------------------------------------------


def _stop_nodegroup(eks, ssm, cluster_name, ng_name, scaling, ssm_path, result):
    """Save scaling config to SSM and scale node group to zero."""
    param_name = f"{ssm_path}/eks/{cluster_name}/{ng_name}"
    current_min = scaling.get("minSize", 0)
    current_desired = scaling.get("desiredSize", 0)
    current_max = scaling.get("maxSize", 0)

    # Save current state to SSM
    state = {"min": current_min, "desired": current_desired}
    ssm.put_parameter(
        Name=param_name,
        Value=json.dumps(state),
        Type="String",
        Overwrite=True,
    )
    logger.info(
        "Saved scaling config (min=%d, desired=%d) for %s/%s to SSM at %s",
        current_min, current_desired, cluster_name, ng_name, param_name,
    )

    # Scale to zero
    eks.update_nodegroup_config(
        clusterName=cluster_name,
        nodegroupName=ng_name,
        scalingConfig={"minSize": 0, "desiredSize": 0, "maxSize": current_max},
    )

    result["actioned"].append({
        "cluster": cluster_name,
        "nodegroup": ng_name,
        "previous_desired": current_desired,
        "new_desired": 0,
    })
    logger.info(
        "Stopped EKS node group %s/%s (desired %d → 0)", cluster_name, ng_name, current_desired,
    )


def _start_nodegroup(eks, ssm, cluster_name, ng_name, scaling, ssm_path, result):
    """Read saved scaling config from SSM and restore the node group."""
    param_name = f"{ssm_path}/eks/{cluster_name}/{ng_name}"
    current_max = scaling.get("maxSize", 0)

    saved_min, saved_desired = _read_saved_scaling(ssm, param_name, cluster_name, ng_name)

    # Restore scaling config
    eks.update_nodegroup_config(
        clusterName=cluster_name,
        nodegroupName=ng_name,
        scalingConfig={
            "minSize": saved_min,
            "desiredSize": saved_desired,
            "maxSize": current_max,
        },
    )

    # Delete SSM key after successful restore
    try:
        ssm.delete_parameter(Name=param_name)
        logger.info("Deleted SSM state for %s/%s", cluster_name, ng_name)
    except Exception as e:
        # Non-fatal — stale entry will be overwritten on next stop
        logger.warning("Could not delete SSM state for %s/%s: %s", cluster_name, ng_name, e)

    result["actioned"].append({
        "cluster": cluster_name,
        "nodegroup": ng_name,
        "previous_desired": 0,
        "new_desired": saved_desired,
    })
    logger.info(
        "Started EKS node group %s/%s (desired 0 → %d)", cluster_name, ng_name, saved_desired,
    )


def _read_saved_scaling(ssm, param_name, cluster_name, ng_name):
    """Read saved scaling config from SSM, returning (min, desired)."""
    try:
        resp = ssm.get_parameter(Name=param_name)
        value = resp["Parameter"]["Value"]
        state = json.loads(value)
        return state.get("min", 0), state.get("desired", 0)
    except Exception as e:
        if _is_parameter_not_found(e):
            logger.warning(
                "No saved scaling config for %s/%s — defaulting to min=1, desired=1",
                cluster_name, ng_name,
            )
            return 1, 1
        raise


# ---------------------------------------------------------------------------
# EKS discovery helpers
# ---------------------------------------------------------------------------


def _list_all_clusters(eks) -> list[str]:
    """Paginate through list_clusters to get all cluster names."""
    clusters: list[str] = []
    kwargs: dict = {}
    while True:
        resp = eks.list_clusters(**kwargs)
        clusters.extend(resp.get("clusters", []))
        token = resp.get("nextToken")
        if not token:
            break
        kwargs["nextToken"] = token
    return clusters


def _list_all_nodegroups(eks, cluster_name: str) -> list[str]:
    """Paginate through list_nodegroups for a cluster."""
    nodegroups: list[str] = []
    kwargs: dict = {"clusterName": cluster_name}
    while True:
        resp = eks.list_nodegroups(**kwargs)
        nodegroups.extend(resp.get("nodegroups", []))
        token = resp.get("nextToken")
        if not token:
            break
        kwargs["nextToken"] = token
    return nodegroups


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _is_parameter_not_found(exc: Exception) -> bool:
    """Check if a boto3 ClientError is a ParameterNotFound error."""
    try:
        code = exc.response["Error"]["Code"]
        return code == "ParameterNotFound"
    except (AttributeError, KeyError, TypeError):
        return False
