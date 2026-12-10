# Coordinator and planner flow

```mermaid
flowchart LR
    A["1. Human requests a plan"] --> B["2. Planner reviews ticket repositories"]
    B --> C["3. Human answers questions and approves the plan"]
    C --> D["4. Coordinator dispatches work and humans review PRs"]
    D --> E["5. Verify the Epic and request Release Pending"]
    D -->|"Scope changes"| B
```

The initial repository review uses `review-context.yaml` and every direct Epic
child's Jira evidence, regardless of Team. It preserves existing Team values
and recommends the control ticket's Team for children without one; it never
changes Jira Team fields. Those tickets remain human-routed until ownership is
aligned. The control ticket lists known mappings and asks the human to
specify missing ones. Add any requested `repo:` labels to the Epic and answer
on the control ticket with a new `/coord plan` comment. Affected
tickets receive `dev-bot-needs-info` until a revised review resolves them.

The planner then checks each ticket's Definition of Ready: a clear goal,
verifiable completion criteria, roughly one PR of work, known modules, and
known dependencies. Its Definition of Done states what must be true to finish;
verification describes how to prove it. The human approves the resulting DAG.
Jira stores the plan, decisions, and progress so local state can be rebuilt.

See the [planner setup guide](../instance/rbac-project-coordinator/planner/README.md)
for the full workflow.
