import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import time
from urllib.parse import parse_qs, urlsplit

from agno.agent import Agent
from agno.models.openai import OpenAIChat
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
import httpx
from jose import jwk, jwt
from openai import AsyncOpenAI
from pydantic import BaseModel
import pytest

from chatgpt_plan import gateway
from chatgpt_plan.auth import ISSUER, PLAN_SCOPE, TOKEN_URL, PlanConnection, PlanError


def test_auth_checks_identity_and_consumes_callback_once(tmp_path, monkeypatch):
    connection = PlanConnection(tmp_path)
    ticket = connection.create_sign_in_link().rsplit("/", 1)[1]
    with pytest.raises(PlanError):
        connection.open_sign_in_link("wrong")
    params = parse_qs(urlsplit(connection.open_sign_in_link(ticket)).query)
    with pytest.raises(PlanError):
        connection.open_sign_in_link(ticket)
    client_id = "oaiapp_test"
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key().public_bytes(serialization.Encoding.PEM,
                                                    serialization.PublicFormat.SubjectPublicKeyInfo)
    token = jwt.encode({"iss": ISSUER, "aud": client_id, "sub": "test-account", "exp": time.time() + 300,
                        "nonce": params["nonce"][0]}, private_key, algorithm="RS256")

    def request_json(method, url, **kwargs):
        if method == "GET":
            return {"keys": [jwk.construct(public_key, "RS256").to_dict()]}
        assert url == TOKEN_URL and kwargs["data"]["client_id"] == client_id
        return {"id_token": token, "scope": PLAN_SCOPE, "access_token": "testing", "refresh_token": "refresh",
                "expires_in": 3600, "token_type": "Bearer"}

    monkeypatch.setattr(connection, "request_json", request_json)
    callback = {"state": params["state"][0], "code": "one-use", "client_id": client_id}
    with pytest.raises(PlanError):
        connection.complete({**callback, "state": "wrong"})
    connection.complete(callback)
    assert connection.access_token() == "testing"
    assert (tmp_path / "account.json").stat().st_mode & 0o777 == 0o600
    with pytest.raises(PlanError):
        connection.complete(callback)
    returning = parse_qs(urlsplit(connection.login_url()).query)
    assert returning["client_id"] == [client_id]
    assert returning["ext_agent_host_id"] == params["ext_agent_host_id"]
    with pytest.raises(PlanError, match="identity verification"):
        connection.complete({"state": returning["state"][0], "code": "another-code"})  # old nonce
    assert connection.access_token() == "testing"


def test_rotating_refresh_is_serialized(tmp_path, monkeypatch):
    connection = PlanConnection(tmp_path)
    with connection.lock():
        connection.save("account", {"client_id": "oaiapp_test", "scopes": [PLAN_SCOPE], "expires": 0,
                                    "refresh_token": "old"})
    calls = []

    def refresh(method, url, **kwargs):
        calls.append(kwargs["data"]["refresh_token"])
        return {"access_token": "new", "refresh_token": "rotated", "expires_in": 3600, "token_type": "Bearer"}

    monkeypatch.setattr(connection, "request_json", refresh)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(lambda _: connection.access_token(), range(4))) == ["new"] * 4
    assert calls == ["old"]
    assert connection.read("account")["refresh_token"] == "rotated"


def result(output):
    return {"id": "resp_test", "model": "test-model", "status": "completed", "created_at": 200,
            "output": output, "usage": {
                "input_tokens": 15, "output_tokens": 10, "total_tokens": 25,
                "input_tokens_details": {"cached_tokens": 3, "cache_breakdown": {"text_tokens": 3}},
                "output_tokens_details": {"reasoning_tokens": 4},
            }}


def message(text):
    return {"type": "message", "content": [{"type": "output_text", "text": text}]}


def test_agno_tool_loop_preserves_schema_and_usage(tmp_path, monkeypatch):
    connection = PlanConnection(tmp_path)
    monkeypatch.setattr(gateway, "connection", connection)
    requests = []
    tool_invocations = []

    async def infer(body):
        requests.append(body)
        assert body["store"] is False and body["stream"] is True
        assert all(item.get("role") != "system" for item in body["input"])
        assert body["text"]["format"]["type"] == "json_schema"
        if not any(item.get("type") == "function_call_output" for item in body["input"]):
            assert body["tools"][0]["name"] == gateway.NAMESPACE
            assert body["tools"][0]["tools"][0]["name"] == "order_status"
            return result([{"type": "function_call", "name": "order_status", "call_id": "call_test",
                            "arguments": '{"order_number": "42"}', "namespace": gateway.NAMESPACE}])
        assert {"type": "function_call_output", "call_id": "call_test", "output": "shipped"} in body["input"]
        assert any(item.get("type") == "function_call" and item.get("namespace") == gateway.NAMESPACE
                   and item.get("call_id") == "call_test" for item in body["input"])
        return result([message('{"status":"shipped"}')])

    class Reply(BaseModel):
        status: str

    def order_status(order_number: str) -> str:
        """Look up the status of an order."""
        tool_invocations.append(order_number)
        return "shipped"

    monkeypatch.setattr(gateway, "infer", infer)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app)) as client:
            model = OpenAIChat(id="test-model", api_key=connection.gateway_key(), base_url="http://test/v1",
                               http_client=client)
            agent = Agent(model=model, tools=[order_status], tool_call_limit=1,
                          response_model=Reply, structured_outputs=True, instructions="Check orders.")
            response = await agent.arun("Where is order 42?")
            assert response.content == Reply(status="shipped")
            assert max(message.metrics.total_tokens or 0 for message in response.messages) == 25
            assert any((message.metrics.prompt_tokens_details or {}).get("cached_tokens") == 3
                       for message in response.messages)
            assert any((message.metrics.completion_tokens_details or {}).get("reasoning_tokens") == 4
                       for message in response.messages)

    asyncio.run(run())
    assert len(requests) == 2
    assert tool_invocations == ["42"]


def test_requires_completed_event_and_preserves_quota_error():
    async def run():
        for events, expected in (
            ([{"type": "response.output_item.done", "output_index": 0, "item": message("Ready")}], 502),
            ([{"type": "response.failed", "response": {"error": {"code": "subscription_sharing_usage_limit_exceeded"}}}], 429),
        ):
            data = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
            with pytest.raises(PlanError) as error:
                await gateway.completed_response(httpx.Response(200, text=data))
            assert error.value.status == expected
        item = {"type": "response.output_item.done", "output_index": 0, "item": message("Ready")}
        final = {"type": "response.completed", "response": result([])}
        data = "".join(f"data: {json.dumps(event)}\n\n" for event in (item, final))
        completed = await gateway.completed_response(httpx.Response(200, text=data))
        assert completed["output"] == [message("Ready")]

    asyncio.run(run())


def test_sdk_stream_and_private_gateway(tmp_path, monkeypatch):
    connection = PlanConnection(tmp_path)
    monkeypatch.setattr(gateway, "connection", connection)

    async def infer(_):
        return result([message("Connected")])

    monkeypatch.setattr(gateway, "infer", infer)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url="http://test") as http:
            unauthenticated = await http.post("/v1/chat/completions", json={})
            assert unauthenticated.status_code == 401
            assert unauthenticated.headers["x-should-retry"] == "false"
            async with AsyncOpenAI(api_key=connection.gateway_key(), base_url="http://test/v1", http_client=http) as client:
                stream = await client.chat.completions.create(model="test-model", messages=[{"role": "user", "content": "Hi"}],
                                                              stream=True, stream_options={"include_usage": True})
                chunks = [chunk async for chunk in stream]
                assert chunks[0].choices[0].delta.content == "Connected"
                assert chunks[1].choices[0].finish_reason == "stop"
                assert chunks[2].usage.total_tokens == 25

    asyncio.run(run())
