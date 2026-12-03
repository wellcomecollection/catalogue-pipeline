# Access to the inference cache tables (RFC 095), which every pipeline date shares.
# The code creates the tables on first use. No role has these policies yet.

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
