"""Decides whether an action on the Mac runs, waits for the user, or is refused.

Every action an API agent takes through the hub's tools is given a risk:

    read      looks at things, changes nothing
    normal    ordinary work (create a file, run a build)
    risky     hard to undo or reaches outside the machine
    critical  could wreck the system or lock the user out

and the autonomy level turns the risk into a decision:

                read    normal  risky   critical
    readonly    allow   deny    deny    deny
    ask         allow   ask     ask     ask
    guarded     allow   allow   ask     ask
    full        allow   allow   allow   ask
    unrestricted allow  allow   allow   allow

Classification is pattern matching on text, so it is a seat belt, not a
sandbox: it catches the obvious dangerous command, not a determined one.
"""

from __future__ import annotations

import os
import re
import shlex

RISKS = ("read", "normal", "risky", "critical")

_DECISIONS = {
    "readonly": {"read": "allow", "normal": "deny", "risky": "deny", "critical": "deny"},
    "ask":      {"read": "allow", "normal": "ask", "risky": "ask", "critical": "ask"},
    "guarded":  {"read": "allow", "normal": "allow", "risky": "ask", "critical": "ask"},
    "full":     {"read": "allow", "normal": "allow", "risky": "allow", "critical": "ask"},
    "unrestricted": {"read": "allow", "normal": "allow", "risky": "allow",
                     "critical": "allow"},
}


def decide(autonomy: str, risk: str) -> str:
    """allow | ask | deny"""
    return _DECISIONS[autonomy][risk]


# ------------------------------------------------------------------ shell

_HOME_TARGET = r"(?:/|~|\$HOME|\$\{HOME\}|/Users(?:/[^/\s]+)?|/System|/Library|/Applications|/usr|/bin|/sbin|/etc|/var|/private|/Volumes(?:/[^/\s]+)?)"

CRITICAL_SHELL = [
    (rf"\brm\s+(?:-[a-zA-Z]+\s+|--[a-z-]+\s+)*['\"]?{_HOME_TARGET}/?\*?['\"]?(?:\s|;|&|\||$)",
     "deletes a whole top-level folder"),
    (r"\brm\s+.*--no-preserve-root", "deletes the root filesystem"),
    (r"\bdiskutil\s+(?:erase\w*|partitionDisk|zeroDisk|secureErase|reformat|apfs\s+delete\w*)",
     "erases or repartitions a disk"),
    (r"\b(?:mkfs|newfs)\w*\b", "formats a disk"),
    (r"\bdd\b[^|;&]*\bof=/dev/", "writes raw data to a disk device"),
    (r">\s*/dev/(?:r?disk|sd)", "writes raw data to a disk device"),
    (r"\bcsrutil\b", "changes System Integrity Protection"),
    (r"\bnvram\b", "changes firmware settings"),
    (r"\bspctl\s+--(?:master-disable|global-disable)", "turns off Gatekeeper"),
    (r"\b(?:shutdown|reboot|halt)\b", "shuts down or restarts the Mac"),
    (r":\s*\(\s*\)\s*\{[^}]*:\s*\|\s*:", "fork bomb"),
    (r"\bsecurity\s+(?:delete-keychain|dump-keychain|delete-generic-password|delete-internet-password)",
     "deletes or dumps Keychain items"),
    (r"\bfdesetup\b", "changes FileVault disk encryption"),
    (r"\btccutil\s+reset", "resets privacy permissions"),
    (r"\bsudo\s+(?:-\S+\s+)*rm\b", "deletes files as administrator"),
    (r"\bchmod\s+(?:-\S+\s+)*[0-7]*\s+/(?:\s|$)", "changes permissions on the root folder"),
    (r"\b(?:dscl|sysadminctl)\b.*(?:-delete|-deleteUser|-passwd|-resetPasswordFor)",
     "deletes a user account or changes a password"),
]

RISKY_SHELL = [
    (r"\bsudo\b", "runs as administrator"),
    (r"\b(?:rm|rmdir|unlink|srm|trash)\b", "deletes files"),
    (r"\bfind\b.*\s-(?:delete|exec)\b", "deletes or runs a command on many files"),
    (r"\b(?:kill|killall|pkill)\b", "stops running programs"),
    (r"\b(?:chown|chgrp)\b|\bchmod\s+(?:-\S*R|.*\s-R)", "changes ownership or permissions"),
    (r"\blaunchctl\s+(?:load|unload|bootstrap|bootout|enable|disable|remove|kickstart)",
     "changes background services"),
    (r"\bdefaults\s+(?:write|delete|import)", "changes app or system preferences"),
    (r"\b(?:networksetup|scutil)\s+-?set|\bpmset\s+(?!-g)|\bsystemsetup\s+-set",
     "changes system settings"),
    (r"\bsoftwareupdate\s+(?:-i|--install)", "installs system updates"),
    (r"\bbrew\s+(?:uninstall|remove|rm|upgrade|cleanup|services)|\bnpm\s+(?:un|uninstall|rm)\b.*\s-g|\bpip3?\s+uninstall",
     "removes or upgrades installed software"),
    (r"\b(?:curl|wget)\b[^|;&]*\|\s*(?:sudo\s+)?(?:ba|z|k)?sh\b|\b(?:ba|z)?sh\s+<\(\s*(?:curl|wget)",
     "downloads a script and runs it"),
    (r"\bgit\s+push\b|\bgit\s+reset\s+--hard|\bgit\s+clean\s+-\S*f|\bgit\s+branch\s+-D|\bgit\s+checkout\s+(?:--\s+)?\.",
     "publishes or discards git work"),
    (r"\b(?:ssh|scp|sftp|rsync)\b.*\S+@\S+|\bssh\s+\S", "connects to another machine"),
    (r"\b(?:crontab\s+(?!-l)|at\s+\d)", "schedules commands to run later"),
    (r"\bosascript\b", "runs AppleScript from the shell"),
    (r"\bsecurity\s+(?:add|set|import|unlock|find-generic-password|find-internet-password)\b",
     "reads or changes Keychain items"),
    (r"\bdiskutil\s+(?:unmount|eject|mount|rename|repair)", "changes mounted disks"),
    (r"\b(?:passwd|dscl|sysadminctl)\b", "changes user accounts"),
    (r"\b(?:mail|sendmail|msmtp)\b\s+\S", "sends email"),
    (r"\bmv\b[^|;&]*\s/(?:System|Library|usr|bin|sbin|etc|Applications)(?:/|\s|$)",
     "moves files in system folders"),
    (r"(?:>|\btee\b)[^|;&]*(?:/etc/|/Library/|\.ssh/|\.zshrc|\.zprofile|\.bash_profile|\.bashrc|\.zshenv|LaunchAgents|LaunchDaemons)",
     "writes to a system or login file"),
    (r"\b(?:npm|pnpm|yarn)\s+publish\b|\bgh\s+(?:pr\s+merge|release\s+create|repo\s+delete)|\bvercel\b.*--prod|\bterraform\s+(?:apply|destroy)|\bkubectl\s+(?:delete|apply)",
     "publishes or changes something outside this Mac"),
]

# Commands that only look. The first word of every piped/chained segment has
# to be one of these for the whole line to count as read-only.
READ_COMMANDS = {
    "ls", "ll", "cat", "bat", "head", "tail", "less", "more", "pwd", "echo",
    "printf", "whoami", "id", "date", "cal", "df", "du", "ps", "uname",
    "sw_vers", "which", "whereis", "type", "wc", "grep", "egrep", "fgrep",
    "rg", "ag", "find", "fd", "file", "stat", "mdfind", "mdls",
    "system_profiler", "uptime", "hostname", "sort", "uniq", "cut", "tr",
    "tree", "basename", "dirname", "realpath", "readlink", "ioreg", "lsof",
    "netstat", "ifconfig", "ping", "dig", "nslookup", "host", "top", "vm_stat",
    "diff", "cmp", "md5", "shasum", "jq", "column", "nl", "test", "true",
    "pgrep", "lsappinfo", "mdutil", "xcode-select", "true", "seq",
}
READ_SUBCOMMANDS = {
    "git": {"status", "log", "diff", "show", "branch", "remote", "tag",
            "rev-parse", "describe", "blame", "ls-files", "shortlog", "stash"},
    "brew": {"list", "info", "search", "outdated", "doctor", "config", "leaves",
             "deps", "--version", "--prefix"},
    "defaults": {"read", "domains", "find", "read-type", "export"},
    "diskutil": {"list", "info", "apfs"},
    "pmset": {"-g"},
    "launchctl": {"list", "print"},
    "npm": {"ls", "list", "view", "outdated", "--version", "-v", "root", "config"},
    "pip": {"list", "show", "freeze", "--version"},
    "pip3": {"list", "show", "freeze", "--version"},
    "docker": {"ps", "images", "version", "info", "logs"},
    "networksetup": {"-listallhardwareports", "-getinfo", "-listallnetworkservices",
                     "-getairportnetwork", "-getdnsservers"},
    "sed": {"-n"},
    "open": set(),          # never read-only
    "python": {"--version", "-V"},
    "python3": {"--version", "-V"},
    "node": {"--version", "-v"},
}
_WRITE_HINTS = re.compile(r">|`|\$\(|<\(|\btee\b|\bxargs\b|\s-(?:delete|exec|execdir|ok)\b")


def _first_word(segment: str) -> tuple[str, list[str]]:
    try:
        words = shlex.split(segment, posix=True)
    except ValueError:
        return "", []
    while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0]):
        words = words[1:]
    if not words:
        return "", []
    return os.path.basename(words[0]), words[1:]


def is_read_only(command: str) -> bool:
    if not command.strip() or _WRITE_HINTS.search(command):
        return False
    if "diskutil apfs" in command and "list" not in command:
        return False
    for segment in re.split(r"\|\||&&|[|;&\n]", command):
        if not segment.strip():
            continue
        word, rest = _first_word(segment)
        if word in READ_COMMANDS:
            continue
        allowed = READ_SUBCOMMANDS.get(word)
        if allowed and rest and rest[0] in allowed:
            if word == "git" and rest[0] in ("branch", "tag", "remote", "stash"):
                # Listing is fine; other forms change the repository.
                extra = [a for a in rest[1:] if not a.startswith("-")]
                if rest[0] == "stash":
                    if not extra or extra[0] not in ("list", "show"):
                        return False
                elif rest[0] == "remote":
                    if extra and extra[0] not in ("show", "get-url"):
                        return False
                elif extra or any(a in ("-d", "-D", "-m", "-M", "--delete")
                                  for a in rest[1:]):
                    return False
            continue
        return False
    return True


def _match(patterns: list, text: str) -> str | None:
    for pattern, reason in patterns:
        if re.search(pattern, text, re.IGNORECASE | re.DOTALL):
            return reason
    return None


def classify_shell(command: str, extra_ask: list[str] | None = None,
                   extra_allow: list[str] | None = None) -> tuple[str, str]:
    """(risk, reason) for a shell command line."""
    reason = _match(CRITICAL_SHELL, command)
    if reason:
        return "critical", reason
    for pattern in extra_ask or []:
        if re.search(pattern, command):
            return "risky", "matches one of your always-ask rules"
    for pattern in extra_allow or []:
        if re.search(pattern, command):
            return "normal", "matches one of your always-allow rules"
    reason = _match(RISKY_SHELL, command)
    if reason:
        return "risky", reason
    if is_read_only(command):
        return "read", "read-only"
    return "normal", ""


# ------------------------------------------------------------- AppleScript

CRITICAL_SCRIPT = [
    (r"\b(?:shut\s*down|restart|log\s*out)\b", "shuts down, restarts or logs out"),
    (r"\berase\b", "erases something"),
]
RISKY_SCRIPT = [
    (r"\bdelete\b|\bempty\s+(?:the\s+)?trash\b|\bto\s+(?:the\s+)?trash\b|\bmove\b.*\btrash\b",
     "deletes something"),
    (r"\bsend\b", "sends a message or email"),
    (r"\bkeystroke\b|\bkey\s+code\b|\bclick\b", "types or clicks in whatever app is in front"),
    (r"\bquit\b", "quits an app"),
    (r"\bset\s+volume\b|\bSystem\s+(?:Preferences|Settings)\b", "changes system settings"),
    (r"\b(?:purchase|buy|pay|checkout|order)\b", "may spend money"),
    (r"\bpassword\b|\bkeychain\b", "touches passwords"),
]


def classify_script(script: str, extra_ask: list[str] | None = None,
                    extra_allow: list[str] | None = None) -> tuple[str, str]:
    reason = _match(CRITICAL_SCRIPT, script)
    if reason:
        return "critical", reason
    shell_parts = re.findall(r"do\s+shell\s+script\s+\"((?:[^\"\\]|\\.)*)\"", script,
                             re.IGNORECASE)
    worst, worst_reason = "normal", ""
    for part in shell_parts:
        risk, why = classify_shell(part.replace('\\"', '"'), extra_ask, extra_allow)
        if RISKS.index(risk) > RISKS.index(worst):
            worst, worst_reason = risk, why
    if worst == "critical":
        return worst, worst_reason
    for pattern in extra_ask or []:
        if re.search(pattern, script):
            return "risky", "matches one of your always-ask rules"
    reason = _match(RISKY_SCRIPT, script)
    if reason:
        return "risky", reason
    if worst == "risky":
        return worst, worst_reason
    return "normal", ""


# ------------------------------------------------------------------ files

_SYSTEM_DIRS = ("/System", "/Library", "/usr", "/bin", "/sbin", "/etc", "/private",
                "/var", "/Applications", "/opt", "/dev")
_SENSITIVE_HOME = (".ssh", ".gnupg", ".aws", ".config/anthropic", ".claude",
                   ".codex", ".agentchat", ".zshrc", ".zprofile", ".zshenv",
                   ".bash_profile", ".bashrc", ".profile", ".gitconfig", ".netrc",
                   "Library/LaunchAgents", "Library/Keychains", "Library/Preferences")


def _under(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent.rstrip("/") + "/")


def classify_write(path: str) -> tuple[str, str]:
    real = os.path.realpath(os.path.expanduser(path))
    home = os.path.realpath(os.path.expanduser("~"))
    for rel in _SENSITIVE_HOME:
        if _under(real, os.path.join(home, rel)):
            return "risky", "writes to a login, credentials or settings file"
    if _under(real, home) or _under(real, "/tmp") or _under(real, "/private/tmp") \
            or _under(real, os.path.realpath("/tmp")):
        return "normal", ""
    for folder in _SYSTEM_DIRS:
        if _under(real, folder):
            return "critical" if folder in ("/System", "/usr", "/bin", "/sbin", "/dev") \
                else "risky", "writes to a system folder"
    return "normal", ""


def classify_read(path: str) -> tuple[str, str]:
    """Reading is 'read' except for credential stores, which need a yes."""
    real = os.path.realpath(os.path.expanduser(path))
    home = os.path.realpath(os.path.expanduser("~"))
    for rel in (".ssh", ".gnupg", ".aws", ".netrc", ".config/anthropic",
                ".agentchat/secrets.env", ".agentchat/token", "Library/Keychains"):
        if _under(real, os.path.join(home, rel)):
            return "risky", "reads stored credentials"
    return "read", ""
