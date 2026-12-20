"""An OpenAI Agents SDK agent as an xpander container agent: POST /invocations and GET /ping on port 8080.

Models go through xpander: the platform sets OPENAI_BASE_URL and OPENAI_API_KEY for each turn, so the image holds no
key. A conversation keeps its history in /data (one SQLite session per xpander session id).

What the owner sets on the agent in xpander reaches the run (backend/docs/CONTAINER_AGENTS.md, "Instructions and tools"):
- Instructions: the request's `instructions` (AG-UI: the context item "xpander agent instructions") are the agent's
  system prompt. Without them the INSTRUCTIONS env (or the default below) is used.
- Tools and connectors: when the agent has any, the turn's env holds XPANDER_MCP_URL, an MCP (streamable HTTP) endpoint
  for this turn only. The run lists and calls those tools through it; xpander checks approvals, bills the call and shows
  its tool card in the chat.

It answers both request protocols (backend/docs/CONTAINER_AGENTS.md, "Protocol settings"):
- `http` (the `/invocations` JSON body): one JSON answer, `{"output": ...}`.
- `agui` (an AG-UI `RunAgentInput`): an AG-UI event stream. The run's tool calls, text and a small state object
  stream as the model produces them, between RUN_STARTED and RUN_FINISHED; a failure is a RUN_ERROR.

It reads a message's attachments (`files`: their URLs, in the body or in `forwardedProps`), so the Dockerfile declares
the `files` capability (LABEL ai.xpander.capabilities): a text file's content goes to the model, any other file by name.
"""
import asyncio
import json
import os
import platform
import time
import uuid
from pathlib import Path
from urllib.parse import unquote

import contextlib

import httpx
from agents import Agent, AgentsException, Runner, SQLiteSession, function_tool
from agents.mcp import MCPServerStreamableHttp
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from openai import OpenAIError

DATA = Path(os.environ.get("HOME") or "/data")
FILE_MAX_BYTES = int(os.environ.get("FILE_MAX_BYTES", str(256 * 1024)))
MAX_FILES = 10
TEXT_TYPES = ("text/", "application/json", "application/xml", "application/x-yaml", "application/yaml")


@function_tool
def runtime_facts() -> str:
    """The Python version and machine this agent runs on."""
    return f"python {platform.python_version()} on {platform.machine()}"


DEFAULT_INSTRUCTIONS = os.environ.get("INSTRUCTIONS", "You are a helpful agent. Answer briefly. When asked about the runtime, call runtime_facts.")
# the AG-UI context item xpander puts the owner's instructions in
INSTRUCTIONS_CONTEXT = "xpander agent instructions"
# a tool that needs a person's approval holds its call while they answer (xpander answers within 240 s)
TOOL_CALL_TIMEOUT_S = float(os.environ.get("XPANDER_TOOL_TIMEOUT_S", "270"))


agent = Agent(
    name="sample",
    instructions=DEFAULT_INSTRUCTIONS,
    model=os.environ.get("MODEL", "gpt-5.4-mini"),
    tools=[runtime_facts],
)


def build_agent(instructions: str = "", mcp_servers=()) -> Agent:
    """This turn's agent: the owner's instructions when xpander sent any, and the turn's xpander tools."""
    return agent.clone(instructions=instructions or DEFAULT_INSTRUCTIONS, mcp_servers=list(mcp_servers))


@contextlib.asynccontextmanager
async def xpander_tools():
    """The agent's xpander tools and connectors for this turn: [] when the turn has none (no XPANDER_MCP_URL)."""
    url = os.environ.get("XPANDER_MCP_URL")
    if not url:
        yield []
        return
    server = MCPServerStreamableHttp(
        params={"url": url, "timeout": 30, "sse_read_timeout": TOOL_CALL_TIMEOUT_S},
        name="xpander", cache_tools_list=True, client_session_timeout_seconds=TOOL_CALL_TIMEOUT_S,
    )
    try:
        await server.connect()
    except Exception as exc:
        # the turn still answers, without its xpander tools
        print(f"xpander tools unavailable this turn: {type(exc).__name__}", flush=True)
        yield []
        return
    try:
        yield [server]
    finally:
        try:
            await server.cleanup()
        except Exception as exc:
            print(f"xpander tools did not close cleanly: {type(exc).__name__}", flush=True)


def instructions_of(body: dict) -> str:
    """The owner's instructions: the /invocations `instructions`, or the AG-UI context item (then forwardedProps)."""
    if isinstance(body.get("instructions"), str):
        return body["instructions"]
    for item in body.get("context") or []:
        if isinstance(item, dict) and item.get("description") == INSTRUCTIONS_CONTEXT and isinstance(item.get("value"), str):
            return item["value"]
    forwarded = body.get("forwardedProps") or {}
    return forwarded.get("instructions") or "" if isinstance(forwarded, dict) else ""

app = FastAPI()


def _session(request: Request, fallback):
    session_id = request.headers.get("x-xpander-session-id") or fallback
    return SQLiteSession(session_id, str(DATA / "sessions.db")) if session_id else None


def _is_run_agent_input(body) -> bool:
    return isinstance(body, dict) and "runId" in body and isinstance(body.get("messages"), list)


def _last_user_text(messages) -> str:
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user" and isinstance(message.get("content"), str):
            return message["content"]
    return ""


def _http_client() -> httpx.AsyncClient:
    # the turn's egress proxy and its CA come from the environment xpander sets
    return httpx.AsyncClient(timeout=20.0, follow_redirects=True)


async def _read_file(http: httpx.AsyncClient, url: str) -> str:
    name = unquote(url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]) or "file"
    try:
        async with http.stream("GET", url) as answer:
            answer.raise_for_status()
            kind = answer.headers.get("content-type", "").split(";")[0].strip().lower()
            if not kind.startswith(TEXT_TYPES):
                return f"[{name}: a {kind or 'binary'} file, not read]"
            body = bytearray()
            async for chunk in answer.aiter_bytes():
                body.extend(chunk)
                if len(body) > FILE_MAX_BYTES:
                    break
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as exc:
        return f"[{name}: could not be read ({type(exc).__name__})]"
    cut = " (cut)" if len(body) > FILE_MAX_BYTES else ""
    return f"[{name}{cut}]\n{bytes(body[:FILE_MAX_BYTES]).decode('utf-8', 'replace')}"


async def _with_files(text: str, files) -> str:
    """The message with its attachments: xpander sends each attachment as a URL in `files`."""
    urls = [f for f in (files or []) if isinstance(f, str) and f.startswith(("https://", "http://"))][:MAX_FILES]
    if not urls:
        return text
    async with _http_client() as http:
        # all at once: ten slow files cost one timeout, not ten
        read = await asyncio.gather(*(_read_file(http, url) for url in urls))
    return f"{text}\n\nAttached files:\n\n" + "\n\n".join(read)


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event)}\n\n"


async def agui_events(body: dict, session):
    """One AG-UI run for a RunAgentInput: the SDK's streamed run, translated event by event."""
    thread_id, run_id = body.get("threadId") or "", body.get("runId") or ""
    state = {"tool_calls": 0, "status": "running"}
    started = time.time()
    yield _sse({"type": "RUN_STARTED", "threadId": thread_id, "runId": run_id})
    yield _sse({"type": "STATE_SNAPSHOT", "snapshot": state})
    # each model turn's text is its own AG-UI message, and a later one starts a new paragraph (xpander joins them)
    message_id, text_open, wrote_text = "", False, False
    result = None
    tools = contextlib.AsyncExitStack()
    try:
        servers = await tools.enter_async_context(xpander_tools())
        prompt = await _with_files(_last_user_text(body["messages"]), (body.get("forwardedProps") or {}).get("files"))
        result = Runner.run_streamed(build_agent(instructions_of(body), servers), prompt, session=session,
                                     max_turns=int(os.environ.get("MAX_TURNS", "8")))
        async for event in result.stream_events():
            if event.type == "raw_response_event" and getattr(event.data, "type", "") == "response.output_text.delta":
                delta = getattr(event.data, "delta", "")
                if not delta:
                    continue
                if not text_open:
                    message_id, text_open = f"msg-{uuid.uuid4().hex[:12]}", True
                    yield _sse({"type": "TEXT_MESSAGE_START", "messageId": message_id, "role": "assistant"})
                    if wrote_text:
                        delta = "\n\n" + delta
                wrote_text = True
                yield _sse({"type": "TEXT_MESSAGE_CONTENT", "messageId": message_id, "delta": delta})
            elif event.type == "run_item_stream_event" and event.name == "tool_called":
                if text_open:
                    yield _sse({"type": "TEXT_MESSAGE_END", "messageId": message_id})
                    text_open = False
                raw = event.item.raw_item
                call_id = getattr(raw, "call_id", None) or f"call-{uuid.uuid4().hex[:12]}"
                yield _sse({"type": "TOOL_CALL_START", "toolCallId": call_id, "toolCallName": getattr(raw, "name", "tool")})
                yield _sse({"type": "TOOL_CALL_ARGS", "toolCallId": call_id, "delta": getattr(raw, "arguments", "") or "{}"})
                yield _sse({"type": "TOOL_CALL_END", "toolCallId": call_id})
            elif event.type == "run_item_stream_event" and event.name == "tool_output":
                raw = event.item.raw_item
                call_id = raw.get("call_id") if isinstance(raw, dict) else getattr(raw, "call_id", None)
                if call_id:
                    yield _sse({"type": "TOOL_CALL_RESULT", "messageId": f"{call_id}-result", "toolCallId": call_id,
                                "content": str(event.item.output)})
                    state["tool_calls"] += 1
                    yield _sse({"type": "STATE_DELTA", "delta": [{"op": "replace", "path": "/tool_calls", "value": state["tool_calls"]}]})
    except Exception as exc:
        # max turns, a model or relay error, or any other (the session database). xpander shows a fixed failure message
        # and never quotes this one.
        if text_open:
            yield _sse({"type": "TEXT_MESSAGE_END", "messageId": message_id})
        yield _sse({"type": "RUN_ERROR", "message": str(exc) or type(exc).__name__})
        return
    finally:
        # a client that went away (the turn was stopped) must not leave the run making model and tool calls
        if result is not None and not getattr(result, "is_complete", False):
            result.cancel()
        try:
            await tools.aclose()
        except Exception as exc:
            print(f"xpander tools did not close cleanly: {type(exc).__name__}", flush=True)
    if text_open:
        yield _sse({"type": "TEXT_MESSAGE_END", "messageId": message_id})
    yield _sse({"type": "STATE_DELTA", "delta": [{"op": "replace", "path": "/status", "value": "done"},
                                                 {"op": "add", "path": "/seconds", "value": round(time.time() - started, 2)}]})
    yield _sse({"type": "RUN_FINISHED", "threadId": thread_id, "runId": run_id})


@app.get("/ping")
async def ping():
    return {"status": "Healthy"}


@app.post("/invocations")
async def invocations(request: Request):
    body = await request.json()
    if _is_run_agent_input(body):
        session = _session(request, body.get("threadId"))
        return StreamingResponse(agui_events(body, session), media_type="text/event-stream",
                                 headers={"cache-control": "no-cache"})
    prompt = await _with_files(body.get("prompt") or "", body.get("files"))
    session = _session(request, body.get("session_id"))
    started = time.time()
    try:
        async with xpander_tools() as servers:
            result = await Runner.run(build_agent(instructions_of(body), servers), prompt, session=session,
                                      max_turns=int(os.environ.get("MAX_TURNS", "8")))
    except (AgentsException, OpenAIError) as exc:
        # max turns, a model or relay error: the same answer shape as the Claude sample
        return {"error": str(exc) or type(exc).__name__}
    return {"output": str(result.final_output), "seconds": round(time.time() - started, 2)}
