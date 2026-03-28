"""Shared pytest fixtures for cost-governance lifecycle handler tests."""

import pytest
from unittest.mock import MagicMock


# ---------------------------------------------------------------------------
# In-memory SSM mock store
# ---------------------------------------------------------------------------

class SSMStore:
    """Dict-backed mock of SSM Parameter Store supporting put/get/delete/get_by_path."""

    def __init__(self):
        self._store: dict[str, dict] = {}

    def put_parameter(self, **kwargs):
        name = kwargs["Name"]
        self._store[name] = {
            "Name": name,
            "Value": kwargs["Value"],
            "Type": kwargs.get("Type", "String"),
        }
        return {"Version": 1}

    def get_parameter(self, **kwargs):
        name = kwargs["Name"]
        if name not in self._store:
            error = MagicMock()
            error.response = {"Error": {"Code": "ParameterNotFound"}}
            raise self._make_client_error("ParameterNotFound", "GetParameter")
        return {"Parameter": self._store[name]}

    def delete_parameter(self, **kwargs):
        name = kwargs["Name"]
        if name not in self._store:
            raise self._make_client_error("ParameterNotFound", "DeleteParameter")
        del self._store[name]
        return {}

    def get_parameters_by_path(self, **kwargs):
        path = kwargs["Path"]
        recursive = kwargs.get("Recursive", False)
        params = []
        for key, val in self._store.items():
            if recursive and key.startswith(path):
                params.append(val)
            elif not recursive and self._parent_path(key) == path.rstrip("/"):
                params.append(val)
        return {"Parameters": params}

    # -- helpers --

    @staticmethod
    def _parent_path(key: str) -> str:
        return key.rsplit("/", 1)[0]

    @staticmethod
    def _make_client_error(code: str, operation: str):
        from botocore.exceptions import ClientError

        return ClientError(
            {"Error": {"Code": code, "Message": f"{code}"}},
            operation,
        )

    def reset(self):
        self._store.clear()

    @property
    def data(self) -> dict:
        """Direct access to the backing dict for test assertions."""
        return dict(self._store)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def ssm_store():
    """Return a fresh in-memory SSM store."""
    return SSMStore()


@pytest.fixture()
def mock_clients(ssm_store):
    """Factory that creates a dict of mock boto3 service clients.

    The SSM client is wired to the in-memory *ssm_store* so that
    put/get/delete/get_by_path calls behave realistically.
    """
    ec2 = MagicMock(name="ec2_client")
    rds = MagicMock(name="rds_client")
    ecs = MagicMock(name="ecs_client")
    eks = MagicMock(name="eks_client")
    logs = MagicMock(name="logs_client")

    ssm = MagicMock(name="ssm_client")
    ssm.put_parameter.side_effect = ssm_store.put_parameter
    ssm.get_parameter.side_effect = ssm_store.get_parameter
    ssm.delete_parameter.side_effect = ssm_store.delete_parameter
    ssm.get_parameters_by_path.side_effect = ssm_store.get_parameters_by_path

    return {
        "ec2": ec2,
        "rds": rds,
        "ecs": ecs,
        "eks": eks,
        "logs": logs,
        "ssm": ssm,
    }


@pytest.fixture()
def base_ctx():
    """Factory fixture that returns a valid handler context dict.

    Call with overrides:  ``base_ctx(action="start", config_mode="both")``
    """

    def _make(**overrides):
        ctx = {
            "action": "stop",
            "config_mode": "tags",
            "central_cfg": {},
            "managed_tag": ("cost:managed", "true"),
            "exclude_tag": ("cost:exclude", "true"),
            "state_ssm_path": "/cost-governance/state/",
        }
        ctx.update(overrides)
        return ctx

    return _make
