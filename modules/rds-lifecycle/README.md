# RDS Lifecycle Module

Stop and start RDS instances and Aurora clusters based on schedule tags. Includes an Aurora 7-day auto-restart workaround. This module attaches an IAM policy to the scheduler dispatcher role granting the permissions needed to manage RDS instance and Aurora cluster lifecycle, plus SSM Parameter Store access for Aurora state tracking.

## Inputs

| Name | Type | Required | Default | Description |
|------|------|----------|---------|-------------|
| `scheduler_role_name` | `string` | yes | — | IAM role name of the scheduler dispatcher Lambda |
| `region` | `string` | yes | — | AWS region |
| `name_prefix` | `string` | yes | — | Prefix for resource naming |
| `tags` | `map(string)` | no | `{}` | Common tags applied to all resources |
| `aurora_restop_enabled` | `bool` | no | `true` | Deploy a daily re-stop check for Aurora clusters that AWS auto-restarts after 7 days |
| `aurora_restop_schedule` | `string` | no | `"cron(0 9 * * ? *)"` | Daily EventBridge cron expression (UTC) for the Aurora re-stop check |
| `dispatcher_lambda_arn` | `string` | no | `""` | ARN of the dispatcher Lambda function (required when `aurora_restop_enabled` is true) |

## Outputs

| Name | Type | Description |
|------|------|-------------|
| `policy_arn` | `string` | ARN of the RDS lifecycle IAM policy |
| `aurora_restop_rule_arn` | `string` | ARN of the Aurora re-stop EventBridge rule (empty string if disabled) |

## Aurora 7-Day Re-Stop Workaround

AWS automatically restarts stopped Aurora clusters after 7 days. To keep non-prod clusters stopped during scheduled off-hours, this module deploys a daily EventBridge rule (controlled by `aurora_restop_enabled`) that triggers a re-stop check. The handler queries SSM for clusters that were intentionally stopped, and if any are found running again, it stops them. A warning is logged when a cluster approaches the 6-day mark.

## Usage

```hcl
module "rds_lifecycle" {
  source = "../../modules/rds-lifecycle"

  scheduler_role_name   = module.scheduler.dispatcher_role_name
  region                = var.region
  name_prefix           = var.name_prefix
  tags                  = var.tags
  aurora_restop_enabled = true
  dispatcher_lambda_arn = module.scheduler.dispatcher_lambda_arn
}
```
