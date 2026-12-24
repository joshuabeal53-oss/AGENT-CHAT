"""Chooses which agent does what.

Two layers. A fast keyword scorer always works and is the safety net. When
planning is on, a planner agent reads the request and writes a small plan
(who does which step, what can run side by side, who reviews); the plan is
validated here and anything odd falls back to the scorer."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from .agents.base import AgentError, Cancelled

KEYWORDS: dict[str, str] = {
    "coding": r"\b(?:code|coding|bug|debug|function|refactor|repo(?:sitory)?|pull request|"
              r"compile|unit tests?|tests? (?:pass|fail)|python|javascript|typescript|swift|"
              r"react|node|api|endpoint|implement|feature|commit|merge|branch|stack ?trace|"
              r"exception|html|css|database|sql|deploy|build (?:error|fail)|lint|script)\b",
    "terminal": r"\b(?:terminal|shell|command(?: line)?|install|uninstall|brew|homebrew|"
                r"files?|folders?|director(?:y|ies)|rename|move|copy|disk|storage|process(?:es)?|"
                r"zip|unzip|download|back ?up|cron|launchd|ssh|permissions?|organi[sz]e|"
                r"clean ?up|on my mac|mac studio|git|npm|pip|path|env(?:ironment)? var)\b",
    "gui": r"\b(?:click|open (?:the |my )?\w+|window|screen|browser|tabs?|safari|chrome|"
           r"firefox|arc|system settings|preferences|menu|button|drag|scroll|type into|"
           r"fill (?:out|in)|log ?in|sign ?in|navigate|user interface|ui|website|web ?page|"
           r"finder|dock|desktop|app store|photoshop|figma|keynote|numbers|pages|excel|"
           r"powerpoint|slack|zoom|spotify|in the app|on screen|computer control)\b",
    "research": r"\b(?:research|compare|comparison|analy[sz]e|analysis|why|explain|evaluate|"
                r"pros and cons|strategy|investigate|options|should i|trade-?offs?|"
                r"recommend|best way|how (?:do|does|should|would)|figure out)\b",
    "writing": r"\b(?:write|draft|email|blog|post|copy|summari[sz]e|summary|rewrite|"
               r"proofread|letter|proposal|essay|article|caption|headline|script for|"
               r"reply to|message to|tone|edit this)\b",
    "realtime": r"\b(?:latest|today|tonight|news|trending|right now|currently|this week|"
                r"twitter|tweets?|on x|x\.com|stock price|score|weather|breaking|"
                r"what'?s happening|just (?:announced|released)|live)\b",
    "vision": r"\b(?:screenshot|image|picture|photo|look at|on my screen|diagram|"
              r"what do you see|logo|mockup)\b",
    "review": r"\b(?:review|check|verify|audit|double.?check|second opinion|proof|"
              r"validate|sanity.?check|critique)\b",
    "planning": r"\b(?:plan|roadmap|break (?:it |this )?down|steps|outline|schedule|"
                r"milestones|prioriti[sz]e|timeline)\b",
}
_SEQUENCE = re.compile(r"\bthen\b|\bafter that\b|\bfinally\b|\bfirst\b|;|\n|\b\d\.\s", re.I)
_MENTION = re.compile(r"(?<![\w@.])@([A-Za-z][A-Za-z0-9_]*(?:-[A-Za-z0-9_]+)*)")
EVERYONE = {"all", "everyone", "team", "everybody"}


@dataclass
class Step:
    id: str
    agent: str
    task: str
    needs: list[str] = field(default_factory=list)
    optional: bool = False       # a failure here does not fail the task
    fallback: bool = True        # may be handed to another agent on failure


@dataclass
class Plan:
    steps: list[Step]
    source: str                  # direct | scorer | planner | roundtable
    summary: str = ""
    review: bool | None = None   # None: decide from what actually happened
    reviewer: str | None = None
    planner: str | None = None

    def to_dict(self) -> dict:
        return {"source": self.source, "summary": self.summary,
                "review": self.review, "reviewer": self.reviewer,
                "steps": [vars(s) for s in self.steps]}


class Router:
    def __init__(self, hub: Any):
        self.hub = hub

    # ------------------------------------------------------------ names
    def resolve_name(self, raw: str) -> str | None:
        """Accept "codex", "Codex", "claude-code", "ClaudeCode", an alias."""
        key = re.sub(r"[^a-z0-9]", "", raw.lower())
        if not key:
            return None
        for name, agent in self.hub.agents.items():
            candidates = [name, agent.label] + list(agent.cfg.get("aliases") or [])
            if key in {re.sub(r"[^a-z0-9]", "", c.lower()) for c in candidates}:
                return name
        return None

    def parse_mentions(self, text: str) -> tuple[list[str], bool, str]:
        """(agents named with @, whether @all was used, text without the tags)"""
        names: list[str] = []
        everyone = False
        spans: list[tuple[int, int]] = []
        for match in _MENTION.finditer(text):
            word = match.group(1)
            if word.lower() in EVERYONE:
                everyone = True
                spans.append(match.span())
                continue
            name = self.resolve_name(word)
            if name:
                if name not in names:
                    names.append(name)
                spans.append(match.span())
        cleaned = text
        for start, end in reversed(spans):
            cleaned = cleaned[:start] + cleaned[end:]
        cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip(" ,:\n")
        return names, everyone, cleaned or text

    # ---------------------------------------------------------- scoring
    @staticmethod
    def skill_weights(text: str) -> dict[str, float]:
        weights: dict[str, float] = {}
        for skill, pattern in KEYWORDS.items():
            hits = len(re.findall(pattern, text, re.IGNORECASE))
            if hits:
                weights[skill] = min(1.0, 0.6 + 0.2 * (hits - 1))
        words = len(text.split())
        if words <= 14 and text.strip().endswith("?"):
            weights["quick"] = max(weights.get("quick", 0), 0.7)
        if not weights:
            weights = {"research": 0.5, "quick": 0.5, "writing": 0.3}
        return weights

    def usable(self, name: str) -> bool:
        agent = self.hub.agents.get(name)
        if agent is None:
            return False
        return agent.available()[0] and self.hub.breakers[name].allow(peek=True)

    def rank(self, weights: dict[str, float], exclude: tuple | list = (),
             mode: str = "work") -> list[tuple[str, float]]:
        total = sum(weights.values()) or 1.0
        top_skill = max(weights, key=weights.get)
        ranked = []
        for name, agent in self.hub.agents.items():
            if name in exclude or not self.usable(name):
                continue
            if agent.needs_human and (mode != "work" or top_skill != "gui"):
                # An agent that needs the user to watch it only gets work that
                # is mainly its speciality.
                continue
            score = sum(w * agent.skills.get(s, 0.0) for s, w in weights.items()) / total
            ranked.append((name, round(score, 4)))
        ranked.sort(key=lambda pair: -pair[1])      # stable: config order breaks ties
        return ranked

    def best(self, text: str, exclude: tuple | list = (), mode: str = "work") -> str | None:
        ranked = self.rank(self.skill_weights(text), exclude, mode)
        return ranked[0][0] if ranked else None

    def alternatives(self, weights: dict[str, float], exclude: list[str],
                     mode: str = "work") -> list[str]:
        return [name for name, score in self.rank(weights, exclude, mode) if score >= 0.25]

    def reviewer_for(self, used: list[str], lead: str | None = None) -> str | None:
        lead_vendor = getattr(self.hub.agents.get(lead), "vendor", None) if lead else None
        best_name, best_score = None, 0.0
        for name, agent in self.hub.agents.items():
            if name in used or agent.needs_human or not self.usable(name):
                continue
            score = agent.skills.get("review", 0.0)
            if not score:
                continue
            if lead_vendor and getattr(agent, "vendor", None) != lead_vendor:
                score += 0.15            # a different vendor catches different mistakes
            if score > best_score:
                best_name, best_score = name, score
        return best_name

    def planner_agent(self) -> str | None:
        for name in self.hub.cfg["planner"]:
            agent = self.hub.agents.get(name)
            if agent and not agent.needs_human and self.usable(name):
                return name
        return None

    # ------------------------------------------------------------ plans
    def scorer_plan(self, text: str) -> Plan:
        name = self.best(text)
        if name is None:
            raise AgentError("no agent is available: run `agentchat doctor` to "
                             "see what each one needs")
        return Plan([Step("s1", name, text)], source="scorer",
                    summary=f"{self.hub.label(name)} is the best fit")

    def plan(self, text: str, task_id: str) -> Plan:
        names, everyone, cleaned = self.parse_mentions(text)
        if everyone:
            return self._roundtable(cleaned)
        if names:
            steps = [Step(f"s{i + 1}", name, cleaned, fallback=False,
                          optional=len(names) > 1)
                     for i, name in enumerate(names)]
            who = " and ".join(self.hub.label(n) for n in names)
            return Plan(steps, source="direct", summary=f"You asked {who} directly")
        mode = self.hub.cfg["planning"]
        simple = len(cleaned.split()) <= 12 and not _SEQUENCE.search(cleaned)
        if mode == "never" or (mode == "auto" and simple):
            return self.scorer_plan(cleaned)
        planner = self.planner_agent()
        if planner is None:
            return self.scorer_plan(cleaned)
        try:
            return self._planner_plan(planner, cleaned, task_id)
        except Cancelled:
            raise
        except (AgentError, ValueError) as exc:
            self.hub.post(sender="coordinator", kind="system", task_id=task_id,
                          text=f"Planning by {self.hub.label(planner)} did not "
                               f"work ({exc}); choosing by strengths instead.")
            return self.scorer_plan(cleaned)

    def _roundtable(self, text: str) -> Plan:
        names = [n for n, a in self.hub.agents.items()
                 if not a.needs_human and self.usable(n)]
        if not names:
            raise AgentError("no agent is available for a round table")
        steps = [Step(f"s{i + 1}", name, text, optional=True, fallback=False)
                 for i, name in enumerate(names)]
        return Plan(steps, source="roundtable", review=False,
                    summary="Everyone answers, then the answers are merged")

    def planner_prompt(self, text: str) -> str:
        hub = self.hub
        lines = []
        for name, agent in hub.agents.items():
            if not self.usable(name):
                continue
            extra = " (needs the user to confirm when it finishes)" if agent.needs_human else ""
            lines.append(f"- {name}: {agent.label}{extra}. {agent.strengths}")
        prefs = "\n".join(f"- {p}" for p in hub.cfg.get("preferences") or []) or "- none"
        limit = hub.cfg["limits"]["max_plan_steps"]
        return f"""You are coordinating a team of AI agents that work for one person on their Mac. Decide who does what for the request below. You are only planning: do not do the work.

Team (these are the agents available right now):
{chr(10).join(lines)}

The user's standing preferences:
{prefs}

How to plan:
- Use one step when one agent can simply do it. Split only when parts need different strengths or can usefully run side by side. At most {limit} steps.
- Give each step to the agent whose strengths fit it best, following the user's preferences.
- Each step's "task" has to stand alone. The agent doing it sees the user's request and the results of the steps listed in its "needs", and nothing else.
- Steps with empty "needs" start at the same time. Only do that for work that cannot collide: never two agents changing the same files or both using the screen.
- Set "review" to true when the work changes things on the Mac, produces code, or a mistake would be costly; false for simple questions and conversation. For "reviewer" pick an agent that does none of the steps, ideally from a different company than the one doing the main work.

Reply with only a JSON object in exactly this form, no other text:
{{"summary": "one line on the approach", "steps": [{{"id": "s1", "agent": "<name>", "task": "<what to do>", "needs": []}}], "review": true, "reviewer": "<name or null>"}}

{hub.history_block()}## The request
{text}"""

    def _planner_plan(self, planner: str, text: str, task_id: str) -> Plan:
        result = self.hub.call_agent(planner, instruction=self.planner_prompt(text),
                                     task_id=task_id, mode="plan", fallback=False,
                                     raw_prompt=True, quiet=True)
        plan = self.parse_plan(result.text, text)
        plan.planner = planner
        return plan

    def parse_plan(self, raw: str, request: str) -> Plan:
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("the planner did not return JSON")
        try:
            data = json.loads(raw[start:end + 1])
        except json.JSONDecodeError as exc:
            raise ValueError(f"the planner's JSON was invalid: {exc}") from exc
        raw_steps = data.get("steps") if isinstance(data, dict) else None
        if not isinstance(raw_steps, list) or not raw_steps:
            raise ValueError("the plan has no steps")
        limit = self.hub.cfg["limits"]["max_plan_steps"]
        if len(raw_steps) > limit:
            raise ValueError(f"the plan has more than {limit} steps")
        steps: list[Step] = []
        seen: set[str] = set()
        for index, item in enumerate(raw_steps):
            if not isinstance(item, dict):
                raise ValueError("a plan step is not an object")
            step_id = str(item.get("id") or f"s{index + 1}")
            task = str(item.get("task") or "").strip()
            if not task or step_id in seen:
                raise ValueError("a plan step has no task or repeats an id")
            name = self.resolve_name(str(item.get("agent") or ""))
            if name is None or not self.usable(name):
                # The planner named someone unknown or unavailable: re-pick.
                name = self.best(task)
                if name is None:
                    raise ValueError("no agent is available for a step")
            needs = [str(n) for n in (item.get("needs") or [])]
            if any(n not in seen for n in needs):
                raise ValueError("a step needs a step that does not come before it")
            steps.append(Step(step_id, name, task, needs))
            seen.add(step_id)
        used = [s.agent for s in steps]
        reviewer = self.resolve_name(str(data.get("reviewer") or ""))
        if reviewer in used or (reviewer and not self.usable(reviewer)):
            reviewer = None
        review = data.get("review")
        return Plan(steps, source="planner", summary=str(data.get("summary") or ""),
                    review=review if isinstance(review, bool) else None,
                    reviewer=reviewer)
