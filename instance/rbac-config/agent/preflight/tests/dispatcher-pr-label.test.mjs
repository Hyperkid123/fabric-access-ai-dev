import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { discoverAgentProfiles } from "../../../../../dev-bot/packages/agent-dispatcher/dist/agent-profiles.js";
import { createPreflightRunContext, validateConfig } from "../../../../../dev-bot/packages/preflights/dist/index.js";
import { createPopulatedRegistry } from "../../../../../dev-bot/packages/preflights/dist/preflights/index.js";

test("PR-label profile discovers a labeled bot PR", async () => {
  const root = fileURLToPath(new URL("../../../../../", import.meta.url));
  const profile = (await discoverAgentProfiles(root)).find((item) => item.name === "rbac-config-pr-label");
  assert.ok(profile);
  const registry = createPopulatedRegistry();
  const config = validateConfig(profile.preflights, registry);
  assert.equal(config.ok, true, JSON.stringify(config));
  const entry = config.entries.find((item) => item.id === "fabric-pr-label");
  assert.ok(entry);
  const context = createPreflightRunContext({
    instanceId: "label-instance",
    repos: { demo: { upstream: "https://github.com/org/demo" } },
    memory: { baseUrl: "http://memory:8080", fetch: async () => Response.json({ items: [], total: 0 }) },
    proxy: {
      baseUrl: "https://proxy.example/devbot-proxy",
      fetch: async (url, init) => {
        assert.ok(url.endsWith("/graphql"));
        assert.match(JSON.parse(init.body).variables.search, /label:"dev-bot"/);
        return Response.json({ data: { search: { nodes: [{
          number: 7,
          title: "[RHCLOUD-7] Fix issue",
          url: "https://github.com/org/demo/pull/7",
          headRefName: "bot/RHCLOUD-7",
          author: { login: "platex-rehor-bot" },
          isCrossRepository: false,
          maintainerCanModify: false,
        }], pageInfo: { hasNextPage: false } } } });
      },
    },
  });
  const result = await registry.get(entry.id).run(context, entry.params);
  assert.equal(result.status, "start", result.content);
  const payload = JSON.parse(result.content.split("\n\n")[0]);
  assert.equal(payload.prs[0].task_key, "pr-label:org/demo#7");
});
