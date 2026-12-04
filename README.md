# macsuite-aisuite

Greenfield TypeScript AWS CDK application for OY2-40308.

Logical stages `dev` / `qa` / `uat` map to the shared non-prod AWS account;
`prod` maps to the prod account. GitHub Actions assumes an OIDC deploy role per
account — see [`.github/oidc/README.md`](.github/oidc/README.md).

## Architecture

Each environment deploys one stack (`aisuite-{env}-infrastructure`): an
imported CloudTamer VPC hosts an internal ALB and ECS Fargate RAG API, on-demand
ECS batch tasks (pre-processing, RAG process, DB bootstrap), and private RDS
Postgres with pgvector. S3, Secrets Manager, ECR, and Bedrock sit outside the
VPC but in the same account/region.

![AISuite Phase 2 architecture](docs/aisuite-phase2-architecture.drawio.png)

*Alt text: AWS reference architecture for AISuite Phase 2 VPC, ECS, RDS, S3, and Bedrock.*
Open or edit the diagram in [diagrams.net](https://app.diagrams.net/) by
loading `docs/aisuite-phase2-architecture.drawio.png` (PNG with embedded draw.io XML).

## Setup

```sh
nvm use                 # Node pin in .nvmrc (engines allow Node >=22)
corepack enable         # activates pnpm from packageManager
pnpm install
```

If Corepack is unavailable: `npx --yes pnpm@11.7.0 install`.

## CI and deploy

For on-demand, account-wide AWS resource reports, see the
[inventory deployment and collection instructions](docs/account-inventory.md).

- **Unit tests** (`.github/workflows/unit-tests.yml`): Vitest on pull requests
  and pushes to `main`.
- **CI** (`.github/workflows/ci.yml`): type-check and CDK synth for all
  environments on pull requests and pushes to `main`.
- **Deploy** (`.github/workflows/deploy.yml`): push to `main` deploys `dev`;
  `workflow_dispatch` can target `dev` / `qa` / `uat` / `prod` via GitHub
  Environments and `AISUITE_DEPLOY_ROLE_ARN`. Deploy also re-runs type-check
  and unit tests before assuming the OIDC role.

## MuleSoft SQS credentials

QA and UAT keep their existing `/mulesoft/<env>/sqs-iam-user-credentials`
secret names. CloudFormation copies the current dev secret value into each at
deployment; neither stack creates an IAM access key. Dev and prod are unchanged.
The CloudFormation execution role needs `secretsmanager:GetSecretValue` on
`/mulesoft/dev/sqs-iam-user-credentials` (and `kms:Decrypt` for a customer-managed key).

**Required before deploying to existing QA and UAT stacks:** perform a separate
retain-only update in each environment. Start from its currently deployed template,
keep the existing MuleSoft `AWS::IAM::AccessKey` logical ID and properties, and set
`DeletionPolicy: Retain` and `UpdateReplacePolicy: Retain` on that resource.
Review the change set for no key replacement or removal, apply it, wait for
`UPDATE_COMPLETE`, and verify both policies in the deployed template. **Do not
skip this update:** removing the resource first can revoke the existing key.

Then deploy the key-free template. Verify the change set removes the key with
retention and updates the existing secret in place. Refresh MuleSoft's cached
credentials and verify queue access. The old keys remain active but unmanaged.
These secrets are copies, not aliases: after a dev credential rotation, refresh
both copies before retiring the previous shared key; an unchanged stack deploy
does not refresh the dynamic reference.

## CrowdStrike Falcon

The opt-in Falcon template instruments the RAG API and requirement-review
tasks, not the database bootstrap task. **Keep `AISUITE_FALCON_ENABLED` unset
or `false` for Fargate deployments:** Fargate does not support the required
`linuxParameters.tmpfs`. Use `true` only for local synthesis and template tests.

- `AISUITE_FALCON_ENABLED=true` — injects the sensor (raises dev/qa API tasks
  to 512 CPU / 1024 MiB).
- `AISUITE_FALCON_IMAGE` — optional override of the pinned sensor image.
- `AISUITE_FALCON_REGISTRY_SECRET_NAME` — optional Secrets Manager secret
  (`username`/`password`) if the registry requires authentication.

Before enabling, each account needs a `crowdstrike/falcon` secret with `cid`
and `provisioningToken` keys, and the private subnets must reach the image
registry. If the secret uses a customer-managed KMS key, grant the API
execution role `kms:Decrypt`. The private subnets must also reach the Falcon
cloud endpoints for your tenant. The synthesized workload tags distinguish
`rag-api-<env>` from `requirement-review-<env>`.

## CDK bootstrap

Modern stack synthesis needs a one-time `CDKToolkit` bootstrap in each AWS
account before `cdk deploy`. CI synth does not require it; deploy does.

Non-prod is bootstrapped. Prod still needs bootstrap before the first prod
deploy. Details: [`.github/oidc/README.md`](.github/oidc/README.md#cdk-bootstrap).

Agent/contributor working rules: see [`AGENTS.md`](AGENTS.md).

## License

This project is in the public domain within the United States. Copyright and
related rights worldwide are waived through the
[CC0 1.0 Universal](https://creativecommons.org/publicdomain/zero/1.0/)
public domain dedication; see [`LICENSE`](LICENSE).
