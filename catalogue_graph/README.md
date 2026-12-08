# Catalogue graph pipeline

Code and infrastructure for building the catalogue graph and populating the `works-indexed` and `concepts-indexed`
Elasticsearch indexes which power the catalogue API. The catalogue graph is a knowledge graph storing all Wellcome
catalogue works and concepts as well as external concepts and the relationships between them.

See the following RFCs for more context:

* [RFC 062: Wellcome Collection Graph overview and next steps](https://github.com/wellcomecollection/docs/tree/main/rfcs/062-knowledge-graph)
* [RFC 064: Graph data model](https://github.com/wellcomecollection/docs/tree/main/rfcs/064-graph-data-model/README.md)
* [RFC 066: Catalogue graph pipeline](https://github.com/wellcomecollection/docs/blob/main/rfcs/066-graph_pipeline/README.md)

## Pipeline orchestration

Pipeline execution is orchestrated using several state machines defined in AWS Step Functions. There are two main state
machines: `catalogue-pipeline-monthly` and `catalogue-pipeline-incremental`.

### Catalogue pipeline monthly

The monthly pipeline is responsible for downloading _source concepts_ from external sources (such as Library of
Congress, Wikidata, and MeSH), extracting relevant _entities_ (nodes and edges), and adding them to the catalogue graph.
Each node represents a source concept (e.g. a Library of Congress name), and each edge represents a relationship between
two nodes (e.g. a Wikidata concept A is _broader than_ a Wikidata concept B).

The `catalogue-pipeline-monthly` state machine consists of the following steps:

1. _Extractors_: Extract entities from all external sources by running `extractor` ECS tasks. Stream the results to CSV
   files stored in S3. Each task corresponds to a combination of source type and entity type (e.g. one task to extract
   LoC Concept nodes, and a separate one to extract LoC Concept edges). Individual tasks run in sequence (Wikidata API
   rate limits prevent us from running them in parallel).
2. _Bulk loaders_: Load extracted entities into the catalogue graph
   using [Neptune bulk loader](https://docs.aws.amazon.com/neptune/latest/userguide/bulk-load.html). Each CSV file
   outputted as part of the *Extractors* step is loaded separately using the `catalogue-graph-bulk-loader` state
   machine.
3. _Graph removers_: Remove unused nodes and edges from the catalogue graph by comparing entities bulk loaded as
   part of the current run to those loaded as part of the previous run.

The state machine is scheduled to run on a monthly basis, but can be triggered manually when needed.

### Catalogue pipeline incremental

The incremental pipeline populates final works and concepts indexes using data from the catalogue graph and from
the denormalised index (`works_denormalised`). The pipeline uses an incremental approach, only processing works
and concepts which changed within a given time window (as determined by the `indexed_at` timestamp, which the
denormalised index's ingest pipeline sets when a work is written, or `state.mergedTime` for works without it).

The `catalogue-pipeline-incremental` state machine consists of the following steps:

1. _Open PIT_: Opens
   a [point in time](https://www.elastic.co/docs/api/doc/elasticsearch/operation/operation-open-point-in-time) (PIT)
   against the denormalised index. This PIT is used by all subsequent steps when reading data from the index to ensure
   consistency.
2. _Extractors_: Extract entities from the denormalised index. Stream the results to CSV files stored in S3. Individual
   extractor tasks run in parallel.
3. _Bulk loaders_: See [Catalogue pipeline monthly](#catalogue-pipeline-monthly) section above.
4. _Ingestors_: Index work and concept documents into final Elasticsearch indexes.

The state machine is scheduled to run every 15 minutes, processing the latest 15-minute window. For example,
the execution starting at 08:00:00 would process all denormalised work documents which were modified between 07:45:00
and 08:00:00.

### Which pipeline owns which entities

The split between the two pipelines is not just a matter of scheduling. Building a graph from scratch means running
the monthly pipeline and then the incremental pipeline, so the monthly pipeline may only produce entities whose
endpoints it creates itself.

Concretely: any edge which starts at a catalogue `Work`, `Concept` or `Image` node must be produced by the
incremental pipeline, because those nodes do not exist until the incremental extractors have run. Loading such an
edge from the monthly pipeline fails the bulk load with `FROM_OR_TO_VERTEX_ARE_MISSING`. This applies to
`Concept -[HAS_SOURCE_CONCEPT]-> SourceConcept` edges from every source, including the Wellcome name authority,
whose source concept nodes come from the monthly pipeline but whose edges come from the `catalogue_concepts`
extractor.

There is a matching dependency in the other direction. The incremental `catalogue_concepts` extractor decides which
source concepts a catalogue concept links to by reading `loc_*__nodes.csv`, `mesh_*__nodes.csv` and
`weco_concepts__nodes.csv` from `graph-{graph_date}/pipeline-{pipeline_date}/graph_bulk_loader/full/`, so the
monthly extractors must have run for that `graph_date` before the incremental pipeline can produce concept edges.

## Running the pipeline manually

State machines can be triggered manually via
the [AWS console](https://eu-west-1.console.aws.amazon.com/states/home?region=eu-west-1#/statemachines).

Some state machines require JSON input. For example, the `catalogue-pipeline-incremental` requires input
in the following format:

```json
{
  "pipeline_date": "2025-08-14",
  "index_date": "dev",
  "window": {
    "start_time": "2025-10-07T06:00:00Z",
    "end_time": "2025-10-07T08:00:00Z"
  }
}
```

The `start_time` property is optional. If not specified, it will automatically be set to `<end_time> - 15 minutes`.

When running against a deployed pipeline, also pass `index_dates`, copied from the input of a recent scheduled
execution. Without it each index name is built from the pipeline date, which is not always the index the scheduled
runs read and write.

## Full reindex

When running a full reindex from source data (i.e. fully populating the denormalised index), the incremental pipeline
can keep running as usual, processing the latest 15-minute window every 15 minutes.

To reprocess all works or concepts *without* repopulating the denormalised index, run the relevant state machine or
Lambda function in *full reindex* mode by leaving out the `window` property from the input. At the moment, some services
(e.g. `ingestor_loader` when processing concepts, or `ingestor_indexer` when processing works) only support full reindex
mode locally, since they are deployed as Lambda functions and processing all records would exceed the 15-minute
execution time limit.

## Editing the Wellcome name authority

`src/graph/sources/weco_concepts/wellcome_collection_authority.csv` holds the Wellcome Collection's own overrides
for concept labels, descriptions and images. Each row is keyed by the canonical id of the catalogue concept it
overrides, and becomes two entities in the graph: a `SourceConcept` node from the monthly pipeline, and a
`HAS_SOURCE_CONCEPT` edge from the incremental pipeline.

After adding or changing a row, both halves need to run before the override reaches the API:

1. Run the monthly pipeline (or just the `weco_concepts` nodes extractor and bulk loader) so the `SourceConcept`
   node exists.
2. Run the incremental pipeline in full reindex mode, i.e. `graph-extractors-incremental-{pipeline_date}` followed
   by `graph-bulk-loaders-incremental-{pipeline_date}` with the `window` property left out of the input and
   `index_dates` included (see [Running the pipeline manually](#running-the-pipeline-manually)).

Step 2 is required, not optional. The incremental pipeline only extracts concepts attached to works modified inside
its window, so on the normal 15-minute schedule a newly added row does not get its edge until some work carrying
that concept happens to be updated. There is no error when this happens: the concept simply keeps its original
label, description and images. `integration/graph/test_graph_queries.py::test_weco_authority_nodes_link_to_concepts`
is what catches it.

## Service overview

The pipeline consists of several Lambda functions, all of which run from a single shared container image
(`unified_pipeline_lambda`) published to ECR; each function specifies its own module entrypoint via
`image_config.command` in Terraform.

Graph Lambda functions:

* `extractor`: Extracts a single entity type (nodes or edges) from a single source (e.g. LoC Names) and streams the
  transformed entities into the specified destination. To support longer execution times, the `extractor` is also
  available as an ECS task.
  Supported destinations include S3, SNS, and Neptune:
    * S3 is used when loading many entities in bulk via the Neptune bulk loader.
    * Neptune is used when loading a smaller number of entities directly into the cluster using openCypher queries.
    * SNS is used when loading entities using openCypher queries via the `indexer` Lambda function. This method was
      originally used for loading large numbers of entities into the cluster, but has since been superseded by the bulk
      load method and might be removed in the future.
* `bulk_loader`: Triggers a Neptune bulk load of a single S3 file created by the `extractor` service.
* `bulk_load_poller`: Checks the status of a bulk load job.
* `indexer`: Consumes openCypher queries from the SNS topic populated by the `extractor` Lambda function and runs them
  against the Neptune cluster. (There is an SQS queue between the SNS topic and the Lambda function and queries are
  consumed via an event source mapping). (This Lambda function is not in use at the moment.)
* `graph_remover`: Removes nodes and edges from the Neptune cluster. Nodes/edges are removed if they existed in a
  previous bulk load file but no longer exist in the latest one. Keeps an append-only log of deleted
  and added nodes/edges (with a retention period of one year) for debugging purposes.

Elasticsearch ingestor Lambda functions:

* `ingestor_loader`: Queries the denormalised index for all works which changed within a given time window,
  supplementing returned documents with data from the catalogue graph, creating final work or concept
  documents, and loading the results into parquet files in S3. The loader also writes pipeline reports and publishes
  execution metrics directly.
* `ingestor_indexer`: Consumes parquet files from S3, loading final documents into Elasticsearch. The indexer writes
  pipeline reports directly as part of the indexing step.
* `ingestor_deletions`: Removes indexed concepts from Elasticsearch if corresponding 'Concept' nodes were removed from
  the catalogue graph. Uses the append-only log of deleted IDs created by the `graph_remover` to decide which
  documents to remove.
* `ingestor_relabelled_works`: Compares the last two full concepts ingests and returns the IDs of the works which
  display a concept whose label changed, so the nightly `graph-concepts-full` state machine can re-ingest them. Work
  documents hold a copy of the concept's label, and nothing else marks a work as changed when its concept changes.
  Above `max_work_ids` it writes a report and returns no IDs, leaving the decision to a human.

### Processing mode compatibility

| Service                         |                Full mode                 |        Window mode        |      ID mode       |
|---------------------------------|:----------------------------------------:|:-------------------------:|:------------------:|
| **Extractor**                   |            ✓ all transformers            | ✓ Wellcome catalogue only |    ✓ works only    |
| **Bulk Loader**                 |            ✓ all transformers            | ✓ Wellcome catalogue only |    ✓ works only    |
| **Graph Remover (Full)**        | ✓ external (non-Wellcome catalogue) only |             ✗             |         ✗          |
| **Graph Remover (Incremental)** |        ✓ Wellcome catalogue only         | ✓ Wellcome catalogue only |    ✓ works only    |
| **Ingestor Loader**             |            ✓ works + concepts            |    ✓ works + concepts     | ✓ works + concepts |
| **Ingestor Indexer**            |            ✓ works + concepts            |    ✓ works + concepts     | ✓ works + concepts |
| **Ingestor Deletions**          |             ✓ concepts only              |      ✓ concepts only      |  ✓ concepts only   |

## Source code organisation

The `src` directory contains all Python source code for the graph pipeline (Python 3.13). Each Lambda's handler lives
in a module exposing a `lambda_handler` function (invoked by AWS) and often a `local_handler` for ad‑hoc local runs.

Because all Lambdas share one container image, anything added to `src` (and declared in `pyproject.toml`) becomes
immediately available to every function after the next image build. Terraform modules set:

```
package_type = "Image"
image_uri    = "${aws_ecr_repository.unified_pipeline_lambda.repository_url}:prod"
image_config = { command = ["path.to.module.lambda_handler"] }
```

This simplifies dependency management and keeps runtime versions consistent. There are no `.zip` artifacts or
per-function `runtime`/`filename` settings anymore.

Subdirectories contain various modules and are shared by all Lambda functions.

* The `clients` directory contains the `LambdaNeptuneClient` and `LocalNeptuneClient` classes, both subclassing from
  `BaseNeptuneClient`. These classes are responsible for all communication with the Neptune client. This includes making
  openCypher API calls and triggering bulk loads.
* The `converters` directory contains classes for converting Pydantic models into a format expected by Neptune. This
  also includes converting various data types into a Neptune-compatible format. For example, lists are converted
  into a `||`-separated string (since Neptune does not support storing lists/arrays).
* The `models` directory contains Pydantic models for representing all node and edge types stored in the graph. Every
  entity extracted from a source must first be converted into one of these models before being loaded into the graph.
* The `query_builders` directory contains various utility functions for constructing openCypher queries (e.g. UNWIND
  queries) from a list of Pydantic entities.
* The `sources` directory contains classes for extracting entities from their source and streaming them for further
  processing. Each source class must implement the `stream_raw` method which must `yield` a single entity from the
  source.
* The `transformers` directory contains classes for transforming raw entities returned from the relevant source class
  into Pydantic models and streaming them to the desired destination. Each transformer class must subclass from the
  `BaseTransformer` class and implement an `transform_node` method (which accepts a single raw entity dictionary, and
  returns a single Pydantic model) and an `extract_edges` method (which also accepts a single raw entity dictionary, and
  yields a single Pydantic model). The BaseTransformer class implements a `stream_to_<destination>` method for each
  supported destination.

## Setting up the project

Run `uv sync` to install the project dependencies.

## Deployment

The pipeline deploys automatically on push to main via the
[catalogue-graph-ci](https://github.com/wellcomecollection/catalogue-pipeline/blob/main/.github/workflows/catalogue-graph-ci.yml)
GitHub action. This builds & pushes the unified container image to ECR and updates all Lambda functions (Terraform
apply).

### Manual deployment

For ad‑hoc (non‑CI) deployment of the shared Lambda image:

```shell
# Ensure you are logged into AWS
aws sso login

# Docker login ECR public (to pull base images)
aws ecr-public get-login-password \
--region us-east-1 \
--profile platform-developer | docker login \
--username AWS \
--password-stdin public.ecr.aws

# Docker login ECR private (to push built image)
aws ecr get-login-password \
--profile platform-developer | docker login \
--username AWS \
--password-stdin 760097843905.dkr.ecr.eu-west-1.amazonaws.com

# From ./catalogue_graph/ build and tag the image
docker buildx build --platform linux/amd64 \
--provenance=false \
-t 760097843905.dkr.ecr.eu-west-1.amazonaws.com/uk.ac.wellcome/unified_pipeline_lambda:dev \
--build-arg PYTHON_IMAGE_VERSION=$(cat .python-version) \
-f lambda.Dockerfile .

# Push the built image to ECR
docker push 760097843905.dkr.ecr.eu-west-1.amazonaws.com/uk.ac.wellcome/unified_pipeline_lambda:dev

# Update a particular Lambda function to use the new image
aws lambda update-function-code \
--function-name catalogue-2026-09-30-my_lambda_name \
--image-uri 760097843905.dkr.ecr.eu-west-1.amazonaws.com/uk.ac.wellcome/unified_pipeline_lambda:dev \
--profile platform-developer \
--publish
```

Extractor ECS image (separate service) can be built/pushed similarly using the `extractor` target.

## Local execution

You can invoke handlers directly without building the container (fast iteration) or run inside the container for closer
parity.

Direct module invocation (bulk load status example):

```shell
AWS_PROFILE=platform-developer uv run python -m graph.steps.bulk_load_poller --load-id=<some_id>
```

Extractor example:

```shell
AWS_PROFILE=platform-developer \
uv run python -m graph.steps.extractor \
  --transformer-type=wikidata_linked_loc_concepts \
  --entity-type=nodes \
  --stream-destination=void \
  --sample-size=10 \
  --is-local
```

## Graph clusters

Graphs are identified by a `graph_date`. Each dated graph has its own Neptune cluster
and a dedicated S3 prefix in the shared catalogue graph bucket for pipeline outputs.

A dedicated experimental graph with `graph_date` set to `dev` is available for local development and ad-hoc testing.

When a new graph cluster is provisioned, it needs to be fully populated using both the monthly pipeline (to add
concepts from external ontologies) and the incremental pipeline in `full` mode (to add catalogue works, concepts,
and images). To avoid running the full monthly pipeline (which is very slow),
use the [copy_monthly_bulk_load_files notebook](notebooks/copy_monthly_bulk_load_files.ipynb). It copies bulk load files
from the existing cluster's S3 location to the new cluster's location. Once these files are available to the new
cluster, use the monthly bulk loader state machine to load them to the graph, skipping the lengthy extraction step.

## Local Neptune experimentation

To run experimental Neptune queries locally, you can use the notebook in the `notebooks` directory. This notebook
connects to a Neptune instance running in the cloud and allows you to run openCypher queries against it.

The notebook uses utility functions from the graph pipeline project. To ensure these functions are accessible,
add the project to your PYTHONPATH or run Jupyter with uv:

```sh
uv run --with jupyter jupyter lab
```

## Running with local Elasticsearch

To run Elasticsearch locally, you can use `elasticsearch.docker-compose.yml` to start a local Elasticsearch instance.

`docker compose -f elasticsearch.docker-compose.yml up`

This will start Elasticsearch on `localhost:9200`, and Kibana on `localhost:5601`. Point local scripts or the container
at it via the normal env vars.

## Container entrypoints summary

| Lambda (logical name) | image_config.command                             |
|-----------------------|--------------------------------------------------|
| bulk_loader           | graph.steps.bulk_loader.lambda_handler           |
| bulk_load_poller      | graph.steps.bulk_load_poller.lambda_handler      |
| graph_remover         | graph.steps.graph_remover.lambda_handler         |
| indexer               | indexer.lambda_handler                           |
| ingestor_loader       | ingestor.steps.ingestor_loader.lambda_handler    |
| ingestor_indexer      | ingestor.steps.ingestor_indexer.lambda_handler   |
| ingestor_deletions    | ingestor.steps.ingestor_deletions.lambda_handler |
| pit_opener            | graph.steps.pit_opener.lambda_handler            |

All use the same ECR image tagged `:prod` in Terraform (promotion strategy can be revised later to use digests or staged
tags).

