import json
import os
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from glm_credentials import read_glm_key


class AIError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


GLM_MODEL = "glm-5.3-flash"
PRESETS = {
    "glm": ("https://api.z.ai/api/paas/v4", "ZAI_API_KEY"),
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "deepseek": ("https://api.deepseek.com", "DEEPSEEK_API_KEY"),
    "mistral": ("https://api.mistral.ai/v1", "MISTRAL_API_KEY"),
    "anthropic": ("https://api.anthropic.com/v1", "ANTHROPIC_API_KEY"),
    "ollama": ("http://127.0.0.1:11434/v1", "OLLAMA_API_KEY"),
}
PROVIDERS = ("auto", *PRESETS, "custom")


@dataclass(frozen=True)
class AISettings:
    provider: str = "auto"
    model: str | None = None


def glm_key():
    try:
        return read_glm_key()
    except (OSError, ValueError):
        raise AIError("Не удалось прочитать ключ GLM из хранилища Windows.") from None


def api_settings(settings):
    provider = settings.provider
    model = settings.model or os.getenv("MOODLE_AI_MODEL")
    override_key = os.getenv("MOODLE_AI_API_KEY")
    override_url = os.getenv("MOODLE_AI_BASE_URL")
    if provider == "auto":
        if override_key:
            model = model or GLM_MODEL
            default = "glm" if model.lower().startswith("glm-") else "openai"
            return default, model, override_url or PRESETS[default][0], override_key
        if model and not model.lower().startswith("glm-") and os.getenv("OPENAI_API_KEY"):
            return "openai", model, PRESETS["openai"][0], os.getenv("OPENAI_API_KEY")
        provider = "glm"
        if model and not model.lower().startswith("glm-"):
            model = None
    if provider == "custom":
        if not (override_url and override_key):
            raise AIError("Для custom нужны MOODLE_AI_BASE_URL и MOODLE_AI_API_KEY.")
        base, key = override_url, override_key
    else:
        base, key_variable = PRESETS[provider]
        key = os.getenv(key_variable) or override_key
        if provider == "glm":
            model = model or GLM_MODEL
            key = key or glm_key()
        elif provider == "ollama":
            key = key or "ollama"
        if not key:
            suffix = " или --set-glm-key" if provider == "glm" else ""
            raise AIError(f"Для {provider} задайте {key_variable}{suffix}.")
    if not model:
        raise AIError(f"Для {provider} укажите модель через --model.")
    return provider, model, base, key


def ask_ai(system, prompt, *, settings=AISettings(), max_tokens=None):
    provider, model, base, key = api_settings(settings)
    base = base.rstrip("/")
    try:
        endpoint = urlsplit(base)
    except ValueError:
        raise AIError("Адрес API ИИ задан неверно.") from None
    loopback = endpoint.hostname in {"127.0.0.1", "localhost", "::1"}
    if (
        (endpoint.scheme != "https" and not (endpoint.scheme == "http" and loopback))
        or not endpoint.hostname or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment
    ):
        raise AIError("Адрес API должен использовать HTTPS. Локальному серверу доступен HTTP на loopback.")
    messages = [{"role": "user", "content": prompt}]
    payload = {"model": model, "messages": messages}
    headers = {"Content-Type": "application/json"}
    if provider == "anthropic":
        path = "/messages"
        payload.update(system=system, max_tokens=max_tokens or 4096)
        headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
    else:
        path = "/chat/completions"
        messages.insert(0, {"role": "system", "content": system})
        if max_tokens is not None:
            limit = "max_completion_tokens" if provider == "openai" else "max_tokens"
            payload[limit] = max_tokens
        headers["Authorization"] = f"Bearer {key}"
    request = Request(base + path, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with build_opener(NoRedirect()).open(request, timeout=120) as response:
            result = json.load(response)
        if provider == "anthropic":
            answer = "\n".join(part["text"] for part in result["content"] if part["type"] == "text")
            reason = result.get("stop_reason")
        else:
            choice = result["choices"][0]
            answer = choice["message"]["content"]
            reason = choice.get("finish_reason")
        if reason in {"length", "max_tokens", "content_filter", "refusal"} or not isinstance(answer, str) or not answer.strip():
            raise AIError("ИИ вернул пустой, заблокированный или незавершённый текст.")
        return answer.strip()
    except HTTPError as exc:
        raise AIError(f"Ошибка API {provider} (HTTP {exc.code}).") from None
    except (URLError, OSError, ValueError, KeyError, IndexError, TypeError):
        raise AIError(f"Не удалось получить текстовый ответ от {provider}.") from None
