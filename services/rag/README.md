# AISuite RAG service

Application code for the CMCS Agentic RAG pipeline (Phase 2 packaging).

## Architecture

### Cloud layout

Each environment deploys an internal ALB and ECS Fargate RAG API, a Step
Functions manifest workflow (pre-processing and embeddings Lambdas plus a
Fargate requirement review task), an SQS queue that notifies MuleSoft, and
private RDS Postgres with pgvector. S3, Secrets Manager, ECR, SQS, Step
Functions, and Bedrock sit outside the VPC but in the same account/region.

![AISuite Phase 2 architecture](../../docs/SISuite-Arch.png)

*Alt text: AWS reference architecture for AISuite Phase 2 VPC, ECS, RDS, S3, and Bedrock.*

### Pipeline data-flow

```mermaid
flowchart LR
  mule[MuleSoft] -->|POST /manifest| api[RAG_API]
  api --> sfn[Step_Functions]
  sfn --> preProcess[pre_processing]
  preProcess --> bda[Bedrock_BDA]
  bda --> postS3[PostProcessing_S3]
  postS3 --> ragProcess[rag_process]
  ragProcess --> embed[Bedrock_embeddings]
  embed --> pgvector[RDS_pgvector]
  pgvector --> review[requirement_review]
  review --> resultsS3[Temp_S3_results]
  sfn --> sqs[SQS_notification]
  sqs --> mule
  resultsS3 -->|GET results| api
  review --> llm[Bedrock_LLM]
```

1. **Manifest API**: MuleSoft uploads the documents, then posts `manifest.json`
   to `POST /manifest`. The API validates it and starts one workflow execution
   named after `requestKey`.
2. **Pre-processing** runs once for each manifest document. It runs Bedrock
   Data Automation, parses the text/table/image outputs, splits text into
   chunks, and writes one combined JSON per file to `RAG_Output/` in the
   post-processing bucket. Embedding starts only after every document succeeds.
3. **RAG process** creates a new `<requestKey>_<state>` table
   for the run and embeds every `RAG_Output/` JSON into it.
4. **Requirement review** (Fargate) reviews every `legalRequirements` item
   against that table and writes the results to S3.
5. **Notification**: an SQS message tells MuleSoft the run finished, and
   MuleSoft fetches the results from `GET /manifest/{requestKey}/results`.
6. **API** answers natural-language questions via search and a Bedrock
   foundation model.

### Retrieval

`search/database_searching/search.py` offers four strategies over the active
contract’s embeddings table:

| Method | What it does |
|--------|--------------|
| `semantic_search` | Cosine nearest neighbours via the pgvector HNSW index |
| `fulltext_search` | Postgres full-text search over the generated `search_tsv` column |
| `hybrid_search` | Both of the above in one round trip, fused with reciprocal rank fusion |
| `reranked_search` | `hybrid_search` for recall, then Cohere rerank for precision — available but not wired into the agents |

Hybrid is what the agents call, for both contract review and the query API.
Vector search alone misses exact contract vocabulary (statute cites, defined
terms, “shall not”); full-text alone misses paraphrased requirements. RRF needs
no score normalisation between the two, which matters because `ts_rank_cd` and
cosine distance are not on comparable scales.

Every row carries a **retrieval confidence**, which is the cosine similarity
(`1 - distance` from pgvector’s `<=>`) clamped to 0–1. `hybrid_search` scores the
lexical arm against the query vector too, so a chunk that only full-text found
still reports a confidence instead of a blank. The number is never shown to a
model — a model told a chunk scored 0.47 hands that back as its own confidence,
which would leave the two confidence columns in the workbook saying the same
thing twice.

### Retrieval policy

`search_contract` only retrieves. What an agent is *allowed* to retrieve lives in
`review_hooks`, a pydantic-ai `Hooks` capability in
`search/database_searching/agents.py` that both searching agents register, so a
limit only has to be right in one place.

| Hook | Policy |
|------|--------|
| `charge_search_budget` (`before_tool_execute`) | `MAX_SEARCHES` per requirement, then `ToolFailed`. A model that keeps searching instead of committing to a status is told to decide on what it has. Charged before the search runs, so a backend failure costs a search rather than letting the same error be retried forever. |
| `retry_failed_search` (`tool_execute_error`) | A psycopg or boto error becomes `ModelRetry("try a shorter query")`. The raw exception is logged, not handed to the model, which can do nothing with it. |

`ToolFailed` rather than returning a string that says the budget is gone: the call
did not happen, so recording it as a successful tool result misleads both the
model and the trace. The model still sees the reason and adapts, and it costs
nothing from the retry budget.

### Model resilience

`bedrock_hooks` in `search/database_searching/model_provider.py` is a second
capability, registered on **all four** agents — the analyst and the question agent
alongside `review_hooks`, and the challenger and adjudicator, which have no tools
and so need nothing else.

Its one hook, `retry_model_error` (`wrap_model_request`), re-sends a request that
came back as Bedrock's 424 `ModelErrorException` — up to `MODEL_ATTEMPTS` (3) with
a linear backoff. Nova Pro answers a tool-use turn with a malformed block often
enough to matter: three requirements out of 667 died on *"Model produced invalid
sequence as part of ToolUse"* in a full CRT run, each one a row a reviewer then has
to do by hand. botocore does not retry a 4xx, reasonably — but this particular one
is not the caller's fault, and the request that failed was fine, so the retry sends
it again unchanged.

Only that status is retried. A 400, an access denial, or an expired token would
fail identically three times over, and the run is better off surfacing it at once.
Throttling is already handled by botocore on the shared `bedrock-runtime` client.
Nothing changes on the normal path — a request that succeeds is not retried, so
the hook costs a run nothing until something breaks. Whatever still fails after
three attempts lands in `RequirementReview.error` and the Error column as before.

### What gets embedded

`data_preprocessing/parsing/parsed_text_data.py` drops text that would compete
with real provisions at retrieval time:

| Filter | Why |
|--------|-----|
| `SKIP_SUBTYPES` — `PAGE_NUMBER`, `FOOTER`, `HEADER` | A running footer embeds like any other chunk. This contract had 201 identical `RFP Boilerplate I 07012019` footers and 199 page numbers. |
| `MIN_CONTENT_CHARS` | Empty list scaffolding (`- \n- \n-`), a stray `[X]`, a bare `## J.` — nothing anyone could retrieve. |

Section headers are kept: they are how a requirement about a named section gets
found. Printed table-of-contents pages are **not** filtered out, so a query can
come back with a contents row — a section title against a page label — instead of
the provision it was asking about. The analyst prompt tells the model not to cite
one.

A chunk's position in the file comes from `page_indices` where BDA gives one and
from `locations[].page_index` where it does not, because a couple of hundred
elements only carry the latter and would otherwise land with no page — and a
chunk with no page cannot be cited.

### Page numbers

On a document with front matter, position in the file is not the number printed
on the page: this contract opens with 21 roman-numeral pages and then restarts at
1, so every citation in the body was 21 pages out from what the reviewer sees.
`printed_page_map()` in `parsed_text_data.py` reads the printed number instead —
BDA files it as a `PAGE_NUMBER` element, and on the odd page in the footer or
header, so those are read too but only after every `PAGE_NUMBER` has had its say.
Away from a `PAGE_NUMBER` element the text has to say what it is (`Page 12`), or
the `I` in the `RFP Boilerplate I 07012019` footer would read as page one.

`settle_page_numbers()` then fills the pages BDA read no number on and corrects
the ones it misread. Printed numbers run one to a page, so the step between a
page's position in the file and the number printed on it holds steady for as long
as the numbering does; where the numbered pages either side of a page agree on
that step, the page between them has to follow it. Where they disagree the page
is left as BDA read it, so the restart from `xxi` to `1` survives. On this
contract that lands all 204 pages: `i` to `xxi`, then `1` to `183`.

The number rides through pre-processing and embedding as the `printed_page`
metadata key, so it only reaches citations for documents ingested after this
change — older rows carry no `printed_page` and fall back to file position.

### Citations

Chunk metadata carries `doc_id`, the zero-based page index, and `printed_page`,
and that is all a citation is built from. `page_label()` in
`search/database_searching/review_models.py` renders the printed number as
`page 85`, falling back to the index stepped forward by one where there is none.
That is what the model sees in each chunk header and what lands in Where Found
and in the quotes on the RAG Analysis sheet. `page_numbers()` on
`RequirementReview` returns the same numbers bare, ordered by position in the
file, for the **Page number** column and the `Page number:` line in General
Comments — the column exists so a reviewer can turn to the pages, and citation
order is no help for that. File order rather than alphabetical, because
roman-numeral front matter and the body's own numbering do not sort together as
text. Where Found keeps citation order, because it pairs line for line with the
quotes underneath it. Each quote is headed with the document name as well as the
page, so a reviewer knows which file to open before turning to the page.

Chunk ids are never sent to the model. It used to be given them to cite with and
wrote them into its prose — "the contract text in chunk 3566 states" — which
means nothing to a reviewer reading the spreadsheet. `format_evidence()` in
`search/database_searching/agents.py` heads each passage with the page and
document only, so the model has nothing else to cite by, and `quoted_chunk()`
matches the quote it returns back to the passage it came from. That match is also
what `verified` means: the wording really is in the contract rather than
something the model composed. Reviews recorded before this change still carry
ids in their prose, so `in_reviewer_terms()` swaps them for the pages they came
from as the workbook is written.

## Running the service

Work from this directory (`services/rag`) so Python packages resolve. Install
deps from `requirements.txt` first. There is no Docker Compose local stack;
local runs still need AWS access (S3, Bedrock) and a reachable Postgres
(pgvector), or Secrets Manager credentials for the private RDS (often via
VPN/bastion).

### Entry points

| Mode | Local command | Cloud |
|------|---------------|--------|
| API | `python -m search.routes.endpoint` (or Docker image `CMD` → uvicorn) | Always-on ECS Fargate service on port `8001` |
| Pre-process | `data_preprocessing.pre_processing.handler` | Lambda, invoked by the manifest workflow (and `common/` S3 uploads) |
| Embeddings | `data_embeddings_storage.rag_process.handler` | Lambda, invoked by the manifest workflow (`create_table`, `embed`) and `RAG_Output/common/` S3 notifications |
| Requirement review | `REQUEST_KEY=<key> EMBEDDINGS_TABLE_NAME=embeddings_req_123_5fde4fd5_md python -m search.manifest_review` | Fargate task run by the manifest workflow |
| DB bootstrap | usually not local (needs master secret) | One-shot Fargate task: `python -m data_embeddings_storage.database.bootstrap` |

### API (local)

```sh
export API_HOST=0.0.0.0
export API_PORT=8001
# Optional: API_RELOAD=true
python -m search.routes.endpoint
```

| Endpoint | Purpose |
|----------|---------|
| `GET /health` | Health check |
| `POST /manifest` | Validate a MuleSoft manifest and start its run (see [Ingest](#ingest-manifest-workflow)) |
| `GET /manifest/{requestKey}` | Run status: `PROCESSING`, `COMPLETED` or `FAILED` |
| `GET /manifest/{requestKey}/results` | Reviewed requirements once the run completes |
| `GET /docs` | OpenAPI UI |

### Cloud operation

- **API**: deployed via the AISuite stack (desired count gated by
  `aisuite:activateApi`). Traffic is internal ALB only.
- **Manifest workflow**: the `IngestStateMachineArn`,
  `RequirementReviewTaskDefinitionArn`, `ManifestNotificationQueueUrl`/`Arn`
  and `ManifestNotificationDeadLetterQueueUrl` stack outputs identify the run
  orchestration and the MuleSoft notification queue.
- **Batch / bootstrap**: run the corresponding ECS task definitions on the
  private cluster/subnets. Stack outputs include bootstrap cluster name, task
  definition ARN, security group, and subnet IDs (`RunTask` contract).
- Bucket names and model IDs are injected via Lambda / ECS environment variables
  (see below), which override matching keys in `properties.<env>.ini`.

## Environment variables

Path, model, table and tuning defaults live in one file per environment under
`common/utils/`: [`properties.dev.ini`](common/utils/properties.dev.ini),
[`properties.qa.ini`](common/utils/properties.qa.ini),
[`properties.uat.ini`](common/utils/properties.uat.ini) and
[`properties.prod.ini`](common/utils/properties.prod.ini). `APP_ENV` (`dev`, `qa`, `uat` or
`prod`) picks the file; unset means `dev`. The files differ only in the environment's own bucket
and secret names, and `tests/test_contract_config.py` checks they keep the same keys. The env →
property mappings are `Helper.ENV_PROPERTY_OVERRIDES`. `Helper` applies env overrides first, then
`[default]`.

### Cloud (injected by CDK)

| Variable | Role |
|----------|------|
| `AWS_REGION` / `AWS_DEFAULT_REGION` | AWS region (search API, review task) |
| `DOCUMENTS_BUCKET` | Source documents bucket (pre-processing Lambda; the manifest API checks documents exist here) |
| `POST_PROCESSING_BUCKET` | BDA / RAG post-processing bucket (both Lambdas) |
| `PIPELINE_TEMP_BUCKET` | Temp bucket: BDA logs, `manifests/` and `manifest-results/` (pre-processing Lambda, search API, review task) |
| `DB_SECRET_ARN` (or `DB_SECRET_NAME`) | Secrets Manager secret for app DB credentials (embeddings Lambda, search API, review task) |
| `BEDROCK_MODEL_ID` | Foundation LLM |
| `BEDROCK_EMBED_MODEL_ID` | Embedding model |
| `INGEST_STATE_MACHINE_ARN` | Manifest workflow started by `POST /manifest` (search API) |
| `EMBEDDINGS_TABLE_NAME` | Table searched: default `embeddings` for the API; set per run by the workflow for the review task |
| `REQUEST_KEY` | Manifest run to review (review task; set per run by the workflow) |
| `REVIEW_CONCURRENCY` | Requirements reviewed at once (review task, default 4) |

**Bootstrap task only** (from Secrets Manager at task start; never put in task
env plain text, workflow args, or logs):

| Variable | Role |
|----------|------|
| `PGHOST`, `PGPORT`, `PGUSER`, `PGDATABASE`, `PGPASSWORD` | Master DB connection |
| `APP_PASSWORD` | Password for `aisuite_app` |

### Local development

There is no `.env` file and no dotenv loading. AWS credentials and the default
region come from the standard AWS CLI configuration (`aws configure`, or
`AWS_PROFILE` for a named profile) via the boto3 default credential chain;
database credentials always come from Secrets Manager.

| Variable | Role |
|----------|------|
| `APP_ENV` | Environment whose `properties.<env>.ini` is loaded: `dev` (default), `qa`, `uat`, `prod` |
| `AIPropFile` | Path to an alternate properties INI (absolute or relative); overrides `APP_ENV` |
| `DB_SECRET_ARN` / `DB_SECRET_NAME` | Secrets Manager secret for app DB credentials (INI `vector-db-admin-secret` otherwise) |
| `API_HOST`, `API_PORT`, `API_RELOAD` | API bind (defaults `0.0.0.0`, `8001`, `false`) |
| Same bucket/model vars as cloud | Optional overrides over the shipped INI |

Tuning values are read from the INI only: `embedding_dimension`,
`embedding_batch_size`, `db_pool_min`, `db_pool_max`.

Constraints: private RDS is not open to the public internet; Bedrock and S3
need valid account permissions for the non-prod (or prod) account you target.

## Specifying documents and contracts

MuleSoft lists the documents and requirements for each run in a manifest (see
below). There is no document-id filter on search.

### Ingest (manifest workflow)

MuleSoft uploads the documents to the documents bucket, then posts the
manifest:

```json
{
  "requestKey": "3f6c1e2a-8b4d-4c1e-9a77-2d5b0f1c9e41",
  "reviewType": "STREAMLINED",
  "state": "MD",
  "legalRequirements": [
    {"id": "a0X8z000001AbCdEAK", "itemNo": "2.1", "legalCite": "42 CFR 438.206", "requirement": "…"}
  ],
  "documents": [
    {"documentId": "DOC-001", "s3": {"bucket": "aisuite-dev-contract-rag", "path": "SUB-123/ATT-001/DOC-001/amendment.pdf"}}
  ]
}
```

`legalRequirements` can hold any number of items; they stay in S3 at
`manifests/<requestKey>/manifest.json` in the temp bucket rather than in the
workflow state. `requestKey` must match `^[A-Za-z0-9_-]{1,80}$`, start with a
letter or digit and be at most 38 characters, because it names the run's Postgres
table and the table's index names must fit in 63 characters (a UUID fits; table
names are quoted in SQL, so one starting with a digit is fine); `state` is a
two-letter code, ids and paths must be unique, and a manifest holds at most 500
documents.

| Response | When |
|----------|------|
| `202` `{requestKey, status: "PROCESSING", executionArn, documentCount, requirementCount, message}` | Manifest valid and the run started, or the same `requestKey` is still running |
| `400` `FAILED_VALIDATION` | Schema errors, a document that is not `.pdf`/`.docx`, is outside the documents bucket or is missing, two documents whose `RAG_Output` files would collide, or a serialized Step Functions workflow input exceeding 256 KiB |
| `409` | That `requestKey` already finished; resubmit with a new key |
| `502` `UPSTREAM_ERROR` / `503` `NOT_CONFIGURED` | S3 or Step Functions call failed / workflow ARN not set |

Every non-2xx body is `{"requestKey": "…", "status": "…", "errors": ["…"]}`.

The Step Functions execution, named after `requestKey`, then:

1. **Pre-processes** every document with the pre-processing Lambda
   (`data_preprocessing.pre_processing.handler`), at most 5 at once.
2. **Creates** this run's embeddings table
   `<requestKey>_<state>`: the request key in lower case with `-` turned into `_`,
   then the state code, e.g. `test-123-sr` + `WA` → `test_123_sr_wa`, or
   `3f6c1e2a-8b4d-4c1e-9a77-2d5b0f1c9e41` + `MD` → `3f6c1e2a_8b4d_4c1e_9a77_2d5b0f1c9e41_md`.
   Quote the name when querying it by hand: `SELECT count(*) FROM aisuite_schema."3f6c…_md";`
3. **Embeds** every `RAG_Output` JSON into that table with the embeddings Lambda
   (`data_embeddings_storage.rag_process.handler`) and fails the run if 0 chunks
   were produced across all documents.
4. **Reviews** every requirement in a Fargate task
   (`python -m search.manifest_review`) against that table and writes
   `manifest-results/<requestKey>/results.json`. Each item echoes `id`,
   `itemNo`, `legalCite` and `requirement`, and adds `siRecommendation`
   (`MET`/`UNCLEAR`), `confidence` (`HIGH`/`MEDIUM`/`LOW`), `foundIn`,
   `citedText`, `rationale` and `reasoning`. Finished items are checkpointed,
   so a retried task resumes where it stopped.
5. **Notifies** MuleSoft on the
   `macsuite-aisuite-<env>-mulesoft-sqs-queue` SQS
   queue:

   ```json
   {"requestKey": "…", "state": "MD", "reviewType": "STREAMLINED", "status": "COMPLETED",
    "requirementCount": 2, "embeddingsTable": "embeddings_req_123_5fde4fd5_md",
    "resultsPath": "/manifest/<requestKey>/results"}
   ```

   Any failed step sends `"status": "FAILED"`
   with `error` and `statusPath` (`/manifest/<requestKey>`) instead. Delivery is
   at least once, so consumers should dedupe on `requestKey` + `status`.

The stack provisions credentials, not SQS permissions, for the existing MuleSoft
IAM user. Before enabling the consumer, have the IAM owner verify
`sqs:ReceiveMessage`, `sqs:DeleteMessage`, `sqs:ChangeMessageVisibility`,
`sqs:GetQueueAttributes`, and `sqs:GetQueueUrl` on the notification queue and,
if MuleSoft processes dead letters, on the DLQ. Use the stack outputs
`ManifestNotificationQueueArn` and `ManifestNotificationDeadLetterQueueArn`.

MuleSoft then calls `GET /manifest/<requestKey>/results` (`409` while the run is
still processing, `404` if the key is unknown, `413` if an unpaginated response
exceeds the buffered REST limit; optional `offset` and `limit` query parameters
paginate large runs with `X-Total-Count` and `X-Next-Offset` headers). The S3
uploads themselves no longer trigger any Lambda.

Output for `<folder>/<file>.pdf` in the post-processing bucket:

- `<folder>_bdaoutput/<file>/` raw BDA output
- `<folder>_bdaoutput/BDA{Text,Table,Image}Output/`-style per-kind JSONs named
  `<file>-preprocessed-{text,table,image}.json`
- `RAG_Output/<folder>/<file>.json`, the text, table and image items combined
  into one list. Text is split into 1,024-character chunks with a 30-character
  overlap (`data_preprocessing/recursive_text_splitter.py`).

Re-embedding a file into the same table first deletes that file's rows, so a
retried step does not duplicate vectors.

Both Lambdas are standard Lambda functions in the VPC's private subnets with a
15-minute timeout (the Lambda maximum). Each runs at most 5 files at once and
scales to zero when idle. The workflow retries throttled calls with backoff and
failed calls twice.

### Search (API)

The agent accepts a natural-language `query` and an optional `contract` table
name. When `contract` is omitted, the search API reads the table named by
`EMBEDDINGS_TABLE_NAME` (default `embeddings`); passing a manifest run's
`<requestKey>_<state>` table name searches that run's embeddings.

## Shared buckets (dev)

| Role | Dev bucket |
|------|------------|
| Source documents (input) | `aisuite-dev-contract-rag` |
| BDA / RAG post-processing | `aisuite-dev-contract-rag-post-processing` |
| Pipeline temp / summary logs | `aisuite-dev-llm-pipeline-temp` |

Deployed bucket names come from env (`DOCUMENTS_BUCKET`, `POST_PROCESSING_BUCKET`,
`PIPELINE_TEMP_BUCKET`).
## One-time DB bootstrap (app user)

CDK manages an on-demand Fargate task that bootstraps the private RDS database.
It reuses the batch ECS cluster, ECR repository, immutable batch image tag,
private subnets, and application security group. It is a one-shot task
definition, not an ECS service.

Run the task after the initial infrastructure deploy and after pushing the
corresponding batch image. The stack outputs `BootstrapClusterName`,
`BootstrapTaskDefinitionArn`, `BootstrapSecurityGroupId`, and
`BootstrapSubnetIds` as the `RunTask` contract. Deployment workflow automation
is handled separately.

ECS injects `PGHOST`, `PGPORT`, `PGUSER`, `PGDATABASE`, and `PGPASSWORD` from
the master database secret and `APP_PASSWORD` from the app database secret.
The values are resolved by the ECS execution role at task startup; they must
not be supplied through task-definition environment values, workflow
arguments, or logs.

The bootstrap entrypoint is
`data_embeddings_storage.database.bootstrap`. It runs idempotently and:

- creates the `vector` and `pg_trgm` extensions;
- creates the dedicated `aisuite_schema` (not `public`) for application objects;
- migrates any legacy `public.embeddings*` tables into `aisuite_schema`;
- creates each contract’s embeddings table (from `properties.<env>.ini`) and HNSW,
  metadata GIN, trigram GIN, and full-text GIN indexes matching `table_setup.py`;
- creates `aisuite_app` or safely updates its password from the app secret;
- creates the shared `aisuite_app_owner` NOLOGIN group role, grants it to
  both rotation logins, and reassigns `aisuite_schema` (tables and sequences)
  to that owner so index DDL succeeds under either Secrets Manager login;
- grants `CONNECT` on the database and schema/table privileges on
  `aisuite_schema` to `aisuite_app` and `aisuite_app_clone` (Secrets Manager
  multi-user rotation), including `CREATE` on the app schema for idempotent
  table setup;
- sets each app role’s `search_path` to `aisuite_schema, public`; and
- grants default table DML and sequence usage/select privileges in
  `aisuite_schema` for objects created by the bootstrap master role.

Runtime connections set `search_path` on pool init so unqualified table names
resolve to `aisuite_schema` regardless of which rotation login is active.
A fresh environment needs bootstrap (or the master SQL remediation below)
before the app path can create indexes.

### Operator remediation (VPN + CLI)

```sh
export AWS_PROFILE=aisuite-dev
./scripts/psql-rag.sh --master -v ON_ERROR_STOP=1 -f scripts/sql/init-aisuite-schema.sql
./scripts/psql-rag.sh --probe
```

`init-aisuite-schema.sql` creates the schema, migrates leftover
`public.embeddings*`, installs `aisuite_app_owner`, reassigns object
ownership, and grants both app roles (not full table DDL).

After bootstrap, applications use
`aisuite/{env}/rag-app-db-credentials`, not the master
`rag-db-credentials` secret. Schema DDL remains a privileged bootstrap
responsibility.
