import asyncio
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from azure.core.exceptions import AzureError
from azure.identity import ManagedIdentityCredential as TelemetryCredential
from azure.identity.aio import AzureCliCredential, ManagedIdentityCredential
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from microsoft.opentelemetry import use_microsoft_opentelemetry
from opentelemetry import metrics, trace
from opentelemetry._logs import get_logger_provider
from opentelemetry.sdk.resources import Resource
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.types import ASGIApp, Receive, Scope, Send

LOG = logging.getLogger("ski_school.bridge")
LOG.setLevel(logging.INFO)
LOG.addHandler(logging.StreamHandler())
SCOPE = "https://ai.azure.com/.default"
MAX_REQUEST_BYTES = 24 * 1024
REQUEST_TIMEOUT_SECONDS = 220
MODEL_METADATA_KEY = "ski_school_served_model"
MAX_REPLY_LENGTH = 1024 * 1024
UNAVAILABLE = "The ski assistant is unavailable. Please try again."


def configure_telemetry() -> TelemetryCredential | None:
    connection_string = os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING", "")
    if not connection_string:
        if os.environ.get("CONTAINER_APP_NAME"):
            raise ValueError("APPLICATIONINSIGHTS_CONNECTION_STRING is required in Container Apps")
        LOG.warning("Application Insights is disabled: no local telemetry destination configured")
        return None
    try:
        fields = dict(part.split("=", 1) for part in connection_string.lower().split(";") if part)
        UUID(fields["instrumentationkey"])
        for field in ("ingestionendpoint", "liveendpoint"):
            endpoint = urlsplit(fields[field])
            if (
                endpoint.scheme != "https" or not endpoint.hostname
                or endpoint.username is not None or endpoint.password is not None
                or endpoint.query or endpoint.fragment
            ):
                raise ValueError
    except (KeyError, ValueError):
        raise ValueError("Application Insights requires a valid destination ID and HTTPS ingestion/live endpoints") from None
    credential = TelemetryCredential()
    use_microsoft_opentelemetry(
        enable_azure_monitor=True,
        azure_monitor_connection_string=connection_string,
        azure_monitor_exporter_credential=credential,
        azure_monitor_enable_live_metrics=True,
        azure_monitor_exporter_disable_offline_storage=True,
        enable_sensitive_data=False,
        logger_name=LOG.name,
        resource=Resource.create({
            "service.name": os.environ.get("OTEL_SERVICE_NAME", "ski-school-bridge"),
        }),
        # Explicit spans below capture only known routes and status, never HTTP
        # bodies, query strings, headers, or exception messages.
        instrumentation_options={name: {"enabled": False} for name in (
            "azure_sdk", "django", "fastapi", "flask", "httpx", "httpx2", "psycopg2",
            "requests", "urllib", "urllib3", "langchain", "openai", "openai_agents",
            "semantic_kernel", "agent_framework",
        )},
    )
    return credential


def shutdown_telemetry(credential: TelemetryCredential) -> None:
    trace.get_tracer_provider().shutdown()
    metrics.get_meter_provider().shutdown()
    get_logger_provider().shutdown()
    credential.close()


telemetry_credential = configure_telemetry()
TRACER = trace.get_tracer(LOG.name)


class UpstreamError(Exception):
    pass


def responding_model(result: dict) -> str | None:
    metadata = result.get("metadata")
    if metadata is None:
        return None
    if not isinstance(metadata, dict):
        raise UpstreamError("invalid_metadata")
    model = metadata.get(MODEL_METADATA_KEY)
    if model is None:
        return None
    if (
        not isinstance(model, str)
        or not 1 <= len(model) <= 512
        or not model.isascii()
        or any(character.isspace() or not character.isprintable() for character in model)
    ):
        raise UpstreamError("invalid_model_metadata")
    return model


class Exchange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    user: str = Field(min_length=1, max_length=2000)
    assistant: str = Field(min_length=1)


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    message: str = Field(min_length=1, max_length=2000)
    history: list[Exchange] = Field(default_factory=list, max_length=5)


@asynccontextmanager
async def lifespan(app: FastAPI):
    endpoint = os.environ.get("FOUNDRY_AGENT_BASE_URL", "")
    parsed = urlsplit(endpoint)
    if (
        endpoint != endpoint.strip()
        or parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not parsed.path.rstrip("/").endswith("/endpoint/protocols/openai")
    ):
        raise ValueError("FOUNDRY_AGENT_BASE_URL must be an HTTPS agent OpenAI endpoint")
    mode = os.environ.get("BRIDGE_AUTH_MODE", "managed_identity")
    if mode == "managed_identity":
        credential = ManagedIdentityCredential()
    elif mode == "azure_cli" and not os.environ.get("CONTAINER_APP_NAME"):
        credential = AzureCliCredential()
    else:
        raise ValueError("BRIDGE_AUTH_MODE must be managed_identity or azure_cli")
    try:
        allowed_origins = json.loads(os.environ.get("BRIDGE_ALLOWED_ORIGINS", "[]"))
        if not isinstance(allowed_origins, list):
            raise ValueError
        for origin in allowed_origins:
            if not isinstance(origin, str):
                raise ValueError
            parsed_origin = urlsplit(origin)
            if (
                parsed_origin.scheme != "https"
                or not parsed_origin.hostname
                or not re.fullmatch(
                    r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
                    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?",
                    parsed_origin.hostname,
                )
                or parsed_origin.username is not None
                or parsed_origin.password is not None
                or parsed_origin.netloc != parsed_origin.hostname
                or parsed_origin.path
                or parsed_origin.query
                or parsed_origin.fragment
            ):
                raise ValueError
    except (ValueError, TypeError) as error:
        raise ValueError("BRIDGE_ALLOWED_ORIGINS must be a JSON list of exact HTTPS origins") from error
    app.state.local = mode == "azure_cli"
    app.state.allowed_origins = frozenset(allowed_origins)
    app.state.credential = credential
    app.state.client = httpx.AsyncClient(
        base_url=endpoint.rstrip("/") + "/",
        params={"api-version": "v1"},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    try:
        yield
    finally:
        await app.state.client.aclose()
        await credential.close()
        if telemetry_credential is not None:
            await asyncio.to_thread(shutdown_telemetry, telemetry_credential)


app = FastAPI(
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    telemetry={"tracing": False, "metrics": False, "logs": False, "auto_configure": False},
)


class ChatTracing:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http" or scope["path"] != "/api/messages":
            return await self.app(scope, receive, send)
        state = scope.setdefault("state", {})
        with TRACER.start_as_current_span(
            f"{scope['method']} /api/messages",
            kind=trace.SpanKind.SERVER,
            attributes={"http.method": scope["method"], "http.route": "/api/messages"},
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            status = 500

            async def traced_send(message):
                nonlocal status
                if message["type"] == "http.response.start":
                    status = message["status"]
                    span.set_attribute("http.status_code", status)
                await send(message)

            try:
                # ASGI scope includes the entire streamed body, not only response headers.
                await self.app(scope, receive, traced_send)
            except asyncio.CancelledError:
                outcome = state.get("chat_outcome", "cancelled")
                span.set_attribute("chat.outcome", outcome)
                span.set_status(trace.StatusCode.OK if outcome == "completed" else trace.StatusCode.ERROR)
                LOG.info("Chat connection closed: outcome=%s", outcome)
                raise
            except BaseException:
                span.set_status(trace.StatusCode.ERROR)
                LOG.error("Chat request interrupted unexpectedly")
                raise
            else:
                outcome = state.get("chat_outcome", "completed")
                span.set_attribute("chat.outcome", outcome)
                span.set_status(trace.StatusCode.ERROR if status >= 500 or outcome != "completed" else trace.StatusCode.OK)


app.add_middleware(ChatTracing)


def response(data: dict, status: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status, headers={"Cache-Control": "no-store"})


def check_origin(request: Request) -> bool:
    origin = request.headers.get("origin", "")
    try:
        parsed = urlsplit(origin)
        hostname = parsed.hostname
    except ValueError:
        return False
    return (
        (parsed.scheme == "https" or (
            app.state.local and parsed.scheme == "http" and hostname in ("localhost", "127.0.0.1")
        ))
        and (parsed.netloc == request.headers.get("host") or origin in app.state.allowed_origins)
        and not parsed.path
        and not parsed.query
        and not parsed.fragment
    )


def completed_reply(payload: dict) -> tuple[str, str | None]:
    if payload.get("status") != "completed":
        raise UpstreamError("response_not_completed")
    if not isinstance(payload.get("output"), list):
        raise UpstreamError("invalid_output")
    parts = []
    for item in payload["output"]:
        if not isinstance(item, dict):
            raise UpstreamError("invalid_output_item")
        if item.get("type") != "message":
            continue
        content = item.get("content")
        if not isinstance(content, list):
            raise UpstreamError("invalid_message_content")
        parts.extend(part["text"] for part in content if isinstance(part, dict)
                     and part.get("type") == "output_text" and isinstance(part.get("text"), str))
    reply = "\n".join(parts)
    if not reply.strip():
        raise UpstreamError("empty_reply")
    if len(reply) > MAX_REPLY_LENGTH:
        raise UpstreamError("reply_too_large")
    return reply, responding_model(payload)


def log_upstream_failure(result: httpx.Response | None, response_status: str | None, error: Exception):
    request_id = None
    if result is not None:
        for name in ("x-ms-request-id", "x-request-id", "apim-request-id"):
            candidate = result.headers.get(name, "")
            if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", candidate):
                request_id = candidate
                break
    LOG.warning(
        "Foundry POST responses failed: status=%s response_status=%s request_id=%s error=%s reason=%s",
        result.status_code if result is not None else None,
        response_status, request_id, type(error).__name__,
        str(error) if isinstance(error, UpstreamError) else type(error).__name__,
    )


async def generate(messages: list[dict[str, str]]) -> tuple[str, str | None]:
    result = None
    response_status = None
    try:
        token = await app.state.credential.get_token(SCOPE)
        with TRACER.start_as_current_span(
            "POST Foundry responses",
            kind=trace.SpanKind.CLIENT,
            attributes={"http.method": "POST", "peer.service": "Foundry"},
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            headers = {"Authorization": f"Bearer {token.token}"}
            TraceContextTextMapPropagator().inject(headers)
            try:
                result = await app.state.client.post(
                    "responses",
                    headers=headers,
                    json={"input": messages, "stream": False, "store": False},
                )
            except (httpx.HTTPError, asyncio.CancelledError):
                span.set_status(trace.StatusCode.ERROR)
                raise
            span.set_attribute("http.status_code", result.status_code)
            span.set_status(trace.StatusCode.ERROR if result.is_error else trace.StatusCode.OK)
        result.raise_for_status()
        payload = result.json()
        if not isinstance(payload, dict):
            raise UpstreamError("invalid_response_object")
        status = payload.get("status")
        response_status = status if isinstance(status, str) and status in (
            "completed", "failed", "incomplete", "cancelled", "queued", "in_progress",
        ) else "invalid"
        return completed_reply(payload)
    except (AzureError, httpx.HTTPError, ValueError, UpstreamError) as error:
        log_upstream_failure(result, response_status, error)
        raise UpstreamError from None


async def upstream_events(result: httpx.Response):
    data = []
    size = 0
    async for line in result.aiter_lines():
        size += len(line)
        if size > 2 * MAX_REPLY_LENGTH:
            raise UpstreamError("event_too_large")
        if not line:
            if data:
                payload = json.loads("\n".join(data))
                if not isinstance(payload, dict) or not isinstance(payload.get("type"), str):
                    raise UpstreamError("invalid_stream_event")
                yield payload
            data = []
            size = 0
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
    if data:
        raise UpstreamError("truncated_stream_event")


def stream_event(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=True)}\n\n"


async def stream_reply(request: Request, messages: list[dict[str, str]]):
    result = None
    response_status = None
    outcome = "interrupted"
    with TRACER.start_as_current_span(
        "POST Foundry responses",
        kind=trace.SpanKind.CLIENT,
        attributes={"http.method": "POST", "peer.service": "Foundry", "chat.streaming": True},
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        try:
            yield ": connected\n\n"
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                token = await app.state.credential.get_token(SCOPE)
                headers = {"Authorization": f"Bearer {token.token}", "Accept": "text/event-stream"}
                TraceContextTextMapPropagator().inject(headers)
                async with app.state.client.stream(
                    "POST", "responses", headers=headers,
                    json={"input": messages, "stream": True, "store": False},
                ) as result:
                    span.set_attribute("http.status_code", result.status_code)
                    result.raise_for_status()
                    if result.headers.get("content-type", "").split(";", 1)[0] != "text/event-stream":
                        raise UpstreamError("invalid_stream_content_type")
                    length = 0
                    previous_part = None
                    async for event in upstream_events(result):
                        kind = event["type"]
                        if kind == "response.output_text.delta":
                            text = event.get("delta")
                            part = (event.get("output_index"), event.get("content_index"))
                            if not isinstance(text, str) or any(type(index) is not int or index < 0 for index in part):
                                raise UpstreamError("invalid_text_delta")
                            if previous_part is not None and previous_part != part:
                                text = "\n" + text
                            previous_part = part
                            length += len(text)
                            if length > MAX_REPLY_LENGTH:
                                raise UpstreamError("reply_too_large")
                            yield stream_event("delta", {"text": text})
                        elif kind == "response.completed":
                            response_status = "completed"
                            payload = event.get("response")
                            if not isinstance(payload, dict):
                                raise UpstreamError("invalid_response_object")
                            reply, model = completed_reply(payload)
                            outcome = "completed"
                            yield stream_event("done", {"reply": reply, "model": model})
                            return
                        elif kind in ("error", "response.failed", "response.incomplete", "response.cancelled"):
                            response_status = kind.removeprefix("response.")
                            raise UpstreamError("response_not_completed")
                        else:
                            yield ": progress\n\n"
                    raise UpstreamError("missing_stream_completion")
        except (asyncio.CancelledError, GeneratorExit):
            if outcome != "completed":
                outcome = "cancelled"
                LOG.info("Foundry response stream cancelled by client")
            raise
        except (AzureError, httpx.HTTPError, ValueError, UpstreamError, TimeoutError) as error:
            outcome = "failed"
            log_upstream_failure(result, response_status, error)
            yield stream_event("error", {"error": UNAVAILABLE})
        finally:
            request.state.chat_outcome = outcome
            span.set_attribute("chat.outcome", outcome)
            span.set_status(trace.StatusCode.OK if outcome == "completed" else trace.StatusCode.ERROR)


@app.get("/healthz")
async def health():
    return {"status": "ok"}


@app.post("/api/messages")
async def send(request: Request):
    if not check_origin(request):
        return response({"error": "Request origin is not allowed."}, 403)
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return response({"error": "Send the message as JSON."}, 415)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_REQUEST_BYTES:
            return response({"error": "The chat request is too large."}, 413)
        body.extend(chunk)
    try:
        message = Message.model_validate_json(body)
    except ValidationError:
        return response({"error": "The message or chat history is invalid."}, 422)

    messages = []
    for exchange in message.history:
        messages.extend((
            {"role": "user", "content": exchange.user},
            {"role": "assistant", "content": exchange.assistant},
        ))
    messages.append({"role": "user", "content": message.message})
    if "text/event-stream" in request.headers.get("accept", "").lower():
        return StreamingResponse(
            stream_reply(request, messages), media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )
    try:
        async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
            reply, model = await generate(messages)
    except (UpstreamError, TimeoutError) as error:
        if isinstance(error, TimeoutError):
            LOG.warning("Foundry response exceeded the request deadline")
        return response({"error": UNAVAILABLE}, 503)
    return response({"reply": reply, "model": model})
