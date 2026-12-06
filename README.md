# Watchtower

Watchtower is a self-hosted dashboard for networks monitored by LibreNMS. It shows device health, interface traffic and errors, CDP and LLDP topology, VLANs, and alerts. You can group ports to track aggregate traffic and schedule WAN speed tests. Connect Proxmox to see node resource usage, running VMs and containers, and alerts for failed tasks and backups. Watchtower can send notifications through Discord, Pushover, and email.

Build and run from `main`. There is no published release.

## Install and run

Use Python 3.12 and Node.js 20.19 or later in the Node 20 series. The frontend uses React 18, TypeScript, Vite, Tailwind CSS, Zustand, and Recharts. The backend uses FastAPI, Uvicorn, and APScheduler.

### Local checkout

Clone the repository and install the dependencies.

```sh
git clone https://github.com/lidless-labs/watchtower.git
cd watchtower
(cd backend && python3.12 -m venv venv && venv/bin/python -m pip install -r requirements.txt -r requirements-dev.txt)
(cd frontend && npm ci)
cp config/config.example.yaml config/config.yaml
cp config/topology.example.yaml config/topology.yaml
cp .env.example .env
```

Fill in the LibreNMS settings and the Compose credentials described below, then run `docker compose up -d` at the repo root. [Compose](docker-compose.yml) starts Redis 7 and InfluxDB 2.7 with persistent volumes and loopback-only ports. Run the application in two terminals from the repo root.

```sh
(cd backend && venv/bin/uvicorn app.main:app --reload)
```

```sh
(cd frontend && npm run dev)
```

For first login on the same machine, enable `DEV_MODE` in the backend process environment before starting Uvicorn. Open the URL printed by Vite and set the admin password. Use `npm run build` in `frontend/` to build the static frontend into `frontend/dist/`. [`install/dev.sh`](install/dev.sh) can prepare the virtual environment, frontend dependencies, and starter app config.

### Dedicated VM or container

On a fresh Debian or Ubuntu VM or container with the runtimes above, review [`install/install.sh`](install/install.sh) and run it as root from the checkout.

```sh
sudo env WATCHTOWER_REPO_URL=https://github.com/lidless-labs/watchtower.git bash install/install.sh
```

The installer installs OS packages, enables and restarts SSH, creates a `watchtower` service account, fetches source into `/opt/watchtower`, and builds the frontend. It creates a starter config and a restricted first-login environment file, writes a systemd unit and an Nginx site, removes the default Nginx site link, and starts or restarts Redis, Watchtower, and Nginx. Nginx serves the frontend and proxies the API and WebSocket. Set up InfluxDB separately if you want history.

`WATCHTOWER_REPO_REF` defaults to `main`. See [production hardening](docs/production-hardening.md) for first login and service configuration. [`install/create-lxc.sh`](install/create-lxc.sh) runs on a Proxmox host and provisions and starts a container before invoking the installer inside it.

## Configure

- [`config/config.example.yaml`](config/config.example.yaml) is the template for `config/config.yaml`. Set the LibreNMS API URL and key under `data_sources.librenms`. Configure `data_sources.proxmox` for Proxmox monitoring and `influxdb` to enable metric history. The file also covers polling intervals, alert thresholds, and notification channels.
- [`config/topology.example.yaml`](config/topology.example.yaml) is the template for `config/topology.yaml`. Use it to lay out devices and links. See [topology setup](docs/topology-setup.md) for the schema and LibreNMS discovery.
- [`.env.example`](.env.example) lists the Compose and backend variables. `WATCHTOWER_INFLUXDB_USERNAME` has a Compose default. Provide both `WATCHTOWER_INFLUXDB_PASSWORD` and `WATCHTOWER_INFLUXDB_ADMIN_TOKEN` before starting Compose.
- The backend has defaults for `REDIS_URL`, `CONFIG_PATH`, and `TOPOLOGY_PATH`. `DEV_MODE` is off by default. Set backend overrides in the Uvicorn process environment. The repo-root `.env` is read by Compose when run from the repo root.

## How it works

The scheduler starts when LibreNMS is configured. Pollers store current readings in Redis and write selected metrics and alert events to InfluxDB when history is enabled and connected. The browser fetches dashboard data through the API. The backend also broadcasts events to authenticated WebSocket clients.

For Proxmox failures, the [poller](backend/app/polling/scheduler.py) fetches task history from each node through the [Proxmox client](backend/app/polling/proxmox.py) and caches the failed tasks. The [alert service](backend/app/services/alert_service.py) turns recent failures into warnings for the [alerts API](backend/app/routers/alerts.py), which the [frontend alert hook](frontend/src/hooks/useAlerts.ts) reads.

```mermaid
flowchart LR
    Proxmox[Proxmox node task history] -->|Fetch tasks| Poller[Proxmox task poller]
    Poller -->|Store failed tasks| Redis[Redis snapshot]
    Redis -->|Read recent failures| Alerts[Alert service]
    Alerts -->|Return warnings| API[Alerts API]
    API -->|Fetch alert list| Browser[Browser alert hook]
```

## Safety

- Keep config files, environment files, and backups with credentials private. Keep Redis and InfluxDB on loopback for a same-host deployment, and use HTTPS for browser access.
- Watchtower uses authenticated sessions with viewer, operator, and admin roles. Production first login requires `WATCHTOWER_BOOTSTRAP_TOKEN`. Acknowledging or unmuting a LibreNMS alert writes back to LibreNMS.
- Read [`scripts/`](scripts/) before running operational commands. The update script rebuilds and restarts Watchtower. The backup and restore scripts handle config and runtime data. The InfluxDB setup and live smoke scripts can change a running installation. See [backup and restore](docs/backup-restore.md) and the [security policy](SECURITY.md).

## Why not Grafana, LibreNMS UI alone, or Uptime Kuma?

| Tool | Primary job | Topology + Proxmox + LibreNMS in one view | Setup overhead |
| --- | --- | --- | --- |
| **watchtower** | Unified homelab/SMB NOC wallboard combining LibreNMS devices, topology, alerts, and Proxmox VM metrics | Yes, built-in | Single FastAPI + React stack |
| Grafana | General-purpose metric graphing | Requires building and maintaining custom dashboards and exporters | High initial dashboard work |
| LibreNMS Web UI | Deep SNMP poller and device admin | No Proxmox guest/cluster view | Built-in |
| Uptime Kuma | Synthetic HTTP/TCP/ping uptime checks | No SNMP port throughput or Proxmox VM telemetry | Very low |

Keep LibreNMS as your SNMP poller and Grafana for custom long-term time-series analytics. Use `watchtower` when you want one live NOC screen that folds LibreNMS interfaces, alerts, and network topology together with Proxmox node and VM health.

## FAQ

**Does `watchtower` replace LibreNMS or Proxmox?**
No. It reads from your existing LibreNMS and Proxmox APIs and combines them into a single real-time dashboard over WebSockets.

**Does `watchtower` require cloud connectivity?**
No. It is 100% self-hosted on your local network under the MIT license.

**Can I query the same LibreNMS and Proxmox data from an AI agent?**
Yes. Pair `watchtower` with [librenmsctrl](https://github.com/lidless-labs/librenmsctrl) and [proxmox-mcp](https://github.com/lidless-labs/proxmox-mcp).

## Part of Lidless Labs

`watchtower` is maintained by [Lidless Labs](https://lidless.dev) ([GitHub](https://github.com/lidless-labs)). Related NetOps and homelab tools:

- [cutsheet](https://github.com/lidless-labs/cutsheet) - self-hosted network config diff and risk analysis (Oxidized alternative)
- [librenmsctrl](https://github.com/lidless-labs/librenmsctrl) - LibreNMS devices, ports, and alerts over CLI and MCP
- [proxmox-mcp](https://github.com/lidless-labs/proxmox-mcp) - Proxmox VE MCP server and CLI with gated writes
- [proxguard](https://github.com/lidless-labs/proxguard) - Proxmox VE CIS benchmark security auditor

## Development

Run `./scripts/verify` from the repo root after installing the dependencies above. It runs Ruff and pytest for the backend, then ESLint, Vitest, and the frontend build. Backend unit tests use fakeredis. [CI](.github/workflows/ci.yml) supplies Redis for integration tests and also runs Playwright browser smoke tests and dependency audits.

The [pre-push hook](hooks/pre-push) runs content-guard to check for secrets and infrastructure identifiers. See [CONTRIBUTING.md](CONTRIBUTING.md) for setup.

[MIT license](LICENSE)
