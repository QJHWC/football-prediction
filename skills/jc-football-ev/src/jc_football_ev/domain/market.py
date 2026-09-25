"""Stdlib-only, venue-safe execution domain models.

The exchange token is carried by :class:`MarketRef`, not as an untyped string.
Execution adapters must assert the target venue before they may quote or submit.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping


class DomainValidationError(ValueError):
    """Raised when an artifact cannot prove a safe execution identity."""


class Venue(str, Enum):
    BINANCE = "binance"
    POLYMARKET = "polymarket"


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"
    CANCEL = "CANCEL"


class ExecutionState(str, Enum):
    INTENT = "intent"
    QUOTED = "quote"
    SUBMITTING = "submitting"
    ACKNOWLEDGED = "acknowledged"
    FILLED = "filled"
    REJECTED = "rejected"
    UNKNOWN = "unknown"
    RECONCILED = "reconciled"


def _nonempty(name: str, value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise DomainValidationError(f"missing {name}")
    return text


def _positive(name: str, value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise DomainValidationError(f"invalid {name}: {value!r}") from exc
    if number <= 0:
        raise DomainValidationError(f"{name} must be positive")
    return number


def epoch_ms(value: Any, *, field_name: str) -> int:
    """Parse epoch seconds/ms or an ISO-8601 timestamp into epoch ms."""
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().replace(".", "", 1).isdigit()):
        number = float(value)
        if number <= 0:
            raise DomainValidationError(f"{field_name} must be positive")
        return int(number * 1000 if number < 10_000_000_000 else number)
    text = str(value or "").strip()
    if not text:
        raise DomainValidationError(f"missing {field_name}")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise DomainValidationError(f"invalid {field_name}: {text}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


@dataclass(frozen=True, slots=True)
class MarketRef:
    """Canonical market identity.

    ``side`` is the venue outcome/contract side (for example ``FRA Yes``), not
    the trading action. The trading action lives on :class:`TradeIntent`.
    """

    venue: Venue
    event_id: str
    market_id: str
    token_id: str
    period: str
    settlement_scope: str
    semantic_market_type: str
    side: str
    line: str
    source_timestamp: int

    def __post_init__(self) -> None:
        try:
            venue = self.venue if isinstance(self.venue, Venue) else Venue(str(self.venue).lower())
        except ValueError as exc:
            raise DomainValidationError(f"unsupported venue: {self.venue!r}") from exc
        object.__setattr__(self, "venue", venue)
        for name in (
            "event_id",
            "market_id",
            "token_id",
            "period",
            "settlement_scope",
            "semantic_market_type",
            "side",
            "line",
        ):
            object.__setattr__(self, name, _nonempty(name, getattr(self, name)))
        object.__setattr__(
            self,
            "source_timestamp",
            epoch_ms(self.source_timestamp, field_name="source_timestamp"),
        )

    def assert_executable_on(self, venue: Venue) -> None:
        if self.venue is not venue:
            raise DomainValidationError(
                f"cross-venue token blocked: market venue={self.venue.value}, execution venue={venue.value}"
            )

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["venue"] = self.venue.value
        return payload


_POLY_TOKEN_FIELDS = ("clob_token_id", "clobTokenId", "polymarket_token_id")


def market_ref_from_mapping(
    payload: Mapping[str, Any],
    *,
    expected_venue: Venue | None = None,
    allow_legacy_binance_token: bool = False,
) -> MarketRef:
    """Parse a market identity without guessing across venues.

    Legacy Binance artifacts may be accepted only when they carry the explicit
    ``binance_token_id`` field. A bare ``token_id`` with no venue remains
    ambiguous and is rejected for real execution.
    """

    raw_venue = payload.get("venue") or payload.get("exchange")
    if raw_venue:
        try:
            venue = Venue(str(raw_venue).strip().lower())
        except ValueError as exc:
            raise DomainValidationError(f"unsupported venue: {raw_venue!r}") from exc
    elif allow_legacy_binance_token and payload.get("binance_token_id"):
        venue = Venue.BINANCE
    else:
        raise DomainValidationError("missing venue; refusing to infer venue from token_id")

    if expected_venue is not None and venue is not expected_venue:
        raise DomainValidationError(
            f"cross-venue token blocked: market venue={venue.value}, execution venue={expected_venue.value}"
        )

    poly_tokens = {
        str(payload.get(name)).strip()
        for name in _POLY_TOKEN_FIELDS
        if payload.get(name) not in (None, "")
    }
    if venue is Venue.BINANCE:
        explicit_binance = str(payload.get("binance_token_id") or "").strip()
        generic = str(payload.get("token_id") or payload.get("tokenId") or "").strip()
        token_id = explicit_binance or generic
        namespace = str(payload.get("token_namespace") or payload.get("token_source") or "").lower()
        if namespace in {"polymarket", "clob"}:
            raise DomainValidationError("Polymarket token namespace cannot execute on Binance")
        if token_id in poly_tokens:
            raise DomainValidationError("Polymarket clob_token_id cannot execute on Binance")
        if poly_tokens and not explicit_binance:
            raise DomainValidationError(
                "artifact contains Polymarket token(s) but no explicit binance_token_id mapping"
            )
    else:
        token_id = str(
            payload.get("polymarket_token_id")
            or payload.get("clob_token_id")
            or payload.get("clobTokenId")
            or payload.get("token_id")
            or ""
        ).strip()

    ref = MarketRef(
        venue=venue,
        event_id=payload.get("event_id") or payload.get("eventId"),
        market_id=payload.get("market_id") or payload.get("marketId"),
        token_id=token_id,
        period=payload.get("period"),
        settlement_scope=payload.get("settlement_scope"),
        semantic_market_type=payload.get("semantic_market_type"),
        side=payload.get("market_side") or payload.get("outcome") or payload.get("side_label"),
        line=payload.get("line"),
        source_timestamp=payload.get("source_timestamp") or payload.get("generated_at") or payload.get("ts"),
    )
    if expected_venue is not None:
        ref.assert_executable_on(expected_venue)
    return ref


def derive_idempotency_key(payload: Mapping[str, Any], *, namespace: str = "trade-intent") -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return f"{namespace}:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


@dataclass(frozen=True, slots=True)
class TradeIntent:
    idempotency_key: str
    market: MarketRef
    side: Side
    strategy_instance_id: str
    created_at: int
    expires_at: int
    amount_usdt: float | None = None
    shares: float | None = None
    price_cap: float | None = None
    min_receive: float | None = None
    max_fee_bps: float = 250.0
    max_price_impact_bps: float = 200.0
    position_id: str | None = None
    approval_hash: str | None = None
    intent_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "idempotency_key", _nonempty("idempotency_key", self.idempotency_key))
        object.__setattr__(
            self,
            "strategy_instance_id",
            _nonempty("strategy_instance_id", self.strategy_instance_id),
        )
        try:
            side = self.side if isinstance(self.side, Side) else Side(str(self.side).upper())
        except ValueError as exc:
            raise DomainValidationError(f"unsupported intent side: {self.side!r}") from exc
        object.__setattr__(self, "side", side)
        created = epoch_ms(self.created_at, field_name="created_at")
        expires = epoch_ms(self.expires_at, field_name="expires_at")
        if expires <= created:
            raise DomainValidationError("intent expires_at must be after created_at")
        object.__setattr__(self, "created_at", created)
        object.__setattr__(self, "expires_at", expires)
        if side is Side.BUY:
            object.__setattr__(self, "amount_usdt", _positive("amount_usdt", self.amount_usdt))
            object.__setattr__(self, "price_cap", _positive("price_cap", self.price_cap))
        elif side is Side.SELL:
            object.__setattr__(self, "shares", _positive("shares", self.shares))
            object.__setattr__(self, "position_id", _nonempty("position_id", self.position_id))
            object.__setattr__(self, "approval_hash", _nonempty("approval_hash", self.approval_hash))
        object.__setattr__(self, "max_fee_bps", _positive("max_fee_bps", self.max_fee_bps))
        object.__setattr__(
            self,
            "max_price_impact_bps",
            _positive("max_price_impact_bps", self.max_price_impact_bps),
        )
        if self.min_receive is not None and float(self.min_receive) <= 0:
            raise DomainValidationError("min_receive must be positive when supplied")
        object.__setattr__(self, "metadata", dict(self.metadata))

    def assert_binance_safe(self) -> None:
        self.market.assert_executable_on(Venue.BINANCE)

    def fingerprint_payload(self) -> dict[str, Any]:
        return {
            "idempotency_key": self.idempotency_key,
            "market": self.market.to_dict(),
            "side": self.side.value,
            "strategy_instance_id": self.strategy_instance_id,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "amount_usdt": self.amount_usdt,
            "shares": self.shares,
            "price_cap": self.price_cap,
            "min_receive": self.min_receive,
            "max_fee_bps": self.max_fee_bps,
            "max_price_impact_bps": self.max_price_impact_bps,
            "position_id": self.position_id,
            "approval_hash": self.approval_hash,
            "metadata": dict(self.metadata),
        }


def _as_wei(value: Any) -> float:
    if value in (None, ""):
        return 0.0
    try:
        return int(str(value)) / 10**18
    except (TypeError, ValueError):
        return 0.0


def _impact_bps(value: Any) -> float | None:
    if value in (None, ""):
        return None
    text = str(value).strip()
    percent = text.endswith("%")
    if percent:
        text = text[:-1]
    try:
        number = abs(float(text))
    except ValueError:
        return None
    if percent:
        return number * 100
    return number * 10_000 if number <= 1 else number * 100


@dataclass(frozen=True, slots=True)
class Quote:
    quote_id: str
    venue: Venue
    token_id: str
    side: Side
    average_price: float
    amount_in: float
    amount_out: float
    min_receive: float
    fee_amount: float
    price_impact_bps: float | None
    expires_at: int
    received_at: int
    raw: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_binance(cls, payload: Mapping[str, Any], intent: TradeIntent) -> "Quote":
        intent.assert_binance_safe()
        raw_side = payload.get("side")
        if raw_side and str(raw_side).upper() != intent.side.value:
            raise DomainValidationError(
                f"quote side mismatch: quote={raw_side}, intent={intent.side.value}"
            )
        average = payload.get("averagePrice", payload.get("lastPrice"))
        return cls(
            quote_id=_nonempty("quoteId", payload.get("quoteId")),
            venue=Venue.BINANCE,
            token_id=intent.market.token_id,
            side=intent.side,
            average_price=_positive("averagePrice", average),
            amount_in=_as_wei(payload.get("amountIn")),
            amount_out=_as_wei(payload.get("amountOut")),
            min_receive=_as_wei(payload.get("minReceive")),
            fee_amount=_as_wei(payload.get("feeAmount")),
            price_impact_bps=_impact_bps(payload.get("priceImpact")),
            expires_at=epoch_ms(payload.get("expireAt"), field_name="quote.expireAt"),
            received_at=epoch_ms(payload.get("_receivedAt"), field_name="quote._receivedAt"),
            raw=dict(payload),
        )

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["venue"] = self.venue.value
        payload["side"] = self.side.value
        return payload


@dataclass(frozen=True, slots=True)
class QuoteCheck:
    check: str
    passed: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def quote_checks(
    intent: TradeIntent,
    quote: Quote,
    *,
    now_ms: int | None = None,
    expiry_safety_ms: int = 1_000,
) -> list[QuoteCheck]:
    """Run mandatory post-quote checks immediately before submission."""

    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    checks: list[QuoteCheck] = []

    def add(name: str, passed: bool, detail: str) -> None:
        checks.append(QuoteCheck(name, bool(passed), detail))

    add(
        "venue/token/side",
        quote.venue is intent.market.venue
        and quote.token_id == intent.market.token_id
        and quote.side is intent.side,
        f"{quote.venue.value}:{quote.token_id}:{quote.side.value}",
    )
    add(
        "expiry",
        quote.expires_at > now + expiry_safety_ms and quote.received_at <= now,
        f"expireAt={quote.expires_at} now={now} safety_ms={expiry_safety_ms}",
    )
    if intent.side is Side.BUY:
        cap = float(intent.price_cap or 0)
        add(
            "price_cap",
            cap > 0 and quote.average_price <= cap,
            f"averagePrice={quote.average_price:.8f} cap={cap:.8f}",
        )
    else:
        shares = float(intent.shares or 0)
        net_price = quote.min_receive / shares if shares > 0 else 0.0
        floor = float(intent.metadata.get("min_net_exit_price") or 0)
        add(
            "min_net_exit_price",
            floor > 0 and net_price >= floor,
            f"net_min_price={net_price:.8f} floor={floor:.8f}",
        )

    required_min = float(intent.min_receive or 0)
    add(
        "min_receive",
        quote.min_receive > 0 and (required_min <= 0 or quote.min_receive >= required_min),
        f"quote={quote.min_receive:.8f} required={required_min:.8f}",
    )

    fee_present = "feeAmount" in quote.raw and quote.raw.get("feeAmount") not in (None, "")
    fee_base = quote.amount_in if intent.side is Side.BUY else quote.amount_out
    fee_bps = quote.fee_amount / fee_base * 10_000 if fee_base > 0 else float("inf")
    add(
        "fee",
        fee_present and fee_bps <= intent.max_fee_bps,
        f"fee_bps={fee_bps:.2f} max={intent.max_fee_bps:.2f} present={fee_present}",
    )

    impact_present = quote.price_impact_bps is not None
    impact = quote.price_impact_bps if quote.price_impact_bps is not None else float("inf")
    add(
        "price_impact",
        impact_present and impact <= intent.max_price_impact_bps,
        f"impact_bps={impact:.2f} max={intent.max_price_impact_bps:.2f} present={impact_present}",
    )
    return checks


_EXIT_CODES = {
    "monitor_only": 0,
    "paper": 0,
    "acknowledged": 0,
    "filled": 0,
    "reconciled": 0,
    "cancelled": 10,
    "blocked": 20,
    "restricted": 20,
    "quoted_only": 21,
    "quote_rejected": 22,
    "rejected": 22,
    "unknown": 23,
    "invalid": 24,
    "failed": 25,
}


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    status: str
    message: str
    intent_id: str | None = None
    idempotency_key: str | None = None
    ledger_state: str | None = None
    quote_id: str | None = None
    order_id: str | None = None
    retry_allowed: bool = False
    details: Mapping[str, Any] = field(default_factory=dict)

    @property
    def exit_code(self) -> int:
        return _EXIT_CODES.get(self.status, 25)

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["exit_code"] = self.exit_code
        payload["ok"] = self.ok
        return payload


@dataclass(frozen=True, slots=True)
class Execution:
    """Persistable exchange execution facts, separate from CLI outcome."""

    intent_id: str
    state: ExecutionState
    quote_id: str | None = None
    order_id: str | None = None
    fill_id: str | None = None
    fill_price: float | None = None
    filled_shares: float | None = None
    fee: float | None = None
    gross_amount: float | None = None
    net_amount: float | None = None
    realized_pnl: float | None = None
    config_hash: str | None = None
    strategy_version: str | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "intent_id", _nonempty("intent_id", self.intent_id))
        try:
            state = (
                self.state
                if isinstance(self.state, ExecutionState)
                else ExecutionState(str(self.state).lower())
            )
        except ValueError as exc:
            raise DomainValidationError(
                f"unsupported execution state: {self.state!r}"
            ) from exc
        object.__setattr__(self, "state", state)
        object.__setattr__(self, "payload", dict(self.payload))

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["state"] = self.state.value
        return payload
