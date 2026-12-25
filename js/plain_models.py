"""What the `ai` package gets in place of pydantic (`js.lazy`): its messages,
events and providers as plain classes with the same fields and defaults.
Pydantic itself takes longer to load, and to build a schema for each class,
than all of js, and most of what it checks js has built itself. What a server
may get wrong, a text or a number that is none, goes to pydantic, for its error
or for what it makes of the value. Any other value goes through as it is; a
field that is missing does not."""

from __future__ import annotations

import base64
import copy
import json
from collections.abc import Mapping
from typing import Any

_MISSING: Any = object()
_CHECKED = {"str": str, "str | None": str | None, "int": int, "int | None": int | None}

ConfigDict = dict


class Field:
    def __init__(self, default: Any = _MISSING, *, default_factory: Any = None, exclude: bool = False,
                 exclude_if: Any = None, repr: bool = True, **_: Any) -> None:
        self.default, self.default_factory = default, default_factory
        self.exclude, self.exclude_if, self.repr = exclude, exclude_if, repr


class PrivateAttr(Field):
    pass


def _marked(*fields: str, mode: str = "after", **_: Any):
    def mark(method: Any) -> Any:
        method.checks = fields, mode
        return method

    return mark


model_validator = field_validator = _marked


def field_serializer(*_: Any, **__: Any):
    # `_plain` writes bytes and mappings as the serializers of `ai` do.
    return lambda method: method


class TypeAdapter:
    def __class_getitem__(cls, _type: Any) -> type[TypeAdapter]:
        return cls

    def __init__(self, *_: Any, **__: Any) -> None:
        pass

    def rebuild(self, **_: Any) -> None:
        pass


def __getattr__(name: str) -> Any:
    import pydantic

    return getattr(pydantic, name)


class BaseModel:
    model_config: dict[str, Any] = {}
    model_fields: dict[str, Field] = {}
    _defaults: dict[str, Any] = {}
    _types: dict[str, Any] = {}
    _checks: tuple[tuple[str, tuple[str, ...], str], ...] = ()

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__()
        own = vars(cls)
        fields, types = dict(cls.model_fields), dict(cls._types)
        for name, annotation in cls.__annotations__.items():
            value = own.get(name, _MISSING)
            if isinstance(value, PrivateAttr):
                setattr(cls, name, value.default)
            elif name != "model_config" and name[0] != "_" and "ClassVar" not in str(annotation):
                fields[name] = value if isinstance(value, Field) else Field(value)
                types[name] = _CHECKED.get(annotation.__name__ if isinstance(annotation, type) else str(annotation), object)
        cls.model_fields, cls._types = fields, types
        cls._defaults = {name: field.default for name, field in fields.items() if field.default is not _MISSING}
        cls._checks += tuple((name, *method.checks) for name, method in own.items()
                             if hasattr(method, "checks") and method.checks[1] != "wrap")
        super(cls, cls).__pydantic_init_subclass__(**kwargs)

    @classmethod
    def __pydantic_init_subclass__(cls, **_: Any) -> None:
        pass

    def __init__(self, /, **data: Any) -> None:
        cls = type(self)
        for name, _fields, mode in cls._checks:
            if mode == "before":
                data = _call(getattr(cls, name), data)
        types = cls._types
        for name, value in data.items():
            if name in types and not isinstance(value, types[name]):
                data = _validated(cls, data)
                break
        values = cls._defaults | {name: value.copy() if type(value) in (list, dict) else value
                                  for name, value in data.items()}
        if values.keys() != cls.model_fields.keys():
            for name, field in cls.model_fields.items():
                if name not in values:
                    if field.default_factory is None:
                        raise TypeError(f"{cls.__name__}: no {name}")
                    values[name] = field.default_factory()
            if cls.model_config.get("extra") != "allow":
                values = {name: values[name] for name in cls.model_fields}
        self.__dict__.update(values)
        for name, fields, mode in cls._checks:
            if mode == "after" and fields:
                self.__dict__.update((field, getattr(cls, name)(values[field])) for field in fields)
            elif mode == "after":
                _call(getattr(self, name))
        self.model_post_init(None)

    def model_post_init(self, _context: Any) -> None:
        pass

    def model_copy(self, *, update: Mapping[str, Any] | None = None, deep: bool = False):
        made = copy.deepcopy(self) if deep else copy.copy(self)
        made.__dict__.update(update or {})
        return made

    def model_dump(self, *, mode: str = "python", exclude_none: bool = False, exclude: Any = (),
                   **_: Any) -> dict[str, Any]:
        return {name: _plain(value, mode, exclude_none) for name, field in type(self).model_fields.items()
                for value in (self.__dict__[name],)
                if not (field.exclude or name in exclude or exclude_none and value is None or field.exclude_if and field.exclude_if(value))}

    def model_dump_json(self, **options: Any) -> str:
        return json.dumps(self.model_dump(mode="json", **options), ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def model_rebuild(cls, **_: Any) -> None:
        pass

    def __eq__(self, other: object) -> bool:
        return self.__dict__ == other.__dict__ if type(self) is type(other) else NotImplemented

    def __repr__(self) -> str:
        shown = (f"{name}={self.__dict__[name]!r}" for name, field in type(self).model_fields.items() if field.repr)
        return f"{type(self).__name__}({', '.join(shown)})"


def _validated(cls: type[BaseModel], data: dict[str, Any]) -> dict[str, Any]:
    """``data`` with what pydantic makes of each wrong value in it, or its error."""
    import pydantic

    wrong = [name for name, kind in cls._types.items() if name in data and not isinstance(data[name], kind)]
    model = pydantic.create_model(cls.__name__, **{name: (cls._types[name], ...) for name in wrong})
    return data | dict(model(**{name: data[name] for name in wrong}))


def _call(check: Any, *given: Any) -> Any:
    """Some checks take the validation's context as well: here it has none."""
    wants_context = check.__code__.co_argcount > len(given) + 1 if hasattr(check, "__code__") else (
        check.__func__.__code__.co_argcount > len(given) + 1)
    return check(*given, _NO_CONTEXT) if wants_context else check(*given)


class _NO_CONTEXT:
    context = None


def _plain(value: Any, mode: str, exclude_none: bool) -> Any:
    if isinstance(value, (str, int, float, type(None))):
        return value
    if hasattr(value, "model_dump"):
        return value.model_dump(mode=mode, exclude_none=exclude_none)
    if isinstance(value, Mapping):
        return {key: _plain(each, mode, exclude_none) for key, each in value.items()}
    if isinstance(value, (list, tuple)):
        plain = [_plain(each, mode, exclude_none) for each in value]
        return plain if mode == "json" or isinstance(value, list) else tuple(plain)
    if isinstance(value, bytes) and mode == "json":
        return base64.b64encode(value).decode("ascii")
    return value
