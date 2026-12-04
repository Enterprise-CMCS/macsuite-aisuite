import { fileURLToPath } from "node:url";
import * as cdk from "aws-cdk-lib";
import * as athena from "aws-cdk-lib/aws-athena";
import * as glue from "aws-cdk-lib/aws-glue";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as qs from "aws-cdk-lib/aws-quicksight";
import * as s3 from "aws-cdk-lib/aws-s3";
import type { Construct } from "constructs";
import { DEFAULT_REGION } from "./deployment-config";

const columns = ["account_id", "region", "resource_type", "resource_id", "resource_name", "arn", "collected_at"];

export class InventoryStack extends cdk.Stack {
  constructor(scope: Construct, id: string) {
    super(scope, id, { env: { region: DEFAULT_REGION } });
    const bucket = new s3.Bucket(this, "Reports", {
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      encryption: s3.BucketEncryption.S3_MANAGED,
      versioned: true,
      removalPolicy: cdk.RemovalPolicy.RETAIN,
      lifecycleRules: [
        { prefix: "latest/", noncurrentVersionExpiration: cdk.Duration.days(90) },
        { prefix: "queries/", expiration: cdk.Duration.days(7), noncurrentVersionExpiration: cdk.Duration.days(7) },
      ],
    });
    const collector = new lambda.Function(this, "Collector", {
      runtime: lambda.Runtime.NODEJS_22_X,
      code: lambda.Code.fromAsset(fileURLToPath(new URL("../services/inventory", import.meta.url))),
      handler: "index.handler",
      timeout: cdk.Duration.minutes(15),
      memorySize: 1024,
      reservedConcurrentExecutions: 1,
      environment: {
        RECORDER_REGION: DEFAULT_REGION,
        ACCOUNT_ID: this.account,
        REPORT_BUCKET: bucket.bucketName,
      },
    });
    collector.addToRolePolicy(new iam.PolicyStatement({
      actions: ["config:DescribeConfigurationRecorderStatus", "config:SelectResourceConfig"],
      resources: ["*"],
      conditions: { StringEquals: { "aws:RequestedRegion": DEFAULT_REGION } },
    }));
    bucket.grantPut(collector, "latest/resources.jsonl");

    const database = new glue.CfnDatabase(this, "Database", {
      catalogId: this.account, databaseInput: { name: "aisuite_account_inventory" },
    });
    const table = new glue.CfnTable(this, "Resources", {
      catalogId: this.account, databaseName: database.ref,
      tableInput: {
        name: "resources", tableType: "EXTERNAL_TABLE",
        parameters: { classification: "json" },
        storageDescriptor: {
          columns: columns.map(name => ({ name, type: "string" })),
          location: bucket.s3UrlForObject("latest/"),
          inputFormat: "org.apache.hadoop.mapred.TextInputFormat",
          outputFormat: "org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat",
          serdeInfo: { serializationLibrary: "org.openx.data.jsonserde.JsonSerDe" },
        },
      },
    });
    const workgroup = new athena.CfnWorkGroup(this, "WorkGroup", {
      name: "aisuite-account-inventory",
      workGroupConfiguration: {
        enforceWorkGroupConfiguration: true,
        resultConfiguration: {
          outputLocation: bucket.s3UrlForObject("queries/"),
          encryptionConfiguration: { encryptionOption: "SSE_S3" },
        },
      },
    });
    new athena.CfnNamedQuery(this, "Summary", {
      name: "Resource count by region and type", database: database.ref, workGroup: workgroup.ref,
      queryString: "SELECT region, resource_type, count(*) AS resources FROM resources GROUP BY region, resource_type ORDER BY resources DESC",
    });
    new cdk.CfnOutput(this, "CollectorName", { value: collector.functionName });
    new cdk.CfnOutput(this, "InventoryLocation", { value: bucket.s3UrlForObject("latest/resources.jsonl") });

    if (this.node.tryGetContext("inventoryDashboard") !== "true") return;
    const principal = new cdk.CfnParameter(this, "QuickSightPrincipalArn", {
      type: "String", description: "Existing QuickSight user or group ARN for dashboard viewers.",
    }).valueAsString;
    const source = new qs.CfnDataSource(this, "Source", {
      awsAccountId: this.account, dataSourceId: "aisuite-account-inventory",
      name: "AISuite account inventory", type: "ATHENA",
      dataSourceParameters: { athenaParameters: { workGroup: workgroup.ref } },
    });
    const dataset = new qs.CfnDataSet(this, "DataSet", {
      awsAccountId: this.account, dataSetId: "aisuite-account-inventory", name: "Account resources",
      importMode: "DIRECT_QUERY",
      physicalTableMap: { resources: { relationalTable: {
        dataSourceArn: source.attrArn, catalog: "AwsDataCatalog", schema: database.ref, name: table.ref,
        inputColumns: columns.map(name => ({ name, type: "STRING" })),
      } } },
    });
    const dashboard = new qs.CfnDashboard(this, "Dashboard", {
      awsAccountId: this.account, dashboardId: "aisuite-account-inventory", name: "AISuite account inventory",
      permissions: [{ principal, actions: ["quicksight:DescribeDashboard", "quicksight:ListDashboardVersions", "quicksight:QueryDashboard"] }],
      definition: {
        dataSetIdentifierDeclarations: [{ identifier: "resources", dataSetArn: dataset.attrArn }],
        sheets: [{ sheetId: "inventory", name: "Resource inventory", visuals: [{
          tableVisual: { visualId: "resource-list", chartConfiguration: { fieldWells: {
            tableUnaggregatedFieldWells: { values: columns.map(name => ({
              fieldId: name, column: { dataSetIdentifier: "resources", columnName: name },
            })) },
          } } },
        }] }],
      },
    });
    new cdk.CfnOutput(this, "DashboardArn", { value: dashboard.attrArn });
  }
}
