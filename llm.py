"""Minimal OpenAI-compatible chat client for LM Studio. Stdlib only, no pip installs."""

import json
import urllib.error
import urllib.parse
import urllib.request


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

    def chat(self, messages, tools=None, temperature=0.2):
        """Send a chat completion request; return the raw response dict."""
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=600) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")[:500]
            raise RuntimeError(f"LLM HTTP {e.code}: {body}") from e
        except urllib.error.URLError as e:
            raise RuntimeError(
                f"Cannot reach LM Studio at {self.base_url}. "
                "Start the server first (LM Studio: Developer tab -> Start Server)."
            ) from e

    def message(self, messages, tools=None, temperature=0.2):
        """Convenience: return the assistant message dict (content + tool_calls)."""
        data = self.chat(messages, tools=tools, temperature=temperature)
        return data["choices"][0]["message"]
