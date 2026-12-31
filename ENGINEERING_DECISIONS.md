# When should an agent restart a service?

A failing health check tells you that customers are affected. It cannot tell you whether a restart will help. Infra-Ops separates the investigation, permission to act and confirmation of recovery.

## Follow the incident

In the [Docker demo](README.md#try-it), checkout starts leaking connections after about four minutes. This walkthrough describes the decision points. The screenshots show the application, and the questions below explore alternative outcomes.

![Overview with an incident waiting for approval](docs/images/overview.png)

<details>
<summary><strong>1 · What if the model blames the database but the logs disagree?</strong></summary>

The graph searches for phrases proposed by the model. Zero matches rule out that explanation. A match still needs an evidence check. The graph can try another hypothesis, then hands the incident to a person after three unsuccessful rounds. A stopped container takes a separate path based on its exit state.

</details>

<details>
<summary><strong>2 · What if an operator disables restarts during the investigation?</strong></summary>

The approval step rechecks permission. Even a supported diagnosis cannot grant the model access to a shell. The target comes from the monitored service. A container already in a restart loop does not get another restart recommendation.

</details>

<details>
<summary><strong>3 · Has a successful restart fixed the leak?</strong></summary>

Two consecutive healthy checks close the incident. If the service keeps failing for five minutes, a person takes over. In the demo the leak returns after another four minutes. Restarting restores availability temporarily. The application still needs a code fix.

![Service history and incident timeline](docs/images/service.png)

</details>

## How the investigation works

```mermaid
flowchart TD
  A[Service alert] --> B{Container stopped?}
  B -->|Yes| C[Inspect exit state]
  B -->|No| D[Collect recent errors]
  D -->|Errors| E[Propose a cause and search logs]
  D -->|No leads| F[Hand off to operator]
  E --> G{Evidence supports cause?}
  G -->|Retry available| E
  G -->|No retries left| F
  G -->|Yes| H[Apply restart policy]
  C --> H
  H -->|Eligible| I{Operator approves?}
  H -->|Ineligible| F
  I -->|Yes| J[Restart and monitor]
  I -->|No| K[Record refusal]
```

## Why keep the model local?

Local inference keeps the log analysis on the host and makes CPU time a visible cost. In the project's [five simulated failures](README.md#choosing-a-model), Qwen 2.5 7B chose the intended action in five cases and Llama 3.2 3B in three. Both misses were conservative. Five cases are too few to estimate reliability in production.

## Review the implementation

- [Investigation graph](infraops/agent/graph.py) contains the evidence check, retry limit and restart decision.
- [Docker proxy](deploy/docker-proxy.cfg) limits the operations available to the application. Read access to container settings still matters because they can contain credentials.
- [Local tests](README.md#development) cover the application. Use a disposable database for the database tests.

A useful next experiment is to repeat the same incidents with unrelated log lines mixed in and count unnecessary restarts separately from missed recoveries.

---

[Project overview](README.md) · [Workflow configuration](.github/workflows/ci.yml) · [More projects](https://github.com/Vishwa-manikandan)
