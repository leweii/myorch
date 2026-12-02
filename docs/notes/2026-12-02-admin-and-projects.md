# Admins, people and projects (2026-12-02)

Status: built 2026-12-02 (`channels/people.py`, the admin page `ui/static/admin.js`, checks in `ui/app.py`, `channels/http.py`, `channels/relay.py`, `channels/slack.py`). Builds on [sign-in](2026-12-01-console-login.md).

## Why

A shared server is used by people who work on different projects. Until now everyone signed in saw every project and run and could start runs anywhere, and adding a person meant editing `channels.yaml` on the server. The user asked for an admin who invites people and gives them projects, so that each person sees only their own.

## Decisions (the user's, 2026-12-02)

| Question | Decision |
|---|---|
| Where people live | In `myorch-data/auth.db`, managed on the admin page. `channels.yaml` stays as the bootstrap: the people it lists exist too |
| What a project assignment grants | Access: the person sees the project's runs and starts runs. First designed with a member/approver role; changed the same day by the user to **who starts a run decides it**: only the initiator answers, approves, rejects, cancels or re-runs. Changed again the same day (test-case flow: PM and QA answer runs others started) to **anyone who sees the project decides its runs**; still no approvers to assign |
| How to invite | By name and GitHub login; the page shows a message to send. No email, nothing expires |
| Runs without a project, shared views | Runs without a project: admins only. Flow definitions: everyone. Resources: only one's own projects. Creating projects, registering knowledge sources, schedules, eval cases: admins only |

## Design

- **Admins.** `MYORCH_ADMINS` in `deploy/.env` (comma-separated people), so the page can never lock everyone out, plus whoever an admin makes one on the page. An admin cannot take away their own admin rights or remove themselves; `.env` admins and `channels.yaml` people are changed only in their files. Tokens never act as admins.
- **Visibility is a server rule.** A person sees a run when its project is one of theirs (admins: every run, and the runs without a project). It is checked where data leaves: the console's run list, inbox and every `/api/runs/<id>` route (404, as if the run did not exist), the relay API's run list, events (`/channel/events`, `events.json`, filtered per event), output and run routes, starting a run (relay), acting on a run (relay, with the decider check), Slack's start form, projects and knowledge sources. A run's project comes from its `run_started` event (or the engine, while that is not written yet) and is cached.
- **Who decides.** On a managed server the relay starts every run with no approvers besides its initiator (`RunState.deciders` = initiator and their other accounts), so a gate that asks for more approvals is capped at one and says so. Without sign-in, `project.yaml` approvers apply as before. On the first start with the page (and at a project's first run), a project the page has not seen gives its `project.yaml` approvers access, once (remembered per project, so an admin who later takes everyone off a project is not overruled).
- **Live.** Sign-in, the relay and Slack read people from the directory on every request: an invite or a removal takes effect at once; a removed person is signed out and loses their tokens.
- **Names are never reused with old state.** At start, everything stored for names that are no longer people (GitHub pin, projects, tokens, sessions, profile) is cleared, and an invite clears its name first. A GitHub id belongs to one person; a name in `MYORCH_ADMINS` that is not a person cannot be invited; `person rename` never merges two people; a GitHub rename that would clash with another person is not recorded.
- **Without sign-in** (one person) the directory is not managed: everyone is an admin, sees everything, and `project.yaml` approvers apply.

## GitHub identity and renames (same day)

- **Sign-in matches the numeric GitHub id.** Inviting someone looks up their account on GitHub's public API and pins its numeric id at once (when GitHub cannot be reached, at their first sign-in). A pinned account signs in after renaming its login (the record follows); a stranger who registers an old login does not get in.
- **A person's name in myorch defaults to their GitHub login**, lowercased. The name stays the key runs and approvals record (readable, one person across GitHub, Slack and the local user); the GitHub id proves who signs in.
- **Former names.** `former: <old>` in a person's `channels.yaml` entry makes the old name resolve to them: runs started under it, schedules created with it, `--as`, the Claude Code channel's "mine", Slack threads of older runs. `myorch person rename <old> <new>` moves the sign-in database's rows. The owner was renamed from `jakobhe` (the Mac's login name, the default before sign-in) to `leweii` this way.

## Fixes from review (same day)

- Runs named in a start's inputs (learn's and postmortem's `runs`, eval's case, `from_run`) must be in the same project and visible to the starter; the runner also mounts only the run's own project's observed runs (postmortem's agent picks some). Evals are for admins.
- A personal token never sees as an admin: only the person's projects (an agent may hold an admin's token).
- People from `channels.yaml` edited on the page keep only the page's overrides, and count only while the file lists them; `.env` admins' admin flag is never stored. Removing someone from either file works as documented.
- Live output streams end when access ends. Run lists are filtered before they are cut to length. Flow inputs, flow graphs and knowledge sources of other projects are hidden. A page row that clashes with `channels.yaml` is left out and logged instead of failing every request. Removal clears the GitHub pin and profile. Projects are given to their `project.yaml` approvers once per project, at the first start or the project's first run.

## Not done

- Invite links for people whose GitHub login is unknown.
- Admins of one project only (an admin is an admin of everything).
