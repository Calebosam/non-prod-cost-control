# Design Document — Cost Governance Lifecycle

## Overview

This design describes the lifecycle handler modules that plug into the pre-existing **scheduler** module to automatically stop, start, and manage non-production AWS resources on a schedule. Five lifecycle modules are introduced:

| Module | Resource Type | Action |
|---|---|---|
| `ec2-lifecycle` | EC2 instances | Stop / Start |
| `rds-lifecycle` | RDS instances + Aurora clusters | Stop / Start + 7-day re-stop |
| `ecs-lifecycle` | ECS services | Scale to 0 / Restore desired count |
| `eks-lifecycle` | EKS managed node groups | Scale to 0 / Restore min+desired |
| `log-hygiene` | CloudWatch Log Groups | Apply retention policy (idempotent) |

Each module follows the same pattern: a Terraform module that attaches IAM permissions to the scheduler's dispatcher role, and a Python handler that the dispatcher imports and invokes. All runtime state is persisted in SSM Parameter Store. No additional Lambda functions are deployed — all handlers are bundled into the existing dispatcher Lambda zip.

### Design Goals

- **Composability**: Teams pick only the modules they need (compute-only, database-only, full-stack).
- **Tag-driven discovery**: Resources opt in via `cost:managed=true` and opt out via `cost:exclude=true`.
- **Error isolation**: A failure in one resource must not prevent processing of others.
- **Zero additional infrastructure**: SSM Parameter Store is the only state backend; no DynamoDB, no S3.
- **Single Lambda**: All handlers are bundled into the dispatcher zip to avoid Lambda sprawl.

## Architecture

### High-Level Flow

```mermaid
flowchart TD
    EB["EventBridge Cron Rules<br/>(per schedule profile)"] -->|invoke| DISP["Dispatcher Lambda"]
    DISP -->|check| SSM_OVR["SSM Override Flag"]
    SSM_OVR -->|no override| FAN["Fan-out to Handlers"]
    SSM_OVR -->|override active| SKIP["Skip — respect override TTL"]

    FAN --> EC2H["handlers/ec2.py"]
    FAN --> RDSH["handlers/rds.py"]
    FAN --> ECSH["handlers/ecs.py"]
    FAN --> EKSH["handlers/eks.py"]
    FAN --> LOGH["handlers/logs.py"]

    EC2H -->|ec2:Stop/Start| EC2["EC2 Instances"]
    RDSH -->|rds:Stop/Start| RDS["RDS Instances"]
    RDSH -->|rds:Stop/StartCluster| AURORA["Aurora Clusters"]
    RDSH -->|ssm:Put/Get/Delete| SSM_A["SSM /aurora/{id}"]
    ECSH -->|ecs:UpdateService| ECS["ECS Services"]
    ECSH -->|ssm:Put/Get/Delete| SSM_E["SSM /ecs/{cluster}/{svc}"]
    EKSH -->|autoscaling:Update| EKS["EKS Node Groups"]
    EKSH -->|ssm:Put/Get/Delete| SSM_K["SSM /eks/{cluster}/{ng}"]
    LOGH -->|logs:PutRetentionPolicy| CWL["CloudWatch Log Groups"]

    OVR["Override Lambda<br/>(Function URL)"] -->|ssm:PutParameter| SSM_OVR
```

### Deployment Architecture

```mermaid
flowchart LR
    subgraph "Terraform Root Module"
        SCH["module.scheduler<br/>(pre-existing)"]
        EC2M["module.ec2_lifecycle"]
        RDSM["module.rds_lifecycle"]
        ECSM["module.ecs_lifecycle"]
        EKSM["module.eks_lifecycle"]
        LOGM["module.log_hygiene"]
    end

    SCH -->|dispatcher_role_name| EC2M
    SCH -->|dispatcher_role_name| RDSM
    SCH -->|dispatcher_role_name| ECSM
    SCH -->|dispatcher_role_name| EKSM
    SCH -->|dispatcher_role_name| LOGM
    SCH -->|state_ssm_path| ECSM
    SCH -->|state_ssm_path| EKSM
    SCH -->|state_ssm_path| RDSM
```

Each lifecycle module receives the `dispatcher_role_name` output from the scheduler and attaches an IAM policy granting the permissions needed for its resource type. No lifecycle module creates its own Lambda — all Python handlers are bundled into the dispatcher's deployment package.

## Components and Interfaces

### Dispatcher → Handler Interface

Every handler exposes a single entry point:

```python
def handle(ctx: dict) -> dict
```

**Context Object (`ctx`) — passed by the Dispatcher:**

| Key | Type | Description |
|---|---|---|
| `action` | `str` | `"start"` or `"stop"` |
| `config_mode` | `str` | `"tags"`, `"config"`, or `"both"` |
| `central_cfg` | `dict` | Central YAML config (may be empty) |
| `managed_tag` | `tuple[str, str]` | `("cost:managed", "true")` |
| `exclude_tag` | `tuple[str, str]` | `("cost:exclude", "true")` |
| `state_ssm_path` | `str` | `/cost-governance/state/` |

**Return value — structured result dict:**

Each handler returns a dict. The exact shape varies by handler but follows a common pattern:

```python
# EC2, ECS, EKS
{"actioned": [...], "skipped": [...], "errors": [...]}

# RDS (dual-resource)
{
  "instances": {"actioned": [...], "skipped": [...], "errors": [...]},
  "clusters":  {"actioned": [...], "skipped": [...], "errors": [...]}
}

# Log Hygiene
{"updated_count": int, "skipped": [...], "errors": [...]}
```

### Terraform Module Interface (all lifecycle modules)

Each lifecycle module exposes:

| File | Purpose |
|---|---|
| `variables.tf` | Inputs: `scheduler_role_name`, `region`, `name_prefix`, `tags`, plus module-specific vars |
| `main.tf` | IAM policy attachment to the scheduler dispatcher role |
| `outputs.tf` | Module outputs (policy ARN, etc.) |
| `functions/handler.py` | Python handler — source of truth, copied into dispatcher bundle |
| `README.md` | Description, inputs table, outputs table, usage example |

### Module-Specific Variables

**rds-lifecycle** adds:
- `aurora_restop_enabled` (bool, default `true`) — deploy daily re-stop EventBridge rule
- `aurora_restop_schedule` (string, default `"cron(0 9 * * ? *)"`) — daily cron for re-stop check

**eks-lifecycle** adds:
- `karpenter_mode` (bool, default `false`) — skip ASG scaling, emit warning

**log-hygiene** adds:
- `default_retention_days` (number, default `7`)
- `sweep_untagged` (bool, default `false`)

### Handler Components

#### EC2 Handler (`handlers/ec2.py`)

1. Query EC2 instances by `managed_tag`
2. Filter out instances with `exclude_tag`
3. If `config_mode` is `config` or `both`, merge in `central_cfg.resources.ec2.instance_ids`
4. De-duplicate
5. `stop`: call `stop_instances()` for running instances; skip already-stopped
6. `start`: call `start_instances()` for stopped instances; skip already-running
7. Catch per-instance errors, return structured result

#### RDS Handler (`handlers/rds.py`)

**Instances path:**
1. `describe_db_instances()` filtered by `managed_tag`
2. Exclude `exclude_tag`
3. `stop`: only if status `available`; `start`: only if status `stopped`

**Aurora clusters path:**
1. `describe_db_clusters()` filtered by `managed_tag`
2. Exclude `exclude_tag`
3. `stop`: issue cluster-level stop, write `{arn, stopped_at}` to SSM at `/cost-governance/state/aurora/{cluster_id}`
4. `start`: issue cluster-level start, delete SSM entry

**Aurora re-stop path (daily check):**
1. Read all SSM entries under `/cost-governance/state/aurora/`
2. For each entry, describe the cluster
3. If cluster is `available` (AWS restarted it) and SSM says it was intentionally stopped → stop it again
4. If stopped duration > 6 days → log warning

#### ECS Handler (`handlers/ecs.py`)

1. `list_clusters()` → `list_services()` per cluster → `describe_services()` filtered by `managed_tag`
2. Exclude `exclude_tag`
3. `stop`: save `desiredCount` to SSM at `/cost-governance/state/ecs/{cluster}/{service}`, then `update_service(desiredCount=0)`
4. `start`: read saved count from SSM (default to `1` if missing, log warning), `update_service(desiredCount=saved)`, delete SSM key

#### EKS Handler (`handlers/eks.py`)

1. `list_clusters()` → `list_nodegroups()` per cluster → `describe_nodegroup()` filtered by `managed_tag`
2. Exclude `exclude_tag`, log skip
3. If `karpenter_mode=true` → skip all, return warning
4. `stop`: save `{minSize, desiredCapacity}` as JSON to SSM at `/cost-governance/state/eks/{cluster}/{nodegroup}`, then `update_nodegroup_config(minSize=0, desiredSize=0)`
5. `start`: read from SSM, restore `minSize` and `desiredSize`

#### Log Hygiene Handler (`handlers/logs.py`)

1. `describe_log_groups()` — paginate through all
2. For each log group:
   - If has `managed_tag`: apply retention from `cost:log-retention-days` tag or `default_retention_days`
   - If `sweep_untagged=true` and no tags: apply `default_retention_days`
   - If has `exclude_tag`: skip
3. `put_retention_policy()` — idempotent
4. Return `{updated_count, skipped, errors}`

### Lambda Packaging Strategy

All handler modules are bundled into the dispatcher Lambda zip. The directory structure inside the deployment package:

```
modules/scheduler/functions/dispatcher/
├── main.py                  # Dispatcher entry point
├── utils/
│   ├── override.py
│   └── config.py
└── handlers/
    ├── ec2.py               # ← from ec2-lifecycle/functions/handler.py
    ├── rds.py               # ← from rds-lifecycle/functions/handler.py
    ├── ecs.py               # ← from ecs-lifecycle/functions/handler.py
    ├── eks.py               # ← from eks-lifecycle/functions/handler.py
    └── logs.py              # ← from log-hygiene/functions/handler.py
```

Handler files in each lifecycle module's `functions/` directory are the source of truth. They are copied (or symlinked) into the dispatcher's `handlers/` directory during the Terraform `archive_file` step via a `local-exec` provisioner or pre-build script.

## Data Models

### SSM Parameter Store State Schema

All state is stored under the prefix `/cost-governance/state/`. Each resource type uses a sub-path:

```
/cost-governance/state/
├── aurora/
│   └── {cluster_id}          → JSON: {"arn": "...", "stopped_at": "2024-01-15T08:00:00Z"}
├── ecs/
│   └── {cluster_name}/
│       └── {service_name}    → String: "3" (previous desiredCount)
└── eks/
    └── {cluster_name}/
        └── {nodegroup_name}  → JSON: {"min": 1, "desired": 3}
```

**Notes:**
- EC2 and RDS instances do not require SSM state — their state is intrinsic (running/stopped).
- Log hygiene does not require SSM state — retention is idempotent.
- All `put_parameter` calls use `Overwrite=True`.
- State entries are deleted after successful restore on `start`.

### Handler Result Schema

**EC2 Handler Result:**
```python
{
    "actioned": ["i-abc123", "i-def456"],
    "skipped": ["i-ghi789"],       # already in desired state
    "errors": [{"id": "i-jkl012", "error": "..."}]
}
```

**RDS Handler Result:**
```python
{
    "instances": {
        "actioned": ["mydb-instance-1"],
        "skipped": ["mydb-instance-2"],
        "errors": []
    },
    "clusters": {
        "actioned": ["my-aurora-cluster"],
        "skipped": [],
        "errors": []
    }
}
```

**ECS Handler Result:**
```python
{
    "actioned": [
        {"cluster": "my-cluster", "service": "web", "previous_count": 3, "new_count": 0}
    ],
    "skipped": [],
    "errors": []
}
```

**EKS Handler Result:**
```python
{
    "actioned": [
        {"cluster": "my-cluster", "nodegroup": "workers", "previous_desired": 3, "new_desired": 0}
    ],
    "skipped": [],
    "errors": []
}
```

**Log Hygiene Handler Result:**
```python
{
    "updated_count": 42,
    "skipped": ["excluded-log-group"],
    "errors": []
}
```

### Tag Schema

| Tag Key | Values | Purpose |
|---|---|---|
| `cost:managed` | `true` | Opt resource into the framework |
| `cost:exclude` | `true` | Hard exclude from all actions |
| `cost:schedule` | `office-hours`, `extended` | Schedule profile assignment |
| `cost:log-retention-days` | `7`, `14`, `30` | Override default log retention |
| `cost:hours` | `08:00-20:00` | Custom hours (future use) |
| `cost:timezone` | IANA timezone | Per-resource timezone (future use) |

### Terraform Variable Schema (Common)

All lifecycle modules accept these base variables:

```hcl
variable "scheduler_role_name" {
  type        = string
  description = "IAM role name of the scheduler dispatcher Lambda"
}

variable "region" {
  type        = string
  description = "AWS region"
}

variable "name_prefix" {
  type        = string
  description = "Prefix for resource naming"
}

variable "tags" {
  type        = map(string)
  default     = {}
  description = "Common tags applied to all resources"
}
```

### IAM Permission Matrix

| Module | IAM Actions |
|---|---|
| ec2-lifecycle | `ec2:DescribeInstances`, `ec2:StartInstances`, `ec2:StopInstances`, `ec2:DescribeTags` |
| rds-lifecycle | `rds:DescribeDBInstances`, `rds:StopDBInstance`, `rds:StartDBInstance`, `rds:DescribeDBClusters`, `rds:StopDBCluster`, `rds:StartDBCluster`, `rds:ListTagsForResource`, `ssm:PutParameter`, `ssm:GetParameter`, `ssm:DeleteParameter` |
| ecs-lifecycle | `ecs:ListClusters`, `ecs:ListServices`, `ecs:DescribeServices`, `ecs:UpdateService`, `ecs:ListTagsForResource`, `ssm:PutParameter`, `ssm:GetParameter`, `ssm:DeleteParameter` |
| eks-lifecycle | `eks:ListClusters`, `eks:ListNodegroups`, `eks:DescribeNodegroup`, `autoscaling:UpdateAutoScalingGroup`, `autoscaling:DescribeAutoScalingGroups`, `ssm:PutParameter`, `ssm:GetParameter`, `ssm:DeleteParameter` |
| log-hygiene | `logs:DescribeLogGroups`, `logs:PutRetentionPolicy`, `logs:ListTagsForResource` |

SSM permissions for rds, ecs, and eks modules are scoped to their respective state paths (e.g., `arn:aws:ssm:*:*:parameter/cost-governance/state/ecs/*`).


## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: EC2 handler actions only eligible instances

*For any* set of EC2 instances with arbitrary tags and states, and *for any* action (`start` or `stop`), the EC2 handler SHALL only action instances that (a) carry the managed tag, (b) do not carry the exclude tag, and (c) are in the actionable state (`running` for stop, `stopped` for start). All other instances must appear in the `skipped` list or not appear at all.

**Validates: Requirements 1.1, 1.2, 1.3, 1.6**

### Property 2: EC2 config mode merges and deduplicates

*For any* set of tag-discovered instance IDs and *for any* set of config-listed instance IDs (when `config_mode` is `config` or `both`), the handler SHALL act on the union of both sets, and no instance ID shall appear more than once across the `actioned`, `skipped`, and `errors` lists combined.

**Validates: Requirements 1.4, 1.5, 17.3, 17.4**

### Property 3: RDS instance handler actions only eligible instances

*For any* set of RDS instances with arbitrary tags and statuses, and *for any* action, the RDS handler SHALL only action instances that carry the managed tag, do not carry the exclude tag, and are in the actionable status (`available` for stop, `stopped` for start). All other instances must appear in the `skipped` list.

**Validates: Requirements 3.1, 3.2, 3.3, 3.4**

### Property 4: Aurora cluster stop/start SSM state round trip

*For any* Aurora cluster that carries the managed tag and does not carry the exclude tag, stopping the cluster SHALL write `{arn, stopped_at}` to SSM at `/cost-governance/state/aurora/{cluster_id}`, and subsequently starting the same cluster SHALL delete that SSM entry. After a stop-then-start cycle, no SSM state entry for that cluster should remain.

**Validates: Requirements 4.1, 4.2, 4.3, 4.4, 4.5**

### Property 5: Aurora re-stop of auto-restarted clusters

*For any* Aurora cluster that has an SSM entry indicating it was intentionally stopped, if the cluster is found in a `running` state (AWS auto-restarted it), the re-stop handler SHALL stop the cluster again.

**Validates: Requirements 5.2, 5.3**

### Property 6: Aurora 6-day approaching-restart warning

*For any* Aurora cluster whose SSM `stopped_at` timestamp is more than 6 days ago, the handler SHALL emit a warning log message indicating the cluster is approaching the 7-day auto-restart limit.

**Validates: Requirements 5.4**

### Property 7: ECS desired count round trip

*For any* ECS service that carries the managed tag and does not carry the exclude tag, stopping SHALL save the current `desiredCount` to SSM at `/cost-governance/state/ecs/{cluster}/{service}` and set `desiredCount` to 0. Starting SHALL read the saved count from SSM, restore it, and delete the SSM key. After a stop-then-start cycle, the service's `desiredCount` should equal its original value and no SSM state entry should remain.

**Validates: Requirements 7.1, 7.2, 7.4, 7.5, 7.6, 14.1**

### Property 8: EKS scaling config round trip

*For any* EKS managed node group that carries the managed tag and does not carry the exclude tag (and `karpenter_mode` is false), stopping SHALL save `{minSize, desiredCapacity}` as JSON to SSM at `/cost-governance/state/eks/{cluster}/{nodegroup}` and set both to 0. Starting SHALL restore the original values from SSM. After a stop-then-start cycle, the node group's scaling config should equal its original values.

**Validates: Requirements 9.1, 9.2, 9.3, 9.4, 14.2**

### Property 9: EKS karpenter mode skips all scaling

*For any* set of EKS node groups, when `karpenter_mode` is true, the EKS handler SHALL not perform any scaling operations and SHALL return a warning in the result. The `actioned` list must be empty.

**Validates: Requirements 9.5**

### Property 10: Log hygiene applies correct retention to managed log groups

*For any* set of log groups, the log hygiene handler SHALL apply retention to all log groups that carry the managed tag and do not carry the exclude tag. If a managed log group has a `cost:log-retention-days` tag, that value SHALL be used; otherwise `default_retention_days` SHALL be used. The `updated_count` in the result SHALL equal the number of log groups that had retention applied.

**Validates: Requirements 11.1, 11.2, 11.5, 11.6, 11.7**

### Property 11: Log hygiene sweep_untagged toggle

*For any* set of log groups that have no tags at all, when `sweep_untagged` is true the handler SHALL apply `default_retention_days` to them, and when `sweep_untagged` is false the handler SHALL skip them entirely.

**Validates: Requirements 11.3, 11.4**

### Property 12: Handler error resilience — never raises, always continues

*For any* handler and *for any* set of resources where one or more individual resource operations fail, the handler SHALL catch each error, include the resource identifier and error detail in the `errors` list, continue processing remaining resources, and return a valid structured result dictionary. The handler SHALL NOT raise unhandled exceptions to the dispatcher.

**Validates: Requirements 1.7, 1.8, 3.5, 3.6, 7.7, 7.8, 9.6, 9.7, 13.2, 13.3**

### Property 13: SSM writes use Overwrite=True

*For any* handler that writes to SSM Parameter Store, all `put_parameter` calls SHALL set `Overwrite=True`, ensuring that repeated stops do not fail due to parameter-already-exists errors.

**Validates: Requirements 14.4**

## Error Handling

### Per-Resource Error Isolation

Every handler follows the same error isolation pattern:

```python
for resource in discovered_resources:
    try:
        # perform action
        result["actioned"].append(resource_id)
    except Exception as e:
        logger.error(f"Failed to {action} {resource_id}: {e}")
        result["errors"].append({"id": resource_id, "error": str(e)})
```

A failure on one resource never prevents processing of the remaining resources. The dispatcher receives a complete result dict and can aggregate errors across all handlers.

### SSM State Errors

- **Write failure on stop**: If SSM `put_parameter` fails when saving state (ECS/EKS/Aurora), the resource action is still attempted but the error is logged. On the next start, the missing SSM key triggers the default behavior (ECS defaults to `desiredCount=1`, EKS logs a warning).
- **Read failure on start**: If SSM `get_parameter` fails, the handler uses a safe default and logs a warning.
- **Delete failure after start**: Non-fatal — the stale SSM entry will be overwritten on the next stop cycle (`Overwrite=True`).

### AWS API Errors

- **Throttling**: boto3's built-in retry handles standard throttling. Handlers do not implement custom retry logic.
- **Resource not found**: If a resource is deleted between discovery and action, the error is caught and added to the `errors` list.
- **Permission denied**: Caught per-resource and reported in `errors`. Does not halt processing.

### Aurora Re-Stop Edge Cases

- **Cluster in transitional state** (e.g., `starting`, `stopping`): The handler skips the cluster and includes it in `skipped` with a note about the transitional state.
- **SSM entry exists but cluster is deleted**: The handler logs a warning and cleans up the stale SSM entry.

### Logging

All handlers use the Python `logging` module. No `print` statements. Log levels:
- `INFO`: Successful actions (started/stopped resource X)
- `WARNING`: Defaults used (missing SSM key), approaching limits (6-day Aurora warning), karpenter mode skip
- `ERROR`: Per-resource failures

## Testing Strategy

### Dual Testing Approach

This feature requires both unit tests and property-based tests:

- **Unit tests**: Verify specific examples, edge cases, integration points, and error conditions
- **Property-based tests**: Verify universal properties across randomly generated inputs

### Property-Based Testing

**Library**: [Hypothesis](https://hypothesis.readthedocs.io/) for Python

**Configuration**:
- Minimum 100 iterations per property test (`@settings(max_examples=100)`)
- Each test is tagged with a comment referencing the design property:
  ```python
  # Feature: cost-governance-lifecycle, Property 1: EC2 handler actions only eligible instances
  ```
- Each correctness property from this design document is implemented by a single property-based test

**Generators needed**:
- Random EC2 instance sets with arbitrary tags and states
- Random RDS instance/cluster sets with arbitrary tags and statuses
- Random ECS cluster/service sets with arbitrary tags and desired counts
- Random EKS cluster/nodegroup sets with arbitrary tags and scaling configs
- Random CloudWatch log group sets with arbitrary tags and retention settings
- Random context objects with valid action and config_mode values

**Mocking strategy**: All AWS API calls (boto3) are mocked. Generators produce the mock return values. SSM state is simulated with an in-memory dict.

### Unit Tests

Unit tests focus on:
- Specific examples demonstrating correct behavior for each handler
- Edge cases:
  - Empty resource sets (no instances/services/clusters found)
  - ECS start with missing SSM key (defaults to `desiredCount=1`)
  - Aurora cluster stopped for exactly 6 days (warning threshold)
  - Aurora cluster in transitional state during re-stop check
  - Log group with invalid `cost:log-retention-days` tag value
  - Config mode with overlapping tag-discovered and config-listed resources
- Integration points between dispatcher context and handler logic
- Error conditions with mocked AWS API failures

### Test File Structure

```
tests/
├── test_ec2_handler.py          # Unit + property tests for EC2
├── test_rds_handler.py          # Unit + property tests for RDS + Aurora
├── test_ecs_handler.py          # Unit + property tests for ECS
├── test_eks_handler.py          # Unit + property tests for EKS
├── test_log_hygiene_handler.py  # Unit + property tests for log hygiene
├── conftest.py                  # Shared fixtures and Hypothesis strategies
└── generators.py                # Hypothesis strategies for resource generation
```
