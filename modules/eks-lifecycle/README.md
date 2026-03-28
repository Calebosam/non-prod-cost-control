# EKS Lifecycle Module

Scale EKS managed node groups to 0 on stop and restore original `minSize` and `desiredCapacity` on start. State is persisted in SSM Parameter Store. System-critical node groups are excluded via tag. When `karpenter_mode` is enabled, all scaling is skipped and a warning is returned.

## Inputs

| Name | Type | Required | Default | Description |
|------|------|----------|---------|-------------|
| `scheduler_role_name` | `string` | yes | — | IAM role name of the scheduler dispatcher Lambda |
| `region` | `string` | yes | — | AWS region |
| `name_prefix` | `string` | yes | — | Prefix for resource naming |
| `tags` | `map(string)` | no | `{}` | Common tags applied to all resources |
| `karpenter_mode` | `bool` | no | `false` | If true, skip ASG scaling and emit a warning instead |

## Outputs

| Name | Type | Description |
|------|------|-------------|
| `policy_arn` | `string` | ARN of the EKS lifecycle IAM policy |

## Usage

```hcl
module "eks_lifecycle" {
  source = "../../modules/eks-lifecycle"

  scheduler_role_name = module.scheduler.dispatcher_role_name
  region              = var.region
  name_prefix         = var.name_prefix
  tags                = var.tags
  karpenter_mode      = false
}
```
