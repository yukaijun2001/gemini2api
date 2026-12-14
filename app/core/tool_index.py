"""Request-local, two-stage tool selection for catalogs too large to send inline.

The first model result is either a direct answer or a schema request. Only
the second pass, with real schemas, can ever emit a client tool invocation.
No tool is run in the gateway and no definition is cached across requests.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from app.core.browser_worker_client import MAX_WORKER_PROMPT_CHARS
from app.core.gemini_client import HTTPStatusError
from app.utils.tools import build_tool_prompt, parse_tool_response, is_malformed_tool_result


@dataclass
class ToolIndex:
    definitions: dict[str, dict]
    history: str
    choice: str | None
    prefix: str
    max_chars: int = MAX_WORKER_PROMPT_CHARS

    @classmethod
    def create(cls, tools, history, choice, target, *, max_chars=MAX_WORKER_PROMPT_CHARS):
        if len(tools) < 2 or choice not in (None, "auto", "required"):
            return None
        definitions = {}
        for tool in tools:
            func = tool.get("function", tool)
            name = func.get("name")
            if not isinstance(name, str) or not name or name in definitions:
                return None  # Ambiguous names cannot safely be looked up by name.
            definitions[name] = func

        # Make the catalog unambiguous even if descriptions contain line breaks.
        direct = (
            "You must select a tool. "
            if choice == "required"
            else 'If no tool is needed, reply directly as {"status":"text","content":"..."}. '
        )
        header = (
            "Client tool index (names and brief descriptions only). "
            + direct
            + "If tools are needed, request their schemas first by returning only "
            '{"status":"tool_use","tool_calls":[{"name":"exact name","arguments":{}}]}. '
            "Do not guess arguments. No tool will run at this stage.\n"
        )
        room = max_chars - len(history)
        candidate = None
        for width in (96, 48, 16, 0):
            catalog = [[name, str(fn.get("description") or "")[:width]] for name, fn in definitions.items()]
            prefix = header + json.dumps(catalog, ensure_ascii=False, separators=(",", ":")) + "\n\nUser message: "
            if len(prefix) <= room:
                candidate = prefix
                if len(prefix) <= target:
                    break
        return cls(definitions, history, choice, candidate, max_chars) if candidate else None


class IndexedToolClient:
    """Use the normal buffered generate path (including its SSE keepalive)."""

    def __init__(self, client, index: ToolIndex):
        self.client = client
        self.index = index
        self.selected = {}
        self.expanded = None
        self.worker_account_id = None

    def _calls(self, result, allowed):
        parsed = parse_tool_response(result.get("text", ""))
        if is_malformed_tool_result(parsed):
            raise HTTPStatusError(502, "Malformed tool response; no tool was invoked")
        calls = parsed.get("tool_calls") or []
        if not calls and self.index.choice == "required":
            raise HTTPStatusError(502, "The model did not select a required tool")
        if any(not isinstance(c.get("name"), str) or c["name"] not in allowed for c in calls):
            raise HTTPStatusError(502, "The model selected an undeclared tool")
        return calls

    async def generate(self, prompt, model, conversation_id="", attachments=None, **options):
        if self.expanded is None:
            if len(prompt) > self.index.max_chars:
                raise HTTPStatusError(
                    422, f"Tool index and messages exceed the input limit ({self.index.max_chars} characters)"
                )
            first = await self.client.generate(prompt, model, "", attachments, **options)
            calls = self._calls(first, self.index.definitions)
            if not calls:
                return first
            # Ignore every argument from the discovery pass. Rebuild from the
            # original transcript, never from the model's proposed arguments.
            self.selected = {c["name"]: self.index.definitions[c["name"]] for c in calls}
            expanded = build_tool_prompt(
                self.index.history, list(self.selected.values()), self.index.choice, max_chars=self.index.max_chars
            )
            if len(expanded) > self.index.max_chars:
                raise HTTPStatusError(
                    422,
                    f"Selected schemas and messages exceed the input limit ({self.index.max_chars} characters); "
                    "simplify tool definitions or request fewer tools at once",
                )
            self.expanded = expanded
            if first.get("browser_worker"):
                self.worker_account_id = first.get("account_id")
        # Schema discovery and argument generation belong to one request.
        if self.worker_account_id and not options.get("account_id"):
            options["account_id"] = self.worker_account_id
        final = await self.client.generate(self.expanded, model, "", attachments, **options)
        self._calls(final, self.selected)
        return final
