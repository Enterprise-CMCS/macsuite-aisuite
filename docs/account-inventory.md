# Account resource inventory

Deploy this independent CDK stack **once per account** (once for shared non-prod,
once for prod), in `us-east-1`. It is not part of application deployments.
The collector queries only the `us-east-1` AWS Config recorder;
it does not use or create an aggregator or change recorder settings.
It includes unrelated workloads and untagged resources. Restrict dashboard
viewers, bucket access and invocation permissions accordingly.

**Coverage:** this is the current inventory visible to AWS Config advanced
queries, not a census of every AWS service. Unsupported types, resources not
recorded, deleted resources, and records not marked `us-east-1` (including
global records) are not covered. Enable the desired recording types in
`us-east-1`. Config discovery can lag live changes. An inactive
recorder or a failed page fails collection without publishing a partial report.

## Deploy and collect

Use the target account's credentials, with CDK bootstrapped in `us-east-1`.
First deploy the storage, catalog, Athena workgroup and collector. For example:

```sh
pnpm exec cdk deploy --app "pnpm exec tsx bin/inventory.ts"
```

Invoke `CollectorName` from the stack outputs. No event payload, cron schedule,
or application deployment is required. For a synchronous CLI invocation:

```sh
aws lambda invoke --region us-east-1 --function-name <CollectorName> --cli-read-timeout 910 inventory-result.json
```

Check that the CLI response has no `FunctionError` and the response file has a
resource count. The versioned S3 object at `InventoryLocation` contains one
JSON record per line: account, region, resource type, ID, name, ARN and scan
timestamp. Only a completed scan replaces it. Previous versions expire after
90 days. A run must fit the Lambda 15-minute timeout and 512 MiB temporary disk.

In Athena select workgroup `aisuite-account-inventory` and database
`aisuite_account_inventory`. Run the saved **Resource count by region and type**
query, or `SELECT * FROM resources`. The explicit Glue schema needs no crawler.

## Add the QuickSight dashboard

QuickSight must already be subscribed in the reporting region. Authorize its
service role for Athena, the Glue table, reading the inventory bucket's `latest/`
prefix and reading/writing results in `queries/`. Grant Lake Formation access if
it governs the catalog. Then redeploy the **same stack** with the viewer's
existing QuickSight user or group ARN (not an IAM role ARN):

```sh
pnpm exec cdk deploy --app "pnpm exec tsx bin/inventory.ts" -c inventoryDashboard=true --parameters QuickSightPrincipalArn=<viewer-arn>
```

Keep the dashboard context on subsequent updates. Open the dashboard identified
by `DashboardArn`. Its table queries the latest snapshot directly through Athena;
there is no SPICE refresh or separate ingestion schedule. Collection does not
read secret values, object contents, or full resource configurations.
