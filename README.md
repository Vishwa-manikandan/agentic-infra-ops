# Infra-Ops

![Infra-Ops — API latency spikes → Logs point to a timeout → Restart needs approval](docs/motion/workflow.svg)

**Python · LangGraph · Ollama · Prometheus · Loki · Docker**

Infra-Ops watches your services, finds out why one is failing, and asks before it fixes anything.

**[Try the interactive simulation ↗](https://vishwa-agent-demos.funnycurio512.chatgpt.site/#ops)** — Review logs, approve or decline a restart and test a recovery or relapse. No Docker installation or live infrastructure.

**[When should an agent restart a service?](ENGINEERING_DECISIONS.md)** · [Run locally](#try-it) · [Model comparison](#choosing-a-model) · [CI runs](https://github.com/Vishwa-manikandan/agentic-infra-ops/actions/workflows/ci.yml)

The local demo includes a checkout service that leaks database connections. [Follow the incident without installing Docker](ENGINEERING_DECISIONS.md#follow-the-incident).

It reads metrics and alerts from Prometheus and logs from Loki. When something breaks, a language
model running on your own machine works out the likely cause, and the app checks that cause against
the logs. If a restart would clear it, the request waits for a person. After the restart, Infra-Ops
keeps watching until the service has really recovered.

![Overview with an incident waiting for approval](docs/images/overview.png)

## Try it

You need Docker with Compose, about 8 GB of free memory and 15 GB of disk.

```bash
git clone https://github.com/Vishwa-manikandan/agentic-infra-ops
cd agentic-infra-ops
docker compose --profile demo up --build -d
docker compose logs app        # shows your setup code
```

1. Open <http://localhost:8080>, enter the setup code and create the owner account.
2. Choose the services to watch and turn on **Allow restarts**.
3. Wait about five minutes.

The demo profile runs three small web services. One of them, `checkout`, starts leaking database
connections after four minutes and really fails until it is restarted. Nothing in the app is
simulated: it finds this failure the same way it would find yours. After a restart the leak begins
again four minutes later. To see a crash instead, run `docker compose kill notifications`.

The first start also downloads the model (4.7 GB). The overview shows how far it is, and incidents
that open in the meantime are investigated when it is done.

## Watch your own services

1. Add a job for each service to `deploy/prometheus.yml`. The standard readings expect the metrics
   `http_requests_total` (with a `status` label) and `http_request_duration_seconds`. If yours are
   named differently, change the queries on the service's page.
2. Run `docker compose up -d` without the demo profile, then
   `docker compose restart prometheus`.
3. In the app, choose **Services**, then **Add a service**.

Logs and restarts work for containers on the same Docker host. Name the Prometheus job after the
Compose service and they are matched for you. To use a Prometheus or Loki you already run, set
`PROMETHEUS_URL` and `LOKI_URL` in `.env`.

## How an incident goes

1. **Notice.** Every 30 seconds it checks the share of failing requests, whether the service is up,
   firing Prometheus alerts, and bursts of the same error in the logs. Each service has at most one
   open incident.
2. **Investigate.** It first looks at the container. If that has stopped, the exit code says enough,
   and the app offers to start it again without asking the model. If it keeps crashing, no restart
   is offered. Otherwise it reads the logs, and the model proposes a cause and exact phrases that
   should be in them. The app runs those searches itself. A cause with no matching lines is
   rejected, whatever the model says. After three failed attempts, or when the logs hold no errors
   or warnings, a person is asked.
3. **Decide.** The model only says where the fault lives: in memory, configuration, code, disk or
   another system. Code turns that into an action, and only a fault in memory leads to a restart.
4. **Approve.** An operator or owner approves or declines. Permission is checked again at that moment.
   Where the app found no cause, they can also choose to restart the service themselves.
5. **Confirm.** Two good readings in a row close the incident. If it is still failing after five
   minutes, it goes to a person and is never reported as fixed.

Each service has a page with charts of its failing requests, response time and traffic over the last
hour, day or week.

![A service's page with its charts and incidents](docs/images/service.png)

```mermaid
flowchart LR
  P[Prometheus] --> A[Infra-Ops app]
  L[Loki] --> A
  A <--> O[Ollama, local model]
  A --> U[Person approves]
  U --> D[Restricted Docker proxy]
  D --> C[Your containers]
  C -->|metrics| P
  C -->|logs, through Alloy| L
```

## Safety

- **No shell and no generated commands.** The only action in the code is restarting one container
  that an owner has allowed. The model never supplies the container name or any command text.
- **A narrow path to Docker.** The app can't see the Docker socket. A proxy passes on container
  reads, log reads and restarts, and refuses everything else (`deploy/docker-proxy.cfg`). Anyone who
  took over the app could still read container settings, including environment variables.
- **Logs are treated as data.** They can mislead the model about a cause, but they can't change a
  query, add an action or skip the approval.
- **Accounts.** The first account needs the setup code. Passwords are hashed with Argon2id, repeated
  failures lock sign-in for 15 minutes, and every form is protected against forgery.

| | Viewer | Operator | Owner |
|---|---|---|---|
| See everything and ask questions | yes | yes | yes |
| Approve, decline, restart, dismiss, check now | | yes | yes |
| Manage services, people and settings | | | yes |

## Putting it on a server

Point a domain name at the server, open ports 80 and 443, and put `DOMAIN=ops.example.com` in
`.env`. Then:

```bash
docker compose -f docker-compose.yml -f docker-compose.https.yml up --build -d
```

Caddy gets the certificate and renews it. Use both `-f` files in every later command, or add
`COMPOSE_FILE=docker-compose.yml:docker-compose.https.yml` to `.env`.

If you already run a reverse proxy, leave that file out: the app listens on `127.0.0.1:8080`. Set
`PUBLIC_URL` to the address people open and `TRUSTED_PROXIES` to the proxy's address. Without the
second one, all visitors share a single sign-in limit.

Do not expose Prometheus, Loki or Ollama: they have no sign-in. All settings are in `.env.example`.

- **Messages:** set `NOTIFY_WEBHOOK_URL` to a Slack incoming webhook, or one that accepts the same
  format, and choose **Send a test** in Settings.
- **Locked out:** `docker compose exec app python -m infraops reset-password you@example.com` prints
  a reset link.
- **Backups:** everything is in the `app-data` volume, or in Postgres if you set `DATABASE_URL`. To
  copy the volume: `docker compose stop app`, `docker compose cp app:/data ./backup`, then
  `docker compose start app`.
- **Disk:** readings and logs are kept for 7 days, Prometheus data for 15. Incidents are kept until
  you stop watching their service.
- **Updates:** pull, then `docker compose up --build -d`. The database is upgraded at start.
- **Run one copy** per database. The monitor runs inside the app, so a second copy would check twice.

## Choosing a model

Each model diagnosed five invented failures from their log lines: a connection leak, a missing
setting, a full disk, a deadlock and a failing upstream API. Times are per investigation on 4 CPU
cores without a GPU.

| Model | Right action | Time |
|---|---|---|
| `qwen2.5:7b` (default) | 5 of 5 | 49 to 63 seconds |
| `llama3.2` (3B) | 3 of 5 | 24 to 64 seconds |

This is a small check and no guarantee. llama3.2's two misses were safe ones: it gave up or handed
over where a restart would have helped. Owners can switch models in
Settings, and the app downloads the new one.

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
pytest
ruff check .
infraops serve
```

| Path | What is in it |
|---|---|
| `infraops/agent` | The investigation graph (LangGraph), prompts and reply formats |
| `infraops/core` | Monitoring, incidents, approvals and accounts |
| `infraops/sources` | Clients for Prometheus, Loki, Docker and Ollama |
| `infraops/web` | Pages, styles and routes |
| `infraops/migrations` | Database versions. After changing `models.py`, run `alembic revision --autogenerate` |
| `deploy`, `demo` | Configuration of the stack, and the demo service |

The tests run on SQLite, or on Postgres when `TEST_DATABASE_URL` is set. They erase that database.

The Geist typeface is included under the SIL Open Font License
(`infraops/web/static/fonts/LICENSE`).
