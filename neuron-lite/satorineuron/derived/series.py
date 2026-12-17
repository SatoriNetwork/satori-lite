"""Series: what a transform reads of one input stream, backed by networkDB."""
import json


def _value(stored):
    """The value of a stored point: the `value` of the envelope the neuron saved. A point that cannot be read (not JSON,
    no `value`) has none: it stays a point, so a page of the series is a page, and a transform ignores it."""
    try:
        envelope = json.loads(stored)
    except (TypeError, ValueError):
        return None
    return envelope.get("value") if isinstance(envelope, dict) else None


class DbSeries:
    """One input stream of one provider, read by `observed_at` (idx_obs_observed). Times are whole seconds."""

    def __init__(self, db, stream_name, provider_pubkey):
        self.db = db
        self.stream_name = stream_name
        self.provider_pubkey = provider_pubkey

    def _read(self, **kw):
        return [(at, _value(stored)) for at, stored in
                self.db.observed_range(self.stream_name, self.provider_pubkey, **kw)]

    def points(self, start, end):
        """(observed_at, value) in [start, end), oldest first."""
        return self._read(lo=start, hi=end)

    def before(self, t, n=20):
        """The newest n strictly before t, newest first."""
        return self._read(hi=t, newest_first=True, limit=n)

    def after(self, t, n=1):
        """The oldest n at or after t, oldest first."""
        return self._read(lo=t, limit=n)
