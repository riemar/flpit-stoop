"""JSON for requests and responses, built on ``flpit.json``.

Dataclasses (and lists of dataclasses) go through ``flpit.json.JsonConvert``
with the application's ``JsonSerializerOptions`` (camelCase by default, as in
System.Text.Json web defaults). ``flpit.json`` only models dataclasses, so any
other value (dicts, primitives, msgspec Structs, lists of primitives) is
encoded/decoded with msgspec, which flpit itself uses as its JSON engine.

Encoders and decoders are compiled once per route from type annotations, so the
request path does no type inspection.
"""
from __future__ import annotations

import dataclasses
import datetime
import decimal
import enum
import inspect
import threading
import types
import typing
import uuid
from collections.abc import Callable
from typing import Any, get_args, get_origin

import msgspec
from flpit.json import (
    JsonConvert,
    JsonDeserializationError,
    JsonSerializationError,
    JsonSerializerOptions,
)

__all__ = ["JsonCodec", "JsonSerializerOptions", "DecodeError"]

inspect_empty: Any = inspect.Parameter.empty

_type_info_lock = threading.Lock()


def warm_type_info(annotation: Any) -> None:
    """Let msgspec build its information for ``annotation`` (and every type in it) on this thread only.

    msgspec 0.22 builds that information for a dataclass, TypedDict or NamedTuple on first use and caches it
    on the type. On free-threaded Python, threads that decode such a type for the first time at once can
    crash the interpreter (a segmentation fault in ``msgspec._core``): one thread uses the information
    while another is still building it. Once it is built, concurrent use is safe. So stoop builds it once,
    under a lock, when a route or a decoder is set up: before the first request needs it.
    """
    if annotation is inspect_empty or annotation is Any:
        return
    with _type_info_lock:
        try:
            msgspec.json.Decoder(annotation)
        except (TypeError, ValueError):
            pass  # not a type msgspec decodes itself (custom types go through hooks)


class DecodeError(ValueError):
    """The request body is not valid JSON for the expected type."""


def _is_dataclass_type(tp: Any) -> bool:
    return isinstance(tp, type) and dataclasses.is_dataclass(tp)


def _dataclass_list_item(tp: Any) -> Any:
    if get_origin(tp) in (list, list) and len(get_args(tp)) == 1 and _is_dataclass_type(get_args(tp)[0]):
        return get_args(tp)[0]
    return None


_NATIVE = frozenset({dict, str, int, float, bool, type(None), tuple, bytes})


def _is_flpit_query(value: Any) -> bool:
    module = type(value).__module__
    return module.startswith("flpit.") and hasattr(value, "__iter__")


def _enc_hook(value: Any) -> Any:
    if isinstance(value, decimal.Decimal):
        return str(value)
    if hasattr(value, "__json__"):
        return value.__json__()
    if _is_flpit_query(value):
        return list(value)
    raise NotImplementedError(f"cannot encode {type(value).__name__} as JSON")


class JsonCodec:
    """Compiles per-type JSON encoders/decoders for one set of serializer options."""

    def __init__(self, options: JsonSerializerOptions | None = None) -> None:
        self.options = options or JsonSerializerOptions()
        self._encoder = msgspec.json.Encoder(enc_hook=_enc_hook, decimal_format="number")
        self._decoders: dict[Any, Callable[[bytes], Any]] = {}

    # -- encoding -----------------------------------------------------------

    def encode(self, value: Any) -> bytes:
        """Encode a value whose type is only known at runtime."""
        kind = type(value)
        if _is_dataclass_type(kind):
            return JsonConvert.serialize_bytes(value, kind, self.options)
        if kind is not list and isinstance(value, list):
            value = list(value)  # FlpList and other list subclasses
            kind = list
        elif kind not in _NATIVE and _is_flpit_query(value):
            value = list(value)  # a lazy FlpIt query: materialise it
            kind = list
        if kind is list and value and _is_dataclass_type(type(value[0])):
            first = type(value[0])
            if all(type(item) is first for item in value):
                return JsonConvert.serialize_bytes(value, list[first], self.options)
        return self._encoder.encode(value)

    def encoder_for(self, annotation: Any) -> Callable[[Any], bytes]:
        """An encoder specialised for the declared return type (falls back to ``encode``)."""
        if annotation is None or annotation is typing.Any or annotation is inspect_empty:
            return self.encode
        options = self.options
        if _is_dataclass_type(annotation):
            def encode_dataclass(value: Any, _t: Any = annotation) -> bytes:
                if type(value) is not _t:
                    return self.encode(value)
                return JsonConvert.serialize_bytes(value, _t, options)
            return encode_dataclass
        item = _dataclass_list_item(annotation)
        if item is not None:
            target = list[item]

            def encode_list(value: Any) -> bytes:
                if type(value) is not list:
                    if not isinstance(value, list):
                        return self.encode(value)
                    value = list(value)
                return JsonConvert.serialize_bytes(value, target, options)
            return encode_list
        return self.encode

    # -- decoding -----------------------------------------------------------

    def decoder_for(self, annotation: Any) -> Callable[[bytes], Any]:
        options = self.options
        warm_type_info(annotation)
        if _is_dataclass_type(annotation) or _dataclass_list_item(annotation) is not None:
            def decode_dataclass(data: bytes, _t: Any = annotation) -> Any:
                try:
                    return JsonConvert.deserialize(data, _t, options)
                except (JsonDeserializationError, JsonSerializationError, msgspec.DecodeError) as error:
                    raise DecodeError(str(error)) from error
                except RecursionError as error:  # nested deeper than the decoder's stack allows
                    raise DecodeError("JSON is nested too deeply") from error
            return decode_dataclass
        target = Any if annotation is inspect_empty else annotation
        decoder = msgspec.json.Decoder(target)

        def decode(data: bytes) -> Any:
            try:
                return decoder.decode(data)
            except (msgspec.ValidationError, msgspec.DecodeError) as error:
                raise DecodeError(str(error)) from error
            except RecursionError as error:  # nested deeper than the decoder's stack allows
                raise DecodeError("JSON is nested too deeply") from error
        return decode

    def decode(self, data: bytes, annotation: Any = Any) -> Any:
        """Decode with a cached decoder for ``annotation`` (for ad-hoc use, e.g. ``request.json()``)."""
        try:
            decoder = self._decoders.get(annotation)
        except TypeError:  # unhashable annotation
            return self.decoder_for(annotation)(data)
        if decoder is None:
            decoder = self._decoders[annotation] = self.decoder_for(annotation)
        return decoder(data)

    # -- schema (OpenAPI) ---------------------------------------------------

    def wire_type(self, annotation: Any) -> Any:
        """The type whose msgspec JSON schema matches what goes over the wire.

        For dataclasses this is the struct flpit.json generates (with the naming
        policy applied); container types are rebuilt around it.
        """
        if _is_dataclass_type(annotation):
            try:
                from flpit.json import wire_type_for
                return wire_type_for(annotation, self.options)
            except Exception:  # native backend or unsupported: fall back to the raw dataclass
                return annotation
        origin = get_origin(annotation)
        if origin is typing.Annotated:
            return self.wire_type(get_args(annotation)[0])
        if origin is not None and get_args(annotation):
            args = tuple(self.wire_type(a) for a in get_args(annotation))
            if origin in (types.UnionType, typing.Union):
                result = args[0]
                for arg in args[1:]:
                    result = result | arg
                return result
            try:
                return origin[args if len(args) > 1 else args[0]]
            except TypeError:
                return annotation
        return annotation


# Types the binder may convert from strings (path/query/header values).
SCALAR_TYPES: tuple[type, ...] = (
    str, int, float, bool, uuid.UUID, datetime.datetime, datetime.date, datetime.time,
    decimal.Decimal, bytes,
)


def is_scalar(tp: Any) -> bool:
    return tp in SCALAR_TYPES or (isinstance(tp, type) and issubclass(tp, enum.Enum))
