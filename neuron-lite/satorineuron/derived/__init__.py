"""Derived streams: the registry of transforms (skeleton)."""
from .base import WAIT, Transform, Window  # noqa: F401

REGISTRY = {}


def register(transform):
    raise NotImplementedError


def get(name):
    raise NotImplementedError


def names():
    raise NotImplementedError


def validate(name, n_inputs, params):
    raise NotImplementedError
