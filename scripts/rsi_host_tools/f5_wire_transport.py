"""Opt-in exact httpx send metering. No patches, network setup, or retries.

The supplied callable is a reviewed one-attempt Client.send/AsyncClient.send;
its transport must have no retries, redirects, auth hooks, or request mutations.
ASGI/in-process calls that never reach this callable are outside this boundary.
Input caps are reviewed MODEL TOKEN upper bounds, not character-count estimates.
Abandoned streams retain pending full reservations; close streams explicitly.
Only digests/counts/status are retained in observations, never bodies or keys.
"""
import hashlib
import json
import time
from urllib.parse import urlsplit

import httpx

from f5_provider_receipts import ReceiptError


def _json(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result
    return json.loads(raw, object_pairs_hook=unique,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite JSON")))


def _preserve_failure(finish, failure):
    """Keep the wire/consumer exception primary even if accounting storage fails."""
    try:
        finish()
    except Exception as accounting_error:
        failure.add_note("Receipt accounting failed closed: " + type(accounting_error).__name__)


def _usage(value):
    if not isinstance(value, dict):
        return None
    for first, second in (("input_tokens", "output_tokens"), ("prompt_tokens", "completion_tokens")):
        if first in value and second in value:
            counts = (value[first], value[second])
            if all(type(count) is int and count >= 0 for count in counts):
                return dict(zip(("input_tokens", "output_tokens"), counts))
    return None


def _text_only(payload, allow_disabled_thinking=False, allow_judge_controls=False):
    # Explicit small allowlist: no tools, URLs, file/audio/image input or implicit outputs.
    allowed = {"model", "messages", "input", "prompt", "stream", "stream_options",
               "max_tokens", "max_completion_tokens", "max_output_tokens", "temperature",
               "top_p", "seed", "stop", "n", "presence_penalty", "frequency_penalty"}
    if allow_disabled_thinking and payload.get("enable_thinking") is False:
        allowed.add("enable_thinking")
    if allow_judge_controls:
        if payload.get("reasoning") == {"effort": "max"}:
            allowed.add("reasoning")
        if payload.get("store") is False:
            allowed.add("store")
    if set(payload) - allowed or type(payload.get("n", 1)) is not int or payload.get("n", 1) != 1:
        return False
    if "stream" in payload and type(payload["stream"]) is not bool:
        return False
    if "stream_options" in payload and payload["stream_options"] != {"include_usage": True}:
        return False
    inputs = [key for key in ("messages", "input", "prompt") if key in payload]
    if len(inputs) != 1:
        return False
    content = payload[inputs[0]]
    if isinstance(content, str):
        return True
    if not isinstance(content, list) or not content:
        return False
    for message in content:
        if not isinstance(message, dict) or set(message) - {"role", "content"}:
            return False
        if message.get("role") not in {"system", "developer", "user", "assistant"}:
            return False
        parts = message.get("content")
        if isinstance(parts, str):
            continue
        if not isinstance(parts, list) or not parts:
            return False
        if any(not isinstance(part, dict) or set(part) != {"type", "text"}
               or part["type"] not in {"text", "input_text", "output_text"}
               or not isinstance(part["text"], str) for part in parts):
            return False
    return True


def _free_text_usage(value):
    """Equal authoritative prompt/total counts prove zero generated output."""
    if not isinstance(value, dict):
        return None
    prompt, total = value.get("prompt_tokens"), value.get("total_tokens")
    if type(prompt) is int and type(total) is int and prompt >= 0 and prompt == total:
        # Reject any conflicting explicitly reported output/input counters.
        if "input_tokens" in value and (type(value["input_tokens"]) is not int or value["input_tokens"] != prompt):
            return None
        for key in ("completion_tokens", "output_tokens"):
            if key in value and (type(value[key]) is not int or value[key] != 0):
                return None
        return {"input_tokens": prompt, "output_tokens": 0}
    return None


class _RequestTiming:
    """Local boundary elapsed times, never provider-internal service time."""
    def __init__(self, clock):
        self.clock = clock
        self.started = clock()
        self.value = {"clock": "monotonic", "send_to_return_seconds": None,
                      "send_to_headers_seconds": None, "send_to_terminal_seconds": None,
                      "send_to_close_seconds": None, "terminal_event": None,
                      "close_observation": None, "state": "OPEN"}

    def returned(self, response, streaming):
        elapsed = self.clock() - self.started
        self.value["send_to_return_seconds"] = elapsed
        # Buffered Client.send includes the entire read. Do not label it headers time.
        if streaming and not response.is_stream_consumed:
            self.value["send_to_headers_seconds"] = elapsed
        if response.is_closed:
            self.value.update(send_to_close_seconds=elapsed,
                              close_observation="ALREADY_CLOSED_AT_SEND_RETURN")

    def terminal(self, event, complete):
        if self.value["terminal_event"] is None:
            self.value.update(send_to_terminal_seconds=self.clock() - self.started,
                              terminal_event=event, state="COMPLETE" if complete else "PARTIAL")

    def closed(self, succeeded):
        if self.value["close_observation"] is None:
            self.value.update(send_to_close_seconds=self.clock() - self.started,
                              close_observation="CLOSE_RETURN" if succeeded else "CLOSE_RAISED")


class _Observation:
    LIMIT = 1024 * 1024

    def __init__(self, wire, permit, response, free_text=False, model=None):
        self.wire, self.permit, self.response = wire, permit, response
        self.free_text = free_text
        self.model = model
        self.model_match = "UNKNOWN"
        self.returned_model_hashes = set()
        self.digest = hashlib.sha256()
        self.buffer = bytearray()
        self.usage = None
        self.identity = {}
        self.done = False
        self.invalid = False
        self.finished = False
        self.timing = wire.timings[permit.wire_id]
        content_type = response.headers.get("content-type", "").split(";")[0].strip()
        self.sse = content_type == "text/event-stream"
        self.encoded = response.headers.get("content-encoding", "identity") != "identity"
        self.invalid = content_type not in ({"application/json"} if free_text else {"application/json", "text/event-stream"})
        for name in ("x-request-id", "request-id", "x-amzn-requestid"):
            value = response.headers.get(name)
            if value:
                self.identity[name] = hashlib.sha256(value.encode()).hexdigest()

    def value(self, value):
        if not isinstance(value, dict):
            return
        models = [value.get("model")]
        nested_response = value.get("response")
        if isinstance(nested_response, dict):
            models.append(nested_response.get("model"))
        for returned_model in models:
            if isinstance(returned_model, str) and returned_model:
                self.returned_model_hashes.add(hashlib.sha256(returned_model.encode()).hexdigest())
                if returned_model != self.model:
                    self.model_match = "MISMATCH"
                elif self.model_match != "MISMATCH":
                    self.model_match = "MATCH"
        if isinstance(value.get("id"), str):
            self.identity["response_id"] = hashlib.sha256(value["id"].encode()).hexdigest()
        usage = (_free_text_usage if self.free_text else _usage)(value.get("usage"))
        if not self.free_text and value.get("type") == "response.completed":
            nested = value.get("response", {})
            if isinstance(nested, dict):
                usage = _usage(nested.get("usage"))
                self.done = True
        if usage is not None:
            if self.usage is not None and self.usage != usage:
                self.invalid = True
            self.usage = usage

    def feed(self, chunk):
        self.digest.update(chunk)
        if self.encoded or self.invalid:
            return
        self.buffer.extend(chunk)
        if len(self.buffer) > self.LIMIT:
            self.invalid = True
            self.buffer.clear()
            return
        if self.sse:
            # Buffer event boundaries; never prefetch or combine yielded wire chunks.
            normalized = bytes(self.buffer).replace(b"\r\n", b"\n")
            while b"\n\n" in normalized:
                event, normalized = normalized.split(b"\n\n", 1)
                data = b"\n".join(line[5:].lstrip(b" ") for line in event.split(b"\n") if line.startswith(b"data:"))
                if data == b"[DONE]":
                    self.done = True
                elif data:
                    try:
                        self.value(_json(data))
                    except (ValueError, UnicodeError):
                        self.invalid = True
            self.buffer[:] = normalized

    def finish(self, complete=False, protocol_close=False):
        if self.finished:
            return
        self.finished = True
        self.timing.terminal("EOF" if complete else ("CLOSE" if protocol_close else "STREAM_ERROR"),
                             complete or (self.sse and self.done and protocol_close))
        if complete and not self.sse and not self.invalid and not self.encoded:
            try:
                self.value(_json(bytes(self.buffer)))
            except (ValueError, UnicodeError):
                self.invalid = True
        protocol_complete = self.sse and self.done and (complete or protocol_close)
        valid = (complete or protocol_complete) and not self.invalid and not self.encoded and (not self.sse or self.done)
        status = ("error" if self.response.status_code >= 400 else "ok") if valid else "unknown"
        usage = self.usage if valid else None
        if self.model_match == "MISMATCH" and self.wire.ledger.bindings[self.model].budget in self.wire.ledger.CAPS:
            status = "unknown"  # Keep full reservation while retaining authoritative usage.
        row = self.wire.ledger.finish(self.permit, status=status, usage=usage)
        self.wire.observations.append({"wire_id": self.permit.wire_id,
            "status_code": self.response.status_code, "status": row["status"],
            "response_sha256": self.digest.hexdigest(), "complete": complete,
            "read_to_eof": complete, "protocol_complete": protocol_complete,
            "returned_model_sha256": sorted(self.returned_model_hashes), "model_match": self.model_match,
            "provider_identity_sha256": dict(self.identity), "usage": usage,
            "wire_timing": self.timing.value})
        self.buffer.clear()


class _SyncStream(httpx.SyncByteStream):
    def __init__(self, original, observation):
        self.original, self.observation = original, observation

    def __iter__(self):
        try:
            for chunk in self.original:
                self.observation.feed(chunk)
                yield chunk
        except GeneratorExit:
            self.observation.finish(protocol_close=True)
            raise
        except BaseException as failure:
            _preserve_failure(self.observation.finish, failure)
            raise
        else:
            self.observation.finish(complete=True)

    def close(self):
        try:
            self.original.close()
        except BaseException as failure:
            self.observation.timing.closed(False)
            _preserve_failure(self.observation.finish, failure)
            raise
        else:
            self.observation.timing.closed(True)
            self.observation.finish(protocol_close=True)


class _AsyncStream(httpx.AsyncByteStream):
    def __init__(self, original, observation):
        self.original, self.observation = original, observation

    async def __aiter__(self):
        try:
            async for chunk in self.original:
                self.observation.feed(chunk)
                yield chunk
        except GeneratorExit:
            self.observation.finish(protocol_close=True)
            raise
        except BaseException as failure:
            _preserve_failure(self.observation.finish, failure)
            raise
        else:
            self.observation.finish(complete=True)

    async def aclose(self):
        try:
            await self.original.aclose()
        except BaseException as failure:
            self.observation.timing.closed(False)
            _preserve_failure(self.observation.finish, failure)
            raise
        else:
            self.observation.timing.closed(True)
            self.observation.finish(protocol_close=True)


class MeteredWire:
    """Wrap only an explicitly supplied send callable; caller owns client lifecycle."""
    def __init__(self, ledger, *, input_bounds, authorizations, embedding_limits=None, rerank_limits=None, clock=time.perf_counter):
        self.ledger = ledger
        self.input_bounds = dict(input_bounds)
        self.authorizations = dict(authorizations)
        # Explicit caller-reviewed batch/UTF-8 limits; these are not token estimates.
        self.embedding_limits = {model: dict(limits) for model, limits in (embedding_limits or {}).items()}
        self.rerank_limits = {model: dict(limits) for model, limits in (rerank_limits or {}).items()}
        self.observations = []
        self.clock = clock
        self.timings = {}

    def _begin(self, request, wire_id, model, endpoint, destination, kwargs):
        if kwargs.get("follow_redirects", False) is not False or "auth" in kwargs:
            raise ReceiptError("redirect/auth override denied")
        binding = self.ledger.bindings.get(model)
        parsed = urlsplit(endpoint)
        if (binding is None or (endpoint, destination) != (binding.endpoint, binding.destination)
                or parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment
                or request.method != "POST" or str(request.url) != endpoint
                or request.headers.get("host") != parsed.netloc):
            raise ReceiptError("exact reviewed HTTPS POST route required")
        auth = self.authorizations.get(model)
        if not isinstance(auth, str) or not auth or request.headers.get("authorization") != auth:
            raise ReceiptError("exact reviewed authorization required")
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            raise ReceiptError("JSON request required")
        try:
            raw = request.content
            payload = _json(raw)
        except (httpx.RequestNotRead, ValueError, UnicodeError) as exc:
            raise ReceiptError("buffered exact JSON bytes required") from exc
        if not isinstance(payload, dict) or payload.get("model") != model:
            raise ReceiptError("exact model and text-only payload required")
        direct_responses = parsed.netloc == "api.openai.com" and parsed.path == "/v1/responses"
        judge_controls = direct_responses and model == "gpt-6-luna" and binding.budget == "gpt_judge"
        if direct_responses and not judge_controls:
            raise ReceiptError("reviewed direct gpt-6-luna Judge binding required")
        if judge_controls and (payload.get("store") is not False or payload.get("reasoning") != {"effort": "max"}):
            raise ReceiptError("direct Judge requires store=false and exact max reasoning")
        if direct_responses and (type(payload.get("max_output_tokens")) is not int or payload["max_output_tokens"] <= 0):
            raise ReceiptError("direct Judge requires positive max_output_tokens")
        embedding = model == "BAAI/bge-m3"
        rerank = model == "BAAI/bge-reranker-v2-m3"
        if embedding:
            if binding.budget != "free" or parsed.path != "/v1/embeddings":
                raise ReceiptError("reviewed free BAAI/bge-m3 embedding route required")
            self._embedding_payload(model, payload)
        elif rerank:
            if binding.budget != "free" or parsed.path != "/v1/rerank":
                raise ReceiptError("reviewed free BAAI/bge-reranker-v2-m3 rerank route required")
            self._rerank_payload(model, payload)
        elif parsed.path in {"/v1/embeddings", "/v1/rerank"} or not _text_only(payload,
                allow_disabled_thinking=(parsed.netloc == "api.siliconflow.cn"
                    and parsed.path == "/v1/chat/completions"),
                allow_judge_controls=judge_controls):
            raise ReceiptError("exact model and text-only payload required")
        cap = self.input_bounds.get(model)
        if type(cap) is not int or cap <= 0:
            raise ReceiptError("reviewed conservative per-model token cap required")
        bounds = [payload[key] for key in ("max_tokens", "max_completion_tokens", "max_output_tokens") if key in payload]
        if embedding or rerank:
            bounds = [0]  # Free attribution-only ledger accepts zero; no artificial output field.
        elif len(bounds) != 1 or type(bounds[0]) is not int or bounds[0] <= 0:
            raise ReceiptError("one actual positive output-token bound required")
        return self.ledger.begin(wire_id, model=model, endpoint=endpoint, destination=destination,
            request_bytes=raw, input_tokens_bound=cap, output_tokens_bound=bounds[0])

    def _embedding_payload(self, model, payload):
        limits = self.embedding_limits.get(model)
        if (not isinstance(limits, dict) or set(limits) != {"max_batch", "max_utf8_bytes"}
                or any(type(value) is not int or value <= 0 for value in limits.values())):
            raise ReceiptError("explicit positive embedding batch/UTF-8 size limits required")
        if (set(payload) - {"model", "input", "encoding_format"}
                or payload.get("encoding_format", "float") != "float"):
            raise ReceiptError("text-only embedding payload required; no output-token fields")
        content = payload.get("input")
        texts = [content] if isinstance(content, str) else content
        if (not isinstance(texts, list) or not texts or len(texts) > limits["max_batch"]
                or any(not isinstance(text, str) or not text for text in texts)):
            raise ReceiptError("bounded nonempty text embedding input required")
        try:
            size = sum(len(text.encode("utf-8")) for text in texts)
        except UnicodeError as exc:
            raise ReceiptError("valid UTF-8 embedding text required") from exc
        if size > limits["max_utf8_bytes"]:
            raise ReceiptError("embedding UTF-8 size exceeds reviewed limit")

    def _rerank_payload(self, model, payload):
        limits = self.rerank_limits.get(model)
        if (not isinstance(limits, dict) or set(limits) != {"max_documents", "max_utf8_bytes"}
                or any(type(value) is not int or value <= 0 for value in limits.values())):
            raise ReceiptError("explicit positive rerank document/UTF-8 size limits required")
        if set(payload) != {"model", "query", "documents", "top_n", "return_documents"}:
            raise ReceiptError("exact reviewed text-only rerank fields required")
        query, documents = payload["query"], payload["documents"]
        if (not isinstance(query, str) or not query or not isinstance(documents, list)
                or not documents or len(documents) > limits["max_documents"]
                or any(not isinstance(document, str) or not document for document in documents)):
            raise ReceiptError("bounded nonempty rerank query/documents required")
        if (type(payload["top_n"]) is not int or not 1 <= payload["top_n"] <= len(documents)
                or payload["return_documents"] is not False):
            raise ReceiptError("rerank top_n within documents and return_documents=false required")
        try:
            size = len(query.encode("utf-8")) + sum(len(document.encode("utf-8")) for document in documents)
        except UnicodeError as exc:
            raise ReceiptError("valid UTF-8 rerank text required") from exc
        if size > limits["max_utf8_bytes"]:
            raise ReceiptError("rerank UTF-8 size exceeds reviewed limit")

    def _response(self, response, permit, asynchronous, free_text=False, model=None):
        observation = _Observation(self, permit, response, free_text, model)
        if response.is_stream_consumed:
            observation.feed(response.content)
            observation.finish(complete=True)
        else:
            response.stream = (_AsyncStream if asynchronous else _SyncStream)(response.stream, observation)
        return response

    def send(self, send_callable, request, *, wire_id, model, endpoint, destination, **kwargs):
        permit = self._begin(request, wire_id, model, endpoint, destination, kwargs)
        timing = self.timings[wire_id] = _RequestTiming(self.clock)
        try:
            response = send_callable(request, **dict(kwargs, auth=None, follow_redirects=False))
        except BaseException as failure:
            timing.terminal("SEND_ERROR", False)
            _preserve_failure(lambda: self.ledger.finish(permit, status="unknown"), failure)
            raise
        timing.returned(response, kwargs.get("stream") is True)
        return self._response(response, permit, False, model in {"BAAI/bge-m3", "BAAI/bge-reranker-v2-m3"}, model)

    async def asend(self, send_callable, request, *, wire_id, model, endpoint, destination,
                    confirmed_connect_timeouts=False, **kwargs):
        permit = self._begin(request, wire_id, model, endpoint, destination, kwargs)
        timing = self.timings[wire_id] = _RequestTiming(self.clock)
        try:
            response = await send_callable(request, **dict(kwargs, auth=None, follow_redirects=False))
        except BaseException as failure:
            timing.terminal("SEND_ERROR", False)
            # Opt-in only for direct buffered async Judge requests. HTTPX defines
            # these failures before acquiring/establishing a connection, so no
            # provider request body was sent. Read/protocol failures stay unknown.
            confirmed_unsent = confirmed_connect_timeouts and isinstance(failure, (httpx.ConnectTimeout, httpx.PoolTimeout))
            finish = (lambda: self.ledger.finish(permit, status="error", usage={"input_tokens": 0, "output_tokens": 0})) if confirmed_unsent else (
                lambda: self.ledger.finish(permit, status="unknown"))
            _preserve_failure(finish, failure)
            if confirmed_unsent:
                self.observations.append({"wire_id": permit.wire_id, "status": "error",
                    "confirmed_not_executed": True, "error_type": type(failure).__name__,
                    "usage": {"input_tokens": 0, "output_tokens": 0}})
            raise
        timing.returned(response, kwargs.get("stream") is True)
        return self._response(response, permit, True, model in {"BAAI/bge-m3", "BAAI/bge-reranker-v2-m3"}, model)
