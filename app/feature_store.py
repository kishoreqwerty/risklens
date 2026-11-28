"""Redis store of prior account events for txn-features-v1 (Phase 3).

Redis holds raw prior events, not pre-aggregated counters. Features are computed with
the same app.features.compute_features used for PostgreSQL history, so the definitions
(whole seconds, windows [t - w, t), same-second exclusion, 30-day history) are shared.

Keys (merchant and account are both part of every key; the braces keep one account's
keys in one Redis Cluster slot):
  {prefix}:{merchant|account}:events  sorted set  member=transaction_id score=occurred_at second
  {prefix}:{merchant|account}:values  hash        transaction_id -> {"a": amount_minor, "c": category}
  {prefix}:{merchant|account}:meta    hash        max_ts, trimmed_before, applied, duplicates,
                                                   late_applied, late_dropped, invalid
  {prefix}:watermark                  hash        partition -> applied-through time (ms)
  {prefix}:initialized                string      JSON marker written after a rebuild

Deduplication: transaction_id is the identity, so redelivered or republished events,
and events also loaded by a rebuild, are applied once. Dedup, insert, counters and
trimming happen in one Lua script (atomic in Redis).

Late and out-of-order events: an event older than the account's newest event is applied
(late_applied) as long as it is inside retention. Retention per account is
[max_ts - 30 days - late_margin, ...]. Older events are not stored (late_dropped), and
a query whose 30-day window starts before trimmed_before is reported as outside
retention, never as zero activity. Applying a late event never changes decisions that
were already stored.
"""

import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime

from app.features import HISTORY_SECONDS, PriorTransaction

_APPLY = """
local ts = tonumber(ARGV[2])
local trimmed = tonumber(redis.call('HGET', KEYS[3], 'trimmed_before'))
if redis.call('HEXISTS', KEYS[2], ARGV[1]) == 1 then
  redis.call('HINCRBY', KEYS[3], 'duplicates', 1)
  return 'duplicate'
end
if trimmed and ts < trimmed then
  redis.call('HINCRBY', KEYS[3], 'late_dropped', 1)
  return 'late_dropped'
end
local max_ts = tonumber(redis.call('HGET', KEYS[3], 'max_ts'))
local late = max_ts and ts < max_ts
redis.call('HSET', KEYS[2], ARGV[1], ARGV[3])
redis.call('ZADD', KEYS[1], ts, ARGV[1])
if (not max_ts) or ts > max_ts then max_ts = ts end
redis.call('HSET', KEYS[3], 'max_ts', string.format('%d', max_ts))
redis.call('HINCRBY', KEYS[3], 'applied', 1)
if late then redis.call('HINCRBY', KEYS[3], 'late_applied', 1) end
local cutoff = max_ts - tonumber(ARGV[4])
if (not trimmed) or cutoff > trimmed then
  local old = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', '(' .. string.format('%d', cutoff))
  for _, id in ipairs(old) do redis.call('HDEL', KEYS[2], id) end
  redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', '(' .. string.format('%d', cutoff))
  redis.call('HSET', KEYS[3], 'trimmed_before', string.format('%d', cutoff))
end
if late then return 'late_applied' end
return 'applied'
"""

# Atomic read: meta fields, then up to ARGV[3] (id, score, value) triples in the window.
_READ = """
local meta = redis.call('HMGET', KEYS[3], 'trimmed_before', 'invalid')
local ids = redis.call('ZRANGEBYSCORE', KEYS[1], ARGV[1], ARGV[2], 'WITHSCORES', 'LIMIT', 0, tonumber(ARGV[3]))
local out = {meta[1] or '', meta[2] or ''}
for i = 1, #ids, 2 do
  out[#out + 1] = ids[i]
  out[#out + 1] = ids[i + 1]
  out[#out + 1] = redis.call('HGET', KEYS[2], ids[i]) or ''
end
return out
"""


@dataclass(frozen=True)
class StoreHistory:
    history: list[PriorTransaction]
    trimmed_before: int | None
    overflow: bool
    invalid: bool


class RedisFeatureStore:
    def __init__(self, client, prefix: str = "rl:feat", late_margin_seconds: int = 7 * 86400):
        self.client = client
        self.prefix = prefix
        self.horizon_seconds = HISTORY_SECONDS + late_margin_seconds
        self._apply = client.register_script(_APPLY)
        self._read = client.register_script(_READ)

    def _keys(self, merchant_id: str, account_id: str):
        tag = f"{self.prefix}:{{{merchant_id}|{account_id}}}"
        return [f"{tag}:events", f"{tag}:values", f"{tag}:meta"]

    def apply(self, merchant_id, account_id, transaction_id, occurred_at: datetime, amount_minor, category,
              client=None) -> str:
        value = json.dumps({"a": int(amount_minor), "c": category}, separators=(",", ":"))
        result = self._apply(
            keys=self._keys(merchant_id, account_id),
            args=[str(transaction_id), math.floor(occurred_at.timestamp()), value, self.horizon_seconds],
            client=client or self.client,
        )
        return result.decode() if isinstance(result, bytes) else result

    def mark_invalid(self, merchant_id, account_id):
        self.client.hset(self._keys(merchant_id, account_id)[2], "invalid", "1")

    def history(self, merchant_id, account_id, occurred_at: datetime, max_rows: int) -> StoreHistory:
        second = math.floor(occurred_at.timestamp())
        raw = self._read(keys=self._keys(merchant_id, account_id),
                         args=[second - HISTORY_SECONDS, second - 1, max_rows + 1])
        raw = [item.decode() if isinstance(item, bytes) else item for item in raw]
        trimmed = int(raw[0]) if raw[0] else None
        invalid = raw[1] == "1"
        history = []
        for index in range(2, len(raw), 3):
            try:
                value = json.loads(raw[index + 2])
                amount, category = value["a"], value["c"]
                if type(amount) is not int or amount <= 0 or not isinstance(category, str) or not category:
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                invalid = True
                continue
            moment = datetime.fromtimestamp(int(float(raw[index + 1])), UTC)
            history.append(PriorTransaction(moment, amount, category))
        overflow = len(history) > max_rows
        return StoreHistory(history[:max_rows], trimmed, overflow, invalid)

    def account_meta(self, merchant_id, account_id) -> dict:
        return {k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v
                for k, v in self.client.hgetall(self._keys(merchant_id, account_id)[2]).items()}

    # Pipeline state -------------------------------------------------------------
    def set_watermark(self, partition: int, moment_ms: int):
        self.client.hset(f"{self.prefix}:watermark", str(partition), str(int(moment_ms)))

    def watermark(self, partitions: int) -> datetime | None:
        """Applied-through time: every event Kafka appended before it has been applied.
        None if any partition has not reported (for example after a Redis restart)."""
        values = self.client.hgetall(f"{self.prefix}:watermark")
        values = {(k.decode() if isinstance(k, bytes) else k): int(v) for k, v in values.items()}
        if any(str(p) not in values for p in range(partitions)):
            return None
        return datetime.fromtimestamp(min(values[str(p)] for p in range(partitions)) / 1000, UTC)

    def marker(self) -> dict | None:
        raw = self.client.get(f"{self.prefix}:initialized")
        return json.loads(raw) if raw else None

    def set_marker(self, details: dict):
        self.client.set(f"{self.prefix}:initialized", json.dumps(details, sort_keys=True))
