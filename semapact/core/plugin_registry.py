"""Enterprise-ready Plugin Registry for hooking into core SemaPact workflows."""

from __future__ import annotations

import copy
import importlib.metadata
import inspect
import logging
from collections.abc import Callable, Iterable
from typing import Any

from semapact.exceptions import ValidationError

LOGGER = logging.getLogger(__name__)


class PluginRegistry:
    """Registry for SemaPact workflow hooks with lazy entry-point discovery."""

    ENTRY_POINT_GROUP: str = "semapact.plugins"
    _hooks: dict[str, list[Callable[..., Any]]] = {}
    _entry_points_loaded: bool = False

    @classmethod
    def register_hook(cls, hook_name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Decorator to register a hook callback (idempotent per function object).

        Usage:
            @PluginRegistry.register_hook("on_validate_contract")
            def my_rule(contract, path=None):
                ...
        """

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            hooks = cls._hooks.setdefault(hook_name, [])
            if func not in hooks:
                hooks.append(func)
                LOGGER.debug("Registered hook '%s' for event '%s'", func.__name__, hook_name)
            return func

        return decorator

    @classmethod
    def discover_plugins(cls, *, force: bool = False) -> int:
        """Lazily discover and load plugins from `semapact.plugins` entry points.

        Discovery is deterministic (sorted by `(ep.name, ep.value)`), idempotent,
        and runs at most once unless `force=True`. Any failure to load or
        initialize an entry point fails closed with `ValidationError`.
        """
        if cls._entry_points_loaded and not force:
            return 0

        loaded_count = 0
        raw_entry_points = importlib.metadata.entry_points(group=cls.ENTRY_POINT_GROUP)
        entry_points = sorted(
            raw_entry_points,
            key=lambda ep: (str(getattr(ep, "name", "")), str(getattr(ep, "value", ""))),
        )
        for ep in entry_points:
            try:
                loaded = ep.load()
                if callable(loaded):
                    _invoke_plugin_registrar(loaded, cls)
            except ValidationError:
                raise
            except Exception as exc:
                raise ValidationError(
                    f"Failed to load SemaPact plugin entry point '{ep.name}': {exc}"
                ) from exc
            loaded_count += 1

        cls._entry_points_loaded = True
        return loaded_count

    @classmethod
    def execute_hook(cls, hook_name: str, *args: Any, **kwargs: Any) -> Any:
        """Execute callbacks with short-circuit semantics (first non-None wins).

        Preserved for backward compatibility with `on_import_complete`.
        """
        if hook_name not in cls._hooks:
            return None

        for hook in cls._hooks[hook_name]:
            try:
                result = hook(*args, **kwargs)
                if result is not None:
                    return result
            except Exception as exc:
                LOGGER.error(
                    "Error executing hook '%s' for event '%s': %s",
                    getattr(hook, "__name__", repr(hook)),
                    hook_name,
                    exc,
                )

        return None

    @classmethod
    def collect_hook(
        cls,
        hook_name: str,
        *args: Any,
        isolate_args: bool = False,
        **kwargs: Any,
    ) -> list[Any]:
        """Execute all callbacks for `hook_name` and merge their results.

        When `isolate_args=True`, each callback receives its own deep-copied
        snapshot of positional and keyword arguments so plugins cannot mutate
        caller state or pollute subsequent plugins.

        Fails closed: any exception raised by a plugin callback propagates as a
        `ValidationError` and is never silently swallowed.
        """
        cls.discover_plugins()

        collected: list[Any] = []
        for hook in cls._hooks.get(hook_name, ()):
            hook_label = getattr(hook, "__name__", repr(hook))
            call_args = tuple(_clone_hook_arg(arg) for arg in args) if isolate_args else args
            call_kwargs = (
                {key: _clone_hook_arg(val) for key, val in kwargs.items()}
                if isolate_args
                else kwargs
            )
            try:
                result = hook(*call_args, **call_kwargs)
            except ValidationError:
                raise
            except Exception as exc:
                raise ValidationError(
                    f"Plugin hook '{hook_name}' ({hook_label}) failed: {exc}"
                ) from exc

            if result is None:
                continue
            if isinstance(result, (list, tuple)):
                collected.extend(result)
            elif isinstance(result, Iterable) and not isinstance(result, (str, bytes, dict)):
                collected.extend(result)
            else:
                collected.append(result)

        return collected

    @classmethod
    def reset(cls) -> None:
        """Clear all registered hooks and reset entry-point discovery state."""
        cls._hooks.clear()
        cls._entry_points_loaded = False


def _clone_hook_arg(value: Any) -> Any:
    """Return an isolated deep copy of a hook argument (preserving Pydantic models)."""
    if value is None or isinstance(value, (str, bytes, int, float, bool)):
        return value
    model_copy = getattr(value, "model_copy", None)
    if callable(model_copy):
        return model_copy(deep=True)
    if isinstance(value, dict):
        return {k: _clone_hook_arg(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clone_hook_arg(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_clone_hook_arg(v) for v in value)
    return copy.deepcopy(value)


def _invoke_plugin_registrar(registrar: Callable[..., Any], registry_cls: type[PluginRegistry]) -> None:
    """Invoke a callable entry-point registrar with `(registry)` or `()`."""
    sig = inspect.signature(registrar)
    positional = [
        param
        for param in sig.parameters.values()
        if param.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(
        param.kind is inspect.Parameter.VAR_POSITIONAL for param in sig.parameters.values()
    )
    if positional or has_varargs:
        registrar(registry_cls)
    else:
        registrar()
