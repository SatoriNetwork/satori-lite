"""Series: what a transform reads of one input stream, backed by networkDB. (Skeleton: red tests first.)"""


class DbSeries:
    def __init__(self, db, stream_name, provider_pubkey):
        raise NotImplementedError

    def points(self, start, end):
        raise NotImplementedError

    def before(self, t, n=20):
        raise NotImplementedError

    def after(self, t, n=1):
        raise NotImplementedError
