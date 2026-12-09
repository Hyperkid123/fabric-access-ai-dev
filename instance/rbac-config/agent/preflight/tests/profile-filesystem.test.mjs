import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { discoverAgentProfiles } from "../../../../../dev-bot/packages/agent-dispatcher/dist/agent-profiles.js";

test("rbac-config requests /dev/shm for Celery POSIX semaphores", async () => {
  const root = fileURLToPath(new URL("../../../../../", import.meta.url));
  const profiles = await discoverAgentProfiles(root);
  const rbacConfig = profiles.find((profile) => profile.name === "rbac-config");

  assert.ok(rbacConfig, "rbac-config profile is discovered");
  assert.deepEqual(rbacConfig.sandboxReadWrite, ["/dev/shm"]);
});
