"""EC2 lifecycle handler — stop/start EC2 instances based on tags and config."""

import logging

import boto3

logger = logging.getLogger(__name__)


def handle(ctx: dict, ec2_client=None) -> dict:
    """Stop or start EC2 instances discovered by tags and/or central config.

    Args:
        ctx: Context dict with keys:
            action        – "start" or "stop"
            config_mode   – "tags" | "config" | "both"
            central_cfg   – dict (may be empty)
            managed_tag   – (key, value) tuple, e.g. ("cost:managed", "true")
            exclude_tag   – (key, value) tuple, e.g. ("cost:exclude", "true")
        ec2_client: Optional boto3 EC2 client (injected for testing).

    Returns:
        {"actioned": [...], "skipped": [...], "errors": [...]}
    """
    result = {"actioned": [], "skipped": [], "errors": []}

    try:
        ec2 = ec2_client or boto3.client("ec2")
        action = ctx["action"]
        config_mode = ctx["config_mode"]
        managed_key, managed_val = ctx["managed_tag"]
        exclude_key, exclude_val = ctx["exclude_tag"]

        # -- Step 1: Discover instances by managed tag -----------------------
        instances_by_id: dict[str, dict] = {}

        if config_mode in ("tags", "both"):
            tag_instances = _describe_by_tag(ec2, managed_key, managed_val)
            for inst in tag_instances:
                instances_by_id[inst["InstanceId"]] = inst

        # -- Step 2: Merge config-listed instances ---------------------------
        if config_mode in ("config", "both"):
            config_ids = _config_instance_ids(ctx.get("central_cfg", {}))
            # Only fetch IDs we haven't already discovered via tags
            new_ids = [iid for iid in config_ids if iid not in instances_by_id]
            if new_ids:
                cfg_instances = _describe_by_ids(ec2, new_ids)
                for inst in cfg_instances:
                    instances_by_id[inst["InstanceId"]] = inst

        # -- Step 3: Filter out excluded instances ---------------------------
        eligible = {
            iid: inst
            for iid, inst in instances_by_id.items()
            if not _has_tag(inst, exclude_key, exclude_val)
        }

        # -- Step 4: Perform action on each instance -------------------------
        for instance_id, inst in eligible.items():
            _process_instance(ec2, action, instance_id, inst, result)

    except Exception as e:
        logger.error("EC2 handler top-level error: %s", e)

    return result


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _process_instance(ec2, action: str, instance_id: str, inst: dict, result: dict):
    """Perform the start/stop action on a single instance, updating *result* in place."""
    try:
        state = inst["State"]["Name"]
        if action == "stop" and state == "running":
            ec2.stop_instances(InstanceIds=[instance_id])
            result["actioned"].append(instance_id)
            logger.info("Stopped instance %s", instance_id)
        elif action == "start" and state == "stopped":
            ec2.start_instances(InstanceIds=[instance_id])
            result["actioned"].append(instance_id)
            logger.info("Started instance %s", instance_id)
        else:
            result["skipped"].append(instance_id)
            logger.info("Skipped instance %s (state=%s)", instance_id, state)
    except Exception as e:
        logger.error("Failed to %s instance %s: %s", action, instance_id, e)
        result["errors"].append({"id": instance_id, "error": str(e)})


def _describe_by_tag(ec2, tag_key: str, tag_value: str) -> list[dict]:
    """Describe EC2 instances filtered by a single tag key/value pair."""
    response = ec2.describe_instances(
        Filters=[{"Name": f"tag:{tag_key}", "Values": [tag_value]}]
    )
    instances = []
    for reservation in response.get("Reservations", []):
        instances.extend(reservation.get("Instances", []))
    return instances


def _describe_by_ids(ec2, instance_ids: list[str]) -> list[dict]:
    """Describe EC2 instances by explicit IDs, returning whatever AWS finds."""
    if not instance_ids:
        return []
    response = ec2.describe_instances(InstanceIds=instance_ids)
    instances = []
    for reservation in response.get("Reservations", []):
        instances.extend(reservation.get("Instances", []))
    return instances


def _config_instance_ids(central_cfg: dict) -> list[str]:
    """Extract EC2 instance IDs from the central config, if present."""
    try:
        return central_cfg["resources"]["ec2"]["instance_ids"]
    except (KeyError, TypeError):
        return []


def _has_tag(instance: dict, tag_key: str, tag_value: str) -> bool:
    """Check whether an instance carries a specific tag key/value."""
    for tag in instance.get("Tags", []):
        if tag.get("Key") == tag_key and tag.get("Value") == tag_value:
            return True
    return False
