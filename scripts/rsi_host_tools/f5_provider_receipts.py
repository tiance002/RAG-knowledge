"""Host-only per-wire reservations. This module performs no network calls or retries.

The caller supplies reviewed routes/rates and conservative token bounds for the
EXACT request bytes sent. Call begin immediately before each actual send, then
finish even for errors. A fresh wire_id is required for every product retry.
Use these synchronous hooks from async callers; never hold a transaction over IO.
The receipt target must be private trusted local storage (no request bodies/keys).
"""
from dataclasses import dataclass
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, localcontext
import hashlib
import json
from pathlib import Path
import sqlite3

from f5_budget_policy import DEFAULT_CAPS, caps_for


class ReceiptError(RuntimeError):
    pass


def _decimal(value):
    if not isinstance(value, (str, Decimal, int)) or isinstance(value, bool):
        raise ReceiptError("money must be Decimal, string, or integer")
    try:
        result = Decimal(value)
    except InvalidOperation as exc:
        raise ReceiptError("invalid money") from exc
    if not result.is_finite() or result < 0:
        raise ReceiptError("money must be finite and nonnegative")
    return result


def _count(value, positive=False):
    if type(value) is not int or value < (1 if positive else 0):
        raise ReceiptError("token bound/count must be an integer in range")
    return value


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _hash(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _sum(values):
    """Exact finite decimal sum, independent of a caller's decimal context."""
    values = list(values)
    if not values:
        return Decimal(0)
    with localcontext() as context:
        context.prec = max(28, max(v.adjusted() for v in values)
                           - min(v.as_tuple().exponent for v in values)
                           + len(str(len(values))) + 3)
        return sum(values, Decimal(0))


@dataclass(frozen=True)
class Rates:
    input_per_million: Decimal
    output_per_million: Decimal
    per_request: Decimal = Decimal("0")

    def __post_init__(self):
        for name in ("input_per_million", "output_per_million", "per_request"):
            object.__setattr__(self, name, _decimal(getattr(self, name)))

    def cost(self, input_tokens, output_tokens):
        with localcontext() as context:
            context.prec = max(28, len(str(input_tokens)) + len(str(output_tokens))
                               + sum(len(v.as_tuple().digits) + abs(v.as_tuple().exponent)
                                     for v in vars(self).values()) + 20)
            return _sum((self.input_per_million * input_tokens / Decimal(1000000),
                         self.output_per_million * output_tokens / Decimal(1000000),
                         self.per_request))


@dataclass(frozen=True)
class RouteBinding:
    model: str
    endpoint: str
    destination: str
    budget: str  # gpt_judge (USD 8), glm (CNY 8), qwen/free (attribution only)
    rates: Rates | None = None


@dataclass(frozen=True)
class Permit:
    wire_id: str
    request_sha256: str
    reserved: Decimal
    currency: str | None


class ReceiptLedger:
    CAPS = dict(DEFAULT_CAPS)
    CURRENCIES = {"gpt_judge": "USD", "glm": "CNY", "qwen": None, "free": None}

    def __init__(self, path, *, bindings, is_active_pending=None):
        self.path = Path(path).resolve()
        self.bindings = {}
        config = []
        for binding in bindings:
            if (not isinstance(binding, RouteBinding) or binding.budget not in self.CURRENCIES
                    or any(not isinstance(v, str) or not v.strip()
                           for v in (binding.model, binding.endpoint, binding.destination))):
                raise ReceiptError("explicit valid route binding required")
            if binding.model in self.bindings:
                raise ReceiptError("exactly one binding per model required")
            if binding.budget in self.CAPS and not isinstance(binding.rates, Rates):
                raise ReceiptError("paid route requires reviewed commercial rates")
            if binding.budget not in self.CAPS and binding.rates is not None:
                raise ReceiptError("free/qwen is attribution only; omit rates")
            self.bindings[binding.model] = binding
            config.append({"model": binding.model, "endpoint": binding.endpoint,
                           "destination": binding.destination, "budget": binding.budget,
                           "rates": None if binding.rates is None else
                           {k: str(v) for k, v in vars(binding.rates).items()}})
        if not config:
            raise ReceiptError("reviewed route bindings required")
        self.config_hash = _hash(_canonical(sorted(config, key=lambda v: v["model"])))
        try:
            self.CAPS = caps_for(path, self.config_hash)
        except ValueError as exc:
            raise ReceiptError(str(exc)) from exc
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            connection.execute("CREATE TABLE IF NOT EXISTS receipts (wire_id TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL)")
            existing = connection.execute("SELECT value FROM metadata WHERE key='config'").fetchone()
            if existing is None:
                if connection.execute("SELECT count(*) FROM receipts").fetchone()[0]:
                    raise ReceiptError("missing ledger configuration")
                connection.execute("INSERT INTO metadata VALUES ('config', ?)", (self.config_hash,))
                connection.execute("INSERT INTO metadata VALUES ('receipt_count', '0')")
            elif existing[0] != self.config_hash:
                raise ReceiptError("reviewed route/rate configuration changed")
            rows = self._rows(connection)
            for row in rows:
                if row["status"] == "pending" and (is_active_pending is None or not is_active_pending(dict(row))):
                    raise ReceiptError("interrupted/pending wire: startup fails closed; reconcile externally")

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(str(self.path), timeout=30)
        try:
            connection.execute("PRAGMA synchronous=FULL")
            with connection:
                yield connection
        finally:
            connection.close()

    def _rows(self, connection):
        metadata = dict(connection.execute("SELECT key,value FROM metadata"))
        if metadata.get("config") != self.config_hash:
            raise ReceiptError("ledger configuration integrity mismatch")
        rows = []
        for wire_id, payload, digest in connection.execute("SELECT wire_id,payload,digest FROM receipts"):
            if _hash(payload) != digest:
                raise ReceiptError("receipt integrity mismatch")
            try:
                row = json.loads(payload)
                if (row["wire_id"] != wire_id or row["config"] != self.config_hash
                        or row["status"] not in ("pending", "ok", "error", "unknown")):
                    raise ReceiptError("invalid receipt identity/state")
                binding = self.bindings[row["model"]]
                if row["budget"] != binding.budget:
                    raise ReceiptError("invalid receipt budget")
                reserved = _decimal(row["reserved"])
                charged = _decimal(row["charged"])
                if charged > reserved:
                    raise ReceiptError("receipt exceeds reservation")
            except (KeyError, ValueError, TypeError) as exc:
                raise ReceiptError("malformed receipt") from exc
            rows.append(row)
        if metadata.get("receipt_count") != str(len(rows)):
            raise ReceiptError("receipt count integrity mismatch")
        for budget, cap in self.CAPS.items():
            if _sum(_decimal(r["charged"]) for r in rows if r["budget"] == budget) > cap:
                raise ReceiptError("ledger already exceeds hard cap")
        return rows

    @staticmethod
    def _write(connection, row, *, insert=False):
        payload = _canonical(row)
        if insert:
            connection.execute("INSERT INTO receipts VALUES (?,?,?)", (row["wire_id"], payload, _hash(payload)))
            connection.execute("UPDATE metadata SET value=CAST(CAST(value AS INTEGER)+1 AS TEXT) WHERE key='receipt_count'")
        else:
            connection.execute("UPDATE receipts SET payload=?, digest=? WHERE wire_id=?", (payload, _hash(payload), row["wire_id"]))

    def begin(self, wire_id, *, model, endpoint, destination, request_bytes,
              input_tokens_bound, output_tokens_bound):
        if not isinstance(wire_id, str) or not wire_id.strip() or not isinstance(request_bytes, bytes):
            raise ReceiptError("wire id and exact request bytes required")
        binding = self.bindings.get(model)
        if binding is None or (endpoint, destination) != (binding.endpoint, binding.destination):
            raise ReceiptError("request does not match reviewed route")
        paid = binding.budget in self.CAPS
        input_bound = _count(input_tokens_bound, positive=paid)
        output_bound = _count(output_tokens_bound, positive=paid)
        reserved = binding.rates.cost(input_bound, output_bound) if paid else Decimal(0)
        request_sha = hashlib.sha256(request_bytes).hexdigest()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = self._rows(connection)
            if any(row["wire_id"] == wire_id for row in rows):
                raise ReceiptError("duplicate wire id; never send twice, use a new id for product retry")
            # Check and reserve under the same write transaction across callers.
            if sum(row["model"] == model and row["status"] == "pending" for row in rows) >= 4:
                raise ReceiptError("per-model pending wire limit reached (4)")
            spent = _sum(_decimal(r["charged"]) for r in rows if r["budget"] == binding.budget)
            if paid and _sum((spent, reserved)) > self.CAPS[binding.budget]:
                raise ReceiptError("worst-case reservation would exceed hard cap")
            row = {"wire_id": wire_id, "request_sha256": request_sha, "config": self.config_hash,
                   "model": model, "budget": binding.budget, "currency": self.CURRENCIES[binding.budget],
                   "input_bound": input_bound, "output_bound": output_bound,
                   "reserved": str(reserved), "charged": str(reserved), "status": "pending", "usage": None}
            self._write(connection, row, insert=True)
        return Permit(wire_id, request_sha, reserved, self.CURRENCIES[binding.budget])

    def finish(self, permit, *, status, usage=None):
        if status not in ("ok", "error", "unknown"):
            raise ReceiptError("terminal status required")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = self._rows(connection)
            row = next((r for r in rows if r["wire_id"] == permit.wire_id), None)
            if row is None or (row["request_sha256"], _decimal(row["reserved"]), row["currency"]) != (permit.request_sha256, permit.reserved, permit.currency):
                raise ReceiptError("permit/request identity mismatch")
            normalized_usage = None
            if usage is not None:
                if not isinstance(usage, dict) or set(usage) != {"input_tokens", "output_tokens"}:
                    raise ReceiptError("complete usage required or pass None")
                normalized_usage = {key: _count(value) for key, value in usage.items()}
            terminal = status if normalized_usage is not None else "unknown"
            if row["status"] != "pending":
                if (row["status"], row["usage"]) == (terminal, normalized_usage):
                    return row
                raise ReceiptError("terminal receipt conflict")
            if row["budget"] in self.CAPS and normalized_usage is not None and (normalized_usage["input_tokens"] > row["input_bound"] or normalized_usage["output_tokens"] > row["output_bound"]):
                # Keep pending and its full reservation: the supplied bound was unsafe.
                raise ReceiptError("usage exceeded bound; ledger remains fail closed")
            binding = self.bindings[row["model"]]
            charged = _decimal(row["reserved"])
            if normalized_usage is not None and status != "unknown" and binding.rates:
                charged = binding.rates.cost(**normalized_usage)
            row.update(status=terminal, usage=normalized_usage, charged=str(charged))
            self._write(connection, row)
            return row

    def snapshot(self):
        with self._connect() as connection:
            # A concurrent writer can settle between the metadata and row reads.
            connection.execute("BEGIN")
            rows = self._rows(connection)
        return {"totals": {budget: str(_sum(_decimal(r["charged"]) for r in rows if r["budget"] == budget)) for budget in self.CURRENCIES},
                "receipts": rows}
