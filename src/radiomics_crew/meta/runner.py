"""The only place where the pipeline talks to a language model.

One judgement is one single-task crew: a role from ``config/meta/agents.yaml``, a task from
``config/meta/tasks.yaml``, and a pydantic model the answer must satisfy. Tests replace this class
with a scripted one, so every other module runs without a model.
"""

from __future__ import annotations

import re
from typing import Literal, Protocol, TypeVar, get_args, get_origin

from pydantic import BaseModel

from ..parsing import parse_as
from ..settings import settings

T = TypeVar("T", bound=BaseModel)


class Runner(Protocol):
    def run(self, task: str, model: type[T], inputs: dict[str, str], agent: str | None = None) -> T: ...


def deep_shape(model: type[BaseModel], indent: int = 0) -> str:
    """The expected JSON as text, nested models included."""
    pad = "  " * (indent + 1)
    lines = []
    for name, field in model.model_fields.items():
        note = f"  // {field.description}" if field.description else ""
        lines.append(f'{pad}"{name}": {_shape(field.annotation, indent + 1)},{note}')
    return "{\n" + "\n".join(lines) + "\n" + "  " * indent + "}"


def _shape(tp, indent: int) -> str:
    origin, args = get_origin(tp), get_args(tp)
    if origin is Literal:
        return " | ".join(f'"{a}"' for a in args)
    if origin is list:
        return f"[{_shape(args[0], indent)}, ...]"
    if origin is dict:
        return '{"name": ' + _shape(args[1], indent) + ", ...}"
    if args and type(None) in args:
        return " or ".join(_shape(a, indent) for a in args if a is not type(None)) + " or null"
    if isinstance(tp, type) and issubclass(tp, BaseModel):
        return deep_shape(tp, indent)
    return {str: '"text"', int: "integer", float: "number", bool: "true | false"}.get(tp, "value")


def fill(template: str, inputs: dict[str, str]) -> str:
    """Substitute placeholders in one pass, so braces inside a paper are never read as placeholders."""

    def value(m: re.Match) -> str:
        if m.group(1) not in inputs:
            raise KeyError(f"task placeholder {{{m.group(1)}}} has no value")
        return str(inputs[m.group(1)])

    return re.sub(r"\{(\w+)\}", value, template)


class CrewRunner:
    """Runs each judgement as a crewAI crew, with one correction round if the answer is malformed."""

    def __init__(self, verbose: bool = False):
        from ..crews.base import load_yaml

        self.agents = load_yaml(str(settings.config_dir / "meta" / "agents.yaml"))
        self.tasks = load_yaml(str(settings.config_dir / "meta" / "tasks.yaml"))
        self.verbose = verbose
        self.calls = 0

    def _llm(self, key: str):
        from ..crews.base import build_llm

        return build_llm(key)

    def _kickoff(self, agent_name: str, description: str, expected: str) -> str:
        from crewai import Agent, Crew, Process, Task

        spec = self.agents[agent_name]
        agent = Agent(
            role=spec["role"].strip(),
            goal=spec["goal"].strip(),
            backstory=spec["backstory"].strip(),
            llm=self._llm(spec.get("llm_key", "worker")),
            allow_delegation=False,
            verbose=self.verbose,
            max_iter=3,
        )
        task = Task(description=description, expected_output=expected, agent=agent)
        crew = Crew(
            agents=[agent], tasks=[task], process=Process.sequential, memory=False, verbose=self.verbose
        )
        self.calls += 1
        return crew.kickoff().raw

    def run(self, task: str, model: type[T], inputs: dict[str, str], agent: str | None = None) -> T:
        spec = self.tasks[task]
        # A paper may contain a closing tag; neutralise it so that it cannot end the quoted block
        safe = {k: re.sub(r"</?\s*source\s*>", "[source]", str(v), flags=re.I) for k, v in inputs.items()}
        description = fill(spec["description"], safe)
        expected = (
            spec["expected_output"].strip()
            + "\nReturn only one JSON object with this shape and nothing around it:\n"
            + deep_shape(model)
        )
        name = agent or spec["agent"]
        raw = self._kickoff(name, description, expected)
        try:
            return parse_as(model, raw)
        except ValueError as exc:
            retry = f"{description}\n\nYour previous answer could not be read: {str(exc)[:600]}\nReturn valid JSON."
            return parse_as(model, self._kickoff(name, retry, expected))
