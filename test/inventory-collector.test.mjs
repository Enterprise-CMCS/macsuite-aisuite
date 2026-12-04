import { describe, expect, it, vi } from "vitest";
import { collect } from "../services/inventory/collect.mjs";

describe("account inventory", () => {
  it("reads every page but exports only resources recorded with region us-east-1", async () => {
    const calls = [];
    const rows = [];
    const clientFor = region => ({
      status: async () => [{ recording: true }],
      select: async token => {
        calls.push([region, token]);
        const resource = {
          accountId: "test", awsRegion: region, resourceType: "AWS::S3::Bucket",
          resourceId: token || "first", configuration: { private: true },
        };
        return {
          Results: [resource, { ...resource, awsRegion: "global" }, { ...resource, awsRegion: "us-west-2" }].map(row => JSON.stringify(row)),
          NextToken: !token ? "second" : undefined,
        };
      },
    });
    const count = await collect("us-east-1", "test", "now", clientFor,
      page => rows.push(...page.trimEnd().split("\n").map(line => JSON.parse(line))));
    expect(count).toBe(2);
    expect(calls).toEqual([["us-east-1", undefined], ["us-east-1", "second"]]);
    expect(rows[1]).toEqual({
      account_id: "test", region: "us-east-1", resource_type: "AWS::S3::Bucket",
      resource_id: "second", resource_name: null, arn: null, collected_at: "now",
    });
  });

  it("rejects an unrecorded region instead of reporting it as empty", async () => {
    const select = vi.fn();
    await expect(collect("us-east-1", "test", "now", () => ({
      status: async () => [{ recording: false }], select,
    }), vi.fn())).rejects.toThrow("No active AWS Config recorder in us-east-1");
    expect(select).not.toHaveBeenCalled();
  });
});
