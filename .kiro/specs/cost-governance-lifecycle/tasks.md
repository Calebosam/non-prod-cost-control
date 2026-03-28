# Implementation Plan: Cost Governance Lifecycle

## Overview

Build five lifecycle handler modules (EC2, RDS/Aurora, ECS, EKS, Log Hygiene) that plug into the pre-existing scheduler module. Each module consists of Terraform files (IAM policy attachment) and a Python handler. All handlers are bundled into the dispatcher Lambda zip. Example compositions demonstrate how teams compose modules together.

## Tasks

- [x] 1. Set up project structure and shared test infrastructure
  - [x] 1.1 Create directory structure for all lifecycle modules and examples
    - Create `modules/ec2-lifecycle/`, `modules/rds-lifecycle/`, `modules/ecs-lifecycle/`, `modules/eks-lifecycle/`, `modules/log-hygiene/` directories with `functions/` subdirectories
    - Create `modules/scheduler/functions/dispatcher/handlers/` directory with `__init__.py`
    - Create `examples/full-stack/`, `examples/compute-only/`, `examples/database-only/` directories
    - Create `tests/` directory
    - _Requirements: 15.1, 16.1_

  - [x] 1.2 Create shared test fixtures and Hypothesis strategies
    - Create `tests/conftest.py` with shared pytest fixtures (mock boto3 clients, mock SSM in-memory store, base context object factory)
    - Create `tests/generators.py` with Hypothesis strategies for generating random EC2 instances, RDS instances/clusters, ECS services, EKS node groups, log groups, and context objects with valid tags and states
    - _Requirements: 13.1, 17.1, 17.2_

- [x] 2. Implement EC2 lifecycle module
  - [x] 2.1 Create EC2 lifecycle Terraform files
    - Create `modules/ec2-lifecycle/variables.tf` with `scheduler_role_name`, `region`, `name_prefix`, `tags` variables
    - Create `modules/ec2-lifecycle/main.tf` with IAM policy attachment granting `ec2:DescribeInstances`, `ec2:StartInstances`, `ec2:StopInstances`, `ec2:DescribeTags` to the scheduler role
    - Create `modules/ec2-lifecycle/outputs.tf` exposing the policy ARN
    - Tag all IAM resources with `var.tags`
    - _Requirements: 2.1, 2.2, 2.3, 16.1, 16.2, 16.3_

  - [x] 2.2 Implement EC2 handler (`modules/ec2-lifecycle/functions/handler.py`)
    - Implement `handle(ctx)` function that discovers EC2 instances by managed tag
    - Filter out instances with exclude tag
    - Merge config-listed instance IDs when `config_mode` is `config` or `both`
    - De-duplicate combined list
    - Stop running instances on `action=stop`, start stopped instances on `action=start`
    - Skip instances already in desired state (add to `skipped` list)
    - Catch per-instance errors and add to `errors` list
    - Return `{"actioned": [...], "skipped": [...], "errors": [...]}`
    - Use `logging` module, no `print` statements
    - _Requirements: 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 1.8, 13.2, 13.3, 13.4, 17.1, 17.2, 17.3, 17.4_

  - [x] 2.3 Copy EC2 handler to dispatcher handlers directory
    - Copy `modules/ec2-lifecycle/functions/handler.py` to `modules/scheduler/functions/dispatcher/handlers/ec2.py`
    - _Requirements: 15.1_

  - [x] 2.4 Write property tests for EC2 handler
    - [x] 2.4.1 Property 1: EC2 handler actions only eligible instances
      - **Property 1: EC2 handler actions only eligible instances**
      - For any set of EC2 instances with arbitrary tags and states, the handler only actions instances that carry the managed tag, lack the exclude tag, and are in the actionable state. All others appear in `skipped` or are absent.
      - **Validates: Requirements 1.1, 1.2, 1.3, 1.6**
    - [x] 2.4.2 Property 2: EC2 config mode merges and deduplicates
      - **Property 2: EC2 config mode merges and deduplicates**
      - For any set of tag-discovered and config-listed instance IDs, the handler acts on the union and no ID appears more than once across `actioned`, `skipped`, and `errors`.
      - **Validates: Requirements 1.4, 1.5, 17.3, 17.4**

  - [x] 2.5 Write unit tests for EC2 handler
    - Test stop action with mix of running/stopped instances
    - Test start action with mix of running/stopped instances
    - Test exclude tag filtering
    - Test config mode merge with overlapping IDs
    - Test empty instance set
    - Test per-instance error handling
    - _Requirements: 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 1.8_

  - [x] 2.6 Create EC2 lifecycle module README.md
    - Description, inputs table, outputs table, usage example
    - _Requirements: 16.5_

- [x] 3. Implement RDS/Aurora lifecycle module
  - [x] 3.1 Create RDS lifecycle Terraform files
    - Create `modules/rds-lifecycle/variables.tf` with base variables plus `aurora_restop_enabled` (bool, default true) and `aurora_restop_schedule` (string, default `"cron(0 9 * * ? *)"`)
    - Create `modules/rds-lifecycle/main.tf` with IAM policy granting `rds:DescribeDBInstances`, `rds:StopDBInstance`, `rds:StartDBInstance`, `rds:DescribeDBClusters`, `rds:StopDBCluster`, `rds:StartDBCluster`, `rds:ListTagsForResource` and SSM permissions scoped to `/cost-governance/state/aurora/*`
    - Use `count` on the Aurora re-stop EventBridge rule controlled by `aurora_restop_enabled`
    - Create `modules/rds-lifecycle/outputs.tf`
    - Tag all IAM resources with `var.tags`
    - _Requirements: 5.1, 5.5, 6.1, 6.2, 6.3, 16.1, 16.2, 16.3, 16.4_

  - [x] 3.2 Implement RDS handler — instance stop/start logic (`modules/rds-lifecycle/functions/handler.py`)
    - Implement `handle(ctx)` function with RDS instance discovery by managed tag
    - Filter out instances with exclude tag
    - Stop instances only if status is `available`, start only if `stopped`
    - Skip instances already in desired state
    - Catch per-instance errors
    - Return dual-key result: `{"instances": {...}, "clusters": {...}}`
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 13.2, 13.3, 13.4_

  - [x] 3.3 Implement RDS handler — Aurora cluster stop/start with SSM state
    - Stop Aurora clusters at cluster level (not individual instances)
    - Write `{arn, stopped_at}` to SSM at `/cost-governance/state/aurora/{cluster_id}` on stop with `Overwrite=True`
    - Delete SSM entry on start
    - Filter by managed tag, exclude by exclude tag
    - _Requirements: 4.1, 4.2, 4.3, 4.4, 4.5, 14.3, 14.4, 14.5_

  - [x] 3.4 Implement RDS handler — Aurora 7-day re-stop logic
    - Query SSM for intentionally-stopped Aurora clusters
    - If cluster is `available` (AWS restarted it), stop it again
    - If stopped duration > 6 days, log warning about approaching 7-day limit
    - Handle transitional states (skip and note)
    - Clean up stale SSM entries for deleted clusters
    - _Requirements: 5.2, 5.3, 5.4_

  - [x] 3.5 Copy RDS handler to dispatcher handlers directory
    - Copy `modules/rds-lifecycle/functions/handler.py` to `modules/scheduler/functions/dispatcher/handlers/rds.py`
    - _Requirements: 15.1_

  - [x] 3.6 Write property tests for RDS/Aurora handler
    - [x] 3.6.1 Property 3: RDS instance handler actions only eligible instances
      - **Property 3: RDS instance handler actions only eligible instances**
      - For any set of RDS instances with arbitrary tags and statuses, the handler only actions instances that carry the managed tag, lack the exclude tag, and are in the actionable status.
      - **Validates: Requirements 3.1, 3.2, 3.3, 3.4**
    - [x] 3.6.2 Property 4: Aurora cluster stop/start SSM state round trip
      - **Property 4: Aurora cluster stop/start SSM state round trip**
      - Stopping writes `{arn, stopped_at}` to SSM; starting deletes it. After a stop-then-start cycle, no SSM entry remains.
      - **Validates: Requirements 4.1, 4.2, 4.3, 4.4, 4.5**
    - [x] 3.6.3 Property 5: Aurora re-stop of auto-restarted clusters
      - **Property 5: Aurora re-stop of auto-restarted clusters**
      - For any cluster with an SSM entry indicating intentional stop, if found running, the handler stops it again.
      - **Validates: Requirements 5.2, 5.3**
    - [x] 3.6.4 Property 6: Aurora 6-day approaching-restart warning
      - **Property 6: Aurora 6-day approaching-restart warning**
      - For any cluster whose SSM `stopped_at` is more than 6 days ago, the handler emits a warning log.
      - **Validates: Requirements 5.4**

  - [x] 3.7 Write unit tests for RDS/Aurora handler
    - Test RDS instance stop/start with various statuses
    - Test Aurora cluster-level stop/start
    - Test SSM state write on stop and delete on start
    - Test Aurora re-stop when cluster is auto-restarted
    - Test 6-day warning threshold
    - Test Aurora cluster in transitional state during re-stop
    - Test SSM entry for deleted cluster cleanup
    - Test exclude tag filtering for both instances and clusters
    - _Requirements: 3.1–3.6, 4.1–4.5, 5.2–5.4_

  - [x] 3.8 Create RDS lifecycle module README.md
    - Description, inputs table, outputs table, usage example, Aurora re-stop explanation
    - _Requirements: 16.5_

- [x] 4. Checkpoint — EC2 and RDS modules
  - Ensure all tests pass, ask the user if questions arise.

- [x] 5. Implement ECS lifecycle module
  - [x] 5.1 Create ECS lifecycle Terraform files
    - Create `modules/ecs-lifecycle/variables.tf` with base variables
    - Create `modules/ecs-lifecycle/main.tf` with IAM policy granting `ecs:ListClusters`, `ecs:ListServices`, `ecs:DescribeServices`, `ecs:UpdateService`, `ecs:ListTagsForResource` and SSM permissions scoped to `/cost-governance/state/ecs/*`
    - Create `modules/ecs-lifecycle/outputs.tf`
    - Tag all IAM resources with `var.tags`
    - _Requirements: 8.1, 8.2, 8.3, 16.1, 16.2, 16.3_

  - [x] 5.2 Implement ECS handler (`modules/ecs-lifecycle/functions/handler.py`)
    - Implement `handle(ctx)` with ECS service discovery: `list_clusters()` → `list_services()` → `describe_services()` filtered by managed tag
    - Exclude services with exclude tag
    - On stop: save `desiredCount` to SSM at `/cost-governance/state/ecs/{cluster}/{service}` with `Overwrite=True`, then `update_service(desiredCount=0)`
    - On start: read saved count from SSM (default to 1 if missing, log warning), restore, delete SSM key
    - Catch per-service errors
    - Return `{"actioned": [{cluster, service, previous_count, new_count}, ...], "skipped": [...], "errors": [...]}`
    - _Requirements: 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7, 7.8, 13.2, 13.3, 13.4, 14.1, 14.4, 14.5_

  - [x] 5.3 Copy ECS handler to dispatcher handlers directory
    - Copy `modules/ecs-lifecycle/functions/handler.py` to `modules/scheduler/functions/dispatcher/handlers/ecs.py`
    - _Requirements: 15.1_

  - [x] 5.4 Write property tests for ECS handler
    - [x] 5.4.1 Property 7: ECS desired count round trip
      - **Property 7: ECS desired count round trip**
      - Stopping saves `desiredCount` to SSM and sets it to 0. Starting restores from SSM and deletes the key. After stop-then-start, `desiredCount` equals original and no SSM entry remains.
      - **Validates: Requirements 7.1, 7.2, 7.4, 7.5, 7.6, 14.1**

  - [x] 5.5 Write unit tests for ECS handler
    - Test stop saves count and scales to zero
    - Test start restores count and deletes SSM key
    - Test start with missing SSM key defaults to 1 with warning
    - Test exclude tag filtering
    - Test per-service error handling
    - Test empty cluster/service discovery
    - _Requirements: 7.1–7.8_

  - [x] 5.6 Create ECS lifecycle module README.md
    - _Requirements: 16.5_

- [x] 6. Implement EKS lifecycle module
  - [x] 6.1 Create EKS lifecycle Terraform files
    - Create `modules/eks-lifecycle/variables.tf` with base variables plus `karpenter_mode` (bool, default false)
    - Create `modules/eks-lifecycle/main.tf` with IAM policy granting `eks:ListClusters`, `eks:ListNodegroups`, `eks:DescribeNodegroup`, `autoscaling:UpdateAutoScalingGroup`, `autoscaling:DescribeAutoScalingGroups` and SSM permissions scoped to `/cost-governance/state/eks/*`
    - Create `modules/eks-lifecycle/outputs.tf`
    - Tag all IAM resources with `var.tags`
    - _Requirements: 10.1, 10.2, 10.3, 16.1, 16.2, 16.3, 16.4_

  - [x] 6.2 Implement EKS handler (`modules/eks-lifecycle/functions/handler.py`)
    - Implement `handle(ctx)` with EKS node group discovery: `list_clusters()` → `list_nodegroups()` → `describe_nodegroup()` filtered by managed tag
    - Exclude node groups with exclude tag, log skip
    - If `karpenter_mode=true`, skip all scaling and return warning
    - On stop: save `{minSize, desiredCapacity}` as JSON to SSM at `/cost-governance/state/eks/{cluster}/{nodegroup}` with `Overwrite=True`, set both to 0
    - On start: read from SSM, restore `minSize` and `desiredSize`
    - Catch per-nodegroup errors
    - Return `{"actioned": [{cluster, nodegroup, previous_desired, new_desired}, ...], "skipped": [...], "errors": [...]}`
    - _Requirements: 9.1, 9.2, 9.3, 9.4, 9.5, 9.6, 9.7, 13.2, 13.3, 13.4, 14.2, 14.4, 14.5_

  - [x] 6.3 Copy EKS handler to dispatcher handlers directory
    - Copy `modules/eks-lifecycle/functions/handler.py` to `modules/scheduler/functions/dispatcher/handlers/eks.py`
    - _Requirements: 15.1_

  - [x] 6.4 Write property tests for EKS handler
    - [x] 6.4.1 Property 8: EKS scaling config round trip
      - **Property 8: EKS scaling config round trip**
      - Stopping saves `{minSize, desiredCapacity}` to SSM and sets both to 0. Starting restores original values. After stop-then-start, scaling config equals original.
      - **Validates: Requirements 9.1, 9.2, 9.3, 9.4, 14.2**
    - [x] 6.4.2 Property 9: EKS karpenter mode skips all scaling
      - **Property 9: EKS karpenter mode skips all scaling**
      - When `karpenter_mode` is true, no scaling operations occur and `actioned` is empty.
      - **Validates: Requirements 9.5**

  - [x] 6.5 Write unit tests for EKS handler
    - Test stop saves scaling config and scales to zero
    - Test start restores scaling config
    - Test karpenter mode returns warning and skips all
    - Test exclude tag filtering with log output
    - Test per-nodegroup error handling
    - _Requirements: 9.1–9.7_

  - [x] 6.6 Create EKS lifecycle module README.md
    - _Requirements: 16.5_

- [x] 7. Checkpoint — ECS and EKS modules
  - Ensure all tests pass, ask the user if questions arise.

- [x] 8. Implement log hygiene module
  - [x] 8.1 Create log hygiene Terraform files
    - Create `modules/log-hygiene/variables.tf` with `scheduler_role_name`, `region`, `name_prefix`, `tags`, `default_retention_days` (number, default 7), `sweep_untagged` (bool, default false)
    - Create `modules/log-hygiene/main.tf` with IAM policy granting `logs:DescribeLogGroups`, `logs:PutRetentionPolicy`, `logs:ListTagsForResource`
    - Create `modules/log-hygiene/outputs.tf`
    - Tag all IAM resources with `var.tags`
    - _Requirements: 12.1, 12.2, 16.1, 16.2, 16.3_

  - [x] 8.2 Implement log hygiene handler (`modules/log-hygiene/functions/handler.py`)
    - Implement `handle(ctx)` that paginates through all log groups via `describe_log_groups()`
    - For managed log groups: apply `cost:log-retention-days` tag value or `default_retention_days`
    - If `sweep_untagged=true` and log group has no tags: apply `default_retention_days`
    - Skip log groups with exclude tag
    - Call `put_retention_policy()` (idempotent)
    - Return `{"updated_count": int, "skipped": [...], "errors": [...]}`
    - Use `logging` module
    - _Requirements: 11.1, 11.2, 11.3, 11.4, 11.5, 11.6, 11.7, 13.2, 13.3, 13.4_

  - [x] 8.3 Copy log hygiene handler to dispatcher handlers directory
    - Copy `modules/log-hygiene/functions/handler.py` to `modules/scheduler/functions/dispatcher/handlers/logs.py`
    - _Requirements: 15.1_

  - [x] 8.4 Write property tests for log hygiene handler
    - [x] 8.4.1 Property 10: Log hygiene applies correct retention to managed log groups
      - **Property 10: Log hygiene applies correct retention to managed log groups**
      - Retention is applied to all managed, non-excluded log groups. Per-group `cost:log-retention-days` tag overrides default. `updated_count` equals the number of groups updated.
      - **Validates: Requirements 11.1, 11.2, 11.5, 11.6, 11.7**
    - [x] 8.4.2 Property 11: Log hygiene sweep_untagged toggle
      - **Property 11: Log hygiene sweep_untagged toggle**
      - When `sweep_untagged=true`, untagged log groups get `default_retention_days`. When false, they are skipped.
      - **Validates: Requirements 11.3, 11.4**

  - [x] 8.5 Write unit tests for log hygiene handler
    - Test managed log group gets default retention
    - Test `cost:log-retention-days` tag override
    - Test sweep_untagged true vs false
    - Test exclude tag filtering
    - Test pagination through log groups
    - Test invalid retention tag value handling
    - _Requirements: 11.1–11.7_

  - [x] 8.6 Create log hygiene module README.md
    - _Requirements: 16.5_

- [x] 9. Checkpoint — Log hygiene module
  - Ensure all tests pass, ask the user if questions arise.

- [x] 10. Cross-handler error resilience property tests
  - [x] 10.1 Property 12: Handler error resilience — never raises, always continues
    - **Property 12: Handler error resilience — never raises, always continues**
    - For any handler and any set of resources where individual operations fail, the handler catches each error, includes it in `errors`, continues processing, and returns a valid result dict. No unhandled exceptions.
    - **Validates: Requirements 1.7, 1.8, 3.5, 3.6, 7.7, 7.8, 9.6, 9.7, 13.2, 13.3**
  - [x] 10.2 Property 13: SSM writes use Overwrite=True
    - **Property 13: SSM writes use Overwrite=True**
    - For any handler that writes to SSM, all `put_parameter` calls set `Overwrite=True`.
    - **Validates: Requirements 14.4**

- [x] 11. Lambda packaging and dispatcher integration
  - [x] 11.1 Create `handlers/__init__.py` with handler registry
    - Create `modules/scheduler/functions/dispatcher/handlers/__init__.py` that maps resource type strings to handler modules for dispatcher import
    - _Requirements: 15.2_

  - [x] 11.2 Create or update `requirements.txt` in dispatcher source directory
    - Ensure `pyyaml>=6.0` and `boto3>=1.34` are listed
    - _Requirements: 15.3_

- [x] 12. Create example compositions
  - [x] 12.1 Create full-stack example
    - Create `examples/full-stack/main.tf` composing scheduler, ec2_lifecycle, rds_lifecycle, ecs_lifecycle, eks_lifecycle, and log_hygiene modules with two schedule profiles (`office-hours`, `extended`)
    - Create `examples/full-stack/variables.tf`
    - Create `examples/full-stack/outputs.tf` exposing `override_function_url`
    - Create `examples/full-stack/terraform.tfvars.example`
    - _Requirements: 18.1, 18.2_

  - [x] 12.2 Create compute-only example
    - Create `examples/compute-only/main.tf` composing scheduler, ec2_lifecycle, and ecs_lifecycle modules
    - Create `examples/compute-only/variables.tf`
    - _Requirements: 18.3_

  - [x] 12.3 Create database-only example
    - Create `examples/database-only/main.tf` composing scheduler and rds_lifecycle modules
    - Create `examples/database-only/variables.tf`
    - _Requirements: 18.4_

- [x] 13. Create root README.md and config reference
  - Create `config/schedules.yaml.example` with reference central config
  - Create root `README.md` with project overview, module descriptions, tag reference, quick start, and example links
  - _Requirements: 16.5, 18.1_

- [x] 14. Final checkpoint — Full integration
  - Ensure all tests pass, ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation after each major module group
- Property tests validate universal correctness properties from the design document
- Unit tests validate specific examples and edge cases
- The scheduler module is pre-existing and must not be recreated — only the `handlers/` directory is added to it
- Handler files in each lifecycle module's `functions/` directory are the source of truth; copies in the dispatcher `handlers/` directory are derived
