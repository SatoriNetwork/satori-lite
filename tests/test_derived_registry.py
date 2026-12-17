"""Derived streams, sitting 1: the registry of transforms, `Window`, `WAIT`, and the validation a route will run."""
import dataclasses

import pytest

from satorineuron import derived
from satorineuron.derived import REGISTRY, WAIT, Transform, Window, get, names, register, validate

DEFAULTS = {"tz": "UTC", "acc_max_m": 100, "quiet_days": 3, "min_move_m": 20}


# ---- the first transform is registered --------------------------------------------------------------------------


def test_km_moved_is_registered_with_its_shape():
    t = get("km_moved")
    assert isinstance(t, Transform)
    assert t.name == "km_moved"
    assert t.arity == 1
    assert t.trigger == "day"
    assert t.defaults == DEFAULTS


def test_names_lists_what_is_registered():
    assert "km_moved" in names()
    assert names() == sorted(REGISTRY)


def test_an_unknown_transform_is_refused():
    with pytest.raises(ValueError, match="nope"):
        get("nope")


# ---- Window and WAIT ----------------------------------------------------------------------------------------------


def test_window_is_a_frozen_value():
    w = Window(start=10, end=20, tz="UTC", known_until=25)
    assert (w.start, w.end, w.tz, w.known_until) == (10, 20, "UTC", 25)
    with pytest.raises(dataclasses.FrozenInstanceError):
        w.end = 30
    assert w == Window(10, 20, "UTC", 25) and hash(w) == hash(Window(10, 20, "UTC", 25))


def test_wait_is_one_thing_that_is_neither_none_nor_a_number():
    assert WAIT is derived.WAIT
    assert WAIT is not None
    assert not isinstance(WAIT, (int, float, str))
    assert repr(WAIT) == "WAIT"


# ---- validate: the params, whole -----------------------------------------------------------------------------------


def test_validate_returns_every_param_filled_with_its_default():
    assert get("km_moved").validate({}) == DEFAULTS


def test_validate_keeps_what_is_given_and_does_not_touch_the_argument():
    given = {"quiet_days": 5, "tz": "Europe/London"}
    out = get("km_moved").validate(given)
    assert out == {**DEFAULTS, "quiet_days": 5, "tz": "Europe/London"}
    assert given == {"quiet_days": 5, "tz": "Europe/London"}
    assert out is not given


def test_validate_accepts_whole_and_fractional_numbers():
    out = get("km_moved").validate({"acc_max_m": 50.5, "quiet_days": 1.5, "min_move_m": 0})
    assert (out["acc_max_m"], out["quiet_days"], out["min_move_m"]) == (50.5, 1.5, 0)


def test_the_old_gap_param_is_not_a_param():
    """`gap_seconds` was folded into `quiet_days`: one belief, one bound."""
    with pytest.raises(ValueError, match="gap_seconds"):
        get("km_moved").validate({"gap_seconds": 43200})


def test_an_unknown_param_is_refused():
    with pytest.raises(ValueError, match="colour"):
        get("km_moved").validate({"colour": "red"})


NOT_A_POSITIVE_NUMBER = [0, -1, -0.5, "100", None, True, False, float("nan"), float("inf"), [1], {"a": 1}]


@pytest.mark.parametrize("bad", NOT_A_POSITIVE_NUMBER)
def test_acc_max_m_must_be_a_positive_number(bad):
    with pytest.raises(ValueError, match="acc_max_m"):
        get("km_moved").validate({"acc_max_m": bad})


@pytest.mark.parametrize("bad", NOT_A_POSITIVE_NUMBER)
def test_quiet_days_must_be_a_positive_number(bad):
    with pytest.raises(ValueError, match="quiet_days"):
        get("km_moved").validate({"quiet_days": bad})


@pytest.mark.parametrize("bad", [-1, -0.001, "20", None, True, False, float("nan"), float("inf"), [0]])
def test_min_move_m_must_be_a_number_from_zero(bad):
    with pytest.raises(ValueError, match="min_move_m"):
        get("km_moved").validate({"min_move_m": bad})


def test_min_move_m_may_be_zero():
    assert get("km_moved").validate({"min_move_m": 0})["min_move_m"] == 0


@pytest.mark.parametrize("bad", ["", "Nowhere/Land", "../etc/passwd", None, 3, "utc with spaces"])
def test_tz_must_be_a_zone(bad):
    with pytest.raises(ValueError, match="tz"):
        get("km_moved").validate({"tz": bad})


def test_a_params_that_is_not_a_dict_is_refused():
    for bad in (None, [], "tz", 3):
        with pytest.raises(ValueError):
            get("km_moved").validate(bad)


# ---- validate by name: arity too ---------------------------------------------------------------------------------


def test_registry_validate_checks_arity_and_params():
    assert validate("km_moved", 1, {}) == DEFAULTS
    assert validate("km_moved", 1, None) == DEFAULTS  # a route with no `params` key


@pytest.mark.parametrize("n", [0, 2, 3, -1])
def test_a_transform_with_one_input_refuses_any_other_number(n):
    with pytest.raises(ValueError, match="input"):
        validate("km_moved", n, {})


def test_registry_validate_refuses_an_unknown_transform_and_bad_params():
    with pytest.raises(ValueError):
        validate("nope", 1, {})
    with pytest.raises(ValueError):
        validate("km_moved", 1, {"quiet_days": 0})


# ---- register ----------------------------------------------------------------------------------------------------


class Total(Transform):
    """A made-up transform of any number of inputs, to try the registry with."""

    name = "test_total"
    arity = None
    trigger = "day"
    defaults = {"scale": 1}

    def window(self, win, inputs, params):
        return float(len(inputs) * params["scale"])


@pytest.fixture
def total():
    t = Total()
    yield t
    REGISTRY.pop(t.name, None)


def test_register_adds_a_transform_by_name(total):
    register(total)
    assert get("test_total") is total
    assert "test_total" in names()


def test_names_are_sorted_whatever_the_order_they_were_registered_in(total):
    class First(Total):
        name = "a_first"

    first = First()
    register(total)
    register(first)
    try:
        assert names() == ["a_first", "km_moved", "test_total"]
    finally:
        REGISTRY.pop("a_first", None)


def test_registering_a_name_twice_is_refused(total):
    register(total)
    with pytest.raises(ValueError, match="test_total"):
        register(Total())
    assert get("test_total") is total


def test_an_any_arity_transform_takes_one_input_or_many_but_not_none(total):
    register(total)
    assert validate("test_total", 1, {}) == {"scale": 1}
    assert validate("test_total", 4, {"scale": 2}) == {"scale": 2}
    with pytest.raises(ValueError, match="input"):
        validate("test_total", 0, {})


def test_the_base_validate_refuses_unknown_params_for_every_transform(total):
    register(total)
    with pytest.raises(ValueError, match="other"):
        validate("test_total", 1, {"other": 1})


def test_the_base_transform_leaves_window_to_the_subclass():
    class Bare(Transform):
        name = "bare"
        arity = 1
        trigger = "day"
        defaults = {}

    with pytest.raises(NotImplementedError):
        Bare().window(Window(0, 1, "UTC", 1), [], {})


def test_register_refuses_a_thing_that_is_not_a_transform():
    with pytest.raises(ValueError):
        register(object())
