export async function collect(region, account, collectedAt, clientFor, writePage) {
  let count = 0;
  const client = clientFor(region);
  const statuses = await client.status();
  if (!statuses.some(status => status.recording)) {
    throw new Error(`No active AWS Config recorder in ${region}`);
  }
  let token;
  do {
    const page = await client.select(token);
    const rows = [];
    for (const result of page.Results) {
      const resource = JSON.parse(result);
      if (resource.awsRegion !== region) continue;
      if (resource.accountId !== account || !resource.resourceType || !resource.resourceId) {
        throw new Error(`Unexpected AWS Config resource identity in ${region}`);
      }
      rows.push(JSON.stringify({
        account_id: account, region,
        resource_type: resource.resourceType, resource_id: resource.resourceId,
        resource_name: resource.resourceName ?? null, arn: resource.arn ?? null, collected_at: collectedAt,
      }));
    }
    if (rows.length) await writePage(`${rows.join("\n")}\n`);
    count += rows.length;
    token = page.NextToken;
  } while (token);
  return count;
}
