"""Skydive: the computer-control mode inside the ChatGPT Mac app.

Skydive has no API, command line or scripting interface, so the hub cannot
talk to it the way it talks to the other agents. This adapter hands work over
the only way available: it puts the task on the clipboard, brings ChatGPT to
the front, pastes and submits it, and then waits for the user to say in the
room whether Skydive finished. If pasting is not possible the task stays on
the clipboard and the user pastes it.

The paste-and-submit step is keyboard automation of someone else's app. It
has not been tested against the real app and may need adjusting
(`new_chat_shortcut`, or `"auto_submit": false` to always paste by hand)."""

from __future__ import annotations

import os
import platform

from .. import proc
from .base import Agent, AgentError, AgentRequest, AgentResult, Cancelled

IS_MAC = platform.system() == "Darwin"


class SkydiveAgent(Agent):
    type = "skydive"
    vendor = "openai"
    acts_directly = True
    needs_human = True

    def _app_path(self) -> str | None:
        app = self.cfg.get("app") or "ChatGPT"
        for folder in ("/Applications", os.path.expanduser("~/Applications")):
            path = os.path.join(folder, f"{app}.app")
            if os.path.exists(path):
                return path
        return None

    def available(self) -> tuple[bool, str]:
        if not IS_MAC:
            return False, "Skydive needs macOS"
        if not self._app_path():
            return False, f"the {self.cfg.get('app') or 'ChatGPT'} app is not installed"
        return True, ""

    def _paste_script(self) -> str:
        app = self.cfg.get("app") or "ChatGPT"
        key = self.cfg.get("new_chat_shortcut")
        new_chat = (f'keystroke "{key}" using command down\n    delay 0.8\n    '
                    if key else "")
        return (f'tell application "{app}" to activate\n'
                'delay 1.2\n'
                'tell application "System Events"\n'
                f'    {new_chat}keystroke "v" using command down\n'
                '    delay 0.5\n'
                '    key code 36\n'
                'end tell')

    def _hand_over(self, task_text: str, ctx) -> str:
        """Give the task to the ChatGPT app. Returns a sentence saying how."""
        copied = proc.run(["pbcopy"], input=task_text, timeout=10)
        if copied.code != 0:
            raise AgentError("could not put the task on the clipboard")
        pasted = False
        if self.cfg.get("auto_submit", True):
            result = proc.run(["osascript", "-e", self._paste_script()],
                              timeout=30, cancel=ctx.cancel)
            pasted = result.code == 0
        if pasted:
            return "I pasted the task into ChatGPT and pressed Return."
        proc.run(["open", "-a", self.cfg.get("app") or "ChatGPT"], timeout=15)
        return ("I could not type into ChatGPT, so the task is on your "
                "clipboard: paste it into ChatGPT with Skydive turned on.")

    def run(self, req: AgentRequest) -> AgentResult:
        ctx = req.ctx
        if ctx.mode != "work":
            raise AgentError("Skydive only does hands-on work on screen")
        hub = ctx.hub
        task_text = req.instruction or req.prompt
        # Skydive uses the mouse and keyboard, so nothing else may while it works.
        with hub.gui_lock:
            ctx.check()
            how = self._hand_over(task_text, ctx)
            ctx.actions += 1
            hub.post(sender=self.name, kind="tool", task_id=ctx.task_id,
                     text=f"Handed to Skydive. {how}")
            status, answer = hub.request_prompt(
                kind="handoff", task_id=ctx.task_id, agent=self.name,
                title="Skydive is working on this. Tell the team when it is done.",
                detail=f"{how}\n\nTask:\n{task_text}",
                timeout=float(self.cfg.get("timeout_s") or 900), cancel=ctx.cancel)
        if ctx.cancel.is_set():
            raise Cancelled()
        if status == "approved":
            note = answer.strip() or "no details were given"
            return AgentResult("Skydive carried this out on screen and the user "
                               f"confirmed it finished. User's note: {note}",
                               {"confirmed_by_user": True})
        if status == "denied":
            raise AgentError("the user reported that Skydive did not complete it"
                             + (f": {answer}" if answer else ""), blame=False)
        raise AgentError("nobody confirmed whether Skydive finished")

    def ping(self) -> str:
        ok, reason = self.available()
        if not ok:
            raise AgentError(reason)
        return "app installed (hand-off cannot be tested automatically)"
