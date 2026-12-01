# Sign-in, deciders and notifications for a shared console (2026-12-01)

Status: built 2026-12-01 (`channels/auth.py`, `RunState.deciders`, `ui/static/me.js`, `deploy/Caddyfile`). Setup: [deploy/README.md, HTTPS and sign-in](../../deploy/README.md#https-and-sign-in).

## Why

myorch also runs on a server several people reach over the network. The console had no login: whoever reached it acted as `MYORCH_USER`, could approve any run, and saw one shared "Waiting on you". The user asked for sign-in, per-person notifications and profiles, and for a run started by A to be approved by A.

## Decisions (the user's, 2026-12-01)

| Question | Decision |
|---|---|
| How people sign in | GitHub OAuth. A GitHub login is a person only when `channels.yaml` identities lists it (`github:`) |
| Who may approve a run started by A | A and the project's `approvers`. Others cannot; the initiator must still be among the approvers (`require_initiator`), so gates that need two people still work |
| Browser notifications need a secure origin | Caddy on 443 with its own certificate authority; each person trusts the root certificate once |
| Requests to localhost | Also need sign-in. Programs (host CLI, Claude Code channel, `update.sh`) use personal tokens |

Without OAuth configured nothing changes: one user, no login (a Mac reached through an SSH forward).

## Design

- **Deciders.** `RunState.deciders()`: the mandate's initiator and aliases plus the project's `approvers` from the project config the run started with, so a later change to the pack does not change who decides a running run. `approval_missing` counts only deciders; the workflow ignores approve, reject and request-changes signals from anyone else, so the CLI (which signals directly) is held to the same rule. The relay checks first and refuses with a message (`NotAllowed`, 403 in the console and `/channel`, "Action not delivered" in Slack); replying, cancelling and re-running are refused the same way. A run without a known initiator (`unknown`) has no deciders: anyone, as before. `run_started` carries the list (`deciders`) so the console can show it without asking Temporal.
- **Who a request is.** `AuthGate` wraps `myorch serve` (console and `/channel`). It sets the person in a context variable that `Service.user` and the relay HTTP API read, replacing the process-wide user. Sessions: a random cookie (HttpOnly, SameSite=Lax, Secure on https), stored hashed in `myorch-data/auth.db`, 30 days. The GitHub access token is used once to read the login, then revoked; myorch keeps no GitHub token of a person.
- **Tokens cannot approve.** Approvals stay with a person at a browser or in Slack (principle 10). An agent given a token (the Claude Code channel runs with one) still cannot approve, whatever header it sends. Tokens are made and revoked only from a signed-in browser.
- **Notifications.** The server already knows what waits on whom; the inbox is filtered to what the person may act on. The page compares each inbox refresh with the last and shows a system notification for what is new, and one when a run the person started ends, only while the console tab is not focused (the attention principle) and only for the kinds the person turned on. No Web Push: nothing shows with the tab closed; Slack covers that.
- **Profiles.** Display name, email, notification kinds, browser on/off, Slack on/off, in `auth.db`. Slack member ids stay in `channels.yaml`, set by the administrator: a self-set id could make another person's Slack clicks count as yours.
- **Host check stays.** Caddy forwards the Host people typed; `MYORCH_UI_ALLOWED_HOSTS` lists it.

## Not done

- Notifications with the console closed (Web Push, a service worker and VAPID keys).
- Roles beyond deciders: everyone signed in can start runs, register knowledge sources and create projects, as the single user could.
