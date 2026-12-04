import { createReadStream } from "node:fs";
import { open, rm } from "node:fs/promises";
import { ConfigServiceClient, DescribeConfigurationRecorderStatusCommand, SelectResourceConfigCommand } from "@aws-sdk/client-config-service";
import { PutObjectCommand, S3Client } from "@aws-sdk/client-s3";
import { collect } from "./collect.mjs";

function clientFor(region) {
  const client = new ConfigServiceClient({ region });
  return {
    async status() {
      const response = await client.send(new DescribeConfigurationRecorderStatusCommand({}));
      return response.ConfigurationRecordersStatus ?? [];
    },
    select: NextToken => client.send(new SelectResourceConfigCommand({
      Expression: "SELECT accountId, awsRegion, resourceType, resourceId, resourceName, arn",
      Limit: 100, NextToken,
    })),
  };
}

export async function handler() {
  const path = "/tmp/resources.jsonl";
  const file = await open(path, "w", 0o600);
  try {
    let count;
    try {
      count = await collect(process.env.RECORDER_REGION, process.env.ACCOUNT_ID,
        new Date().toISOString(), clientFor, page => file.writeFile(page));
    } finally {
      await file.close();
    }
    const Key = "latest/resources.jsonl";
    await new S3Client({}).send(new PutObjectCommand({
      Bucket: process.env.REPORT_BUCKET, Key, Body: createReadStream(path), ContentType: "application/x-ndjson",
    }));
    return { resources: count, key: Key };
  } finally {
    await rm(path, { force: true });
  }
}
