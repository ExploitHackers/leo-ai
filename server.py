"""
Leo-OpenAI bridge: drop-in OpenAI-compatible proxy for Brave Leo.

Point any OpenAI SDK at it:
    client = OpenAI(base_url="http://127.0.0.1:8091/v1", api_key="<local_api_key>")
    stream = client.chat.completions.create(model="automatic",
                                            messages=[...], stream=True)

Run:  pip install fastapi uvicorn "httpx[http2]"
      python3 server.py
"""
import json
import logging
import sys
import time
import uuid
from contextlib import asynccontextmanager

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from config import CONFIG, UPSTREAM_HEADERS_TPL
import brave_auth

log = logging.getLogger("leo-bridge")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


MAX_IMAGE_BYTES = 16 * 1024 * 1024  # 8 MB per image after decoding
ALLOWED_IMAGE_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif")


LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

# Fields the bridge maps to Leo explicitly.
KNOWN_FIELDS = {"model", "messages", "stream", "tools"}

# Extra OpenAI fields to forward to Leo. Empty until you confirm which ones
# Leo accepts (e.g. {"temperature", "max_tokens"}). Anything else is dropped
# with a warning.
FORWARDED_PARAMS: set[str] = {
    "temperature",
    "top_p",
    "max_tokens",
    "max_completion_tokens",
    "stop",
    "presence_penalty",
    "frequency_penalty",
    "seed",
    "user",
}
# Keep verbose logs bounded so long conversations don't flood the terminal.
LOG_BODY_LIMIT = 2000


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.http = httpx.AsyncClient(
        http2=True, follow_redirects=True, timeout=httpx.Timeout(300.0))
    try:
        yield
    finally:
        await app.state.http.aclose()


app = FastAPI(title="Leo-OpenAI bridge", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # For testing; restrict to your frontend domain later
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
# Brave-capable model list; extend as Brave ships more.
MODELS = [
    "automatic", "qwen-14b-instruct", "glm-4-7-flash", "bedrock-openai.gpt-5.6-luna", "claude-3-haiku",
]

@app.middleware("http")
async def check_local_key(request: Request, call_next):
    # Browser CORS preflight requests do not carry the actual API key.
    if request.method == "OPTIONS":
        return await call_next(request)

    expected = CONFIG.get("local_api_key")

    if expected and request.url.path.startswith("/v1/"):
        if request.headers.get("authorization") != f"Bearer {expected}":
            return error_response(
                "invalid API key",
                401,
                "invalid_request_error",
            )

    return await call_next(request)


def build_upstream_headers(body: bytes, url_path: str, stream: bool) -> dict:
    h = dict(UPSTREAM_HEADERS_TPL)
    h["Content-Type"] = "application/json"
    h["Accept"] = "text/event-stream" if stream else "application/json"
    if CONFIG["credential"]:
        h["Cookie"] = f"__Secure-sku#brave-leo-premium={CONFIG['credential']}"
    h["digest"] = brave_auth.digest_header(body)
    names, sig = brave_auth.signature_string(h, url_path, "POST", ("digest",))
    h["Authorization"] = brave_auth.authorization_header(
        CONFIG["service_key_aichat"], names, sig, CONFIG["key_id"])
    return h


def upstream_url(path: str) -> str:
    return CONFIG["upstream_base"].rstrip("/") + path


def error_response(message: str, status: int, err_type: str) -> JSONResponse:
    return JSONResponse(
        {"error": {"message": message, "type": err_type, "param": None, "code": status}},
        status_code=status)


def upstream_error(message: str, status: int) -> JSONResponse:
    # Pass through the upstream status so clients can tell auth failures,
    # rate limits, and outages apart. Fall back to 502 for unusable codes.
    if status < 400 or status > 599:
        status = 502
    err_type = {401: "authentication_error", 403: "permission_error",
                429: "rate_limit_error"}.get(status, "upstream_error")
    return error_response(message, status, err_type)


@app.get("/v1/models")
async def list_models():
    now = int(time.time())
    return {"object": "list", "data": [
        {"id": m, "object": "model", "created": now, "owned_by": "brave"}
        for m in MODELS]}

def validate_messages(messages: list) -> str | None:
    """Return an error string if a content part is malformed, else None."""
    for i, msg in enumerate(messages):
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                return f"messages[{i}].content parts must be objects"
            if part.get("type") != "image_url":
                continue
            url = (part.get("image_url") or {}).get("url", "")
            if url.startswith("data:"):
                try:
                    header, b64 = url.split(",", 1)
                except ValueError:
                    return f"messages[{i}] has a malformed data URL"
                mime = header[5:].split(";")[0]
                if mime not in ALLOWED_IMAGE_TYPES:
                    return f"unsupported image type: {mime}"
                # base64 is ~4/3 of the raw size
                if len(b64) * 3 // 4 > MAX_IMAGE_BYTES:
                    return "image exceeds 8 MB limit"
            elif not url.startswith(("http://", "https://")):
                return f"messages[{i}] image_url must be a data: or http(s): URL"
    return None

async def forward(request: Request, upstream_path: str):
    try:
        payload = json.loads(await request.body())
    except json.JSONDecodeError:
        return error_response("invalid JSON", 400, "invalid_request_error")
    if not isinstance(payload, dict):
        return error_response("request body must be a JSON object", 400, "invalid_request_error")
    err = validate_messages(payload.get("messages", []))
    if err:
        return error_response(err, 400, "invalid_request_error")
    # OpenAI -> Leo normalization. Leo speaks OAI format but rejects/ignores
    # some SDK-added fields; keep only what upstream understands.
    leo_payload = {
        "messages": payload.get("messages", []),
        "brave_capability": ["chat"],
        "model": payload.get("model") or CONFIG["default_model"],
        "system_language": "en_US",
        "stream": bool(payload.get("stream", False)),
    }
    if payload.get("tools"):
        leo_payload["tools"] = payload["tools"]
    for key in FORWARDED_PARAMS:
        if key in payload:
            leo_payload[key] = payload[key]
    if "max_completion_tokens" in leo_payload:
        leo_payload.setdefault("max_tokens", leo_payload.pop("max_completion_tokens"))

    dropped = sorted(k for k in payload if k not in KNOWN_FIELDS and k not in FORWARDED_PARAMS)
    if dropped:
        log.warning("dropped unsupported fields: %s", ", ".join(dropped))

    body = json.dumps(leo_payload, separators=(",", ":")).encode()
    headers = build_upstream_headers(body, upstream_path, leo_payload["stream"])
    url = upstream_url(upstream_path)
    client = request.app.state.http

    log.info("model=%s stream=%s messages=%d",
             leo_payload["model"], leo_payload["stream"], len(leo_payload["messages"]))
    if CONFIG["verbose"]:
        log.debug("--> %s body=%s", url, body.decode()[:LOG_BODY_LIMIT])

    try:
        if leo_payload["stream"]:
            req = client.build_request("POST", url, content=body, headers=headers)
            resp = await client.send(req, stream=True)
            if resp.status_code != 200:
                text = (await resp.aread()).decode("utf-8", "replace")
                await resp.aclose()
                return upstream_error(text, resp.status_code)
            return StreamingResponse(stream_sse(resp), media_type="text/event-stream")

        resp = await client.post(url, content=body, headers=headers)
        if resp.status_code != 200:
            print(resp.headers)
            return upstream_error(resp.text, resp.status_code)
        try:
            data = resp.json()
        except ValueError:
            return upstream_error("upstream returned non-JSON response", 502)

        # Leo's non-stream response is already OAI chat.completion shape;
        # patch fields some SDKs expect.
        data.setdefault("id", f"chatcmpl-{uuid.uuid4().hex}")
        data.setdefault("object", "chat.completion")
        data.setdefault("created", int(time.time()))
        for ch in data.get("choices", []):
            ch.setdefault("finish_reason", "stop")
            ch.setdefault("index", 0)
        return JSONResponse(data)
    except httpx.HTTPError as e:
        return upstream_error(f"upstream connection error: {e}", 502)


async def stream_sse(resp: httpx.Response):
    # Leo's SSE chunks are already OpenAI chat.completion.chunk objects;
    # pass them through, and make sure the stream ends with exactly one [DONE].
    saw_done = False
    try:
        buf = b""
        async for chunk in resp.aiter_bytes():
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.rstrip(b"\r").decode("utf-8", "replace")
                if not line:
                    continue
                if line.startswith("data:"):
                    payload = line[5:].lstrip()
                    if payload == "[DONE]":
                        saw_done = True
                    yield f"data: {payload}\n\n"
                else:
                    yield f"{line}\n\n"
    except httpx.HTTPError as e:
        yield f"data: {json.dumps({'error': {'message': str(e), 'type': 'upstream_error'}})}\n\n"
    finally:
        await resp.aclose()
    if not saw_done:
        yield "data: [DONE]\n\n"


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    return await forward(request, "/v1/chat/completions")


if __name__ == "__main__":
    host = CONFIG["listen_host"]
    if host not in LOOPBACK_HOSTS and not CONFIG.get("local_api_key"):
        sys.exit("refusing to bind to a non-loopback address without local_api_key set in config")
    uvicorn.run(app, host=host, port=CONFIG["listen_port"], log_level="info")