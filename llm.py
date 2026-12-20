"""Minimal OpenAI-compatible chat client for LM Studio. Stdlib only, no pip installs.

Supports streaming (token-by-token) responses so the UI can show text live and
cancel a reply immediately.
"""

import codecs
import json
import socket
import urllib.error
import urllib.parse
import urllib.request
import uuid


class StreamAborted(Exception):
    """Raised when the caller asked to stop a streaming response."""


def _normalize_base_url(base_url):
    """Map 'localhost' to 127.0.0.1: some Python builds fail DNS for 'localhost'."""
    parts = urllib.parse.urlsplit(base_url)
    if parts.hostname == "localhost":
        host = "127.0.0.1"
    else:
        host = parts.netloc
    if parts.port and not host.endswith(f":{parts.port}"):
        host = f"{host}:{parts.port}"
    return urllib.parse.urlunsplit((parts.scheme, host, parts.path, "", ""))


class LLM:
    def __init__(self, base_url="http://localhost:1234/v1", model="qwen3.8-27b-mlx"):
        self.base_url = _normalize_base_url(base_url).rstrip("/")
        self.model = model

    # ---- transport -------------------------------------------------------
    def _open(self, payload, timeout=600):
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")[:500]
            raise RuntimeError(f"LLM HTTP {e.code}: {body}") from e
        except urllib.error.URLError as e:
            raise RuntimeError(
                f"Cannot reach LM Studio at {self.base_url}. "
                "Start the server first (LM Studio: Developer tab -> Start Server)."
            ) from e

    def _payload(self, messages, tools, temperature, stream):
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if stream:
            payload["stream"] = True
        return payload

    # ---- non-streaming (kept for callers that just want one reply) -------
    def chat(self, messages, tools=None, temperature=0.2):
        """Send a chat completion request; return the raw response dict."""
        with self._open(self._payload(messages, tools, temperature, False)) as resp:
            return json.loads(resp.read().decode())

    def message(self, messages, tools=None, temperature=0.2):
        """Convenience: return the assistant message dict (content + tool_calls)."""
        data = self.chat(messages, tools=tools, temperature=temperature)
        return data["choices"][0]["message"]

    # ---- streaming -------------------------------------------------------
    def stream_message(self, messages, tools=None, temperature=0.2,
                       should_stop=None, on_response=None):
        """Stream one assistant reply.

        This is a generator: it yields delta events
        ``{"type": "text_delta", "text": ...}`` / ``{"type": "reasoning_delta", ...}``
        and returns the fully assembled assistant message dict.

        ``should_stop`` is polled while waiting for data, so a cancel takes
        effect within a fraction of a second even while the model is still
        thinking. ``on_response(resp)`` lets the caller close the connection
        from another thread for an even faster abort.
        """
        payload = self._payload(messages, tools, temperature, True)
        resp = self._open(payload)
        if on_response:
            try:
                on_response(resp)
            except Exception:
                pass
        if should_stop and should_stop():
            try:
                resp.close()
            except Exception:
                pass
            raise StreamAborted()

        content = []
        reasoning = []
        tool_calls = {}
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        buf = ""

        try:
            while True:
                if should_stop and should_stop():
                    raise StreamAborted()
                try:
                    chunk = resp.read1(4096)
                except Exception as e:
                    if should_stop and should_stop():
                        raise StreamAborted() from e
                    raise RuntimeError(f"Lost connection to LM Studio: {e}") from e
                if not chunk:
                    if should_stop and should_stop():
                        raise StreamAborted()
                    break
                buf += decoder.decode(chunk)
                done = False
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        done = True
                        break
                    try:
                        obj = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(obj, dict) and obj.get("error"):
                        err = obj["error"]
                        msg = err.get("message") if isinstance(err, dict) else str(err)
                        raise RuntimeError(f"LLM error: {msg}")
                    choices = obj.get("choices") if isinstance(obj, dict) else None
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}

                    r = delta.get("reasoning_content") or delta.get("reasoning")
                    if r:
                        reasoning.append(r)
                        yield {"type": "reasoning_delta", "text": r}

                    c = delta.get("content")
                    if c:
                        content.append(c)
                        yield {"type": "text_delta", "text": c}

                    for tc in delta.get("tool_calls") or []:
                        idx = tc.get("index", 0)
                        slot = tool_calls.setdefault(
                            idx,
                            {"id": "", "type": "function",
                             "function": {"name": "", "arguments": ""}},
                        )
                        if tc.get("id"):
                            slot["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            slot["function"]["name"] += fn["name"]
                        if fn.get("arguments"):
                            slot["function"]["arguments"] += fn["arguments"]
                if done:
                    break
        finally:
            try:
                resp.close()
            except Exception:
                pass

        msg = {"role": "assistant", "content": "".join(content)}
        if reasoning:
            msg["reasoning_content"] = "".join(reasoning)
        calls = [tool_calls[i] for i in sorted(tool_calls)
                 if tool_calls[i]["function"].get("name") or tool_calls[i].get("id")]
        if calls:
            for call in calls:
                if not call.get("id"):
                    call["id"] = "call_" + uuid.uuid4().hex[:12]
                call["type"] = "function"
            msg["tool_calls"] = calls
        return msg
