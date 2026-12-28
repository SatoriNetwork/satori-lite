"""Places: where a person was, is and will be, and when, read from their phone's location points each time it is asked.
The points are the one record: no visit or forecast is stored, so a better rule corrects the whole past."""
from .forecast import Expected, Skill, expect, left_today, skill  # noqa: F401
from .visits import Place, Visit, read  # noqa: F401
from .life import is_location, life, name_place  # noqa: E402,F401
