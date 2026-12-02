# Admins, people and projects (2026-12-02)

Status: built 2026-12-02 (`channels/people.py`, the admin page `ui/static/admin.js`, checks in `ui/app.py`, `channels/http.py`, `channels/relay.py`, `channels/slack.py`). Builds on [sign-in](2026-12-01-console-login.md).

## Why

A shared server is used by people who work on different projects. Until now everyone signed in saw every project and run and could start runs anywhere, and adding a person meant editing `channels.yaml` on the server. The user asked for an admin who invites people and gives them projects, so that each person sees only their own.

## Decisions (the user's, 2026-12-02)

| Question | Decision |
|---|---|
| Where people live | In `myorch-data/auth.db`, managed on the admin page. `channels.yaml` stays as the bootstrap: the people it lists exist too |
| What a project assignment grants | A role per project: member (sees the project's runs, starts runs, acts on their own runs) or approver (also decides others' runs). The admin page is where approvers come from; `project.yaml` approvers only cap how many approvals a gate asks for |
| How to invite | By name and GitHub login; the page shows a message to send. No email, nothing expires |
| Runs without a project, shared views | Runs without a project: admins only. Flow definitions: everyone. Resources: only one's own projects. Creating projects, registering knowledge sources, schedules, eval cases: admins only |

## Design

- **Admins.** `MYORCH_ADMINS` in `deploy/.env` (comma-separated people), so the page can never lock everyone out, plus whoever an admin makes one on the page. An admin cannot take away their own admin rights or remove themselves; `.env` admins and `channels.yaml` people are changed only in their files. Tokens never act as admins.
- **Visibility is a server rule.** A person sees a run when its project is one of theirs (admins: every run, and the runs without a project). It is checked where data leaves: the console's run list, inbox and every `/api/runs/<id>` route (404, as if the run did not exist), the relay API's run list, events (`/channel/events`, `events.json`, filtered per event), output and run routes, starting a run (relay), acting on a run (relay, with the decider check), Slack's start form, projects and knowledge sources. A run's project comes from its `run_started` event (or the engine, while that is not written yet) and is cached.
- **Approvers.** At start the relay puts the project's approvers from the page into the run's project config, so `RunState.deciders` (fixed for the run) uses them. On the first start with the page, a project the page has not seen takes its `project.yaml` approvers once (remembered per project, so an admin who later takes everyone off a project is not overruled).
- **Live.** Sign-in, the relay and Slack read people from the directory on every request: an invite or a removal takes effect at once; a removed person is signed out and loses their tokens.
- **Without sign-in** (one person) the directory is not managed: everyone is an admin, sees everything, and `project.yaml` approvers apply.

## Not done

- Per-project admins (an admin is an admin of everything).
- Invite links for people whose GitHub login is unknown.
