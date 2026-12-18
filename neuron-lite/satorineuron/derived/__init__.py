"""Derived streams: the registry of transforms. Adding a transform is one file and one `register` line below."""
from .base import WAIT, Series, Transform, Window  # noqa: F401
from .km_moved import KmMoved

REGISTRY = {}


def register(transform):
    if not isinstance(transform, Transform):
        raise ValueError(f"{transform!r} is not a Transform")
    if transform.name in REGISTRY:
        raise ValueError(f"a transform named {transform.name!r} is already registered")
    REGISTRY[transform.name] = transform


def get(name):
    if name not in REGISTRY:
        raise ValueError(f"no transform named {name!r}")
    return REGISTRY[name]


def names():
    return sorted(REGISTRY)


def validate(name, n_inputs, params):
    """The params whole for transform `name` over `n_inputs` inputs, or ValueError. No `params` means the defaults."""
    transform = get(name)
    if transform.arity is None:
        if n_inputs < 1:
            raise ValueError(f"{name} needs at least one input, not {n_inputs}")
    elif n_inputs != transform.arity:
        raise ValueError(f"{name} takes {transform.arity} input(s), not {n_inputs}")
    return transform.validate({} if params is None else params)


register(KmMoved())

# After the registry above: these read it.
from .create import check_inputs, create, ensure, owner_tz, set_owner_tz, update  # noqa: E402,F401
from .runner import GRACE, next_due, rules, run_pass  # noqa: E402,F401
from .series import DbSeries  # noqa: E402,F401
from .windows import day_of  # noqa: E402,F401
