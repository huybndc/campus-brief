"""Minimal Groq client (stdlib only) for chat."""
import json
import re
import time
import urllib.error
import urllib.request

BASE = "https://api.groq.com/openai/v1"
CHAT_MODEL = "openai/gpt-oss-120b"
FALLBACK_CHAT_MODEL = "llama-3.3-70b-versatile"
KEY_COOLDOWN_SECONDS = 60
SAFE_ERR_CODE = re.compile(r"^[a-z0-9_]{2,40}$")
FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.IGNORECASE)


class GroqError(Exception):
    def __init__(self, message, status=None, code=""):
        super().__init__(message)
        self.status = status
        self.code = code


def _extract_error_code(payload):
    """Extract only a short safe alphanumeric error code (never messages, prompts, or keys)."""
    try:
        err = json.loads(payload).get("error")
        code = err.get("code") if isinstance(err, dict) else ""
    except (ValueError, AttributeError, TypeError):
        return ""
    return code if isinstance(code, str) and SAFE_ERR_CODE.match(code) else ""


def _normalize_json_reply(text):
    """Strip markdown code fences or surrounding prose when JSON mode was bypassed on retry."""
    raw = (text or "").strip()
    if not raw:
        return ""
    try:
        if isinstance(json.loads(raw), dict):
            return raw
    except ValueError:
        pass
    m = FENCE_RE.match(raw)
    if m:
        inner = m.group(1).strip()
        try:
            if isinstance(json.loads(inner), dict):
                return inner
        except ValueError:
            pass
    start, end = raw.find("{"), raw.rfind("}")
    if 0 <= start < end:
        candidate = raw[start : end + 1]
        try:
            if isinstance(json.loads(candidate), dict):
                return candidate
        except ValueError:
            pass
    return raw


def http_post(url, headers, body):
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()
    except (urllib.error.URLError, TimeoutError, OSError):
        return 599, b""


class Groq:
    def __init__(self, keys, chat_model=CHAT_MODEL, fallback_model=FALLBACK_CHAT_MODEL, transport=http_post, clock=time.time):
        seen = []
        for k in keys or ():
            if k and k not in seen:
                seen.append(k)
        self.keys = seen
        self.chat_model = chat_model
        self.fallback_model = fallback_model
        self.transport = transport
        self.clock = clock
        self._cooldowns = {}

    def _ordered_key_indices(self):
        now = self.clock()
        ready = [i for i in range(len(self.keys)) if self._cooldowns.get(i, 0) <= now]
        cooling = [i for i in range(len(self.keys)) if self._cooldowns.get(i, 0) > now]
        return ready + cooling

    def _post(self, path, content_type, body):
        if not self.keys:
            raise GroqError("Chưa có khoá Groq")
        status, code = None, ""
        for idx in self._ordered_key_indices():
            key = self.keys[idx]
            headers = {"Authorization": f"Bearer {key}", "Content-Type": content_type, "User-Agent": "campus-brief/0.1"}
            status, payload = self.transport(BASE + path, headers, body)
            if status == 200:
                try:
                    return json.loads(payload)
                except ValueError:
                    raise GroqError("Groq trả về dữ liệu không đọc được", status=200) from None
            code = _extract_error_code(payload)
            if status == 400:
                # 400 is a request/schema error: trying other keys with the exact same payload only adds latency.
                break
            if status == 429:
                self._cooldowns[idx] = self.clock() + KEY_COOLDOWN_SECONDS
            elif status in (401, 403):
                self._cooldowns[idx] = self.clock() + KEY_COOLDOWN_SECONDS * 5
        # The provider's full message is dropped on purpose: it can echo request details or keys.
        detail = f"mã {status}, {code}" if code else f"mã {status}"
        raise GroqError(f"Groq không phản hồi ({detail})", status=status, code=code)

    def _chat_once(self, model, messages, use_json_mode=True):
        payload = {
            "model": model,
            "messages": messages,
            "temperature": 0.6,
            "max_completion_tokens": 1500,
        }
        if use_json_mode:
            payload["response_format"] = {"type": "json_object"}
        if "gpt-oss" in model:
            payload["reasoning_effort"] = "low"
        result = self._post("/chat/completions", "application/json", json.dumps(payload).encode())
        try:
            answer = (result["choices"][0]["message"]["content"] or "").strip()
        except (KeyError, IndexError, TypeError):
            answer = ""
        if not answer:
            raise GroqError("Groq không trả lời")
        return answer if use_json_mode else _normalize_json_reply(answer)

    def chat(self, messages):
        last_err = None
        try:
            return self._chat_once(self.chat_model, messages, use_json_mode=True)
        except GroqError as err:
            last_err = err
            if err.status == 400:
                try:
                    return self._chat_once(self.chat_model, messages, use_json_mode=False)
                except GroqError as retry_err:
                    last_err = retry_err
        # If the primary model still fails (400/429/5xx) and we have a fallback model, switch automatically.
        if self.fallback_model and self.fallback_model != self.chat_model and last_err.status not in (None, 401, 403):
            try:
                return self._chat_once(self.fallback_model, messages, use_json_mode=True)
            except GroqError as fb_err:
                if fb_err.status == 400:
                    try:
                        return self._chat_once(self.fallback_model, messages, use_json_mode=False)
                    except GroqError:
                        pass
        raise last_err
