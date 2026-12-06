"""OpenAI-compatible endpoint for a local ChatterMate instance using ChatGPT plan usage."""

import asyncio
import json
import secrets
import time

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, StreamingResponse

from .auth import PlanConnection, PlanError, RESOURCE


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
connection = PlanConnection()
NAMESPACE = "chattermate"
MAX_BODY_BYTES = 16 * 1024 * 1024
MAX_STREAM_BYTES = 8 * 1024 * 1024
SAFE_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/auth/callback")
def callback(request: Request):
    try:
        connection.complete(request.query_params)
    except PlanError as exc:
        return PlainTextResponse(str(exc), status_code=exc.status, headers=SAFE_HEADERS)
    return PlainTextResponse("ChatterMate is connected to ChatGPT. You can close this tab.", headers=SAFE_HEADERS)


@app.get("/auth/start/{ticket}")
def sign_in_page():
    return HTMLResponse(
        '<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" '
        'content="width=device-width, initial-scale=1"><title>Connect ChatterMate</title>'
        '<main><h1>Connect ChatterMate to your ChatGPT plan</h1>'
        '<form method="post"><button>Continue with ChatGPT</button></form></main></html>',
        headers=SAFE_HEADERS,
    )


@app.post("/auth/start/{ticket}")
def start(ticket: str):
    try:
        return RedirectResponse(connection.open_sign_in_link(ticket), status_code=303, headers=SAFE_HEADERS)
    except PlanError as exc:
        return PlainTextResponse(str(exc), status_code=exc.status, headers=SAFE_HEADERS)


def invalid():
    return PlanError(400, "This request uses a Chat Completions feature unavailable with ChatGPT plan usage.")


def incomplete():
    return PlanError(502, "ChatGPT did not return a complete model response.")


def response_input(messages):
    for message in messages:
        role = message["role"]
        content = message.get("content")
        if role == "tool":
            yield {"type": "function_call_output", "call_id": message["tool_call_id"], "output": content}
            continue
        if role not in ("system", "developer", "user", "assistant"):
            raise invalid()
        if content:
            if isinstance(content, list):
                parts = []
                for part in content:
                    if part["type"] == "text":
                        parts.append({"type": "output_text" if role == "assistant" else "input_text",
                                      "text": part["text"]})
                    elif part["type"] == "image_url" and role == "user":
                        image = part["image_url"]
                        parts.append({"type": "input_image", "image_url": image["url"],
                                      "detail": image.get("detail", "auto")})
                    elif part["type"] == "file" and role == "user":
                        file = part["file"]
                        if not file.get("file_data") or not file.get("filename"):
                            raise invalid()
                        parts.append({"type": "input_file", "file_data": file["file_data"],
                                      "filename": file["filename"]})
                    else:
                        raise invalid()
                content = parts
            yield {"role": "developer" if role == "system" else role, "content": content}
        if role == "assistant":
            for call in message.get("tool_calls") or []:
                if call["type"] != "function":
                    raise invalid()
                yield {"type": "function_call", "call_id": call["id"], "namespace": NAMESPACE,
                       "name": call["function"]["name"], "arguments": call["function"]["arguments"]}


def responses_payload(payload):
    model = payload["model"]
    if not isinstance(model, str) or not model or not isinstance(payload["messages"], list):
        raise invalid()
    if payload.get("n", 1) != 1 or payload.get("functions") or payload.get("function_call"):
        raise invalid()
    body = {"model": model, "input": list(response_input(payload["messages"])), "store": False, "stream": True}
    tools = {}
    for tool in payload.get("tools") or []:
        if tool["type"] != "function":
            raise invalid()
        function = tool["function"]
        name = function["name"]
        if name in tools:
            raise invalid()
        tools[name] = {
            "type": "function", "name": name, "parameters": function.get("parameters"),
            "strict": function.get("strict", False),
        }
        if "description" in function:
            tools[name]["description"] = function["description"]
    choice = payload.get("tool_choice")
    if isinstance(choice, dict):
        if choice["type"] != "function" or choice["function"]["name"] not in tools:
            raise invalid()
        name = choice["function"]["name"]
        choice, tools = "required", {name: tools[name]}
    if tools:
        body["tools"] = [{"type": "namespace", "name": NAMESPACE,
                          "description": "Tools available to the ChatterMate agent", "tools": list(tools.values())}]
        if choice is not None:
            if choice not in ("auto", "none", "required"):
                raise invalid()
            body["tool_choice"] = choice
        if "parallel_tool_calls" in payload:
            body["parallel_tool_calls"] = payload["parallel_tool_calls"]
    elif choice not in (None, "none", "auto"):
        raise invalid()
    format_options = payload.get("response_format")
    if format_options:
        format_type = format_options["type"]
        if format_type == "json_schema":
            format_options = {**format_options["json_schema"], "type": format_type}
        elif format_type not in ("text", "json_object"):
            raise invalid()
        body["text"] = {"format": format_options}
    if payload.get("reasoning_effort"):
        body["reasoning"] = {"effort": payload["reasoning_effort"]}
    return body, set(tools) if choice != "none" else set()


def provider_error(status, envelope):
    error = envelope.get("error") or (envelope.get("response") or {}).get("error") or envelope
    code = error.get("code") if isinstance(error, dict) else None
    if status == 429 or code in ("subscription_sharing_usage_limit_exceeded", "subscription_sharing_usage_unavailable"):
        return PlanError(429, "ChatGPT plan usage is currently unavailable. Check ChatGPT Settings → Usage.")
    if status == 401:
        return PlanError(401, "ChatGPT authorization expired or was revoked. Reconnect the account.")
    if status == 403 or code == "subscription_sharing_user_not_eligible":
        return PlanError(403, "This ChatGPT account or workspace cannot use the selected model or plan.")
    if code == "context_length_exceeded":
        return PlanError(400, "ChatGPT context length exceeded.")
    if status in (400, 404, 422):
        return PlanError(status, "ChatGPT rejected this model or request format.")
    return incomplete()


async def completed_response(response):
    frames = []
    finished_items = {}
    announced_items = set()
    size = 0
    async for line in response.aiter_lines():
        size += len(line.encode()) + 1
        if size > MAX_STREAM_BYTES:
            raise incomplete()
        if line.startswith("data:"):
            frames.append(line[5:].lstrip(" "))
        if line or not frames:
            continue
        data = "\n".join(frames)
        frames.clear()
        if data == "[DONE]":
            break
        event = json.loads(data)
        kind = event["type"]
        if kind in ("error", "response.failed", "response.incomplete"):
            raise provider_error(502, event)
        if kind == "response.output_item.added":
            announced_items.add(event["output_index"])
        if kind == "response.output_item.done":
            finished_items[event["output_index"]] = event["item"]
        if kind == "response.completed" and event["response"]["status"] == "completed":
            result = event["response"]
            if result["output"]:
                return result
            indices = sorted(finished_items)
            if indices and indices == list(range(len(indices))) and announced_items <= finished_items.keys():
                return {**result, "output": [finished_items[index] for index in indices]}
            break
    raise incomplete()


def chat_completion(result, tools):
    text = []
    calls = []
    refusal = []
    for item in result["output"]:
        if item["type"] == "message":
            for part in item["content"]:
                if part["type"] == "output_text":
                    text.append(part["text"])
                elif part["type"] == "refusal":
                    refusal.append(part["refusal"])
        elif item["type"] == "function_call":
            if (item.get("namespace", NAMESPACE) != NAMESPACE or item["name"] not in tools
                    or not item.get("call_id") or not isinstance(item["arguments"], str)):
                raise incomplete()
            calls.append({"id": item["call_id"], "type": "function",
                          "function": {"name": item["name"], "arguments": item["arguments"]}})
    if not (text or calls or refusal):
        raise incomplete()
    message = {"role": "assistant", "content": "".join(text) if text else None}
    if calls:
        message["tool_calls"] = calls
    if refusal:
        message["refusal"] = "".join(refusal)
    completion = {
        "id": result["id"], "object": "chat.completion", "created": int(result.get("created_at") or time.time()),
        "model": result["model"], "choices": [{"index": 0, "message": message,
                                               "finish_reason": "tool_calls" if calls else "stop"}],
    }
    usage = result.get("usage")
    if usage:
        completion["usage"] = {
            "prompt_tokens": usage["input_tokens"], "completion_tokens": usage["output_tokens"],
            "total_tokens": usage["total_tokens"],
        }
        # Agno 1.7.6 adds these counters across messages. Responses may also
        # include nested breakdowns that cannot be added as token counts.
        for source, target in (("input_tokens_details", "prompt_tokens_details"),
                               ("output_tokens_details", "completion_tokens_details")):
            counters = {name: count for name, count in (usage.get(source) or {}).items()
                        if type(count) is int}
            if counters:
                completion["usage"][target] = counters
    return completion


def completion_chunks(completion, include_usage):
    # Send the chunk only once upstream has confirmed completion. A broken stream
    # must not trigger a tool call or appear to the SDK as a successful reply.
    choice = completion["choices"][0]
    delta = dict(choice["message"])
    if "tool_calls" in delta:
        delta["tool_calls"] = [{"index": i, **call} for i, call in enumerate(delta["tool_calls"])]
    chunk = {key: completion[key] for key in ("id", "created", "model")}
    chunk["object"] = "chat.completion.chunk"
    parts = [
        {**chunk, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
        {**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": choice["finish_reason"]}]},
    ]
    if include_usage and "usage" in completion:
        parts.append({**chunk, "choices": [], "usage": completion["usage"]})
    yield from (f"data: {json.dumps(part)}\n\n" for part in parts)
    yield "data: [DONE]\n\n"


async def infer(body):
    token = await asyncio.to_thread(connection.access_token)
    async with asyncio.timeout(90), httpx.AsyncClient(timeout=60) as client:
        async with client.stream("POST", f"{RESOURCE}/responses", json=body, headers={
            "Authorization": f"Bearer {token}", "Accept": "text/event-stream",
        }) as response:
            if response.status_code != 200:
                error = {}
                async for chunk in response.aiter_bytes(chunk_size=32768):
                    try:
                        value = json.loads(chunk)
                        if isinstance(value, dict):
                            error = value
                    except ValueError:
                        pass
                    break
                raise provider_error(response.status_code, error)
            content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
            if content_type and content_type != "text/event-stream":
                raise incomplete()
            return await completed_response(response)


@app.post("/v1/chat/completions")
async def completions(request: Request):
    try:
        provided = request.headers.get("authorization", "")
        expected = f"Bearer {await asyncio.to_thread(connection.gateway_key)}"
        if not secrets.compare_digest(provided.encode(), expected.encode()):
            raise PlanError(401, "Invalid ChatterMate gateway credential.")
        try:
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > MAX_BODY_BYTES:
                    raise PlanError(413, "The model request exceeded the local gateway limit.")
                raw += chunk
            payload = json.loads(raw)
            body, tools = responses_payload(payload)
            include_usage = (payload.get("stream_options") or {}).get("include_usage", False)
        except (KeyError, ValueError, TypeError, AttributeError):
            raise invalid() from None
        try:
            result = chat_completion(await infer(body), tools)
        except (KeyError, ValueError, TypeError, AttributeError, httpx.HTTPError, TimeoutError):
            raise incomplete() from None
        if payload.get("stream"):
            return StreamingResponse(completion_chunks(result, include_usage), media_type="text/event-stream")
        return result
    except PlanError as exc:
        return JSONResponse({"error": {"message": str(exc), "type": "chatgpt_plan_error"}},
                            status_code=exc.status, headers={**SAFE_HEADERS, "x-should-retry": "false"})
