module "scheduler" {
  source = "../../modules/scheduler"

  name_prefix = var.name_prefix
  region      = var.region
  tags        = var.tags

  schedule_profiles = {
    "office-hours" = {
      start_cron = "cron(0 8 ? * MON-FRI *)"
      stop_cron  = "cron(0 18 ? * MON-FRI *)"
    }
    "extended" = {
      start_cron = "cron(0 6 ? * MON-SAT *)"
      stop_cron  = "cron(0 22 ? * MON-SAT *)"
    }
  }
}

module "ec2_lifecycle" {
  source              = "../../modules/ec2-lifecycle"
  scheduler_role_name = module.scheduler.dispatcher_role_name
  region              = var.region
  name_prefix         = var.name_prefix
  tags                = var.tags
}

module "rds_lifecycle" {
  source                = "../../modules/rds-lifecycle"
  scheduler_role_name   = module.scheduler.dispatcher_role_name
  region                = var.region
  name_prefix           = var.name_prefix
  tags                  = var.tags
  aurora_restop_enabled = true
  dispatcher_lambda_arn = module.scheduler.dispatcher_lambda_arn
}

module "ecs_lifecycle" {
  source              = "../../modules/ecs-lifecycle"
  scheduler_role_name = module.scheduler.dispatcher_role_name
  region              = var.region
  name_prefix         = var.name_prefix
  tags                = var.tags
}

module "eks_lifecycle" {
  source              = "../../modules/eks-lifecycle"
  scheduler_role_name = module.scheduler.dispatcher_role_name
  region              = var.region
  name_prefix         = var.name_prefix
  tags                = var.tags
  karpenter_mode      = false
}

module "log_hygiene" {
  source                 = "../../modules/log-hygiene"
  scheduler_role_name    = module.scheduler.dispatcher_role_name
  region                 = var.region
  name_prefix            = var.name_prefix
  tags                   = var.tags
  default_retention_days = 7
  sweep_untagged         = false
}
