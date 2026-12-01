import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { discoverAgentProfiles } from "../../../../../dev-bot/packages/agent-dispatcher/dist/agent-profiles.js";
import { containsSecretTemplate } from "../../../../../dev-bot/packages/agent-dispatcher/dist/secret-rendering.js";
import { validateConfig, validateResolvedParams } from "../../../../../dev-bot/packages/preflights/dist/index.js";
import { createPopulatedRegistry } from "../../../../../dev-bot/packages/preflights/dist/preflights/index.js";

test("coordinator preflight declares current catalog settings without project secrets", async () => {
  const profiles = await discoverAgentProfiles(fileURLToPath(new URL("../../../../../", import.meta.url)));
  const coordinator = profiles.find((profile) => profile.name === "rbac-project-coordinator");
  const entry = coordinator.preflights.find((item) => item.id === "fabric-project-state");
  assert.deepEqual(entry.with, {
    controlLabel: "dev-bot-coordinator",
    teamFieldId: "customfield_10001",
    implementationLabel: "hcc-ai-platform-accessmanagement",
    project: "RHCLOUD",
    includeBacklog: true,
  });
  assert.equal(containsSecretTemplate(entry.with), false);
  assert.equal(coordinator.sandboxEnv.FABRIC_JIRA_PROJECT, undefined);
  const registry = createPopulatedRegistry();
  assert.deepEqual(profiles.map(({ name }) => name), [
    "rbac-config", "rbac-config-konflux", "rbac-config-pr-label",
    "rbac-config-review", "rbac-project-coordinator",
  ]);
  for (const profile of profiles) {
    const config = validateConfig(profile.preflights, registry, {
      deferValue: containsSecretTemplate,
    });
    if (profile.name === "rbac-config-pr-label") {
      assert.ok(config.ok);
      const status = config.entries.find(({ id }) => id === "gh-pr-status");
      assert.equal(status.params.task_key_prefix, "pr-label:");
      assert.deepEqual(status.params.feedback_bot_authors, ["coderabbitai", "coderabbitai[bot]"]);
    }
    assert.equal(config.ok, true, `${profile.name}: ${JSON.stringify(config)}`);
  }
  assert.equal(validateResolvedParams(registry.get("fabric-project-state"), entry.with).ok, true);
});
