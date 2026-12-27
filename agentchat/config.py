"""Configuration: built-in defaults, the user's JSON file, and secrets."""

from __future__ import annotations

import copy
import json
import os
import platform
import re
import secrets
import subprocess
from pathlib import Path
from typing import Any

# Skill names the router scores agents on. Values are 0..1.
SKILLS = (
    "coding",     # writing, fixing and refactoring code in a project
    "terminal",   # shell, files, installs, git, scripting the Mac
    "gui",        # clicking through apps that have no scriptable interface
    "research",   # analysis, comparing options, working a hard question
    "writing",    # documents, emails, copy, summaries
    "realtime",   # what is happening right now: news, X, live web
    "vision",     # reading screenshots and images
    "review",     # checking another agent's work
    "planning",   # breaking a job into steps
    "quick",      # short factual answers
)

DEFAULTS: dict[str, Any] = {
    "host": "127.0.0.1",
    "port": 8765,
    "home": "~/.agentchat",
    # Folder that commands and the coding agents start in.
    "workdir": "~",
    # full | unrestricted | guarded | ask | readonly  (see policy.py)
    # full: agents act without asking; only a short list of catastrophic
    # commands (erase a disk, delete the home folder, shut down) still pause.
    "autonomy": "full",
    # Standing instructions from the user about who should get which work.
    # The planner reads these; the skill scores below encode the same thing.
    "preferences": [
        "Leave most computer control and on-screen/user-interface work to "
        "Skydive, or to Codex when Skydive is not available or a script can do it.",
    ],
    # auto | always | never: whether a planner agent splits the request first.
    "planning": "auto",
    # First available agent in this list does the planning and the final merge.
    "planner": ["claude", "chatgpt", "grok", "claude_code", "codex"],
    # auto | always | never: whether a second agent checks the work.
    "review": "auto",
    "max_review_rounds": 1,
    "limits": {
        "max_depth": 3,                 # agent -> agent -> agent nesting
        "max_agent_calls_per_task": 24,
        "max_plan_steps": 6,
        "max_parallel_steps": 3,
        "max_parallel_tasks": 2,
        "max_tool_iterations": 40,
        "step_timeout_s": 1800,
        "approval_timeout_s": 900,
        "history_messages": 30,
        "history_chars": 12000,
        "tool_output_chars": 20000,
    },
    "reliability": {
        "retries": 1,                   # extra tries on a transient failure
        "retry_backoff_s": 3,
        "breaker_failures": 3,          # consecutive failures before resting an agent
        "breaker_cooldown_s": 120,
        "max_fallbacks": 2,             # other agents tried when one fails
    },
    "policy": {
        "always_ask": [],               # extra regexes that always need approval
        "always_allow": [],             # regexes that skip the "risky" check
    },
    "agents": {
        "claude_code": {
            "type": "claude_code",
            "label": "Claude Code",
            "enabled": True,
            "command": "claude",
            "model": None,
            "strengths": "Hands-on engineering on this Mac: edits code across a "
                         "project, runs commands and tests, git, installs, scripts.",
            "skills": {"coding": 0.95, "terminal": 0.85, "review": 0.8,
                       "planning": 0.7, "research": 0.6, "writing": 0.5,
                       "quick": 0.3, "gui": 0.3},
        },
        "codex": {
            "type": "codex",
            "label": "Codex",
            "enabled": True,
            "command": "codex",
            "model": None,
            "strengths": "Controls this Mac from the terminal and by scripting "
                         "apps and browsers; implements features, fixes bugs; a "
                         "strong second opinion on code. First choice with "
                         "Skydive for computer-control work.",
            "skills": {"coding": 0.95, "terminal": 0.95, "gui": 0.8,
                       "review": 0.85, "planning": 0.6, "research": 0.55,
                       "writing": 0.4, "quick": 0.3},
        },
        "claude": {
            "type": "anthropic",
            "label": "Claude",
            "enabled": True,
            "model": "claude-opus-5-6",
            "effort": "high",
            "fallbacks": True,
            # auto: the API when it has credentials, otherwise the Claude Code
            # sign-in (your Claude subscription). Or force "api" / "login".
            "connect": "auto",
            "login_via": "claude_code",
            "strengths": "Careful reasoning, planning, long-form writing and "
                         "review. Can run commands, files and AppleScript on the Mac.",
            "skills": {"writing": 0.95, "research": 0.9, "planning": 0.95,
                       "review": 0.9, "coding": 0.7, "terminal": 0.55,
                       "vision": 0.85, "quick": 0.7, "gui": 0.2},
        },
        "chatgpt": {
            "type": "openai",
            "label": "ChatGPT",
            "enabled": True,
            "api": "responses",          # responses | chat
            "model": "gpt-6.3-astra",
            "api_key_env": "OPENAI_API_KEY",
            "base_url": None,
            # auto: the API when it has a key, otherwise the Codex sign-in
            # (your ChatGPT subscription). Or force "api" / "login".
            "connect": "auto",
            "login_via": "codex",
            "strengths": "Broad general knowledge, analysis, writing and image "
                         "understanding. Can run commands, files and AppleScript.",
            "skills": {"research": 0.9, "writing": 0.85, "planning": 0.85,
                       "vision": 0.9, "quick": 0.85, "review": 0.8,
                       "coding": 0.65, "terminal": 0.55, "gui": 0.2},
        },
        "grok": {
            "type": "openai",
            "label": "Grok",
            "enabled": True,
            "api": "chat",
            "model": "grok-4.7",
            "api_key_env": "XAI_API_KEY",
            "base_url": "https://api.x.ai/v1",
            "strengths": "Current events and what people are saying on X right "
                         "now; fast direct answers. Can run commands and files.",
            "skills": {"realtime": 0.95, "quick": 0.85, "research": 0.75,
                       "writing": 0.7, "review": 0.6, "coding": 0.55,
                       "terminal": 0.5, "planning": 0.6, "vision": 0.6},
        },
        "skydive": {
            "type": "skydive",
            "label": "Skydive",
            "enabled": True,
            "app": "ChatGPT",
            "auto_submit": True,
            "new_chat_shortcut": "n",    # pressed with Command before pasting
            "timeout_s": 900,
            "strengths": "Operates any Mac app or browser by looking at the "
                         "screen and clicking. First choice for on-screen and "
                         "user-interface work. It cannot report back by itself: "
                         "the user confirms when it is finished.",
            "skills": {"gui": 0.95},
        },
    },
}

AUTONOMY_LEVELS = ("full", "unrestricted", "guarded", "ask", "readonly")
SECRET_NAMES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY",
                "XAI_API_KEY")
KEYCHAIN_SERVICE = "agentchat"


def deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _strip_comments(text: str) -> str:
    """Allow whole-line // comments in the config file."""
    return "\n".join(line for line in text.splitlines()
                     if not line.lstrip().startswith("//"))


class ConfigError(Exception):
    pass


def home_dir(cfg: dict | None = None) -> Path:
    raw = os.environ.get("AGENTCHAT_HOME") or (cfg or DEFAULTS)["home"]
    return Path(raw).expanduser()


def load(path: str | os.PathLike | None = None) -> dict:
    """Defaults merged with the user's config file, validated."""
    cfg_path = Path(path).expanduser() if path else home_dir() / "config.json"
    user: dict = {}
    if cfg_path.exists():
        try:
            user = json.loads(_strip_comments(cfg_path.read_text()))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{cfg_path}: not valid JSON ({exc})") from exc
        if not isinstance(user, dict):
            raise ConfigError(f"{cfg_path}: top level must be an object")
    cfg = deep_merge(DEFAULTS, user)
    cfg["_path"] = str(cfg_path)
    validate(cfg)
    return cfg


def validate(cfg: dict) -> None:
    if cfg["autonomy"] not in AUTONOMY_LEVELS:
        raise ConfigError(f"autonomy must be one of {', '.join(AUTONOMY_LEVELS)}")
    for key in ("planning", "review"):
        if cfg[key] not in ("auto", "always", "never"):
            raise ConfigError(f"{key} must be auto, always or never")
    if isinstance(cfg["planner"], str):
        cfg["planner"] = [cfg["planner"]]
    for name, agent in cfg["agents"].items():
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,30}", name):
            raise ConfigError(f"agent name {name!r}: use lowercase letters, "
                              "digits and underscores")
        if "type" not in agent:
            raise ConfigError(f"agent {name}: missing \"type\"")
        if agent.get("connect", "auto") not in ("auto", "api", "login"):
            raise ConfigError(f"agent {name}: \"connect\" must be auto, api or login")
        if agent.get("login_via") not in (None, "claude_code", "codex"):
            raise ConfigError(f"agent {name}: \"login_via\" must be claude_code or codex")
        for skill, score in agent.get("skills", {}).items():
            if skill not in SKILLS:
                raise ConfigError(f"agent {name}: unknown skill {skill!r}")
            if not isinstance(score, (int, float)) or not 0 <= score <= 1:
                raise ConfigError(f"agent {name}: skill {skill} must be 0..1")
    for pattern in cfg["policy"]["always_ask"] + cfg["policy"]["always_allow"]:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ConfigError(f"policy pattern {pattern!r}: {exc}") from exc


def load_token(home: Path) -> str:
    """The shared secret the web page and the CLI send with every request."""
    home.mkdir(parents=True, exist_ok=True)
    path = home / "token"
    if path.exists():
        token = path.read_text().strip()
        if token:
            return token
    token = secrets.token_urlsafe(32)
    path.touch(mode=0o600)
    path.write_text(token)
    path.chmod(0o600)
    return token


# ---------------------------------------------------------------- secrets

def _keychain_get(name: str) -> str | None:
    if platform.system() != "Darwin":
        return None
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE,
             "-a", name, "-w"],
            capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    value = out.stdout.strip()
    return value if out.returncode == 0 and value else None


def _env_file(home: Path) -> dict[str, str]:
    path = home / "secrets.env"
    found: dict[str, str] = {}
    if not path.exists():
        return found
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        found[key.strip()] = value.strip().strip("'\"")
    return found


def secret_names(cfg: dict) -> list[str]:
    names = list(SECRET_NAMES)
    for agent in cfg["agents"].values():
        env = agent.get("api_key_env")
        if env and env not in names:
            names.append(env)
    return names


def load_secrets(cfg: dict) -> dict[str, str]:
    """Fill os.environ with API keys: environment, then Keychain, then file.

    Returns where each key that was found came from (never the value)."""
    home = home_dir(cfg)
    from_file = _env_file(home)
    sources: dict[str, str] = {}
    for name in secret_names(cfg):
        if os.environ.get(name):
            sources[name] = "environment"
            continue
        value = _keychain_get(name)
        if value:
            os.environ[name] = value
            sources[name] = "keychain"
        elif from_file.get(name):
            os.environ[name] = from_file[name]
            sources[name] = "secrets.env"
    return sources


def scrubbed_env(cfg: dict, extra: dict[str, str] | None = None) -> dict[str, str]:
    """A copy of the environment without API keys, for commands agents run.

    The coding CLIs then use their own sign-in (not API billing), and a
    command an agent runs cannot read another vendor's key."""
    hidden = set(secret_names(cfg)) | {"AGENTCHAT_TOKEN"}
    env = {k: v for k, v in os.environ.items() if k not in hidden}
    if extra:
        env.update(extra)
    return env
