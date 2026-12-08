"""The catalogue of LLM providers an organization can pick from, and their model lists.

Every provider here speaks the same protocol — an OpenAI-compatible
`/chat/completions` — so the catalogue is data rather than code: an address, and
the few places where a provider differs from the protocol's letter. `custom` is
the same protocol at an address the organization types itself: a local model, a
gateway, a provider not listed.

The address of a listed provider is taken from here and never from the client:
the key an owner enters for OpenRouter must go to OpenRouter, whatever the form
was made to send.

What is deliberately absent: providers whose native API is a different protocol.
Their models are reached through an aggregator in this list, and a second
protocol is a second implementation of `LlmProvider`, not a row here.
"""

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from app.ai.provider import LlmError, opener, refusal
from app.config import get_settings
from app.models import LlmProviderKind

#: The ceiling on a model list's body. An aggregator lists hundreds of models
#: with descriptions — about a megabyte; an answer several times that is not a
#: model list.
_MAX_LIST_BYTES = 8_000_000
#: The ceiling on the models handed to the screen: a choice out of thousands is
#: not a choice, and the field takes a typed name regardless.
_MAX_MODELS = 2000


@dataclass(frozen=True)
class ProviderSpec:
    kind: LlmProviderKind
    #: The proper name, as the provider writes it. Not translated, hence here
    #: rather than in the dictionaries; `custom` has no name and is named by the
    #: screen.
    name: str
    #: What `/chat/completions` and `/models` are appended to. None — typed by
    #: the organization.
    base_url: str | None
    #: Query of the model list request.
    models_query: dict[str, str] = field(default_factory=dict)
    #: Fields added to every completion request.
    extra_body: dict = field(default_factory=dict)


CATALOG: dict[LlmProviderKind, ProviderSpec] = {
    spec.kind: spec
    for spec in (
        ProviderSpec(
            LlmProviderKind.OPENROUTER,
            "OpenRouter",
            "https://openrouter.ai/api/v1",
            # An aggregator routes one model name to several upstreams, and not
            # all of them honour a response schema. The list is narrowed to the
            # models that do, and every request demands an upstream that
            # supports each parameter sent — without it the schema is silently
            # dropped and the answer comes back as prose.
            models_query={"supported_parameters": "structured_outputs"},
            extra_body={"provider": {"require_parameters": True}},
        ),
        ProviderSpec(LlmProviderKind.OPENAI, "OpenAI", "https://api.openai.com/v1"),
        ProviderSpec(
            LlmProviderKind.GOOGLE,
            "Google Gemini",
            "https://generativelanguage.googleapis.com/v1beta/openai",
        ),
        ProviderSpec(LlmProviderKind.GROQ, "Groq", "https://api.groq.com/openai/v1"),
        ProviderSpec(LlmProviderKind.MISTRAL, "Mistral", "https://api.mistral.ai/v1"),
        ProviderSpec(LlmProviderKind.XAI, "xAI", "https://api.x.ai/v1"),
        ProviderSpec(LlmProviderKind.CUSTOM, "", None),
    )
}


def resolve_base_url(kind: LlmProviderKind, typed: str) -> str:
    """The address requests go to: the catalogue's, or the typed one for `custom`."""
    listed = CATALOG[kind].base_url
    if listed is not None:
        return listed
    typed = typed.strip().rstrip("/")
    if not typed:
        raise LlmError("llm_url_invalid", "адрес LLM не задан")
    return typed


def list_models(kind: LlmProviderKind, base_url: str, api_key: str) -> list[dict]:
    """The provider's models as `{"id", "name"}`, sorted by name.

    `GET <base>/models` is part of the same protocol, but an optional part: a
    local server may not have it. That is a code of its own, because the remedy
    is its own — type the model's name by hand.
    """
    from app.ai.netguard import ensure_public_https

    spec = CATALOG[kind]
    url = base_url.rstrip("/") + "/models"
    if spec.models_query:
        url += "?" + urllib.parse.urlencode(spec.models_query)
    ensure_public_https(url)
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}"})
    try:
        with opener.open(request, timeout=get_settings().ai_request_timeout) as response:
            raw = response.read(_MAX_LIST_BYTES + 1)
    except urllib.error.HTTPError as error:
        if error.code in (404, 405):
            raise LlmError("llm_models_unavailable", "у адреса нет списка моделей") from error
        raise refusal(error.code) from error
    except (urllib.error.URLError, OSError) as error:
        raise LlmError("llm_unreachable", str(error)) from error

    if len(raw) > _MAX_LIST_BYTES:
        raise LlmError("llm_models_unavailable", "список моделей слишком велик")
    try:
        entries = json.loads(raw)["data"]
        models = [
            {"id": str(entry["id"]), "name": str(entry.get("name") or entry["id"])}
            for entry in entries
        ]
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError) as error:
        raise LlmError("llm_models_unavailable", "список моделей не разобрать") from error
    models.sort(key=lambda model: model["name"].lower())
    return models[:_MAX_MODELS]
