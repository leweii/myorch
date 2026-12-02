# 12. Using the console

This chapter is the operations guide for people who use myorch: how to sign in, start a run, answer questions, approve changes, and get notified. It does not need any knowledge of how myorch works inside. To install myorch, see [4. Setup](04-setup.md) (one person, a Mac) or [13. Setting up a shared server](13-server.md) (several people).

## 12.1 Before you start

On a shared server you sign in with GitHub. On a single-user machine there is no sign-in, and you can skip to [12.2](#122-the-screen).

1. **Trust the server's certificate, once per computer.** The console uses HTTPS with its own certificate. Ask the administrator for `myorch-root.crt` (see [13.8](13-server.md#138-https-and-sign-in)). On a Mac:
   ```sh
   sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain myorch-root.crt
   ```
   Then quit the browser fully and open it again. Without this step the browser warns about the certificate, and browser notifications do not work.
2. **Open the console** at the address the administrator gives you, for example `https://192.168.11.15`.
3. **Sign in with GitHub.** The first time, GitHub asks you to authorize the app. If the page says "Not registered", your GitHub login is not in myorch yet: send your GitHub login to the administrator.
4. **Allow notifications.** Click your name at the bottom left, then **Allow in this browser**, then **Save**. See [12.8](#128-notifications).

A session lasts 30 days. Sign out on your profile page.

## 12.2 The screen

| Area | Where | What it shows |
|---|---|---|
| Activity bar | Far left | The side bar views: **Runs**, **Waiting on you**, **Flow definitions**, **Resources**, **Docs**. At the bottom: your picture (your profile) and the theme |
| Side bar | Left | The view you picked. **Runs** lists runs by project; click the arrow to see a run's steps |
| Tabs | Top | Runs, steps, changes, files and your profile open as tabs. A tab opened with a single click is a preview and is replaced by the next one; double-click to keep it |
| Live output | Bottom | The output of running steps, as it is written. **Alt+J** shows or hides it |
| Status bar | Bottom line | Who you are, how many runs are running, how many things wait on you |

Every tab has its own address, so you can send a link to a run or a step. Press **?** to see all keyboard shortcuts.

## 12.3 Finding documentation

Click **Docs** in the activity bar (**Alt+Shift+5**). Type a few words, for example `approve`, `checks.sh` or `warm`: the list shows the matching chapters and sections of this manual and of the Flow manual. Click one to open it at that section. A run's page also links to the manual of its flow.

## 12.4 Starting a run

1. Click **New run** (**Alt+N**).
2. Pick the **Project**, then the **Task**. The task is the flow, for example **Development** or **Warm caches**. The right side shows the steps the run will take.
3. Fill in the task's fields. A development run of mdm asks for the Jira ticket number.
4. Write the first message in **Details**. It goes to the flow verbatim, so write what you want done, as you would to a colleague. You can paste or drop images into it.
5. Click **Start** (**⌘+Enter**).

The run opens as a tab. You are its initiator: it shows under your name, and its questions and approvals wait on you.

## 12.5 Following a run

- The run's tab is its conversation: your request, what each step reports, questions, approvals and the end.
- Click a step in the side bar to see its page: status, model, attempts, summary, files and logs. **Live output** shows a running step's output.
- **Changes** shows the diff of the run's branch and the review verdict. Look at it before you approve.
- **Docs** shows the documents the run wrote (requirements, design, review rounds).

A run can take a long time. You do not need to watch it: when it needs you, it waits and tells you ([12.8](#128-notifications)).

## 12.6 When a run needs you

Everything that waits on you is in **Waiting on you** (**Alt+Shift+2**) and counted in the status bar.

**A question.** A step asks something and offers numbered options. Type the number, or write your own answer, and press Enter. The step continues in the same session. When a step failed, the run asks what to do: **1** start over, **2** skip the step, **3** stop the run.

**An approval.** Before a change leaves the machine, people approve it.

- Click **See changes and review verdict** first.
- **Approve** approves this exact commit. If the code changes afterwards, the approval no longer counts.
- **Request changes** sends the run back with your notes, when the flow allows it.
- **Reject** ends the run.
- Some changes need more than one approver. The gate says how many are still missing.

**Who may act on a run.** Only the run's initiator and the people listed as the project's `approvers` may answer its questions, approve, reject, request changes, cancel it or re-run it. Everyone else sees the run read-only, with a line saying who can act. Ask the administrator to add you to a project's approvers if you should approve its changes.

## 12.7 When a run fails

- **Re-run failed steps** runs the failed steps again, and the steps they blocked. Steps that succeeded keep their results.
- **Continue on this branch** starts a new development run that works on the same branch, when the run ended but the work is not done.
- **Cancel this run** stops a running run.

The step's page says why it failed, and its log has the details. If a step keeps timing out while downloading dependencies, the project's caches may be empty: run the **Warm caches** task ([warm flow](../flows/warm.md)).

## 12.8 Notifications

myorch tells you when something needs you. It does not message you when all is well.

| Where | What you get | When |
|---|---|---|
| Browser | A system notification | A question or approval that waits on you; a run you started succeeded or failed. Only while the console is open in a tab and you are not looking at it |
| Slack | A direct message thread per run you start, with buttons to answer and approve | If the administrator registered your Slack account |

Choose which ones you want on your profile page. Browsers allow notifications only over HTTPS (or on `localhost`), and only after you click **Allow in this browser**. If you blocked them once, allow them again in the browser's site settings.

## 12.9 Your profile

Click your picture at the bottom of the activity bar, or your name in the status bar.

- **Basic information**: your name, GitHub and Slack accounts, email, how and since when you are signed in, and the projects you approve. Accounts are set by the administrator in `channels.yaml`.
- **Your runs**: the runs you started, with their status.
- **Edit your profile**: display name, email, and which notifications you want.
- **Personal tokens**: for programs that call the console for you: the host CLI, the Claude Code channel, `deploy/update.sh`. Create one, copy it (it is shown once), and set `MYORCH_TOKEN` to it. A token acts as you but can never approve, reject or request changes. Revoke a token you no longer use.

## 12.10 Common problems

| What you see | What to do |
|---|---|
| The browser warns that the connection is not private | Trust the certificate ([12.1](#121-before-you-start)) |
| "Not registered" after signing in | Send your GitHub login to the administrator |
| No Approve button, and "waits for …" names other people | You are not the initiator or an approver of this project |
| "This browser blocks notifications here" | Open the console over HTTPS, or allow notifications in the browser's site settings |
| A step "timed out after 15m" while downloading | Run **Warm caches** for the project, then **Re-run failed steps** |
| The page asks you to sign in again | The session ended (30 days, signed out, or removed from `channels.yaml`) |

More: [11. Troubleshooting](11-troubleshooting.md).
