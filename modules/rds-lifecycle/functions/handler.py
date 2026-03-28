"""RDS/Aurora lifecycle handler — stop/start RDS instances and Aurora clusters.

Handles three concerns:
1. RDS instance stop/start by managed tag
2. Aurora cluster stop/start with SSM state tracking
3. Aurora 7-day re-stop for auto-restarted clusters
"""

import json
import logging
from datetime import datetime, timezone

import boto3

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def handle(ctx: dict, rds_client=None, ssm_client=None) -> dict:
    """Stop or start RDS instances and Aurora clusters.

    Args:
        ctx: Context dict with keys:
            action        – "start" or "stop"
            config_mode   – "tags" | "config" | "both"
            central_cfg   – dict (may be empty)
            managed_tag   – (key, value) tuple
            exclude_tag   – (key, value) tuple
            state_ssm_path– str, e.g. "/cost-governance/state/"
        rds_client: Optional boto3 RDS client (injected for testing).
        ssm_client: Optional boto3 SSM client (injected for testing).

    Returns:
        {
          "instances": {"actioned": [...], "skipped": [...], "errors": [...]},
          "clusters":  {"actioned": [...], "skipped": [...], "errors": [...]}
        }
    """
    result = {
        "instances": {"actioned": [], "skipped": [], "errors": []},
        "clusters": {"actioned": [], "skipped": [], "errors": []},
    }

    rds = rds_client or boto3.client("rds")
    ssm = ssm_client or boto3.client("ssm")

    action = ctx["action"]

    # -- RDS instances -------------------------------------------------------
    try:
        _handle_instances(rds, ctx, result["instances"])
    except Exception as e:
        logger.error("RDS instance discovery error: %s", e)

    # -- Aurora clusters -----------------------------------------------------
    try:
        _handle_clusters(rds, ssm, ctx, result["clusters"])
    except Exception as e:
        logger.error("Aurora cluster discovery error: %s", e)

    # -- Aurora re-stop check (only on stop action) --------------------------
    if action == "stop":
        try:
            restop_result = check_aurora_restop(ctx, rds, ssm)
            # Merge re-stop results into clusters
            result["clusters"]["actioned"].extend(restop_result.get("actioned", []))
            result["clusters"]["skipped"].extend(restop_result.get("skipped", []))
            result["clusters"]["errors"].extend(restop_result.get("errors", []))
        except Exception as e:
            logger.error("Aurora re-stop check error: %s", e)

    return result


# ---------------------------------------------------------------------------
# RDS Instance Logic (Task 3.2)
# ---------------------------------------------------------------------------


def _handle_instances(rds, ctx: dict, result: dict):
    """Discover and action RDS instances by managed/exclude tags."""
    action = ctx["action"]
    managed_key, managed_val = ctx["managed_tag"]
    exclude_key, exclude_val = ctx["exclude_tag"]

    instances = _describe_all_instances(rds)

    for inst in instances:
        db_id = inst["DBInstanceIdentifier"]
        arn = inst["DBInstanceArn"]

        try:
            tags = _get_instance_tags(rds, arn)

            if not _has_tag(tags, managed_key, managed_val):
                continue
            if _has_tag(tags, exclude_key, exclude_val):
                result["skipped"].append(db_id)
                logger.info("Skipped excluded RDS instance %s", db_id)
                continue

            status = inst["DBInstanceStatus"]
            _action_instance(rds, action, db_id, status, result)
        except Exception as e:
            logger.error("Failed to process RDS instance %s: %s", db_id, e)
            result["errors"].append({"id": db_id, "error": str(e)})


def _action_instance(rds, action: str, db_id: str, status: str, result: dict):
    """Perform stop/start on a single RDS instance."""
    if action == "stop" and status == "available":
        rds.stop_db_instance(DBInstanceIdentifier=db_id)
        result["actioned"].append(db_id)
        logger.info("Stopped RDS instance %s", db_id)
    elif action == "start" and status == "stopped":
        rds.start_db_instance(DBInstanceIdentifier=db_id)
        result["actioned"].append(db_id)
        logger.info("Started RDS instance %s", db_id)
    else:
        result["skipped"].append(db_id)
        logger.info("Skipped RDS instance %s (status=%s, action=%s)", db_id, status, action)


def _describe_all_instances(rds) -> list[dict]:
    """Paginate through describe_db_instances."""
    instances = []
    kwargs = {}
    while True:
        resp = rds.describe_db_instances(**kwargs)
        instances.extend(resp.get("DBInstances", []))
        marker = resp.get("Marker")
        if not marker:
            break
        kwargs["Marker"] = marker
    return instances


def _get_instance_tags(rds, arn: str) -> list[dict]:
    """Fetch tags for an RDS resource by ARN."""
    resp = rds.list_tags_for_resource(ResourceName=arn)
    return resp.get("TagList", [])


# ---------------------------------------------------------------------------
# Aurora Cluster Logic (Task 3.3)
# ---------------------------------------------------------------------------


def _handle_clusters(rds, ssm, ctx: dict, result: dict):
    """Discover and action Aurora clusters by managed/exclude tags with SSM state."""
    action = ctx["action"]
    managed_key, managed_val = ctx["managed_tag"]
    exclude_key, exclude_val = ctx["exclude_tag"]
    ssm_path = ctx["state_ssm_path"].rstrip("/")

    clusters = _describe_all_clusters(rds)

    for cluster in clusters:
        cluster_id = cluster["DBClusterIdentifier"]
        cluster_arn = cluster["DBClusterArn"]
        tag_list = cluster.get("TagList", [])

        try:
            if not _has_tag(tag_list, managed_key, managed_val):
                continue
            if _has_tag(tag_list, exclude_key, exclude_val):
                result["skipped"].append(cluster_id)
                logger.info("Skipped excluded Aurora cluster %s", cluster_id)
                continue

            status = cluster["Status"]
            _action_cluster(rds, ssm, action, cluster_id, cluster_arn, status, ssm_path, result)
        except Exception as e:
            logger.error("Failed to process Aurora cluster %s: %s", cluster_id, e)
            result["errors"].append({"id": cluster_id, "error": str(e)})


def _action_cluster(rds, ssm, action: str, cluster_id: str, cluster_arn: str,
                    status: str, ssm_path: str, result: dict):
    """Perform stop/start on a single Aurora cluster with SSM state tracking."""
    if action == "stop" and status == "available":
        rds.stop_db_cluster(DBClusterIdentifier=cluster_id)
        _write_cluster_state(ssm, ssm_path, cluster_id, cluster_arn)
        result["actioned"].append(cluster_id)
        logger.info("Stopped Aurora cluster %s", cluster_id)
    elif action == "start" and status == "stopped":
        rds.start_db_cluster(DBClusterIdentifier=cluster_id)
        _delete_cluster_state(ssm, ssm_path, cluster_id)
        result["actioned"].append(cluster_id)
        logger.info("Started Aurora cluster %s", cluster_id)
    else:
        result["skipped"].append(cluster_id)
        logger.info("Skipped Aurora cluster %s (status=%s, action=%s)", cluster_id, status, action)


def _describe_all_clusters(rds) -> list[dict]:
    """Paginate through describe_db_clusters."""
    clusters = []
    kwargs = {}
    while True:
        resp = rds.describe_db_clusters(**kwargs)
        clusters.extend(resp.get("DBClusters", []))
        marker = resp.get("Marker")
        if not marker:
            break
        kwargs["Marker"] = marker
    return clusters


def _write_cluster_state(ssm, ssm_path: str, cluster_id: str, cluster_arn: str):
    """Write Aurora cluster stop state to SSM."""
    param_name = f"{ssm_path}/aurora/{cluster_id}"
    state = {
        "arn": cluster_arn,
        "stopped_at": datetime.now(timezone.utc).isoformat(),
    }
    ssm.put_parameter(
        Name=param_name,
        Value=json.dumps(state),
        Type="String",
        Overwrite=True,
    )
    logger.info("Wrote SSM state for Aurora cluster %s at %s", cluster_id, param_name)


def _delete_cluster_state(ssm, ssm_path: str, cluster_id: str):
    """Delete Aurora cluster state from SSM after start."""
    param_name = f"{ssm_path}/aurora/{cluster_id}"
    try:
        ssm.delete_parameter(Name=param_name)
        logger.info("Deleted SSM state for Aurora cluster %s", cluster_id)
    except Exception as e:
        # Non-fatal — stale entry will be overwritten on next stop
        logger.warning("Could not delete SSM state for cluster %s: %s", cluster_id, e)


# ---------------------------------------------------------------------------
# Aurora 7-Day Re-Stop Logic (Task 3.4)
# ---------------------------------------------------------------------------


def check_aurora_restop(ctx: dict, rds_client=None, ssm_client=None) -> dict:
    """Check for Aurora clusters that AWS auto-restarted and re-stop them.

    Reads SSM entries under {state_ssm_path}aurora/ to find clusters that
    were intentionally stopped. If a cluster is now 'available' (AWS restarted
    it), stop it again. If stopped > 6 days, log a warning.

    Args:
        ctx: Handler context dict.
        rds_client: Optional boto3 RDS client.
        ssm_client: Optional boto3 SSM client.

    Returns:
        {"actioned": [...], "skipped": [...], "errors": [...]}
    """
    result = {"actioned": [], "skipped": [], "errors": []}

    rds = rds_client or boto3.client("rds")
    ssm = ssm_client or boto3.client("ssm")
    ssm_path = ctx["state_ssm_path"].rstrip("/")
    aurora_path = f"{ssm_path}/aurora/"

    # Step 1: Read all SSM parameters under the aurora path
    try:
        params = _get_all_aurora_state(ssm, aurora_path)
    except Exception as e:
        logger.error("Failed to read Aurora SSM state: %s", e)
        return result

    if not params:
        return result

    now = datetime.now(timezone.utc)

    for param in params:
        param_name = param["Name"]
        # Extract cluster_id from the parameter name
        cluster_id = param_name.rsplit("/", 1)[-1]

        try:
            state = json.loads(param["Value"])
            cluster_arn = state.get("arn", "")
            stopped_at_str = state.get("stopped_at", "")

            # Parse stopped_at timestamp
            stopped_at = _parse_iso_timestamp(stopped_at_str)

            # Step 2: Check how long the cluster has been stopped
            if stopped_at:
                days_stopped = (now - stopped_at).total_seconds() / 86400
                if days_stopped > 6:
                    logger.warning(
                        "Aurora cluster %s has been stopped for %.1f days — "
                        "approaching 7-day auto-restart limit",
                        cluster_id, days_stopped,
                    )

            # Step 3: Describe the cluster to check current status
            current_status = _get_cluster_status(rds, ssm, cluster_id, param_name)
            if current_status is None:
                continue

            # Step 4: Act based on current status
            _process_restop_cluster(
                rds, ssm, cluster_id, cluster_arn, current_status,
                param_name, now, result,
            )

        except Exception as e:
            logger.error("Failed to process Aurora re-stop for %s: %s", cluster_id, e)
            result["errors"].append({"id": cluster_id, "error": str(e)})

    return result


def _get_cluster_status(rds, ssm, cluster_id: str, param_name: str) -> str | None:
    """Describe a cluster and return its status, or None if it no longer exists."""
    try:
        resp = rds.describe_db_clusters(DBClusterIdentifier=cluster_id)
        clusters = resp.get("DBClusters", [])
    except Exception as e:
        if _is_not_found_error(e):
            logger.warning(
                "Aurora cluster %s no longer exists — cleaning up stale SSM entry",
                cluster_id,
            )
            _safe_delete_parameter(ssm, param_name)
            return None
        raise

    if not clusters:
        logger.warning(
            "Aurora cluster %s not found — cleaning up stale SSM entry",
            cluster_id,
        )
        _safe_delete_parameter(ssm, param_name)
        return None

    return clusters[0]["Status"]


def _process_restop_cluster(rds, ssm, cluster_id: str, cluster_arn: str,
                            current_status: str, param_name: str,
                            now: datetime, result: dict):
    """Handle a single cluster during the re-stop check."""
    if current_status == "available":
        rds.stop_db_cluster(DBClusterIdentifier=cluster_id)
        new_state = {"arn": cluster_arn, "stopped_at": now.isoformat()}
        ssm.put_parameter(
            Name=param_name,
            Value=json.dumps(new_state),
            Type="String",
            Overwrite=True,
        )
        result["actioned"].append(cluster_id)
        logger.info("Re-stopped Aurora cluster %s (was auto-restarted by AWS)", cluster_id)
    elif current_status == "stopped":
        result["skipped"].append(cluster_id)
        logger.info("Aurora cluster %s still stopped, no action needed", cluster_id)
    else:
        # Transitional states: starting, stopping, etc.
        result["skipped"].append(cluster_id)
        logger.info(
            "Skipped Aurora cluster %s during re-stop check (status=%s)",
            cluster_id, current_status,
        )


def _get_all_aurora_state(ssm, aurora_path: str) -> list[dict]:
    """Read all SSM parameters under the aurora state path."""
    resp = ssm.get_parameters_by_path(Path=aurora_path, Recursive=True)
    return resp.get("Parameters", [])


def _parse_iso_timestamp(ts_str: str) -> datetime | None:
    """Parse an ISO 8601 timestamp string, returning None on failure."""
    if not ts_str:
        return None
    try:
        return datetime.fromisoformat(ts_str)
    except (ValueError, TypeError):
        logger.warning("Could not parse timestamp: %s", ts_str)
        return None


def _is_not_found_error(exc: Exception) -> bool:
    """Check if a boto3 ClientError is a not-found error."""
    try:
        code = exc.response["Error"]["Code"]
        return code in ("DBClusterNotFoundFault", "DBClusterNotFound")
    except (AttributeError, KeyError, TypeError):
        return False


def _safe_delete_parameter(ssm, param_name: str):
    """Delete an SSM parameter, ignoring errors."""
    try:
        ssm.delete_parameter(Name=param_name)
    except Exception as e:
        logger.warning("Could not delete stale SSM parameter %s: %s", param_name, e)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _has_tag(tags: list[dict], key: str, value: str) -> bool:
    """Check whether a tag list contains a specific key/value pair."""
    for tag in tags:
        if tag.get("Key") == key and tag.get("Value") == value:
            return True
    return False
