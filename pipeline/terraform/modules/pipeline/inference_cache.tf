# Access to the inference cache tables (RFC 095), which every pipeline date shares.
# The code creates the tables on first use.

locals {
  inference_cache_s3_tables_bucket_arn = "arn:aws:s3tables:eu-west-1:${data.aws_caller_identity.current.account_id}:bucket/${local.infra_critical.catalogue_pipeline_table_bucket_name}"

  inference_cache_namespace   = "wellcomecollection_catalogue"
  inference_cache_table_names = ["image_features", "image_properties"]
}

data "aws_iam_policy_document" "inference_cache_read" {
  statement {
    actions = [
      "s3tables:GetNamespace",
      "s3tables:ListNamespaces",
      "s3tables:ListTables",
      "s3tables:GetTableBucket",
    ]
    resources = [local.inference_cache_s3_tables_bucket_arn]
  }

  # A table's ARN ends in its id, so the two tables are selected by name.
  statement {
    actions = [
      "s3tables:GetTableMetadataLocation",
      "s3tables:GetTable",
      "s3tables:GetTableData",
    ]
    resources = ["${local.inference_cache_s3_tables_bucket_arn}/table/*"]

    condition {
      test     = "StringEquals"
      variable = "s3tables:namespace"
      values   = [local.inference_cache_namespace]
    }

    condition {
      test     = "StringEquals"
      variable = "s3tables:tableName"
      values   = local.inference_cache_table_names
    }
  }
}

data "aws_iam_policy_document" "inference_cache_read_append" {
  source_policy_documents = [data.aws_iam_policy_document.inference_cache_read.json]

  # The first write creates the tables. CreateTable cannot be limited to a table name.
  statement {
    actions = [
      "s3tables:CreateNamespace",
      "s3tables:CreateTable",
    ]
    resources = [local.inference_cache_s3_tables_bucket_arn]
  }

  statement {
    actions = [
      "s3tables:PutTableData",
      "s3tables:UpdateTableMetadataLocation",
    ]
    resources = ["${local.inference_cache_s3_tables_bucket_arn}/table/*"]

    condition {
      test     = "StringEquals"
      variable = "s3tables:namespace"
      values   = [local.inference_cache_namespace]
    }

    condition {
      test     = "StringEquals"
      variable = "s3tables:tableName"
      values   = local.inference_cache_table_names
    }
  }
}

# The commit step of the image inferrer state machine, which appends the rows the
# inference tasks staged in S3 to the cache tables and deletes the staged files.
module "inference_cache_commit_lambda" {
  count  = var.image_inference.use_cache ? 1 : 0
  source = "../pipeline_lambda"

  service_name = "image-inference-cache-commit"
  description  = "Appends the rows that inference tasks staged in S3 to the inference cache tables."

  pipeline_date       = var.pipeline_date
  ecr_repository_name = data.aws_ecr_repository.unified_pipeline_lambda.name

  image_config = {
    command = ["inferrer.steps.commit_cache.lambda_handler"]
  }

  # Appending one group of staged files, at most 128 MB of Parquet, takes up to
  # 1.5 GB.
  memory_size = 4096
  timeout     = 900

  environment_variables = {
    PIPELINE_DATE    = var.pipeline_date
    GRAPH_DATE       = var.graph_date
    S3_TABLES_BUCKET = local.infra_critical.catalogue_pipeline_table_bucket_name
  }
}

data "aws_iam_policy_document" "inference_cache_commit_staged_files" {
  statement {
    actions   = ["s3:ListBucket"]
    resources = ["arn:aws:s3:::wellcomecollection-catalogue-graph"]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["graph-*/pipeline-${var.pipeline_date}/inferrer/staged/*"]
    }
  }

  statement {
    actions = ["s3:GetObject", "s3:DeleteObject"]
    resources = [
      "arn:aws:s3:::wellcomecollection-catalogue-graph/graph-*/pipeline-${var.pipeline_date}/inferrer/staged/*"
    ]
  }
}

data "aws_iam_policy_document" "inference_cache_commit" {
  source_policy_documents = [
    data.aws_iam_policy_document.inference_cache_read_append.json,
    data.aws_iam_policy_document.inference_cache_commit_staged_files.json,
    data.aws_iam_policy_document.inference_manager_cloudwatch_write.json,
  ]
}

resource "aws_iam_role_policy" "inference_cache_commit" {
  count  = var.image_inference.use_cache ? 1 : 0
  role   = module.inference_cache_commit_lambda[0].lambda_role_name
  policy = data.aws_iam_policy_document.inference_cache_commit.json
}

# The copy step of the image inferrer state machine, which writes augmented
# documents for the images whose inferred data is cached.
module "inference_cache_copy_lambda" {
  count  = var.image_inference.use_cache ? 1 : 0
  source = "../pipeline_lambda"

  service_name = "image-inference-cache-copy"
  description  = "Writes augmented image documents from the rows of the inference cache tables."

  pipeline_date       = var.pipeline_date
  ecr_repository_name = data.aws_ecr_repository.unified_pipeline_lambda.name

  image_config = {
    command = ["inferrer.steps.copy_from_cache.lambda_handler"]
  }

  memory_size = 2048
  timeout     = 900

  environment_variables = merge(
    {
      S3_TABLES_BUCKET = local.infra_critical.catalogue_pipeline_table_bucket_name
    },
    local.image_inference_env_vars,
  )

  vpc_config = {
    subnet_ids = local.network_config.subnets
    security_group_ids = [
      local.network_config.ec_privatelink_security_group_id,
      aws_security_group.egress.id,
    ]
  }
}

data "aws_iam_policy_document" "inference_cache_copy" {
  source_policy_documents = [
    data.aws_iam_policy_document.inference_manager_pipeline_storage_secret_read.json,
    data.aws_iam_policy_document.inference_manager_s3_read.json,
    data.aws_iam_policy_document.inference_cache_read.json,
    data.aws_iam_policy_document.inference_manager_cloudwatch_write.json,
  ]
}

resource "aws_iam_role_policy" "inference_cache_copy" {
  count  = var.image_inference.use_cache ? 1 : 0
  role   = module.inference_cache_copy_lambda[0].lambda_role_name
  policy = data.aws_iam_policy_document.inference_cache_copy.json
}
