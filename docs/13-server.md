# 13. Setting up a shared server

This chapter is the setup guide for running myorch on a Linux server that several people use over the network: GitHub sign-in, HTTPS, per-person approvals and notifications. Follow the steps in order. For one person on a Mac, see [4. Setup](04-setup.md) instead. The reference for every setting is [deploy/README.md](../deploy/README.md).

The steps were first run on 2026-12-01 on Ubuntu 24.04 (amd64, Docker Engine 29), as root (`sudo su -`), with the cookbook project.

## 13.1 What you need

| Item | Requirement |
|---|---|
| Server | Linux with Docker Engine and the compose plugin, `git`, `gh`. 4 CPUs and 8 GB of memory or more: a Gradle build of a large project on 2 CPUs and 4 GB is slow and can run out of memory. 60 GB of free disk |
| Network out | GitHub, the projects' package registries, and the model API (Vertex AI or api.anthropic.com) |
| Network in | People reach port 443 only. Check from a person's computer that the port gets through: `nc -z -G 3 <server> 443`. Firewalls between subnets often pass only some ports (on the first server 443, 8888 and 9090 passed; 8800 and 8233 did not) |
| Accounts | A GitHub account that can read the myorch repositories, and the credentials of the projects this server runs |

## 13.2 Code and project packs

Put the three directories next to each other, for example in `/opt/mo`:

```sh
gh auth login                       # as the user that runs myorch (root); lets git pull and push
gh auth setup-git
mkdir -p /opt/mo/myorch-data /opt/mo/kb && cd /opt/mo
git clone https://github.com/leweii/myorch.git
git clone https://github.com/leweii/myorch-knowledge.git
```

Keep only the projects this server runs, with a sparse checkout. The clone stays clean, so `git pull` keeps working. Include the template the projects extend:

```sh
cd /opt/mo/myorch-knowledge && git sparse-checkout set cookbook _templates/core-ng
```

## 13.3 Credentials

Credentials go in `/opt/mo/myorch/deploy/secrets/`, readable by root only. Copy them from the machine that has them with `scp`, never through chat or email.

| File | What it is |
|---|---|
| `providers.yaml` | The work credentials: GitHub tokens, package registries, Jira, the model. Format: `deploy/providers.example.yaml`. Its `github_profiles:` may only name projects whose packs are on this server; for others, generate the profile elsewhere (`myorch project github-profile <name>`) and list the file under `profiles:` |
| `vertex-sa.json` | The service account key, when Claude runs on Vertex AI |
| `github-oauth.env` | GitHub sign-in, written in [13.8](#138-https-and-sign-in) |

```sh
chmod 700 deploy/secrets && chmod 600 deploy/secrets/*
```

## 13.4 Settings

Write `/opt/mo/myorch/deploy/.env`:

```sh
MYORCH_USER=jakobhe                     # who the CLI acts as inside the containers; a person in channels.yaml
MYORCH_ADMINS=jakobhe                   # admins (comma-separated): the admin page, inviting people, projects
MYORCH_KB_ROOT=/opt/mo/kb               # folders for knowledge sources of kind dir
MYORCH_GATEWAY_BIND=172.17.0.1          # Linux: the docker0 address (ip -4 addr show docker0), see below
MYORCH_VERTEX_PROJECT=<gcp project>     # Claude on Vertex AI; leave out for api.anthropic.com
MYORCH_VERTEX_REGION=global
COMPOSE_PROFILES=https                  # the HTTPS proxy (13.8)
MYORCH_PUBLIC_HOST=192.168.11.15        # the address people open
MYORCH_PUBLIC_URL=https://192.168.11.15
MYORCH_HTTPS_BIND=0.0.0.0               # 443 on the network
MYORCH_UI_ALLOWED_HOSTS=192.168.11.15   # the Host the browser sends through the proxy
MYORCH_UI_PORT=8888
MYORCH_UI_BIND=127.0.0.1                # plain http stays on the server
```

Why the gateway setting: sandboxes call the OpenShell gateway back through `host.docker.internal`, which on Linux is the docker0 bridge. A port published on `127.0.0.1` cannot be reached from there, so without this setting every step fails to start.

## 13.5 People

`/opt/mo/myorch/channels.yaml` lists the first people, at least the admins, with their GitHub login (and Slack member id, if they use Slack):

```yaml
identities:
  jakobhe: {github: leweii, slack: U0123ABC}
```

To rename a person later (for example to their GitHub login), see [`myorch person rename`](05-cli.md#person-rename). Everyone else is invited on the console's admin page once it runs ([12.11](12-console.md#1211-for-admins-people-and-projects)): GitHub login and projects. A person sees only their projects; admins (`MYORCH_ADMINS`) see everything. Anyone who sees a project decides its runs (answers, approves), whoever started them; there are no approvers to assign. On the first start, each project is given to the people its `project.yaml` lists as `approvers:`, once; after that the page decides. myorch refuses an account that belongs to two people or is another person's name. After editing `channels.yaml`: `docker compose -f deploy/compose.yaml up -d --force-recreate ui worker`.

## 13.6 Images

```sh
cd /opt/mo/myorch
docker build -t openshell-claude-code:latest images/claude-code     # the default sandbox image
docker compose -f deploy/compose.yaml build                          # the myorch image
sh ../myorch-knowledge/_templates/core-ng/image/build.sh            # project development images:
sh ../myorch-knowledge/cookbook/image/build.sh                           # the template first, then the project
```

## 13.7 Start and smoke test

```sh
docker compose -f deploy/compose.yaml up -d
docker compose -f deploy/compose.yaml ps -a      # gateway-init, providers, init exited (0); the rest running
docker compose -f deploy/compose.yaml exec worker myorch run deploy/smoke.yaml --wait
```

Both smoke steps must succeed. On a small server the gateway needs about half a minute after start before it takes sandboxes; a run started earlier fails with `failed to connect to gateway`: run it again. `docker compose -f deploy/compose.yaml logs providers` shows whether every credential loaded.

## 13.8 HTTPS and sign-in

1. **GitHub OAuth app.** On GitHub: Settings → Developer settings → OAuth Apps → New OAuth App.
   - Homepage URL: `https://<address>/`
   - Redirect URI: `https://<address>/auth/callback`, exactly. Wildcard matching off, device flow off. Expiring user tokens can be off: myorch uses the token once to read the login and revokes it.
   - Generate a client secret.
2. **The secret file**, with exactly these two names:
   ```sh
   cat > deploy/secrets/github-oauth.env <<'EOF'
   MYORCH_GITHUB_CLIENT_ID=<client id>
   MYORCH_GITHUB_CLIENT_SECRET=<client secret>
   EOF
   chmod 600 deploy/secrets/github-oauth.env
   ```
   With `MYORCH_PUBLIC_URL` set and the id or secret missing, the console refuses to start rather than run without sign-in.
3. **Start**: `docker compose -f deploy/compose.yaml up -d`. `logs ui` shows `GitHub login on: https://...`; `https://<address>/` redirects to the sign-in page.
4. **Hand out the certificate.** The proxy has its own certificate authority. Copy its root certificate and give it to everyone (it is public, not a secret); each person trusts it once ([12.1](12-console.md#121-before-you-start)):
   ```sh
   docker compose -f deploy/compose.yaml exec -T https cat /data/caddy/pki/authorities/local/root.crt > myorch-root.crt
   ```
   The root lives in the volume `myorch_caddy-data`. Recreating that volume makes a new root, which everyone trusts again.

## 13.9 Firewall for the gateway

The gateway has no authentication. Its port is published on the docker0 address, and Docker's NAT rule for it also matches traffic from the network, so a machine on the server's subnet could reach it through a route. Drop that traffic, and keep the rule across reboots with a systemd unit (replace `ens160` with the network interface):

```ini
# /etc/systemd/system/myorch-gateway-firewall.service
[Unit]
Description=Drop network traffic to the myorch OpenShell gateway (17671)
After=docker.service
PartOf=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'iptables -C DOCKER-USER -i ens160 -p tcp -m conntrack --ctorigdstport 17671 -j DROP 2>/dev/null || iptables -I DOCKER-USER -i ens160 -p tcp -m conntrack --ctorigdstport 17671 -j DROP'
ExecStop=/bin/sh -c 'iptables -D DOCKER-USER -i ens160 -p tcp -m conntrack --ctorigdstport 17671 -j DROP 2>/dev/null || true'

[Install]
WantedBy=multi-user.target docker.service
```

```sh
systemctl daemon-reload && systemctl enable --now myorch-gateway-firewall.service
```

## 13.10 Projects

For each project:

```sh
docker compose -f deploy/compose.yaml exec worker myorch project sync cookbook
docker compose -f deploy/compose.yaml exec worker myorch run flows/warm.yaml --project cookbook
docker compose -f deploy/compose.yaml exec worker myorch schedule add weekly-warm-cookbook --flow warm --project cookbook --cron '0 3 * * 0'
```

The warm run fills the project's shared caches. A new server's caches are empty, and without them every CI step downloads all dependencies itself: on the first server that took longer than the step's 15-minute limit. The weekly schedule keeps the cache from going stale. See the [warm flow](../flows/warm.md). A cache can also be copied from another machine (`shared/<project>/gradle` on the volume).

## 13.11 Updates

`deploy/update.sh` releases origin/main: it builds the images from a clean checkout, restarts the worker and the console, runs the smoke test, and rolls back when it fails. It first waits until no step is running; when the workflow code changed, until no run is unfinished.

It reads the console's state through the API, which needs a personal token on a server with sign-in. Create one on your profile page (**Personal tokens**) and store it:

```sh
printf '%s\n' '<token>' > deploy/secrets/update-token && chmod 600 deploy/secrets/update-token
deploy/update.sh --check     # what would be released
deploy/update.sh
```

## 13.12 Check the result

| Check | Expected |
|---|---|
| `https://<address>/` from a person's computer | Redirects to the sign-in page; after signing in, the console with your name at the bottom left |
| `http://<address>:8888/`, `:7233`, `:17671` from the network | No answer |
| Smoke test | Both steps succeeded |
| `docker compose -f deploy/compose.yaml exec worker openshell provider list` | Every provider of the projects |
| A development run | Steps start, CI gets past downloading dependencies within its limit |
| A person nobody invited signs in | "Not registered" |
| A member signs in | Only their projects' runs; no Admin button |

## 13.13 Pitfalls met on the first server

- **Ports between subnets.** The console answered on the server but not from people's computers: a firewall between the subnets passed only some ports. Test from a person's computer with `nc` before choosing ports.
- **A misspelled key in `github-oauth.env`** (`MYORCH_GITHUB_CLIENT_SECRETS`) leaves the secret unset; the console then refuses to start. Check the names and `chmod 600`.
- **Building the image without buildx.** Docker Engine's legacy builder does not set `TARGETARCH`; the Dockerfile falls back to the image's own architecture (since 2026-12-02).
- **Empty caches.** CI timed out twice while downloading dependencies until the cache was filled ([13.10](#1310-projects)).
- **Restarting the worker interrupts running steps.** They retry, but time is lost. Restart when nothing runs; `update.sh` waits for that.
