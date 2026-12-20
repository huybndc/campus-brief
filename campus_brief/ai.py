"""Unified AI translator adapters (stdlib only): Gemini -> Groq -> OpenAI-compatible -> CLI agent."""

import json
import shlex
import subprocess
import urllib.error
import urllib.request

from .gemini import GeminiClient, http_post
from .groq import Groq, _normalize_json_reply


class GroqAskAdapter:
    """Wrap `Groq` chat client with `.ask(prompt, system=..., max_tokens=...)`."""

    def __init__(self, groq_client):
        self.client = groq_client

    @property
    def enabled(self):
        return bool(self.client and self.client.keys)

    def ask(self, prompt, *, system="", max_tokens=1024):
        msgs = []
        if system:
            msgs.append({"role": "system", "content": system})
        msgs.append({"role": "user", "content": prompt})
        return _normalize_json_reply(self.client.chat(msgs))


class OpenAICompatClient:
    """Minimal stdlib OpenAI-compatible `/chat/completions` client (OpenAI, OpenRouter, DeepSeek, Ollama)."""

    def __init__(self, base_url, api_key="", model="", *, timeout=60, transport=None):
        self.base_url = (base_url or "").strip().rstrip("/")
        self.api_key = (api_key or "").strip()
        self.model = (model or "").strip()
        self.timeout = timeout
        self.transport = transport

    @property
    def enabled(self):
        return bool(self.base_url.startswith(("http://", "https://")) and self.model)

    def ask(self, prompt, *, system="", max_tokens=1024):
        url = self.base_url if self.base_url.endswith("/chat/completions") else f"{self.base_url}/chat/completions"
        msgs = []
        if system:
            msgs.append({"role": "system", "content": system})
        msgs.append({"role": "user", "content": prompt})
        body = json.dumps(
            {"model": self.model, "messages": msgs, "temperature": 0.3, "max_tokens": max_tokens},
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {"Content-Type": "application/json", "User-Agent": "campus-brief/0.1"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if self.transport is not None:
            status, raw = self.transport(url, headers, body)
        else:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    status, raw = resp.status, resp.read()
            except urllib.error.HTTPError as err:
                status, raw = err.code, err.read()
        if status != 200:
            raise RuntimeError(f"OpenAI-compatible API HTTP {status}")
        data = json.loads((raw or b"").decode("utf-8", "replace"))
        text = data["choices"][0]["message"]["content"]
        return _normalize_json_reply(text)


class CliAgentClient:
    """Run a local CLI agent command (e.g. `claude -p`, `codex exec`, `gemini -p`) receiving prompt on stdin."""

    def __init__(self, command, *, timeout=90, run_fn=subprocess.run):
        self.command = (command or "").strip()
        self.timeout = timeout
        self.run_fn = run_fn

    @property
    def enabled(self):
        return bool(self.command)

    def ask(self, prompt, *, system="", max_tokens=1024):
        full_prompt = f"{system}\n\n{prompt}" if system else prompt
        argv = shlex.split(self.command)
        proc = self.run_fn(
            argv,
            input=full_prompt,
            capture_output=True,
            text=True,
            timeout=self.timeout,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"CLI agent exited with code {proc.returncode}")
        return _normalize_json_reply(proc.stdout or "")


class FallbackTranslator:
    """Try configured AI translators in priority order until one returns a non-empty reply."""

    def __init__(self, providers):
        self.providers = [p for p in (providers or ()) if getattr(p, "enabled", True)]

    @property
    def enabled(self):
        return bool(self.providers)

    def ask(self, prompt, *, system="", max_tokens=1024):
        last_err = None
        for p in self.providers:
            try:
                reply = p.ask(prompt, system=system, max_tokens=max_tokens)
                if reply:
                    return reply
            except Exception as err:
                last_err = err
        if last_err is not None:
            raise last_err
        return ""


def build_translator(env, *, timeout=90):
    """Build primary translator from `.env` in order: Gemini -> Groq -> OpenAI-compatible -> CLI agent."""
    providers = []

    gemini = GeminiClient(
        [env.get("GEMINI_API_KEY"), env.get("GEMINI_API_KEY_2")],
        transport=lambda url, headers, body: http_post(url, headers, body, timeout=timeout),
    )
    if gemini.enabled:
        providers.append(gemini)

    groq = Groq([k for k in (env.get("GROQ_API_KEY"), env.get("GROQ_API_KEY_2")) if k])
    if groq.keys:
        providers.append(GroqAskAdapter(groq))

    openai_compat = OpenAICompatClient(
        env.get("OPENAI_BASE_URL") or "",
        api_key=env.get("OPENAI_API_KEY") or "",
        model=env.get("OPENAI_MODEL") or "",
        timeout=timeout,
    )
    if openai_compat.enabled:
        providers.append(openai_compat)

    cli_agent = CliAgentClient(env.get("AI_CLI_CMD") or "", timeout=timeout)
    if cli_agent.enabled:
        providers.append(cli_agent)

    if not providers:
        return None
    if len(providers) == 1:
        return providers[0]
    return FallbackTranslator(providers)
