# Log Hygiene Module

Apply CloudWatch log retention policies to non-prod log groups. Optionally sweep untagged log groups. This module attaches an IAM policy to the scheduler dispatcher role granting the permissions needed to manage CloudWatch log retention.

## Inputs

| Name | Type | Required | Default | Description |
|------|------|----------|---------|-------------|
| `scheduler_role_name` | `string` | yes | — | IAM role name of the scheduler dispatcher Lambda |
| `region` | `string` | yes | — | AWS region |
| `name_prefix` | `string` | yes | — | Prefix for resource naming |
| `tags` | `map(string)` | no | `{}` | Common tags applied to all resources |
| `default_retention_days` | `number` | no | `7` | Default retention period in days applied to managed log groups |
| `sweep_untagged` | `bool` | no | `false` | If true, also apply retention to log groups with no tags at all |

## Outputs

| Name | Type | Description |
|------|------|-------------|
| `policy_arn` | `string` | ARN of the log hygiene IAM policy |

## Usage

```hcl
module "log_hygiene" {
  source = "../../modules/log-hygiene"

  scheduler_role_name    = module.scheduler.dispatcher_role_name
  region                 = var.region
  name_prefix            = var.name_prefix
  tags                   = var.tags
  default_retention_days = 7
  sweep_untagged         = false
}
```
