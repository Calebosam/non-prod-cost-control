# Cost Governance Framework — Implementation Brief

## Purpose

Build a modular Terraform library that automatically schedules non-production AWS infrastructure (EC2, RDS/Aurora, ECS, EKS, CloudWatch Logs) to shut down outside business hours. Teams drop in a module, tag their resources, and save up to 70%+ on idle compute costs.

---

## Repository Structure

```
cost-governance/
├── modules/
│   ├── scheduler/              # Core — EventBridge + dispatcher Lambda + override
│   ├── ec2-lifecycle/
│   ├── rds-lifecycle/
│   ├── ecs-lifecycle/
│   ├── eks-lifecycle/
│   └── log-hygiene/
├── examples/
│   ├── full-stack/             # All modules composed together
│   ├── compute-only/           # EC2 + ECS only
│   └── database-only/          # RDS only
├── config/
│   └── schedules.yaml.example  # Reference central config
└── README.md
```

---

## Module 1 — `scheduler` (ALREADY BUILT — do not recreate)

The scheduler module is complete. The following files exist and must not be modified unless a bug is found:

- `modules/scheduler/variables.tf`
- `modules/scheduler/iam.tf`
- `modules/scheduler/eventbridge.tf`
- `modules/scheduler/lambda.tf`
- `modules/scheduler/outputs.tf`
- `modules/scheduler/functions/dispatcher/main.py`
- `modules/scheduler/functions/override/main.py`
- `modules/scheduler/functions/dispatcher/utils/override.py`
- `modules/scheduler/functions/dispatcher/utils/config.py`

### What the scheduler does

- Creates EventBridge cron rules (one START + one STOP per schedule profile)
- Invokes a dispatcher Lambda which fans out to per-resource handlers
- Checks SSM for a manual override TTL flag before acting on any schedule
- Exposes a Lambda Function URL so developers can call start/stop/clear manually
- Stores all resource state in SSM Parameter Store under `/cost-governance/state/`

### Scheduler outputs consumed by lifecycle modules

| Output | Used by |
|---|---|
| `dispatcher_role_name` | All lifecycle modules (attach additional IAM policies) |
| `dispatcher_lambda_arn` | Reference only |
| `state_ssm_path` | ECS, EKS (read/write desired counts) |
| `override_ssm_path` | Override Lambda |
| `override_function_url` | Exposed in root outputs |

---

## Module 2 — `ec2-lifecycle`

### Purpose
Stop and start EC2 instances based on schedule tags or central config.

### Files to create
```
modules/ec2-lifecycle/
├── variables.tf
├── main.tf           # IAM policy attachment to scheduler role
├── outputs.tf
└── functions/
    └── handler.py    # ec2 stop/start logic
```

### `variables.tf` inputs

| Variable | Type | Description |
|---|---|---|
| `scheduler_role_name` | string | From `scheduler` module output |
| `region` | string | AWS region |
| `name_prefix` | string | Resource naming prefix |
| `tags` | map(string) | Common tags |

### `main.tf` behaviour

- Attach an IAM policy to `var.scheduler_role_name` granting `ec2:DescribeInstances`, `ec2:StartInstances`, `ec2:StopInstances`, `ec2:DescribeTags`
- No Lambda of its own — logic lives in `handler.py` which is imported by the dispatcher

### `handler.py` — `handle(ctx)` function contract

```python
def handle(ctx: dict) -> dict:
    """
    ctx keys:
      action        : "start" | "stop"
      config_mode   : "tags" | "config" | "both"
      central_cfg   : dict (may be empty)
      managed_tag   : (key, value) tuple
      exclude_tag   : (key, value) tuple

    Returns: { "actioned": [instance_id, ...], "skipped": [...], "errors": [...] }
    """
```

### EC2 handler logic

1. Query EC2 for instances with tag `managed_tag_key = managed_tag_value`
2. Filter out instances tagged with `exclude_tag_key = exclude_tag_value`
3. If `config_mode` is `config` or `both`, also include instance IDs listed under `central_cfg.resources.ec2.instance_ids` (if present)
4. De-duplicate the final list
5. On `stop`: call `ec2.stop_instances()`, skip instances already stopped
6. On `start`: call `ec2.start_instances()`, skip instances already running
7. Return structured result dict — never raise, always catch and log per-instance errors

---

## Module 3 — `rds-lifecycle`

### Purpose
Stop and start RDS instances and Aurora clusters. Handle Aurora's 7-day auto-restart limitation.

### Files to create
```
modules/rds-lifecycle/
├── variables.tf
├── main.tf
├── outputs.tf
└── functions/
    └── handler.py
```

### `variables.tf` inputs
Same as ec2-lifecycle plus:

| Variable | Type | Default | Description |
|---|---|---|---|
| `aurora_restop_enabled` | bool | true | Deploy a daily re-stop check for Aurora clusters |
| `aurora_restop_schedule` | string | `"cron(0 9 * * ? *)"` | Daily EventBridge cron (UTC) to re-check Aurora state |

### Aurora 7-day restart workaround

AWS automatically restarts Aurora clusters after 7 days of being stopped. Implement the following:

1. When a cluster is stopped, write its ARN + stopped timestamp to SSM: `/cost-governance/state/aurora/{cluster_id}`
2. A separate EventBridge rule fires daily (using `aurora_restop_schedule`)
3. The daily rule invokes the dispatcher with `action=stop` and `resource_types.rds=true`
4. The handler checks SSM state — if the cluster was intentionally stopped and is now running (AWS restarted it), stop it again
5. If the cluster has been stopped >6 days (approaching 7), log a warning

### `handler.py` — `handle(ctx)` function contract

```python
def handle(ctx: dict) -> dict:
    """
    ctx keys: same as EC2 plus state_ssm_path

    Returns: {
      "instances": { "actioned": [...], "skipped": [...], "errors": [...] },
      "clusters":  { "actioned": [...], "skipped": [...], "errors": [...] }
    }
    """
```

### RDS handler logic

**Instances:**
1. `describe_db_instances()` — filter by tag `managed_tag`
2. Exclude tagged with `exclude_tag`
3. Stop: only if status is `available`. Start: only if status is `stopped`

**Aurora Clusters:**
1. `describe_db_clusters()` — filter by tag
2. Exclude tagged with `exclude_tag`
3. Stop cluster (not individual instances — stopping the cluster stops all instances)
4. Write state to SSM on stop
5. On start, delete SSM state entry

---

## Module 4 — `ecs-lifecycle`

### Purpose
Scale ECS service `desiredCount` to 0 on stop, restore original count on start. State is persisted in SSM.

### Files to create
```
modules/ecs-lifecycle/
├── variables.tf
├── main.tf
├── outputs.tf
└── functions/
    └── handler.py
```

### `variables.tf` inputs
Same as ec2-lifecycle.

### State management

Before scaling to 0, save current desired count to SSM:
```
/cost-governance/state/ecs/{cluster_name}/{service_name}  →  "3"
```

On start, read from SSM and restore. If SSM key is missing (first run or manually deleted), default to `1` and log a warning.

### `handler.py` — `handle(ctx)` function contract

```python
def handle(ctx: dict) -> dict:
    """
    Returns: { "actioned": [ { cluster, service, previous_count, new_count }, ... ], "skipped": [...], "errors": [...] }
    """
```

### ECS handler logic

1. `list_clusters()` then `list_services()` per cluster
2. `describe_services()` — filter by tag `managed_tag`
3. Exclude services tagged with `exclude_tag`
4. On `stop`:
   - Save `desiredCount` to SSM
   - `update_service(desiredCount=0)`
5. On `start`:
   - Read saved count from SSM
   - `update_service(desiredCount=saved_count)`
   - Delete SSM state key after successful restore

---

## Module 5 — `eks-lifecycle`

### Purpose
Scale EKS managed node group Auto Scaling Groups to 0 on stop, restore on start. System-critical node groups are excluded via tag.

### Files to create
```
modules/eks-lifecycle/
├── variables.tf
├── main.tf
├── outputs.tf
└── functions/
    └── handler.py
```

### `variables.tf` inputs
Same as ec2-lifecycle plus:

| Variable | Type | Default | Description |
|---|---|---|---|
| `karpenter_mode` | bool | false | If true, skip ASG scaling and emit a warning instead |

### State management

Before scaling to 0, save original `minSize` and `desiredCapacity` to SSM:
```
/cost-governance/state/eks/{cluster_name}/{nodegroup_name}  →  '{"min": 1, "desired": 3}'
```

### `handler.py` — `handle(ctx)` function contract

```python
def handle(ctx: dict) -> dict:
    """
    Returns: { "actioned": [ { cluster, nodegroup, previous_desired, new_desired }, ... ], "skipped": [...], "errors": [...] }
    """
```

### EKS handler logic

1. `list_clusters()` then `list_nodegroups()` per cluster
2. `describe_nodegroup()` — check for `managed_tag` in nodegroup tags
3. **Hard exclude** any nodegroup tagged with `exclude_tag` — log that it was skipped
4. If `karpenter_mode=true`, skip all scaling and return warning in result
5. On `stop`:
   - Save `{minSize, desiredSize}` to SSM
   - `update_nodegroup_config(scalingConfig={minSize:0, desiredSize:0})`
6. On `start`:
   - Read from SSM
   - `update_nodegroup_config(scalingConfig={minSize:saved_min, desiredSize:saved_desired})`

---

## Module 6 — `log-hygiene`

### Purpose
Apply CloudWatch log retention policies to non-prod log groups. Optionally sweep untagged log groups.

### Files to create
```
modules/log-hygiene/
├── variables.tf
├── main.tf
├── outputs.tf
└── functions/
    └── handler.py
```

### `variables.tf` inputs

| Variable | Type | Default | Description |
|---|---|---|---|
| `scheduler_role_name` | string | — | From scheduler output |
| `default_retention_days` | number | 7 | Applied to all managed log groups |
| `sweep_untagged` | bool | false | If true, also apply retention to log groups with no tags |
| `region` | string | — | AWS region |
| `name_prefix` | string | — | Resource naming |
| `tags` | map(string) | {} | Common tags |

### `handler.py` logic

This handler is action-independent (retention is idempotent):

1. `describe_log_groups()` paginated
2. For each log group:
   - If tagged with `managed_tag`: apply `default_retention_days` (or `cost:log-retention-days` tag value if present)
   - If `sweep_untagged=true` and no tags at all: apply `default_retention_days`
   - Skip log groups tagged with `exclude_tag`
3. Call `put_retention_policy()` — safe to call even if retention is already set
4. Return count of log groups updated

---

## Lambda Packaging — Important

All handler modules must be placed in the dispatcher's source directory so they are bundled into the same zip:

```
modules/scheduler/functions/dispatcher/
├── main.py
├── utils/
│   ├── override.py
│   └── config.py
└── handlers/
    ├── ec2.py       ← copy of ec2-lifecycle handler.py
    ├── rds.py       ← copy of rds-lifecycle handler.py
    ├── ecs.py       ← copy of ecs-lifecycle handler.py
    ├── eks.py       ← copy of eks-lifecycle handler.py
    └── logs.py      ← copy of log-hygiene handler.py
```

Each `handler.py` in the lifecycle modules is the source of truth. The `handlers/` directory in the dispatcher is populated during the Terraform `archive_file` step using a `local-exec` provisioner or a simple copy script. Alternatively, use symlinks.

**Lambda dependencies** (`requirements.txt` in dispatcher source dir):
```
pyyaml>=6.0
boto3>=1.34
```

---

## Examples

### `examples/full-stack/main.tf`

Compose all modules. Show a working end-to-end example with:
- `module "scheduler"` with two schedule profiles (`office-hours`, `extended`)
- `module "ec2_lifecycle"` wired to scheduler outputs
- `module "rds_lifecycle"` with `aurora_restop_enabled = true`
- `module "ecs_lifecycle"`
- `module "eks_lifecycle"` with `karpenter_mode = false`
- `module "log_hygiene"` with `sweep_untagged = false`

Include `variables.tf`, `outputs.tf` (expose `override_function_url`), and `terraform.tfvars.example`.

### `examples/compute-only/main.tf`

EC2 + ECS only. Simpler example for teams that don't use RDS/EKS.

---

## Tag Reference (apply to AWS resources to opt in)

| Tag | Value | Effect |
|---|---|---|
| `cost:managed` | `true` | Opt this resource into the framework |
| `cost:schedule` | `office-hours` or `extended` | Which schedule profile |
| `cost:hours` | `08:00-20:00` | Custom hours (future use) |
| `cost:timezone` | `Africa/Accra`, `Europe/London` | Per-resource TZ (future use) |
| `cost:exclude` | `true` | Hard exclude — never touch this resource |
| `cost:log-retention-days` | `7`, `14`, `30` | Override default log retention |

---

## Manual Override — Usage

The `override_function_url` output is a public Lambda Function URL. Dev teams can use it to temporarily pause or extend their environment:

```bash
# Keep environment running for 3 hours (e.g. late night push)
curl -X POST <OVERRIDE_URL> \
  -H "Content-Type: application/json" \
  -d '{"action":"start","schedule":"office-hours","duration_minutes":180}'

# Stop environment immediately outside schedule
curl -X POST <OVERRIDE_URL> \
  -H "Content-Type: application/json" \
  -d '{"action":"stop","schedule":"office-hours","duration_minutes":60}'

# Clear override — resume normal schedule
curl -X POST <OVERRIDE_URL> \
  -H "Content-Type: application/json" \
  -d '{"action":"clear","schedule":"office-hours"}'
```

---

## Coding Standards

- All Terraform resources must include a `tags = local.common_tags` or `tags = var.tags` attribute
- All Python handlers must never raise exceptions to the caller — catch all errors per-resource and include in the `errors` list of the return dict
- Use `logging` (not `print`) in all Lambda code
- All SSM writes must use `Overwrite = True`
- Terraform `count` or `for_each` must be used where a feature is toggleable (not inline conditionals in resource blocks where avoidable)
- Each module must have a `README.md` with: description, inputs table, outputs table, and a usage example

---

## What NOT to build

- No web application, API, or frontend
- No DynamoDB tables — SSM Parameter Store is the only state backend
- No cross-account IAM roles (single account scope for now)
- No Karpenter-specific logic — just detect and warn
- No cost reporting or alerting (future phase)
