"""ECS service lifecycle handler — scale services to zero on stop, restore on start.

Discovers ECS services across all clusters by managed tag, saves desiredCount
to SSM Parameter Store before scaling to zero, and restores from SSM on start.
"""

import logging

import boto3

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def handle(ctx: dict, ecs_client=None, ssm_client=None) -> dict:
    """Stop or start ECS services by scaling desiredCount.

    Args:
        ctx: Context dict with keys:
            action        – "start" or "stop"
            config_mode   – "tags" | "config" | "both"
            central_cfg   – dict (may be empty)
            managed_tag   – (key, value) tuple
            exclude_tag   – (key, value) tuple
            state_ssm_path– str, e.g. "/cost-governance/state/"
        ecs_client: Optional boto3 ECS client (injected for testing).
        ssm_client: Optional boto3 SSM client (injected for testing).

    Returns:
        {"actioned": [{cluster, service, previous_count, new_count}, ...],
         "skipped": [...],
         "errors": [...]}
    """
    result = {"actioned": [], "skipped": [], "errors": []}

    ecs = ecs_client or boto3.client("ecs")
    ssm = ssm_client or boto3.client("ssm")

    ssm_path = ctx["state_ssm_path"].rstrip("/")

    # Discover all clusters and process each one
    cluster_arns = _list_all_clusters(ecs)

    for cluster_arn in cluster_arns:
        cluster_name = cluster_arn.rsplit("/", 1)[-1]
        try:
            _process_cluster(ecs, ssm, ctx, cluster_arn, cluster_name, ssm_path, result)
        except Exception as e:
            logger.error("Failed to process cluster %s: %s", cluster_name, e)
            result["errors"].append({
                "cluster": cluster_name,
                "service": "*",
                "error": str(e),
            })

    return result

def _process_cluster(ecs, ssm, ctx, cluster_arn, cluster_name, ssm_path, result):
    """Discover and process all services in a single cluster."""
    service_arns = _list_all_services(ecs, cluster_arn)
    if not service_arns:
        return

    services = _describe_services_batched(ecs, cluster_arn, service_arns)

    for svc in services:
        _process_service(ecs, ssm, ctx, cluster_arn, cluster_name, svc, ssm_path, result)


def _process_service(ecs, ssm, ctx, cluster_arn, cluster_name, svc, ssm_path, result):
    """Evaluate and action a single ECS service."""
    action = ctx["action"]
    managed_key, managed_val = ctx["managed_tag"]
    exclude_key, exclude_val = ctx["exclude_tag"]

    svc_name = svc["serviceName"]
    svc_arn = svc["serviceArn"]
    tags = svc.get("tags", [])

    try:
        # ECS tags use lowercase key/value
        if not _has_tag(tags, managed_key, managed_val):
            return
        if _has_tag(tags, exclude_key, exclude_val):
            result["skipped"].append(
                {"cluster": cluster_name, "service": svc_name, "reason": "excluded"}
            )
            logger.info("Skipped excluded ECS service %s/%s", cluster_name, svc_name)
            return

        desired_count = svc.get("desiredCount", 0)

        if action == "stop":
            _stop_service(ecs, ssm, cluster_arn, cluster_name, svc_arn, svc_name, desired_count, ssm_path, result)
        elif action == "start":
            _start_service(ecs, ssm, cluster_arn, cluster_name, svc_arn, svc_name, ssm_path, result)

    except Exception as e:
        logger.error("Failed to %s ECS service %s/%s: %s", action, cluster_name, svc_name, e)
        result["errors"].append({
            "cluster": cluster_name,
            "service": svc_name,
            "error": str(e),
        })


# ---------------------------------------------------------------------------
# Stop / Start logic
# ---------------------------------------------------------------------------


def _stop_service(ecs, ssm, cluster_arn, cluster_name, svc_arn, svc_name,
                  desired_count, ssm_path, result):
    """Save desiredCount to SSM and scale service to zero."""
    param_name = f"{ssm_path}/ecs/{cluster_name}/{svc_name}"

    # Save current desiredCount to SSM
    ssm.put_parameter(
        Name=param_name,
        Value=str(desired_count),
        Type="String",
        Overwrite=True,
    )
    logger.info("Saved desiredCount=%d for %s/%s to SSM at %s",
                desired_count, cluster_name, svc_name, param_name)

    # Scale to zero
    ecs.update_service(
        cluster=cluster_arn,
        service=svc_arn,
        desiredCount=0,
    )

    result["actioned"].append({
        "cluster": cluster_name,
        "service": svc_name,
        "previous_count": desired_count,
        "new_count": 0,
    })
    logger.info("Stopped ECS service %s/%s (desiredCount %d → 0)",
                cluster_name, svc_name, desired_count)


def _start_service(ecs, ssm, cluster_arn, cluster_name, svc_arn, svc_name,
                   ssm_path, result):
    """Read saved desiredCount from SSM and restore the service."""
    param_name = f"{ssm_path}/ecs/{cluster_name}/{svc_name}"

    saved_count = _read_saved_count(ssm, param_name, cluster_name, svc_name)

    # Restore desired count
    ecs.update_service(
        cluster=cluster_arn,
        service=svc_arn,
        desiredCount=saved_count,
    )

    # Delete SSM key after successful restore
    try:
        ssm.delete_parameter(Name=param_name)
        logger.info("Deleted SSM state for %s/%s", cluster_name, svc_name)
    except Exception as e:
        # Non-fatal — stale entry will be overwritten on next stop
        logger.warning("Could not delete SSM state for %s/%s: %s",
                       cluster_name, svc_name, e)

    result["actioned"].append({
        "cluster": cluster_name,
        "service": svc_name,
        "previous_count": 0,
        "new_count": saved_count,
    })
    logger.info("Started ECS service %s/%s (desiredCount 0 → %d)",
                cluster_name, svc_name, saved_count)


def _read_saved_count(ssm, param_name, cluster_name, svc_name):
    """Read saved desiredCount from SSM, defaulting to 1 if missing."""
    try:
        resp = ssm.get_parameter(Name=param_name)
        value = resp["Parameter"]["Value"]
        return int(value)
    except Exception as e:
        # Check if it's a ParameterNotFound error
        if _is_parameter_not_found(e):
            logger.warning(
                "No saved desiredCount for %s/%s — defaulting to 1",
                cluster_name, svc_name,
            )
            return 1
        raise


# ---------------------------------------------------------------------------
# ECS discovery helpers
# ---------------------------------------------------------------------------


def _list_all_clusters(ecs) -> list[str]:
    """Paginate through list_clusters to get all cluster ARNs."""
    cluster_arns = []
    kwargs = {}
    while True:
        resp = ecs.list_clusters(**kwargs)
        cluster_arns.extend(resp.get("clusterArns", []))
        token = resp.get("nextToken")
        if not token:
            break
        kwargs["nextToken"] = token
    return cluster_arns


def _list_all_services(ecs, cluster_arn: str) -> list[str]:
    """Paginate through list_services for a cluster."""
    service_arns = []
    kwargs = {"cluster": cluster_arn}
    while True:
        resp = ecs.list_services(**kwargs)
        service_arns.extend(resp.get("serviceArns", []))
        token = resp.get("nextToken")
        if not token:
            break
        kwargs["nextToken"] = token
    return service_arns


def _describe_services_batched(ecs, cluster_arn: str, service_arns: list[str]) -> list[dict]:
    """Describe services in batches of 10 (ECS API limit)."""
    all_services = []
    for i in range(0, len(service_arns), 10):
        batch = service_arns[i:i + 10]
        resp = ecs.describe_services(
            cluster=cluster_arn,
            services=batch,
            include=["TAGS"],
        )
        all_services.extend(resp.get("services", []))
    return all_services


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _has_tag(tags: list[dict], key: str, value: str) -> bool:
    """Check whether an ECS tag list contains a specific key/value pair.

    Note: ECS tags use lowercase ``key``/``value`` (not ``Key``/``Value``).
    """
    for tag in tags:
        if tag.get("key") == key and tag.get("value") == value:
            return True
    return False


def _is_parameter_not_found(exc: Exception) -> bool:
    """Check if a boto3 ClientError is a ParameterNotFound error."""
    try:
        code = exc.response["Error"]["Code"]
        return code == "ParameterNotFound"
    except (AttributeError, KeyError, TypeError):
        return False
