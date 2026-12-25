# 12. Using the console

This chapter is the operations guide for people who use myorch: how to sign in, start a run, answer questions, approve changes, and get notified. It does not need any knowledge of how myorch works inside. To install myorch, see [4. Setup](04-setup.md) (one person, a Mac) or [13. Setting up a shared server](13-server.md) (several people).

## 12.1 Before you start

On a shared server you sign in with GitHub. On a single-user machine there is no sign-in, and you can skip to [12.2](#122-what-you-see).

1. **Trust the server's certificate, once per computer.** The console uses HTTPS with its own certificate. Download it from the console itself, then add it to the keychain (on a Mac; other systems: their certificate store):
   ```sh
   curl -fsSk https://<console address>/myorch-root.crt -o myorch-root.crt
   sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain myorch-root.crt
   ```
   Then quit the browser fully and open it again. Without this step the browser warns about the certificate, and browser notifications do not work.
2. **Open the console** at the address the administrator gives you, for example `https://192.168.33.55`.
3. **Sign in with GitHub.** The first time, GitHub asks you to authorize the app. If the page says "Not registered", an admin has not invited you yet: send them your GitHub login.
4. **Allow notifications.** Click your name at the bottom left, then **Allow in this browser**, then **Save**. See [12.9](#129-notifications).

A session lasts 30 days. Sign out on your profile page.

## 12.2 What you see

On a shared server you see the projects an admin gave you, and only their runs: in the run list, in **Waiting on you**, in **Resources**, and when you start a run. Your profile lists your projects. Ask an admin for another project. Admins see every project and the runs without a project.

## 12.3 The screen

| Area | Where | What it shows |
|---|---|---|
| Activity bar | Far left | The side bar views: **Runs**, **Waiting on you**, **Flow definitions**, **Resources**. At the bottom: **Admin** (admins only), your picture (your profile) and the theme |
| Side bar | Left | **Runs** groups each page of 20 by project. **Previous** and **Next** keep the open tab. Search by label or part of an ID across all matching pages; combine it with project, **Running** or **All**, and **Mine** (runs you started). Changing a filter returns to page 1. Choose **All** to include finished runs |
| Tabs | Top | Runs, steps, changes, files, flows, resources, your profile and admin open as tabs. There is only one unpinned tab (in italics): whatever you open next replaces it. To keep a tab, pin it with its ◇ button, a double click, or Alt+P. Pinned tabs sit first and stay until you close them |
| Live output | Bottom | The output of running steps, as it is written. **Alt+J** shows or hides it |
| Status bar | Bottom line | Who you are, how many runs are running, how many things wait on you |

Every tab has its own address, so you can send a link to a run or a step. Press **?** to see all keyboard shortcuts.

## 12.4 Finding documentation

**Docs ↗** at the top right opens this manual. A run's page links to the manual of its flow (**Flow manual ↗**), which says what each of its steps does.

## 12.5 Starting a run

1. Click **New run** (**Alt+N**).
2. Pick the **Project**, then the **Task**. The task is the flow, for example **Development** or **Warm caches**. The right side shows the steps the run will take.
3. Fill in the task's fields. A development run of cookbook asks for the Jira ticket number.
4. Write the first message in **Details**. It goes to the flow verbatim, so write what you want done, as you would to a colleague. You can attach files to it, and to a reply when an agent asks you something: paste them (Ctrl/Cmd+V), drop them, or click **Attach file**. Images, PDF, Word, Excel, PowerPoint and text files (CSV, TXT, Markdown, JSON, YAML, XML, logs, SQL) are accepted, up to 10 files of 10 MB each (images 5 MB). Each file puts a placeholder where the cursor is, such as `[image 1]` or `[file 2: mapping.xlsx]`, so you can write which file you mean ("the versions are in [file 2: mapping.xlsx]"); the agent gets the same placeholders with the files. Removing a file removes its placeholder. An Excel workbook (`.xlsx`) also reaches the agent as one CSV per sheet. In the conversation the placeholders are highlighted, images show below the message and other files can be downloaded.
5. Click **Start** (**⌘+Enter**).

The run opens as a tab. You are its initiator: it shows under your name, and its questions and approvals wait on you and on everyone else who sees the project.

## 12.6 Following a run

- The run's tab is its conversation: your request, what each step reports, questions, approvals and the end.
- Click a step in the side bar to see its page: status, model, attempts, summary, files and logs. Its output comes up in the panel at the bottom: live while it runs, replayed once it has run. When the step waits on you, its page has the box to answer it, or to approve or reject it, the same as in the conversation.
- **Changes** shows the diff of the run's branch and the review verdict. Look at it before you approve.
- **Docs** shows the documents the run wrote (requirements, design, review rounds).

A run can take a long time. You do not need to watch it: when it needs you, it waits and tells you ([12.9](#129-notifications)).

## 12.7 When a run needs you

Everything that waits on you is in **Waiting on you** (**Alt+Shift+2**) and counted in the status bar.

**A question.** A step asks something and offers numbered options. Type the number, or write your own answer, and press Enter. The step continues in the same session. When a step failed, the run asks what to do: **1** start over, **2** skip the step, **3** stop the run.

**An approval.** Before a change leaves the machine, people approve it.

- Click **See changes and review verdict** first.
- **Approve** approves this exact commit. If the code changes afterwards, the approval no longer counts.
- **Request changes** sends the run back with your notes, when the flow allows it.
- **Reject** ends the run.
- Some changes need more than one approver (never more than the project's `approvers:` in `project.yaml` lists); the gate says how many are still missing.

**Who may act on a run.** On a shared server, anyone who sees a run's project may answer its questions, approve, reject, request changes, cancel it or re-run it, whoever started it: a PM or QA answers a run a colleague started. People without the project do not see the run at all. Runs started before 2026-12-02 keep the older rule (only their initiator decides) and show the others read-only, with a line saying who can act. (Without sign-in, the initiator and the project's `approvers:` in `project.yaml` decide.)

## 12.8 When a run fails

- **Re-run failed steps** runs the failed steps again, and the steps they blocked. Steps that succeeded keep their results.
- **Continue on this branch** starts a new development run that works on the same branch, when the run ended but the work is not done.
- **Cancel this run** stops a running run.

The step's page says why it failed, and its log has the details. If a step keeps timing out while downloading dependencies, the project's caches may be empty: run the **Warm caches** task ([warm flow](../flows/warm.md)).

**Report a problem**: when a run does something clearly wrong (a step fails for no reason of yours, a page shows nothing, the agent loops), click **Report a problem** on the right edge of the screen. It fills in the run and step you are looking at; change them if the problem was elsewhere. Say what went wrong in a sentence or two: what you expected and what happened. If the step failed, its error is shown, and you can quote it. The report saves the run's state at that moment, so it still makes sense after the run moves on. Admins review the reports every day.

## 12.9 Notifications

myorch tells you when something needs you. It does not message you when all is well.

| Where | What you get | When |
|---|---|---|
| Browser | A system notification | A question or approval that waits on you; a run you started succeeded or failed. Only while the console is open in a tab and you are not looking at it |
| Slack | A direct message thread per run you start, with buttons to answer and approve | If the administrator registered your Slack account |

Choose which ones you want on your profile page. Browsers allow notifications only over HTTPS (or on `localhost`), and only after you click **Allow in this browser**. If you blocked them once, allow them again in the browser's site settings.

## 12.10 Your profile

Click your picture at the bottom of the activity bar, or your name in the status bar.

- **Basic information**: your name in myorch, role, projects, GitHub account (with its numeric id) and Slack account, email, and how and since when you are signed in. Accounts and projects are set by an admin.
- **Your runs**: the runs you started, with their status.
- **Edit your profile**: display name, email, language, and which notifications you want. **Language** (English or 中文) is the language agents use for their questions, answer options and step summaries in the runs you start; documents, code and commit messages stay in English. It is fixed when a run starts, so it applies to runs started after you save.
- **Personal tokens**: for programs that call the console for you: the host CLI, the Claude Code channel, `deploy/update.sh`. Create one, copy it (it is shown once), and set `MYORCH_TOKEN` to it. A token acts as you but can never approve, reject or request changes. Revoke a token you no longer use.
- **Use myorch from Claude Code on your computer**: below the tokens there is a prompt to paste into Claude Code. It clones myorch, downloads the console's certificate and registers the Claude Code channel (`claude mcp add --scope user myorch` with `MYORCH_URL`, `MYORCH_TOKEN` and `MYORCH_CA_FILE`). Right after you create a token, the prompt has that token in it. Then, in any new Claude Code session, ask for example "list my myorch runs". The tools work with any Claude login; the pushed notifications (a run finished, a question) need Anthropic authentication, see [deploy/README.md](../deploy/README.md#claude-code).

## 12.11 For admins: people and projects

Click **Admin** in the activity bar (the shield; admins only).

- **Invite a person**: their GitHub login, optionally a name (by default their GitHub login, lowercased) and their Slack member id, and their projects. The page checks the account on GitHub and ties the person to it, so only that account signs in as them, even after renaming its login. Click **Invite**, then copy the message the page shows and send it to them. They can sign in at once.
- **Edit** a person: their accounts, admin, and their projects.
- **Remove** a person: they are signed out at once and lose their projects and tokens.
- **Projects** lists who has each project.
- **Issues** lists the problems people reported, newest first; the tab shows how many are open. Click one to see the full report, the run's state when it was reported (status, step, attempts, error), and buttons to open the run or the step. Mark it **Reviewed** (looked at, nothing more to do now) or **Resolved** (fixed), with an optional note; **Reopen** brings it back. Filter by Open, Reviewed, Resolved or All.

Admins are set in `deploy/.env` (`MYORCH_ADMINS`) and on this page. An admin cannot remove themselves or take away their own admin rights; admins from `.env` and people from `channels.yaml` are changed in those files.

## 12.12 Common problems

| What you see | What to do |
|---|---|
| The browser warns that the connection is not private | Trust the certificate ([12.1](#121-before-you-start)) |
| "Not registered" after signing in | Send your GitHub login to an admin, who invites you |
| A project or run is missing | It is not one of your projects: ask an admin |
| No Approve button, and "waits for …" names other people | An older run (before 2026-12-02) that only its initiator decides, or a server without sign-in where you are not one of the project's `approvers:` |
| "This browser blocks notifications here" | Open the console over HTTPS, or allow notifications in the browser's site settings |
| A step "timed out after 15m" while downloading | Run **Warm caches** for the project, then **Re-run failed steps** |
| The page asks you to sign in again | The session ended (30 days, signed out, or removed from `channels.yaml`) |

More: [11. Troubleshooting](11-troubleshooting.md).
