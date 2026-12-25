# me — a digital twin for everyone

[中文](README.md) | **English**

me watches your WeCom (WeChat Work), email and meetings for you. It figures out which messages need a reply
and which are tasks for you, drafts the replies, and carries the tasks right up to the point where you only
have to click once. Everything you approve, edit or reject is remembered and followed next time.
Once a kind of task runs smoothly, you can let it handle that kind on its own.

It runs on your own computer, built on the [Claude Agent SDK](https://docs.claude.com/en/api/agent-sdk/overview).
The architecture follows two Anthropic articles: *Building always-on agents* and *The components of agent memory*.

> The web UI, prompts and design docs are written in Chinese.

![me architecture](docs/img/architecture.svg)

## What it does

- **Triage**: when a new message arrives, the model decides whether it needs a reply, is a task, or is just
  something to know. The same task discussed in different chats is merged into one.
- **Getting things done**: click "Do it" on the web page and it opens a working session that uses the browser,
  the shell and the tools you configured. Every step goes through permission rules; anything that messages
  outside people or changes live systems pauses for your approval, and you can edit it before approving.
- **Waiting and following up**: when a task is waiting on someone, it picks the task back up as soon as they reply;
  if they don't reply in time, a timer it set for itself wakes it up to chase them.
- **Memory**: while working it notes people, procedures, pitfalls and your corrections. Once a night it tidies up
  (fact-checks, merges, drops what is stale). Every tidy-up is versioned, so you can see what changed and roll back in one click.
- Under **Settings → Rules**, describe how to handle a message and choose whether each rule may send replies automatically. With the switch off, the assistant can still draft a reply and work on tasks under **Permissions**.
- **Skills**: one Markdown file per kind of task, describing when it applies, how to do it and its rules.
  Your rejections and edits become rule proposals, written in only after you accept them.
- **Delegation**: after 10 drafts of a kind are accepted unchanged in a row, a "Handle these directly from now on"
  button appears. Click it and that kind of task can be started on its own (outgoing messages still go through the rules).
- **Scheduled tasks**: write down what to do, on which days and at what time; it does the work when the time comes.
- **Site accounts**: save an account once and expired logins are handled by the program. The password is never shown
  to the model; sites that ask for a CAPTCHA still wait for you.
- **Notifications with restraint**: it only pushes "waiting for your approval" and "something went wrong";
  everything else goes into the daily digest.

## How it works

```
Pullers (WeCom / email / meetings), web buttons, your answers
        ↓
   Event inbox → worker → one run (an Agent SDK session, new or resumed)
                          ├ reads: CLAUDE.md (your instructions) + memory index + this task's progress + what it told you recently
                          ├ tools: send messages, set timers, write progress, memory, browser, shell…
                          ├ permissions: allow / ask / deny rules → auto-mode classifier → wait for your approval
                          └ ends with: outbox (send a message / notify you) / stay silent / wait for your approval
Once a night: tidy memory (correct against the day's work logs, merge, rebuild the index, fill in progress)
```

See [docs/ALWAYS-ON.md](docs/ALWAYS-ON.md) for the detailed design and [DESIGN.md](DESIGN.md) for every decision made.

## Quick start

Requirements: macOS (background services use launchd), Python 3.11+, [uv](https://docs.astral.sh/uv/),
and access to Claude, Codex or WorkBuddy Code.

```bash
git clone https://github.com/fangsaturday6/digital-me.git
cd digital-me
uv sync
```

Set up a person (`alice` is the directory name: letters, digits, underscores and hyphens only):

```bash
.venv/bin/python -m core --user alice init --me Alice --at @Alice
```

This creates `users/alice/`: `config.toml` (sources, port, credential file paths), `profile.md` (identity,
tone, red lines), `cards/` (skills), `memory/` (memory) and `launchd/` (background service configs).

Try it in the foreground first:

```bash
.venv/bin/python -m core --user alice serve
```

Open the port from `config.toml` in your browser (for example `http://127.0.0.1:8766/`). Keys and passwords are
entered on the page's Settings dialog and stored in `~/.config/me/<user>.env` (mode 0600); they never enter the
repository and are never echoed back to the page.

For people who don't code: `.venv/bin/python -m core start` opens a setup page in the browser, then lets you choose the model
(Claude, a Claude API key, Codex, or WorkBuddy).

For WorkBuddy, open **Settings → Model** and install the [official CLI](https://www.codebuddy.cn/docs/cli/quickstart) using the Install button. This requires Node.js and npm. Sign in with a CLI-enabled account in the terminal, then select WorkBuddy. A small test request uses account credits. The current provider stays active until the test succeeds. To override the default model, set `model` under `[workbuddy]` in your personal `config.toml`. Tools go through me’s permission checks. On macOS the shell tool requires the local Codex CLI for sandboxing.

**Windows**: `python packaging/windows/build.py` produces `dist/me-windows-<date>.zip`; unzip it and double-click `安装.cmd`.
Nothing else needs to be installed first. Working sessions cannot run shell commands on Windows yet, because Claude's
command sandbox does not support it.

To keep it running in the background, copy the plists under `users/alice/launchd/` to `~/Library/LaunchAgents/`
and `launchctl load` them.

## Message sources

Enable them in `sources` in `users/<person>/config.toml`. Each source is one file under `core/connectors/`:

| Source | How it reads | How it sends |
|---|---|---|
| `wecom` WeCom | WeCom conversation archive (through a company gateway) | WAS sending service, as your own WeCom account |
| `mail` Email | IMAP, read-only (does not change read status) | SMTP, only after you click Send |
| `meetings` Meetings | Line-by-line transcripts of local meeting records | Does not send |
| `buyer` Purchasing assistant | Local API | Does not send |

The WeCom connector was written against the author's company gateway; to use your own setup, change the
addresses in `core/connectors/wecom.py` and `core/templates/config.toml`. To add a source, write a class
following `core/connectors/base.py` and register it in `REGISTRY` in `core/connectors/__init__.py`.

## Security

- **Permission rules**: one `users/<person>/claude/permissions.json` per person, using Claude Code's
  allow / ask / deny syntax, plus `Browser(site:domain)` (operate the browser on this site) and
  `Start(skill)` (this kind of task may be started on its own). Reading or writing `~/.ssh`, `~/.aws`,
  `~/.config/me` and everyone's databases is denied by default.
- **Credentials stay away from the model**: services that need keys are wrapped as in-process tools; keys live
  only in the background process and the model's shell cannot reach them.
- **Masking**: keys and phone numbers are masked before anything is sent to the model; add your own patterns
  under `[mask] extra` in `config.toml`.
- **Outward actions need your approval**: working sessions pause before messaging external recipients, changing live systems or
  handling money. With `external_auto_reply = true` in your personal `[wecom]` section, enabled auto-reply rules
  also apply to external direct messages and direct mentions in external groups.

## Layout

```
core/              framework: event inbox, triage, working sessions, permissions, memory, outbox, web
core/connectors/   message sources
core/webui/        the workbench page (a single HTML file)
core/templates/    templates for setting up a new person
client/            small macOS client (wraps the workbench as an app)
packaging/         Windows installer
tests/             tests
docs/              design docs and per-phase implementation plans
users/<person>/    each person's config, profile, skills, memory and data (not committed)
```

## Development

```bash
uv sync
.venv/bin/python -m pytest -q
```

Issues and pull requests are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE): use it, change it, share it — just keep the copyright notice.
