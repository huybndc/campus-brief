"""Gemini API client (stdlib only).

Text only: every message must be a plain string and every part sent is {"text": ...}.
Keys go in the x-goog-api-key header, never in a URL, a log line or an error message.
"""
import json
import time
import urllib.error
import urllib.request

from .groq import GroqError, _normalize_json_reply

BASE = "https://generativelanguage.googleapis.com/v1beta/models/"
# A missing model (404) moves to the next one.
MODELS = ("gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash")
KEY_COOLDOWN_SECONDS = 60
MODEL_USED_UP_SECONDS = 300
MODEL_HANG_SECONDS = 120
TIMEOUT_SECONDS = 15
SEARCH_OFF_SECONDS = 3600
NO_SEARCH_NOTE = "Không tra được web lúc này."
ROLES = {"user": "user", "assistant": "model"}


def http_post(url, headers, body, timeout=TIMEOUT_SECONDS):
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()
    except (urllib.error.URLError, TimeoutError, OSError):
        return 599, b""


class GeminiError(GroqError):
    pass


def _contents(messages):
    """Split chat messages into (system text, Gemini contents). Anything but plain text is refused."""
    if not isinstance(messages, list) or not messages:
        raise GeminiError("Gemini cần ít nhất một câu hỏi")
    system, contents = [], []
    for msg in messages:
        if not isinstance(msg, dict) or set(msg) - {"role", "content"}:
            raise GeminiError("Gemini chỉ nhận chữ")
        role, content = msg.get("role"), msg.get("content")
        if not isinstance(content, str):
            raise GeminiError("Gemini chỉ nhận chữ")
        if role == "system":
            system.append(content)
        elif role in ROLES:
            if contents and contents[-1]["role"] == ROLES[role]:  # Gemini wants turns to alternate
                contents[-1]["parts"][0]["text"] += "\n" + content
            else:
                contents.append({"role": ROLES[role], "parts": [{"text": content}]})
        else:
            raise GeminiError("Gemini chỉ nhận chữ")
    if not contents:
        raise GeminiError("Gemini cần ít nhất một câu hỏi")
    return "\n\n".join(system), contents


def build_payload(messages, search=False, json_mode=True, max_tokens=2048):
    system, contents = _contents(messages)
    tools = [{"google_search": {}}] if search else []
    config = {"temperature": 0.4, "maxOutputTokens": max_tokens}
    if json_mode and not tools:
        config["responseMimeType"] = "application/json"
    body = {"contents": contents, "generationConfig": config}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    if tools:
        body["tools"] = tools
    return body


class GeminiClient:
    kind = "gemini"
    label = "Gemini API"
    long_context = True  # the router may hand over weeks of history instead of the last few turns

    def __init__(self, keys, models=MODELS, transport=http_post, clock=time.monotonic):
        self.keys = [k.strip() for k in keys if isinstance(k, str) and k.strip()]
        self.models = tuple(models)
        self.transport = transport
        self.clock = clock
        self._rest_until = {}
        self._model_rest_until = {}
        self._next = 0
        self._search_off_until = 0
        self.last_sources = []

    @property
    def search_available(self):
        return self.clock() >= self._search_off_until

    @property
    def enabled(self):
        return bool(self.keys)

    @property
    def model(self):
        return self.models[0] if self.models else ""

    def _ready_keys(self):
        now = self.clock()
        order = self.keys[self._next:] + self.keys[: self._next]
        ready = [k for k in order if self._rest_until.get(k, 0) <= now]
        return ready or order

    def _ready_models(self):
        now = self.clock()
        ready = [m for m in self.models if self._model_rest_until.get(m, 0) <= now]
        return ready or list(self.models)

    def _send(self, body, rest_keys=True):
        if not self.enabled:
            raise GeminiError("Chưa có key Gemini")
        data = json.dumps(body).encode()
        last = 0
        for model in self._ready_models():
            for key in self._ready_keys():
                headers = {"Content-Type": "application/json", "x-goog-api-key": key, "User-Agent": "campus-brief/0.1"}
                status, raw = self.transport(f"{BASE}{model}:generateContent", headers, data)
                last = status
                if status == 200:
                    self._next = self.keys.index(key)
                    try:
                        return json.loads(raw)
                    except ValueError:
                        raise GeminiError("Gemini trả lời không đọc được") from None
                if status in (401, 403, 429):  # this key is limited or refused: let it rest, try the next
                    if rest_keys:  # a refused search says nothing about the key's plain quota
                        self._rest_until[key] = self.clock() + KEY_COOLDOWN_SECONDS * (10 if status != 429 else 1)
                    continue
                if status == 599 and rest_keys:  # hung past the timeout (or offline)
                    self._model_rest_until[model] = self.clock() + MODEL_HANG_SECONDS
                break  # 404 (model gone), 400, 5xx or offline: the next model, same keys
            else:
                if rest_keys:  # every key refused this model
                    self._model_rest_until[model] = self.clock() + MODEL_USED_UP_SECONDS
        raise GeminiError(f"Gemini không phản hồi (mã {last})", status=last)

    def _searched(self, messages, **kw):
        """Answer with Google Search, or None when search is refused (then it rests for an hour)."""
        if not self.search_available:
            return None
        try:
            return self._answer(build_payload(messages, search=True, **kw), rest_keys=False)
        except GeminiError as err:
            if err.status not in (400, 403, 429):
                raise
            self._search_off_until = self.clock() + SEARCH_OFF_SECONDS
            return None

    def _answer(self, body, rest_keys=True):
        data = self._send(body, rest_keys=rest_keys)
        try:
            cand = data["candidates"][0]
            parts = cand.get("content", {}).get("parts", [])
        except (KeyError, IndexError, TypeError, AttributeError):
            raise GeminiError("Gemini không trả lời") from None
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")).strip()
        chunks = (cand.get("groundingMetadata") or {}).get("groundingChunks") or []
        sources = []
        for chunk in chunks:
            title = ((chunk or {}).get("web") or {}).get("title") or ""
            if title and title not in sources:
                sources.append(title[:60])
        self.last_sources = sources
        if not text:
            raise GeminiError("Gemini không trả lời")
        return text

    def chat(self, messages, search=False):
        """Single chat turn returning a JSON object string."""
        self.last_sources = []
        text = self._searched(messages) if search else None
        if text is None:
            if search:
                messages = list(messages) + [{"role": "system", "content": NO_SEARCH_NOTE}]
            text = self._answer(build_payload(messages))
        fixed = _normalize_json_reply(text)
        try:
            if isinstance(json.loads(fixed), dict):
                return fixed
        except ValueError:
            pass
        return json.dumps({"say": text, "action": None}, ensure_ascii=False)

    def ask(self, prompt, system="", search=False, max_tokens=2048):
        """One plain-text question. With search=True and search refused it raises: no made-up news."""
        self.last_sources = []
        messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
        if search:
            text = self._searched(messages, json_mode=False, max_tokens=max_tokens)
            if text is None:
                raise GeminiError("Gemini chưa tra được web (gói miễn phí)")
            return text
        return self._answer(build_payload(messages, json_mode=False, max_tokens=max_tokens))
