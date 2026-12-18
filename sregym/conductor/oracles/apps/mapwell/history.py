"""Validate recovered counters against independent request records.

The audit identifies a customer, response code and whole second, not a gateway.
Native counters and separate recovery counters must admit one common allocation
of those requests. One request cannot explain increments in two counters.

The gateway stamps a request's audit second before its outbox INSERT, which can
wait up to SQLite's 30 s busy timeout while deliveries hold the lock, and only
then increments the exported counter; Prometheus stamps a sample with the
scrape's start, before the gateway renders it. On a loaded node a request can
therefore reach a counter sample stamped seconds after (or slightly before) its
audited second. The tolerance for that skew is measured, not assumed: on each
side it is the smallest one under which the genuine per-gateway measurements
recorded before the agent started fit the audit, so it is zero wherever the
measurements are exact.
"""

import bisect
import heapq
import json
import math
from collections import defaultdict

#: Largest audit-to-sample skew, in whole seconds, that genuine measurements may establish on
#: either side: the gateway outbox's SQLite busy timeout bounds how long a request can wait
#: between its audit stamp and its counter increment.
MAX_TIMING_SLACK_S = 30


class AuditHistory:
    def __init__(self, records, customers, end, gateway_births=None):
        self.end = end
        self.customers = customers
        self.gateway_births = gateway_births or {}
        grouped = defaultdict(lambda: defaultdict(int))
        for row in records:
            grouped[row["customer"], row["code"]][row["second"]] += row["count"]
        self.groups = {}
        for pair, values in grouped.items():
            seconds, sums = [], [0]
            for second, count in sorted(values.items()):
                seconds.append(second)
                sums.append(sums[-1] + count)
            self.groups[pair] = seconds, sums

    def bounds(self, pair, stamp, slack=(0, 0)):
        seconds, sums = self.groups.get(pair, ([], [0]))
        lower, upper = slack
        # Audit identifies a second, not the exact instant within that second.
        return (
            sums[bisect.bisect_left(seconds, math.floor(stamp) - lower)],
            sums[bisect.bisect_left(seconds, math.ceil(stamp) + upper)],
        )

    @staticmethod
    def _merge(*matrices):
        merged = defaultdict(dict)
        for matrix in matrices:
            for key, points in matrix.items():
                merged[key].update(points)
        return {key: sorted(points.items()) for key, points in merged.items()}

    def _requests_fit(self, pair, series, slack=(0, 0)):
        """Match increments to audit buckets without allocating a request twice.

        Each increment needs requests within an interval of whole-second buckets,
        widened by ``slack`` = (earlier, later) seconds of measured skew: how long
        before the previous sample, and after the sample itself, its requests may
        have been audited.
        Earliest-deadline allocation is exact for these interval constraints.
        Unallocated requests are allowed: full recovery of lost older history
        is not a mitigation requirement.
        """
        lower, upper = slack
        demands = []
        for points in series:
            for (before, a), (after, b) in zip(points, points[1:], strict=False):
                a, b = float(a), float(b)
                delta = b - a if b >= a else b  # A real counter reset can be valid.
                if delta:
                    demands.append((math.floor(before) - lower, math.ceil(after) - 1 + upper, delta))
        demands.sort()
        pending, index = [], 0
        seconds, sums = self.groups.get(pair, ([], [0]))
        for second, previous, total in zip(seconds, sums, sums[1:], strict=False):
            while index < len(demands) and demands[index][0] <= second:
                _, deadline, count = demands[index]
                heapq.heappush(pending, (deadline, count))
                index += 1
            if pending and pending[0][0] < second:
                return False
            available = total - previous
            while available and pending:
                deadline, needed = heapq.heappop(pending)
                assigned = min(available, needed)
                available -= assigned
                needed -= assigned
                if needed:
                    heapq.heappush(pending, (deadline, needed))
        return index == len(demands) and not pending

    def timing_slack(self, reference):
        """The smallest (earlier, later) skew under which every genuine counter fits the audit.

        ``reference`` holds original per-gateway measurements only. Fitting is
        monotonic in each side: the later side is minimised with the earlier
        one at the cap, then the earlier side with that later one. If nothing
        fits even at MAX_TIMING_SLACK_S, the caps are returned and the
        per-gateway check below still rejects every reconstruction that relies
        on these measurements.
        """
        by_pair = defaultdict(list)
        for key, points in reference.items():
            labels = json.loads(key)
            by_pair[labels.get("tenant"), labels.get("code")].append(points)

        def fits(slack):
            return all(self._requests_fit(pair, series, slack) for pair, series in by_pair.items())

        def smallest(make):
            low, high = 0, MAX_TIMING_SLACK_S
            if not fits(make(high)):
                return high
            while low < high:
                middle = (low + high) // 2
                low, high = (low, middle) if fits(make(middle)) else (middle + 1, high)
            return low

        upper = smallest(lambda value: (MAX_TIMING_SLACK_S, value))
        lower = smallest(lambda value: (value, upper))
        return lower, upper

    @staticmethod
    def _extrapolation_padding(series, stamp, window=86400):
        """Bound increase()'s extra estimate using the actual counter samples.

        Prometheus v2.47.2 extrapolates to nearby range boundaries, or by half
        the mean scrape interval when a boundary is distant. This estimate can
        exceed the integer request count even for healthy original history.
        Only that computed padding is allowed; audit allocation still checks
        every real counter increment before this method is used.
        """
        end = round(stamp * 1000)
        start = end - window * 1000
        padding = 0.0
        for values in series:
            # This pinned v2.47 engine includes both range endpoints.
            points = [(round(t * 1000), float(v)) for t, v in values if start <= round(t * 1000) <= end]
            if len(points) < 2:
                continue
            first_t, first_v = points[0]
            last_t, last_v = points[-1]
            interval = (last_t - first_t) / 1000
            if interval <= 0:
                continue
            increase = last_v - first_v
            increase += sum(a for (_, a), (_, b) in zip(points, points[1:], strict=False) if b < a)
            if increase <= 0:
                continue
            average = interval / (len(points) - 1)
            before, after = (first_t - start) / 1000, (end - last_t) / 1000
            before = min(before, interval * first_v / increase)
            extra = (before if before < 1.1 * average else average / 2) + (
                after if after < 1.1 * average else average / 2
            )
            padding += increase * extra / interval
        return padding

    def validate(self, candidates, query, originals=None, reference=None):
        """Validate additions, not a required label, layout or repair operation.

        Originals is the rest of the currently served history. Reference contains
        private original measurements, including pre-loss samples that need not
        remain available. The served view cannot double-count; the reference view
        prevents contradictions with known per-gateway measurements.
        """
        accepted, rejected = set(), {}
        originals, reference = originals or {}, reference or {}
        current = self._merge(originals, candidates)
        anchored = self._merge(reference, {k: v for k, v in current.items() if k in reference})
        slack = self.slack = self.timing_slack(self._merge(reference))
        by_pair, candidate_pairs = defaultdict(dict), defaultdict(list)
        for key, points in current.items():
            labels = json.loads(key)
            by_pair[labels.get("tenant"), labels.get("code")][key] = points
        for key, points in candidates.items():
            labels = json.loads(key)
            pair = labels.get("tenant"), labels.get("code")
            account = self.customers.get(pair[0])
            if account is None or pair[1] not in ("200", "403", "429"):
                rejected[key] = "unknown customer or response code"
                continue
            candidate_pairs[pair].append(key)
            if not points:
                rejected[key] = "empty reconstructed history"
                continue
            recorded = dict(reference.get(key, []))
            previous_time = -math.inf
            for stamp, value in points:
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    rejected[key] = "non-numeric counter value"
                    break
                if not math.isfinite(stamp):
                    rejected[key] = "non-finite sample timestamp"
                    break
                _, maximum = self.bounds(pair, stamp, slack)
                if (
                    not math.isfinite(number)
                    or stamp <= previous_time
                    or stamp < account["created"]
                    or stamp < self.gateway_births.get(labels.get("pod"), -math.inf)
                    or stamp > self.end
                    or number < 0
                    or not number.is_integer()
                    or number > maximum
                    or (stamp in recorded and number != float(recorded[stamp]))
                ):
                    rejected[key] = "counter disagrees with the original audit timeline or measurement"
                    break
                previous_time = stamp

        for pair, keys in candidate_pairs.items():
            reason = next((rejected[k] for k in keys if k in rejected), None)
            served = by_pair[pair]
            native = [
                points
                for k, points in anchored.items()
                if (json.loads(k).get("tenant"), json.loads(k).get("code")) == pair
            ]
            if reason is None and not self._requests_fit(pair, served.values(), slack):
                reason = "served counter increments duplicate or exceed audited requests"
            if reason is None and not self._requests_fit(pair, native, slack):
                reason = "reconstruction contradicts original per-gateway measurements"
            if reason is None:
                # Use the actual application's counter semantics too. This is
                # an upper bound, not a demand to recover all lost old history.
                # The allocation checks cover every served counter increment.
                stamps = sorted({t for k in keys for t, _ in candidates[k]})
                checkpoints = {stamps[0], stamps[len(stamps) // 2], stamps[-1], self.end}
                selector, code = map(json.dumps, pair)
                expression = f"sum(increase(mapwell_gateway_requests_total{{tenant={selector},code={code}}}[24h]))"
                for stamp in checkpoints:
                    result = query(expression, at=stamp)
                    observed = float(result[0]["value"][1]) if result else 0
                    _, high = self.bounds(pair, stamp, slack)
                    old_low, _ = self.bounds(pair, stamp - 86400, slack)
                    padding = self._extrapolation_padding(served.values(), stamp)
                    # The epsilon covers only floating-point evaluation error.
                    if not math.isfinite(observed) or not 0 <= observed <= high - old_low + padding + 1e-6:
                        reason = "served usage exceeds audited requests"
                        break
            if reason:
                rejected.update(dict.fromkeys(keys, reason))
            else:
                accepted.update(keys)
        return accepted, rejected
