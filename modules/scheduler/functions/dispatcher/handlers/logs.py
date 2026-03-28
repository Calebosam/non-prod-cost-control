"""CloudWatch Log Hygiene handler — apply retention policies to log groups.

Discovers CloudWatch log groups by managed tag, applies retention policies
based on per-group tag overrides or a default value, and optionally sweeps
untagged log groups when sweep_untagged is enabled.
"""

import logging

import boto3

logger = logging.getLogger(__name__)

# Valid CloudWatch Logs retention values (in days)
VALID_RETENTION_DAYS = frozenset({
    1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180,
    365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653,
})


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def handle(ctx: dict, logs_client=None) -> dict:
    """Apply retention policies to CloudWatch log groups.

    Args:
        ctx: Context dict with keys:
            action              – "start" or "stop" (ignored for log hygiene)
            config_mode         – "tags" | "config" | "both"
            central_cfg         – dict (may be empty)
            managed_tag         – (key, value) tuple
            exclude_tag         – (key, value) tuple
            state_ssm_path      – str
            default_retention_days – int
            sweep_untagged      – bool

    Returns:
        {"updated_count": int, "skipped": [...], "errors": [...]}
    """
    result: dict = {"updated_count": 0, "skipped": [], "errors": []}

    logs = logs_client or boto3.client("logs")
    default_retention = ctx.get("default_retention_days", 7)
    sweep_untagged = ctx.get("sweep_untagged", False)
    managed_key, managed_val = ctx["managed_tag"]
    exclude_key, exclude_val = ctx["exclude_tag"]

    log_groups = _describe_all_log_groups(logs)

    for lg in log_groups:
        lg_name = lg["logGroupName"]
        lg_arn = lg.get("arn", "")
        try:
            tags = _get_tags(logs, lg_arn)
            _process_log_group(
                logs, lg_name, tags,
                managed_key, managed_val,
                exclude_key, exclude_val,
                default_retention, sweep_untagged,
                result,
            )
        except Exception as e:
            logger.error("Failed to process log group %s: %s", lg_name, e)
            result["errors"].append({"logGroupName": lg_name, "error": str(e)})

    return result


# ---------------------------------------------------------------------------
# Log group processing
# ---------------------------------------------------------------------------


def _process_log_group(
    logs, lg_name, tags,
    managed_key, managed_val,
    exclude_key, exclude_val,
    default_retention, sweep_untagged,
    result,
):
    """Evaluate a single log group and apply retention if appropriate."""

    # Exclude tag takes priority
    if tags.get(exclude_key) == exclude_val:
        result["skipped"].append(lg_name)
        logger.info("Skipped excluded log group %s", lg_name)
        return

    is_managed = tags.get(managed_key) == managed_val
    has_no_tags = len(tags) == 0

    if is_managed:
        retention = _resolve_retention(tags, default_retention, lg_name)
        _apply_retention(logs, lg_name, retention, result)
        return

    if has_no_tags and sweep_untagged:
        _apply_retention(logs, lg_name, default_retention, result)
        return

    if has_no_tags and not sweep_untagged:
        result["skipped"].append(lg_name)
        logger.info("Skipped untagged log group %s (sweep_untagged=false)", lg_name)

    # Log group has tags but is not managed and not excluded — skip silently


def _resolve_retention(tags: dict, default_retention: int, lg_name: str) -> int:
    """Determine the retention days for a managed log group.

    Uses the ``cost:log-retention-days`` tag if present and valid,
    otherwise falls back to *default_retention*.
    """
    override = tags.get("cost:log-retention-days")
    if override is not None:
        try:
            days = int(override)
            if days in VALID_RETENTION_DAYS:
                return days
            logger.warning(
                "Invalid retention value %d for log group %s — using default %d",
                days, lg_name, default_retention,
            )
        except (ValueError, TypeError):
            logger.warning(
                "Non-numeric retention tag '%s' for log group %s — using default %d",
                override, lg_name, default_retention,
            )
    return default_retention


def _apply_retention(logs, lg_name: str, retention_days: int, result: dict):
    """Call put_retention_policy and update the result counters."""
    logs.put_retention_policy(
        logGroupName=lg_name,
        retentionInDays=retention_days,
    )
    result["updated_count"] += 1
    logger.info("Applied %d-day retention to log group %s", retention_days, lg_name)


# ---------------------------------------------------------------------------
# Discovery helpers
# ---------------------------------------------------------------------------


def _describe_all_log_groups(logs) -> list[dict]:
    """Paginate through describe_log_groups to get all log groups."""
    log_groups: list[dict] = []
    kwargs: dict = {}
    while True:
        resp = logs.describe_log_groups(**kwargs)
        log_groups.extend(resp.get("logGroups", []))
        token = resp.get("nextToken")
        if not token:
            break
        kwargs["nextToken"] = token
    return log_groups


def _get_tags(logs, log_group_arn: str) -> dict:
    """Get tags for a log group. Returns a flat dict {key: value}."""
    try:
        resp = logs.list_tags_for_resource(resourceArn=log_group_arn)
        return resp.get("tags", {})
    except Exception as e:
        logger.warning("Could not list tags for %s: %s", log_group_arn, e)
        return {}
