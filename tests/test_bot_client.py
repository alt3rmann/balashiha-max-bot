import httpx
import pytest

from app.bot.client import MaxApiClient

BASE_URL = "https://platform-api2.max.ru"
TOKEN = "test-token-123"


def make_client(handler):
    return MaxApiClient(token=TOKEN, base_url=BASE_URL, transport=httpx.MockTransport(handler))


@pytest.fixture
def requests_log():
    return []


async def test_send_message_posts_to_messages_endpoint(requests_log):
    def handler(request: httpx.Request) -> httpx.Response:
        requests_log.append(request)
        return httpx.Response(200, json={"success": True, "message": {"id": 1}})

    client = make_client(handler)
    result = await client.send_message(user_id=42, text="привет")

    assert result["success"] is True
    req = requests_log[0]
    assert req.method == "POST"
    assert req.url.path == "/messages"
    assert req.url.host == "platform-api2.max.ru"


async def test_send_message_sends_token_in_authorization_header(requests_log):
    def handler(request: httpx.Request) -> httpx.Response:
        requests_log.append(request)
        return httpx.Response(200, json={"success": True})

    client = make_client(handler)
    await client.send_message(chat_id=7, text="hi")

    req = requests_log[0]
    assert req.headers["authorization"] == TOKEN


async def test_access_token_not_in_query(requests_log):
    def handler(request: httpx.Request) -> httpx.Response:
        requests_log.append(request)
        return httpx.Response(200, json={"success": True})

    client = make_client(handler)
    await client.send_message(user_id=1, text="hi")

    req = requests_log[0]
    assert "access_token" not in req.url.params
    assert "user_id" in req.url.params


async def test_send_message_body_and_target_params(requests_log):
    def handler(request: httpx.Request) -> httpx.Response:
        requests_log.append(request)
        return httpx.Response(200, json={"success": True})

    client = make_client(handler)
    await client.send_message(user_id=99, text="текст", attachments=[])

    req = requests_log[0]
    assert req.url.params["user_id"] == "99"
    import json
    body = json.loads(req.content)
    assert body["text"] == "текст"
    assert body["attachments"] == []


async def test_answer_callback_uses_answers_endpoint(requests_log):
    def handler(request: httpx.Request) -> httpx.Response:
        requests_log.append(request)
        return httpx.Response(200, json={"success": True})

    client = make_client(handler)
    await client.answer_callback("cb-1", text="ок")

    req = requests_log[0]
    assert req.method == "POST"
    assert req.url.path == "/answers"
    assert req.url.params["callback_id"] == "cb-1"
    assert req.headers["authorization"] == TOKEN


async def test_http_error_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "unauthorized"})

    client = make_client(handler)
    with pytest.raises(httpx.HTTPStatusError):
        await client.send_message(user_id=1, text="hi")
