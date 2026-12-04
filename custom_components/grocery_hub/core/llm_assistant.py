"""Local OpenAI-compatible LLM assistant for ambiguous flows & strict checking (INV-6, NFR-3)."""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, runtime_checkable

from .http_client import post_json_oneshot
from .invariants import validate_llm_output
from .secrets import RedactingLogFilter, redact_text
from .units import format_offer_price, normalize_text

if TYPE_CHECKING:
    from .matcher import GrocyProduct
    from .models import Demand, Offer, Option, PurchasePlan

_LOGGER = logging.getLogger(__name__)
if not any(isinstance(f, RedactingLogFilter) for f in _LOGGER.filters):
    _LOGGER.addFilter(RedactingLogFilter())

type LlmMessageIntent = Literal["shopping_list", "choice_reply", "small_talk", "cart_command"]
type LlmGrocyAction = Literal["select", "ask_owner", "none"]
type LlmMatchVerdict = Literal["accept", "reject", "ask_owner"]
type LlmAuditSeverity = Literal["error", "warning"]

_VALID_INTENTS: Final[frozenset[str]] = frozenset(
    {"shopping_list", "choice_reply", "small_talk", "cart_command"}
)
_VALID_GROCY_ACTIONS: Final[frozenset[str]] = frozenset({"select", "ask_owner", "none"})
_VALID_MATCH_VERDICTS: Final[frozenset[str]] = frozenset({"accept", "reject", "ask_owner"})
_VALID_AUDIT_SEVERITIES: Final[frozenset[str]] = frozenset({"error", "warning"})

_JSON_FENCE_RE: Final[re.Pattern[str]] = re.compile(
    r"```(?:json)?\s*(\{.*\})\s*```",
    re.DOTALL | re.IGNORECASE,
)

# Static shared system prompt kept well under 2,048 tokens so BOTH Gemma 4 SWA
# and Qwen3.6 DeltaNet checkpoints preserve 100% KV-cache reuse (/mnt/2tbsmall/localllm/).
SYSTEM_PROMPT_GROCERY_ES: Final[str] = (
    "Eres el verificador semántico de Grocery Hub en español colombiano (Medellín). "
    "Responde SIEMPRE con UN único objeto JSON compacto en una línea, con `reason` breve "
    "(<=10 palabras; '' si es small_talk, accept o approved_ok=true).\n"
    "Reglas estrictas:\n"
    "1. Nunca inventes precios, contraseñas, tokens, cookies, tarjetas ni pagos.\n"
    "2. parse_message: clasifica intent en "
    "'shopping_list'|'choice_reply'|'small_talk'|'cart_command'.\n"
    "   - Si nombra productos concretos para pedir/agregar (incluso con verbos como 'agrega' o "
    "'pon'), es 'shopping_list' con items=[{raw_text, qty, unit, attributes}].\n"
    "   - Usa 'cart_command' solo para ordenar llenar/confirmar el carrito sin listar productos "
    "nuevos.\n"
    "   - Si hay pending_question y elige una opción -> 'choice_reply' con choice_id exacto.\n"
    "   - Saludos, agradecimientos o charla sin compra -> 'small_talk' (items=[]).\n"
    "3. disambiguate_grocy: compara demand contra candidates.\n"
    "   - Si exactamente un candidato coincide por uso, cuarto, tamaño, formato o género -> "
    "action='select', grocy_product_id.\n"
    "   - Usa 'ask_owner' (con suggested_question) solo si varios candidatos siguen aplicando por "
    "igual.\n"
    "   - Si ninguno coincide -> action='none', grocy_product_id=null.\n"
    "4. check_offer: compara demand/producto objetivo contra offer.\n"
    "   - Si product_lock='type_locked' o required_attributes exige formato/talla/grado "
    "y la oferta lo omite o usa otro incompatible (gramos/crema/spray/barra vs ml/roll-on, "
    "esparcible vs bloque, AA vs AAA, género distinto, tamaño/capacidad distinta), "
    "verdict='reject'.\n"
    "   - Usa 'ask_owner' solo ante duda genuina; 'accept' si cumple todo.\n"
    "5. audit_plan: audita cada línea elegida contra su pedido.\n"
    "   - Si brand_policy='brand_agnostic', cualquier marca es válida.\n"
    "   - Reporta issues solo por producto distinto, brand_locked violado o "
    "atributo/formato/talla incompatibles; si todo coincide -> approved_ok=true, issues=[]."
)

_SCHEMA_PARSE_MESSAGE: Final[dict[str, Any]] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["intent", "choice_id", "items", "reason"],
    "properties": {
        "intent": {
            "type": "string",
            "enum": ["shopping_list", "choice_reply", "small_talk", "cart_command"],
        },
        "choice_id": {"type": ["string", "null"]},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["raw_text", "qty", "unit", "attributes"],
                "properties": {
                    "raw_text": {"type": "string"},
                    "qty": {"type": "number"},
                    "unit": {"type": ["string", "null"]},
                    "attributes": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        "reason": {"type": "string"},
    },
}

_SCHEMA_DISAMBIGUATE_GROCY: Final[dict[str, Any]] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["action", "grocy_product_id", "reason", "suggested_question"],
    "properties": {
        "action": {"type": "string", "enum": ["select", "ask_owner", "none"]},
        "grocy_product_id": {"type": ["integer", "null"]},
        "reason": {"type": "string"},
        "suggested_question": {"type": ["string", "null"]},
    },
}

_SCHEMA_CHECK_OFFER: Final[dict[str, Any]] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["verdict", "confidence", "reason"],
    "properties": {
        "verdict": {"type": "string", "enum": ["accept", "reject", "ask_owner"]},
        "confidence": {"type": "number"},
        "reason": {"type": "string"},
    },
}

_SCHEMA_AUDIT_PLAN: Final[dict[str, Any]] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["approved_ok", "issues", "summary"],
    "properties": {
        "approved_ok": {"type": "boolean"},
        "issues": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["demand_id", "merchant_id", "sku", "severity", "reason"],
                "properties": {
                    "demand_id": {"type": "string"},
                    "merchant_id": {"type": "string"},
                    "sku": {"type": "string"},
                    "severity": {"type": "string", "enum": ["error", "warning"]},
                    "reason": {"type": "string"},
                },
            },
        },
        "summary": {"type": "string"},
    },
}


def _compact_dict(data: Mapping[str, Any]) -> dict[str, Any]:
    """Omit null, empty, and default-False fields to minimize uncached input tokens."""
    out: dict[str, Any] = {}
    for key, val in data.items():
        if val is None or val == "" or val == [] or val == () or val is False:
            continue
        out[key] = val
    return out

# (url, headers, json_payload, timeout_s) -> (status_code, decoded_json)
type LlmJsonTransport = Callable[
    [str, Mapping[str, str], Mapping[str, Any], float],
    Awaitable[tuple[int, Mapping[str, Any]]],
]


@dataclass(frozen=True, slots=True)
class LocalLlmConfig:
    """Configuration for a LAN OpenAI-compatible LLM inference server."""

    endpoint: str
    model: str = "default"
    timeout_s: float = 20.0
    max_tokens: int = 384
    temperature: float = 0.0
    strict_plan_audit: bool = True
    use_json_schema: bool = True

    def __post_init__(self) -> None:
        cleaned = self.endpoint.strip().rstrip("/")
        if not cleaned.startswith(("http://", "https://")):
            raise ValueError(
                f"LocalLlmConfig.endpoint must start with http(s)://, got {self.endpoint!r}"
            )
        object.__setattr__(self, "endpoint", cleaned)
        if not self.model.strip():
            object.__setattr__(self, "model", "default")
        if self.timeout_s <= 0:
            raise ValueError("LocalLlmConfig.timeout_s must be > 0")
        if self.max_tokens <= 0:
            raise ValueError("LocalLlmConfig.max_tokens must be > 0")

    def chat_completions_url(self) -> str:
        """Return full `/v1/chat/completions` URL avoiding duplicate `/v1` segments."""
        if self.endpoint.endswith("/chat/completions"):
            return self.endpoint
        if self.endpoint.endswith("/v1"):
            return f"{self.endpoint}/chat/completions"
        return f"{self.endpoint}/v1/chat/completions"


@dataclass(frozen=True, slots=True)
class LlmCallMetrics:
    """Timing and token usage observed on a single local LLM request."""

    task: str
    latency_ms: float
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    ok: bool = True
    error: str | None = None


@dataclass(frozen=True, slots=True)
class LlmParsedItem:
    """Single item extracted from conversational Spanish text by the local LLM."""

    raw_text: str
    qty: float = 1.0
    unit: str | None = None
    attributes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LlmMessageParseResult:
    """Structured interpretation of an incoming WhatsApp message (INV-6 validated)."""

    intent: LlmMessageIntent
    items: tuple[LlmParsedItem, ...] = ()
    choice_id: str | None = None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class LlmGrocyLinkResult:
    """Disambiguation decision for matching a demand to Grocy catalog candidates."""

    action: LlmGrocyAction
    grocy_product_id: int | None = None
    reason: str = ""
    suggested_question: str | None = None


@dataclass(frozen=True, slots=True)
class LlmMatchCheckResult:
    """Internal semantic check verdict for an unmapped Stage 3/4 candidate offer."""

    verdict: LlmMatchVerdict
    confidence: float
    reason: str


@dataclass(frozen=True, slots=True)
class LlmPlanAuditIssue:
    """Single semantic discrepancy flagged during final purchase-plan audit."""

    demand_id: str
    merchant_id: str
    sku: str
    severity: LlmAuditSeverity
    reason: str


@dataclass(frozen=True, slots=True)
class LlmPlanAuditResult:
    """Result of auditing an entire candidate PurchasePlan before asking approval."""

    approved_ok: bool
    issues: tuple[LlmPlanAuditIssue, ...] = ()
    summary: str = ""


@runtime_checkable
class LocalLlmAssistant(Protocol):
    """Protocol for bounded local LLM helpers assisting ambiguous Grocery Hub stages."""

    async def parse_whatsapp_message(
        self,
        text: str,
        *,
        pending_question: str | None = None,
        pending_options: Sequence[Option] = (),
    ) -> LlmMessageParseResult | None:
        """Interpret conversational shopping text or ambiguous choice replies."""
        ...

    async def disambiguate_grocy_product(
        self,
        demand_text: str,
        candidates: Sequence[GrocyProduct],
    ) -> LlmGrocyLinkResult | None:
        """Select a Grocy product or request owner disambiguation across candidates."""
        ...

    async def check_offer_match(
        self,
        demand: Demand,
        offer: Offer,
        *,
        grocy_product: GrocyProduct | None = None,
        score_total: float | None = None,
    ) -> LlmMatchCheckResult | None:
        """Sanity-check an unmapped candidate Offer against Demand and Grocy metadata."""
        ...

    async def audit_purchase_plan(
        self,
        plan: PurchasePlan,
        demands: Sequence[Demand],
        grocy_products: Mapping[int, GrocyProduct],
    ) -> LlmPlanAuditResult | None:
        """Audit all selected items in a PurchasePlan before requesting owner approval."""
        ...


def _extract_json_object(raw_content: str) -> dict[str, Any]:
    """Extract and parse a JSON object from model text content."""
    cleaned = raw_content.strip()
    if not cleaned:
        raise ValueError("Empty LLM response content")

    try:
        decoded = json.loads(cleaned)
        if isinstance(decoded, dict):
            return decoded
    except json.JSONDecodeError:
        pass

    fence_match = _JSON_FENCE_RE.search(cleaned)
    if fence_match is not None:
        decoded = json.loads(fence_match.group(1))
        if isinstance(decoded, dict):
            return decoded

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start >= 0 and end > start:
        decoded = json.loads(cleaned[start : end + 1])
        if isinstance(decoded, dict):
            return decoded

    raise ValueError("Response did not contain a valid JSON object")


def _validate_message_parse(payload: Mapping[str, Any]) -> LlmMessageParseResult:
    if not isinstance(payload, Mapping):
        raise ValueError("Expected mapping")
    intent = str(payload.get("intent", "")).strip()
    if intent not in _VALID_INTENTS:
        raise ValueError(f"Invalid intent: {intent!r}")

    choice_raw = payload.get("choice_id")
    choice_id = (
        str(choice_raw).strip()
        if isinstance(choice_raw, str) and choice_raw.strip()
        else None
    )

    raw_items = payload.get("items") or ()
    if not isinstance(raw_items, Sequence) or isinstance(raw_items, str | bytes):
        raise ValueError("Expected items list")

    items: list[LlmParsedItem] = []
    for entry in raw_items:
        if not isinstance(entry, Mapping):
            raise ValueError("Each parsed item must be an object")
        raw_text = str(entry.get("raw_text", "")).strip()
        if not raw_text:
            continue
        raw_qty = entry.get("qty", 1.0)
        if isinstance(raw_qty, bool) or not isinstance(raw_qty, int | float):
            raise ValueError("Item qty must be numeric")
        qty = float(raw_qty)
        if qty <= 0:
            raise ValueError("Item qty must be positive")
        unit_raw = entry.get("unit")
        unit = str(unit_raw).strip() if isinstance(unit_raw, str) and unit_raw.strip() else None
        raw_attrs = entry.get("attributes") or ()
        if not isinstance(raw_attrs, Sequence) or isinstance(raw_attrs, str | bytes):
            raise ValueError("Item attributes must be a list")
        attrs = tuple(str(a).strip() for a in raw_attrs if str(a).strip())
        items.append(LlmParsedItem(raw_text=raw_text, qty=qty, unit=unit, attributes=attrs))

    reason = str(payload.get("reason", "")).strip()
    typed_intent: LlmMessageIntent = intent  # type: ignore[assignment]
    return LlmMessageParseResult(
        intent=typed_intent,
        items=tuple(items),
        choice_id=choice_id,
        reason=reason,
    )


def _validate_grocy_link(payload: Mapping[str, Any]) -> LlmGrocyLinkResult:
    if not isinstance(payload, Mapping):
        raise ValueError("Expected mapping")
    action = str(payload.get("action", "")).strip()
    if action not in _VALID_GROCY_ACTIONS:
        raise ValueError(f"Invalid Grocy link action: {action!r}")

    raw_gid = payload.get("grocy_product_id")
    gid: int | None = None
    if raw_gid is not None and raw_gid != "":
        if isinstance(raw_gid, bool) or not isinstance(raw_gid, int):
            if isinstance(raw_gid, str) and raw_gid.strip().isdigit():
                gid = int(raw_gid.strip())
            else:
                raise ValueError(f"Invalid grocy_product_id: {raw_gid!r}")
        else:
            gid = raw_gid
    if action == "select" and (gid is None or gid <= 0):
        raise ValueError("action='select' requires positive integer grocy_product_id")

    reason = str(payload.get("reason", "")).strip()
    sugg_raw = payload.get("suggested_question")
    suggested = (
        str(sugg_raw).strip() if isinstance(sugg_raw, str) and sugg_raw.strip() else None
    )
    typed_action: LlmGrocyAction = action  # type: ignore[assignment]
    return LlmGrocyLinkResult(
        action=typed_action,
        grocy_product_id=gid,
        reason=reason,
        suggested_question=suggested,
    )


def _validate_match_check(payload: Mapping[str, Any]) -> LlmMatchCheckResult:
    if not isinstance(payload, Mapping):
        raise ValueError("Expected mapping")
    verdict = str(payload.get("verdict", "")).strip()
    if verdict not in _VALID_MATCH_VERDICTS:
        raise ValueError(f"Invalid match verdict: {verdict!r}")
    raw_conf = payload.get("confidence", 0.5)
    if isinstance(raw_conf, bool) or not isinstance(raw_conf, int | float):
        raise ValueError("confidence must be numeric")
    conf = min(1.0, max(0.0, float(raw_conf)))
    reason = str(payload.get("reason", "")).strip()
    typed_verdict: LlmMatchVerdict = verdict  # type: ignore[assignment]
    return LlmMatchCheckResult(verdict=typed_verdict, confidence=conf, reason=reason)


def _validate_plan_audit(payload: Mapping[str, Any]) -> LlmPlanAuditResult:
    if not isinstance(payload, Mapping):
        raise ValueError("Expected mapping")
    raw_approved = payload.get("approved_ok")
    if not isinstance(raw_approved, bool):
        raise ValueError("approved_ok must be boolean")

    raw_issues = payload.get("issues") or ()
    if not isinstance(raw_issues, Sequence) or isinstance(raw_issues, str | bytes):
        raise ValueError("issues must be a list")

    issues: list[LlmPlanAuditIssue] = []
    for entry in raw_issues:
        if not isinstance(entry, Mapping):
            raise ValueError("Each audit issue must be an object")
        sev = str(entry.get("severity", "warning")).strip()
        if sev not in _VALID_AUDIT_SEVERITIES:
            sev = "warning"
        typed_sev: LlmAuditSeverity = sev  # type: ignore[assignment]
        reason = str(entry.get("reason", "")).strip()
        if not reason:
            continue
        issues.append(
            LlmPlanAuditIssue(
                demand_id=str(entry.get("demand_id", "")).strip(),
                merchant_id=str(entry.get("merchant_id", "")).strip(),
                sku=str(entry.get("sku", "")).strip(),
                severity=typed_sev,
                reason=reason,
            )
        )
    summary = str(payload.get("summary", "")).strip()
    return LlmPlanAuditResult(
        approved_ok=raw_approved,
        issues=tuple(issues),
        summary=summary,
    )


class OpenAiLocalLlmAssistant:
    """Local OpenAI-compatible LLM client tuned for Gemma 4 / Qwen3.6 on LAN hardware."""

    def __init__(
        self,
        config: LocalLlmConfig,
        *,
        transport: LlmJsonTransport | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._config = config
        self._transport = transport or _default_llm_transport
        self._logger = logger or _LOGGER
        self.last_metrics: LlmCallMetrics | None = None
        self.metrics_history: list[LlmCallMetrics] = []

    @property
    def config(self) -> LocalLlmConfig:
        """Return immutable endpoint/tuning config."""
        return self._config

    async def _call_validated[T](
        self,
        task_name: str,
        user_payload: Mapping[str, Any],
        validator: Callable[[Mapping[str, Any]], T],
        *,
        schema: Mapping[str, Any],
        max_tokens: int | None = None,
    ) -> T | None:
        url = self._config.chat_completions_url()
        response_format: dict[str, Any] = (
            {
                "type": "json_schema",
                "json_schema": {
                    "name": task_name,
                    "strict": True,
                    "schema": schema,
                },
            }
            if self._config.use_json_schema
            else {"type": "json_object"}
        )
        body: dict[str, Any] = {
            "model": self._config.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT_GROCERY_ES},
                {
                    "role": "user",
                    "content": json.dumps(user_payload, ensure_ascii=False, separators=(",", ":")),
                },
            ],
            "temperature": self._config.temperature,
            "top_p": 1.0,
            "seed": 42,
            "max_tokens": max_tokens or self._config.max_tokens,
            "cache_prompt": True,
            "chat_template_kwargs": {"enable_thinking": False},
            "response_format": response_format,
        }
        t0 = time.monotonic()
        try:
            status, response_json = await self._transport(
                url,
                {"Content-Type": "application/json"},
                body,
                self._config.timeout_s,
            )
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            if status >= 400:
                self._record_metric(
                    LlmCallMetrics(
                        task=task_name,
                        latency_ms=latency_ms,
                        ok=False,
                        error=f"HTTP {status}",
                    )
                )
                self._logger.warning("Local LLM %s failed with HTTP %d", task_name, status)
                return None

            choices = response_json.get("choices")
            if not isinstance(choices, Sequence) or not choices:
                raise ValueError("LLM response missing non-empty choices")
            first = choices[0]
            if not isinstance(first, Mapping):
                raise ValueError("LLM choice[0] is not an object")
            msg = first.get("message")
            if not isinstance(msg, Mapping):
                raise ValueError("LLM choice[0] missing message")
            content = str(msg.get("content") or "")

            usage = response_json.get("usage")
            prompt_tokens = 0
            cached_tokens = 0
            completion_tokens = 0
            if isinstance(usage, Mapping):
                prompt_tokens = int(usage.get("prompt_tokens") or 0)
                completion_tokens = int(usage.get("completion_tokens") or 0)
                pt_details = usage.get("prompt_tokens_details")
                if isinstance(pt_details, Mapping):
                    cached_tokens = int(pt_details.get("cached_tokens") or 0)
            timings = response_json.get("timings")
            if cached_tokens == 0 and isinstance(timings, Mapping):
                cached_tokens = int(timings.get("cache_n") or 0)

            parsed_obj = _extract_json_object(content)
            validated = validate_llm_output(parsed_obj, validator)
            self._record_metric(
                LlmCallMetrics(
                    task=task_name,
                    latency_ms=latency_ms,
                    prompt_tokens=prompt_tokens,
                    cached_tokens=cached_tokens,
                    completion_tokens=completion_tokens,
                    ok=True,
                )
            )
            return validated
        except Exception as exc:
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            detail = redact_text(str(exc) or type(exc).__name__)
            self._record_metric(
                LlmCallMetrics(
                    task=task_name,
                    latency_ms=latency_ms,
                    ok=False,
                    error=f"{type(exc).__name__}: {detail}",
                )
            )
            self._logger.warning(
                "Local LLM %s skipped (%s: %s)",
                task_name,
                type(exc).__name__,
                detail,
            )
            return None

    def _record_metric(self, metric: LlmCallMetrics) -> None:
        self.last_metrics = metric
        self.metrics_history.append(metric)
        if len(self.metrics_history) > 200:
            self.metrics_history.pop(0)

    async def parse_whatsapp_message(
        self,
        text: str,
        *,
        pending_question: str | None = None,
        pending_options: Sequence[Option] = (),
    ) -> LlmMessageParseResult | None:
        """Interpret conversational Spanish text or natural-language replies to choices."""
        payload: dict[str, Any] = {
            "task": "parse_message",
            "message": text.strip(),
        }
        if pending_question is not None or pending_options:
            payload["pending_question"] = pending_question or ""
            payload["pending_options"] = [
                {"index": idx, "id": opt.id, "label": opt.label}
                for idx, opt in enumerate(pending_options, start=1)
            ]
        return await self._call_validated(
            "parse_message",
            payload,
            _validate_message_parse,
            schema=_SCHEMA_PARSE_MESSAGE,
            max_tokens=min(self._config.max_tokens, 256),
        )

    async def disambiguate_grocy_product(
        self,
        demand_text: str,
        candidates: Sequence[GrocyProduct],
    ) -> LlmGrocyLinkResult | None:
        """Resolve fuzzy or ambiguous demand against shortlisted Grocy products."""
        if not candidates:
            return None
        payload = {
            "task": "disambiguate_grocy",
            "demand": demand_text.strip(),
            "candidates": [
                _compact_dict(
                    {
                        "id": gp.id,
                        "name": gp.name,
                        "brand": gp.brand,
                        "size_text": gp.size_text,
                        "category": gp.category,
                        "brand_policy": gp.brand_policy,
                        "product_lock": gp.product_lock,
                        "required_attributes": list(gp.required_attributes),
                    }
                )
                for gp in candidates
            ],
        }
        res = await self._call_validated(
            "disambiguate_grocy",
            payload,
            _validate_grocy_link,
            schema=_SCHEMA_DISAMBIGUATE_GROCY,
            max_tokens=min(self._config.max_tokens, 256),
        )
        if res is None:
            return None
        valid_ids = {gp.id for gp in candidates}
        if res.action == "select" and res.grocy_product_id not in valid_ids:
            self._logger.warning(
                "Local LLM selected unknown grocy_product_id=%r; ignoring",
                res.grocy_product_id,
            )
            return None
        return res

    async def check_offer_match(
        self,
        demand: Demand,
        offer: Offer,
        *,
        grocy_product: GrocyProduct | None = None,
        score_total: float | None = None,
    ) -> LlmMatchCheckResult | None:
        """Sanity-check an unmapped merchant Offer against Demand and Grocy attributes."""
        demand_obj = _compact_dict(
            {
                "raw_text": demand.raw_text,
                "qty": demand.qty,
                "unit": demand.unit,
                "brand_lock": demand.brand_lock,
                "brand_policy": demand.brand_policy,
                "product_lock": demand.product_lock,
                "required_attributes": list(demand.required_attributes),
                "preferred_pack_size": demand.preferred_pack_size,
            }
        )
        gp_obj = (
            _compact_dict(
                {
                    "id": grocy_product.id,
                    "name": grocy_product.name,
                    "brand": grocy_product.brand,
                    "size_text": grocy_product.size_text,
                    "brand_policy": grocy_product.brand_policy,
                    "product_lock": grocy_product.product_lock,
                    "required_attributes": list(grocy_product.required_attributes),
                }
            )
            if grocy_product is not None
            else None
        )
        offer_obj = _compact_dict(
            {
                "merchant_id": offer.merchant_id,
                "sku": offer.sku,
                "name": offer.name,
                "brand": offer.brand,
                "price_display": format_offer_price(offer),
                "score_deterministic": score_total,
            }
        )
        payload = _compact_dict(
            {
                "task": "check_offer",
                "demand": demand_obj,
                "grocy_product": gp_obj,
                "offer": offer_obj,
            }
        )
        return await self._call_validated(
            "check_offer",
            payload,
            _validate_match_check,
            schema=_SCHEMA_CHECK_OFFER,
            max_tokens=min(self._config.max_tokens, 256),
        )

    async def audit_purchase_plan(
        self,
        plan: PurchasePlan,
        demands: Sequence[Demand],
        grocy_products: Mapping[int, GrocyProduct],
    ) -> LlmPlanAuditResult | None:
        """Strict audit of all matched items in a candidate PurchasePlan prior to approval."""
        demand_map = {d.request_item_id: d for d in demands}
        audit_lines: list[dict[str, Any]] = []
        for mp in plan.per_merchant:
            for item in mp.items:
                d = demand_map.get(item.demand_id)
                gp = (
                    grocy_products.get(d.grocy_product_id)
                    if d is not None and d.grocy_product_id is not None
                    else None
                )
                brand_policy = (
                    d.brand_policy
                    if d is not None and d.brand_policy is not None
                    else (gp.brand_policy if gp is not None else None)
                )
                audit_lines.append(
                    _compact_dict(
                        {
                            "demand_id": item.demand_id,
                            "requested": d.raw_text if d is not None else item.demand_id,
                            "grocy_product": gp.name if gp is not None else None,
                            "brand": gp.brand if gp is not None else None,
                            "brand_lock": d.brand_lock if d is not None else False,
                            "brand_policy": brand_policy,
                            "product_lock": (
                                d.product_lock
                                if d is not None and d.product_lock is not None
                                else (gp.product_lock if gp is not None else None)
                            ),
                            "required_attributes": (
                                list(d.required_attributes)
                                if d is not None and d.required_attributes
                                else (list(gp.required_attributes) if gp is not None else [])
                            ),
                            "merchant_id": mp.merchant,
                            "sku": item.sku,
                            "chosen_name": item.name,
                            "qty": item.qty,
                            "line_total_cop": item.line_total // 100,
                        }
                    )
                )
        if not audit_lines:
            return LlmPlanAuditResult(approved_ok=True, summary="empty")

        payload = {
            "task": "audit_plan",
            "quote_id": plan.quote_id,
            "total_cop": plan.total // 100,
            "items": audit_lines,
        }
        return await self._call_validated(
            "audit_plan",
            payload,
            _validate_plan_audit,
            schema=_SCHEMA_AUDIT_PLAN,
            max_tokens=max(self._config.max_tokens, 512),
        )


async def _default_llm_transport(
    url: str,
    headers: Mapping[str, str],
    json_body: Mapping[str, Any],
    timeout_s: float,
) -> tuple[int, Mapping[str, Any]]:
    """POST JSON payload to the local OpenAI-compatible endpoint."""
    return await post_json_oneshot(
        url,
        headers=headers,
        json_body=json_body,
        timeout_s=timeout_s,
    )


@dataclass(slots=True)
class MockLocalLlmAssistant:
    """Deterministic scripted LocalLlmAssistant for unit tests (enforces INV-6)."""

    message_results: dict[str, Mapping[str, Any]] = field(default_factory=dict)
    grocy_results: dict[str, Mapping[str, Any]] = field(default_factory=dict)
    match_results: dict[str, Mapping[str, Any]] = field(default_factory=dict)
    plan_audit_results: dict[str, Mapping[str, Any]] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)

    async def parse_whatsapp_message(
        self,
        text: str,
        *,
        pending_question: str | None = None,
        pending_options: Sequence[Option] = (),
    ) -> LlmMessageParseResult | None:
        del pending_question, pending_options
        self.calls.append(("parse_message", text))
        raw = self.message_results.get(text) or self.message_results.get(normalize_text(text))
        if raw is None:
            return None
        return validate_llm_output(raw, _validate_message_parse)

    async def disambiguate_grocy_product(
        self,
        demand_text: str,
        candidates: Sequence[GrocyProduct],
    ) -> LlmGrocyLinkResult | None:
        self.calls.append(("disambiguate_grocy", demand_text))
        raw = self.grocy_results.get(demand_text) or self.grocy_results.get(
            normalize_text(demand_text)
        )
        if raw is None:
            return None
        res = validate_llm_output(raw, _validate_grocy_link)
        valid_ids = {gp.id for gp in candidates}
        if res.action == "select" and res.grocy_product_id not in valid_ids:
            return None
        return res

    async def check_offer_match(
        self,
        demand: Demand,
        offer: Offer,
        *,
        grocy_product: GrocyProduct | None = None,
        score_total: float | None = None,
    ) -> LlmMatchCheckResult | None:
        del grocy_product, score_total
        self.calls.append(("check_offer", offer.sku))
        raw = self.match_results.get(offer.sku) or self.match_results.get(
            f"{demand.request_item_id}:{offer.sku}"
        )
        if raw is None:
            return None
        return validate_llm_output(raw, _validate_match_check)

    async def audit_purchase_plan(
        self,
        plan: PurchasePlan,
        demands: Sequence[Demand],
        grocy_products: Mapping[int, GrocyProduct],
    ) -> LlmPlanAuditResult | None:
        del demands, grocy_products
        self.calls.append(("audit_plan", plan.quote_id))
        raw = self.plan_audit_results.get(plan.quote_id) or self.plan_audit_results.get("*")
        if raw is None:
            return None
        return validate_llm_output(raw, _validate_plan_audit)


__all__ = [
    "SYSTEM_PROMPT_GROCERY_ES",
    "LlmAuditSeverity",
    "LlmCallMetrics",
    "LlmGrocyAction",
    "LlmGrocyLinkResult",
    "LlmJsonTransport",
    "LlmMatchCheckResult",
    "LlmMatchVerdict",
    "LlmMessageIntent",
    "LlmMessageParseResult",
    "LlmParsedItem",
    "LlmPlanAuditIssue",
    "LlmPlanAuditResult",
    "LocalLlmAssistant",
    "LocalLlmConfig",
    "MockLocalLlmAssistant",
    "OpenAiLocalLlmAssistant",
]
