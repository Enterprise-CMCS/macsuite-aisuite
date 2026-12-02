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

- **Unit tests** (`.github/workflows/unit-tests.yml`): Vitest on pull requests
  and pushes to `main`.
- **CI** (`.github/workflows/ci.yml`): type-check and CDK synth for all
  environments on pull requests and pushes to `main`.
- **Deploy** (`.github/workflows/deploy.yml`): push to `main` deploys `dev`;
  `workflow_dispatch` can target `dev` / `qa` / `uat` / `prod` via GitHub
  Environments and `AISUITE_DEPLOY_ROLE_ARN`. Deploy also re-runs type-check
  and unit tests before assuming the OIDC role.

## CrowdStrike Falcon

The RAG API task can run the Falcon container sensor. It is opt-in per GitHub
Environment via variables:

- `AISUITE_FALCON_ENABLED=true` — injects the sensor (raises dev/qa API tasks
  to 512 CPU / 1024 MiB).
- `AISUITE_FALCON_IMAGE` — optional override of the pinned sensor image.
- `AISUITE_FALCON_REGISTRY_SECRET_NAME` — optional Secrets Manager secret
  (`username`/`password`) if the registry requires authentication.

Before enabling, each account needs a `crowdstrike/falcon` secret with `cid`
and `provisioningToken` keys, and the private subnets must reach the image
registry. If the secret uses a customer-managed KMS key, grant the API
execution role `kms:Decrypt`. The private subnets must also reach the Falcon
cloud endpoints for your tenant. After activation in dev, verify the init
container exits `0`, the API target is healthy, and the task appears in Falcon
with the `rag-api-dev` tag. The flag does not instrument the review or database
bootstrap tasks.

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
