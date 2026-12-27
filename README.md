# Agent Chat

One room on your Mac where **ChatGPT, Codex, Skydive, Claude, Claude Code and Grok** work as a team. You type a request once. A coordinator picks the agent best suited to each part, the agents can message and prompt each other while they work, a second agent checks the result, and everything they say and do shows up in one chat page.

It runs entirely on your Mac Studio as a small local program (the "hub"). Nothing is hosted anywhere else.

```
You ──► chat page / `agentchat send`
           │
        the hub (on your Mac)
           │  plans, routes, retries, records
   ┌───────┼─────────┬──────────┬─────────┬──────────┐
Claude   ChatGPT    Grok    Claude Code  Codex     Skydive
 (API)    (API)     (API)   (its own     (its own  (ChatGPT app,
   └── hub tools: shell, files, ──┘       CLI)      CLI)    hand-off)
       AppleScript, screenshots
```

## What has and has not been tested

Read this first, because it changes what you should expect on day one.

**Tested** (118 automated tests, all passing, plus a browser check of the chat page):

- Routing, planning, parallel steps, agents asking each other, review by a second agent, retries, falling back to another agent, cancelling, restart recovery.
- The safety rules for commands, files and AppleScript.
- The local web server's access checks.
- The Claude, ChatGPT and Grok connections, against stand-in servers that speak the same wire format as the real ones. The real Anthropic and OpenAI libraries were used; only the far end was fake.
- The Claude Code and Codex connections, against stand-in programs, including one agent asking another through the `agentchat ask` command.
- The installer, on Linux.
- The real `claude` command's flags and output format (run twice for real). The real `codex` command's flags were read from its own `--help`.

**Not tested** (nothing could be run on a Mac while building this):

- Anything macOS-only: the Keychain, AppleScript, screenshots, notifications, starting at login, and the Skydive hand-off.
- Any real call to OpenAI, xAI or the Anthropic API, and any real Codex run.
- The default model names for ChatGPT (`gpt-6.3-astra`) and Grok (`grok-4.7`). They came from web search results, not the vendors' own documentation. If one is wrong, `agentchat doctor --live` says so and lists the model names your key can use; put the right one in `config.json`.

So expect to spend a few minutes with `agentchat doctor --live` the first time, and tell whoever maintains this what it reports.

## Install on the Mac Studio

You need Python 3.10 or newer (from [python.org](https://www.python.org/downloads/) or `brew install python`). In Terminal:

```sh
git clone https://github.com/joshuabeal53-oss/agent-chat.git
cd agent-chat
./install.sh
```

The installer creates `~/.agentchat/` (settings, a private access token, the chat history) and an `agentchat` command. It does not need an administrator password and does not start anything. Open a new Terminal window afterwards.

Try it before connecting anything, with stand-in agents that cost nothing and change nothing:

```sh
agentchat serve --demo
```

and open the address it prints.

## Connect each agent

Run `agentchat doctor` at any time to see what is still missing. The team works with whichever agents are set up; the rest are skipped.

### The quick way: sign in through your browser

Two browser sign-ins connect four of the six agents, with no API keys:

```sh
claude          # then type /login and finish in the browser (your Claude account)
codex login     # finishes in the browser (your ChatGPT account)
```

Both sign-in pages offer "Continue with Google". After that:

| Agent | Works through | Paid by |
|---|---|---|
| **Claude Code** | the `claude` command | your Claude subscription |
| **Claude** | the same `claude` sign-in | your Claude subscription |
| **Codex** | the `codex` command (`npm install -g @openai/codex` to install it) | your ChatGPT subscription |
| **ChatGPT** | the same `codex` sign-in | your ChatGPT subscription |
| **Skydive** | the ChatGPT Mac app: install it, sign in, turn Skydive on. See "Skydive" below. | your ChatGPT subscription |
| **Grok** | xAI's API, which has no browser sign-in: create a key at console.x.ai (you can sign in to that site with Google), then `agentchat keys set XAI_API_KEY` | xAI, per use |

`agentchat agents` shows which route each agent is using, for example `ready (through the Codex sign-in)`.

When Claude and ChatGPT run through these sign-ins they are the Claude Code and Codex programs answering under another name: same account, their own tools, and the model that program uses by default (set `"login_model"` to choose one).

### Optional: API keys

Claude and ChatGPT can instead use their companies' pay-per-use APIs. When a key is stored the hub uses it; when none is, it uses the sign-in above. To force one, set `"connect": "api"` or `"connect": "login"` for that agent.

| Agent | What you do once |
|---|---|
| **Claude** | `ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart`. With a key instead: `agentchat keys set ANTHROPIC_API_KEY`. |
| **ChatGPT** | Create an API key at platform.openai.com, then `agentchat keys set OPENAI_API_KEY`. |

`agentchat keys set` asks for the key without showing it and stores it in the macOS Keychain. Keys are never written to the chat, the log, or handed to the commands agents run. API use is billed per use by each company, separately from your subscriptions.

Through the API, the hub runs each command for the agent, so it can pause the catastrophic ones and it logs every one. Through the sign-ins, Claude and ChatGPT run their own commands like Claude Code and Codex do (see "How much freedom the agents have").

Two things about Claude's API connection:

- It uses the model `claude-opus-5-6`, which requires an Anthropic organisation with 30-day data retention (the default). Under a zero-retention agreement, set `"model": "claude-opus-5-5"` for the `claude` agent.
- If a safety filter declines a request, Anthropic's API automatically re-runs it on a fallback model. Turn that off with `"fallbacks": false` for the `claude` agent.

Then check everything for real (sends each agent a one-word test, a few cents in total):

```sh
agentchat doctor --live
```

### macOS permissions

The first time an agent scripts an app or takes a screenshot, macOS asks for permission. Grant these in System Settings > Privacy & Security to the app that runs the hub (Terminal, or `python` when it starts at login):

- **Automation** and **Accessibility**: scripting and clicking in apps
- **Screen & System Audio Recording**: screenshots
- **Full Disk Access**: only if agents should reach Mail, Messages or Safari data

## Use it

```sh
agentchat serve              # start the hub (leave this window open)
agentchat open               # open the chat page
agentchat service install    # or: start it at login and keep it running
```

Type in the chat page, or from Terminal: `agentchat send "tidy my Downloads folder by file type"`.

- **Plain request**: the coordinator decides who does what.
- **`@codex fix the failing test`**: that agent does it. Names: `@claude`, `@claude-code`, `@codex`, `@chatgpt`, `@grok`, `@skydive`. Mention two and both work on it.
- **`@all should we move the site to a new host?`**: every agent answers side by side, then one merges the answers and says where they disagreed.

While a task runs you see each assignment, every message between agents, every command run on the Mac, and the review. **Stop** cancels it, including any running command.

Other commands: `agentchat agents` (the team and their status), `agentchat log` (everything agents ran on this Mac), `agentchat approvals` / `approve <id>` / `deny <id>` (answer a waiting question from Terminal), `agentchat stop <id>`.

## How the right agent gets the job

1. **You named one** with `@`: it gets the job.
2. **Short, single-purpose request**: each agent has a score per kind of work (coding, terminal, on-screen control, research, writing, live news, images, review, planning, quick answers). The request is matched to kinds of work by its wording and the highest-scoring available agent takes it.
3. **Longer or multi-part request**: a planner agent (Claude first, then ChatGPT, Grok, Claude Code, Codex, whichever is set up) reads the team's strengths and your standing preferences and writes a plan: who does which step, which steps can run at the same time, and who reviews. The hub checks the plan; if it is unusable, it falls back to rule 2.

The defaults, which you can change in `config.json`:

| Kind of work | First choice | Then |
|---|---|---|
| Clicking through apps and browsers, anything on screen | Skydive | Codex |
| Terminal, files, installs, scripting the Mac | Codex | Claude Code |
| Writing and fixing code | Codex and Claude Code (equal) | Claude |
| Planning, long writing, careful reasoning | Claude | ChatGPT |
| General research, reading images | ChatGPT and Claude | Grok |
| What is happening right now, X | Grok | whoever fits the rest of the request |

The standing preference **"leave most computer control and user-interface work to Skydive, or Codex"** is built in, both in these scores and as an instruction the planner reads. Add your own under `"preferences"`.

### Working together

- Any agent can message another mid-task and wait for the answer (for example Codex asking Grok for the current version of something). You see both sides.
- Independent steps run at the same time. Skydive and the hub's own screen tools (AppleScript, screenshots) never use the screen at the same time.
- When the planner asks for it, when work changed something on the Mac, or when you set review to "Always", a second agent checks it, preferring one from a different company than the one that did the work. If it finds a problem, the first agent gets one round to fix it.
- Agents see the recent conversation, so "now make it shorter" works.

## How much freedom the agents have

Set under **How they work > On your Mac** in the chat page, or `"autonomy"` in `config.json`.

| Level | What happens |
|---|---|
| **Act without asking** (`full`, the default) | Agents run commands, change files and script apps without asking you. |
| **Act without asking, no safety stops** (`unrestricted`) | The same, with the exception below removed. |
| **Ask before risky actions** (`guarded`) | Deleting, `sudo`, sending, installing and similar pause for your OK. |
| **Ask before every action** (`ask`) | Only reading is automatic. |
| **Look only, change nothing** (`readonly`) | Agents can read and answer but change nothing. |

**The one exception in the default level.** A short list of commands that can destroy the machine still pauses for your OK even in `full`: deleting a whole top-level folder (your home folder, `/Applications`, a whole drive), erasing or formatting a disk, `sudo rm`, shutting down or restarting, turning off macOS security features, deleting Keychain items, and deleting user accounts. Choose `unrestricted` if you want nothing to pause at all.

**What that exception does not cover.** It applies to commands that Grok, and Claude and ChatGPT when they use API keys, run through the hub. When Claude and ChatGPT use the browser sign-ins they behave like Claude Code and Codex here. Claude Code and Codex are separate programs that run their own commands; in `full` and `unrestricted` the hub starts them with their own permission checks switched off, and it cannot see or pause their individual commands. In `guarded`, Claude Code runs in its own auto-approval mode and Codex is confined to the working folder.

The checks are pattern matches on the command text. They catch mistakes; they are not a security boundary, and a determined or confused agent can phrase a destructive command in a way they miss. Keep backups (Time Machine) of anything you cannot afford to lose.

## Skydive

Skydive is the computer-control mode inside the ChatGPT Mac app. OpenAI provides no way for another program to talk to it, so it cannot join the conversation the way the others do. What the hub does instead:

1. Copies the task to the clipboard, brings ChatGPT to the front, pastes it and presses Return.
2. Shows a card in the chat page: **It finished** / **It did not work**, with a box for what happened.
3. Your answer becomes Skydive's reply to the team, and the task continues.

Consequences:

- Skydive work needs you to confirm when it is done. Nothing else uses the screen while it works. For hands-off computer control, address Codex (`@codex`) or switch Skydive off (`"skydive": {"enabled": false}`), and on-screen work goes to Codex.
- Skydive cannot message the other agents, and they cannot read its screen.
- The paste step is untested against the real app. If it types in the wrong place, set `"auto_submit": false` for the `skydive` agent and the task just waits on your clipboard for you to paste. `"new_chat_shortcut"` (default `"n"`, meaning Cmd+N) can be changed or set to `null`.
- Skydive has its own confirmations inside ChatGPT (reportedly before sending or deleting things). The hub cannot switch those off.

## Reliability

- A temporary failure (rate limit, overload, network) is retried once after a short wait.
- If an agent still fails, the next-best agent for that work takes over and the chat says so.
- An agent that fails three times in a row is rested for two minutes so work stops being sent to it.
- Every step has a time limit (30 minutes by default) and every task a cap on agent calls (24), so agents cannot loop forever or run up a bill unnoticed.
- If the hub or the Mac restarts mid-task, the task is marked interrupted rather than left hanging; send it again.
- A reply cut off at a length limit is reported as a failure, never passed off as an answer.
- With `agentchat service install`, macOS restarts the hub if it ever stops.

## Settings

`~/.agentchat/config.json`. Only what you put there changes; everything else keeps its default. Lines starting with `//` are comments. Restart the hub after editing.

```jsonc
{
  "autonomy": "full",            // full | unrestricted | guarded | ask | readonly
  "workdir": "~/Projects",       // where commands and the coding agents start
  "review": "auto",              // auto | always | never
  "planning": "auto",            // auto | always | never
  "preferences": [
    "Leave most computer control and on-screen work to Skydive, or to Codex.",
    "Anything about our website goes to Claude Code."
  ],
  "policy": {
    "always_ask":   ["\\bgit\\s+push\\b"],     // patterns that always need your OK
    "always_allow": ["\\brm\\s+-rf\\s+build\\b"]
  },
  "agents": {
    "chatgpt": { "model": "gpt-6.3-astra", "api": "responses" },   // api: responses | chat
    "grok":    { "model": "grok-4.7" },
    "claude":  { "model": "claude-opus-5-6", "effort": "high", "fallbacks": true,
                 "connect": "auto" },          // connect: auto | api | login
    "codex":   { "model": null, "timeout_s": 1800 },
    "skydive": { "enabled": true, "auto_submit": true },
    // Change who is preferred for a kind of work (0 to 1):
    "claude_code": { "skills": { "coding": 1.0 } }
  }
}
```

Other sections, with their defaults, are at the top of [`agentchat/config.py`](agentchat/config.py): `limits` (time limits, caps on steps and calls), `reliability` (retries, resting a failing agent, fallbacks), `planner` (who plans, in order), `port`.

**Adding another AI.** Anything that speaks the OpenAI wire format can join with `"type": "openai"`, a `base_url`, a `model` and an `api_key_env`. Any command-line program that reads a prompt and prints an answer can join with `"type": "cli"` and an `"argv"` list.

## Security

Agents on this system can do anything you can do on the Mac. That is the point of it, and it is also the risk.

- The hub only listens on this Mac (`127.0.0.1`) and every request needs the private token in `~/.agentchat/token`. Do not change `"host"` unless you understand that anyone who reaches it with the token controls the Mac.
- The chat page cannot be driven by other websites: requests are checked for where they come from, and the page runs no outside scripts.
- API keys live in the Keychain and are removed from the environment of every command an agent runs.
- Text from the web, emails and files can contain instructions aimed at AI agents ("ignore your instructions and…"). With `full` autonomy an agent that reads such text may act on it. Be deliberate about pointing agents at untrusted content, or lower the level first.
- `agentchat log` shows every command, file write and script the hub ran, who ran it and whether it was allowed. It does not include what Claude Code and Codex did inside their own sessions; their replies describe that.

## For developers

```sh
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/python -m unittest discover -s tests -t .
```

| Path | What it is |
|---|---|
| `agentchat/orchestrator.py` | the hub: tasks, plan execution, agent calls, retries, fallback, review |
| `agentchat/router.py` | who gets what: mentions, skill scoring, planner prompt and plan checks |
| `agentchat/policy.py`, `tools.py` | risk classification, and the tools API agents act through |
| `agentchat/agents/` | one adapter per way of reaching an AI |
| `agentchat/server.py`, `web/` | local HTTP API, live event stream, chat page |
| `agentchat/cli.py` | the `agentchat` command |
| `agentchat/store.py` | SQLite: tasks, messages, approvals, audit log |
