# RDS

locals {
  id_minter_rds_instances = {
    "2026-07-03" = module.id_minter_rds_2026_07_03
    "2026-10-20" = module.id_minter_rds_2026_10_20
  }
}

output "id_minter_rds" {
  value = {
    for name, instance in local.id_minter_rds_instances : name => {
      cluster_id                      = instance.rds_cluster_id
      cluster_arn                     = instance.rds_cluster_arn
      ingress_security_group_id       = instance.ingress_security_group_id
      master_user_secret_arn          = instance.master_user_secret_arn
      identifiers_api_read_role_arn   = instance.identifiers_api_read_role_arn
      identifiers_api_read_secret_arn = instance.identifiers_api_read_secret_arn
      subnet_group_name               = instance.subnet_group_name
    }
  }
}

output "vhs_miro_read_policy" {
  value = module.vhs_miro.read_policy
}

output "vhs_miro_table_name" {
  value = module.vhs_miro.table_name
}

output "vhs_miro_assumable_read_role" {
  value = module.vhs_miro.assumable_read_role
}

# S3 Tables

output "catalogue_pipeline_table_bucket_name" {
  value = aws_s3tables_table_bucket.catalogue_pipeline.name
}

# Elasticsearch cluster

output "es_cluster_2026_07_03" {
  sensitive = true
  value = {
    https_endpoint     = module.es_cluster_2026_07_03.https_endpoint
    username           = module.es_cluster_2026_07_03.username
    password           = module.es_cluster_2026_07_03.password
    private_host       = module.es_cluster_2026_07_03.private_host
    public_host        = module.es_cluster_2026_07_03.public_host
    port               = module.es_cluster_2026_07_03.port
    protocol           = module.es_cluster_2026_07_03.protocol
    read_only_username = module.es_cluster_2026_07_03.read_only_username
    read_only_password = module.es_cluster_2026_07_03.read_only_password
  }
}

output "es_cluster_2026_10_20" {
  sensitive = true
  value     = module.es_serverless_2026_10_20.es_cluster
}

output "es_serverless_vpce_security_group_id" {
  value = aws_security_group.es_serverless_vpce.id
}

output "sagemaker_runtime_vpce_security_group_id" {
  value = aws_security_group.sagemaker_runtime_vpce.id
}

output "sagemaker_runtime_vpce_id" {
  value = aws_vpc_endpoint.sagemaker_runtime_eu_west_2.id
}
