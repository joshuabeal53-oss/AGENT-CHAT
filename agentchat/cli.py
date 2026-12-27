"""The `agentchat` command."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import platform
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import __version__
from . import config as config_mod

IS_MAC = platform.system() == "Darwin"
SERVICE_LABEL = "com.agentchat.hub"
STARTER_CONFIG = """{
  // Agent Chat settings. Only what you put here changes; everything else
  // keeps its default. The full list of options is in the README.
  //
  // "autonomy": "full",        // full | unrestricted | guarded | ask | readonly
  // "workdir": "~/Projects",   // where commands and the coding agents start
  // "agents": {
  //   "chatgpt": { "model": "gpt-6.3-astra" },
  //   "grok":    { "model": "grok-4.7" },
  //   "skydive": { "enabled": true },
  //   // Claude and ChatGPT use an API key when one is stored, otherwise the
  //   // Claude Code / Codex sign-in. Force one with "api" or "login":
  //   "claude":  { "connect": "login" }
  // }
}
"""


# ------------------------------------------------------------ HTTP client
class HubDown(Exception):
    pass


class Client:
    def __init__(self, cfg: dict, token: str | None = None, url: str | None = None):
        self.url = (url or f"http://{cfg['host']}:{cfg['port']}").rstrip("/")
        self.token = token if token is not None else \
            config_mod.load_token(config_mod.home_dir(cfg))

    def call(self, path: str, body: dict | None = None, timeout: float = 30) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            self.url + path, data=data, method="POST" if data is not None else "GET",
            headers={"Authorization": f"Bearer {self.token}",
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as exc:
            try:
                message = json.loads(exc.read()).get("error", str(exc))
            except (json.JSONDecodeError, OSError):
                message = str(exc)
            raise RuntimeError(message) from exc
        except (urllib.error.URLError, ConnectionError, TimeoutError) as exc:
            raise HubDown(f"the hub is not answering at {self.url} "
                          "(start it with `agentchat serve`)") from exc


def _out(text: str = "") -> None:
    print(text, flush=True)


# -------------------------------------------------------------- commands
def cmd_init(args, cfg) -> int:
    home = config_mod.home_dir(cfg)
    home.mkdir(parents=True, exist_ok=True)
    path = home / "config.json"
    if not path.exists():
        path.write_text(STARTER_CONFIG)
        _out(f"Created {path}")
    else:
        _out(f"Kept your existing {path}")
    config_mod.load_token(home)
    _out(f"Your hub's private token is in {home / 'token'}")
    _out("\nNext:\n  agentchat doctor     see what each agent still needs\n"
         "  agentchat serve      start the hub\n  agentchat open       open the chat page")
    return 0


def cmd_serve(args, cfg) -> int:
    from .orchestrator import Hub
    from .server import serve

    home = config_mod.home_dir(cfg)
    home.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.FileHandler(home / "hub.log"), logging.StreamHandler()])
    if args.port:
        cfg["port"] = args.port
    if args.demo:
        cfg["review"] = "always"
    sources = config_mod.load_secrets(cfg)
    token = config_mod.load_token(home)
    hub = Hub(cfg, demo=args.demo,
              store_path=str(home / ("demo.db" if args.demo else "hub.db")))
    try:
        server = serve(hub, token)
    except OSError as exc:
        _out(f"Could not start on port {cfg['port']}: {exc}. Is the hub already "
             "running? Try `agentchat open`, or pick another port with --port.")
        return 1
    if cfg["host"] not in ("127.0.0.1", "localhost", "::1"):
        _out(f"WARNING: listening on {cfg['host']}. Anyone on that network who "
             "has the token can run commands on this Mac.")
    _out(f"Agent Chat {__version__} is running{' in demo mode' if args.demo else ''}.")
    _out(f"  Chat page:  {hub.url}/#token={token}")
    _out(f"  Autonomy:   {hub.autonomy}")
    for info in hub.agents_state():
        state = "ready" if info["available"] else f"not set up ({info['reason']})"
        _out(f"  {info['label']:<12} {state}")
    if sources:
        _out("  Keys found: " + ", ".join(f"{k} ({v})" for k, v in sources.items()))
    _out("Press Ctrl+C to stop.")

    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    try:
        server.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        _out("\nStopping.")
    finally:
        hub.shutdown()
        server.server_close()
    return 0


def cmd_open(args, cfg) -> int:
    token = config_mod.load_token(config_mod.home_dir(cfg))
    url = f"http://{cfg['host']}:{cfg['port']}/#token={token}"
    try:
        Client(cfg).call("/api/health", timeout=3)
    except HubDown as exc:
        _out(str(exc))
        return 1
    if IS_MAC:
        subprocess.run(["open", url], check=False)
        _out("Opened the chat page in your browser.")
    else:
        _out(url)
    return 0


def _print_message(message: dict, labels: dict) -> None:
    kind = message["kind"]
    if kind == "user":
        return
    who = labels.get(message["sender"], message["sender"])
    to = f" -> {labels.get(message['recipient'], message['recipient'])}" \
        if message.get("recipient") else ""
    tag = {"tool": " [action]", "plan": " [plan]", "review": " [review]",
           "system": "", "assign": " [assignment]", "ask": " [asks]"}.get(kind, "")
    _out(f"\n{who}{to}{tag}:\n{message['text']}")


def _follow(client: Client, task: dict) -> int:
    labels = {"coordinator": "Coordinator"}
    try:
        labels.update({a["name"]: a["label"]
                       for a in client.call("/api/state")["agents"]})
    except (RuntimeError, HubDown):
        pass
    last, answered = 0, set()
    while True:
        for message in client.call(f"/api/messages?after={last}&task={task['id']}")["messages"]:
            last = message["id"]
            _print_message(message, labels)
        current = client.call(f"/api/tasks/{task['id']}")
        if current["status"] in ("done", "failed", "cancelled", "interrupted"):
            for message in client.call(f"/api/messages?after={last}&task={task['id']}")["messages"]:
                _print_message(message, labels)
            _out(f"\n[{current['status']}]")
            return 0 if current["status"] == "done" else 1
        for prompt in client.call("/api/state")["prompts"]:
            if prompt["task_id"] == task["id"] and prompt["id"] not in answered:
                answered.add(prompt["id"])
                _out(f"\nWAITING FOR YOU: {prompt['title']}\n{prompt['detail']}\n"
                     f"Answer in the chat page, or run: agentchat approve {prompt['id']}"
                     f"   /   agentchat deny {prompt['id']}")
        time.sleep(0.7)


def cmd_send(args, cfg) -> int:
    client = Client(cfg)
    text = " ".join(args.text).strip() or sys.stdin.read().strip()
    if not text:
        _out("Nothing to send.")
        return 1
    try:
        task = client.call("/api/send", {"text": text})
        if args.no_wait:
            _out(f"Sent as task {task['id']}.")
            return 0
        return _follow(client, task)
    except KeyboardInterrupt:
        _out("\nLeft it running. Stop it with: agentchat stop " + task["id"])
        return 130
    except (HubDown, RuntimeError) as exc:
        _out(str(exc))
        return 1


def cmd_ask(args, cfg) -> int:
    """`agentchat ask codex "..."`.

    Run by an agent inside a task, it messages a teammate and prints the
    reply. Run by a person, it is the same as sending "@codex ..."."""
    message = " ".join(args.message).strip() or sys.stdin.read().strip()
    token = os.environ.get("AGENTCHAT_TOKEN", "")
    if token.startswith("tt_"):
        client = Client(cfg, token=token, url=os.environ.get("AGENTCHAT_URL"))
        try:
            reply = client.call("/api/ask", {"agent": args.agent, "message": message},
                                timeout=cfg["limits"]["step_timeout_s"] + 60)
        except (HubDown, RuntimeError) as exc:
            _out(f"Could not ask {args.agent}: {exc}")
            return 1
        _out(reply["reply"])
        return 0
    args.text, args.no_wait = [f"@{args.agent} {message}"], False
    return cmd_send(args, cfg)


def cmd_agents(args, cfg) -> int:
    try:
        agents = Client(cfg).call("/api/state")["agents"]
    except (HubDown, RuntimeError):
        from .agents import build_agents
        config_mod.load_secrets(cfg)
        agents = [a.describe() for a in build_agents(cfg).values()]
    for info in agents:
        state = "ready" if info["available"] else f"not set up: {info['reason']}"
        if info["available"] and info.get("via"):
            state += f" (through the {info['via']})"
        model = f"  [{info['model']}]" if info.get("model") else ""
        _out(f"{info['name']:<12} {info['label']:<12} {state}{model}")
        _out(f"{'':<12} {info['strengths']}")
    return 0


def cmd_doctor(args, cfg) -> int:
    from .agents import AgentError, build_agents
    from .agents.cli_agents import CLIAgent, _ping

    problems = 0
    _out(f"Agent Chat {__version__}, Python {platform.python_version()}, "
         f"{platform.system()} {platform.release()}")
    _out(f"Config: {cfg['_path']} ({'found' if Path(cfg['_path']).exists() else 'not created yet, using defaults'})")
    sources = config_mod.load_secrets(cfg)
    try:
        health = Client(cfg).call("/api/health", timeout=3)
        _out(f"Hub: running at http://{cfg['host']}:{cfg['port']}"
             f"{' (demo mode)' if health.get('demo') else ''}")
    except (HubDown, RuntimeError):
        _out("Hub: not running (start it with `agentchat serve`)")
    _out(f"Autonomy: {cfg['autonomy']}\n")
    hub = None
    if args.live:
        from .orchestrator import Hub
        hub = Hub(cfg, store_path=":memory:")
    for name, agent in build_agents(cfg).items():
        ok, reason = agent.available()
        if not ok:
            problems += 1
            _out(f"[ ] {agent.label:<12} not set up: {reason}")
            continue
        line = f"[x] {agent.label:<12} set up"
        if agent.via:
            line += f" through the {agent.via}"
        key = agent.cfg.get("api_key_env")
        if key and key in sources:
            line += f" (key from {sources[key]})"
        if not args.live:
            _out(line)
            continue
        try:
            reply = _ping(agent, hub) if isinstance(agent, CLIAgent) else agent.ping()
            _out(f"{line}; live test replied: {reply[:60]!r}")
        except AgentError as exc:
            problems += 1
            _out(f"[!] {agent.label:<12} live test failed: {exc}")
            if exc.hint:
                _out(f"    To fix: {exc.hint}")
            if hasattr(agent, "list_models") and "not found" in str(exc):
                try:
                    models = agent.list_models()
                    _out("    Models this key can use: " + ", ".join(models[:40]))
                except AgentError:
                    pass
        except NotImplementedError:
            _out(line)
    if not args.live:
        _out("\nThis only checked that each agent is installed or has a key. "
             "`agentchat doctor --live` sends each one a one-word test (a few "
             "cents in total).")
    if IS_MAC:
        _out("\nmacOS permissions agents may need (System Settings > Privacy & "
             "Security), granted to the app that runs the hub (Terminal, or "
             "python when it runs at login):\n"
             "  Automation and Accessibility  to script and click in apps\n"
             "  Screen & System Audio Recording  for screenshots\n"
             "  Full Disk Access  only if agents should reach Mail, Messages or Safari data")
    return 1 if problems else 0


def cmd_keys(args, cfg) -> int:
    home = config_mod.home_dir(cfg)
    names = config_mod.secret_names(cfg)
    if args.action == "list":
        sources = config_mod.load_secrets(cfg)
        for name in names:
            _out(f"{name:<22} {sources.get(name, 'not set')}")
        return 0
    if not args.name:
        _out(f"Which key? One of: {', '.join(names)}")
        return 1
    if args.action == "set":
        if IS_MAC:
            # `security` asks for the value itself, so it never appears in the
            # process list or the shell history.
            _out(f"Paste the value for {args.name} when asked (it is stored in "
                 "your macOS Keychain).")
            done = subprocess.run(["security", "add-generic-password", "-U", "-s",
                                   config_mod.KEYCHAIN_SERVICE, "-a", args.name, "-w"])
            if done.returncode != 0:
                _out("The Keychain did not accept it.")
                return 1
        else:
            value = getpass.getpass(f"Value for {args.name}: ").strip()
            if not value:
                _out("Nothing entered.")
                return 1
            path = home / "secrets.env"
            home.mkdir(parents=True, exist_ok=True)
            lines = [l for l in (path.read_text().splitlines() if path.exists() else [])
                     if not l.startswith(args.name + "=")]
            path.touch(mode=0o600)
            path.write_text("\n".join(lines + [f"{args.name}={value}"]) + "\n")
            path.chmod(0o600)
        _out(f"Saved {args.name}. Restart the hub so it picks the key up.")
        return 0
    if args.action == "remove":
        if IS_MAC:
            subprocess.run(["security", "delete-generic-password", "-s",
                            config_mod.KEYCHAIN_SERVICE, "-a", args.name],
                           capture_output=True)
        path = home / "secrets.env"
        if path.exists():
            kept = [l for l in path.read_text().splitlines()
                    if not l.startswith(args.name + "=")]
            path.write_text("\n".join(kept) + ("\n" if kept else ""))
        _out(f"Removed {args.name}.")
        return 0
    return 1


def cmd_approvals(args, cfg) -> int:
    try:
        prompts = Client(cfg).call("/api/state")["prompts"]
    except (HubDown, RuntimeError) as exc:
        _out(str(exc))
        return 1
    if not prompts:
        _out("Nothing is waiting for you.")
    for prompt in prompts:
        _out(f"{prompt['id']}  {prompt['title']}\n{prompt['detail']}\n")
    return 0


def cmd_decide(args, cfg) -> int:
    decision = "approved" if args.command == "approve" else "denied"
    try:
        result = Client(cfg).call(f"/api/prompts/{args.id}",
                                  {"decision": decision, "answer": " ".join(args.note)})
    except (HubDown, RuntimeError) as exc:
        _out(str(exc))
        return 1
    _out(f"{args.id}: {result['status']}")
    return 0


def cmd_stop(args, cfg) -> int:
    try:
        result = Client(cfg).call(f"/api/tasks/{args.id}/cancel", {})
    except (HubDown, RuntimeError) as exc:
        _out(str(exc))
        return 1
    _out("Stopping." if result["cancelled"] else "That task is not running.")
    return 0


def cmd_log(args, cfg) -> int:
    try:
        rows = Client(cfg).call("/api/audit")["audit"]
    except (HubDown, RuntimeError) as exc:
        _out(str(exc))
        return 1
    for row in reversed(rows[:args.count]):
        when = time.strftime("%m-%d %H:%M:%S", time.localtime(row["ts"]))
        first = row["input"].splitlines()[0][:110] if row["input"] else ""
        _out(f"{when}  {row['agent']:<12} {row['tool']:<12} {row['decision']:<16} {first}")
    return 0


def _plist(cfg: dict) -> str:
    from .agents.cli_agents import search_path
    home = config_mod.home_dir(cfg)
    args = [sys.executable, "-m", "agentchat", "serve"]
    if cfg["_path"] != str(home / "config.json"):
        args[3:3] = ["--config", cfg["_path"]]
    items = "\n".join(f"        <string>{a}</string>" for a in args)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>{SERVICE_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
{items}
    </array>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>ThrottleInterval</key><integer>10</integer>
    <key>WorkingDirectory</key><string>{Path.home()}</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key><string>{search_path()}</string>
    </dict>
    <key>StandardOutPath</key><string>{home / 'service.log'}</string>
    <key>StandardErrorPath</key><string>{home / 'service.log'}</string>
</dict>
</plist>
"""


def cmd_service(args, cfg) -> int:
    if not IS_MAC:
        _out("Running at login is set up through launchd, which is macOS only.")
        return 1
    path = Path.home() / "Library" / "LaunchAgents" / f"{SERVICE_LABEL}.plist"
    domain = f"gui/{os.getuid()}"
    if args.action == "install":
        config_mod.home_dir(cfg).mkdir(parents=True, exist_ok=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["launchctl", "bootout", f"{domain}/{SERVICE_LABEL}"],
                       capture_output=True)
        path.write_text(_plist(cfg))
        done = subprocess.run(["launchctl", "bootstrap", domain, str(path)],
                              capture_output=True, text=True)
        if done.returncode != 0:
            _out(f"launchd refused it: {done.stderr.strip()}")
            return 1
        _out("The hub now starts when you log in and restarts if it stops.\n"
             "Open it with `agentchat open`.")
        return 0
    if args.action == "uninstall":
        subprocess.run(["launchctl", "bootout", f"{domain}/{SERVICE_LABEL}"],
                       capture_output=True)
        if path.exists():
            path.unlink()
        _out("The hub no longer starts at login.")
        return 0
    done = subprocess.run(["launchctl", "print", f"{domain}/{SERVICE_LABEL}"],
                          capture_output=True, text=True)
    if done.returncode != 0:
        _out("Not installed as a login service.")
        return 1
    state = next((l.strip() for l in done.stdout.splitlines() if "state =" in l), "")
    _out(f"Installed. {state}")
    return 0


# ------------------------------------------------------------------ main
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentchat",
        description="One room where ChatGPT, Codex, Skydive, Claude, Claude Code "
                    "and Grok work together on your Mac.")
    parser.add_argument("--config", help="path to config.json")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the settings folder and token")
    serve = sub.add_parser("serve", help="start the hub")
    serve.add_argument("--demo", action="store_true",
                       help="stand-in agents: no keys, no cost, nothing changes")
    serve.add_argument("--port", type=int)
    serve.add_argument("--verbose", action="store_true")
    sub.add_parser("open", help="open the chat page")
    send = sub.add_parser("send", help="send a message and watch the team work")
    send.add_argument("text", nargs="*")
    send.add_argument("--no-wait", action="store_true")
    ask = sub.add_parser("ask", help="message one agent")
    ask.add_argument("agent")
    ask.add_argument("message", nargs="*")
    sub.add_parser("agents", help="list the team")
    doctor = sub.add_parser("doctor", help="check what each agent needs")
    doctor.add_argument("--live", action="store_true",
                        help="send each agent a one-word test")
    keys = sub.add_parser("keys", help="store API keys")
    keys.add_argument("action", choices=["set", "list", "remove"])
    keys.add_argument("name", nargs="?")
    sub.add_parser("approvals", help="what is waiting for your answer")
    for name in ("approve", "deny"):
        decide = sub.add_parser(name, help=f"{name} a waiting request")
        decide.add_argument("id")
        decide.add_argument("note", nargs="*")
    stop = sub.add_parser("stop", help="stop a running task")
    stop.add_argument("id")
    logp = sub.add_parser("log", help="what agents ran on this Mac")
    logp.add_argument("-n", "--count", type=int, default=40)
    service = sub.add_parser("service", help="run the hub at login (macOS)")
    service.add_argument("action", choices=["install", "uninstall", "status"])
    return parser


COMMANDS = {
    "init": cmd_init, "serve": cmd_serve, "open": cmd_open, "send": cmd_send,
    "ask": cmd_ask, "agents": cmd_agents, "doctor": cmd_doctor, "keys": cmd_keys,
    "approvals": cmd_approvals, "approve": cmd_decide, "deny": cmd_decide,
    "stop": cmd_stop, "log": cmd_log, "service": cmd_service,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = config_mod.load(args.config or os.environ.get("AGENTCHAT_CONFIG"))
    except config_mod.ConfigError as exc:
        _out(f"Config problem: {exc}")
        return 2
    return COMMANDS[args.command](args, cfg)


if __name__ == "__main__":
    sys.exit(main())
