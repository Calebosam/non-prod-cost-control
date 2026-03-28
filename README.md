# Cost Governance Framework

A modular Terraform library that automatically schedules non-production AWS infrastructure to shut down outside business hours. Teams opt in by tagging resources with `cost:managed=true` and composing only the modules they need. All runtime state is stored in SSM Parameter Store — no DynamoDB, no S3, no extra Lambdas.

## Repository Structure

```
├── modules/
│   ├── scheduler/              # Pre-existing — EventBridge rules, dispatcher Lambda, override endpoint
│   ├── ec2-lifecycle/          # EC2 instance stop/start
│   ├── rds-lifecycle/          # RDS instance + Aurora cluster stop/start (with 7-day re-stop)
│   ├── ecs-lifecycle/          # ECS service scale-to-zero / restore
│   ├── eks-lifecycle/          # EKS node group scale-to-zero / restore
│   └── log-hygiene/           # CloudWatch log retention enforcement
├── examples/
│   ├── full-stack/             # All modules composed together
│   ├── compute-only/           # EC2 + ECS only
│   └── database-only/         # RDS only
├── config/
│   └── schedules.yaml.example  # Central config reference
└── tests/
```

## Modules

| Module | Description |
|---|---|
| `scheduler` | Pre-existing. EventBridge cron rules, dispatcher Lambda, manual override Lambda Function URL. |
| `ec2-lifecycle` | Stops and starts EC2 instances by tag discovery. |
| `rds-lifecycle` | Stops and starts RDS instances and Aurora clusters, with automatic 7-day re-stop workaround. |
| `ecs-lifecycle` | Scales ECS services to zero on stop, restores original desired count on start via SSM. |
| `eks-lifecycle` | Scales EKS managed node groups to zero on stop, restores min/desired on start via SSM. |
| `log-hygiene` | Applies retention policies to CloudWatch log groups (tag-driven or sweep-untagged mode). |

## Tag Reference

| Tag | Values | Purpose |
|---|---|---|
| `cost:managed` | `true` | Opt a resource into the framework |
| `cost:exclude` | `true` | Hard-exclude a resource from all actions |
| `cost:schedule` | `office-hours`, `extended`, etc. | Assign a schedule profile |
| `cost:log-retention-days` | `7`, `14`, `30` | Override default log retention for a log group |
| `cost:hours` | `08:00-20:00` | Custom hours (future use) |
| `cost:timezone` | IANA timezone string | Per-resource timezone (future use) |

## Quick Start

See [`examples/full-stack/`](examples/full-stack/) for a complete composition of all modules with two schedule profiles (`office-hours` and `extended`).

```hcl
module "scheduler" {
  source      = "../../modules/scheduler"
  name_prefix = "cost-gov"
  region      = "us-east-1"
  tags        = var.tags
}

module "ec2_lifecycle" {
  source              = "../../modules/ec2-lifecycle"
  scheduler_role_name = module.scheduler.dispatcher_role_name
  region              = "us-east-1"
  name_prefix         = "cost-gov"
  tags                = var.tags
}
```

Tag your resources:

```bash
aws ec2 create-tags --resources i-0123456789abcdef0 \
  --tags Key=cost:managed,Value=true Key=cost:schedule,Value=office-hours
```

## Manual Override

The scheduler exposes a Lambda Function URL for manual overrides. Grab the URL from the `override_function_url` Terraform output:

```bash
export OVERRIDE_URL=$(terraform output -raw override_function_url)
```

### Keep environment running (e.g. late night push)

```bash
curl -X POST "$OVERRIDE_URL" \
  -H "Content-Type: application/json" \
  -d '{"action":"start","schedule":"office-hours","duration_minutes":180}'
```

### Stop environment immediately outside schedule

```bash
curl -X POST "$OVERRIDE_URL" \
  -H "Content-Type: application/json" \
  -d '{"action":"stop","schedule":"office-hours","duration_minutes":60}'
```

### Clear override and resume normal schedule

```bash
curl -X POST "$OVERRIDE_URL" \
  -H "Content-Type: application/json" \
  -d '{"action":"clear","schedule":"office-hours"}'
```

### Parameters

| Field | Required | Description |
|---|---|---|
| `action` | yes | `start`, `stop`, or `clear` |
| `schedule` | yes | Schedule profile name (e.g. `office-hours`, `extended`) |
| `duration_minutes` | no | How long the override lasts before the normal schedule resumes |

## Examples

- [`examples/full-stack/`](examples/full-stack/) — All modules, two schedule profiles
- [`examples/compute-only/`](examples/compute-only/) — EC2 + ECS
- [`examples/database-only/`](examples/database-only/) — RDS + Aurora
