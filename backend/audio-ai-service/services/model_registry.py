"""Process-wide cache so each ML model is loaded once, not once per request"""
import threading
import weakref
from typing import Callable

_models = {}
_evictable = weakref.WeakValueDictionary()
_key_locks = {}
_registry_lock = threading.Lock()


def get_model(key: tuple, factory: Callable, keep: bool = True):
    """
    Return the model cached under key, building it with factory on first use.

    With keep=False the model is shared only while a caller still references it.
    A factory that raises caches nothing.
    """
    with _registry_lock:
        key_lock = _key_locks.setdefault(key, threading.Lock())

    with key_lock:
        model = _models.get(key)
        if model is None:
            model = _evictable.get(key)
        if model is None:
            model = factory()
            (_models if keep else _evictable)[key] = model
        return model


def clear():
    """Drop all cached models (used by tests)"""
    with _registry_lock:
        _models.clear()
        _evictable.clear()
        _key_locks.clear()
