import { App } from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import { expect, it } from "vitest";
import { InventoryStack } from "../src/inventory-stack";

it.each(["true", "false"])("wires the on-demand inventory pipeline with dashboard=%s", flag => {
  const template = Template.fromStack(new InventoryStack(new App({ context: { inventoryDashboard: flag } }), "Test"));
  template.resourceCountIs("AWS::Events::Rule", 0);
  template.hasResourceProperties("AWS::Lambda::Function", {
    Environment: { Variables: { REPORT_BUCKET: Match.anyValue(), RECORDER_REGION: "us-east-1" } },
  });
  template.hasResourceProperties("AWS::IAM::Policy", {
    PolicyDocument: { Statement: Match.arrayWith([Match.objectLike({
      Action: ["config:DescribeConfigurationRecorderStatus", "config:SelectResourceConfig"],
      Condition: { StringEquals: { "aws:RequestedRegion": "us-east-1" } },
    })]) },
  });
  template.hasResourceProperties("AWS::Glue::Table", {
    TableInput: { Name: "resources", StorageDescriptor: { Location: Match.anyValue() } },
  });
  template.hasResourceProperties("AWS::Athena::NamedQuery", { WorkGroup: Match.anyValue() });
  template.resourceCountIs("AWS::QuickSight::Dashboard", flag === "true" ? 1 : 0);
  if (flag === "true") {
    template.hasResourceProperties("AWS::QuickSight::DataSet", { ImportMode: "DIRECT_QUERY" });
    expect(template.toJSON().Parameters.QuickSightPrincipalArn).toBeDefined();
  }
});
