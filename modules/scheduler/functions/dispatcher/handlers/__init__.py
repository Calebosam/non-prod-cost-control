"""Handler registry — maps resource type strings to handler modules."""

from handlers import ec2, rds, ecs, eks, logs

HANDLER_REGISTRY = {
    "ec2": ec2,
    "rds": rds,
    "ecs": ecs,
    "eks": eks,
    "logs": logs,
}


def get_handler(resource_type: str):
    """Return the handler module for a given resource type.

    Args:
        resource_type: One of "ec2", "rds", "ecs", "eks", "logs".

    Returns:
        The handler module, which exposes a ``handle(ctx)`` function.

    Raises:
        KeyError: If the resource type is not registered.
    """
    return HANDLER_REGISTRY[resource_type]
