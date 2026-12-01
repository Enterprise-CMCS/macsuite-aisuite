import * as cdk from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import { describe, expect, it } from "vitest";

import { AisuiteInfrastructureStack } from "../src/aisuite-infrastructure-stack";
import { STUB_VPC_CONTEXT_KEY } from "../src/constructs/networking-construct";
import { getDeploymentConfig } from "../src/deployment-config";

function synthesize(): Template {
  const app = new cdk.App({ context: { [STUB_VPC_CONTEXT_KEY]: true } });
  const config = getDeploymentConfig("dev");
  const stack = new AisuiteInfrastructureStack(app, config.stackName, {
    deploymentConfig: config,
    env: config.awsEnvironment,
    stackName: config.stackName,
  });

  return Template.fromStack(stack);
}

describe("api gateway + waf", () => {
  const template = synthesize();

  it("creates a VPC Link V2 in private subnets", () => {
    template.hasResourceProperties("AWS::ApiGatewayV2::VpcLink", {
      SubnetIds: Match.anyValue(),
      SecurityGroupIds: Match.anyValue(),
    });
  });

  it("routes methods through the VPC link to the internal ALB", () => {
    template.hasResourceProperties("AWS::ApiGateway::Method", {
      AuthorizationType: "AWS_IAM",
      Integration: Match.objectLike({
        ConnectionType: "VPC_LINK",
        IntegrationTarget: Match.anyValue(),
      }),
    });
  });

  it("requires IAM authorization on both root and proxy methods", () => {
    const methods = Object.values(
      template.findResources("AWS::ApiGateway::Method"),
    );

    expect(methods).toHaveLength(2);
    expect(
      methods.map(({ Properties }) => Properties.AuthorizationType),
    ).toEqual(["AWS_IAM", "AWS_IAM"]);
  });

  it("uses a client certificate for backend authentication", () => {
    const certificates = template.findResources(
      "AWS::ApiGateway::ClientCertificate",
    );
    const [certificateId] = Object.keys(certificates);
    expect(certificateId).toBeDefined();

    template.hasResourceProperties("AWS::ApiGateway::Stage", {
      ClientCertificateId: {
        "Fn::GetAtt": [certificateId, "ClientCertificateId"],
      },
    });
  });

  it("creates a regional web ACL associated with the stage", () => {
    template.hasResourceProperties("AWS::WAFv2::WebACL", { Scope: "REGIONAL" });
    template.resourceCountIs("AWS::WAFv2::WebACLAssociation", 1);
  });

  it("counts requests matched by the managed body-size rule", () => {
    template.hasResourceProperties("AWS::WAFv2::WebACL", {
      Rules: Match.arrayWith([
        Match.objectLike({
          Statement: {
            ManagedRuleGroupStatement: {
              Name: "AWSManagedRulesCommonRuleSet",
              VendorName: "AWS",
              RuleActionOverrides: [
                {
                  Name: "SizeRestrictions_BODY",
                  ActionToUse: { Count: {} },
                },
              ],
            },
          },
        }),
      ]),
    });
  });
});
